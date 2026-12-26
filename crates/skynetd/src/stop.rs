//! Global stop registration, local control socket, and stop subscriptions.
//!
//! The stop service registers `skynet:stop` through
//! `hyprland_global_shortcuts_manager_v1`, accepts a small newline-delimited
//! JSON protocol on a local Unix socket, and broadcasts stop events to
//! subscribers (input execution, overlay clear, and future daemon lifecycle
//! integration in Tasks 7–8). In-process cleanup alone cannot handle `SIGKILL`;
//! compositor resource teardown and an independent input supervisor are tested
//! alongside this module.

use std::fmt;
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::AsFd;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::net::sockopt::socket_peercred;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use skynet_protocol::wire::parse_json_bounded;
use wayland_client::globals::{GlobalListContents, registry_queue_init};
use wayland_client::protocol::wl_registry;
use wayland_client::{Connection, Dispatch, EventQueue, Proxy, QueueHandle};

use crate::wayland::protocols::hyprland_global_shortcuts::{
    hyprland_global_shortcut_v1, hyprland_global_shortcuts_manager_v1,
};

/// Protocol app ID registered for the global stop shortcut.
pub const STOP_APP_ID: &str = "skynet";
/// Protocol shortcut ID registered for the global stop shortcut.
pub const STOP_SHORTCUT_ID: &str = "stop";
/// User-facing description of what the shortcut does.
pub const STOP_DESCRIPTION: &str = "Stop SkyNet";
/// User-facing description of the fixture binding trigger.
pub const STOP_TRIGGER_DESCRIPTION: &str = "SUPER+SHIFT+SPACE";
/// Environment override for the default local control socket path.
pub const STOP_SOCKET_ENV: &str = "SKYNET_STOP_SOCKET";
/// Default socket filename under `XDG_RUNTIME_DIR`.
pub const STOP_SOCKET_FILE: &str = "skynet-stop.sock";
/// Maximum line size accepted on local control and supervisor sockets (4 KiB).
pub const MAX_CONTROL_LINE_BYTES: usize = 4 * 1024;
/// Maximum queued output bytes buffered for a single stop subscriber (64 KiB).
pub const MAX_SUBSCRIBER_OUTPUT_BYTES: usize = 64 * 1024;
/// Maximum time a client may hold an incomplete line open on a control socket.
pub const CONTROL_READ_TIMEOUT: Duration = Duration::from_secs(2);

/// Errors from stop registration, control protocol, and subscriptions.
#[derive(Debug)]
pub enum StopError {
    Io(io::Error),
    Wayland(String),
    MissingProtocol(&'static str),
    Protocol(String),
    Environment(&'static str),
}

impl fmt::Display for StopError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => write!(formatter, "io error: {error}"),
            Self::Wayland(message) => write!(formatter, "wayland error: {message}"),
            Self::MissingProtocol(name) => {
                write!(formatter, "compositor does not advertise {name}")
            }
            Self::Protocol(message) => write!(formatter, "protocol error: {message}"),
            Self::Environment(name) => {
                write!(formatter, "required environment variable {name} is not set")
            }
        }
    }
}

impl std::error::Error for StopError {}

impl From<io::Error> for StopError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl From<serde_json::Error> for StopError {
    fn from(error: serde_json::Error) -> Self {
        Self::Protocol(format!("invalid JSON: {error}"))
    }
}

/// The source that requested a stop.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StopSource {
    GlobalShortcut,
    Cli,
    AgentDisconnect,
    Watchdog,
    Lock,
}

impl StopSource {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::GlobalShortcut => "global_shortcut",
            Self::Cli => "cli",
            Self::AgentDisconnect => "agent_disconnect",
            Self::Watchdog => "watchdog",
            Self::Lock => "lock",
        }
    }
}

/// One broadcast stop event.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StopEvent {
    pub seq: u64,
    pub source: StopSource,
    pub unix_ns: u64,
}

impl StopEvent {
    pub fn to_line(&self) -> Value {
        json!({
            "event": "stop",
            "seq": self.seq,
            "source": self.source,
            "unix_ns": self.unix_ns,
        })
    }
}

/// Current wall-clock timestamp in Unix nanoseconds (CLOCK_REALTIME).
pub fn unix_now_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos() as u64)
        .unwrap_or(0)
}

/// Resolve the local control socket path from the environment.
pub fn default_socket_path() -> Result<PathBuf, StopError> {
    if let Some(value) = std::env::var_os(STOP_SOCKET_ENV)
        && !value.is_empty()
    {
        return Ok(PathBuf::from(value));
    }
    let runtime = std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .ok_or(StopError::Environment("XDG_RUNTIME_DIR"))?;
    Ok(PathBuf::from(runtime).join(STOP_SOCKET_FILE))
}

