//! `skynetd` entry point: native-only daemon lifecycle, systemd notification,
//! explicit user control socket, and thin control CLI.

use std::collections::HashMap;
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::AsFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{UnixDatagram, UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitCode, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::Duration;

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::sockopt::socket_peercred;
use serde_json::{Value, json};
use skynet_protocol::{SessionMode, Target, TargetKind};
use skynetd::accessibility::{AtspiProvider, ZbusAtspiClient};
use skynetd::context::{ContextProvider, HyprlandContext};
use skynetd::input::NativeInput;
use skynetd::server::DAEMON_DIR_NAME;
use skynetd::service::{
    DEFAULT_CAPTURE_MAX_WIDTH, DaemonService, HyprlandTargetResolver, LogindEvent, ServiceConfig,
    WaylandServiceCapture,
};
use skynetd::stop;
use skynetd::stop::{StopSource, bind_private_unix_listener, effective_uid};
use zbus::message::Type as MessageType;
use zbus::{Connection, MatchRule, MessageStream, OwnedObjectPath, OwnedVariant, block_on};

fn next_message(stream: &mut MessageStream) -> Option<zbus::Result<zbus::Message>> {
    use zbus::export::futures_core::Stream;
    block_on(std::future::poll_fn(|cx| {
        std::pin::Pin::new(&mut *stream).poll_next(cx)
    }))
}

const DEFAULT_CONTROL_SOCKET_FILE: &str = "control.sock";

fn spawn_overlay(command: &mut Command) -> io::Result<Child> {
    let parent_pid = std::process::id();
    // SAFETY: The child uses only async-signal-safe calls before exec.
    unsafe {
        command.pre_exec(move || {
            let zero: libc::c_ulong = 0;
            if libc::signal(libc::SIGTERM, libc::SIG_DFL) == libc::SIG_ERR
                || libc::prctl(
                    libc::PR_SET_PDEATHSIG,
                    libc::SIGTERM as libc::c_ulong,
                    zero,
                    zero,
                    zero,
                ) != 0
            {
                return Err(io::Error::last_os_error());
            }
            // The parent may have died before prctl armed the signal.
            if libc::getppid() as u32 != parent_pid {
                return Err(io::Error::from_raw_os_error(libc::ESRCH));
            }
            Ok(())
        });
    }
    command.spawn()
}

static SIGNAL_RECEIVED: AtomicBool = AtomicBool::new(false);
static PANIC_RECEIVED: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_signal(_signal: libc::c_int) {
    SIGNAL_RECEIVED.store(true, Ordering::SeqCst);
}

fn install_signal_handlers() -> Result<(), String> {
    for signal in [libc::SIGTERM, libc::SIGINT, libc::SIGHUP] {
        // SAFETY: zeroed sigaction is initialized immediately below and the
        // handler only performs an async-signal-safe atomic store.
        let mut action: libc::sigaction = unsafe { std::mem::zeroed() };
        action.sa_sigaction = handle_signal as *const () as usize;
        action.sa_flags = 0;
        // SAFETY: valid signal number and initialized sigaction struct.
        if unsafe { libc::sigaction(signal, &action, std::ptr::null_mut()) } != 0 {
            return Err(format!(
                "sigaction({signal}) failed: {}",
                io::Error::last_os_error()
            ));
        }
    }
    Ok(())
}

fn install_panic_flag() {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        PANIC_RECEIVED.store(true, Ordering::SeqCst);
        previous(info);
    }));
}

fn sd_notify(state: &str) {
    let Some(socket) = std::env::var_os("NOTIFY_SOCKET") else {
        return;
    };
    let socket_text = socket.to_string_lossy();
    if socket_text.is_empty() {
        return;
    }
    let Ok(datagram) = UnixDatagram::unbound() else {
        return;
    };
    if let Some(abstract_name) = socket_text.strip_prefix('@') {
        if let Ok(address) =
            std::os::unix::net::SocketAddr::from_abstract_name(abstract_name.as_bytes())
        {
            let _ = datagram.send_to_addr(state.as_bytes(), &address);
        }
    } else if let Ok(address) = std::os::unix::net::SocketAddr::from_pathname(socket_text.as_ref())
    {
        let _ = datagram.send_to_addr(state.as_bytes(), &address);
    }
}

fn runtime_dir() -> Result<PathBuf, String> {
    std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .ok_or_else(|| "XDG_RUNTIME_DIR is not set".to_owned())
}

fn default_socket_path() -> Result<PathBuf, String> {
    Ok(runtime_dir()?.join(DAEMON_DIR_NAME).join("daemon.sock"))
}

fn default_control_socket_path() -> Result<PathBuf, String> {
    Ok(runtime_dir()?
        .join(DAEMON_DIR_NAME)
        .join(DEFAULT_CONTROL_SOCKET_FILE))
}

fn bind_control_listener(path: &Path) -> Result<UnixListener, String> {
    let listener =
        bind_private_unix_listener(path).map_err(|error| format!("bind control: {error}"))?;
    listener
        .set_nonblocking(true)
        .map_err(|error| format!("control nonblocking: {error}"))?;
    Ok(listener)
}

struct ControlGuard {
    path: PathBuf,
}

impl Drop for ControlGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn write_control_response(stream: &mut UnixStream, value: &Value) -> io::Result<()> {
    let mut bytes = serde_json::to_vec(value).map_err(io::Error::other)?;
    bytes.push(b'\n');
    stream.write_all(&bytes)?;
    stream.flush()
}

fn descriptor_sample() -> io::Result<Value> {
    // Count the inspection and control descriptors in both samples.
    let mut descriptors = 0;
    let mut image_fds = 0;
    for entry in fs::read_dir("/proc/self/fd")? {
        let target = match fs::read_link(entry?.path()) {
            Ok(target) => target,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error),
        };
        descriptors += 1;
        if let Some(extension) = target.extension().and_then(|extension| extension.to_str())
            && matches!(
                extension.to_ascii_lowercase().as_str(),
                "png" | "jpg" | "jpeg" | "webp" | "bmp" | "ppm" | "pnm" | "tiff"
            )
        {
            image_fds += 1;
        }
    }
    Ok(json!({"ok": true, "descriptors": descriptors, "image_fd_count": image_fds}))
}

