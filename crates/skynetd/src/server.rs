//! Versioned Unix-socket daemon server and descriptor transport.
//!
//! Security boundary: the control socket lives in a `0700` directory with
//! `0600` permissions and checks the connected peer's UID via `SO_PEERCRED`.
//! Same-UID checking is process separation only: it is **not** protection
//! against a compromised local process running as the same user.
//!
//! Descriptor ownership: inbound `SCM_RIGHTS` descriptors are bounded and are
//! closed on every error path (malformed frame, truncated ancillary data,
//! unexpected descriptors, duplicate ids). Outbound frame descriptors are
//! attached with `sendmsg`; the receiver owns its dup and the daemon releases
//! its sealed slot and reader descriptors on `frame.release`, disconnect, or
//! session revocation. Disconnect/revocation releases every frame lease owned
//! by that connection.

use std::collections::{HashMap, HashSet, VecDeque};
use std::fmt;
use std::fs::{self, DirBuilder};
use std::io::{self, Write};
use std::net::Shutdown;
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::io::{IoSlice, IoSliceMut};
use rustix::net::sockopt::socket_peercred;
use rustix::net::{
    RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
    SendAncillaryMessage, SendFlags, recv, recvmsg, sendmsg,
};
use serde::Serialize;
use serde_json::{Value, json};
use skynet_protocol::{
    Action, ActionProposal, Button, Effect, ErrorCode, Event, MAX_FDS_PER_FRAME, MAX_FRAME_BYTES,
    Op, PolicyConfig, Request, Response, SessionBudget, SessionMode, ValidatedPayload, WireError,
    encode_frame, parse_json_bounded,
};

use crate::accessibility::{
    AtspiProvider, AtspiWindow, DEFAULT_ATSPI_DEADLINE, MAX_ATSPI_NODES, NodeBounds, UiNode,
    atspi::is_interactive_role, clip_bounds,
};
use crate::adapters::terminal::Prompt;
use crate::confirmation::{
    ConfirmationBroker, ConfirmationDeadline, ConfirmationError, ConfirmationOutcome,
    ConfirmationSpawnSpec, ConfirmationView, DEFAULT_CONFIRMATION_TTL_SECONDS,
    DEFAULT_SURFACE_TIMEOUT, SurfaceLauncher, spawn_confirmation,
};
use crate::context::{CompositorState, ContextProvider};
use crate::frames::{
    BgraFrame, Frame, FrameError, FrameLease as DaemonFrameLease, FrameRegistry, LeaseId,
};
use crate::input::CancellationToken;
use crate::journal::{
    JournalHandle, JournalRecord, audit_id, redacted_action, redacted_target, sanitize_message,
};
use crate::metrics::{CorrelationIds, SpanName, SpanRecorder};
use crate::policy::{
    DaemonPolicy, allow_reason_name, ask_reason_name, confirm_reason_name, deny_error_code,
    deny_reason_name,
};
use crate::session::{EndedSession, SessionError, SessionManager, SessionState, unix_now_seconds};
use crate::session_guard::{GuardBlock, SessionGuard};
use crate::stop::StopSource;
use crate::watchdog::Watchdog;

mod annotations;
mod freshness;
use annotations::OverlayClient;
use freshness::{CaretScope, FreshFrame};

/// Default daemon directory name under `$XDG_RUNTIME_DIR`.
pub const DAEMON_DIR_NAME: &str = "skynet";
/// Default daemon socket file name.
pub const DAEMON_SOCKET_NAME: &str = "daemon.sock";
/// Maximum simultaneous unreleased `frame.get` leases per connection.
pub const MAX_OUTSTANDING_FRAME_LEASES: usize = 8;
const MAX_CONNECTIONS: usize = 32;
const MAX_REQUEST_IDS: usize = 8_192;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Canonical target identity string stored in `SessionGuard`.
pub fn target_identity(target: &skynet_protocol::Target) -> String {
    match target.kind {
        skynet_protocol::TargetKind::Window => {
            format!("window:{}", target.address.as_deref().unwrap_or(""))
        }
        skynet_protocol::TargetKind::Monitor => {
            format!("monitor:{}", target.connector.as_deref().unwrap_or(""))
        }
    }
}

fn is_desktop_transition(action: &Action) -> bool {
    matches!(action, Action::Launch | Action::FocusWindow)
        || matches!(action, Action::Adapter(name) if matches!(name.as_str(), "launch" | "focus" | "workspace"))
}

fn monitor_grim(action: &ActionProposal) -> bool {
    action.target.kind == skynet_protocol::TargetKind::Monitor
        && action.action == Action::RunProgram
        && action.executable.as_deref() == Some("/usr/bin/grim")
        && matches!(action.argv.as_deref(), Some([flag, connector, _])
            if flag == "-o" && action.target.connector.as_ref() == Some(connector))
}

// Policy and confirmation keep the original proposal. Only the live
// observation used to resolve a monitor operation may advance.
fn accepts_monitor_advance(action: &ActionProposal, current: &skynet_protocol::Target) -> bool {
    action.target.kind == skynet_protocol::TargetKind::Monitor
        && action.target.connector.is_some()
        && current.kind == action.target.kind
        && current.connector == action.target.connector
        && current.address == action.target.address
        && current.observation_seq > action.target.observation_seq
        && (is_desktop_transition(&action.action) || monitor_grim(action))
}

struct PendingJournalRecord {
    kind: String,
    session_id: Option<String>,
    data: Value,
}

/// Result of dispatching one approved native side effect.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExecutionOutcome {
    pub ok: bool,
    pub duration_ms: u64,
    pub event_count: usize,
    pub detail: Option<Value>,
    pub error: Option<(ErrorCode, String)>,
}

impl ExecutionOutcome {
    pub fn success(duration_ms: u64, event_count: usize) -> Self {
        Self {
            ok: true,
            duration_ms,
            event_count,
            detail: None,
            error: None,
        }
    }

    pub fn success_with_detail(duration_ms: u64, event_count: usize, detail: Value) -> Self {
        Self {
            ok: true,
            duration_ms,
            event_count,
            detail: Some(detail),
            error: None,
        }
    }

    pub fn failure(duration_ms: u64, code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            ok: false,
            duration_ms,
            event_count: 0,
            detail: None,
            error: Some((code, message.into())),
        }
    }
}

/// Execution boundary used by the daemon server to dispatch approved input.
///
/// Implementations must check their cancellation token between individual
/// events and release every owned key/button on cancellation, error, or drop.
pub trait ActionExecutor: Send + Sync {
    fn input_denial(
        &self,
        class: &str,
        pid: Option<u32>,
    ) -> Option<skynet_protocol::policy::DenyReason> {
        crate::adapters::raw_input_denial(class, pid, None)
    }

    fn check_scope(
        &self,
        _proposal: &ActionProposal,
    ) -> Result<(), skynet_protocol::policy::DenyReason> {
        Ok(())
    }
    fn execute(&self, proposal: &ActionProposal, connection_id: u64) -> ExecutionOutcome;
    fn execute_guarded(
        &self,
        proposal: &ActionProposal,
        connection_id: u64,
        token: CancellationToken,
    ) -> ExecutionOutcome {
        if token.is_cancelled() {
            return ExecutionOutcome::failure(
                0,
                ErrorCode::InjectionSuspended,
                "dispatch cancelled",
            );
        }
        self.execute(proposal, connection_id)
    }
    fn execute_observed(
        &self,
        proposal: &ActionProposal,
        connection_id: u64,
        token: CancellationToken,
        _observation: Option<&crate::capture::Observation>,
    ) -> ExecutionOutcome {
        self.execute_guarded(proposal, connection_id, token)
    }
    fn cancel_connection(&self, connection_id: u64);
    fn cancel_all(&self);
}

/// Server configuration supplied by the daemon entry point or tests.
#[derive(Clone)]
pub struct ServerConfig {
    pub annotation_socket: Option<PathBuf>,
    pub mode: SessionMode,
    pub budget: SessionBudget,
    pub policy: PolicyConfig,
    /// Expected peer UID. `None` means the daemon process's own effective UID.
    pub allowed_uid: Option<u32>,
    pub surface_launcher: SurfaceLauncher,
    pub surface_timeout: Duration,
    pub confirmation_ttl_seconds: u64,
    /// Durable redacted recovery journal, when the service is configured.
    pub journal: Option<JournalHandle>,
    /// Native execution boundary; `None` keeps protocol-only tests side-effect free.
    pub executor: Option<Arc<dyn ActionExecutor>>,
    /// Live compositor context provider for `context.get`.
    pub context_provider: Option<Arc<dyn ContextProvider>>,
    /// Optional timeout-bounded AT-SPI enrichment provider for `context.get`.
    pub atspi_provider: Option<Arc<AtspiProvider>>,
    /// Initial dispatch gate, installed before any connections are accepted.
    pub desktop_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    /// Production model listener, rechecked at release of visual input.
    pub model_socket: Option<PathBuf>,
    /// Shared agent-heartbeat watchdog.
    pub watchdog: Option<Arc<Watchdog>>,
}

impl fmt::Debug for ServerConfig {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ServerConfig")
            .field("mode", &self.mode)
            .field("budget", &self.budget)
            .field("policy", &self.policy)
            .field("allowed_uid", &self.allowed_uid)
            .field("surface_launcher", &self.surface_launcher)
            .field("surface_timeout", &self.surface_timeout)
            .field("confirmation_ttl_seconds", &self.confirmation_ttl_seconds)
            .field("journal_configured", &self.journal.is_some())
            .field("executor_configured", &self.executor.is_some())
            .field(
                "context_provider_configured",
                &self.context_provider.is_some(),
            )
            .field("atspi_provider_configured", &self.atspi_provider.is_some())
            .field("watchdog_configured", &self.watchdog.is_some())
            .finish()
    }
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            annotation_socket: None,
            mode: SessionMode::Balanced,
            budget: SessionBudget::default(),
            policy: PolicyConfig::default(),
            allowed_uid: None,
            surface_launcher: SurfaceLauncher::overlay_default(),
            surface_timeout: DEFAULT_SURFACE_TIMEOUT,
            confirmation_ttl_seconds: DEFAULT_CONFIRMATION_TTL_SECONDS,
            journal: None,
            executor: None,
            context_provider: None,
            atspi_provider: None,
            desktop_check: None,
            model_socket: None,
            watchdog: None,
        }
    }
}

/// Errors for server binding and connection transport.
#[derive(Debug)]
pub enum ServerError {
    Io(io::Error),
    Wire(WireError),
    Frame(FrameError),
    Session(SessionError),
    Confirmation(ConfirmationError),
    SocketExists(PathBuf),
    PeerCredential(io::Error),
}

impl fmt::Display for ServerError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => write!(formatter, "I/O error: {error}"),
            Self::Wire(error) => write!(formatter, "wire error: {}", error.message),
            Self::Frame(error) => write!(formatter, "frame error: {error}"),
            Self::Session(error) => write!(formatter, "session error: {error}"),
            Self::Confirmation(error) => write!(formatter, "confirmation error: {error}"),
            Self::SocketExists(path) => {
                write!(formatter, "socket path already exists: {}", path.display())
            }
            Self::PeerCredential(error) => {
                write!(formatter, "peer credential check failed: {error}")
            }
        }
    }
}

impl std::error::Error for ServerError {}

impl From<io::Error> for ServerError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

/// One decoded JSON frame and its descriptors (owned by the receiver).
pub struct IncomingFrame {
    pub value: Value,
    pub fds: Vec<OwnedFd>,
}

/// Frame reader errors.
pub enum FrameReadError {
    Eof,
    Io(io::Error),
    Protocol(WireError),
}

impl fmt::Debug for FrameReadError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Eof => formatter.write_str("Eof"),
            Self::Io(error) => write!(formatter, "Io({error:?})"),
            Self::Protocol(error) => write!(formatter, "Protocol({error:?})"),
        }
    }
}

/// Buffered bounded JSONL reader with exact descriptor ownership.
pub struct FrameReader {
    buffer: Vec<u8>,
    pending_fds: Vec<OwnedFd>,
}

impl Default for FrameReader {
    fn default() -> Self {
        Self::new()
    }
}

impl FrameReader {
    pub fn new() -> Self {
        Self {
            buffer: Vec::new(),
            pending_fds: Vec::new(),
        }
    }

    /// Close any descriptors held for an incomplete frame.
    pub fn close_pending(&mut self) {
        self.pending_fds.clear();
    }

    /// Read one bounded JSONL frame. Any descriptor received on an error path
    /// is dropped (closed) before returning.
    pub fn read(&mut self, stream: &UnixStream) -> Result<Option<IncomingFrame>, FrameReadError> {
        self.read_with_deadline(stream, None)
    }

    fn read_with_deadline(
        &mut self,
        stream: &UnixStream,
        deadline: Option<Instant>,
    ) -> Result<Option<IncomingFrame>, FrameReadError> {
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line_bytes: Vec<u8> = self.buffer.drain(..=position).collect();
                let line = &line_bytes[..line_bytes.len().saturating_sub(1)];
                if line.len() > MAX_FRAME_BYTES {
                    self.close_pending();
                    return Err(FrameReadError::Protocol(WireError::fatal(
                        ErrorCode::FrameTooLarge,
                        format!("frame is {} bytes (max {MAX_FRAME_BYTES})", line.len()),
                    )));
                }
                let fds = std::mem::take(&mut self.pending_fds);
                let text = match std::str::from_utf8(line) {
                    Ok(text) => text,
                    Err(error) => {
                        drop(fds);
                        return Err(FrameReadError::Protocol(WireError::fatal(
                            ErrorCode::InvalidJson,
                            error.to_string(),
                        )));
                    }
                };
                match parse_json_bounded(text) {
                    Ok(value) => return Ok(Some(IncomingFrame { value, fds })),
                    Err(error) => {
                        drop(fds);
                        return Err(FrameReadError::Protocol(error));
                    }
                }
            }
            if self.buffer.len() > MAX_FRAME_BYTES {
                self.close_pending();
                return Err(FrameReadError::Protocol(WireError::fatal(
                    ErrorCode::FrameTooLarge,
                    "frame exceeds maximum size before newline",
                )));
            }
            let remaining = MAX_FRAME_BYTES + 1 - self.buffer.len();
            let mut data = [0_u8; 8192];
            if let Some(deadline) = deadline {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    self.close_pending();
                    return Err(FrameReadError::Io(io::ErrorKind::TimedOut.into()));
                }
                stream.set_read_timeout(Some(remaining)).map_err(|error| {
                    self.close_pending();
                    FrameReadError::Io(error)
                })?;
            }
            // Limit recvmsg to this line. A regular read can include bytes from
            // a later sendmsg and return that line's SCM_RIGHTS with them.
            let peek = match recv(
                stream.as_fd(),
                &mut data[..remaining.min(8192)],
                RecvFlags::PEEK,
            ) {
                Ok((count, _)) => &data[..count],
                Err(rustix::io::Errno::INTR) => continue,
                Err(error) => {
                    self.close_pending();
                    return Err(FrameReadError::Io(error.into()));
                }
            };
            let read_length = peek
                .iter()
                .position(|byte| *byte == b'\n')
                .map_or_else(|| peek.len().max(1), |newline| newline + 1);
            let mut control_space = [std::mem::MaybeUninit::<u8>::uninit();
                rustix::cmsg_space!(ScmRights(MAX_FDS_PER_FRAME))];
            let mut control = RecvAncillaryBuffer::new(&mut control_space);
            let mut iov = [IoSliceMut::new(&mut data[..read_length])];
            let received = match recvmsg(
                stream.as_fd(),
                &mut iov,
                &mut control,
                RecvFlags::CMSG_CLOEXEC,
            ) {
                Ok(received) => received,
                Err(error) => {
                    if error == rustix::io::Errno::INTR {
                        continue;
                    }
                    self.close_pending();
                    return Err(FrameReadError::Io(io::Error::from(error)));
                }
            };
            let mut received_fds: Vec<OwnedFd> = Vec::new();
            let truncated = received.flags.contains(rustix::net::ReturnFlags::CTRUNC);
            let mut unsupported = false;
            for message in control.drain() {
                match message {
                    RecvAncillaryMessage::ScmRights(fds) => {
                        received_fds.extend(fds);
                    }
                    _ => unsupported = true,
                }
            }
            if truncated || unsupported {
                drop(received_fds);
                self.close_pending();
                return Err(FrameReadError::Protocol(WireError::fatal(
                    ErrorCode::UnsupportedDescriptor,
                    if truncated {
                        "ancillary descriptor data was truncated"
                    } else {
                        "unsupported ancillary message"
                    },
                )));
            }
            if received.bytes == 0 {
                drop(received_fds);
                self.close_pending();
                return if self.buffer.is_empty() {
                    Err(FrameReadError::Eof)
                } else {
                    Err(FrameReadError::Protocol(WireError::fatal(
                        ErrorCode::InvalidJson,
                        "connection closed with a partial frame",
                    )))
                };
            }
            if self.pending_fds.len() + received_fds.len() > MAX_FDS_PER_FRAME {
                drop(received_fds);
                self.close_pending();
                return Err(FrameReadError::Protocol(WireError::fatal(
                    ErrorCode::UnsupportedDescriptor,
                    format!("more than {MAX_FDS_PER_FRAME} descriptors received"),
                )));
            }
            self.pending_fds.extend(received_fds);
            self.buffer.extend_from_slice(&data[..received.bytes]);
        }
    }
}

/// Write one bounded JSONL frame, optionally attaching one `SCM_RIGHTS`
/// descriptor. The caller retains ownership of `fd`.
pub fn write_frame<T: Serialize>(
    stream: &UnixStream,
    value: &T,
    fd: Option<BorrowedFd<'_>>,
) -> Result<(), WireError> {
    let encoded = encode_frame(value)?;
    let mut bytes = encoded.into_bytes();
    bytes.push(b'\n');
    let Some(fd) = fd else {
        let mut writer = stream;
        writer
            .write_all(&bytes)
            .and_then(|()| writer.flush())
            .map_err(|error| WireError::new(ErrorCode::TransportError, error.to_string()))?;
        return Ok(());
    };
    let fds = [fd];
    let mut space = [std::mem::MaybeUninit::<u8>::uninit(); rustix::cmsg_space!(ScmRights(1))];
    let mut ancillary = SendAncillaryBuffer::new(&mut space);
    if !ancillary.push(SendAncillaryMessage::ScmRights(&fds)) {
        return Err(WireError::new(
            ErrorCode::TransportError,
            "failed to place descriptor in ancillary buffer",
        ));
    }
    let sent = sendmsg(
        stream.as_fd(),
        &[IoSlice::new(&bytes)],
        &mut ancillary,
        SendFlags::NOSIGNAL,
    )
    .map_err(|error| WireError::new(ErrorCode::TransportError, error.to_string()))?;
    if sent < bytes.len() {
        let mut writer = stream;
        writer
            .write_all(&bytes[sent..])
            .and_then(|()| writer.flush())
            .map_err(|error| WireError::new(ErrorCode::TransportError, error.to_string()))?;
    }
    Ok(())
}

/// A resolved confirmation result stored for status/audit tests.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfirmationResolution {
    pub confirmation_id: String,
    pub approved: bool,
    pub executed: bool,
    pub error: Option<String>,
}

#[derive(Clone, PartialEq, Eq)]
struct CheckedFocus {
    window: AtspiWindow,
    caret: Option<CaretScope>,
}

type FocusCheck = Result<Option<CheckedFocus>, skynet_protocol::policy::DenyReason>;

fn pointer_path_hits(client: &crate::context::ClientInfo, start: [f64; 2], end: [f64; 2]) -> bool {
    let min = [f64::from(client.x), f64::from(client.y)];
    let max = [
        min[0] + f64::from(client.width),
        min[1] + f64::from(client.height),
    ];
    pointer_path_hits_rect(min, max, start, end)
}

fn pointer_path_hits_rect(min: [f64; 2], max: [f64; 2], start: [f64; 2], end: [f64; 2]) -> bool {
    let (mut enter, mut leave) = (0.0_f64, 1.0_f64);
    let mut excluded = [f64::INFINITY; 2];
    for axis in 0..2 {
        let delta = end[axis] - start[axis];
        if min[axis] >= max[axis] {
            return false;
        }
        if delta == 0.0 {
            if start[axis] < min[axis] || start[axis] >= max[axis] {
                return false;
            }
            continue;
        }
        let low = (min[axis] - start[axis]) / delta;
        let high = (max[axis] - start[axis]) / delta;
        enter = enter.max(low.min(high));
        leave = leave.min(low.max(high));
        excluded[axis] = high;
    }
    // If the path only touches the rectangle, the right and bottom edges are outside.
    enter < leave || (enter == leave && !excluded.contains(&enter))
}

