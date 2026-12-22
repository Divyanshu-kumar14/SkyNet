//! `skynetd` entry point: native-only daemon lifecycle, systemd notification,
//! explicit user control socket, and thin control CLI.

use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::AsFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixDatagram, UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::Duration;

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::sockopt::socket_peercred;
use serde_json::{Value, json};
use skynet_protocol::{SessionMode, Target, TargetKind};
use skynetd::accessibility::{AtspiProvider, ZbusAtspiClient};
use skynetd::context::{HyprlandContext, HyprlandEvent};
use skynetd::input::NativeInput;
use skynetd::server::DAEMON_DIR_NAME;
use skynetd::service::{
    DEFAULT_CAPTURE_MAX_WIDTH, DaemonService, HyprlandTargetResolver, ServiceConfig,
    WaylandServiceCapture,
};
use skynetd::stop;
use skynetd::stop::StopSource;

const DEFAULT_CONTROL_SOCKET_FILE: &str = "control.sock";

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

fn effective_uid() -> u32 {
    fs::metadata("/proc/self")
        .map(|metadata| metadata.uid())
        .unwrap_or(u32::MAX)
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
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        builder
            .create(parent)
            .map_err(|error| format!("create control directory: {error}"))?;
        let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    }
    if let Ok(metadata) = fs::symlink_metadata(path) {
        if !metadata.file_type().is_socket() {
            return Err(format!(
                "control socket path {} exists and is not a socket",
                path.display()
            ));
        }
        if metadata.uid() != effective_uid() {
            return Err(format!(
                "control socket {} is owned by another uid",
                path.display()
            ));
        }
        match UnixStream::connect(path) {
            Ok(_) => {
                return Err(format!(
                    "control socket {} is already served",
                    path.display()
                ));
            }
            Err(_) => {
                fs::remove_file(path).map_err(|error| format!("remove stale socket: {error}"))?;
            }
        }
    }
    let listener = UnixListener::bind(path).map_err(|error| format!("bind control: {error}"))?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))
        .map_err(|error| format!("control socket permissions: {error}"))?;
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