fn handle_control_client(
    mut stream: UnixStream,
    service: DaemonService,
    isolated_test: bool,
) -> bool {
    let allowed_uid = effective_uid();
    let Ok(credentials) = socket_peercred(&stream) else {
        let _ = write_control_response(
            &mut stream,
            &json!({"ok": false, "error": "peer credentials unavailable"}),
        );
        return false;
    };
    if credentials.uid.as_raw() != allowed_uid {
        let _ = write_control_response(
            &mut stream,
            &json!({"ok": false, "error": "unauthorized peer uid"}),
        );
        return false;
    }
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let mut line = String::new();
    let mut reader = BufReader::new(&stream).take(4097);
    let read = match reader.read_line(&mut line) {
        Ok(0) | Err(_) => return false,
        Ok(read) => read,
    };
    if read > 4096 || !line.ends_with('\n') {
        let _ = write_control_response(
            &mut stream,
            &json!({"ok": false, "error": "control command exceeds 4 KiB limit"}),
        );
        return false;
    }
    let parts: Vec<&str> = line.split_whitespace().collect();
    let Some(command) = parts.first().copied() else {
        let _ = write_control_response(
            &mut stream,
            &json!({"ok": false, "error": "missing command"}),
        );
        return false;
    };
    let mut stop_after = false;
    let response = match command {
        "authorize-start" => {
            service.handle().authorize_session_start();
            json!({"ok": true, "command": "authorize-start", "authorized": true})
        }
        "end-session" => match parts.as_slice() {
            [_, id] => match service.handle().force_end_session(id) {
                Ok(()) => json!({"ok":true, "command":command, "session_id":id}),
                Err(error) => json!({"ok":false, "error":error}),
            },
            _ => json!({"ok":false, "error":"end-session requires one session id"}),
        },
        "delegate-app" | "revoke-app" => match parts.as_slice() {
            [_, class] => {
                let handle = service.handle();
                let result = if command == "delegate-app" {
                    handle.delegate_app(class)
                } else {
                    handle.revoke_app(class);
                    Ok(())
                };
                match result {
                    Ok(()) => json!({"ok":true, "command":command, "window_class":class}),
                    Err(error) => json!({"ok":false, "error":error}),
                }
            }
            _ => json!({"ok":false, "error":format!("{command} requires one window class")}),
        },
        "authorize-end" => {
            if let Some(session_id) = parts.get(1) {
                service.handle().authorize_session_end(*session_id);
                json!({"ok": true, "command": "authorize-end", "session_id": session_id})
            } else {
                json!({"ok": false, "error": "authorize-end requires a session id"})
            }
        }
        "authorize-rebind" => {
            if let Some(session_id) = parts.get(1) {
                service.handle().authorize_session_rebind(*session_id);
                json!({"ok": true, "command": "authorize-rebind", "session_id": session_id})
            } else {
                json!({"ok": false, "error": "authorize-rebind requires a session id"})
            }
        }
        "resume" => {
            let resumed = service.resume_after_user_review();
            json!({"ok": true, "command": "resume", "resumed": resumed})
        }
        "task-health" => match parts.as_slice() {
            [_, session, lease] => match service.handle().task_session_health(session, lease) {
                Ok(status) => json!({"ok":true,"command":command,"status":status}),
                Err(error) => json!({"ok":false,"error":error}),
            },
            _ => json!({"ok":false,"error":"invalid task health request"}),
        },
        "task-fence" => match parts.as_slice() {
            [_, session, lease, generation] => match generation.parse::<u64>() {
                Ok(generation) => match service.handle().fence_task(session, lease, generation) {
                    Ok(()) => json!({"ok":true,"command":command,"fenced":true}),
                    Err(error) => json!({"ok":false,"error":error}),
                },
                Err(_) => json!({"ok":false,"error":"invalid task generation"}),
            },
            _ => json!({"ok":false,"error":"invalid task fence request"}),
        },
        "status" => {
            let desktop_ready = service.handle().desktop_actionable();
            let paused = service.is_paused();
            let stopped = service.is_stopped();
            let actionable = desktop_ready && paused.is_none() && !stopped;
            json!({
                "running": true,
                "healthy": actionable,
                "active_connections": service.handle().active_connections(),
                "ok": true,
                "command": "status",
                "boot_epoch": service.boot_epoch(),
                "journal_dir": service.journal_dir(),
                "active_session_id": service.handle().active_session_id(),
                "bound": service.handle().has_bound_active_session(),
                "in_doubt_count": service.in_doubt_count(),
                "paused": paused,
                "desktop_actionable": actionable,
                "stopped": stopped,
            })
        }
        "test-fds" if isolated_test && parts.len() == 1 => descriptor_sample()
            .unwrap_or_else(|error| json!({"ok": false, "error": error.to_string()})),
        "stop" | "shutdown" => {
            stop_after = true;
            json!({"ok": true, "command": "stop", "stopping": true})
        }
        other => json!({"ok": false, "error": format!("unknown command {other:?}")}),
    };
    let _ = write_control_response(&mut stream, &response);
    if stop_after {
        service.stop_with_detail(StopSource::Cli, "control_stop");
    }
    false
}

fn spawn_control_thread(
    listener: UnixListener,
    path: PathBuf,
    service: DaemonService,
    isolated_test: bool,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let _guard = ControlGuard { path };
        loop {
            if service.is_stopped() {
                break;
            }
            let fd = listener.as_fd();
            let mut fds = [PollFd::new(&fd, PollFlags::IN)];
            let timeout = Timespec {
                tv_sec: 0,
                tv_nsec: 25_000_000,
            };
            match poll(&mut fds, Some(&timeout)) {
                Ok(0) => continue,
                Ok(_) => match listener.accept() {
                    Ok((stream, _)) => {
                        let client_service = service.clone();
                        let _ = thread::spawn(move || {
                            handle_control_client(stream, client_service, isolated_test);
                        });
                    }
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => continue,
                    Err(_) => break,
                },
                Err(_) => break,
            }
        }
    })
}