fn assistant_controls_in_path(
    snapshot: &CompositorState,
    monitor: &str,
    start: [f64; 2],
    end: [f64; 2],
) -> bool {
    snapshot.layers.iter().any(|layer| {
        if layer.monitor != monitor
            || !matches!(
                layer.namespace.as_str(),
                "skynet-listening" | "skynet-assistant"
            )
        {
            return false;
        }
        let min = [f64::from(layer.x), f64::from(layer.y)];
        let max = [
            min[0] + f64::from(layer.width),
            min[1] + f64::from(layer.height),
        ];
        pointer_path_hits_rect(min, max, start, end)
    })
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct ModelListener {
    device: u64,
    inode: u64,
    pid: i32,
}

fn delegated_pointer_effect(action: &ActionProposal) -> Option<Effect> {
    // Raw wire actions have no trusted effect. The result is a candidate
    // classification that only applies after daemon-side pointer verification.
    if action.effect != Effect::Unknown {
        return None;
    }
    match action.action {
        Action::Click if action.button == Some(Button::Left) && action.count == Some(1) => {
            Some(Effect::Focus)
        }
        Action::Move => Some(Effect::Focus),
        Action::Scroll => Some(Effect::Navigate),
        _ => None,
    }
}

fn pointer_is_verified(
    nodes: &[UiNode],
    title: &str,
    viewport: NodeBounds,
    [x, y]: [f64; 2],
) -> bool {
    const SENSITIVE_WORDS: &[&str] = &[
        "send",
        "delete",
        "remove",
        "buy",
        "purchase",
        "pay",
        "share",
        "upload",
        "allow",
        "grant",
        "install",
        "uninstall",
        "submit",
        "post",
        "confirm",
        "password",
        "token",
        "secret",
        "key",
    ];
    if nodes.len() >= MAX_ATSPI_NODES {
        return false;
    }
    // The AT-SPI backend enumerates one application's tree. Require a single
    // identifiable top-level surface before using its window-relative bounds.
    let mut roots = nodes
        .iter()
        .filter(|node| matches!(node.role.as_str(), "window" | "frame" | "dialog"));
    if !roots
        .next()
        .is_some_and(|node| node.name == title && node.bounds == Some(viewport))
        || roots.next().is_some()
    {
        return false;
    }
    let mut hits = nodes.iter().filter_map(|node| {
        if !node.sensitive && !is_interactive_role(&node.role) {
            return None;
        }
        let bounds = clip_bounds(node.bounds?, viewport)?;
        let (left, top) = (f64::from(bounds.x), f64::from(bounds.y));
        let (right, bottom) = (
            left + f64::from(bounds.width),
            top + f64::from(bounds.height),
        );
        (left <= x && x <= right && top <= y && y <= bottom)
            .then_some((node, left < x && x < right && top < y && y < bottom))
    });
    let Some((node, true)) = hits.next() else {
        return false;
    };
    let name = node.name.to_lowercase();
    hits.next().is_none()
        && !node.sensitive
        && !name.trim().is_empty()
        && ["enabled", "showing", "visible"]
            .iter()
            .all(|state| node.state.iter().any(|s| s == state))
        && !SENSITIVE_WORDS
            .iter()
            .any(|word| name.contains(word) || node.role.contains(word))
}

struct PendingAction {
    request_id: String,
    prompt: Option<Prompt>,
    generation: u64,
    model: Option<ModelListener>,
    focus: Option<CheckedFocus>,
    view: ConfirmationView,
    proposal: ActionProposal,
    connection_id: u64,
    reason_name: String,
}

#[derive(Default)]
struct UserGrants {
    start: bool,
    end: Option<String>,
    rebind: Option<String>,
}

struct ProposalChecks {
    focus: FocusCheck,
    model: Option<ModelListener>,
    delegation: Option<CancellationToken>,
}

struct ConnectionRecord {
    lease: String,
    notify: UnixStream,
}

impl ConnectionRecord {
    // The reader may itself be running the approved action. Check for peer
    // shutdown synchronously at each boundary, even before the watcher runs.
    fn connected(&self) -> bool {
        let fd = self.notify.as_fd();
        let mut fds = [PollFd::new(&fd, PollFlags::RDHUP)];
        matches!(
            poll(
                &mut fds,
                Some(&Timespec {
                    tv_sec: 0,
                    tv_nsec: 0
                })
            ),
            Ok(0)
        )
    }
}

/// A policy-allowed side effect that must run outside the server state lock.
pub(crate) struct PendingActionExecution {
    request_id: String,
    prompt: Option<Prompt>,
    approval_deadline: Option<ConfirmationDeadline>,
    model: Option<ModelListener>,
    generation: u64,
    focus: Option<CheckedFocus>,
    delegation: Option<CancellationToken>,
    pub connection_id: u64,
    pub proposal: ActionProposal,
    pub decision: &'static str,
    pub reason: String,
    pub session_id: String,
    pub confirmation_id: Option<String>,
    pub notify_stream: Option<UnixStream>,
    pub dispatch_seq: Option<u64>,
}

pub(crate) enum RequestOutcome {
    Reply(RequestResult),
    Execute(Box<PendingActionExecution>),
}

enum PumpOutcome {
    Idle,
    Pending,
    Complete(Option<ConfirmationOutcome>),
    Execute {
        outcome: ConfirmationOutcome,
        execution: Box<PendingActionExecution>,
    },
}

struct DeferredConfirmation {
    request_id: String,
    terminal_binary: Option<PathBuf>,
    generation: u64,
    model: Option<ModelListener>,
    focus: Option<CheckedFocus>,
    spec: ConfirmationSpawnSpec,
    proposal: ActionProposal,
    reason_name: String,
    session_id: String,
    connection_id: u64,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ConfirmationLaunch {
    MonitorScreenshot,
    Other,
}

enum ExecutionFocus {
    Sensitive(Option<String>),
    Independent,
}

impl ExecutionFocus {
    fn for_proposal(
        proposal: &ActionProposal,
        approved: bool,
        approved_focus: Option<&CheckedFocus>,
    ) -> Self {
        if is_desktop_transition(&proposal.action) || (approved && monitor_grim(proposal)) {
            Self::Independent
        } else {
            Self::Sensitive(approved_focus.map(|focus| focus.window.address.clone()))
        }
    }
}

struct ServerState {
    sessions: SessionManager,
    policy: DaemonPolicy,
    frames: FrameRegistry,
    pending_frame: Option<DaemonFrameLease>,
    latest_frame: Option<Arc<FreshFrame>>,
    presented_frames: VecDeque<(u64, Arc<FreshFrame>)>,
    generation: u64,
    task_fencing: bool,
    capture_on_demand: bool,
    foreground_capture_until: Option<Instant>,
    perception_capture_until: Option<Instant>,
    cancelled_task_generation: u64,
    latest_task_generation: u64,
    observation: Option<skynet_protocol::ObservationState>,
    confirmation: ConfirmationBroker,
    confirmation_starting: Option<ConfirmationLaunch>,
    active_window_address: String,
    executing: Option<ExecutionFocus>,
    confirmation_ttl_seconds: u64,
    grants: UserGrants,
    delegated_apps: HashMap<String, CancellationToken>,
    connections: HashMap<u64, ConnectionRecord>,
    all_connections: HashMap<u64, UnixStream>,
    shutting_down: bool,
    outstanding_leases: HashMap<u64, Vec<(u64, LeaseId)>>,
    pending_action: Option<PendingAction>,
    last_resolution: Option<ConfirmationResolution>,
    journal: Option<JournalHandle>,
    executor: Option<Arc<dyn ActionExecutor>>,
    context_provider: Option<Arc<dyn ContextProvider>>,
    atspi_provider: Option<Arc<AtspiProvider>>,
    context_cancels: HashMap<u64, CancellationToken>,
    watchdog: Option<Arc<Watchdog>>,
    guard: SessionGuard,
    desktop_check: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    model_socket: Option<PathBuf>,
    expected_target: Option<String>,
    pending_journal: Vec<PendingJournalRecord>,
    paused: Option<String>,
    deferred_execution: Option<PendingActionExecution>,
    deferred_confirmation: Option<DeferredConfirmation>,
    metrics: Arc<SpanRecorder>,
}

type RequestResult = Result<(Value, Option<Arc<OwnedFd>>), (ErrorCode, String)>;

fn error_code_name(code: ErrorCode) -> String {
    serde_json::to_value(code)
        .ok()
        .and_then(|value| value.as_str().map(ToOwned::to_owned))
        .unwrap_or_else(|| format!("{code:?}"))
}

fn fail(code: ErrorCode, message: impl Into<String>) -> RequestResult {
    Err((code, message.into()))
}

fn session_error(error: SessionError) -> (ErrorCode, String) {
    let code = match error {
        SessionError::UserAuthorizationRequired => ErrorCode::SessionInvalid,
        SessionError::AlreadyActive => ErrorCode::SessionExists,
        SessionError::NotActive => ErrorCode::SessionNotActive,
        SessionError::InvalidHandle => ErrorCode::SessionInvalid,
        SessionError::RecoveryRejected => ErrorCode::RecoveryRejected,
        SessionError::RebindUnauthorized => ErrorCode::RebindUnauthorized,
        SessionError::BudgetExhausted => ErrorCode::BudgetExhausted,
        SessionError::RandomnessUnavailable(_) => ErrorCode::Internal,
        SessionError::InvalidBudget(_) => ErrorCode::SchemaInvalid,
    };
    (code, error.to_string())
}

fn frame_error(error: FrameError) -> (ErrorCode, String) {
    let code = match error {
        FrameError::UnknownFrame(_) | FrameError::UnknownLease { .. } => ErrorCode::UnknownLease,
        _ => ErrorCode::Internal,
    };
    (code, error.to_string())
}

/// Maximum serialized AT-SPI JSON budget embedded in `context.get`.
pub const MAX_CONTEXT_ATSPI_BYTES: usize = 12 * 1024;

/// Serialize untrusted AT-SPI nodes within a strict byte budget.
pub fn bounded_atspi_context_json(nodes: &[UiNode], max_bytes: usize) -> Value {
    let mut kept = Vec::new();
    let mut used = 64_usize;
    let mut truncated = false;
    for node in nodes {
        let mut clean = node.clone();
        clean.trusted = false;
        let Ok(value) = serde_json::to_value(&clean) else {
            continue;
        };
        let encoded_len = serde_json::to_vec(&value).map(|b| b.len() + 1).unwrap_or(0);
        if encoded_len == 0 || used.saturating_add(encoded_len) > max_bytes {
            truncated = true;
            break;
        }
        used = used.saturating_add(encoded_len);
        kept.push(value);
    }
    let mut obj = serde_json::Map::new();
    obj.insert("provenance".to_owned(), json!("untrusted_atspi"));
    obj.insert("nodes".to_owned(), Value::Array(kept));
    if truncated {
        obj.insert("truncated".to_owned(), json!(true));
    }
    Value::Object(obj)
}

fn assemble_context_payload(
    observation: Option<Value>,
    context_provider: Option<&Arc<dyn ContextProvider>>,
    atspi_provider: Option<&Arc<AtspiProvider>>,
    cancel: Option<&CancellationToken>,
) -> Value {
    let snapshot = context_provider.and_then(|provider| provider.snapshot().ok());
    let atspi_value = snapshot.as_ref().and_then(|snap| {
        let provider = atspi_provider?;
        let active = snap.active_window.as_ref()?;
        let pid = snap.client(&active.address).and_then(|client| client.pid);
        let window = AtspiWindow {
            address: active.address.clone(),
            app_class: active.class.clone(),
            title: active.title.clone(),
            pid,
        };
        let nodes = match cancel {
            Some(token) => {
                provider.focused_nodes_cancellable(&window, DEFAULT_ATSPI_DEADLINE, token)?
            }
            None => provider.focused_nodes(&window, DEFAULT_ATSPI_DEADLINE)?,
        };
        if nodes.is_empty() {
            return None;
        }
        Some(bounded_atspi_context_json(&nodes, MAX_CONTEXT_ATSPI_BYTES))
    });
    let mut payload = match snapshot {
        Some(snap) => snap.to_context_json(),
        None => json!({
            "active": Value::Null,
            "monitors": [],
            "clients": [],
        }),
    };
    if let Some(obj) = payload.as_object_mut() {
        obj.insert("observation".to_owned(), json!(observation));
        obj.insert("source".to_owned(), json!("daemon"));
        if let Some(atspi) = atspi_value {
            obj.insert("atspi".to_owned(), atspi);
        }
    }
    payload
}

pub(crate) const CAPTURE_SUSPENDED_MSG: &str = "capture suspended during confirmation";

impl ServerState {
    fn new(config: &ServerConfig, allowed_uid: u32, frame_epoch: u32) -> Result<Self, ServerError> {
        let sessions = SessionManager::new(config.mode, config.budget.clone())
            .map_err(ServerError::Session)?;
        Ok(Self {
            sessions,
            policy: DaemonPolicy::new(config.policy.clone()),
            frames: FrameRegistry::for_epoch(frame_epoch),
            pending_frame: None,
            latest_frame: None,
            presented_frames: VecDeque::new(),
            generation: 0,
            task_fencing: false,
            capture_on_demand: false,
            foreground_capture_until: None,
            perception_capture_until: None,
            cancelled_task_generation: 0,
            latest_task_generation: 0,
            observation: None,
            confirmation: ConfirmationBroker::new(
                config.surface_launcher.clone(),
                allowed_uid,
                config.surface_timeout,
            ),
            confirmation_starting: None,
            active_window_address: String::new(),
            executing: None,
            confirmation_ttl_seconds: config.confirmation_ttl_seconds,
            grants: UserGrants::default(),
            delegated_apps: HashMap::new(),
            connections: HashMap::new(),
            all_connections: HashMap::new(),
            shutting_down: false,
            outstanding_leases: HashMap::new(),
            pending_action: None,
            last_resolution: None,
            journal: config.journal.clone(),
            executor: config.executor.clone(),
            context_provider: config.context_provider.clone(),
            atspi_provider: config.atspi_provider.clone(),
            context_cancels: HashMap::new(),
            watchdog: config.watchdog.clone(),
            guard: SessionGuard::new(None, None, None),
            desktop_check: config.desktop_check.clone(),
            model_socket: config.model_socket.clone(),
            expected_target: None,
            pending_journal: Vec::new(),
            paused: None,
            deferred_execution: None,
            deferred_confirmation: None,
            metrics: Arc::new(SpanRecorder::new()),
        })
    }

    fn rebuild_guard(&mut self, session_id: Option<String>) {
        let expected_target = self.expected_target.clone().or_else(|| {
            self.observation
                .as_ref()
                .map(|obs| target_identity(&obs.target))
        });
        self.generation = self.generation.wrapping_add(1);
        self.guard.bind_session(session_id, expected_target);
        self.guard.set_target_identity(
            self.observation
                .as_ref()
                .map(|o| target_identity(&o.target)),
        );
    }

    fn clear_delegations(&mut self) {
        for token in self.delegated_apps.drain().map(|(_, token)| token) {
            token.cancel();
        }
    }

    fn active_session_id(&self) -> Option<String> {
        self.sessions
            .active()
            .map(|session| session.handle().id.clone())
    }

    fn has_bound_session(&self) -> bool {
        self.sessions.active().is_some_and(|session| {
            session.is_bound() && self.connections.contains_key(&session.connection_id())
        })
    }

    fn queue_journal(&mut self, kind: &str, session_id: Option<&str>, data: Value) {
        if self.journal.is_some() {
            self.pending_journal.push(PendingJournalRecord {
                kind: kind.to_owned(),
                session_id: session_id.map(ToOwned::to_owned),
                data,
            });
        }
    }

    fn take_pending_journal(&mut self) -> Vec<PendingJournalRecord> {
        std::mem::take(&mut self.pending_journal)
    }

    fn journal_session_snapshot(&mut self) {
        let Some(session) = self.sessions.active_mut() else {
            return;
        };
        let snapshot = session.snapshot();
        let session_id = snapshot.handle.id.clone();
        let data = serde_json::to_value(snapshot).unwrap_or(Value::Null);
        self.queue_journal("session.snapshot", Some(&session_id), data);
    }

    fn validate_dispatch(
        &self,
        pending: &PendingActionExecution,
    ) -> Result<(), (ErrorCode, String)> {
        if let Some(reason) = &self.paused {
            return Err((
                ErrorCode::InjectionSuspended,
                format!("daemon is paused: {reason}"),
            ));
        }
        if pending
            .delegation
            .as_ref()
            .is_some_and(CancellationToken::is_cancelled)
        {
            return Err((
                ErrorCode::InjectionSuspended,
                "app delegation revoked".into(),
            ));
        }
        if pending
            .approval_deadline
            .is_some_and(|expiry| expiry.expired(unix_now_seconds()))
        {
            return Err((
                ErrorCode::PolicyDenied,
                "confirmation expired before release".into(),
            ));
        }
        if pending.generation != self.generation {
            return Err((
                ErrorCode::StaleTarget,
                "desktop changed during dispatch".to_owned(),
            ));
        }
        let check = if matches!(pending.proposal.action, Action::Wait | Action::Stop) {
            self.guard.assert_session()
        } else {
            self.guard.assert_actionable()
        };
        if let Err(block) = check {
            return Err(match block {
                GuardBlock::Locked => (
                    ErrorCode::InjectionSuspended,
                    "session is locked".to_owned(),
                ),
                GuardBlock::Suspended => (
                    ErrorCode::InjectionSuspended,
                    "system is suspended".to_owned(),
                ),
                GuardBlock::VtMismatch { expected, actual } => (
                    ErrorCode::InjectionSuspended,
                    format!("vt mismatch: expected {expected}, got {actual:?}"),
                ),
                GuardBlock::SessionMismatch { expected, actual } => (
                    ErrorCode::SessionInvalid,
                    format!("session mismatch: expected {expected}, got {actual:?}"),
                ),
                GuardBlock::TargetMismatch { expected, actual } => (
                    ErrorCode::StaleTarget,
                    format!("target mismatch: expected {expected}, got {actual:?}"),
                ),
                GuardBlock::Paused(reason) => (
                    ErrorCode::InjectionSuspended,
                    format!("session guard paused: {reason}"),
                ),
            });
        }
        let Some(session) = self.sessions.active() else {
            return Err((
                ErrorCode::SessionNotActive,
                "session is no longer active".to_owned(),
            ));
        };
        if session.handle().id != pending.session_id {
            return Err((
                ErrorCode::SessionInvalid,
                "session changed before dispatch".to_owned(),
            ));
        }
        if session.connection_id() != pending.connection_id {
            return Err((
                ErrorCode::SessionInvalid,
                "connection lease changed before dispatch".to_owned(),
            ));
        }
        let Some(record) = self.connections.get(&pending.connection_id) else {
            return Err((
                ErrorCode::SessionInvalid,
                "agent connection is no longer live".to_owned(),
            ));
        };
        if session.expired() {
            return Err((
                ErrorCode::BudgetExhausted,
                "session deadline elapsed".into(),
            ));
        }
        if self.watchdog.as_ref().is_some_and(|clock| clock.expired()) || !record.connected() {
            return Err((ErrorCode::InjectionSuspended, "agent unavailable".into()));
        }
        if record.lease != session.connection_lease() {
            return Err((
                ErrorCode::SessionInvalid,
                "connection lease was revoked before dispatch".to_owned(),
            ));
        }
        let daemon_local = matches!(
            pending.proposal.action,
            Action::Wait
                | Action::OverlayPoint
                | Action::OverlayCircle
                | Action::OverlayText
                | Action::OverlayClear
                | Action::Stop
        );
        if !daemon_local
            && !self.action_observation_fresh(
                &pending.proposal,
                pending.connection_id,
                pending.focus.as_ref(),
            )
        {
            return Err((
                ErrorCode::StaleTarget,
                "target or observation changed before dispatch".to_owned(),
            ));
        }
        Ok(())
    }

    fn action_observation_fresh(
        &self,
        action: &ActionProposal,
        connection_id: u64,
        focus: Option<&CheckedFocus>,
    ) -> bool {
        let Some(observation) = &self.observation else {
            return false;
        };
        if observation.is_fresh_for(&action.target) {
            return true;
        }
        if accepts_monitor_advance(action, &observation.target) {
            return true;
        }
        let Some(latest) = &self.latest_frame else {
            return false;
        };
        latest.generation == self.generation
            && latest.observation.target == observation.target
            && self.presented_frames.iter().any(|(owner, frame)| {
                *owner == connection_id
                    && frame.matches(latest, action, focus.and_then(|focus| focus.caret))
            })
    }

    fn capture_allowed(&self) -> bool {
        self.paused.is_none()
            && self.guard.assert_session().is_ok()
            && !self.confirmation.injection_suspended()
            && self.confirmation_starting.is_none()
    }

    fn publish_live_frame(&mut self, mut frame: BgraFrame) -> Result<u64, FrameError> {
        if !self.capture_allowed() {
            return Err(FrameError::InvalidFrame(CAPTURE_SUSPENDED_MSG));
        }
        let seq = self.frames.next_seq();
        frame.target.observation_seq = seq;
        self.publish_frame(frame)
    }

    fn publish_live_sealed_frame(&mut self, frame: Frame) -> Result<u64, FrameError> {
        if !self.capture_allowed() {
            return Err(FrameError::InvalidFrame(CAPTURE_SUSPENDED_MSG));
        }
        let Frame {
            fd,
            target,
            width,
            height,
            stride,
            format,
            timestamp,
            ..
        } = frame;
        if format != crate::frames::PixelFormat::Bgra {
            return Err(FrameError::InvalidFrame("unsupported live frame format"));
        }
        let seq = self.frames.next_seq();
        let mut target = target;
        target.observation_seq = seq;
        let lease =
            self.frames
                .adopt_sealed_fd(fd, target.clone(), width, height, stride, timestamp)?;
        if let Some(old) = self.pending_frame.replace(lease) {
            let _ = self.frames.release(old.seq(), old.lease());
        }
        self.guard
            .set_target_identity(Some(target_identity(&target)));
        self.observation = Some(skynet_protocol::ObservationState::new(target));
        Ok(seq)
    }

    fn clear_stale_target_and_frames(&mut self) {
        self.generation = self.generation.wrapping_add(1);
        if let Some(old) = self.pending_frame.take() {
            let _ = self.frames.release(old.seq(), old.lease());
        }
        self.observation = None;
        self.latest_frame = None;
        self.presented_frames.clear();
        self.guard.set_target_identity(None);
    }

    fn record_confirmation_resolution(
        &mut self,
        confirmation_id: &str,
        approved: bool,
        executed: bool,
        error: Option<&str>,
        session_id: Option<&str>,
    ) {
        self.queue_journal(
            "confirmation.resolved",
            session_id,
            json!({
                "confirmation_id": confirmation_id,
                "approved": approved,
                "executed": executed,
                "error": error.map(sanitize_message),
            }),
        );
    }

    fn publish_frame(&mut self, frame: BgraFrame) -> Result<u64, FrameError> {
        let target = frame.target.clone();
        let lease = self.frames.publish(frame)?;
        let seq = lease.seq();
        if let Some(old) = self.pending_frame.replace(lease) {
            let _ = self.frames.release(old.seq(), old.lease());
        }
        self.guard
            .set_target_identity(Some(target_identity(&target)));
        self.observation = Some(skynet_protocol::ObservationState::new(target));
        Ok(seq)
    }

    fn release_connection_leases(&mut self, connection_id: u64) {
        self.presented_frames
            .retain(|(owner, _)| *owner != connection_id);
        if let Some(leases) = self.outstanding_leases.remove(&connection_id) {
            for (seq, lease) in leases {
                let _ = self.frames.release(seq, lease);
            }
        }
    }

    fn cancel_pending_confirmation(&mut self, reason: &str) {
        let pending_id = self
            .pending_action
            .as_ref()
            .map(|pending| pending.view.confirmation_id.clone())
            .or_else(|| {
                self.confirmation
                    .pending_view()
                    .map(|view| view.confirmation_id)
            });
        if self.confirmation.injection_suspended() {
            self.confirmation.cancel_pending();
        }
        if let Some(pending) = self.pending_action.take() {
            let confirmation_id = pending.view.confirmation_id;
            self.last_resolution = Some(ConfirmationResolution {
                confirmation_id: confirmation_id.clone(),
                approved: false,
                executed: false,
                error: Some(reason.to_owned()),
            });
            let session_id = self.active_session_id();
            self.record_confirmation_resolution(
                &confirmation_id,
                false,
                false,
                Some(reason),
                session_id.as_deref(),
            );
        } else if let Some(confirmation_id) = pending_id {
            let session_id = self.active_session_id();
            self.record_confirmation_resolution(
                &confirmation_id,
                false,
                false,
                Some(reason),
                session_id.as_deref(),
            );
        }
    }

    fn cleanup_connection(&mut self, connection_id: u64) {
        if let Some(token) = self.context_cancels.remove(&connection_id) {
            token.cancel();
        }
        if let Some(executor) = &self.executor {
            executor.cancel_connection(connection_id);
        }
        self.release_connection_leases(connection_id);
        if self
            .pending_action
            .as_ref()
            .is_some_and(|pending| pending.connection_id == connection_id)
        {
            self.cancel_pending_confirmation("connection_closed");
        }
        let active_session = self
            .sessions
            .active()
            .filter(|session| session.connection_id() == connection_id)
            .map(|session| session.handle().id.clone());
        if let Some(record) = self.connections.get(&connection_id) {
            let lease = record.lease.clone();
            let is_current = self
                .sessions
                .active()
                .is_some_and(|session| session.connection_lease() == lease);
            if is_current || self.connections.contains_key(&connection_id) {
                self.connections.remove(&connection_id);
            }
        }
        self.all_connections.remove(&connection_id);
        if let Some(session_id) = active_session {
            self.clear_delegations();
            self.paused.get_or_insert_with(|| "agent_disconnect".into());
            self.clear_stale_target_and_frames();
            self.queue_journal(
                "stop",
                Some(&session_id),
                json!({"source": StopSource::AgentDisconnect.as_str()}),
            );
        }
    }

    fn retire_lease(&mut self, connection_id: u64, reason: &str) {
        if let Some(token) = self.context_cancels.remove(&connection_id) {
            token.cancel();
        }
        self.release_connection_leases(connection_id);
        if self
            .pending_action
            .as_ref()
            .is_some_and(|pending| pending.connection_id == connection_id)
        {
            self.cancel_pending_confirmation(reason);
        }
    }

    fn revoke_connection(&mut self, connection_id: u64, reason: &str) {
        // The executor permanently blocks revoked sockets. A same-socket
        // rebind invalidates old execution tokens via the generation instead.
        if let Some(executor) = &self.executor {
            executor.cancel_connection(connection_id);
        }
        self.retire_lease(connection_id, reason);
        if let Some(record) = self.connections.remove(&connection_id) {
            let _ = record.notify.shutdown(Shutdown::Both);
        }
        self.all_connections.remove(&connection_id);
    }

    fn verify_connection(
        &self,
        connection_id: u64,
        handle: Option<&str>,
    ) -> Result<&SessionState, (ErrorCode, String)> {
        let Some(session) = self.sessions.active() else {
            return Err((
                ErrorCode::SessionNotActive,
                "no session is active".to_owned(),
            ));
        };
        if let Some(handle) = handle
            && session.handle().id != handle
        {
            return Err((
                ErrorCode::SessionInvalid,
                "session handle does not match".to_owned(),
            ));
        }
        if session.connection_id() != connection_id {
            return Err((
                ErrorCode::SessionInvalid,
                "connection does not hold the active session lease".to_owned(),
            ));
        }
        let Some(record) = self.connections.get(&connection_id) else {
            return Err((
                ErrorCode::SessionInvalid,
                "connection has no active session lease".to_owned(),
            ));
        };
        if record.lease != session.connection_lease() {
            return Err((
                ErrorCode::SessionInvalid,
                "connection lease was revoked".to_owned(),
            ));
        }
        Ok(session)
    }

    fn pump_confirmation(&mut self, wait: Duration) -> Result<PumpOutcome, ConfirmationError> {
        if !self.confirmation.injection_suspended() {
            return Ok(PumpOutcome::Idle);
        }
        let outcome = match self.confirmation.poll_decision(Some(wait)) {
            Ok(Some(outcome)) => outcome,
            Ok(None) => return Ok(PumpOutcome::Pending),
            Err(error) => {
                let session_id = self.active_session_id();
                if let Some(pending) = self.pending_action.take() {
                    let message = sanitize_message(&error.to_string());
                    self.last_resolution = Some(ConfirmationResolution {
                        confirmation_id: pending.view.confirmation_id.clone(),
                        approved: false,
                        executed: false,
                        error: Some(message.clone()),
                    });
                    self.record_confirmation_resolution(
                        &pending.view.confirmation_id,
                        false,
                        false,
                        Some(&message),
                        session_id.as_deref(),
                    );
                }
                return Err(error);
            }
        };
        let Some(pending) = self.pending_action.take() else {
            return Ok(PumpOutcome::Complete(Some(outcome)));
        };
        let session_id = self.active_session_id();
        match &outcome {
            ConfirmationOutcome::Approved(capability) => {
                let observation_fresh = self.action_observation_fresh(
                    &pending.proposal,
                    pending.connection_id,
                    pending.focus.as_ref(),
                );
                if !observation_fresh || self.generation != pending.generation {
                    self.confirmation.invalidate(capability);
                    self.last_resolution = Some(ConfirmationResolution {
                        confirmation_id: pending.view.confirmation_id.clone(),
                        approved: true,
                        executed: false,
                        error: Some("target_or_observation_changed".to_owned()),
                    });
                    self.record_confirmation_resolution(
                        &pending.view.confirmation_id,
                        true,
                        false,
                        Some("target_or_observation_changed"),
                        session_id.as_deref(),
                    );
                    return Ok(PumpOutcome::Complete(Some(outcome)));
                }
                if let Some(reason) = self.paused.clone() {
                    self.confirmation.invalidate(capability);
                    self.last_resolution = Some(ConfirmationResolution {
                        confirmation_id: pending.view.confirmation_id.clone(),
                        approved: true,
                        executed: false,
                        error: Some(format!("paused:{reason}")),
                    });
                    self.record_confirmation_resolution(
                        &pending.view.confirmation_id,
                        true,
                        false,
                        Some(&format!("paused:{reason}")),
                        session_id.as_deref(),
                    );
                    return Ok(PumpOutcome::Complete(Some(outcome)));
                }
                let verified = self.confirmation.redeem(
                    capability,
                    &pending.proposal,
                    pending.view.observation_seq,
                    unix_now_seconds(),
                );
                match verified {
                    Ok(()) => {
                        let recorded = self
                            .sessions
                            .active_mut()
                            .map(SessionState::record_step)
                            .transpose();
                        match recorded {
                            Ok(Some(())) => {
                                self.executing = Some(ExecutionFocus::for_proposal(
                                    &pending.proposal,
                                    true,
                                    pending.focus.as_ref(),
                                ));
                                self.journal_session_snapshot();
                                let session_id = self
                                    .active_session_id()
                                    .unwrap_or_else(|| pending.view.confirmation_id.clone());
                                let execution = PendingActionExecution {
                                    request_id: pending.request_id.clone(),
                                    prompt: pending.prompt,
                                    approval_deadline: Some(pending.view.deadline),
                                    generation: pending.generation,
                                    model: pending.model,
                                    focus: pending.focus,
                                    delegation: None,
                                    connection_id: pending.connection_id,
                                    proposal: pending.proposal.clone(),
                                    decision: "confirm",
                                    reason: pending.reason_name.clone(),
                                    session_id,
                                    confirmation_id: Some(pending.view.confirmation_id.clone()),
                                    notify_stream: self
                                        .connections
                                        .get(&pending.connection_id)
                                        .and_then(|record| record.notify.try_clone().ok()),
                                    dispatch_seq: None,
                                };
                                return Ok(PumpOutcome::Execute {
                                    outcome,
                                    execution: Box::new(execution),
                                });
                            }
                            Ok(None) => {
                                self.last_resolution = Some(ConfirmationResolution {
                                    confirmation_id: pending.view.confirmation_id.clone(),
                                    approved: true,
                                    executed: false,
                                    error: Some("session_not_active".to_owned()),
                                });
                                self.record_confirmation_resolution(
                                    &pending.view.confirmation_id,
                                    true,
                                    false,
                                    Some("session_not_active"),
                                    session_id.as_deref(),
                                );
                            }
                            Err(error) => {
                                let message = error.to_string();
                                self.last_resolution = Some(ConfirmationResolution {
                                    confirmation_id: pending.view.confirmation_id.clone(),
                                    approved: true,
                                    executed: false,
                                    error: Some(message.clone()),
                                });
                                self.record_confirmation_resolution(
                                    &pending.view.confirmation_id,
                                    true,
                                    false,
                                    Some(&message),
                                    session_id.as_deref(),
                                );
                            }
                        }
                    }
                    Err(error) => {
                        let message = error.to_string();
                        self.last_resolution = Some(ConfirmationResolution {
                            confirmation_id: pending.view.confirmation_id.clone(),
                            approved: true,
                            executed: false,
                            error: Some(message.clone()),
                        });
                        self.record_confirmation_resolution(
                            &pending.view.confirmation_id,
                            true,
                            false,
                            Some(&message),
                            session_id.as_deref(),
                        );
                    }
                }
            }
            ConfirmationOutcome::Denied => {
                self.last_resolution = Some(ConfirmationResolution {
                    confirmation_id: pending.view.confirmation_id.clone(),
                    approved: false,
                    executed: false,
                    error: Some("denied".to_owned()),
                });
                self.record_confirmation_resolution(
                    &pending.view.confirmation_id,
                    false,
                    false,
                    Some("denied"),
                    session_id.as_deref(),
                );
            }
            ConfirmationOutcome::TimedOut => {
                self.last_resolution = Some(ConfirmationResolution {
                    confirmation_id: pending.view.confirmation_id.clone(),
                    approved: false,
                    executed: false,
                    error: Some("timeout".to_owned()),
                });
                self.record_confirmation_resolution(
                    &pending.view.confirmation_id,
                    false,
                    false,
                    Some("timeout"),
                    session_id.as_deref(),
                );
            }
        }
        Ok(PumpOutcome::Complete(Some(outcome)))
    }

    fn handle_request(
        &mut self,
        connection_id: u64,
        request: &Request,
        validated: ValidatedPayload,
        notify_stream: Option<UnixStream>,
        checks: ProposalChecks,
    ) -> RequestResult {
        let ProposalChecks {
            focus: focus_check,
            model,
            delegation,
        } = checks;
        let op_decision = self.policy.engine().evaluate_op(request.op);
        if !op_decision.is_allow() {
            return fail(ErrorCode::PolicyDenied, "op_not_allowed");
        }
        match (request.op, validated) {
            (
                Op::SessionStart,
                ValidatedPayload::SessionStart {
                    task_fencing,
                    capture_on_demand,
                },
            ) => {
                if let Some(reason) = self.paused.clone() {
                    return fail(
                        ErrorCode::InjectionSuspended,
                        format!("daemon is paused: {reason}"),
                    );
                }
                let authorized = self.grants.start;
                let started = match self.sessions.start(connection_id, authorized) {
                    Ok(started) => {
                        self.grants.start = false;
                        started
                    }
                    Err(error) => {
                        let (code, message) = session_error(error);
                        return fail(code, message);
                    }
                };
                if let Some(stream) = notify_stream {
                    self.connections.insert(
                        connection_id,
                        ConnectionRecord {
                            lease: started.connection_lease.id.clone(),
                            notify: stream,
                        },
                    );
                }
                self.task_fencing = task_fencing;
                self.capture_on_demand = capture_on_demand;
                self.foreground_capture_until = None;
                self.perception_capture_until = None;
                self.cancelled_task_generation = 0;
                self.latest_task_generation = 0;
                self.rebuild_guard(Some(started.handle.id.clone()));
                self.clear_delegations();
                self.queue_journal(
                    "session.started",
                    Some(&started.handle.id),
                    json!({
                        "mode": started.mode.as_str(),
                        "handle": started.handle,
                    }),
                );
                self.journal_session_snapshot();
                Ok((
                    json!({
                        "session_handle": started.handle,
                        "handle": started.handle,
                        "recovery_token": started.recovery_token,
                        "connection_lease": started.connection_lease.id,
                        "task_fencing": task_fencing,
                        "capture_on_demand": capture_on_demand,
                        "mode": started.mode.as_str(),
                    }),
                    None,
                ))
            }
            (Op::SessionRebind, ValidatedPayload::SessionRebind { recovery_token }) => {
                let Some(handle_id) = request.session_handle.clone() else {
                    return fail(
                        ErrorCode::SchemaInvalid,
                        "session.rebind requires a session_handle",
                    );
                };
                let authorized = self.grants.rebind.as_deref() == Some(handle_id.as_str());
                let rebound = match self.sessions.rebind(
                    connection_id,
                    &handle_id,
                    &recovery_token,
                    authorized,
                ) {
                    Ok(rebound) => {
                        self.grants.rebind = None;
                        rebound
                    }
                    Err(error) => {
                        let (code, message) = session_error(error);
                        return fail(code, message);
                    }
                };
                if rebound.revoked_connection_id == connection_id {
                    // Even on the same socket the old lease's prompt and frames are stale.
                    self.retire_lease(connection_id, "session_rebound");
                } else {
                    // A rebind may beat EOF cleanup or follow a daemon restart.
                    // Authorization changes the owner, never acknowledges a pause.
                    if rebound.revoked_connection_id != 0 {
                        self.revoke_connection(rebound.revoked_connection_id, "connection_revoked");
                    }
                    self.paused.get_or_insert_with(|| "session_rebound".into());
                }
                if let Some(stream) = notify_stream {
                    self.connections.insert(
                        connection_id,
                        ConnectionRecord {
                            lease: rebound.connection_lease.id.clone(),
                            notify: stream,
                        },
                    );
                }
                self.clear_stale_target_and_frames();
                self.task_fencing = false;
                self.capture_on_demand = false;
                self.cancelled_task_generation = 0;
                self.latest_task_generation = 0;
                self.rebuild_guard(Some(handle_id));
                self.clear_delegations();
                self.queue_journal(
                    "session.rebound",
                    Some(&rebound.handle.id),
                    json!({
                        "mode": rebound.mode.as_str(),
                        "handle": rebound.handle,
                    }),
                );
                self.journal_session_snapshot();
                Ok((
                    json!({
                        "session_handle": rebound.handle,
                        "handle": rebound.handle,
                        "connection_lease": rebound.connection_lease.id,
                        "revoked_connection_lease": rebound.revoked_connection_lease,
                        "mode": rebound.mode.as_str(),
                    }),
                    None,
                ))
            }
            (Op::SessionEnd, ValidatedPayload::Empty) => {
                let active = match self.sessions.active() {
                    Some(active) => active,
                    None => return fail(ErrorCode::SessionNotActive, "no session is active"),
                };
                let target_id = request
                    .session_handle
                    .clone()
                    .unwrap_or_else(|| active.handle().id.clone());
                if active.connection_id() != 0 && active.connection_id() != connection_id {
                    return fail(
                        ErrorCode::SessionInvalid,
                        "connection does not hold the active session lease",
                    );
                }
                let authorized = self.grants.end.as_deref() == Some(target_id.as_str());
                let ended: EndedSession =
                    match self.sessions.end(connection_id, &target_id, authorized) {
                        Ok(ended) => {
                            self.grants.end = None;
                            ended
                        }
                        Err(error) => {
                            let (code, message) = session_error(error);
                            return fail(code, message);
                        }
                    };
                if let Some(executor) = &self.executor {
                    executor.cancel_connection(connection_id);
                }
                self.cancel_pending_confirmation("session_ended");
                self.release_connection_leases(connection_id);
                self.connections.remove(&connection_id);
                self.clear_stale_target_and_frames();
                self.rebuild_guard(None);
                self.clear_delegations();
                self.queue_journal("session.ended", Some(&ended.session_id), json!({}));
                Ok((
                    json!({
                        "session_id": ended.session_id,
                        "revoked_connection_lease": ended.revoked_connection_lease,
                    }),
                    None,
                ))
            }
            (Op::SessionStatus, ValidatedPayload::Empty) => {
                let session = match self
                    .verify_connection(connection_id, request.session_handle.as_deref())
                {
                    Ok(session) => session,
                    Err((code, message)) => return fail(code, message),
                };
                let handle = session.handle().clone();
                let mode = session.mode();
                let lease = session.connection_lease().to_owned();
                let budget = self
                    .sessions
                    .active_mut()
                    .map(SessionState::budget_usage)
                    .unwrap_or(Value::Null);
                Ok((
                    json!({
                        "active": true,
                        "paused": self.paused,
                        "handle": handle,
                        "session_handle": handle,
                        "mode": mode.as_str(),
                        "connection_lease": lease,
                        "budget": budget,
                    }),
                    None,
                ))
            }
            (Op::ContextGet, ValidatedPayload::Empty) => {
                if let Err((code, message)) =
                    self.verify_connection(connection_id, request.session_handle.as_deref())
                {
                    return fail(code, message);
                }
                let observation = self.observation.as_ref().map(|observation| {
                    json!({
                        "target": observation.target,
                        "seq": observation.seq,
                    })
                });
                let payload = assemble_context_payload(
                    observation,
                    self.context_provider.as_ref(),
                    self.atspi_provider.as_ref(),
                    None,
                );
                Ok((payload, None))
            }
            (
                Op::ActionPropose,
                ValidatedPayload::ActionPropose {
                    action,
                    task_generation,
                },
            ) => {
                let action = *action;
                let Some(handle) = request.session_handle.as_deref() else {
                    return fail(
                        ErrorCode::SchemaInvalid,
                        "action.propose requires a session_handle",
                    );
                };
                let session_id = match self.verify_connection(connection_id, Some(handle)) {
                    Ok(session) => session.handle().id.clone(),
                    Err((code, message)) => return fail(code, message),
                };
                if self.task_fencing
                    && !task_generation.is_some_and(|generation| {
                        generation > self.cancelled_task_generation
                            && generation >= self.latest_task_generation
                    })
                {
                    return fail(
                        ErrorCode::InjectionSuspended,
                        "stale or missing task generation",
                    );
                }
                if let Some(reason) = self.paused.clone() {
                    return fail(
                        ErrorCode::InjectionSuspended,
                        format!("daemon is paused: {reason}"),
                    );
                }
                if self.executing.is_some()
                    || self.confirmation.injection_suspended()
                    || self.confirmation_starting.is_some()
                {
                    return fail(
                        ErrorCode::InjectionSuspended,
                        "pending confirmation suspends all agent-requested injection",
                    );
                }
                if self.task_fencing {
                    self.latest_task_generation =
                        task_generation.expect("validated task generation");
                }
                let snapshot = self
                    .sessions
                    .active_mut()
                    .map(SessionState::budget_snapshot)
                    .unwrap_or_else(|| {
                        skynet_protocol::BudgetSnapshot::from_budget(&SessionBudget::default())
                    });
                let mode = self
                    .sessions
                    .active()
                    .map(SessionState::mode)
                    .unwrap_or(SessionMode::Balanced);
                let observation = self.observation.clone();
                let metrics = Arc::clone(&self.metrics);
                let mut span = metrics.start(
                    SpanName::Policy,
                    CorrelationIds::new()
                        .request(request.id.clone())
                        .frame(action.target.observation_seq.to_string())
                        .action(action.id.clone()),
                );
                let expired_coordinate_frame = self.capture_on_demand
                    && matches!(
                        action.action,
                        Action::Click | Action::Drag | Action::Move | Action::Scroll
                    )
                    && self
                        .latest_frame
                        .as_ref()
                        .is_some_and(|frame| frame.published_at.elapsed() > Duration::from_secs(1));
                let verified_observation = (!expired_coordinate_frame
                    && self.action_observation_fresh(
                        &action,
                        connection_id,
                        focus_check.as_ref().ok().and_then(Option::as_ref),
                    ))
                .then(|| skynet_protocol::ObservationState::new(action.target.clone()));
                let decision = self.policy.evaluate_for_session(
                    &action,
                    mode,
                    snapshot,
                    verified_observation.as_ref(),
                );
                let (mut decision, focus) = match focus_check {
                    Err(reason) if !decision.is_deny() => {
                        (skynet_protocol::PolicyDecision::deny(reason), None)
                    }
                    other => (decision, other.ok().flatten()),
                };
                let delegation = delegation.filter(|token| {
                    matches!(
                        decision,
                        skynet_protocol::PolicyDecision::Confirm {
                            reason: skynet_protocol::ConfirmReason::UnknownRawInput
                        }
                    ) && !token.is_cancelled()
                });
                if delegation.is_some() {
                    decision = skynet_protocol::PolicyDecision::allow(
                        skynet_protocol::AllowReason::DelegatedAtspiPointer,
                    );
                }
                let (decision_name, reason_name): (&str, String) = match &decision {
                    skynet_protocol::PolicyDecision::Allow { reason } => {
                        ("allow", allow_reason_name(reason).to_owned())
                    }
                    skynet_protocol::PolicyDecision::Deny { reason } => {
                        ("deny", deny_reason_name(reason))
                    }
                    skynet_protocol::PolicyDecision::Confirm { reason } => {
                        ("confirm", confirm_reason_name(reason).to_owned())
                    }
                    skynet_protocol::PolicyDecision::Ask { reason } => {
                        ("ask", ask_reason_name(reason).to_owned())
                    }
                };
                span.set_attribute("action", action.action.wire_name());
                span.set_attribute("decision", decision_name);
                span.set_attribute("reason", reason_name.clone());
                if let Some(seq) = observation.as_ref().map(|obs| obs.seq) {
                    span.set_attribute("observation_seq", seq);
                }
                drop(span);
                self.queue_journal(
                    "policy.decision",
                    Some(&session_id),
                    json!({
                        "action_id": audit_id(&action.id),
                        "decision": decision_name,
                        "reason": reason_name,
                    }),
                );
                match decision {
                    skynet_protocol::PolicyDecision::Allow { reason } => {
                        let recorded = self
                            .sessions
                            .active_mut()
                            .map(SessionState::record_step)
                            .transpose();
                        if let Err(error) = recorded {
                            let (code, message) = session_error(error);
                            return fail(code, message);
                        }
                        self.journal_session_snapshot();
                        if action.action == Action::Stop {
                            self.clear_delegations();
                        }
                        self.executing = Some(ExecutionFocus::for_proposal(&action, false, None));
                        self.deferred_execution = Some(PendingActionExecution {
                            request_id: request.id.clone(),
                            prompt: None,
                            approval_deadline: None,
                            generation: self.generation,
                            model,
                            focus,
                            delegation,
                            connection_id,
                            proposal: action.clone(),
                            decision: "allow",
                            reason: allow_reason_name(&reason).to_owned(),
                            session_id,
                            confirmation_id: None,
                            notify_stream,
                            dispatch_seq: None,
                        });
                        Ok((Value::Null, None))
                    }
                    skynet_protocol::PolicyDecision::Deny { reason } => {
                        fail(deny_error_code(&reason), deny_reason_name(&reason))
                    }
                    skynet_protocol::PolicyDecision::Confirm { reason } => {
                        let spec = match self
                            .confirmation
                            .spawn_spec(&action, self.confirmation_ttl_seconds)
                        {
                            Ok(spec) => spec,
                            Err(error) => return fail(error.wire_code(), error.to_string()),
                        };
                        let reason_name = confirm_reason_name(&reason).to_owned();
                        self.confirmation_starting = Some(if monitor_grim(&action) {
                            ConfirmationLaunch::MonitorScreenshot
                        } else {
                            ConfirmationLaunch::Other
                        });
                        self.deferred_confirmation = Some(DeferredConfirmation {
                            request_id: request.id.clone(),
                            terminal_binary: if action.action == Action::TerminalCommand {
                                self.policy.engine().config().restricted_terminal.clone()
                            } else {
                                None
                            },
                            generation: self.generation,
                            model,
                            focus,
                            spec,
                            proposal: action,
                            reason_name,
                            session_id,
                            connection_id,
                        });
                        Ok((Value::Null, None))
                    }
                    skynet_protocol::PolicyDecision::Ask { reason } => fail(
                        ErrorCode::PolicyDenied,
                        format!("ask:{}", ask_reason_name(&reason)),
                    ),
                }
            }
            (
                Op::FrameGet,
                ValidatedPayload::FrameGet {
                    fresh_after_seq,
                    max_width,
                },
            ) => {
                let Some(handle) = request.session_handle.as_deref() else {
                    return fail(
                        ErrorCode::SchemaInvalid,
                        "frame.get requires a session_handle",
                    );
                };
                if let Err((code, message)) = self.verify_connection(connection_id, Some(handle)) {
                    return fail(code, message);
                }
                if self.paused.is_some() || self.guard.assert_session().is_err() {
                    return fail(ErrorCode::InjectionSuspended, "frame delivery suspended");
                }
                if self
                    .outstanding_leases
                    .get(&connection_id)
                    .is_some_and(|leases| leases.len() >= MAX_OUTSTANDING_FRAME_LEASES)
                {
                    return fail(
                        ErrorCode::BudgetExhausted,
                        format!(
                            "too many outstanding frame leases (limit {MAX_OUTSTANDING_FRAME_LEASES})"
                        ),
                    );
                }
                if self.capture_on_demand
                    && self
                        .latest_frame
                        .as_ref()
                        .is_some_and(|frame| frame.published_at.elapsed() > Duration::from_secs(1))
                    && let Some(old) = self.pending_frame.take()
                {
                    let _ = self.frames.release(old.seq(), old.lease());
                }
                let available = self.pending_frame.as_ref().is_some_and(|lease| {
                    fresh_after_seq.is_none_or(|minimum| lease.seq() > minimum)
                        && max_width.is_none_or(|width| lease.frame().width <= width)
                });
                if !available {
                    return fail(ErrorCode::NoFreshFrame, "no fresh frame available");
                }
                let lease = self
                    .pending_frame
                    .take()
                    .expect("selected pending frame exists");
                let frame = lease.into_frame();
                let latest = self
                    .latest_frame
                    .as_ref()
                    .filter(|latest| latest.observation.seq == frame.seq);
                let capture_metadata = latest.map(|latest| json!({
                    "generation": latest.generation,
                    "age_ms": latest.published_at.elapsed().as_secs_f64() * 1000.0,
                    "capture_ms": latest.capture_duration.as_secs_f64() * 1000.0,
                    "active_window": latest.observation.active_window.as_ref().map(|window| json!({
                        "address": window.address,
                        "class": window.class,
                        "title": window.title,
                        "workspace_id": window.workspace_id,
                    })),
                }));
                if let Some(latest) = latest
                    && !request.id.starts_with("perception-")
                {
                    // Keep the pictures lent to the agent across frame.release.
                    // Inference can span many captures, but only two delivered
                    // observations and the latest capture retain descriptors.
                    self.presented_frames
                        .push_back((connection_id, Arc::clone(latest)));
                    if self.presented_frames.len() > 2 {
                        self.presented_frames.pop_front();
                    }
                }
                let Frame {
                    fd,
                    seq,
                    lease: lease_id,
                    target,
                    width,
                    height,
                    stride,
                    format,
                    timestamp,
                } = frame;
                self.outstanding_leases
                    .entry(connection_id)
                    .or_default()
                    .push((seq, lease_id));
                Ok((
                    json!({
                        "fd_index": 0,
                        "lease": lease_id.to_string(),
                        "seq": seq,
                        "target": target,
                        "width": width,
                        "height": height,
                        "format": format.as_str(),
                        "stride": stride,
                        "ts": timestamp,
                        "capture": capture_metadata,
                    }),
                    Some(fd),
                ))
            }
            (Op::FrameRelease, ValidatedPayload::FrameRelease { seq, lease }) => {
                let Some(handle) = request.session_handle.as_deref() else {
                    return fail(
                        ErrorCode::SchemaInvalid,
                        "frame.release requires a session_handle",
                    );
                };
                if let Err((code, message)) = self.verify_connection(connection_id, Some(handle)) {
                    return fail(code, message);
                }
                let entry = self
                    .outstanding_leases
                    .get_mut(&connection_id)
                    .and_then(|leases| {
                        leases.iter().position(|(entry_seq, entry_lease)| {
                            *entry_seq == seq && entry_lease.to_string() == lease
                        })
                    });
                let Some(index) = entry else {
                    return fail(ErrorCode::UnknownLease, "unknown frame lease");
                };
                let (_, lease_id) = self
                    .outstanding_leases
                    .get_mut(&connection_id)
                    .expect("outstanding lease list exists")
                    .remove(index);
                if let Some(leases) = self.outstanding_leases.get(&connection_id)
                    && leases.is_empty()
                {
                    self.outstanding_leases.remove(&connection_id);
                }
                if let Err(error) = self.frames.release(seq, lease_id) {
                    let (code, message) = frame_error(error);
                    return fail(code, message);
                }
                Ok((json!({"released": true, "seq": seq}), None))
            }
            _ => fail(
                ErrorCode::SchemaInvalid,
                "request payload does not match operation",
            ),
        }
    }
}

pub(crate) enum CapturePacing {
    Ready,
    Park,
    Retain(Duration),
}

/// Shared daemon handle used by connections and test/daemon orchestration.
#[derive(Clone)]
pub struct DaemonHandle {
    state: Arc<Mutex<ServerState>>,
    capture_worker: Arc<Mutex<Option<thread::Thread>>>,
    allowed_uid: u32,
    next_connection_id: Arc<AtomicU64>,
    executor: Option<Arc<dyn ActionExecutor>>,
    watchdog: Option<Arc<Watchdog>>,
    journal: Option<JournalHandle>,
    metrics: Arc<SpanRecorder>,
    overlay: Option<OverlayClient>,
}

impl DaemonHandle {
    fn new(state: ServerState, allowed_uid: u32, overlay: Option<OverlayClient>) -> Self {
        let executor = state.executor.clone();
        let watchdog = state.watchdog.clone();
        let journal = state.journal.clone();
        let metrics = Arc::clone(&state.metrics);
        Self {
            state: Arc::new(Mutex::new(state)),
            capture_worker: Arc::new(Mutex::new(None)),
            allowed_uid,
            next_connection_id: Arc::new(AtomicU64::new(1)),
            executor,
            watchdog,
            journal,
            metrics,
            overlay,
        }
    }

    pub(crate) fn set_capture_worker(&self, worker: Option<thread::Thread>) {
        *self
            .capture_worker
            .lock()
            .unwrap_or_else(|p| p.into_inner()) = worker;
    }

    pub(crate) fn wake_capture(&self) {
        if let Some(worker) = &*self
            .capture_worker
            .lock()
            .unwrap_or_else(|p| p.into_inner())
        {
            worker.unpark();
        }
    }

    pub fn metrics_recorder(&self) -> Arc<SpanRecorder> {
        Arc::clone(&self.metrics)
    }

    pub fn metrics_snapshot(&self) -> Vec<Value> {
        self.metrics.export()
    }

    pub fn allowed_uid(&self) -> u32 {
        self.allowed_uid
    }

    /// Record a valid agent request as a watchdog heartbeat.
    pub fn heartbeat(&self) {
        if let Some(watchdog) = &self.watchdog {
            watchdog.heartbeat();
        }
    }

    fn lock_state_recover(&self) -> std::sync::MutexGuard<'_, ServerState> {
        self.state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn flush_journal_records(&self, records: Vec<PendingJournalRecord>) {
        let _ = self.flush_journal_records_strict(records);
    }

    fn flush_journal_records_strict(
        &self,
        records: Vec<PendingJournalRecord>,
    ) -> Result<(), (ErrorCode, String)> {
        if records.is_empty() {
            return Ok(());
        }
        let Some(journal) = &self.journal else {
            return Ok(());
        };
        let mut guard = journal
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        for record in records {
            guard
                .append(&record.kind, record.session_id.as_deref(), record.data)
                .map_err(|error| {
                    (
                        ErrorCode::Internal,
                        format!(
                            "journal append failed: {}",
                            sanitize_message(&error.to_string())
                        ),
                    )
                })?;
        }
        Ok(())
    }

    pub fn pause(&self, reason: impl Into<String>) {
        self.clear_annotations();
        let reason = reason.into();
        if let Some(executor) = &self.executor {
            executor.cancel_all();
        }
        let pending_journal = {
            let mut state = self.lock_state_recover();
            state.clear_delegations();
            for token in state.context_cancels.values() {
                token.cancel();
            }
            state.context_cancels.clear();
            if state.paused.is_none() || reason == "daemon_stopped" {
                state.paused = Some(reason.clone());
            }
            state.active_window_address.clear();
            state.cancel_pending_confirmation(&format!("paused:{reason}"));
            state.clear_stale_target_and_frames();
            state.take_pending_journal()
        };
        self.flush_journal_records(pending_journal);
    }

    pub fn notify_lock(&self, locked: bool) {
        let mut state = self.lock_state_recover();
        if locked {
            state.clear_delegations();
        }
        state.guard.compositor_lock(locked);
    }

    pub fn notify_suspend(&self) {
        self.lock_state_recover().guard.notify_suspend();
    }

    pub fn set_expected_vt(&self, vt: Option<u32>) {
        let mut state = self.lock_state_recover();
        state.guard.expect_vt(vt);
    }

    pub fn set_active_vt(&self, vt: Option<u32>) {
        let mut state = self.lock_state_recover();
        state.guard.set_active_vt(vt);
    }

    pub fn restore_expected_vt_active(&self) {
        self.lock_state_recover().guard.set_session_active(true);
    }

    pub fn set_expected_target(&self, target: Option<String>) {
        let mut state = self.lock_state_recover();
        if state.expected_target != target {
            state.cancel_pending_confirmation("target_replaced");
            state.clear_stale_target_and_frames();
        }
        state.expected_target = target;
        let session_id = state.active_session_id();
        state.rebuild_guard(session_id);
        let records = state.take_pending_journal();
        drop(state);
        if self.flush_journal_records_strict(records).is_err() {
            self.pause("journal_error");
        }
    }

    pub fn set_target_identity(&self, target: Option<String>) {
        self.lock_state_recover().guard.set_target_identity(target);
    }

    pub fn with_guard_mut<R>(&self, f: impl FnOnce(&mut SessionGuard) -> R) -> R {
        let mut state = self.lock_state_recover();
        f(&mut state.guard)
    }

    pub fn set_desktop_check(&self, check: impl Fn() -> bool + Send + Sync + 'static) {
        self.lock_state_recover().desktop_check = Some(Arc::new(check));
    }

    // Never block a confirmation on a full or stale Unix listener.
    fn visual_model(&self, action: &Action) -> io::Result<Option<ModelListener>> {
        use rustix::net::{
            AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with,
        };
        if !matches!(
            action,
            Action::Click
                | Action::Drag
                | Action::Move
                | Action::Scroll
                | Action::Key
                | Action::Type
                | Action::TerminalCommand
        ) {
            return Ok(None);
        }
        let Some(path) = self.lock_state_recover().model_socket.clone() else {
            return Ok(None);
        };
        let address = SocketAddrUnix::new(&path)?;
        let meta = fs::symlink_metadata(&path)?;
        if !meta.file_type().is_socket() {
            return Err(io::Error::other("invalid model socket"));
        }
        let socket = socket_with(
            AddressFamily::UNIX,
            SocketType::STREAM,
            SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
            None,
        )?;
        connect(&socket, &address)?;
        let peer = socket_peercred(&socket)?;
        if peer.uid.as_raw() != self.allowed_uid() {
            return Err(io::Error::other("unexpected model uid"));
        }
        Ok(Some(ModelListener {
            device: meta.dev(),
            inode: meta.ino(),
            pid: peer.pid.as_raw_pid(),
        }))
    }

    pub fn desktop_actionable(&self) -> bool {
        let check = self.lock_state_recover().desktop_check.clone();
        check.is_none_or(|probe| probe())
    }

    // Query the system bus outside the state lock so stop/cancellation stays live.
    pub(crate) fn desktop_ready(&self) -> bool {
        if !self.desktop_actionable() {
            self.pause("desktop_not_actionable");
            return false;
        }
        true
    }

    pub fn resume(&self) -> bool {
        let generation = {
            let state = self.lock_state_recover();
            if matches!(
                state.paused.as_deref(),
                None | Some("daemon_stopped" | "journal_error")
            ) || (state.paused.as_deref() == Some("agent_disconnect")
                && !state.has_bound_session())
            {
                return false;
            }
            state.generation
        };
        if !self.desktop_ready() {
            return false;
        }
        let mut state = self.lock_state_recover();
        if generation != state.generation || state.guard.resume_after_user_ack().is_err() {
            return false;
        }
        // Keep capture and dispatch gated until the review is durable. Leave
        // the state lock available for stop and disconnect during fsync.
        let session_id = state.active_session_id();
        drop(state);
        if self
            .append_service_journal(
                "resumed",
                session_id.as_deref(),
                json!({"source": "explicit_user_action"}),
            )
            .is_err()
        {
            self.pause("journal_error");
            return false;
        }
        let mut state = self.lock_state_recover();
        if generation != state.generation
            || state.guard.assert_session().is_err()
            || state.paused.is_none()
        {
            return false;
        }
        self.heartbeat();
        state.paused = None;
        self.wake_capture();
        true
    }

    pub fn is_paused(&self) -> Option<String> {
        let state = self.lock_state_recover();
        state.paused.clone()
    }

    pub fn has_active_session(&self) -> bool {
        let state = self.state.lock().expect("server state lock");
        state.sessions.active().is_some()
    }

    pub fn has_bound_active_session(&self) -> bool {
        let state = self.state.lock().expect("server state lock");
        state.has_bound_session()
    }

    pub fn restore_session(
        &self,
        snapshot: crate::session::SessionSnapshot,
    ) -> Result<(), SessionError> {
        let mut state = self.state.lock().expect("server state lock");
        state.sessions.restore(snapshot)?;
        state.clear_delegations();
        Ok(())
    }

    /// Open daemon socket clients, including peers awaiting session authorization.
    pub fn active_connections(&self) -> usize {
        self.lock_state_recover().all_connections.len()
    }

    /// Authenticate the independent status/fence path against the live owner lease.
    pub fn task_session_health(&self, session_id: &str, lease: &str) -> Result<Value, String> {
        let state = self.lock_state_recover();
        let session = state.sessions.active().ok_or("no active session")?;
        if session.handle().id != session_id
            || session.connection_lease() != lease
            || !state
                .connections
                .get(&session.connection_id())
                .is_some_and(ConnectionRecord::connected)
        {
            return Err("invalid session lease".into());
        }
        Ok(json!({"active": !session.expired(), "paused": state.paused,
            "watchdog_expired": state.watchdog.as_ref().is_some_and(|clock| clock.expired())
                && !state.confirmation.injection_suspended() && state.confirmation_starting.is_none()}))
    }

    /// Narrow an active lease's authority without waiting for its execution socket.
    pub fn fence_task(&self, session_id: &str, lease: &str, generation: u64) -> Result<(), String> {
        let pending_journal = {
            let mut state = self.lock_state_recover();
            let session = state.sessions.active().ok_or("no active session")?;
            if session.handle().id != session_id
                || session.connection_lease() != lease
                || !state.task_fencing
                || generation == 0
            {
                return Err("invalid task fence lease or generation".into());
            }
            let connection_id = session.connection_id();
            if generation <= state.cancelled_task_generation {
                return Ok(());
            }
            state.cancelled_task_generation = generation;
            if generation >= state.latest_task_generation {
                // Existing observation generation fences deferred confirmations and
                // execution tokens that have already passed proposal authorization.
                state.clear_stale_target_and_frames();
                state.cancel_pending_confirmation("task_cancelled");
                if let Some(token) = state.context_cancels.get(&connection_id) {
                    token.cancel();
                }
                if let Some(executor) = &state.executor {
                    executor.cancel_connection(connection_id);
                }
            }
            state.take_pending_journal()
        };
        if self.flush_journal_records_strict(pending_journal).is_err() {
            self.pause("journal_error");
            return Err("task fence journal failed".into());
        }
        self.wake_capture();
        Ok(())
    }

    pub fn active_session_id(&self) -> Option<String> {
        let state = self.state.lock().expect("server state lock");
        state.active_session_id()
    }

    pub fn clear_stale_target(&self) {
        let mut state = self.state.lock().expect("server state lock");
        state.clear_stale_target_and_frames();
    }

    pub(crate) fn invalidate_capture_generation(&self, generation: u64) {
        let mut state = self.lock_state_recover();
        if state.generation == generation {
            state.clear_stale_target_and_frames();
        }
    }

    pub fn cancel_all_executions(&self) {
        if let Some(executor) = &self.executor {
            executor.cancel_all();
        }
    }

    pub fn cancel_connection_execution(&self, connection_id: u64) {
        if let Some(executor) = &self.executor {
            executor.cancel_connection(connection_id);
        }
    }

    pub fn record_stop(&self, source: StopSource) {
        self.record_stop_with_detail(source, None);
    }

    pub fn record_stop_with_detail(&self, source: StopSource, detail: Option<&str>) {
        self.clear_annotations();
        // Recover on poison and release state lock before journal disk I/O.
        let session_id = {
            let mut state = self.lock_state_recover();
            state.clear_delegations();
            state.active_session_id()
        };
        let _ = self.append_service_journal(
            "stop",
            session_id.as_deref(),
            json!({
                "source": source.as_str(),
                "detail": detail.map(sanitize_message),
            }),
        );
    }

    fn register_connection(&self, connection_id: u64, stream: UnixStream) -> bool {
        let mut state = self.lock_state_recover();
        if state.shutting_down || state.all_connections.len() >= MAX_CONNECTIONS {
            return false;
        }
        state.all_connections.insert(connection_id, stream);
        true
    }

    pub fn shutdown_all_connections(&self) {
        let pending_journal = {
            let mut state = self.lock_state_recover();
            state.shutting_down = true;
            state.clear_delegations();
            for token in state.context_cancels.values() {
                token.cancel();
            }
            state.context_cancels.clear();
            if let Some(executor) = &state.executor {
                executor.cancel_all();
            }
            state.cancel_pending_confirmation("daemon_stopped");
            for stream in state.all_connections.values() {
                let _ = stream.shutdown(Shutdown::Both);
            }
            for record in state.connections.values() {
                let _ = record.notify.shutdown(Shutdown::Both);
            }
            state.take_pending_journal()
        };
        self.flush_journal_records(pending_journal);
    }

    pub fn append_service_journal(
        &self,
        kind: &str,
        session_id: Option<&str>,
        data: Value,
    ) -> Result<(), (ErrorCode, String)> {
        let Some(journal) = &self.journal else {
            return Ok(());
        };
        let mut guard = journal
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard
            .append(kind, session_id, data)
            .map(|_| ())
            .map_err(|error| {
                (
                    ErrorCode::Internal,
                    format!(
                        "journal append failed: {}",
                        sanitize_message(&error.to_string())
                    ),
                )
            })
    }

    pub fn journal_records(&self) -> Option<Vec<JournalRecord>> {
        self.journal.as_ref().map(|journal| {
            journal
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .records()
                .to_vec()
        })
    }

    /// Explicit user authorization for a one-time session start.
    pub fn authorize_session_start(&self) {
        let mut state = self.state.lock().expect("server state lock");
        state.grants.start = true;
    }

    /// Grant through the same-UID control socket for the current bound lease.
    pub fn delegate_app(&self, class: &str) -> Result<(), String> {
        if class.is_empty()
            || class
                .chars()
                .any(|ch| ch.is_control() || ch.is_whitespace())
        {
            return Err("expected one window class".into());
        }
        let denied = match &self.executor {
            Some(executor) => executor.input_denial(class, None),
            None => crate::adapters::raw_input_denial(class, None, None),
        };
        if denied.is_some() {
            return Err("window class is blocked by input policy".into());
        }
        let mut state = self.lock_state_recover();
        if state.paused.is_some()
            || state.guard.assert_session().is_err()
            || !state.sessions.active().is_some_and(|session| {
                session.is_bound()
                    && !session.expired()
                    && state
                        .connections
                        .get(&session.connection_id())
                        .is_some_and(ConnectionRecord::connected)
            })
        {
            return Err("no active, unpaused session".into());
        }
        state.delegated_apps.entry(class.to_owned()).or_default();
        Ok(())
    }

    pub fn revoke_app(&self, class: &str) {
        if let Some(token) = self.lock_state_recover().delegated_apps.remove(class) {
            token.cancel();
        }
    }

    /// Explicit same-UID control operation. Never exposed as an agent RPC.
    pub fn force_end_session(&self, id: &str) -> Result<(), String> {
        let records = {
            let mut state = self.lock_state_recover();
            let owner = state
                .sessions
                .active()
                .ok_or("no active session")?
                .connection_id();
            state
                .sessions
                .end(owner, id, true)
                .map_err(|_| "invalid session id")?;
            state.grants = UserGrants::default();
            state.clear_delegations();
            state.revoke_connection(owner, "control_force_end");
            state.clear_stale_target_and_frames();
            state.rebuild_guard(None);
            state.queue_journal(
                "session.ended",
                Some(id),
                json!({"reason":"control_force_end"}),
            );
            state.take_pending_journal()
        };
        self.clear_annotations();
        if let Err((_, message)) = self.flush_journal_records_strict(records) {
            self.pause("journal_error");
            return Err(message);
        }
        // Only the orphan's disconnect is resolved by ending its session.
        let mut state = self.lock_state_recover();
        if state.paused.as_deref() == Some("agent_disconnect") && state.sessions.active().is_none()
        {
            state.paused = None;
        }
        Ok(())
    }

    /// Explicit user authorization for ending the named session.
    pub fn authorize_session_end(&self, session_id: impl Into<String>) {
        let mut state = self.state.lock().expect("server state lock");
        state.grants.end = Some(session_id.into());
    }

    /// Explicit user authorization for rebinding the named session.
    pub fn authorize_session_rebind(&self, session_id: impl Into<String>) {
        let mut state = self.state.lock().expect("server state lock");
        state.grants.rebind = Some(session_id.into());
    }

    /// Publish a sealed frame into the daemon registry (daemon-local path).
    pub fn publish_frame(&self, frame: BgraFrame) -> Result<u64, FrameError> {
        let mut state = self.state.lock().expect("server state lock");
        state.publish_frame(frame)
    }

    pub(crate) fn current_observation_seq(&self) -> Option<u64> {
        self.lock_state_recover()
            .observation
            .as_ref()
            .map(|obs| obs.seq)
    }

    pub(crate) fn capture_generation(&self) -> Option<u64> {
        let state = self.lock_state_recover();
        (state.capture_allowed() && state.has_bound_session()).then_some(state.generation)
    }

    pub(crate) fn capture_pacing(&self) -> CapturePacing {
        let mut state = self.lock_state_recover();
        let now = Instant::now();
        if !state.capture_on_demand
            || state
                .foreground_capture_until
                .is_some_and(|until| now < until)
            || state
                .perception_capture_until
                .is_some_and(|until| now < until)
        {
            return CapturePacing::Ready;
        }
        let retention = state
            .latest_frame
            .as_ref()
            .map(|frame| Duration::from_secs(2).saturating_sub(frame.published_at.elapsed()));
        if retention.is_some_and(|remaining| remaining.is_zero()) && state.executing.is_none() {
            state.clear_stale_target_and_frames();
            return CapturePacing::Park;
        }

        match retention {
            Some(remaining) => CapturePacing::Retain(remaining.max(Duration::from_millis(25))),
            None => CapturePacing::Park,
        }
    }

    // Check the capture epoch and publish under the same lock. A full
    // pause/resume or rebind may have occurred during a Wayland round trip.
    pub(crate) fn publish_capture(
        &self,
        generation: u64,
        observation: &crate::capture::Observation,
        frame: crate::service::CapturedFrameData,
        capture_duration: Duration,
    ) -> Result<u64, FrameError> {
        use crate::service::CapturedFrameData;
        let mut state = self.lock_state_recover();
        if generation != state.generation || !state.has_bound_session() {
            return Err(FrameError::InvalidFrame(CAPTURE_SUSPENDED_MSG));
        }
        let seq = match frame {
            CapturedFrameData::Pixels(frame) => state.publish_live_frame(frame),
            CapturedFrameData::Sealed(frame) => state.publish_live_sealed_frame(frame),
        }?;
        let frame = state
            .pending_frame
            .as_ref()
            .expect("capture just published")
            .frame();
        match FreshFrame::new(frame, observation.clone(), generation, capture_duration) {
            Ok(frame) => {
                state.latest_frame = Some(Arc::new(frame));
                state.perception_capture_until = None;
                Ok(seq)
            }
            Err(error) => {
                state.clear_stale_target_and_frames();
                Err(error)
            }
        }
    }

    /// Publish a live capture frame and sync the target observation sequence.
    pub fn publish_live_frame(&self, frame: BgraFrame) -> Result<u64, FrameError> {
        let mut state = self.state.lock().expect("server state lock");
        state.publish_live_frame(frame)
    }

    /// Adopt a sealed memfd from the capture backend into the daemon registry.
    pub fn publish_live_sealed_frame(&self, frame: Frame) -> Result<u64, FrameError> {
        let mut state = self.state.lock().expect("server state lock");
        state.publish_live_sealed_frame(frame)
    }

    /// Publish a simple tightly packed BGRA test frame.
    pub fn publish_test_frame(
        &self,
        target: skynet_protocol::Target,
        width: u32,
        height: u32,
        fill: u8,
    ) -> Result<u64, FrameError> {
        let stride = width.saturating_mul(4);
        let len = (stride as usize).saturating_mul(height as usize);
        let frame = BgraFrame {
            data: vec![fill; len],
            target,
            width,
            height,
            stride,
            timestamp: 1_766_000_000.123,
        };
        self.publish_frame(frame)
    }

    pub fn set_observation(&self, target: skynet_protocol::Target) {
        let mut state = self.state.lock().expect("server state lock");
        state
            .guard
            .set_target_identity(Some(target_identity(&target)));
        state.observation = Some(skynet_protocol::ObservationState::new(target));
    }

    /// Register a routine adapter in the daemon trust registry.
    pub fn trust_routine_adapter(&self, name: impl Into<String>, effect: skynet_protocol::Effect) {
        let mut state = self.state.lock().expect("server state lock");
        state.policy.trust_routine_adapter(name, effect);
    }

    /// Wait up to `wait` for a pending confirmation decision.
    ///
    /// Approved actions are executed outside the server state lock so capture,
    /// watchdog, and stop handling never block behind input dispatch.
    pub fn poll_confirmation(
        &self,
        wait: Duration,
    ) -> Result<Option<ConfirmationOutcome>, ConfirmationError> {
        let (outcome, pending_journal) = {
            let mut state = self.state.lock().expect("server state lock");
            let result = state.pump_confirmation(wait);
            let pending_journal = state.take_pending_journal();
            (result, pending_journal)
        };
        if self.flush_journal_records_strict(pending_journal).is_err() {
            if matches!(outcome, Ok(PumpOutcome::Execute { .. })) {
                self.lock_state_recover().executing = None;
            }
            self.pause("journal_error");
            return Ok(None);
        }
        match outcome? {
            PumpOutcome::Idle | PumpOutcome::Pending => Ok(None),
            PumpOutcome::Complete(outcome) => Ok(outcome),
            PumpOutcome::Execute { outcome, execution } => {
                let _ = self.execute_pending(execution);
                Ok(Some(outcome))
            }
        }
    }

    pub fn injection_suspended(&self) -> bool {
        let state = self.state.lock().expect("server state lock");
        state.confirmation.injection_suspended() || state.confirmation_starting.is_some()
    }

    pub fn pending_confirmation_view(&self) -> Option<ConfirmationView> {
        let state = self.state.lock().expect("server state lock");
        state.confirmation.pending_view()
    }

    pub fn last_confirmation_resolution(&self) -> Option<ConfirmationResolution> {
        let state = self.state.lock().expect("server state lock");
        state.last_resolution.clone()
    }

    pub fn outstanding_lease_count(&self) -> usize {
        let state = self.state.lock().expect("server state lock");
        state.outstanding_leases.values().map(Vec::len).sum()
    }

    pub fn live_frame_descriptor_count(&self) -> usize {
        let state = self.state.lock().expect("server state lock");
        state.frames.live_descriptor_count()
    }

    pub fn frame_slot_count(&self) -> usize {
        let state = self.state.lock().expect("server state lock");
        state.frames.slot_count()
    }

    pub fn active_connection_id(&self) -> Option<u64> {
        let state = self.state.lock().expect("server state lock");
        state.sessions.active().map(SessionState::connection_id)
    }

    pub fn active_connection_lease(&self) -> Option<String> {
        let state = self.state.lock().expect("server state lock");
        state
            .sessions
            .active()
            .map(|session| session.connection_lease().to_owned())
    }

    /// There is no agent approval channel. Always rejected.
    pub fn redeem_from_agent(&self) -> Result<(), ConfirmationError> {
        let mut state = self.state.lock().expect("server state lock");
        state.confirmation.redeem_from_agent()
    }

    fn next_connection_id(&self) -> u64 {
        self.next_connection_id.fetch_add(1, Ordering::Relaxed)
    }

    /// Bind keyboard approval to the compositor's focused window, even for
    /// monitor captures. Never trust an app class or role supplied by the agent.
    fn checked_focus(&self, action: &ActionProposal) -> FocusCheck {
        self.check_focus_and_delegation(action, None)
    }

    fn check_focus_and_delegation(
        &self,
        action: &ActionProposal,
        delegation: Option<&mut Option<CancellationToken>>,
    ) -> FocusCheck {
        use crate::policy::rules;
        use skynet_protocol::policy::DenyReason;
        if let Some(executor) = &self.executor {
            executor.check_scope(action)?;
        }
        let keyboard = matches!(action.action, Action::Type | Action::Key);
        if matches!(
            action.action,
            Action::Stop
                | Action::Wait
                | Action::OverlayClear
                | Action::OverlayText
                | Action::OverlayPoint
                | Action::OverlayCircle
        ) {
            return Ok(None);
        }
        let (context, atspi, scoped) = {
            let state = self.lock_state_recover();
            (
                state.context_provider.clone(),
                state.atspi_provider.clone(),
                state.policy.engine().config().allowed_targets.is_some(),
            )
        };
        let Some(context) = context else {
            if scoped || action.action == Action::TerminalCommand {
                return Err(DenyReason::StaleTarget);
            }
            return Ok(None);
        };
        let snapshot = context.snapshot().map_err(|_| DenyReason::StaleTarget)?;
        let input_denial = |client: &crate::context::ClientInfo| match &self.executor {
            Some(executor) => executor.input_denial(&client.class, client.pid),
            None => crate::adapters::raw_input_denial(&client.class, client.pid, None),
        };
        // Switching workspaces inside `launch` can move monitor focus to the
        // monitor hosting the destination workspace. Keep `workspace` and
        // `focus` strictly bound to the focused target output, and for `launch`
        // accept only a focused output displaying the requested workspace.
        if let Some(connector) = &action.target.connector {
            let launch_workspace = (matches!(action.action, Action::Launch)
                || matches!(&action.action, Action::Adapter(name) if name == "launch"))
            .then(|| {
                action
                    .parameters
                    .as_ref()
                    .and_then(|p| p.get("workspace"))
                    .and_then(Value::as_i64)
            })
            .flatten();
            let monitor_program = action.action == Action::RunProgram
                && action.executable.as_deref().is_some_and(|exe| {
                    let state = self.lock_state_recover();
                    state
                        .policy
                        .engine()
                        .config()
                        .program_argv
                        .get(exe)
                        .is_some_and(|allowed| action.argv.as_deref() == Some(allowed.as_slice()))
                });
            if is_desktop_transition(&action.action) || monitor_grim(action) || monitor_program {
                let dest_focused = launch_workspace.is_some_and(|ws| {
                    snapshot
                        .monitors
                        .iter()
                        .any(|m| m.focused && !m.disabled && m.active_workspace_id == Some(ws))
                });
                snapshot
                    .monitor(connector)
                    .filter(|monitor| !monitor.disabled && (monitor.focused || dest_focused))
                    .ok_or(DenyReason::StaleTarget)?;
                return Ok(None);
            }
        }
        let (active, client) = if action.action == Action::Click
            && action.target.address.is_none()
            && let Some(connector) = action.target.connector.as_deref()
            && let Some(monitor) = snapshot.monitor(connector).filter(|m| !m.disabled)
            && !monitor.focused
        {
            let logical = monitor.logical_geometry();
            let (Some(nx), Some(ny)) = (action.x, action.y) else {
                return Err(DenyReason::StaleTarget);
            };
            let px = f64::from(monitor.x) + nx.get() * logical.width;
            let py = f64::from(monitor.y) + ny.get() * logical.height;
            if assistant_controls_in_path(&snapshot, connector, [px, py], [px, py]) {
                return Err(DenyReason::TargetNotAllowed);
            }
            let matching: Vec<_> = snapshot
                .clients
                .iter()
                .filter(|c| {
                    c.mapped
                        && !c.hidden
                        && c.monitor == monitor.id
                        && monitor
                            .active_workspace_id
                            .is_none_or(|ws| c.workspace_id == ws)
                        && px >= f64::from(c.x)
                        && px < f64::from(c.x + c.width)
                        && py >= f64::from(c.y)
                        && py < f64::from(c.y + c.height)
                })
                .collect();
            let [target_client] = matching.as_slice() else {
                return Err(DenyReason::StaleTarget);
            };
            if target_client.class.is_empty() {
                return Err(DenyReason::StaleTarget);
            }
            if let Some(reason) = input_denial(target_client) {
                return Err(reason);
            }
            if scoped {
                let state = self.lock_state_recover();
                let config = state.policy.engine().config();
                if !config
                    .allowed_commands
                    .iter()
                    .any(|key| key.eq_ignore_ascii_case(&target_client.class))
                {
                    return Err(DenyReason::TargetNotAllowed);
                }
            }
            return Ok(Some(CheckedFocus {
                window: AtspiWindow {
                    address: target_client.address.clone(),
                    app_class: target_client.class.clone(),
                    title: target_client.title.clone(),
                    pid: target_client.pid,
                },
                caret: None,
            }));
        } else {
            let active = snapshot
                .active_window
                .as_ref()
                .ok_or(DenyReason::StaleTarget)?;
            let client = snapshot
                .client(&active.address)
                .ok_or(DenyReason::StaleTarget)?;
            (active, client)
        };
        if !client.mapped
            || client.hidden
            || client.class != active.class
            || active.class.is_empty()
            || action
                .target
                .address
                .as_ref()
                .is_some_and(|address| address != &active.address)
            || action.target.connector.as_ref().is_some_and(|name| {
                snapshot
                    .monitor_for_client(client)
                    .is_none_or(|m| &m.name != name || !m.focused || m.disabled)
            })
        {
            return Err(DenyReason::StaleTarget);
        }
        if matches!(
            action.action,
            Action::Key
                | Action::Type
                | Action::Click
                | Action::Scroll
                | Action::Move
                | Action::Drag
                | Action::TerminalCommand
        ) && let Some(reason) = input_denial(client)
        {
            return Err(reason);
        }
        if let Some((start, end)) = action
            .x
            .zip(action.y)
            .map(|(x, y)| ((x, y), (x, y)))
            .or_else(|| {
                action
                    .from
                    .zip(action.to)
                    .map(|(from, to)| ((from.x, from.y), (to.x, to.y)))
            })
            && matches!(
                action.action,
                Action::Click | Action::Scroll | Action::Move | Action::Drag
            )
        {
            // Input on an overlaying or unfocused window must use the same deny rules.
            let monitor = snapshot
                .monitor_for_client(client)
                .ok_or(DenyReason::StaleTarget)?;
            let (x, y, w, h) = if action.target.address.is_some() {
                (
                    client.x,
                    client.y,
                    f64::from(client.width),
                    f64::from(client.height),
                )
            } else {
                let size = monitor.logical_geometry();
                (monitor.x, monitor.y, size.width, size.height)
            };
            let to_layout =
                |(nx, ny): (skynet_protocol::Normalized, skynet_protocol::Normalized)| {
                    [f64::from(x) + w * nx.get(), f64::from(y) + h * ny.get()]
                };
            let (start, end) = (to_layout(start), to_layout(end));
            if assistant_controls_in_path(&snapshot, &monitor.name, start, end) {
                return Err(DenyReason::TargetNotAllowed);
            }
            for candidate in snapshot.clients.iter().filter(|c| {
                c.mapped
                    && !c.hidden
                    && c.address != client.address
                    && c.monitor == client.monitor
                    && c.workspace_id == client.workspace_id
                    && pointer_path_hits(c, start, end)
            }) {
                if let Some(reason) = input_denial(candidate) {
                    return Err(reason);
                }
            }
        }
        // A monitor identifies an output, not an application. In production
        // only a registered app may receive input via a monitor observation.
        if scoped
            && action.target.connector.is_some()
            && matches!(
                action.action,
                Action::Key
                    | Action::Type
                    | Action::Click
                    | Action::Scroll
                    | Action::Move
                    | Action::Drag
            )
        {
            let state = self.lock_state_recover();
            let config = state.policy.engine().config();
            if !config
                .allowed_commands
                .iter()
                .any(|key| key.eq_ignore_ascii_case(&active.class))
            {
                return Err(DenyReason::TargetNotAllowed);
            }
        }
        if action.action == Action::RunProgram
            && action.executable.as_deref() == Some("/usr/bin/grim")
            && snapshot.monitor_for_client(client).is_none_or(|m| {
                !m.focused || action.argv.as_ref().and_then(|a| a.get(1)) != Some(&m.name)
            })
        {
            return Err(DenyReason::TargetNotAllowed);
        }
        if (keyboard || action.action == Action::TerminalCommand)
            && let Some(reason) = rules::keyboard(action, &active.class, &active.title)
        {
            return Err(reason);
        }
        let window = AtspiWindow {
            address: active.address.clone(),
            app_class: active.class.clone(),
            title: active.title.clone(),
            pid: client.pid,
        };
        let mut caret = None;
        if keyboard && let Some(provider) = atspi {
            let nodes = provider
                .focused_nodes(&window, DEFAULT_ATSPI_DEADLINE)
                .ok_or_else(rules::handoff)?;
            if nodes.is_empty() || nodes.iter().any(|n| n.sensitive || n.role == "terminal") {
                return Err(rules::handoff());
            }
            if action.action == Action::Type {
                caret = if action.target.address.is_some() {
                    CaretScope::from_nodes(&nodes)
                } else if let Some(monitor) = action
                    .target
                    .connector
                    .as_deref()
                    .and_then(|name| snapshot.monitor(name))
                {
                    CaretScope::from_nodes_in_monitor(&nodes, client, monitor)
                } else {
                    None
                };
            }
        }
        if let Some(delegation) = delegation {
            *delegation = self.pointer_delegation(action, &snapshot, &window);
        }
        Ok(Some(CheckedFocus { window, caret }))
    }

    fn pointer_delegation(
        &self,
        action: &ActionProposal,
        snapshot: &CompositorState,
        window: &AtspiWindow,
    ) -> Option<CancellationToken> {
        let effect = delegated_pointer_effect(action)?;
        let (provider, grant) = {
            let state = self.lock_state_recover();
            let policy = state.policy.engine().config();
            if policy.confirm_effects.contains(&effect) || policy.deny_effects.contains(&effect) {
                return None;
            }
            (
                state.atspi_provider.clone()?,
                state.delegated_apps.get(&window.app_class)?.clone(),
            )
        };
        window.pid?;
        let active = snapshot.active_window.as_ref()?;
        let client = snapshot.client(&window.address)?;
        if active.address != window.address
            || active.title != window.title
            || active.class != window.app_class
        {
            return None;
        }
        let resolved = snapshot.resolve_target(&action.target).ok()?;
        let geometry = resolved.logical;
        let point = [
            geometry.x + action.x?.get() * geometry.width,
            geometry.y + action.y?.get() * geometry.height,
        ];
        if snapshot.clients.iter().any(|other| {
            other.address != client.address
                && other.mapped
                && !other.hidden
                && other.monitor == client.monitor
                && other.workspace_id == client.workspace_id
                && pointer_path_hits(other, point, point)
        }) {
            return None;
        }
        let relative = [
            point[0] - f64::from(client.x),
            point[1] - f64::from(client.y),
        ];
        let viewport = NodeBounds {
            x: 0,
            y: 0,
            width: client.width,
            height: client.height,
        };
        let nodes = provider.fresh_focused_nodes(window, DEFAULT_ATSPI_DEADLINE, &grant)?;
        pointer_is_verified(&nodes, &window.title, viewport, relative).then_some(grant)
    }

    // This check travels with queued input and adapters. Do not hold the state
    // lock across compositor, accessibility or D-Bus calls. New frames during
    // a drag are normal, but the target, focus and lease must stay unchanged.
    fn execution_token(
        &self,
        pending: &PendingActionExecution,
    ) -> (CancellationToken, Arc<OnceLock<String>>) {
        let handle = self.clone();
        let action = pending.proposal.clone();
        let focus = pending.focus.clone();
        let session = pending.session_id.clone();
        let connection = pending.connection_id;
        let generation = pending.generation;
        let expiry = pending.approval_deadline;
        let delegation = pending.delegation.clone();
        let model = pending.model;
        let first = AtomicBool::new(true);
        let reason = Arc::new(OnceLock::new());
        let recorded = Arc::clone(&reason);
        let record = move |detail: String| {
            let _ = recorded.set(detail);
        };
        let token = CancellationToken::guarded(move || {
            // Validate again on worker handoff, without opening a model
            // connection for every motion event during a drag.
            let first_check = first.swap(false, Ordering::SeqCst);
            if delegation
                .as_ref()
                .is_some_and(CancellationToken::is_cancelled)
            {
                record("app_delegation_revoked".to_owned());
                return false;
            }
            if first_check
                && model.is_some()
                && !handle
                    .visual_model(&action.action)
                    .is_ok_and(|now| now == model)
            {
                record("model_unavailable".to_owned());
                handle.pause("model_unavailable");
                return false;
            }
            if !handle.desktop_ready() {
                record("desktop_unavailable".to_owned());
                return false;
            }
            match handle.checked_focus(&action) {
                Ok(now) if now == focus => {}
                Ok(now) => {
                    let detail =
                        if now.as_ref().map(|f| &f.window) != focus.as_ref().map(|f| &f.window) {
                            "focus_window_changed"
                        } else {
                            "focus_caret_changed"
                        };
                    record(detail.to_owned());
                    handle.pause("target_invalidated");
                    return false;
                }
                Err(deny) => {
                    record(format!("focus_check:{}", deny_reason_name(&deny)));
                    handle.pause("target_invalidated");
                    return false;
                }
            }
            let state = handle.lock_state_recover();
            if let Some(paused) = state.paused.as_deref() {
                record(format!("paused:{paused}"));
                return false;
            }
            if expiry.is_some_and(|deadline| deadline.expired(unix_now_seconds())) {
                record("confirmation_expired".to_owned());
                return false;
            }
            if state.confirmation_starting.is_some() {
                record("confirmation_starting".to_owned());
                return false;
            }
            if state.confirmation.injection_suspended() {
                record("confirmation_suspended".to_owned());
                return false;
            }
            if state.generation != generation {
                record("generation_changed".to_owned());
                return false;
            }
            if !state
                .verify_connection(connection, Some(&session))
                .is_ok_and(|live| !live.expired())
            {
                record("session_invalid".to_owned());
                return false;
            }
            if !state
                .connections
                .get(&connection)
                .is_some_and(ConnectionRecord::connected)
            {
                record("connection_disconnected".to_owned());
                return false;
            }
            if state.watchdog.as_ref().is_some_and(|clock| clock.expired()) {
                record("watchdog_expired".to_owned());
                return false;
            }
            let obs_ok = matches!(
                action.action,
                Action::Wait
                    | Action::Stop
                    | Action::OverlayPoint
                    | Action::OverlayCircle
                    | Action::OverlayText
                    | Action::OverlayClear
            ) || if first_check {
                state.action_observation_fresh(&action, connection, focus.as_ref())
            } else {
                state.observation.as_ref().is_some_and(|obs| {
                    target_identity(&obs.target) == target_identity(&action.target)
                })
            };
            if !obs_ok {
                record("observation_stale".to_owned());
                return false;
            }
            let guard_ok = if matches!(action.action, Action::Wait | Action::Stop) {
                state.guard.assert_session().is_ok()
            } else {
                state.guard.assert_actionable().is_ok()
            };
            if !guard_ok {
                record("guard_not_actionable".to_owned());
                return false;
            }
            true
        });
        (token, reason)
    }

    pub(crate) fn focus_changed(&self, address: &str) {
        self.wake_capture();
        let address = address.trim_start_matches("0x");
        let stale = {
            let mut state = self.lock_state_recover();
            if state.active_window_address != address {
                address.clone_into(&mut state.active_window_address);
            }
            let pin = state
                .expected_target
                .as_deref()
                .and_then(|t| t.strip_prefix("window:"))
                .or_else(|| {
                    let target = &state.observation.as_ref()?.target;
                    (target.kind == skynet_protocol::TargetKind::Window)
                        .then_some(target.address.as_deref())?
                });
            // Structured desktop operations can move focus themselves. A pending
            // prompt still binds focus, including while the surface is starting.
            let sensitive = state.pending_action.is_some()
                || state.confirmation_starting.is_some()
                || state.confirmation.injection_suspended()
                || matches!(state.executing, Some(ExecutionFocus::Sensitive(_)));
            let expected = pin
                .or_else(|| {
                    state
                        .pending_action
                        .as_ref()?
                        .focus
                        .as_ref()
                        .map(|focus| focus.window.address.as_str())
                })
                // Hyprland can re-emit the approved address when the overlay closes.
                .or(match &state.executing {
                    Some(ExecutionFocus::Sensitive(address)) => address.as_deref(),
                    _ => None,
                });
            let monitor_screenshot = state.confirmation_starting
                == Some(ConfirmationLaunch::MonitorScreenshot)
                || state
                    .pending_action
                    .as_ref()
                    .is_some_and(|pending| monitor_grim(&pending.proposal));
            state.has_bound_session()
                && expected.map_or(sensitive && !monitor_screenshot, |expected| {
                    expected.trim_start_matches("0x") != address
                })
        };
        if stale {
            self.pause("focus_changed");
        }
    }

    fn execute_pending(&self, pending: Box<PendingActionExecution>) -> RequestResult {
        let mut pending = pending;
        let journal = {
            let state = self.state.lock().expect("server state lock");
            match state.validate_dispatch(&pending) {
                Ok(()) => state.journal.clone(),
                Err((code, message)) => {
                    drop(state);
                    let _ = self.complete_action(
                        &pending,
                        ExecutionOutcome::failure(0, code, message.clone()),
                    );
                    return fail(code, message);
                }
            }
        };
        // Release the global state lock before journal disk I/O / fsync.
        let dispatch_result: Result<Option<u64>, (ErrorCode, String)> = match journal {
            None => Ok(None),
            Some(journal) => {
                let mut guard = journal
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                let dispatch = json!({
                    "action_id": audit_id(&pending.proposal.id),
                    "action": audit_id(&pending.proposal.action.wire_name()),
                    "effect": serde_json::to_value(pending.proposal.effect).unwrap_or(Value::Null),
                    "target": redacted_target(&pending.proposal.target),
                    "confirmation_id": pending.confirmation_id,
                });
                guard
                    .append("action.dispatch", Some(&pending.session_id), dispatch)
                    .map(|record| Some(record.seq))
                    .map_err(|error| {
                        (
                            ErrorCode::Internal,
                            format!(
                                "journal dispatch failed: {}",
                                sanitize_message(&error.to_string())
                            ),
                        )
                    })
            }
        };
        match dispatch_result {
            Ok(dispatch_seq) => pending.dispatch_seq = dispatch_seq,
            Err((code, message)) => {
                let _ = self.complete_action(
                    &pending,
                    ExecutionOutcome::failure(0, code, message.clone()),
                );
                return fail(code, message);
            }
        }
        // Journal fsync and user confirmation can take arbitrarily long.
        // Recheck the live desktop, focus and lease at the execution boundary.
        if !self.desktop_ready() {
            return self.complete_action(
                &pending,
                ExecutionOutcome::failure(0, ErrorCode::InjectionSuspended, "desktop unavailable"),
            );
        }
        if !self
            .visual_model(&pending.proposal.action)
            .is_ok_and(|now| now == pending.model)
        {
            self.pause("model_unavailable");
            return self.complete_action(
                &pending,
                ExecutionOutcome::failure(
                    0,
                    ErrorCode::InjectionSuspended,
                    "model_unavailable: visual input paused",
                ),
            );
        }
        let focus = self.checked_focus(&pending.proposal).and_then(|current| {
            if current != pending.focus {
                return Err(skynet_protocol::policy::DenyReason::StaleTarget);
            }
            Ok(())
        });
        let dispatch = self.lock_state_recover().validate_dispatch(&pending);
        if dispatch.is_ok() && focus.is_err() && pending.focus.is_some() {
            self.pause("target_invalidated");
        }
        if let Err((code, message)) = dispatch
            .and(focus.map_err(|reason| (deny_error_code(&reason), deny_reason_name(&reason))))
        {
            return self.complete_action(&pending, ExecutionOutcome::failure(0, code, message));
        }
        let mut span = self.metrics.start(
            SpanName::Inject,
            CorrelationIds::new()
                .request(pending.request_id.clone())
                .action(pending.proposal.id.clone())
                .frame(pending.proposal.target.observation_seq.to_string()),
        );
        span.set_attribute("action", pending.proposal.action.wire_name());
        span.set_attribute("connection_id", pending.connection_id as i64);
        if let Some(seq) = pending.dispatch_seq {
            span.set_attribute("dispatch_seq", seq as i64);
        }
        if pending.proposal.action == Action::TerminalCommand {
            let (token, cancel_reason) = self.execution_token(&pending);
            let mut outcome = match pending.prompt.take() {
                Some(prompt) if pending.confirmation_id.is_some() => {
                    prompt.submit(&pending.proposal, &token)
                }
                _ => {
                    ExecutionOutcome::failure(0, ErrorCode::PolicyDenied, "missing approved prompt")
                }
            };
            if let Some((ErrorCode::InjectionSuspended, ref mut message)) = outcome.error
                && let Some(reason) = cancel_reason.get()
            {
                message.push_str(&format!(" ({reason})"));
            }
            span.set_attribute("ok", outcome.ok && outcome.error.is_none());
            span.set_attribute("event_count", outcome.event_count as i64);
            span.set_attribute("executor_duration_ms", outcome.duration_ms as i64);
            drop(span);
            return self.complete_action(&pending, outcome);
        }
        let mut outcome = match &self.executor {
            Some(executor) => {
                let observation = {
                    let state = self.lock_state_recover();
                    state
                        .latest_frame
                        .iter()
                        .filter(|frame| {
                            frame.observation.target == pending.proposal.target
                                || accepts_monitor_advance(
                                    &pending.proposal,
                                    &frame.observation.target,
                                )
                        })
                        .chain(state.presented_frames.iter().filter_map(|(owner, frame)| {
                            (*owner == pending.connection_id
                                && frame.observation.target == pending.proposal.target)
                                .then_some(frame)
                        }))
                        .find(|frame| frame.generation == pending.generation)
                        .map(|frame| frame.observation.clone())
                };
                let (token, cancel_reason) = self.execution_token(&pending);
                let _annotations = self.overlay.as_ref().and_then(|overlay| {
                    if token.is_cancelled() {
                        return None;
                    }
                    if matches!(pending.proposal.action, Action::OverlayClear | Action::Stop) {
                        overlay.clear();
                        return None;
                    }
                    overlay.mark_action(&pending.proposal, &observation.as_ref()?.logical_geometry)
                });
                let mut outcome = executor.execute_observed(
                    &pending.proposal,
                    pending.connection_id,
                    token,
                    observation.as_ref(),
                );
                if let Some((ErrorCode::InjectionSuspended, ref mut message)) = outcome.error
                    && let Some(reason) = cancel_reason.get()
                {
                    message.push_str(&format!(" ({reason})"));
                }
                outcome
            }
            None => ExecutionOutcome::success(0, 0),
        };
        if let Some((ErrorCode::InjectionSuspended, ref mut message)) = outcome.error
            && !message.contains('(')
            && let Some(paused) = self.is_paused()
        {
            message.push_str(&format!(" (paused:{paused})"));
        }
        span.set_attribute("ok", outcome.ok && outcome.error.is_none());
        span.set_attribute("event_count", outcome.event_count as i64);
        span.set_attribute("executor_duration_ms", outcome.duration_ms as i64);
        drop(span);
        self.complete_action(&pending, outcome)
    }

    fn complete_action(
        &self,
        pending: &PendingActionExecution,
        outcome: ExecutionOutcome,
    ) -> RequestResult {
        if !outcome.ok || outcome.error.is_some() {
            self.clear_annotations();
        }
        let result = self.persist_outcome(pending, outcome);
        self.lock_state_recover().executing = None;
        result
    }

    fn persist_outcome(
        &self,
        pending: &PendingActionExecution,
        outcome: ExecutionOutcome,
    ) -> RequestResult {
        let ok = outcome.ok && outcome.error.is_none();
        let error_message = outcome.error.as_ref().map(|(_, message)| message.clone());
        let error_code = outcome.error.as_ref().map(|(code, _)| *code);
        let snapshot = {
            let mut state = self.lock_state_recover();
            state
                .sessions
                .active_mut()
                .filter(|session| session.handle().id == pending.session_id)
                .map(|session| {
                    session.record_outcome(ok);
                    serde_json::to_value(session.snapshot()).expect("session snapshot")
                })
        };
        // Publish success only after both accounting and outcome are durable.
        let append = |kind: &str, data: Value| {
            self.append_service_journal(kind, Some(&pending.session_id), data)
                .inspect_err(|_| self.pause("journal_error"))
        };
        if let Some(data) = snapshot {
            append("session.snapshot", data)?;
        }
        let mut result_data = json!({
            "action_id": audit_id(&pending.proposal.id),
            "action": audit_id(&pending.proposal.action.wire_name()),
            "target": redacted_target(&pending.proposal.target),
            "dispatch_seq": pending.dispatch_seq,
            "ok": ok,
            "duration_ms": outcome.duration_ms,
            "event_count": outcome.event_count,
            "error_code": error_code.map(error_code_name),
            "error": error_code.map(error_code_name),
        });
        if error_code == Some(ErrorCode::InjectionSuspended)
            && let Some(message) = error_message.as_deref()
            && let Some(map) = result_data.as_object_mut()
        {
            map.insert(
                "detail".to_owned(),
                Value::String(sanitize_message(message)),
            );
        }
        append("action.result", result_data)?;
        if let Some(code) = error_code {
            append(
                "error",
                json!({
                    "code": error_code_name(code), "op": Value::Null, "request_id": Value::Null,
                }),
            )?;
        }
        if let Some(confirmation_id) = &pending.confirmation_id {
            append(
                "confirmation.resolved",
                json!({
                    "confirmation_id": confirmation_id,
                    "approved": true,
                    "executed": ok,
                    "error": error_code.map(error_code_name),
                }),
            )?;
            self.lock_state_recover().last_resolution = Some(ConfirmationResolution {
                confirmation_id: confirmation_id.clone(),
                approved: true,
                executed: ok,
                error: error_message
                    .as_ref()
                    .map(|message| sanitize_message(message)),
            });
        }
        match outcome.error {
            Some((code, message)) => Err((code, sanitize_message(&message))),
            None if !ok => fail(ErrorCode::Internal, "execution failed"),
            None => {
                let mut result = json!({
                    "decision": pending.decision,
                    "reason": pending.reason,
                    "action_id": pending.proposal.id,
                    "executed": true,
                    "event_count": outcome.event_count,
                    "duration_ms": outcome.duration_ms,
                });
                if let Some(detail) = outcome.detail
                    && let Some(map) = result.as_object_mut()
                {
                    map.insert("detail".to_owned(), detail);
                }
                Ok((result, None))
            }
        }
    }

    fn record_request_error(&self, request: Option<&Request>, code: ErrorCode) {
        // A rejected handle or diagnostic can contain arbitrary peer-supplied text.
        let session_id = self.lock_state_recover().active_session_id();
        let _ = self.append_service_journal(
            "error",
            session_id.as_deref(),
            json!({
                "code": error_code_name(code),
                "op": request.map(|request| format!("{:?}", request.op)),
                "request_id": request.map(|request| audit_id(&request.id)),
            }),
        );
    }

    fn clear_annotations(&self) {
        if let Some(overlay) = &self.overlay {
            overlay.clear();
        }
    }

    fn process_request(
        &self,
        connection_id: u64,
        request: &Request,
        validated: ValidatedPayload,
        notify_stream: Option<UnixStream>,
    ) -> RequestOutcome {
        // A different socket or a failed authorization must never renew the lease.
        if !matches!(
            request.op,
            Op::SessionStart | Op::SessionRebind | Op::SessionEnd
        ) {
            let mut state = self.lock_state_recover();
            if state
                .verify_connection(connection_id, request.session_handle.as_deref())
                .is_ok()
            {
                if let ValidatedPayload::ActionPropose {
                    task_generation, ..
                } = &validated
                    && state.task_fencing
                    && !task_generation.is_some_and(|generation| {
                        generation > state.cancelled_task_generation
                            && generation >= state.latest_task_generation
                    })
                {
                    return RequestOutcome::Reply(fail(
                        ErrorCode::InjectionSuspended,
                        "stale or missing task generation",
                    ));
                }
                if state.capture_on_demand && state.capture_allowed() {
                    match request.op {
                        Op::FrameGet if request.id.starts_with("perception-") => {
                            if state.latest_frame.as_ref().is_some_and(|frame| {
                                frame.published_at.elapsed() > Duration::from_secs(1)
                            }) || state.pending_frame.as_ref().is_none_or(|frame| {
                                matches!(&validated, ValidatedPayload::FrameGet {
                                    fresh_after_seq: Some(seq), ..
                                } if frame.seq() <= *seq)
                            }) {
                                state.perception_capture_until =
                                    Some(Instant::now() + Duration::from_millis(500));
                                self.wake_capture();
                            }
                        }
                        Op::ContextGet if request.id.starts_with("perception-") => {}
                        Op::SessionStatus if request.id.starts_with("idle-") => {}
                        Op::ContextGet | Op::FrameGet | Op::SessionStatus | Op::ActionPropose => {
                            state.foreground_capture_until =
                                Some(Instant::now() + Duration::from_secs(2));
                            self.wake_capture();
                        }
                        _ => {}
                    }
                }
                if let Some(clock) = &self.watchdog {
                    if clock.expired()
                        && state.paused.is_none()
                        && !state.confirmation.injection_suspended()
                        && state.confirmation_starting.is_none()
                    {
                        drop(state);
                        self.pause("watchdog_heartbeat_timeout");
                        self.record_stop(StopSource::Watchdog);
                    } else {
                        clock.heartbeat();
                    }
                }
            }
        }
        // The confirmation worker owns approval release. Dispatching here can
        // block the agent connection that supplies watchdog heartbeats.
        if matches!(request.op, Op::ContextGet | Op::FrameGet) && !self.desktop_ready() {
            return RequestOutcome::Reply(fail(
                ErrorCode::InjectionSuspended,
                "desktop unavailable",
            ));
        }
        if request.op == Op::ContextGet && matches!(validated, ValidatedPayload::Empty) {
            let (context_provider, atspi_provider, cancel) = {
                let mut state = self.state.lock().expect("server state lock");
                let op_decision = state.policy.engine().evaluate_op(request.op);
                if !op_decision.is_allow() {
                    let err = (ErrorCode::PolicyDenied, "op_not_allowed".to_owned());
                    return RequestOutcome::Reply(Err(err));
                }
                if let Err((code, message)) =
                    state.verify_connection(connection_id, request.session_handle.as_deref())
                {
                    return RequestOutcome::Reply(Err((code, message)));
                }
                if let Some(reason) = state.paused.as_deref() {
                    return RequestOutcome::Reply(fail(
                        ErrorCode::InjectionSuspended,
                        format!("context suspended: {reason}"),
                    ));
                }
                if let Err(block) = state.guard.assert_session() {
                    return RequestOutcome::Reply(fail(
                        ErrorCode::InjectionSuspended,
                        format!("context suspended: {block:?}"),
                    ));
                }
                let cancel = CancellationToken::new();
                state.context_cancels.insert(connection_id, cancel.clone());
                (
                    state.context_provider.clone(),
                    state.atspi_provider.clone(),
                    cancel,
                )
            };
            // Run compositor and AT-SPI queries outside the server state lock so
            // stop/pause preemption never waits on D-Bus or hyprctl latency.
            let mut payload = assemble_context_payload(
                None,
                context_provider.as_ref(),
                atspi_provider.as_ref(),
                Some(&cancel),
            );
            let ready = !cancel.is_cancelled() && self.desktop_ready();
            let observation = {
                let mut state = self.state.lock().expect("server state lock");
                state.context_cancels.remove(&connection_id);
                if let Err(err) =
                    state.verify_connection(connection_id, request.session_handle.as_deref())
                {
                    return RequestOutcome::Reply(Err(err));
                }
                if !ready
                    || cancel.is_cancelled()
                    || state.paused.is_some()
                    || state.guard.assert_session().is_err()
                {
                    // Preserve the cancelled-lookup contract, but return no desktop data.
                    return RequestOutcome::Reply(Ok((
                        assemble_context_payload(None, None, None, None),
                        None,
                    )));
                }
                state
                    .observation
                    .as_ref()
                    .filter(|observation| {
                        if !state.capture_on_demand || request.id.starts_with("perception-") {
                            return true;
                        }
                        let Some(latest) = state.latest_frame.as_ref().filter(|frame| {
                            frame.observation.seq == observation.seq
                                && frame.published_at.elapsed() <= Duration::from_secs(1)
                        }) else {
                            return false;
                        };
                        let active = payload.get("active").filter(|value| value.is_object());
                        match (latest.observation.active_window.as_ref(), active) {
                            (Some(window), Some(active)) => {
                                active.get("address").and_then(Value::as_str)
                                    == Some(&window.address)
                                    && active.get("class").and_then(Value::as_str)
                                        == Some(&window.class)
                            }
                            (None, None) => true,
                            _ => false,
                        }
                    })
                    .map(|observation| {
                        json!({
                            "target": observation.target,
                            "seq": observation.seq,
                        })
                    })
            };
            if let Some(obj) = payload.as_object_mut() {
                // Attach the observation after the slow external queries so the
                // sequence is fresh when the reply reaches the agent. The
                // capture loop can keep publishing frames outside the lock.
                obj.insert("observation".to_owned(), observation.unwrap_or(Value::Null));
            }
            return RequestOutcome::Reply(Ok((payload, None)));
        }
        let (generation, checks) = match &validated {
            ValidatedPayload::ActionPropose {
                action,
                task_generation,
            } => {
                // Only the active lease may record proposals or query the desktop.
                let Some(handle) = request.session_handle.as_deref() else {
                    return RequestOutcome::Reply(fail(
                        ErrorCode::SchemaInvalid,
                        "action.propose requires a session_handle",
                    ));
                };
                let generation = {
                    let state = self.lock_state_recover();
                    if let Err(error) = state.verify_connection(connection_id, Some(handle)) {
                        return RequestOutcome::Reply(Err(error));
                    }
                    if state.task_fencing
                        && !task_generation.is_some_and(|generation| {
                            generation > state.cancelled_task_generation
                                && generation >= state.latest_task_generation
                        })
                    {
                        return RequestOutcome::Reply(fail(
                            ErrorCode::InjectionSuspended,
                            "stale or missing task generation",
                        ));
                    }
                    if state.paused.is_some() || state.guard.assert_session().is_err() {
                        return RequestOutcome::Reply(fail(
                            ErrorCode::InjectionSuspended,
                            "desktop paused",
                        ));
                    }
                    state.generation
                };
                if let Err(error) = self.append_service_journal(
                    "action.proposed",
                    Some(handle),
                    redacted_action(action),
                ) {
                    self.pause("journal_error");
                    return RequestOutcome::Reply(Err(error));
                }
                if !self.desktop_ready() {
                    return RequestOutcome::Reply(fail(
                        ErrorCode::InjectionSuspended,
                        "desktop unavailable",
                    ));
                }
                let Ok(model) = self.visual_model(&action.action) else {
                    self.pause("model_unavailable");
                    return RequestOutcome::Reply(fail(
                        ErrorCode::InjectionSuspended,
                        "model_unavailable: visual input paused",
                    ));
                };
                let mut delegation = None;
                let focus = self.check_focus_and_delegation(action, Some(&mut delegation));
                (
                    Some(generation),
                    ProposalChecks {
                        focus,
                        model,
                        delegation,
                    },
                )
            }
            _ => (
                None,
                ProposalChecks {
                    focus: Ok(None),
                    model: None,
                    delegation: None,
                },
            ),
        };
        let (result, deferred_execution, deferred_confirmation, pending_journal) = {
            let mut state = self.state.lock().expect("server state lock");
            if generation.is_some_and(|g| g != state.generation) {
                return RequestOutcome::Reply(fail(
                    ErrorCode::InjectionSuspended,
                    "desktop changed during proposal",
                ));
            }
            let result =
                state.handle_request(connection_id, request, validated, notify_stream, checks);
            (
                result,
                state.deferred_execution.take(),
                state.deferred_confirmation.take(),
                state.take_pending_journal(),
            )
        };
        if result.is_ok() && request.op == Op::SessionEnd {
            self.clear_annotations();
            self.wake_capture();
        }
        // Release the global state lock before journal disk I/O / fsync.
        if result.is_ok() && matches!(request.op, Op::SessionStart | Op::SessionRebind) {
            self.heartbeat();
            self.wake_capture();
        }
        if result.is_ok() {
            if let Err((code, message)) = self.flush_journal_records_strict(pending_journal) {
                if deferred_execution.is_some() {
                    self.lock_state_recover().executing = None;
                }
                self.pause("journal_error");
                if deferred_confirmation.is_some() {
                    let pending_journal = {
                        let mut state = self.state.lock().expect("server state lock");
                        state.confirmation_starting = None;
                        state.take_pending_journal()
                    };
                    self.flush_journal_records(pending_journal);
                }
                return RequestOutcome::Reply(Err((code, message)));
            }
        } else {
            self.flush_journal_records(pending_journal);
        }
        if let Some(mut pending) = deferred_confirmation {
            // Spawn the overlay surface and await its Ready handshake outside the
            // server state lock so stop/pause, heartbeats, and frame capture keep moving.
            let spawned = pending
                .terminal_binary
                .as_deref()
                .map(Prompt::start)
                .transpose()
                .map_err(|_| ConfirmationError::Spawn("restricted prompt unavailable".into()))
                .and_then(|prompt| {
                    pending.spec.prompt_generation = prompt.as_ref().map(|p| p.generation.clone());
                    spawn_confirmation(&pending.spec).map(|surface| (surface, prompt))
                });
            let (outcome, confirm_record, pending_journal) = {
                let mut state = self.state.lock().expect("server state lock");
                state.confirmation_starting = None;
                let mut confirm_record = None;
                let outcome = match spawned {
                    Err(error) => Err((error.wire_code(), error.to_string())),
                    Ok((prepared, prompt)) => {
                        let cancellation = if let Some(reason) = &state.paused {
                            Some(format!("paused: {reason}"))
                        } else if state.generation != pending.generation {
                            Some("generation_changed".to_owned())
                        } else if state.guard.assert_session().is_err() {
                            Some("session_guard".to_owned())
                        } else if state.active_session_id().as_deref()
                            != Some(pending.session_id.as_str())
                        {
                            Some("session_changed".to_owned())
                        } else if state
                            .verify_connection(pending.connection_id, Some(&pending.session_id))
                            .is_err()
                        {
                            Some("connection_invalid".to_owned())
                        } else if state.confirmation.injection_suspended() {
                            Some("confirmation_suspended".to_owned())
                        } else {
                            None
                        };
                        if let Some(reason) = cancellation {
                            prepared.cancel();
                            Err((
                                ErrorCode::InjectionSuspended,
                                format!("confirmation cancelled during launch: {reason}"),
                            ))
                        } else {
                            match state.confirmation.install_prepared(prepared) {
                                Err(error) => Err((error.wire_code(), error.to_string())),
                                Ok(view) => {
                                    confirm_record = Some(PendingJournalRecord {
                                        kind: "confirmation.requested".to_owned(),
                                        session_id: Some(pending.session_id.clone()),
                                        data: json!({
                                            "confirmation_id": view.confirmation_id,
                                            "action_id": audit_id(&pending.proposal.id),
                                            "observation_seq": view.observation_seq,
                                            "expires_at": view.expires_at,
                                            "reason": pending.reason_name,
                                        }),
                                    });
                                    state.pending_action = Some(PendingAction {
                                        request_id: pending.request_id.clone(),
                                        prompt,
                                        generation: pending.generation,
                                        model: pending.model,
                                        focus: pending.focus,
                                        view: view.clone(),
                                        proposal: pending.proposal,
                                        connection_id: pending.connection_id,
                                        reason_name: pending.reason_name.clone(),
                                    });
                                    state.last_resolution = None;
                                    Ok((
                                        json!({
                                            "decision": "confirm",
                                            "reason": pending.reason_name,
                                            "confirmation_session_id": view.confirmation_id,
                                            "action_hash": view.action_hash,
                                            "target": view.target,
                                            "observation_seq": view.observation_seq,
                                            "expires_at": view.expires_at,
                                            "pending": true,
                                        }),
                                        None,
                                    ))
                                }
                            }
                        }
                    }
                };
                (outcome, confirm_record, state.take_pending_journal())
            };
            self.flush_journal_records(pending_journal);
            if let Some(record) = confirm_record
                && let Err((code, message)) = self.flush_journal_records_strict(vec![record])
            {
                let rollback_journal = {
                    let mut state = self.state.lock().expect("server state lock");
                    state.cancel_pending_confirmation("journal_error");
                    state.take_pending_journal()
                };
                self.flush_journal_records(rollback_journal);
                return RequestOutcome::Reply(Err((code, message)));
            }
            return RequestOutcome::Reply(outcome);
        }
        if let Some(execution) = deferred_execution {
            return RequestOutcome::Execute(Box::new(execution));
        }
        RequestOutcome::Reply(result)
    }

    fn cleanup_connection(&self, connection_id: u64) {
        // Cancel in-flight input before waiting for the state lock so a
        // disconnect mid-drag releases immediately.
        self.cancel_connection_execution(connection_id);
        let pending_journal = {
            let mut state = self.state.lock().expect("server state lock");
            if state
                .sessions
                .active()
                .is_some_and(|session| session.connection_id() == connection_id)
            {
                self.clear_annotations();
            }
            state.cleanup_connection(connection_id);
            state.take_pending_journal()
        };
        self.flush_journal_records(pending_journal);
        self.wake_capture();
    }
}

/// Listening daemon server. Bind on a dedicated runtime directory and call
/// [`Self::accept_one`] or [`Self::accept_spawn`] to serve connections.
pub struct DaemonServer {
    listener: UnixListener,
    socket_path: PathBuf,
    handle: DaemonHandle,
    allowed_uid: u32,
}

impl fmt::Debug for DaemonServer {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("DaemonServer")
            .field("socket_path", &self.socket_path)
            .field("allowed_uid", &self.allowed_uid)
            .finish()
    }
}

impl DaemonServer {
    /// Bind the control socket. Creates missing parent directories with mode
    /// `0700` and sets the socket to `0600`.
    pub fn bind(path: impl AsRef<Path>, config: ServerConfig) -> Result<Self, ServerError> {
        Self::bind_with_epoch(path, config, 0)
    }

    pub(crate) fn bind_with_epoch(
        path: impl AsRef<Path>,
        config: ServerConfig,
        frame_epoch: u32,
    ) -> Result<Self, ServerError> {
        let socket_path = path.as_ref().to_path_buf();
        if socket_path.exists() {
            let metadata = fs::symlink_metadata(&socket_path)?;
            if metadata.file_type().is_socket() {
                fs::remove_file(&socket_path)?;
            } else {
                return Err(ServerError::SocketExists(socket_path));
            }
        }
        if let Some(parent) = socket_path.parent()
            && !parent.as_os_str().is_empty()
            && !parent.exists()
        {
            let mut builder = DirBuilder::new();
            builder.recursive(true).mode(0o700);
            builder.create(parent)?;
        }
        let listener = UnixListener::bind(&socket_path)?;
        fs::set_permissions(&socket_path, fs::Permissions::from_mode(0o600))?;
        let allowed_uid = config.allowed_uid.unwrap_or_else(process_effective_uid);
        let state = ServerState::new(&config, allowed_uid, frame_epoch)?;
        let overlay = config.annotation_socket.and_then(OverlayClient::connect);
        let handle = DaemonHandle::new(state, allowed_uid, overlay);
        Ok(Self {
            listener,
            socket_path,
            handle,
            allowed_uid,
        })
    }

    pub fn socket_path(&self) -> &Path {
        &self.socket_path
    }

    pub fn handle(&self) -> DaemonHandle {
        self.handle.clone()
    }

    pub fn allowed_uid(&self) -> u32 {
        self.allowed_uid
    }

    /// Exported metrics spans for this server instance (tests/diagnostics).
    pub fn metrics_snapshot(&self) -> Vec<Value> {
        self.handle.metrics_snapshot()
    }

    /// Accept and handle one connection synchronously on the caller thread.
    pub fn accept_one(&self) -> io::Result<()> {
        let (stream, _address) = self.listener.accept()?;
        handle_connection(stream, self.handle.clone(), self.allowed_uid)
    }

    /// Accept one connection and handle it on a dedicated thread.
    pub fn accept_spawn(&self) -> io::Result<JoinHandle<io::Result<()>>> {
        let (stream, _address) = self.listener.accept()?;
        let handle = self.handle.clone();
        let allowed_uid = self.allowed_uid;
        Ok(thread::spawn(move || {
            handle_connection(stream, handle, allowed_uid)
        }))
    }

    /// Wait up to `timeout` for one incoming connection.
    ///
    /// Returns `Ok(None)` when the timeout expires. Used by the daemon service
    /// so stop/shutdown does not block in `accept()`.
    pub fn accept_with_timeout(
        &self,
        timeout: Duration,
    ) -> io::Result<Option<JoinHandle<io::Result<()>>>> {
        let fd = self.listener.as_fd();
        let mut fds = [PollFd::new(&fd, PollFlags::IN)];
        let poll_timeout = Timespec {
            tv_sec: i64::try_from(timeout.as_secs()).unwrap_or(i64::MAX),
            tv_nsec: i64::from(timeout.subsec_nanos()),
        };
        let ready = poll(&mut fds, Some(&poll_timeout)).map_err(io::Error::from)?;
        if ready == 0 {
            return Ok(None);
        }
        let (stream, _address) = self.listener.accept()?;
        let handle = self.handle.clone();
        let allowed_uid = self.allowed_uid;
        if handle.active_connections() >= MAX_CONNECTIONS {
            return Ok(None);
        }
        Ok(Some(thread::spawn(move || {
            handle_connection(stream, handle, allowed_uid)
        })))
    }

    /// Handle an already-accepted stream (useful for tests using socketpair or
    /// accepted connections directly).
    pub fn serve_stream(&self, stream: UnixStream) -> io::Result<()> {
        handle_connection(stream, self.handle.clone(), self.allowed_uid)
    }
}

impl Drop for DaemonServer {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.socket_path);
    }
}