/// Send one control request and return the first response line.
pub fn control_request(socket_path: &Path, command: &Value) -> Result<Value, StopError> {
    let mut stream = UnixStream::connect(socket_path)?;
    check_peer_uid(&stream, effective_uid())?;
    stream.set_read_timeout(Some(std::time::Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(std::time::Duration::from_secs(5)))?;
    let line = serde_json::to_string(command)?;
    stream.write_all(line.as_bytes())?;
    stream.write_all(b"\n")?;
    stream.flush()?;
    let mut reader = BufReader::new(stream);
    read_json_line(&mut reader)
}

fn read_json_line(reader: &mut impl BufRead) -> Result<Value, StopError> {
    let line = read_bounded_line(reader, MAX_CONTROL_LINE_BYTES)?
        .ok_or_else(|| StopError::Protocol("control connection closed".to_owned()))?;
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err(StopError::Protocol("empty control response".to_owned()));
    }
    parse_json_bounded(trimmed).map_err(|error| StopError::Protocol(error.message))
}

/// A persistent stop-event subscription over the local control socket.
pub struct StopSubscription {
    reader: BufReader<StopStream>,
}

struct StopStream {
    socket: UnixStream,
    deadline: Option<Instant>,
}

impl Read for StopStream {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if let Some(deadline) = self.deadline {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(io::ErrorKind::TimedOut.into());
            }
            self.socket.set_read_timeout(Some(remaining))?;
        }
        self.socket.read(buffer)
    }
}

impl StopSubscription {
    /// Connect and subscribe; succeeds only after the service acknowledges.
    pub fn connect(socket_path: &Path) -> Result<Self, StopError> {
        let mut stream = UnixStream::connect(socket_path)?;
        check_peer_uid(&stream, effective_uid())?;
        stream.set_write_timeout(Some(std::time::Duration::from_secs(5)))?;
        let line = serde_json::to_string(&json!({"command": "subscribe"}))?;
        stream.write_all(line.as_bytes())?;
        stream.write_all(b"\n")?;
        stream.flush()?;
        let mut reader = BufReader::new(StopStream {
            socket: stream,
            deadline: Some(Instant::now() + CONTROL_READ_TIMEOUT),
        });
        let ack = read_json_line(&mut reader)?;
        if ack.get("ok").and_then(Value::as_bool) != Some(true)
            || ack.get("subscribed").and_then(Value::as_bool) != Some(true)
        {
            return Err(StopError::Protocol(format!(
                "subscription was rejected: {ack}"
            )));
        }
        reader.get_mut().deadline = None;
        reader.get_ref().socket.set_read_timeout(None)?;
        Ok(Self { reader })
    }

    /// Block until the next stop event arrives.
    pub fn next_event(&mut self) -> Result<StopEvent, StopError> {
        loop {
            if let Some(event) = self.read_event()? {
                return Ok(event);
            }
        }
    }

    fn read_event(&mut self) -> Result<Option<StopEvent>, StopError> {
        let line = read_bounded_line(&mut self.reader, MAX_CONTROL_LINE_BYTES)?
            .ok_or_else(|| StopError::Protocol("stop subscription closed".to_owned()))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            return Ok(None);
        }
        let value: Value =
            parse_json_bounded(trimmed).map_err(|error| StopError::Protocol(error.message))?;
        if value.get("event").and_then(Value::as_str) != Some("stop") {
            return Ok(None);
        }
        let seq = value
            .get("seq")
            .and_then(Value::as_u64)
            .ok_or_else(|| StopError::Protocol("stop event lacks seq".to_owned()))?;
        let unix_ns = value
            .get("unix_ns")
            .and_then(Value::as_u64)
            .ok_or_else(|| StopError::Protocol("stop event lacks unix_ns".to_owned()))?;
        let source_value = value
            .get("source")
            .cloned()
            .ok_or_else(|| StopError::Protocol("stop event lacks source".to_owned()))?;
        let source: StopSource = serde_json::from_value(source_value)?;
        Ok(Some(StopEvent {
            seq,
            source,
            unix_ns,
        }))
    }

    pub(crate) fn poll_event(&mut self, wait: Duration) -> Result<Option<StopEvent>, StopError> {
        if self.reader.buffer().is_empty() {
            let fd = self.reader.get_ref().socket.as_fd();
            let mut fds = [PollFd::new(&fd, PollFlags::IN)];
            let timeout = Timespec {
                tv_sec: i64::try_from(wait.as_secs()).unwrap_or(i64::MAX),
                tv_nsec: i64::from(wait.subsec_nanos()),
            };
            match poll(&mut fds, Some(&timeout)) {
                Ok(0) | Err(rustix::io::Errno::INTR) => return Ok(None),
                Ok(_) => {}
                Err(error) => return Err(io::Error::from(error).into()),
            }
        }
        self.reader.get_mut().deadline = Some(Instant::now() + CONTROL_READ_TIMEOUT);
        self.read_event()
    }
}