fn spawn_signal_monitor(service: DaemonService) {
    thread::spawn(move || {
        loop {
            if PANIC_RECEIVED.load(Ordering::SeqCst) {
                service.stop_with_detail(StopSource::Cli, "panic");
                break;
            }
            if SIGNAL_RECEIVED.load(Ordering::SeqCst) {
                service.stop_with_detail(StopSource::Cli, "signal");
                break;
            }
            if service.is_stopped() {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
    });
}

const LOGIND_DEST: &str = "org.freedesktop.login1";
const LOGIND_MANAGER_PATH: &str = "/org/freedesktop/login1";
const LOGIND_MANAGER_IFACE: &str = "org.freedesktop.login1.Manager";
const LOGIND_SESSION_IFACE: &str = "org.freedesktop.login1.Session";
const LOGIND_SEAT_IFACE: &str = "org.freedesktop.login1.Seat";
const DBUS_PROPS_IFACE: &str = "org.freedesktop.DBus.Properties";

fn get_dbus_property(
    conn: &Connection,
    path: &str,
    interface: &str,
    property: &str,
) -> Result<OwnedVariant, String> {
    let reply = block_on(conn.call_method(
        Some(LOGIND_DEST),
        path,
        Some(DBUS_PROPS_IFACE),
        "Get",
        &(interface, property),
    ))
    .map_err(|error| format!("logind Get {interface}.{property}: {error}"))?;
    reply
        .body()
        .deserialize::<OwnedVariant>()
        .map_err(|error| format!("logind decode {interface}.{property}: {error}"))
}

fn resolve_logind_session(conn: &Connection) -> Result<(String, String), String> {
    let reply = if let Some(session_id) = std::env::var("XDG_SESSION_ID")
        .ok()
        .filter(|value| !value.is_empty())
    {
        block_on(conn.call_method(
            Some(LOGIND_DEST),
            LOGIND_MANAGER_PATH,
            Some(LOGIND_MANAGER_IFACE),
            "GetSession",
            &(session_id.as_str(),),
        ))
    } else {
        block_on(conn.call_method(
            Some(LOGIND_DEST),
            LOGIND_MANAGER_PATH,
            Some(LOGIND_MANAGER_IFACE),
            "GetSessionByPID",
            &(std::process::id(),),
        ))
    }
    .map_err(|error| format!("logind resolve session: {error}"))?;
    let path: OwnedObjectPath = reply
        .body()
        .deserialize()
        .map_err(|error| format!("logind session path: {error}"))?;
    let path_str = path.to_string();
    let id_value = get_dbus_property(conn, &path_str, LOGIND_SESSION_IFACE, "Id")?;
    let id = String::try_from(id_value).map_err(|error| format!("logind session Id: {error}"))?;
    Ok((id, path_str))
}

fn desktop_actionable(conn: &Connection, id: &str, path: &str, vt: u32, seat: &str) -> bool {
    let property = |name| get_dbus_property(conn, path, LOGIND_SESSION_IFACE, name).ok();
    property("User")
        .and_then(|v| <(u32, OwnedObjectPath)>::try_from(v).ok())
        .is_some_and(|(uid, _)| uid == effective_uid())
        && property("Remote").and_then(|v| bool::try_from(v).ok()) == Some(false)
        && property("Class")
            .and_then(|v| String::try_from(v).ok())
            .as_deref()
            == Some("user")
        && property("Type")
            .and_then(|v| String::try_from(v).ok())
            .as_deref()
            == Some("wayland")
        && property("Id")
            .and_then(|v| String::try_from(v).ok())
            .as_deref()
            == Some(id)
        && property("VTNr").and_then(|v| u32::try_from(v).ok()) == Some(vt)
        && property("Active").and_then(|v| bool::try_from(v).ok()) == Some(true)
        && get_dbus_property(conn, seat, LOGIND_SEAT_IFACE, "ActiveSession")
            .ok()
            .and_then(|v| <(String, OwnedObjectPath)>::try_from(v).ok())
            .is_some_and(|(active_id, active_path)| active_id == id && active_path.as_str() == path)
        && property("LockedHint").and_then(|v| bool::try_from(v).ok()) == Some(false)
        && get_dbus_property(
            conn,
            LOGIND_MANAGER_PATH,
            LOGIND_MANAGER_IFACE,
            "PreparingForSleep",
        )
        .ok()
        .and_then(|v| bool::try_from(v).ok())
            == Some(false)
}

fn run_logind_session(
    service: &DaemonService,
    pinned: &mut Option<(String, String, u32, String)>,
) -> Result<(), String> {
    let conn =
        block_on(Connection::system()).map_err(|error| format!("logind system bus: {error}"))?;
    let (session_id, session_path) = resolve_logind_session(&conn)?;
    let seat_path = get_dbus_property(&conn, &session_path, LOGIND_SESSION_IFACE, "Seat")
        .ok()
        .and_then(|value| <(String, OwnedObjectPath)>::try_from(value).ok())
        .filter(|(id, _)| !id.is_empty())
        .map(|(_, path)| path.to_string())
        .ok_or("missing logind seat")?;
    let vtnr = get_dbus_property(&conn, &session_path, LOGIND_SESSION_IFACE, "VTNr")
        .ok()
        .and_then(|value| u32::try_from(value).ok())
        .filter(|vt| *vt != 0)
        .ok_or("missing logind VT")?;
    let identity = (
        session_id.clone(),
        session_path.clone(),
        vtnr,
        seat_path.clone(),
    );
    if pinned.get_or_insert_with(|| identity.clone()) != &identity {
        return Err("logind session, seat or VT changed".into());
    }
    service.set_expected_vt(Some(vtnr));

    // Subscribe before reading initial state so no transition slips between read and watch.
    let rule = MatchRule::builder()
        .msg_type(MessageType::Signal)
        .sender(LOGIND_DEST)
        .build()
        .map_err(|error| format!("logind match sender: {error}"))?;
    let mut iterator = block_on(MessageStream::for_match_rule(
        rule,
        &conn,
        std::num::NonZeroUsize::new(64),
    ))
    .map_err(|error| format!("logind match rule: {error}"))?;

    let initial_locked = bool::try_from(get_dbus_property(
        &conn,
        &session_path,
        LOGIND_SESSION_IFACE,
        "LockedHint",
    )?)
    .map_err(|error| format!("logind LockedHint: {error}"))?;

    let initial_active = bool::try_from(get_dbus_property(
        &conn,
        &session_path,
        LOGIND_SESSION_IFACE,
        "Active",
    )?)
    .map_err(|error| format!("logind Active: {error}"))?;
    let sleeping = bool::try_from(get_dbus_property(
        &conn,
        LOGIND_MANAGER_PATH,
        LOGIND_MANAGER_IFACE,
        "PreparingForSleep",
    )?)
    .map_err(|error| format!("logind PreparingForSleep: {error}"))?;
    let probe_conn = conn.clone();
    service.apply_logind_event(LogindEvent::PrepareForSleep(sleeping));
    service.apply_logind_event(LogindEvent::SessionActive(initial_active));
    service.apply_logind_event(LogindEvent::LockChanged(initial_locked));
    service.handle().set_desktop_check(move || {
        desktop_actionable(
            &probe_conn,
            &identity.0,
            &identity.1,
            identity.2,
            &identity.3,
        )
    });

    while let Some(message) = next_message(&mut iterator) {
        if service.is_stopped() {
            return Ok(());
        }
        let message = message.map_err(|error| format!("logind signal error: {error}"))?;
        let header = message.header();
        let path = header.path().map(|p| p.as_str()).unwrap_or("");
        let iface = header.interface().map(|i| i.as_str()).unwrap_or("");
        let member = header.member().map(|m| m.as_str()).unwrap_or("");
        match (iface, member) {
            (LOGIND_MANAGER_IFACE, "SessionRemoved") => {
                let (removed, _): (String, OwnedObjectPath) = message
                    .body()
                    .deserialize()
                    .map_err(|e| format!("invalid SessionRemoved: {e}"))?;
                if removed == session_id {
                    return Err("logind session removed".into());
                }
            }
            (LOGIND_MANAGER_IFACE, "PrepareForSleep") => {
                if let Ok(starting) = message.body().deserialize::<bool>() {
                    service.apply_logind_event(LogindEvent::PrepareForSleep(starting));
                }
            }
            (LOGIND_SESSION_IFACE, "Lock") if path == session_path => {
                service.apply_logind_event(LogindEvent::LockChanged(true));
            }
            (LOGIND_SESSION_IFACE, "Unlock") if path == session_path => {
                service.apply_logind_event(LogindEvent::LockChanged(false));
            }
            (DBUS_PROPS_IFACE, "PropertiesChanged") => {
                if let Ok((changed_iface, changed, invalidated)) =
                    message
                        .body()
                        .deserialize::<(String, HashMap<String, OwnedVariant>, Vec<String>)>()
                {
                    if path == session_path && changed_iface == LOGIND_SESSION_IFACE {
                        if invalidated.iter().any(|key| {
                            matches!(
                                key.as_str(),
                                "LockedHint" | "Active" | "VTNr" | "Id" | "Seat"
                            )
                        }) || changed.contains_key("Id")
                            || changed.contains_key("Seat")
                        {
                            return Err("logind session invalidated".into());
                        }
                        if let Some(value) = changed.get("VTNr") {
                            service.apply_logind_event(LogindEvent::ActiveVt(
                                u32::try_from(value.clone()).ok(),
                            ));
                        }
                        if let Some(value) = changed.get("LockedHint")
                            && let Ok(locked) = bool::try_from(value.clone())
                        {
                            service.apply_logind_event(LogindEvent::LockChanged(locked));
                        }
                        if let Some(value) = changed.get("Active")
                            && let Ok(active) = bool::try_from(value.clone())
                        {
                            service.apply_logind_event(LogindEvent::SessionActive(active));
                        }
                    } else if seat_path == path && changed_iface == LOGIND_SEAT_IFACE {
                        if invalidated.iter().any(|key| key == "ActiveSession") {
                            return Err("logind active session invalidated".into());
                        }
                        if let Some(value) = changed.get("ActiveSession") {
                            let (active_id, active_path) =
                                <(String, OwnedObjectPath)>::try_from(value.clone())
                                    .map_err(|_| "invalid logind active session")?;
                            service.apply_logind_event(LogindEvent::SessionActive(
                                active_id == session_id && active_path.as_str() == session_path,
                            ));
                        }
                    }
                }
            }
            _ => {}
        }
    }
    Err("logind signal stream closed".to_owned())
}

fn spawn_logind_monitor(service: DaemonService) {
    thread::spawn(move || {
        let mut pinned = None;
        while !service.is_stopped() {
            if let Err(reason) = run_logind_session(&service, &mut pinned) {
                if service.is_stopped() {
                    return;
                }
                service.handle().set_desktop_check(|| false);
                service.apply_logind_event(LogindEvent::Unavailable(reason));
                thread::sleep(Duration::from_millis(500));
            }
        }
    });
}

fn write_ready_file(path: &Path, value: &Value) -> Result<(), String> {
    let mut bytes = serde_json::to_vec_pretty(value).map_err(|error| error.to_string())?;
    bytes.push(b'\n');
    fs::write(path, bytes).map_err(|error| format!("write ready file {}: {error}", path.display()))
}

fn usage() -> String {
    "usage:\n  skynetd [serve] [--socket PATH] [--control-socket PATH] [--journal-dir PATH] \
     [--stop-socket PATH] [--mode strict|balanced|permissive] \
     [--target-window ADDRESS | --target-monitor NAME] \
     [--watchdog-timeout-ms MS] [--ready-file PATH] [--disable-logind]\n\
  skynetd authorize-start [--control-socket PATH]\n\
  skynetd end-session SESSION_ID [--control-socket PATH]\n\
  skynetd delegate-app WINDOW_CLASS [--control-socket PATH]\n\
  skynetd revoke-app WINDOW_CLASS [--control-socket PATH]\n\
  skynetd authorize-end SESSION_ID [--control-socket PATH]\n\
  skynetd authorize-rebind SESSION_ID [--control-socket PATH]\n\
  skynetd resume [--control-socket PATH]\n\
  skynetd status [--control-socket PATH]\n\
  skynetd stop [--control-socket PATH]"
        .to_owned()
}

fn control_request(socket_path: &Path, command: &str) -> Result<Value, String> {
    let mut stream =
        UnixStream::connect(socket_path).map_err(|error| format!("connect control: {error}"))?;
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .map_err(|error| error.to_string())?;
    stream
        .write_all(command.as_bytes())
        .and_then(|()| stream.write_all(b"\n"))
        .and_then(|()| stream.flush())
        .map_err(|error| format!("write control request: {error}"))?;
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    let read = reader
        .read_line(&mut line)
        .map_err(|error| format!("read control response: {error}"))?;
    if read == 0 {
        return Err("control connection closed without a response".to_owned());
    }
    serde_json::from_str(line.trim()).map_err(|error| format!("invalid control response: {error}"))
}

fn run_control_cli(args: &[String]) -> Option<Result<Value, String>> {
    let command = args.first()?.as_str();
    if !matches!(
        command,
        "authorize-start"
            | "authorize-end"
            | "end-session"
            | "delegate-app"
            | "revoke-app"
            | "authorize-rebind"
            | "resume"
            | "status"
            | "stop"
    ) {
        return None;
    }
    let mut control_socket: Option<PathBuf> = None;
    let mut positional: Vec<String> = Vec::new();
    let mut index = 1;
    while index < args.len() {
        match args[index].as_str() {
            "--control-socket" => {
                index += 1;
                let Some(value) = args.get(index) else {
                    return Some(Err("--control-socket requires a path".to_owned()));
                };
                control_socket = Some(PathBuf::from(value));
            }
            "-h" | "--help" => return Some(Err(String::new())),
            other if other.starts_with("--") => {
                return Some(Err(format!("unknown argument {other:?}")));
            }
            other => positional.push(other.to_owned()),
        }
        index += 1;
    }
    let needs_session = matches!(
        command,
        "authorize-end" | "end-session" | "authorize-rebind"
    );
    let line = if matches!(command, "delegate-app" | "revoke-app") {
        match positional.as_slice() {
            [class]
                if !class.is_empty()
                    && !class
                        .chars()
                        .any(|ch| ch.is_control() || ch.is_whitespace()) =>
            {
                format!("{command} {class}")
            }
            _ => return Some(Err(format!("{command} requires one window class"))),
        }
    } else if needs_session {
        let Some(session_id) = positional.first() else {
            return Some(Err(format!("{command} requires a session id")));
        };
        if command == "end-session"
            && (session_id.is_empty() || session_id.contains(char::is_whitespace))
        {
            return Some(Err("end-session requires one session id".to_owned()));
        }
        if positional.len() > 1 {
            return Some(Err(format!("{command} accepts one session id")));
        }
        format!("{command} {session_id}")
    } else {
        if !positional.is_empty() {
            return Some(Err(format!("{command} accepts no positional arguments")));
        }
        command.to_owned()
    };
    let socket = match control_socket.or_else(|| default_control_socket_path().ok()) {
        Some(path) => path,
        None => return Some(Err("XDG_RUNTIME_DIR is required".to_owned())),
    };
    Some(control_request(&socket, &line))
}

struct ServeOptions {
    socket: PathBuf,
    control_socket: PathBuf,
    journal_dir: Option<PathBuf>,
    stop_socket: Option<PathBuf>,
    mode: Option<SessionMode>,
    target_window: Option<String>,
    target_monitor: Option<String>,
    watchdog_timeout: Duration,
    ready_file: Option<PathBuf>,
    allowed_commands: Vec<(String, PathBuf)>,
    allowed_executables: Vec<String>,
    allowed_program_argv: Vec<(String, Vec<String>)>,
    disable_logind: bool,
}

fn parse_serve_options(args: &[String]) -> Result<ServeOptions, String> {
    let mut socket: Option<PathBuf> = None;
    let mut control_socket: Option<PathBuf> = None;
    let mut journal_dir: Option<PathBuf> = None;
    let mut stop_socket: Option<PathBuf> = None;
    let mut mode = None;
    let mut target_window: Option<String> = None;
    let mut target_monitor: Option<String> = None;
    let mut watchdog_timeout = skynetd::watchdog::DEFAULT_WATCHDOG_TIMEOUT;
    let mut ready_file: Option<PathBuf> = None;
    let mut allowed_commands: Vec<(String, PathBuf)> = Vec::new();
    let mut allowed_executables: Vec<String> = Vec::new();
    let mut allowed_program_argv: Vec<(String, Vec<String>)> = Vec::new();
    let mut disable_logind = false;
    let mut index = 0;
    if args.first().is_some_and(|arg| arg == "serve") {
        index = 1;
    }
    while index < args.len() {
        let arg = args[index].as_str();
        let value = |index: usize, name: &str| -> Result<String, String> {
            args.get(index + 1)
                .cloned()
                .ok_or_else(|| format!("{name} requires a value"))
        };
        match arg {
            "--socket" => {
                socket = Some(PathBuf::from(value(index, "--socket")?));
                index += 1;
            }
            "--control-socket" => {
                control_socket = Some(PathBuf::from(value(index, "--control-socket")?));
                index += 1;
            }
            "--journal-dir" => {
                journal_dir = Some(PathBuf::from(value(index, "--journal-dir")?));
                index += 1;
            }
            "--stop-socket" => {
                stop_socket = Some(PathBuf::from(value(index, "--stop-socket")?));
                index += 1;
            }
            "--mode" => {
                let raw = value(index, "--mode")?;
                mode = Some(
                    SessionMode::parse(&raw)
                        .ok_or_else(|| format!("unknown session mode {raw:?}"))?,
                );
                index += 1;
            }
            "--target-window" => {
                let address = value(index, "--target-window")?;
                if address.is_empty() {
                    return Err("--target-window requires a non-empty address".to_owned());
                }
                target_window = Some(address);
                index += 1;
            }
            "--target-monitor" => {
                let name = value(index, "--target-monitor")?;
                if name.is_empty() {
                    return Err("--target-monitor requires a non-empty connector".to_owned());
                }
                target_monitor = Some(name);
                index += 1;
            }
            "--watchdog-timeout-ms" => {
                let raw = value(index, "--watchdog-timeout-ms")?;
                let ms = raw.parse::<u64>().map_err(|_| {
                    format!("--watchdog-timeout-ms expects an integer, got {raw:?}")
                })?;
                if ms == 0 {
                    return Err("--watchdog-timeout-ms must be positive".to_owned());
                }
                watchdog_timeout = Duration::from_millis(ms);
                index += 1;
            }
            "--ready-file" => {
                ready_file = Some(PathBuf::from(value(index, "--ready-file")?));
                index += 1;
            }
            "--allowed-command" => {
                let raw = value(index, "--allowed-command")?;
                let Some((key, path)) = raw.split_once('=') else {
                    return Err("--allowed-command expects KEY=PATH".to_owned());
                };
                if key.is_empty() || path.is_empty() || !Path::new(path).is_absolute() {
                    return Err("--allowed-command expects KEY=/abs/path".to_owned());
                }
                allowed_commands.push((key.to_owned(), PathBuf::from(path)));
                index += 1;
            }
            "--allowed-executable" => {
                let raw = value(index, "--allowed-executable")?;
                if !Path::new(&raw).is_absolute() {
                    return Err("--allowed-executable requires an absolute path".to_owned());
                }
                allowed_executables.push(raw);
                index += 1;
            }
            "--allowed-program-json" => {
                let raw = value(index, "--allowed-program-json")?;
                let parsed: Value = serde_json::from_str(&raw)
                    .map_err(|e| format!("--allowed-program-json invalid JSON: {e}"))?;
                let exe = parsed
                    .get("executable")
                    .and_then(Value::as_str)
                    .filter(|s| Path::new(s).is_absolute() && !s.contains('\0'))
                    .ok_or_else(|| {
                        "--allowed-program-json requires absolute executable".to_owned()
                    })?;
                let argv = parsed
                    .get("argv")
                    .and_then(Value::as_array)
                    .filter(|a| !a.is_empty())
                    .ok_or_else(|| {
                        "--allowed-program-json requires non-empty argv array".to_owned()
                    })?
                    .iter()
                    .map(|v| {
                        v.as_str()
                            .filter(|s| !s.contains('\0'))
                            .map(str::to_owned)
                            .ok_or_else(|| {
                                "--allowed-program-json argv entries must be strings without NUL"
                                    .to_owned()
                            })
                    })
                    .collect::<Result<Vec<_>, _>>()?;
                allowed_program_argv.push((exe.to_owned(), argv));
                index += 1;
            }
            "--disable-logind" => {
                // Explicit opt-out for isolated test sessions without the system bus.
                // Production units must never pass this flag.
                disable_logind = true;
            }
            "-h" | "--help" => return Err(String::new()),
            other => return Err(format!("unknown argument {other:?}")),
        }
        index += 1;
    }
    if target_window.is_some() && target_monitor.is_some() {
        return Err("--target-window and --target-monitor are mutually exclusive".to_owned());
    }
    let socket = match socket {
        Some(path) => path,
        None => default_socket_path()?,
    };
    let control_socket = match control_socket {
        Some(path) => path,
        None => default_control_socket_path()?,
    };
    if stop_socket.is_none() {
        stop_socket = stop::default_socket_path().ok();
    }
    Ok(ServeOptions {
        socket,
        control_socket,
        journal_dir,
        stop_socket,
        mode,
        target_window,
        target_monitor,
        watchdog_timeout,
        ready_file,
        allowed_commands,
        allowed_executables,
        allowed_program_argv,
        disable_logind,
    })
}

fn resolve_target(options: &ServeOptions, context: &dyn ContextProvider) -> Result<Target, String> {
    if let Some(address) = &options.target_window {
        return Ok(Target {
            kind: TargetKind::Window,
            address: Some(address.clone()),
            connector: None,
            observation_seq: 0,
        });
    }
    if let Some(connector) = &options.target_monitor {
        return Ok(Target {
            kind: TargetKind::Monitor,
            address: None,
            connector: Some(connector.clone()),
            observation_seq: 0,
        });
    }
    let state = context
        .snapshot()
        .map_err(|error| format!("query compositor context: {error}"))?;
    if let Some(monitor) = state
        .monitors
        .iter()
        .find(|monitor| monitor.focused && !monitor.disabled)
        .or_else(|| state.monitors.iter().find(|monitor| !monitor.disabled))
    {
        return Ok(Target {
            kind: TargetKind::Monitor,
            address: None,
            connector: Some(monitor.name.clone()),
            observation_seq: 0,
        });
    }
    Err("no enabled monitor is available".to_owned())
}

fn run_serve(options: ServeOptions) -> Result<(), String> {
    install_panic_flag();
    install_signal_handlers()?;
    skynetd::hardening::apply_sensitive_hardening()
        .map_err(|error| format!("process hardening failed: {error}"))?;
    if options.disable_logind {
        let mapping = fs::read_to_string("/proc/self/uid_map").map_err(|e| e.to_string())?;
        let fields: Vec<_> = mapping.split_whitespace().collect();
        if effective_uid() != 1001
            || !matches!(fields.as_slice(), ["1001", _, "1"])
            || std::env::var_os("SKYNET_SESSION_MARKER").is_none()
        {
            return Err("--disable-logind requires an isolated test session".into());
        }
    }
    if std::env::var_os("SKYNET_REQUIRE_PRIVATE_NETWORK").is_some() {
        let devices = fs::read_to_string("/proc/self/net/dev")
            .map_err(|e| format!("cannot verify private network: {e}"))?;
        if !devices
            .lines()
            .skip(2)
            .map(|line| line.split_once(':').map(|(name, _)| name.trim()))
            .eq([Some("lo")])
        {
            return Err("skynetd.service requires a loopback-only network namespace".into());
        }
    }
    let network_policy = skynetd::policy::network::NetworkPolicy::from_env()
        .map_err(|error| format!("network policy configuration: {error}"))?;
    let user_config = std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|home| home.is_absolute())
        .map(|home| skynetd::adapters::UserConfig::load(&home.join(".config/skynet/config.yaml")))
        .transpose()
        .map_err(|error| format!("cannot load SkyNet config.yaml: {error}"))?
        .flatten()
        .unwrap_or_default();
    skynetd::policy::network::NetworkPolicy::boundary_for(
        user_config.network_policy().unwrap_or(network_policy),
        skynetd::policy::network::ProcessRole::Daemon,
    )
    .map_err(|error| format!("network policy enforcement: {error}"))?;
    skynetd::wayland::probe()
        .and_then(|capabilities| capabilities.require_native_input())
        .map_err(|error| format!("native input capability gate failed: {error}"))?;
    let context = HyprlandContext::from_env().map_err(|error| error.to_string())?;
    let events = context
        .subscribe()
        .map_err(|e| format!("Hyprland session events: {e}"))?;
    let monitor_context = context.clone();
    let target = resolve_target(&options, &context)?;
    let capture = WaylandServiceCapture::connect(context.clone())
        .map_err(|error| format!("native capture unavailable: {error}"))?;
    let resolver = Arc::new(HyprlandTargetResolver::new(context.clone()));
    let mut adapter_config =
        skynetd::adapters::AdapterConfig::from_environment(Some(context.clone()));
    user_config.apply(&mut adapter_config);
    for (key, path) in &options.allowed_commands {
        adapter_config.allowed_commands.insert(
            key.clone(),
            skynetd::adapters::ProgramSpec {
                executable: path.clone(),
                argv: Vec::new(),
            },
        );
    }
    for exe in &options.allowed_executables {
        adapter_config.allowed_executables.insert(exe.clone());
    }
    for (exe, argv) in &options.allowed_program_argv {
        adapter_config.allowed_executables.insert(exe.clone());
        adapter_config
            .program_argv
            .insert(exe.clone(), argv.clone());
    }
    // AdapterRegistry reapplies config.yaml denials after these CLI allowlist entries.
    let mut config = ServiceConfig::new(&options.socket);
    config.server.mode = options.mode.or(user_config.policy.mode).unwrap_or_default();
    config.server.policy = skynetd::policy::rules::production(
        &target,
        options.disable_logind && adapter_config.fixture_state_dir.is_some(),
    );
    if !options.disable_logind {
        // Only the isolated harness may override the confirmation process.
        config.server.surface_launcher = skynetd::confirmation::SurfaceLauncher::new(
            std::env::current_exe()
                .map_err(|error| error.to_string())?
                .with_file_name("skynet-overlay"),
        )
        .args(["--confirm-fd", "3"]);
        config.server.desktop_check = Some(Arc::new(|| false));
        config.server.model_socket = Some(runtime_dir()?.join(DAEMON_DIR_NAME).join("llama.sock"));
    }
    config.server.context_provider = Some(Arc::new(context.clone()));
    config.server.atspi_provider = Some(Arc::new(AtspiProvider::with_cache_ttl(
        Box::new(ZbusAtspiClient::new()),
        Duration::ZERO,
    )));
    config.journal_dir = options.journal_dir;
    config.watchdog_timeout = options.watchdog_timeout;
    let overlay_socket = options.socket.with_file_name("annotations.sock");
    let overlay_stop_socket = options.stop_socket.clone();
    config.server.annotation_socket = Some(overlay_socket.clone());
    config.stop_socket = options.stop_socket;
    config.capture_target = Some(target);
    config.capture_max_width = Some(
        user_config
            .capture
            .max_width
            .unwrap_or(DEFAULT_CAPTURE_MAX_WIDTH)
            .min(DEFAULT_CAPTURE_MAX_WIDTH),
    );
    if let Some(fps) = user_config.capture.max_fps {
        config.capture_max_fps = fps;
    }
    config.capture = Some(Box::new(capture));
    config.adapters = Some(skynetd::adapters::AdapterRegistry::new(adapter_config));
    config.input_factory = Some(Box::new(move || {
        NativeInput::connect(context)
            .map(|input| Box::new(input) as Box<dyn skynetd::input::InputBackend>)
            .map_err(|error| error.to_string())
    }));
    config.target_resolver = Some(resolver);
    let service = DaemonService::start(config).map_err(|error| error.to_string())?;
    service.watch_compositor(monitor_context, events);
    let control_listener = bind_control_listener(&options.control_socket)?;
    let control_thread = spawn_control_thread(
        control_listener,
        options.control_socket.clone(),
        service.clone(),
        options.disable_logind,
    );

    spawn_signal_monitor(service.clone());
    if !options.disable_logind {
        spawn_logind_monitor(service.clone());
    }

    if let Some(ready_file) = &options.ready_file {
        write_ready_file(
            ready_file,
            &json!({
                "ready": true,
                "pid": std::process::id(),
                "socket": options.socket,
                "control_socket": options.control_socket,
                "journal_dir": service.journal_dir(),
                "boot_epoch": service.boot_epoch(),
            }),
        )?;
    }
    let mut annotations = overlay_stop_socket.and_then(|stop_socket| {
        spawn_overlay(
            Command::new(
                std::env::current_exe()
                    .ok()?
                    .with_file_name("skynet-overlay"),
            )
            .arg("--socket")
            .arg(overlay_socket)
            .arg("--stop-socket")
            .arg(stop_socket)
            .env("GSK_RENDERER", "cairo")
            .stdin(Stdio::null())
            .stdout(Stdio::null()),
        )
        .ok()
    });
    sd_notify("READY=1");
    let result = service.serve();
    service.stop();
    if let Some(child) = &mut annotations {
        let _ = child.kill();
        let _ = child.wait();
    }
    sd_notify("STOPPING=1");
    let _ = control_thread.join();
    result.map_err(|error| error.to_string())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args == ["--restricted-terminal-fixture"] {
        return if skynetd::adapters::terminal::fixture_worker().is_ok() {
            ExitCode::SUCCESS
        } else {
            ExitCode::FAILURE
        };
    }
    if args == ["attest-hardening", "--json"] {
        return match skynetd::hardening::apply_sensitive_hardening() {
            Ok(attestation) => {
                let payload = json!({
                    "ok": true,
                    "dumpable": attestation.dumpable,
                    "rlimit_core_soft": attestation.rlimit_core_soft,
                    "rlimit_core_hard": attestation.rlimit_core_hard,
                    "memlock_soft": attestation.memlock_soft,
                    "memlock_hard": attestation.memlock_hard,
                    "sensitive_mlock_ok": attestation.sensitive_mlock_ok,
                });
                println!("{payload}");
                ExitCode::SUCCESS
            }
            Err(error) => {
                println!("{}", json!({"ok": false, "error": error.to_string()}));
                ExitCode::FAILURE
            }
        };
    }
    if let Some(result) = run_control_cli(&args) {
        return match result {
            Ok(value) => {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&value).unwrap_or_else(|_| "{}".to_owned())
                );
                if value.get("ok").and_then(Value::as_bool) == Some(true) {
                    ExitCode::SUCCESS
                } else {
                    ExitCode::from(1)
                }
            }
            Err(message) => {
                if message.is_empty() {
                    println!("{}", usage());
                    ExitCode::SUCCESS
                } else {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({"ok": false, "error": message}))
                            .unwrap_or_default()
                    );
                    ExitCode::from(2)
                }
            }
        };
    }
    let options = match parse_serve_options(&args) {
        Ok(options) => options,
        Err(message) => {
            if message.is_empty() {
                println!("{}", usage());
                return ExitCode::SUCCESS;
            }
            eprintln!("skynetd: {message}");
            eprintln!("{}", usage());
            return ExitCode::from(2);
        }
    };
    match run_serve(options) {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("skynetd: {message}");
            ExitCode::from(1)
        }
    }
}