fn process_effective_uid() -> u32 {
    fs::metadata("/proc/self")
        .map(|metadata| metadata.uid())
        .unwrap_or(0)
}

fn handle_connection(stream: UnixStream, handle: DaemonHandle, allowed_uid: u32) -> io::Result<()> {
    stream.set_write_timeout(Some(REQUEST_TIMEOUT))?;
    let credentials = socket_peercred(&stream).map_err(io::Error::from)?;
    let peer_uid = credentials.uid.as_raw();
    if peer_uid != allowed_uid {
        let response = Response::error(
            "invalid",
            ErrorCode::UnauthorizedPeer,
            format!("peer uid {peer_uid} rejected; expected {allowed_uid}"),
        );
        let _ = write_frame(&stream, &response, None);
        let _ = stream.shutdown(Shutdown::Both);
        return Ok(());
    }
    let connection_id = handle.next_connection_id();
    let notify = stream.try_clone()?;
    if !handle.register_connection(connection_id, stream.try_clone()?) {
        return Ok(());
    }
    let mut reader = FrameReader::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut stream_id = 0;
    loop {
        let frame = match reader.read_with_deadline(&stream, Some(Instant::now() + REQUEST_TIMEOUT))
        {
            Ok(Some(frame)) => frame,
            Ok(None) | Err(FrameReadError::Eof) => break,
            Err(FrameReadError::Io(_)) => break,
            Err(FrameReadError::Protocol(error)) => {
                handle.record_request_error(None, error.code);
                let response = Response::error("invalid", error.code, error.message);
                let _ = write_frame(&stream, &response, None);
                break;
            }
        };
        if !frame.fds.is_empty() {
            drop(frame.fds);
            handle.record_request_error(None, ErrorCode::UnsupportedDescriptor);
            let response = Response::error(
                "invalid",
                ErrorCode::UnsupportedDescriptor,
                "requests must not carry descriptors",
            );
            if write_frame(&stream, &response, None).is_err() {
                break;
            }
            continue;
        }
        let request = match skynet_protocol::wire::parse_request_value(&frame.value) {
            Ok(request) => request,
            Err((id, error)) => {
                handle.record_request_error(None, error.code);
                let id = id.unwrap_or_else(|| "invalid".to_owned());
                let response = Response::error(id, error.code, error.message);
                if write_frame(&stream, &response, None).is_err() || error.fatal {
                    break;
                }
                continue;
            }
        };
        // Ordered IDs keep read-only streams bounded without relaxing replay checks.
        let ordered = request
            .id
            .strip_prefix("perception-")
            .or_else(|| request.id.strip_prefix("idle-"));
        let stream_op_allowed = if request.id.starts_with("perception-") {
            matches!(request.op, Op::ContextGet | Op::FrameGet | Op::FrameRelease)
        } else {
            request.op == Op::SessionStatus
        };
        if ordered.is_some() && !stream_op_allowed {
            let code = ErrorCode::SchemaInvalid;
            handle.record_request_error(Some(&request), code);
            if write_frame(
                &stream,
                &Response::error(
                    request.id,
                    code,
                    "request id prefix is reserved for read-only traffic",
                ),
                None,
            )
            .is_err()
            {
                break;
            }
            continue;
        }
        let next_id = ordered.and_then(|id| id.parse::<u64>().ok());
        if ordered.is_some() && next_id.is_none_or(|id| id <= stream_id)
            || seen_ids.contains(&request.id)
        {
            handle.record_request_error(Some(&request), ErrorCode::DuplicateId);
            let response = Response::error(
                request.id.clone(),
                ErrorCode::DuplicateId,
                "duplicate request id on this connection",
            );
            if write_frame(&stream, &response, None).is_err() {
                break;
            }
            continue;
        }
        if let Some(id) = next_id {
            stream_id = id;
        } else if seen_ids.len() == MAX_REQUEST_IDS {
            let response = Response::error(
                request.id.clone(),
                ErrorCode::BudgetExhausted,
                "connection request limit reached",
            );
            let _ = write_frame(&stream, &response, None);
            break;
        }
        if next_id.is_none() {
            seen_ids.insert(request.id.clone());
        }
        let validated = match request.validate_payload() {
            Ok(validated) => validated,
            Err(error) => {
                handle.record_request_error(Some(&request), error.code);
                let response = Response::error(request.id.clone(), error.code, error.message);
                if write_frame(&stream, &response, None).is_err() {
                    break;
                }
                continue;
            }
        };
        let outcome =
            handle.process_request(connection_id, &request, validated, notify.try_clone().ok());
        let result = match outcome {
            RequestOutcome::Reply(result) => {
                if let Err((code, _)) = &result {
                    handle.record_request_error(Some(&request), *code);
                }
                result
            }
            RequestOutcome::Execute(pending) => {
                let pending_connection = pending.connection_id;
                let watcher = spawn_disconnect_watcher(
                    pending
                        .notify_stream
                        .as_ref()
                        .and_then(|stream| stream.try_clone().ok()),
                    handle.clone(),
                    pending_connection,
                );
                let result = handle.execute_pending(pending);
                watcher.store(true, Ordering::SeqCst);
                result
            }
        };
        match result {
            Ok((result, fd)) => {
                let response = Response::ok(request.id.clone(), result);
                let written = write_frame(&stream, &response, fd.as_ref().map(AsFd::as_fd));
                drop(fd);
                if written.is_err() {
                    break;
                }
            }
            Err((code, message)) => {
                let response = Response::error(request.id.clone(), code, message);
                if write_frame(&stream, &response, None).is_err() {
                    break;
                }
            }
        }
    }
    reader.close_pending();
    handle.cleanup_connection(connection_id);
    let _ = stream.shutdown(Shutdown::Both);
    Ok(())
}