struct ShortcutWaylandState {
    pressed: Vec<u64>,
}

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for ShortcutWaylandState {
    fn event(
        _state: &mut Self,
        _proxy: &wl_registry::WlRegistry,
        _event: wl_registry::Event,
        _data: &GlobalListContents,
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<hyprland_global_shortcuts_manager_v1::HyprlandGlobalShortcutsManagerV1, ()>
    for ShortcutWaylandState
{
    fn event(
        _state: &mut Self,
        _proxy: &hyprland_global_shortcuts_manager_v1::HyprlandGlobalShortcutsManagerV1,
        _event: <hyprland_global_shortcuts_manager_v1::HyprlandGlobalShortcutsManagerV1 as Proxy>::Event,
        _data: &(),
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<hyprland_global_shortcut_v1::HyprlandGlobalShortcutV1, ()> for ShortcutWaylandState {
    fn event(
        state: &mut Self,
        _proxy: &hyprland_global_shortcut_v1::HyprlandGlobalShortcutV1,
        event: <hyprland_global_shortcut_v1::HyprlandGlobalShortcutV1 as Proxy>::Event,
        _data: &(),
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        use hyprland_global_shortcut_v1::Event;
        match event {
            Event::Pressed {
                tv_sec_hi,
                tv_sec_lo,
                tv_nsec,
            } => {
                let seconds = (u64::from(tv_sec_hi) << 32) | u64::from(tv_sec_lo);
                state.pressed.push(
                    seconds
                        .saturating_mul(1_000_000_000)
                        .saturating_add(u64::from(tv_nsec)),
                );
            }
            Event::Released { .. } => {}
        }
    }
}

struct StopWayland {
    connection: Connection,
    queue: EventQueue<ShortcutWaylandState>,
    state: ShortcutWaylandState,
    _qh: QueueHandle<ShortcutWaylandState>,
    _manager: hyprland_global_shortcuts_manager_v1::HyprlandGlobalShortcutsManagerV1,
    _shortcut: hyprland_global_shortcut_v1::HyprlandGlobalShortcutV1,
}

impl StopWayland {
    fn connect() -> Result<Self, StopError> {
        let connection = Connection::connect_to_env()
            .map_err(|error| StopError::Wayland(format!("connect: {error}")))?;
        let (globals, mut queue) = registry_queue_init::<ShortcutWaylandState>(&connection)
            .map_err(|error| StopError::Wayland(format!("registry: {error}")))?;
        let qh = queue.handle();
        let manager = globals
            .bind::<hyprland_global_shortcuts_manager_v1::HyprlandGlobalShortcutsManagerV1, _, _>(
                &qh,
                1..=1,
                (),
            )
            .map_err(|_| StopError::MissingProtocol("hyprland_global_shortcuts_manager_v1"))?;
        let shortcut = manager.register_shortcut(
            STOP_SHORTCUT_ID.to_owned(),
            STOP_APP_ID.to_owned(),
            STOP_DESCRIPTION.to_owned(),
            STOP_TRIGGER_DESCRIPTION.to_owned(),
            &qh,
            (),
        );
        connection
            .flush()
            .map_err(|error| StopError::Wayland(format!("flush: {error}")))?;
        let mut state = ShortcutWaylandState {
            pressed: Vec::new(),
        };
        queue
            .roundtrip(&mut state)
            .map_err(|error| StopError::Wayland(format!("roundtrip: {error}")))?;
        Ok(Self {
            connection,
            queue,
            state,
            _qh: qh,
            _manager: manager,
            _shortcut: shortcut,
        })
    }
}

struct ControlClient {
    stream: UnixStream,
    input: Vec<u8>,
    output: Vec<u8>,
    partial_since: Option<Instant>,
    subscribed: bool,
    dead: bool,
    close_after_write: bool,
}

impl ControlClient {
    fn new(stream: UnixStream) -> Result<Self, io::Error> {
        stream.set_nonblocking(true)?;
        Ok(Self {
            stream,
            input: Vec::new(),
            output: Vec::new(),
            partial_since: None,
            subscribed: false,
            dead: false,
            close_after_write: false,
        })
    }

    fn push_input(&mut self, bytes: &[u8]) {
        if self.input.len().saturating_add(bytes.len()) > MAX_CONTROL_LINE_BYTES {
            self.dead = true;
            self.input.clear();
            self.partial_since = None;
            return;
        }
        self.input.extend_from_slice(bytes);
        if !self.input.is_empty() && !self.input.contains(&b'\n') {
            self.partial_since.get_or_insert_with(Instant::now);
        }
    }

    fn enqueue(&mut self, value: &Value) {
        match serde_json::to_vec(value) {
            Ok(bytes) => {
                let needed = bytes.len().saturating_add(1);
                if self.output.len().saturating_add(needed) > MAX_SUBSCRIBER_OUTPUT_BYTES {
                    self.dead = true;
                    self.output.clear();
                    return;
                }
                self.output.extend_from_slice(&bytes);
                self.output.push(b'\n');
            }
            Err(_) => self.dead = true,
        }
    }

    fn take_lines(&mut self) -> Vec<String> {
        let mut lines = Vec::new();
        while let Some(position) = self.input.iter().position(|byte| *byte == b'\n') {
            let mut raw: Vec<u8> = self.input.drain(..=position).collect();
            raw.pop();
            while raw.last().is_some_and(|byte| *byte == b'\r') {
                raw.pop();
            }
            match String::from_utf8(raw) {
                Ok(line) if !line.trim().is_empty() => lines.push(line),
                Ok(_) => {}
                Err(_) => lines.push("\u{0}".to_owned()),
            }
        }
        if self.input.is_empty() {
            self.partial_since = None;
        } else {
            self.partial_since = Some(Instant::now());
        }
        lines
    }

    fn flush_output(&mut self) {
        while !self.output.is_empty() {
            match self.stream.write(&self.output) {
                Ok(0) => {
                    self.dead = true;
                    return;
                }
                Ok(written) => {
                    self.output.drain(..written);
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => return,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => {
                    self.dead = true;
                    return;
                }
            }
        }
    }
}

struct SocketGuard {
    path: PathBuf,
}

impl Drop for SocketGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

/// Bind a private (`0600`) Unix listener in a `0700` parent directory.
///
/// Unlinks an existing socket only when owned by the effective UID and probing
/// fails with `ConnectionRefused` or `NotFound` so a busy live socket is never
/// unlinked during a transient backlog error.
pub fn bind_private_unix_listener(path: &Path) -> io::Result<UnixListener> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        builder.create(parent)?;
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))?;
    }
    if let Ok(metadata) = fs::symlink_metadata(path) {
        if !metadata.file_type().is_socket() {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("socket path {} exists and is not a socket", path.display()),
            ));
        }
        if metadata.uid() != effective_uid() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("socket {} is owned by another uid", path.display()),
            ));
        }
        match UnixStream::connect(path) {
            Ok(_) => {
                return Err(io::Error::new(
                    io::ErrorKind::AddrInUse,
                    format!("socket {} is already served", path.display()),
                ));
            }
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::ConnectionRefused | io::ErrorKind::NotFound
                ) =>
            {
                if let Err(remove_error) = fs::remove_file(path)
                    && remove_error.kind() != io::ErrorKind::NotFound
                {
                    return Err(remove_error);
                }
            }
            Err(error) => {
                return Err(io::Error::new(
                    error.kind(),
                    format!("probe socket {}: {error}", path.display()),
                ));
            }
        }
    }
    let listener = UnixListener::bind(path)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
    Ok(listener)
}