#[test]
fn overlay_exits_when_its_spawning_thread_dies() {
    use std::os::unix::process::ExitStatusExt;
    use std::time::Instant;

    // Linux delivers the parent-death signal when the creating thread exits.
    let mut child = thread::spawn(|| spawn_overlay(Command::new("sleep").arg("30")).unwrap())
        .join()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(1);
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            assert_eq!(status.signal(), Some(libc::SIGTERM));
            break;
        }
        if Instant::now() >= deadline {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("overlay survived the death of its spawning thread");
        }
        thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn status_requires_an_actionable_desktop_and_a_running_unpaused_service() {
    let dir = std::env::temp_dir().join(format!("skynetd-status-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let mut config = ServiceConfig::new(dir.join("daemon.sock"));
    config.journal_dir = Some(dir.join("journal"));
    let service = DaemonService::start(config).unwrap();
    service.handle().set_desktop_check(|| true);
    let control = |command: &str| {
        let (mut client, server) = UnixStream::pair().unwrap();
        writeln!(client, "{command}").unwrap();
        handle_control_client(server, service.clone(), false);
        serde_json::from_reader::<_, Value>(client).unwrap()
    };
    let status = || control("status");

    assert_eq!(status()["desktop_actionable"], true);
    assert_eq!(control("test-fds")["ok"], false);
    assert_eq!(
        control("delegate-app Fixture")["error"],
        "no active, unpaused session"
    );
    assert_eq!(control("revoke-app Fixture")["window_class"], "Fixture");
    assert_eq!(control("delegate-app Fixture extra")["ok"], false);
    service.notify_lock(true);
    let locked = status();
    service.stop();
    let stopped = status();
    fs::remove_dir_all(dir).unwrap();

    assert_eq!(locked["paused"], "lock");
    assert_eq!(locked["desktop_actionable"], false);
    assert_eq!(stopped["stopped"], true);
    assert_eq!(stopped["desktop_actionable"], false);
}

#[test]
fn desktop_default_target_uses_enabled_monitor_even_with_active_window() {
    use skynetd::context::CompositorState;
    struct Desktop(bool, bool);
    impl ContextProvider for Desktop {
        fn snapshot(&self) -> Result<CompositorState, String> {
            let monitors = json!([
                {"id":0,"name":"first","width":800,"height":600,"disabled":self.1,"focused":false},
                {"id":1,"name":"second","width":800,"height":600,"disabled":self.1,"focused":self.0}
            ]);
            CompositorState::from_hyprctl_with_active(
                "[]",
                &monitors.to_string(),
                None,
                Some(r#"{"address":"0xabc","class":"foot"}"#),
            )
            .map_err(|e| e.to_string())
        }
    }
    let mut opts = parse_serve_options(&[
        "--socket".into(),
        "daemon.sock".into(),
        "--control-socket".into(),
        "control.sock".into(),
    ])
    .unwrap();
    for (focused, name) in [(true, "second"), (false, "first")] {
        let target = resolve_target(&opts, &Desktop(focused, false)).unwrap();
        assert_eq!(target.kind, TargetKind::Monitor);
        assert_eq!(target.connector.as_deref(), Some(name));
        assert!(target.address.is_none());
    }
    let disabled = Desktop(true, true);
    assert!(resolve_target(&opts, &disabled).is_err());
    opts.target_monitor = Some("external".into());
    assert_eq!(
        resolve_target(&opts, &disabled).unwrap().connector,
        opts.target_monitor
    );
    opts.target_monitor = None;
    opts.target_window = Some("0xdef".into());
    assert_eq!(
        resolve_target(&opts, &disabled).unwrap().address,
        opts.target_window
    );
}