fn handle_control_client(mut stream: UnixStream, service: DaemonService) -> bool {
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
        "status" => json!({
            "ok": true,
            "command": "status",
            "boot_epoch": service.boot_epoch(),
            "journal_dir": service.journal_dir(),
            "active_session_id": service.handle().active_session_id(),
            "paused": service.is_paused(),
            "stopped": service.is_stopped(),
        }),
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
                            handle_control_client(stream, client_service);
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

fn spawn_lock_monitor(context: HyprlandContext, service: DaemonService) {
    thread::spawn(move || {
        while !service.is_stopped() {
            let Ok(mut stream) = context.subscribe() else {
                thread::sleep(Duration::from_millis(200));
                continue;
            };
            loop {
                if service.is_stopped() {
                    return;
                }
                match stream.read_available() {
                    Ok(events) => {
                        for event in events {
                            if let HyprlandEvent::Other { name, .. } = event {
                                if name.eq_ignore_ascii_case("lock") {
                                    service.notify_lock(true);
                                } else if name.eq_ignore_ascii_case("unlock") {
                                    service.notify_lock(false);
                                } else if name.eq_ignore_ascii_case("suspend") {
                                    service.notify_suspend();
                                }
                            }
                        }
                    }
                    Err(_) => break,
                }
                thread::sleep(Duration::from_millis(50));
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
     [--watchdog-timeout-ms MS] [--ready-file PATH]\n\
  skynetd authorize-start [--control-socket PATH]\n\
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
        "authorize-start" | "authorize-end" | "authorize-rebind" | "resume" | "status" | "stop"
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
    let needs_session = matches!(command, "authorize-end" | "authorize-rebind");
    let line = if needs_session {
        let Some(session_id) = positional.first() else {
            return Some(Err(format!("{command} requires a session id")));
        };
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
    mode: SessionMode,
    target_window: Option<String>,
    target_monitor: Option<String>,
    watchdog_timeout: Duration,
    ready_file: Option<PathBuf>,
    allowed_commands: Vec<(String, PathBuf)>,
    allowed_executables: Vec<String>,
}

fn parse_serve_options(args: &[String]) -> Result<ServeOptions, String> {
    let mut socket: Option<PathBuf> = None;
    let mut control_socket: Option<PathBuf> = None;
    let mut journal_dir: Option<PathBuf> = None;
    let mut stop_socket: Option<PathBuf> = None;
    let mut mode = SessionMode::Balanced;
    let mut target_window: Option<String> = None;
    let mut target_monitor: Option<String> = None;
    let mut watchdog_timeout = skynetd::watchdog::DEFAULT_WATCHDOG_TIMEOUT;
    let mut ready_file: Option<PathBuf> = None;
    let mut allowed_commands: Vec<(String, PathBuf)> = Vec::new();
    let mut allowed_executables: Vec<String> = Vec::new();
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
                mode = SessionMode::parse(&raw)
                    .ok_or_else(|| format!("unknown session mode {raw:?}"))?;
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
    })
}

fn resolve_target(options: &ServeOptions, context: &HyprlandContext) -> Result<Target, String> {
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
        .query_state()
        .map_err(|error| format!("query compositor context: {error}"))?;
    if let Some(active) = state.active_window.as_ref()
        && !active.address.is_empty()
    {
        return Ok(Target {
            kind: TargetKind::Window,
            address: Some(active.address.clone()),
            connector: None,
            observation_seq: 0,
        });
    }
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
    Err("no focused window or enabled monitor is available".to_owned())
}

fn run_serve(options: ServeOptions) -> Result<(), String> {
    install_panic_flag();
    install_signal_handlers()?;
    skynetd::wayland::probe()
        .and_then(|capabilities| capabilities.require_native_input())
        .map_err(|error| format!("native input capability gate failed: {error}"))?;
    let context = HyprlandContext::from_env().map_err(|error| error.to_string())?;
    let target = resolve_target(&options, &context)?;
    let capture = WaylandServiceCapture::connect(context.clone())
        .map_err(|error| format!("native capture unavailable: {error}"))?;
    let lock_context = context.clone();
    let resolver = Arc::new(HyprlandTargetResolver::new(context.clone()));
    let mut adapter_config =
        skynetd::adapters::AdapterConfig::from_environment(Some(context.clone()));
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
    let mut config = ServiceConfig::new(&options.socket);
    config.server.mode = options.mode;
    config.server.context_provider = Some(Arc::new(context.clone()));
    config.server.atspi_provider = Some(Arc::new(AtspiProvider::new(Box::new(
        ZbusAtspiClient::new(),
    ))));
    config.journal_dir = options.journal_dir;
    config.watchdog_timeout = options.watchdog_timeout;
    config.stop_socket = options.stop_socket;
    config.capture_target = Some(target);
    config.capture_max_width = Some(DEFAULT_CAPTURE_MAX_WIDTH);
    config.capture = Some(Box::new(capture));
    config.adapters = Some(skynetd::adapters::AdapterRegistry::new(adapter_config));
    config.input_factory = Some(Box::new(move || {
        NativeInput::connect(context)
            .map(|input| Box::new(input) as Box<dyn skynetd::input::InputBackend>)
            .map_err(|error| error.to_string())
    }));
    config.target_resolver = Some(resolver);
    let service = DaemonService::start(config).map_err(|error| error.to_string())?;
    let control_listener = bind_control_listener(&options.control_socket)?;
    let control_thread = spawn_control_thread(
        control_listener,
        options.control_socket.clone(),
        service.clone(),
    );

    spawn_signal_monitor(service.clone());
    spawn_lock_monitor(lock_context, service.clone());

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
    sd_notify("READY=1");
    let result = service.serve();
    service.stop();
    sd_notify("STOPPING=1");
    let _ = control_thread.join();
    result.map_err(|error| error.to_string())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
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