/// Verify the connected Unix socket peer matches `allowed_uid` via `SO_PEERCRED`.
pub fn check_peer_uid(stream: &UnixStream, allowed_uid: u32) -> io::Result<()> {
    let credentials = socket_peercred(stream).map_err(io::Error::from)?;
    let peer_uid = credentials.uid.as_raw();
    if peer_uid != allowed_uid {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!("peer uid {peer_uid} rejected; expected {allowed_uid}"),
        ));
    }
    Ok(())
}

/// Read a single newline-terminated UTF-8 line capped at `max_bytes`.
///
/// Returns `Ok(None)` on clean EOF before any byte is read.
pub fn read_bounded_line(
    reader: &mut impl BufRead,
    max_bytes: usize,
) -> io::Result<Option<String>> {
    let mut buffer = Vec::new();
    let read = reader
        .take((max_bytes as u64).saturating_add(1))
        .read_until(b'\n', &mut buffer)?;
    if read == 0 {
        return Ok(None);
    }
    if buffer.len() > max_bytes || !buffer.ends_with(b"\n") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("line exceeds {max_bytes} byte limit"),
        ));
    }
    String::from_utf8(buffer)
        .map(Some)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))
}

fn bind_control_listener(path: &Path) -> Result<UnixListener, StopError> {
    let listener = bind_private_unix_listener(path)?;
    listener.set_nonblocking(true)?;
    Ok(listener)
}