/// Watch the peer socket for hangup while a side effect executes so a
/// disconnecting agent cancels input between individual events.
fn spawn_disconnect_watcher(
    stream: Option<UnixStream>,
    handle: DaemonHandle,
    connection_id: u64,
) -> Arc<AtomicBool> {
    let stop = Arc::new(AtomicBool::new(false));
    let Some(stream) = stream else {
        return stop;
    };
    let shared_stop = stop.clone();
    thread::spawn(move || {
        while !shared_stop.load(Ordering::SeqCst) {
            let fd = stream.as_fd();
            let mut fds = [PollFd::new(&fd, PollFlags::RDHUP)];
            let timeout = Timespec {
                tv_sec: 0,
                tv_nsec: 20_000_000,
            };
            match poll(&mut fds, Some(&timeout)) {
                Ok(0) => continue,
                Ok(_) => {
                    let revents = fds[0].revents();
                    if revents.intersects(
                        PollFlags::RDHUP | PollFlags::HUP | PollFlags::ERR | PollFlags::NVAL,
                    ) {
                        handle.cancel_connection_execution(connection_id);
                        break;
                    }
                }
                Err(rustix::io::Errno::INTR) => continue,
                Err(_) => break,
            }
        }
    });
    stop
}

/// Generate a Server-pushed event for a frame readiness notification.
pub fn frame_ready_event(target: skynet_protocol::Target, seq: u64) -> Event {
    Event::FrameReady { target, seq }
}