/// Effective UID of the current process (from `/proc/self`).
pub fn effective_uid() -> u32 {
    fs::metadata("/proc/self")
        .map(|meta| meta.uid())
        .unwrap_or(u32::MAX)
}

fn write_ready_file(path: Option<&Path>, socket_path: &Path) -> Result<(), StopError> {
    let Some(path) = path else {
        return Ok(());
    };
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)?;
    }
    let payload = json!({
        "ready": true,
        "pid": std::process::id(),
        "socket": socket_path,
        "app_id": STOP_APP_ID,
        "shortcut_id": STOP_SHORTCUT_ID,
        "description": STOP_DESCRIPTION,
        "trigger_description": STOP_TRIGGER_DESCRIPTION,
        "shortcut_registered": true,
    });
    let mut temporary = path.as_os_str().to_os_string();
    temporary.push(".tmp");
    let temporary = PathBuf::from(temporary);
    fs::write(&temporary, serde_json::to_vec(&payload)?)?;
    let _ = fs::set_permissions(&temporary, fs::Permissions::from_mode(0o600));
    fs::rename(&temporary, path)?;
    Ok(())
}

fn status_json(stop_count: u64, last_stop: Option<&StopEvent>, subscribers: usize) -> Value {
    json!({
        "ok": true,
        "command": "status",
        "app_id": STOP_APP_ID,
        "shortcut_id": STOP_SHORTCUT_ID,
        "description": STOP_DESCRIPTION,
        "trigger_description": STOP_TRIGGER_DESCRIPTION,
        "shortcut_registered": true,
        "stop_count": stop_count,
        "last_stop": last_stop.map(|event| event.to_line()),
        "subscribers": subscribers,
        "pid": std::process::id(),
    })
}

fn broadcast_stop(clients: &mut [ControlClient], event: &StopEvent) {
    let line = event.to_line();
    for client in clients
        .iter_mut()
        .filter(|client| client.subscribed && !client.dead)
    {
        client.enqueue(&line);
    }
}

fn record_stop(
    seq: &mut u64,
    stop_count: &mut u64,
    last_stop: &mut Option<StopEvent>,
    source: StopSource,
) -> StopEvent {
    *seq += 1;
    *stop_count += 1;
    let event = StopEvent {
        seq: *seq,
        source,
        unix_ns: unix_now_ns(),
    };
    *last_stop = Some(event.clone());
    event
}

fn handle_control_line(
    client_index: usize,
    line: &str,
    clients: &mut [ControlClient],
    seq: &mut u64,
    stop_count: &mut u64,
    last_stop: &mut Option<StopEvent>,
    shutting_down: &mut bool,
) {
    let parsed = parse_json_bounded(line);
    let command = parsed
        .as_ref()
        .ok()
        .and_then(|value| value.get("command"))
        .and_then(Value::as_str);
    match command {
        Some("status") => {
            let subscribers = clients.iter().filter(|client| client.subscribed).count();
            let status = status_json(*stop_count, last_stop.as_ref(), subscribers);
            clients[client_index].enqueue(&status);
        }
        Some("subscribe") => {
            clients[client_index].subscribed = true;
            let count = clients.iter().filter(|client| client.subscribed).count();
            let ack = json!({
                "ok": true,
                "command": "subscribe",
                "subscribed": true,
                "stop_count": *stop_count,
                "subscribers": count,
            });
            clients[client_index].enqueue(&ack);
        }
        Some("stop") => {
            let event = record_stop(seq, stop_count, last_stop, StopSource::Cli);
            broadcast_stop(clients, &event);
            let mut response = event.to_line();
            if let Some(object) = response.as_object_mut() {
                object.insert("ok".to_owned(), Value::Bool(true));
                object.insert("command".to_owned(), Value::String("stop".to_owned()));
                object.insert("stop_count".to_owned(), Value::from(*stop_count));
            }
            clients[client_index].enqueue(&response);
        }
        Some("quit") => {
            *shutting_down = true;
            for (index, client) in clients.iter_mut().enumerate() {
                if index != client_index {
                    // A shutdown must not block on a subscriber that stopped reading.
                    client.dead = true;
                    client.output.clear();
                }
            }
            let response = json!({
                "ok": true,
                "command": "quit",
                "pid": std::process::id(),
            });
            clients[client_index].enqueue(&response);
            clients[client_index].close_after_write = true;
        }
        _ => {
            let response = json!({
                "ok": false,
                "error": if parsed.is_ok() {
                    "unknown_command"
                } else {
                    "invalid_json"
                },
            });
            clients[client_index].enqueue(&response);
        }
    }
}

/// Run the global-shortcut stop service until a `quit` command or error.
pub fn serve(socket_path: &Path, ready_file: Option<&Path>) -> Result<(), StopError> {
    let mut wayland = StopWayland::connect()?;
    let listener = bind_control_listener(socket_path)?;
    let _guard = SocketGuard {
        path: socket_path.to_path_buf(),
    };
    write_ready_file(ready_file, socket_path)?;

    let mut clients: Vec<ControlClient> = Vec::new();
    let mut seq = 0_u64;
    let mut stop_count = 0_u64;
    let mut last_stop: Option<StopEvent> = None;
    let mut shutting_down = false;

    loop {
        wayland
            .queue
            .dispatch_pending(&mut wayland.state)
            .map_err(|error| StopError::Wayland(format!("dispatch: {error}")))?;
        let pressed = std::mem::take(&mut wayland.state.pressed);
        for _timestamp in pressed {
            let event = record_stop(
                &mut seq,
                &mut stop_count,
                &mut last_stop,
                StopSource::GlobalShortcut,
            );
            broadcast_stop(&mut clients, &event);
        }
        wayland
            .connection
            .flush()
            .map_err(|error| StopError::Wayland(format!("flush: {error}")))?;

        loop {
            match listener.accept() {
                Ok((stream, _address)) => {
                    if check_peer_uid(&stream, effective_uid()).is_err() {
                        continue;
                    }
                    if let Ok(client) = ControlClient::new(stream) {
                        clients.push(client);
                    }
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(StopError::Io(error)),
            }
        }

        for client in &mut clients {
            if client.dead {
                continue;
            }
            let mut buffer = [0_u8; MAX_CONTROL_LINE_BYTES];
            loop {
                match client.stream.read(&mut buffer) {
                    Ok(0) => {
                        client.dead = true;
                        break;
                    }
                    Ok(read) => {
                        client.push_input(&buffer[..read]);
                        if client.dead {
                            break;
                        }
                    }
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    Err(_) => {
                        client.dead = true;
                        break;
                    }
                }
            }
            if client
                .partial_since
                .is_some_and(|since| since.elapsed() >= CONTROL_READ_TIMEOUT)
            {
                client.dead = true;
            }
        }

        let mut client_index = 0;
        while client_index < clients.len() {
            let lines = clients[client_index].take_lines();
            for line in lines {
                handle_control_line(
                    client_index,
                    &line,
                    &mut clients,
                    &mut seq,
                    &mut stop_count,
                    &mut last_stop,
                    &mut shutting_down,
                );
            }
            client_index += 1;
        }

        for client in &mut clients {
            if !client.dead {
                client.flush_output();
            }
        }
        clients.retain(|client| {
            !client.dead && !(client.close_after_write && client.output.is_empty())
        });

        if shutting_down && clients.iter().all(|client| client.output.is_empty()) {
            return Ok(());
        }

        // Wait for either Wayland, the listener, or a control connection.
        let mut wayland_ready = false;
        let mut listener_ready = false;
        let mut readable_clients: Vec<usize> = Vec::new();
        let mut writable_clients: Vec<usize> = Vec::new();
        {
            let mut read_guard = wayland.queue.prepare_read();
            let wayland_fd = read_guard.as_ref().map(|guard| guard.connection_fd());
            let mut fds = Vec::new();
            if let Some(fd) = wayland_fd {
                fds.push(PollFd::from_borrowed_fd(fd, PollFlags::IN));
            }
            let listener_fd = listener.as_fd();
            fds.push(PollFd::from_borrowed_fd(listener_fd, PollFlags::IN));
            for client in &clients {
                let mut flags = PollFlags::IN;
                if !client.output.is_empty() {
                    flags |= PollFlags::OUT;
                }
                fds.push(PollFd::from_borrowed_fd(client.stream.as_fd(), flags));
            }
            let poll_timeout =
                clients
                    .iter()
                    .any(|c| c.partial_since.is_some())
                    .then_some(Timespec {
                        tv_sec: 0,
                        tv_nsec: 250_000_000,
                    });
            let ready = poll(&mut fds, poll_timeout.as_ref()).map_err(|error| {
                let io_error: io::Error = error.into();
                StopError::Io(io_error)
            })?;
            if ready > 0 {
                let mut offset = 0;
                if wayland_fd.is_some() {
                    let revents = fds[0].revents();
                    wayland_ready = !revents.is_empty();
                    offset = 1;
                }
                let listener_revents = fds[offset].revents();
                listener_ready =
                    listener_revents.intersects(PollFlags::IN | PollFlags::ERR | PollFlags::HUP);
                offset += 1;
                for (client_index, client) in clients.iter().enumerate() {
                    let revents = fds[offset + client_index].revents();
                    if revents.intersects(PollFlags::IN | PollFlags::ERR | PollFlags::HUP) {
                        readable_clients.push(client_index);
                    }
                    if revents.intersects(PollFlags::OUT | PollFlags::ERR | PollFlags::HUP)
                        && !client.output.is_empty()
                    {
                        writable_clients.push(client_index);
                    }
                }
            }
            drop(fds);
            if wayland_ready && let Some(guard) = read_guard.take() {
                match guard.read() {
                    Ok(_) => {}
                    Err(wayland_client::backend::WaylandError::Io(error))
                        if error.kind() == io::ErrorKind::WouldBlock => {}
                    Err(error) => {
                        return Err(StopError::Wayland(format!("read: {error}")));
                    }
                }
            }
        }
        // `listener_ready` only affects the poll interruption; the next loop
        // accepts. Client readability/writability is also processed next loop.
        let _ = (listener_ready, readable_clients, writable_clients);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stop_sources_serialize_with_contract_names() {
        for (source, name) in [
            (StopSource::GlobalShortcut, "global_shortcut"),
            (StopSource::Cli, "cli"),
            (StopSource::AgentDisconnect, "agent_disconnect"),
            (StopSource::Watchdog, "watchdog"),
            (StopSource::Lock, "lock"),
        ] {
            assert_eq!(source.as_str(), name);
            let encoded = serde_json::to_string(&source).unwrap();
            assert_eq!(encoded, format!("\"{name}\""));
            let decoded: StopSource = serde_json::from_str(&encoded).unwrap();
            assert_eq!(decoded, source);
        }
    }

    #[test]
    fn stop_event_line_has_stable_shape() {
        let event = StopEvent {
            seq: 7,
            source: StopSource::GlobalShortcut,
            unix_ns: 1234,
        };
        assert_eq!(
            event.to_line(),
            json!({
                "event": "stop",
                "seq": 7,
                "source": "global_shortcut",
                "unix_ns": 1234,
            })
        );
    }

    #[test]
    fn stop_constant_identity_is_exact() {
        assert_eq!(STOP_APP_ID, "skynet");
        assert_eq!(STOP_SHORTCUT_ID, "stop");
        assert_eq!(STOP_DESCRIPTION, "Stop SkyNet");
        assert_eq!(STOP_TRIGGER_DESCRIPTION, "SUPER+SHIFT+SPACE");
    }

    fn control_clients(count: usize) -> (Vec<ControlClient>, Vec<UnixStream>) {
        let mut clients = Vec::with_capacity(count);
        let mut peers = Vec::with_capacity(count);
        for _ in 0..count {
            let (stream, peer) = UnixStream::pair().unwrap();
            clients.push(ControlClient::new(stream).unwrap());
            peers.push(peer);
        }
        (clients, peers)
    }

    #[test]
    fn control_stop_command_reports_cli_source_and_count() {
        let (mut clients, _peers) = control_clients(1);
        let mut seq = 0;
        let mut stop_count = 0;
        let mut last_stop = None;
        let mut shutting_down = false;
        handle_control_line(
            0,
            r#"{"command":"stop"}"#,
            &mut clients,
            &mut seq,
            &mut stop_count,
            &mut last_stop,
            &mut shutting_down,
        );
        let response: Value =
            serde_json::from_slice(&clients[0].output).expect("stop response is valid JSON");
        assert_eq!(response["ok"], true);
        assert_eq!(response["command"], "stop");
        assert_eq!(response["event"], "stop");
        assert_eq!(response["source"], "cli");
        assert_eq!(response["seq"], 1);
        assert_eq!(response["stop_count"], 1);
        assert_eq!(stop_count, 1);
        assert_eq!(
            last_stop.expect("last stop recorded").source,
            StopSource::Cli
        );
    }

    #[test]
    fn control_rejects_duplicate_command_key() {
        let (mut clients, _peers) = control_clients(1);
        let mut seq = 0;
        let mut stop_count = 0;
        let mut last_stop = None;
        let mut shutting_down = false;
        handle_control_line(
            0,
            r#"{"command":"stop","command":"status"}"#,
            &mut clients,
            &mut seq,
            &mut stop_count,
            &mut last_stop,
            &mut shutting_down,
        );
        let response: Value =
            serde_json::from_slice(&clients[0].output).expect("error response is valid JSON");
        assert_eq!(response["ok"], false);
        assert_eq!(response["error"], "invalid_json");
        assert_eq!(stop_count, 0);
        assert!(last_stop.is_none());
    }

    #[test]
    fn control_quit_drops_blocked_subscribers() {
        let (mut clients, _peers) = control_clients(2);
        clients[1].subscribed = true;
        clients[1].enqueue(&json!({"event": "stop"}));
        let mut seq = 0;
        let mut stop_count = 0;
        let mut last_stop = None;
        let mut shutting_down = false;
        handle_control_line(
            0,
            r#"{"command":"quit"}"#,
            &mut clients,
            &mut seq,
            &mut stop_count,
            &mut last_stop,
            &mut shutting_down,
        );
        assert!(shutting_down);
        assert!(clients[1].dead);
        assert!(clients[1].output.is_empty());
        assert!(clients[0].close_after_write);
        let response: Value =
            serde_json::from_slice(&clients[0].output).expect("quit response is valid JSON");
        assert_eq!(response["ok"], true);
        assert_eq!(response["command"], "quit");
    }

    #[test]
    fn subscriber_output_buffer_is_capped_at_64_kib() {
        let (mut clients, _peers) = control_clients(1);
        clients[0].subscribed = true;
        let big = json!({"event": "stop", "seq": 1, "source": "cli", "unix_ns": 1, "pad": "x".repeat(2048)});
        for _ in 0..40 {
            clients[0].enqueue(&big);
        }
        assert!(
            clients[0].dead,
            "slow subscriber exceeding 64 KiB output buffer must be marked dead"
        );
        assert!(
            clients[0].output.len() <= 64 * 1024,
            "subscriber output buffer grew to {} bytes",
            clients[0].output.len()
        );
    }

    #[test]
    fn control_input_line_is_capped_at_4_kib() {
        let (mut clients, _peers) = control_clients(1);
        clients[0].push_input(&vec![b'a'; MAX_CONTROL_LINE_BYTES + 1]);
        assert!(clients[0].dead);
        assert!(clients[0].input.is_empty());
    }

    #[test]
    fn read_bounded_line_rejects_oversized_and_unterminated() {
        use std::io::Cursor;
        let mut ok = Cursor::new(b"{\"ok\":true}\n".to_vec());
        assert_eq!(
            read_bounded_line(&mut ok, MAX_CONTROL_LINE_BYTES)
                .unwrap()
                .as_deref(),
            Some("{\"ok\":true}\n")
        );
        let mut empty = Cursor::new(Vec::<u8>::new());
        assert_eq!(
            read_bounded_line(&mut empty, MAX_CONTROL_LINE_BYTES).unwrap(),
            None
        );
        let mut oversized = Cursor::new(vec![b'x'; MAX_CONTROL_LINE_BYTES + 2]);
        assert!(read_bounded_line(&mut oversized, MAX_CONTROL_LINE_BYTES).is_err());
        let mut unterminated = Cursor::new(b"{\"partial\":true".to_vec());
        assert!(read_bounded_line(&mut unterminated, MAX_CONTROL_LINE_BYTES).is_err());
    }

    #[test]
    fn stop_stream_does_not_extend_deadline_after_reading_a_fragment() {
        let (socket, mut peer) = UnixStream::pair().expect("connection");
        let mut stream = StopStream {
            socket,
            deadline: None,
        };
        peer.write_all(b"{").expect("write first fragment");
        assert_eq!(stream.read(&mut [0]).expect("read first fragment"), 1);
        stream.deadline = Some(Instant::now());
        peer.write_all(b"}\n").expect("write second fragment");
        assert_eq!(
            stream.read(&mut [0; 2]).expect_err("deadline").kind(),
            io::ErrorKind::TimedOut
        );
    }

    #[test]
    fn check_peer_uid_accepts_self_and_rejects_mismatch() {
        let (a, _b) = UnixStream::pair().unwrap();
        let uid = effective_uid();
        assert!(check_peer_uid(&a, uid).is_ok());
        assert!(check_peer_uid(&a, uid.wrapping_add(1)).is_err());
    }

    #[test]
    fn bind_private_unix_listener_rejects_live_socket_and_unlinks_stale() {
        let dir = std::env::temp_dir().join(format!("skynet-stop-bind-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let sock = dir.join("control.sock");
        let live = bind_private_unix_listener(&sock).expect("initial bind");
        assert!(
            bind_private_unix_listener(&sock).is_err(),
            "must refuse to unlink an actively served socket"
        );
        assert!(sock.exists(), "live socket must remain present");
        drop(live);
        // Socket file still exists with nobody listening -> ConnectionRefused -> safe unlink.
        let rebound = bind_private_unix_listener(&sock).expect("rebind stale socket");
        drop(rebound);
        let _ = fs::remove_dir_all(&dir);
    }
}