/// Wire-level approval attempts through agent operations are always rejected.
pub fn reject_agent_approval() -> ConfirmationError {
    ConfirmationError::AgentApprovalRejected
}

/// Read the current Unix time (seconds) for approval-expiry tests.
pub fn now_seconds() -> u64 {
    unix_now_seconds()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::os::unix::net::UnixStream;

    #[test]
    fn listening_controls_reserve_only_their_pointer_bounds() {
        let desktop = CompositorState::from_hyprctl(
            "[]",
            "[]",
            Some(
                r#"{
                    "DP-2":{"levels":{"3":[
                        {"namespace":"skynet-listening","x":1000,"y":20,"w":200,"h":40},
                        {"namespace":"skynet-overlay","x":900,"y":0,"w":500,"h":500}
                    ]}}
                }"#,
            ),
        )
        .unwrap();
        let hits = |monitor, start, end| assistant_controls_in_path(&desktop, monitor, start, end);
        assert!(hits("DP-2", [1000.0, 20.0], [1000.0, 20.0]));
        assert!(hits("DP-2", [900.0, 40.0], [1300.0, 40.0]));
        assert!(!hits("DP-2", [1200.0, 20.0], [1200.0, 50.0]));
        assert!(!hits("DP-2", [1000.0, 60.0], [1100.0, 60.0]));
        assert!(!hits("DP-2", [999.0, 30.0], [999.0, 50.0]));
        assert!(!hits("DP-1", [1000.0, 30.0], [1100.0, 30.0]));
    }

    #[test]
    fn terminal_input_denial_matches_shared_edges_and_drag_paths() {
        use crate::context::CompositorState;
        use skynet_protocol::policy::DenyReason;

        struct Desktop(CompositorState);
        impl ContextProvider for Desktop {
            fn snapshot(&self) -> Result<CompositorState, String> {
                Ok(self.0.clone())
            }
        }
        let desktop = CompositorState::from_hyprctl_with_active(
            r#"[
                {"address":"0xabc","class":"editor","mapped":true,"at":[64,0],"size":[64,128],"monitor":0},
                {"address":"0xdef","class":"foot","mapped":true,"at":[32,32],"size":[32,32],"monitor":0}
            ]"#,
            r#"[{"id":0,"name":"HEADLESS-1","width":128,"height":128,"focused":true}]"#,
            None,
            Some(r#"{"address":"0xabc","class":"editor"}"#),
        )
        .unwrap();
        let config = ServerConfig {
            context_provider: Some(Arc::new(Desktop(desktop))),
            ..ServerConfig::default()
        };
        let handle = DaemonHandle::new(ServerState::new(&config, 0, 1).unwrap(), 0, None);
        let point = |x: i32, y: i32| json!({"x":f64::from(x)/128.0,"y":f64::from(y)/128.0});
        let run = |action, fields: Value| {
            let mut wire = json!({"v":1,"id":"terminal-input","effect":"unknown","timeout_ms":1000,
                "target":{"kind":"monitor","connector":"HEADLESS-1","observation_seq":1},"action":action});
            wire.as_object_mut()
                .unwrap()
                .extend(fields.as_object().unwrap().clone());
            let proposal = skynet_protocol::wire::validate_action_value(&wire).unwrap();
            handle.checked_focus(&proposal).map(|_| ())
        };
        let click = |x, y| {
            let mut fields = point(x, y);
            fields["button"] = json!("left");
            fields["count"] = json!(1);
            run("click", fields)
        };
        let drag = |from, to| run("drag", json!({"from":from,"to":to,"duration_ms":250}));
        let denied = Err(DenyReason::TerminalCommandDenied);
        assert_eq!(
            [
                click(64, 48),
                click(63, 48),
                drag(point(80, 16), point(16, 36)),
                drag(point(80, 48), point(48, 80)),
                drag(point(80, 16), point(16, 80))
            ],
            [Ok(()), denied.clone(), Ok(()), Ok(()), denied]
        );
    }

    #[test]
    fn annotations_enclose_visual_execution_and_clear_on_failure_or_stop() {
        let (overlay, _wake) = annotations::OverlayClient::queue();
        let target = json!({"kind":"monitor","connector":"HEADLESS-1","observation_seq":1});
        let area = crate::context::LogicalGeometry::new(50.0, 20.0, 200.0, 100.0, 1.0);
        for (action, fields) in [
            ("click", json!({"x":0.25,"y":0.6,"button":"left","count":1})),
            (
                "drag",
                json!({"from":{"x":0.25,"y":0.6},"to":{"x":0.8,"y":0.4},"duration_ms":250}),
            ),
            ("type", json!({"text":"private text"})),
        ] {
            let mut wire = json!({"v":1,"id":"overlay-test","effect":"unknown",
                "timeout_ms":1000,"target":target,"action":action});
            wire.as_object_mut()
                .unwrap()
                .extend(fields.as_object().unwrap().clone());
            let proposal = skynet_protocol::wire::validate_action_value(&wire).unwrap();
            let guard = overlay.mark_action(&proposal, &area);
            let before_input = overlay.drain();
            assert_eq!(before_input[0]["annotation"]["type"], "point");
            assert_eq!(before_input[1]["annotation"]["type"], "circle");
            assert_eq!(before_input[2]["annotation"]["text"], action);
            assert_eq!(before_input[0]["layout_coordinates"], true);
            if action != "type" {
                assert_eq!(before_input[0]["annotation"]["x"], 100.0);
                assert_eq!(before_input[0]["annotation"]["y"], 80.0);
            }
            drop(guard); // Also runs when input returns an error.
            assert_eq!(overlay.drain(), [json!({"command":"clear"})]);
        }
        let state = ServerState::new(&ServerConfig::default(), 0, 1).unwrap();
        let handle = DaemonHandle::new(state, 0, Some(overlay.clone()));
        handle.pause("test_stop");
        assert_eq!(overlay.drain(), [json!({"command":"clear"})]);
    }

    #[test]
    fn window_focus_change_pauses_other_program_dispatches() {
        for (executable, argv) in [
            ("/usr/bin/true", json!([])),
            ("/usr/bin/grim", json!(["-g", "0,0 1x1", "/tmp/shot.png"])),
            (
                "/usr/bin/grim",
                json!(["-o", "HEADLESS-2", "/tmp/shot.png"]),
            ),
            (
                "/usr/bin/grim",
                json!(["-o", "HEADLESS-1", "/tmp/shot.png", "extra"]),
            ),
        ] {
            let proposal = serde_json::from_value(json!({
                "v":1,"id":"shot","action":"run_program","effect":"unknown","shell":false,
                "executable":executable,"argv":argv,"timeout_ms":2000,
                "target":{"kind":"monitor","connector":"HEADLESS-1","observation_seq":1}
            }))
            .unwrap();
            let mut state = ServerState::new(&ServerConfig::default(), 0, 1).unwrap();
            let started = state.sessions.start(1, true).unwrap();
            let (notify, _peer) = UnixStream::pair().unwrap();
            state.connections.insert(
                1,
                ConnectionRecord {
                    lease: started.connection_lease.id,
                    notify,
                },
            );
            // Exercise the focus gate even for grim arguments that policy rejects.
            state.executing = Some(ExecutionFocus::for_proposal(&proposal, true, None));
            state.active_window_address = "abc".into();
            let handle = DaemonHandle::new(state, 0, None);
            handle.focus_changed("0xdef");
            assert_eq!(
                handle.is_paused().as_deref(),
                Some("focus_changed"),
                "{executable} {argv}"
            );
        }
    }

    #[test]
    fn frame_reader_rejects_excessive_depth() {
        let (client, server) = UnixStream::pair().expect("pair");
        let mut nested = String::new();
        for _ in 0..20 {
            nested.push('[');
        }
        nested.push('0');
        for _ in 0..20 {
            nested.push(']');
        }
        let payload = format!("{nested}\n");
        let writer = thread::spawn(move || {
            let mut stream = client;
            stream.write_all(payload.as_bytes()).expect("write");
        });
        let mut reader = FrameReader::new();
        let error = reader.read(&server).err().expect("depth error");
        match error {
            FrameReadError::Protocol(wire) => assert_eq!(wire.code, ErrorCode::DepthExceeded),
            other => panic!("expected depth error, got {other:?}"),
        }
        writer.join().expect("writer");
    }

    #[test]
    fn frame_reader_closes_pending_descriptors_on_malformed_frame() {
        let (client, server) = UnixStream::pair().expect("pair");
        let (memfd, _) = rustix::fs::memfd_create("reader-leak", rustix::fs::MemfdFlags::CLOEXEC)
            .map(|fd| (fd, ()))
            .expect("memfd");
        let fds = [memfd.as_fd()];
        let mut space = [std::mem::MaybeUninit::<u8>::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut ancillary = SendAncillaryBuffer::new(&mut space);
        assert!(ancillary.push(SendAncillaryMessage::ScmRights(&fds)));
        let payload = b"{not-json}\n";
        let sent = sendmsg(
            client.as_fd(),
            &[IoSlice::new(payload)],
            &mut ancillary,
            SendFlags::empty(),
        )
        .expect("sendmsg");
        assert_eq!(sent, payload.len());
        let mut reader = FrameReader::new();
        let error = reader.read(&server).err().expect("invalid json");
        match error {
            FrameReadError::Protocol(wire) => assert_eq!(wire.code, ErrorCode::InvalidJson),
            other => panic!("expected invalid json, got {other:?}"),
        }
        assert_eq!(reader.pending_fds.len(), 0);
    }

    #[test]
    fn frame_reader_keeps_descriptors_with_their_own_line() {
        let (mut client, server) = UnixStream::pair().expect("pair");
        let memfd = rustix::fs::memfd_create("reader-frame", rustix::fs::MemfdFlags::CLOEXEC)
            .expect("memfd");
        client.write_all(b"{\"first\":true}\n").expect("plain line");
        write_frame(&client, &json!({"second": true}), Some(memfd.as_fd())).expect("fd line");

        let mut reader = FrameReader::new();
        let first = reader
            .read(&server)
            .expect("first read")
            .expect("first frame");
        let second = reader
            .read(&server)
            .expect("second read")
            .expect("second frame");
        assert_eq!(first.value, json!({"first": true}));
        assert!(first.fds.is_empty());
        assert_eq!(second.value, json!({"second": true}));
        assert_eq!(second.fds.len(), 1);
    }

    #[test]
    fn duplicate_request_ids_are_rejected_by_the_server() {
        let temp = std::env::temp_dir().join(format!("skynet-server-dup-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        let socket = temp.join("daemon.sock");
        let config = ServerConfig::default();
        let server = DaemonServer::bind(&socket, config).expect("bind");
        let handle = server.handle();
        let server_thread = thread::spawn(move || {
            server.accept_one().expect("accept 1");
            server.accept_one().expect("accept 2");
        });
        let _ = handle;
        let mut stream = UnixStream::connect(&socket).expect("connect");
        let request = Response::ok("r1", json!({}));
        let _ = request;
        let line =
            "{\"id\":\"r1\",\"op\":\"session.status\",\"session_handle\":null,\"payload\":{}}\n";
        stream.write_all(line.as_bytes()).expect("write 1");
        let mut reader = BufReader::new(stream.try_clone().expect("clone"));
        let mut first = String::new();
        reader.read_line(&mut first).expect("read 1");
        stream.write_all(line.as_bytes()).expect("write 2");
        let mut second = String::new();
        reader.read_line(&mut second).expect("read 2");
        let first_value: Value = serde_json::from_str(first.trim()).expect("json 1");
        let second_value: Value = serde_json::from_str(second.trim()).expect("json 2");
        assert_eq!(first_value["error"]["code"], "session_not_active");
        assert_eq!(second_value["error"]["code"], "duplicate_id");
        drop(reader);
        drop(stream);
        // The second accept is only needed to prove connect/disconnect cleanup
        // remains usable; connect again to release the server thread.
        let second_stream = UnixStream::connect(&socket).expect("connect 2");
        drop(second_stream);
        server_thread.join().expect("server thread");
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn stop_and_pause_paths_survive_poisoned_state_lock() {
        let temp =
            std::env::temp_dir().join(format!("skynet-server-poison-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        let socket = temp.join("daemon.sock");
        let server = DaemonServer::bind(&socket, ServerConfig::default()).expect("bind");
        let handle = server.handle();

        assert_eq!(handle.active_connections(), 0);
        let (peer, _client) = UnixStream::pair().expect("pair");
        assert!(handle.register_connection(1, peer));
        assert_eq!(handle.active_connections(), 1);

        let state_to_poison = Arc::clone(&handle.state);
        let _ = thread::spawn(move || {
            let _guard = state_to_poison.lock().expect("lock before panic");
            panic!("simulated panic holding state lock");
        })
        .join();
        assert!(handle.state.is_poisoned());

        handle.pause("kill_switch");
        assert_eq!(handle.is_paused().as_deref(), Some("kill_switch"));
        handle.record_stop_with_detail(StopSource::Cli, Some("after_poison"));
        handle.shutdown_all_connections();
        assert!(handle.resume());
        assert_eq!(handle.is_paused(), None);
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn connection_limit_reclaims_slots_and_shutdown_closes_admission() {
        let state = ServerState::new(&ServerConfig::default(), process_effective_uid(), 1)
            .expect("server state");
        let handle = DaemonHandle::new(state, process_effective_uid(), None);
        let mut peers = Vec::new();
        for id in 0..MAX_CONNECTIONS as u64 {
            let (stream, peer) = UnixStream::pair().expect("connection");
            assert!(handle.register_connection(id, stream));
            peers.push(peer);
        }
        let (stream, _peer) = UnixStream::pair().expect("over limit");
        assert!(!handle.register_connection(MAX_CONNECTIONS as u64, stream));
        handle.cleanup_connection(0);
        let (stream, _peer) = UnixStream::pair().expect("replacement");
        assert!(handle.register_connection(MAX_CONNECTIONS as u64, stream));
        handle.cleanup_connection(1);
        handle.shutdown_all_connections();
        let (stream, _peer) = UnixStream::pair().expect("after shutdown");
        assert!(!handle.register_connection(MAX_CONNECTIONS as u64 + 1, stream));
    }

    #[test]
    fn connection_request_limit_closes_without_forgetting_replay_ids() {
        let uid = process_effective_uid();
        let state = ServerState::new(&ServerConfig::default(), uid, 1).expect("server state");
        let handle = DaemonHandle::new(state, uid, None);
        let (server, mut client) = UnixStream::pair().expect("connection");
        let worker = thread::spawn(move || handle_connection(server, handle, uid));
        let mut responses = BufReader::new(client.try_clone().expect("clone"));
        let mut request = |id: &str| {
            writeln!(
                client,
                "{}",
                json!({
                    "id": id, "op": "session.status",
                    "session_handle": null, "payload": {},
                })
            )
            .expect("write request");
            let mut line = String::new();
            responses.read_line(&mut line).expect("read response");
            serde_json::from_str::<Value>(&line).expect("response JSON")["error"]["code"].clone()
        };
        for id in 1..=(MAX_REQUEST_IDS + 1) {
            assert_eq!(request(&format!("idle-{id}")), "session_not_active");
        }
        assert_eq!(request("idle-1"), "duplicate_id");
        for id in 0..MAX_REQUEST_IDS {
            assert_eq!(request(&format!("r{id}")), "session_not_active");
        }
        assert_eq!(request("r0"), "duplicate_id");
        assert_eq!(request("perception-1"), "schema_invalid");
        assert_eq!(request("overflow"), "budget_exhausted");
        assert_eq!(responses.read_line(&mut String::new()).expect("EOF"), 0);
        worker.join().expect("worker").expect("connection handler");
    }
}
