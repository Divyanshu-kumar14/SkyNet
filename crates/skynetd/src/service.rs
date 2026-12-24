//! Daemon lifecycle state machine: capture, input execution, confirmation
//! pumping, watchdog, lock/suspend handling, stop, and journal integration.

use std::collections::{HashMap, HashSet};
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use skynet_protocol::{
    Action, ActionProposal, Button, ErrorCode, Target, wire::validate_action_value,
};

use crate::adapters::AdapterRegistry;
use crate::capture::{
    CaptureBackend, CaptureError, CaptureRequest, Observation, SamplingGate, WaylandCapture,
};
use crate::context::{EventStream, HyprlandContext, HyprlandEvent};
use crate::coordinates::{CurrentTarget, LayoutBounds};
use crate::frames::{BgraFrame, Frame};
use crate::input::{CancellationToken, InputBackend, InputError, InputReceipt, NativeAction};
use crate::journal::{
    DEFAULT_MAX_JOURNAL_BYTES, DaemonJournal, JournalError, resolve_journal_dir, sanitize_message,
};
use crate::server::{
    ActionExecutor, DaemonHandle, DaemonServer, ExecutionOutcome, ServerConfig, ServerError,
    target_identity,
};
use crate::session_guard::{GuardBlock, SessionGuard};
use crate::stop::{StopSource, StopSubscription};
use crate::watchdog::{DEFAULT_WATCHDOG_TIMEOUT, Watchdog};

/// Maximum normalized frame width offered to capture.
pub const DEFAULT_CAPTURE_MAX_WIDTH: u32 = 1280;
/// Capture deadline per attempt; keeps stop/cancel latency bounded.
pub const CAPTURE_REQUEST_DEADLINE: Duration = Duration::from_millis(500);
/// Poll interval for idle capture/confirmation loops.
pub const SERVICE_POLL_INTERVAL: Duration = Duration::from_millis(25);

/// State transitions emitted by `org.freedesktop.login1` D-Bus monitoring.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LogindEvent {
    /// Session `LockedHint` changed or `Lock`/`Unlock` fired.
    LockChanged(bool),
    /// Manager `PrepareForSleep(start)` fired (`true` = entering sleep).
    PrepareForSleep(bool),
    /// Session active state changed (for example, VT switch moved away).
    SessionActive(bool),
    /// Active VT reported by logind changed (`None` when unknown).
    ActiveVt(Option<u32>),
    /// The logind bus or session object is unavailable; fail closed.
    Unavailable(String),
}

/// Apply one `org.freedesktop.login1` event to `guard` and return any sticky
/// daemon pause `(reason, detail)`. Unlock, wake, and VT return never clear a
/// latched pause; explicit user review is always required.
pub fn handle_logind_event(
    guard: &mut SessionGuard,
    event: LogindEvent,
) -> Option<(&'static str, String)> {
    match event {
        LogindEvent::LockChanged(true) => {
            guard.set_locked(true);
            Some(("lock", "session_locked".to_owned()))
        }
        LogindEvent::LockChanged(false) => {
            guard.set_locked(false);
            None
        }
        LogindEvent::PrepareForSleep(true) => {
            guard.prepare_sleep(true);
            Some(("suspend", "system_suspended".to_owned()))
        }
        LogindEvent::PrepareForSleep(false) => {
            guard.prepare_sleep(false);
            None
        }
        LogindEvent::SessionActive(active) => {
            guard.set_session_active(active);
            (!active).then(|| ("vt_changed", "session_inactive".to_owned()))
        }
        LogindEvent::ActiveVt(vt) => {
            guard.set_active_vt(vt);
            match guard.assert_actionable() {
                Err(GuardBlock::VtMismatch { .. }) | Err(GuardBlock::Paused(_)) => {
                    Some(("vt_changed", format!("active_vt:{vt:?}")))
                }
                _ => None,
            }
        }
        LogindEvent::Unavailable(reason) => {
            guard.set_locked(true);
            Some(("logind_unavailable", sanitize_message(&reason)))
        }
    }
}

/// Captured pixels handed from a capture backend to the daemon registry.
pub enum CapturedFrameData {
    Pixels(BgraFrame),
    Sealed(Frame),
}

/// One capture result with metadata and immutable pixel data.
pub struct CapturedObservation {
    pub observation: Observation,
    pub frame: CapturedFrameData,
}

/// Capture backend used by the daemon service.
pub trait ServiceCapture: Send {
    fn capture(&mut self, request: CaptureRequest) -> Result<CapturedObservation, CaptureError>;
}

/// Production capture wrapper around [`WaylandCapture`].
pub struct WaylandServiceCapture {
    inner: WaylandCapture,
}

impl WaylandServiceCapture {
    pub fn connect(context: HyprlandContext) -> Result<Self, CaptureError> {
        Ok(Self {
            inner: WaylandCapture::connect(context)?,
        })
    }
}

impl ServiceCapture for WaylandServiceCapture {
    fn capture(&mut self, request: CaptureRequest) -> Result<CapturedObservation, CaptureError> {
        let observation = self.inner.capture(request)?;
        let lease =
            self.inner
                .take_frame(observation.seq)
                .ok_or_else(|| CaptureError::CaptureFailed {
                    reason: "capture did not produce a frame lease".to_owned(),
                })?;
        let seq = lease.seq();
        let lease_id = lease.lease();
        let frame = lease.into_frame();
        self.inner
            .release_sealed(seq, lease_id)
            .map_err(CaptureError::Frame)?;
        Ok(CapturedObservation {
            observation,
            frame: CapturedFrameData::Sealed(frame),
        })
    }
}

/// Resolves the live target geometry immediately before injection.
pub trait TargetResolver: Send + Sync {
    fn resolve(&self, observation: &Observation) -> Result<CurrentTarget, String>;
}

/// Production resolver backed by a live Hyprland context query.
pub struct HyprlandTargetResolver {
    context: HyprlandContext,
}

impl HyprlandTargetResolver {
    pub fn new(context: HyprlandContext) -> Self {
        Self { context }
    }
}

impl TargetResolver for HyprlandTargetResolver {
    fn resolve(&self, observation: &Observation) -> Result<CurrentTarget, String> {
        let state = self
            .context
            .query_state()
            .map_err(|error| format!("context query failed: {error}"))?;
        CurrentTarget::from_state(&state, observation).map_err(|error| error.to_string())
    }
}

/// Resolver for deterministic tests using the observation's own geometry.
pub struct StaticTargetResolver {
    monitor: String,
    layout: LayoutBounds,
}

impl StaticTargetResolver {
    pub fn new(monitor: impl Into<String>, layout: LayoutBounds) -> Self {
        Self {
            monitor: monitor.into(),
            layout,
        }
    }
}

impl TargetResolver for StaticTargetResolver {
    fn resolve(&self, observation: &Observation) -> Result<CurrentTarget, String> {
        Ok(CurrentTarget::new(
            observation.clone(),
            observation.logical_geometry,
            observation.transform,
            self.monitor.clone(),
            self.layout,
        ))
    }
}

/// Errors from daemon service startup, serving, or journal setup.
#[derive(Debug)]
pub enum ServiceError {
    Io(std::io::Error),
    Server(ServerError),
    Journal(JournalError),
    MissingTargetResolver,
    InputBackend(String),
    AlreadyServing,
    InvalidConfiguration(String),
}

impl fmt::Display for ServiceError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => write!(formatter, "service io error: {error}"),
            Self::Server(error) => write!(formatter, "server error: {error}"),
            Self::Journal(error) => write!(formatter, "journal error: {error}"),
            Self::MissingTargetResolver => {
                formatter.write_str("an input backend requires a target resolver")
            }
            Self::InputBackend(message) => {
                write!(formatter, "native input backend failed to start: {message}")
            }
            Self::AlreadyServing => formatter.write_str("daemon service is already serving"),
            Self::InvalidConfiguration(message) => {
                write!(formatter, "invalid service configuration: {message}")
            }
        }
    }
}

impl std::error::Error for ServiceError {}

impl From<std::io::Error> for ServiceError {
    fn from(error: std::io::Error) -> Self {
        Self::Io(error)
    }
}

impl From<ServerError> for ServiceError {
    fn from(error: ServerError) -> Self {
        Self::Server(error)
    }
}

impl From<JournalError> for ServiceError {
    fn from(error: JournalError) -> Self {
        Self::Journal(error)
    }
}

/// Factory that constructs the native input backend on its dedicated worker
/// thread. `NativeInput` contains non-`Send` xkbcommon pointers, so the worker
/// owns the backend and executes requests serially.
pub type InputBackendFactory = Box<dyn FnOnce() -> Result<Box<dyn InputBackend>, String> + Send>;

/// Configuration for [`DaemonService::start`].
pub struct ServiceConfig {
    pub socket_path: PathBuf,
    /// Server/policy/confirmation controls. `journal`, `executor`, and
    /// `watchdog` are filled in by the service.
    pub server: ServerConfig,
    pub journal_dir: Option<PathBuf>,
    pub journal_max_bytes: u64,
    pub watchdog_timeout: Duration,
    pub stop_socket: Option<PathBuf>,
    pub capture_target: Option<Target>,
    pub capture_max_width: Option<u32>,
    pub capture_max_fps: u32,
    pub capture: Option<Box<dyn ServiceCapture + Send>>,
    pub input_factory: Option<InputBackendFactory>,
    pub target_resolver: Option<Arc<dyn TargetResolver>>,
    pub adapters: Option<AdapterRegistry>,
}

impl ServiceConfig {
    pub fn new(socket_path: impl Into<PathBuf>) -> Self {
        Self {
            socket_path: socket_path.into(),
            server: ServerConfig::default(),
            journal_dir: None,
            journal_max_bytes: DEFAULT_MAX_JOURNAL_BYTES,
            watchdog_timeout: DEFAULT_WATCHDOG_TIMEOUT,
            stop_socket: None,
            capture_target: None,
            capture_max_width: Some(DEFAULT_CAPTURE_MAX_WIDTH),
            capture_max_fps: 12,
            capture: None,
            input_factory: None,
            target_resolver: None,
            adapters: None,
        }
    }
}

struct ActiveExecution {
    connection_id: u64,
    token: CancellationToken,
}

struct InputRequest {
    action: NativeAction,
    target: CurrentTarget,
    token: CancellationToken,
    reply: Sender<Result<InputReceipt, InputError>>,
}

struct ServiceExecutor {
    input_tx: Option<Sender<InputRequest>>,
    resolver: Option<Arc<dyn TargetResolver>>,
    adapters: Option<AdapterRegistry>,
    recent_observations: Arc<Mutex<HashMap<u64, Observation>>>,
    active: Mutex<HashMap<u64, ActiveExecution>>,
    cancelled_connections: Mutex<HashSet<u64>>,
    next_id: AtomicU64,
    base_cancel: CancellationToken,
    pause_flag: Arc<AtomicBool>,
}

impl ServiceExecutor {
    fn spawn(
        factory: Option<InputBackendFactory>,
        resolver: Option<Arc<dyn TargetResolver>>,
        adapters: Option<AdapterRegistry>,
        recent_observations: Arc<Mutex<HashMap<u64, Observation>>>,
        base_cancel: CancellationToken,
        pause_flag: Arc<AtomicBool>,
    ) -> Result<Self, ServiceError> {
        let input_tx = if let Some(factory) = factory {
            let (input_tx, input_rx) = mpsc::channel::<InputRequest>();
            let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();
            let spawned = thread::Builder::new()
                .name("skynetd-input".to_owned())
                .spawn(move || match factory() {
                    Ok(mut backend) => {
                        let _ = ready_tx.send(Ok(()));
                        while let Ok(request) = input_rx.recv() {
                            let result =
                                backend.execute(request.action, &request.target, &request.token);
                            let _ = request.reply.send(result);
                        }
                    }
                    Err(error) => {
                        let _ = ready_tx.send(Err(error));
                    }
                })
                .map_err(|error| ServiceError::InputBackend(error.to_string()))?;
            let _ = spawned;
            match ready_rx.recv() {
                Ok(Ok(())) => Some(input_tx),
                Ok(Err(error)) => return Err(ServiceError::InputBackend(error)),
                Err(_) => {
                    return Err(ServiceError::InputBackend(
                        "input worker exited during startup".to_owned(),
                    ));
                }
            }
        } else {
            None
        };
        Ok(Self {
            input_tx,
            resolver,
            adapters,
            recent_observations,
            active: Mutex::new(HashMap::new()),
            cancelled_connections: Mutex::new(HashSet::new()),
            next_id: AtomicU64::new(1),
            base_cancel,
            pause_flag,
        })
    }

    fn recent_observation(&self, target: &Target) -> Option<Observation> {
        let observations = self
            .recent_observations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        observations
            .get(&target.observation_seq)
            .filter(|observation| observation.target == *target)
            .cloned()
    }

    fn connection_cancelled(&self, connection_id: u64) -> bool {
        self.cancelled_connections
            .lock()
            .expect("cancelled connections lock")
            .contains(&connection_id)
    }

    fn cancel_connection(&self, connection_id: u64) {
        self.cancelled_connections
            .lock()
            .expect("cancelled connections lock")
            .insert(connection_id);
        let active = self.active.lock().expect("active executions lock");
        for execution in active.values() {
            if execution.connection_id == connection_id {
                execution.token.cancel();
            }
        }
    }

    fn cancel_all(&self) {
        let active = self.active.lock().expect("active executions lock");
        for execution in active.values() {
            execution.token.cancel();
        }
    }
}

impl ActionExecutor for ServiceExecutor {
    fn check_scope(
        &self,
        proposal: &ActionProposal,
    ) -> Result<(), skynet_protocol::policy::DenyReason> {
        if let Action::Adapter(name) = &proposal.action
            && name == "delete"
        {
            let root = self
                .adapters
                .as_ref()
                .and_then(|adapters| adapters.config().fixture_state_dir.as_deref());
            let path = proposal
                .parameters
                .as_ref()
                .and_then(|p| p.get("path"))
                .and_then(|v| v.as_str());
            if !crate::adapters::fixture::in_trash_scope(root, path) {
                return Err(skynet_protocol::policy::DenyReason::DefaultDenyRule(
                    "outside_fixture_scope".into(),
                ));
            }
        }
        Ok(())
    }

    fn execute(&self, proposal: &ActionProposal, connection_id: u64) -> ExecutionOutcome {
        self.execute_guarded(proposal, connection_id, CancellationToken::new())
    }

    fn execute_guarded(
        &self,
        proposal: &ActionProposal,
        connection_id: u64,
        token: CancellationToken,
    ) -> ExecutionOutcome {
        let started = Instant::now();
        let elapsed = || u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
        if self.base_cancel.is_cancelled() || self.pause_flag.load(Ordering::SeqCst) {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::InjectionSuspended,
                "input execution is paused or stopping",
            );
        }
        if self.connection_cancelled(connection_id) {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::InjectionSuspended,
                "connection was cancelled before dispatch",
            );
        }
        if matches!(proposal.action, Action::Wait) {
            let ms = proposal.ms.unwrap_or(0);
            let execution_id = self.next_id.fetch_add(1, Ordering::Relaxed);
            self.active.lock().expect("active executions lock").insert(
                execution_id,
                ActiveExecution {
                    connection_id,
                    token: token.clone(),
                },
            );
            if self.base_cancel.is_cancelled()
                || self.pause_flag.load(Ordering::SeqCst)
                || self.connection_cancelled(connection_id)
            {
                token.cancel();
            }
            let completed =
                wait_cancelable(ms, &token) && !self.connection_cancelled(connection_id);
            self.active
                .lock()
                .expect("active executions lock")
                .remove(&execution_id);
            if !completed {
                return ExecutionOutcome::failure(
                    elapsed(),
                    ErrorCode::InjectionSuspended,
                    "wait cancelled",
                );
            }
            return ExecutionOutcome::success(elapsed(), 0);
        }
        if matches!(proposal.action, Action::Stop) {
            return ExecutionOutcome::success(elapsed(), 0);
        }
        if let Some(adapters) = &self.adapters
            && adapters.supports(&proposal.action)
        {
            if let Some(resolver) = &self.resolver
                && !matches!(
                    proposal.action,
                    Action::Wait
                        | Action::OverlayPoint
                        | Action::OverlayCircle
                        | Action::OverlayText
                        | Action::OverlayClear
                        | Action::Stop
                )
            {
                let Some(observation) = self.recent_observation(&proposal.target) else {
                    return ExecutionOutcome::failure(
                        elapsed(),
                        ErrorCode::StaleTarget,
                        "no fresh observation is available for the action target",
                    );
                };
                if let Err(message) = resolver.resolve(&observation) {
                    return ExecutionOutcome::failure(
                        elapsed(),
                        ErrorCode::StaleTarget,
                        sanitize_message(&message),
                    );
                }
            }
            let execution_id = self.next_id.fetch_add(1, Ordering::Relaxed);
            self.active.lock().expect("active executions lock").insert(
                execution_id,
                ActiveExecution {
                    connection_id,
                    token: token.clone(),
                },
            );
            if self.base_cancel.is_cancelled()
                || self.pause_flag.load(Ordering::SeqCst)
                || self.connection_cancelled(connection_id)
            {
                token.cancel();
            }
            let outcome = adapters.execute(proposal, &token);
            self.active
                .lock()
                .expect("active executions lock")
                .remove(&execution_id);
            return outcome;
        }
        let Some(input_tx) = &self.input_tx else {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::PolicyDenied,
                "action has no native input backend configured",
            );
        };
        let Some(resolver) = &self.resolver else {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::Internal,
                "native input backend requires a target resolver",
            );
        };
        let native = match native_action_from_proposal(proposal) {
            Ok(action) => action,
            Err((code, message)) => {
                return ExecutionOutcome::failure(elapsed(), code, message);
            }
        };
        let Some(observation) = self.recent_observation(&proposal.target) else {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::StaleTarget,
                "no fresh observation is available for the action target",
            );
        };
        let execution_id = self.next_id.fetch_add(1, Ordering::Relaxed);
        {
            let mut active = self.active.lock().expect("active executions lock");
            active.insert(
                execution_id,
                ActiveExecution {
                    connection_id,
                    token: token.clone(),
                },
            );
        }
        let current = match resolver.resolve(&observation) {
            Ok(current) => current,
            Err(message) => {
                self.active
                    .lock()
                    .expect("active executions lock")
                    .remove(&execution_id);
                return ExecutionOutcome::failure(
                    elapsed(),
                    ErrorCode::StaleTarget,
                    sanitize_message(&message),
                );
            }
        };
        if self.base_cancel.is_cancelled()
            || self.pause_flag.load(Ordering::SeqCst)
            || token.is_cancelled()
            || self.connection_cancelled(connection_id)
        {
            self.active
                .lock()
                .expect("active executions lock")
                .remove(&execution_id);
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::InjectionSuspended,
                "cancelled before input dispatch",
            );
        }
        let (reply_tx, reply_rx) = mpsc::channel();
        let result = if input_tx
            .send(InputRequest {
                action: native,
                target: current,
                token: token.clone(),
                reply: reply_tx,
            })
            .is_err()
        {
            Err(InputError::Io("input worker is unavailable".to_owned()))
        } else {
            match reply_rx.recv() {
                Ok(result) => result,
                Err(_) => Err(InputError::Io("input worker stopped".to_owned())),
            }
        };
        self.active
            .lock()
            .expect("active executions lock")
            .remove(&execution_id);
        match result {
            Ok(receipt) => ExecutionOutcome::success(elapsed(), receipt.event_count),
            Err(error) => input_error_outcome(error, elapsed()),
        }
    }

    fn cancel_connection(&self, connection_id: u64) {
        ServiceExecutor::cancel_connection(self, connection_id);
    }

    fn cancel_all(&self) {
        ServiceExecutor::cancel_all(self);
    }
}

fn wait_cancelable(ms: u64, token: &CancellationToken) -> bool {
    let deadline = Instant::now() + Duration::from_millis(ms);
    loop {
        if token.is_cancelled() {
            return false;
        }
        let now = Instant::now();
        if now >= deadline {
            return true;
        }
        let remaining = deadline.saturating_duration_since(now);
        if token.wait_timeout(remaining.min(Duration::from_millis(5))) {
            return false;
        }
    }
}

fn native_action_from_proposal(
    proposal: &ActionProposal,
) -> Result<NativeAction, (ErrorCode, String)> {
    let point = |x: Option<skynet_protocol::Normalized>,
                 y: Option<skynet_protocol::Normalized>,
                 name: &str|
     -> Result<(f64, f64), (ErrorCode, String)> {
        match (x, y) {
            (Some(x), Some(y)) => Ok((x.get(), y.get())),
            _ => Err((
                ErrorCode::SchemaInvalid,
                format!("{name} requires normalized x and y"),
            )),
        }
    };
    match &proposal.action {
        Action::Move => {
            let (x, y) = point(proposal.x, proposal.y, "move")?;
            Ok(NativeAction::Move { x, y })
        }
        Action::Click => {
            let (x, y) = point(proposal.x, proposal.y, "click")?;
            let button = proposal.button.unwrap_or(Button::Left);
            let count = proposal.count.unwrap_or(1);
            let count = u8::try_from(count).map_err(|_| {
                (
                    ErrorCode::OutOfRange,
                    "click count does not fit in the native action".to_owned(),
                )
            })?;
            Ok(NativeAction::Click {
                x,
                y,
                button,
                count,
            })
        }
        Action::Scroll => {
            let (x, y) = point(proposal.x, proposal.y, "scroll")?;
            Ok(NativeAction::Scroll {
                x,
                y,
                dx: proposal.dx.unwrap_or(0.0),
                dy: proposal.dy.unwrap_or(0.0),
            })
        }
        Action::Drag => {
            let from = proposal.from.ok_or_else(|| {
                (
                    ErrorCode::SchemaInvalid,
                    "drag requires a from point".to_owned(),
                )
            })?;
            let to = proposal.to.ok_or_else(|| {
                (
                    ErrorCode::SchemaInvalid,
                    "drag requires a to point".to_owned(),
                )
            })?;
            let duration_ms = proposal.duration_ms.ok_or_else(|| {
                (
                    ErrorCode::SchemaInvalid,
                    "drag requires duration_ms".to_owned(),
                )
            })?;
            Ok(NativeAction::Drag {
                from_x: from.x.get(),
                from_y: from.y.get(),
                to_x: to.x.get(),
                to_y: to.y.get(),
                duration_ms,
            })
        }
        Action::Type => Ok(NativeAction::Type {
            text: proposal
                .text
                .clone()
                .ok_or_else(|| (ErrorCode::SchemaInvalid, "type requires text".to_owned()))?,
        }),
        Action::Key => Ok(NativeAction::Key {
            keys: proposal
                .keys
                .clone()
                .ok_or_else(|| (ErrorCode::SchemaInvalid, "key requires keys".to_owned()))?,
        }),
        other => Err((
            ErrorCode::PolicyDenied,
            format!(
                "action {} has no input backend in this daemon stage",
                other.wire_name()
            ),
        )),
    }
}

fn input_error_outcome(error: InputError, duration_ms: u64) -> ExecutionOutcome {
    let code = match &error {
        InputError::Cancelled => ErrorCode::InjectionSuspended,
        InputError::StaleTarget(_) | InputError::Coordinate(_) => ErrorCode::StaleTarget,
        InputError::InvalidAction(_)
        | InputError::UnsupportedKey(_)
        | InputError::UnsupportedCharacter { .. }
        | InputError::TextTooLong { .. } => ErrorCode::PolicyDenied,
        _ => ErrorCode::Internal,
    };
    ExecutionOutcome::failure(duration_ms, code, error.to_string())
}

impl ServiceInner {
    fn trigger_pause(&self, reason: &str, source: StopSource, detail: Option<&str>) {
        let repeated = self.handle.is_paused().as_deref() == Some(reason);
        self.pause_flag.store(true, Ordering::SeqCst);
        // Even a repeated stop invalidates an acknowledgement still in progress.
        self.handle.pause(reason);
        if repeated {
            return;
        }
        self.handle.record_stop_with_detail(source, detail);
        *self
            .latest_observation
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        self.recent_observations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clear();
    }

    fn handle_stop(&self, source: StopSource) {
        self.trigger_pause(
            &format!("stop_{}", source.as_str()),
            source,
            Some("stop_requested"),
        );
    }

    fn resume_after_review(&self) -> bool {
        if self.stopped.load(Ordering::SeqCst) {
            return false;
        }
        let resumed = self.handle.resume();
        if resumed {
            self.pause_flag.store(false, Ordering::SeqCst);
            if self.stopped.load(Ordering::SeqCst) || self.handle.is_paused().is_some() {
                self.pause_flag.store(true, Ordering::SeqCst);
                return false;
            }
            self.watchdog.heartbeat();
        }
        resumed
    }
}

struct ServiceInner {
    socket_path: PathBuf,
    server: Arc<DaemonServer>,
    handle: DaemonHandle,
    journal_dir: PathBuf,
    boot_epoch: String,
    cancel: CancellationToken,
    watchdog: Arc<Watchdog>,
    pause_flag: Arc<AtomicBool>,
    latest_observation: Arc<Mutex<Option<Observation>>>,
    recent_observations: Arc<Mutex<HashMap<u64, Observation>>>,
    stop_socket: Option<PathBuf>,
    capture_backend: Mutex<Option<Box<dyn ServiceCapture + Send>>>,
    capture_target: Mutex<Option<Target>>,
    capture_max_width: Option<u32>,
    capture_max_fps: u32,
    serving: AtomicBool,
    stopped: AtomicBool,
}

/// Cloneable daemon service wrapper. `serve` runs the accept/capture/watchdog
/// loops; `stop` cancels and releases owned input from any thread.
#[derive(Clone)]
pub struct DaemonService {
    inner: Arc<ServiceInner>,
}

impl DaemonService {
    /// Bind the daemon socket, open the durable journal, reconcile any
    /// pre-dispatch records from previous boots, and prepare the executor.
    pub fn start(config: ServiceConfig) -> Result<Self, ServiceError> {
        let ServiceConfig {
            socket_path,
            mut server,
            journal_dir,
            journal_max_bytes,
            watchdog_timeout,
            stop_socket,
            capture_target,
            capture_max_width,
            capture_max_fps,
            capture,
            input_factory,
            target_resolver,
            adapters,
        } = config;
        if let Some(ref registry) = adapters {
            registry.register_policy(&mut server.policy);
        }
        let journal_dir = match journal_dir {
            Some(dir) => dir,
            None => resolve_journal_dir()?,
        };
        let journal = Arc::new(Mutex::new(DaemonJournal::open(
            &journal_dir,
            journal_max_bytes,
        )?));
        let (boot_epoch, frame_epoch, restored_session, recovered_count) = {
            let mut guard = journal
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let epoch = guard.boot_epoch().to_owned();
            guard.append(
                "daemon.started",
                None,
                json!({
                    "pid": std::process::id(),
                    "watchdog_timeout_ms": watchdog_timeout.as_millis() as u64,
                    "wire_protocol": "v1",
                }),
            )?;
            let recovered = guard.recover_unresolved_intents()?;
            let recovered_count = recovered.len();
            if recovered_count > 0 {
                let _ = guard.append(
                    "daemon.reconciled",
                    None,
                    json!({"in_doubt_count": recovered_count}),
                )?;
            }
            let live = guard.recovery_state()?;
            (epoch, live.frame_epoch, live.session, live.doubts.len())
        };
        let cancel = CancellationToken::new();
        let watchdog = Arc::new(Watchdog::new(watchdog_timeout));
        let pause_flag = Arc::new(AtomicBool::new(recovered_count > 0));
        let latest_observation = Arc::new(Mutex::new(None));
        let recent_observations = Arc::new(Mutex::new(HashMap::new()));

        let executor: Option<Arc<dyn ActionExecutor>> =
            if let Some(executor) = server.executor.clone() {
                Some(executor)
            } else if input_factory.is_some() || adapters.is_some() {
                if input_factory.is_some() && target_resolver.is_none() {
                    return Err(ServiceError::MissingTargetResolver);
                }
                Some(Arc::new(ServiceExecutor::spawn(
                    input_factory,
                    target_resolver.clone(),
                    adapters,
                    recent_observations.clone(),
                    cancel.clone(),
                    pause_flag.clone(),
                )?))
            } else {
                None
            };

        server.journal = Some(journal);
        server.watchdog = Some(watchdog.clone());
        server.executor = executor;
        let server = Arc::new(DaemonServer::bind_with_epoch(
            &socket_path,
            server,
            frame_epoch,
        )?);
        let handle = server.handle();
        if let Some(ref target) = capture_target {
            handle.set_expected_target(Some(target_identity(target)));
        }
        if let Some(snapshot) = restored_session {
            handle
                .restore_session(snapshot)
                .map_err(|error| ServiceError::InvalidConfiguration(error.to_string()))?;
        }
        if recovered_count > 0 {
            handle.pause("in_doubt_reconciliation");
        }
        let inner = Arc::new(ServiceInner {
            socket_path,
            server,
            handle,
            journal_dir,
            boot_epoch,
            cancel,
            watchdog,
            pause_flag,
            latest_observation,
            recent_observations,
            stop_socket,
            capture_backend: Mutex::new(capture),
            capture_target: Mutex::new(capture_target),
            capture_max_width,
            capture_max_fps,
            serving: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
        });
        Ok(Self { inner })
    }

    pub fn handle(&self) -> DaemonHandle {
        self.inner.handle.clone()
    }

    pub fn server(&self) -> &Arc<DaemonServer> {
        &self.inner.server
    }

    pub fn journal_dir(&self) -> &Path {
        &self.inner.journal_dir
    }

    pub fn boot_epoch(&self) -> &str {
        &self.inner.boot_epoch
    }

    pub fn watchdog(&self) -> &Arc<Watchdog> {
        &self.inner.watchdog
    }

    pub fn latest_observation(&self) -> Option<Observation> {
        let observation = self
            .inner
            .latest_observation
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone()?;
        // The server invalidates its generation synchronously on disconnect;
        // the capture worker may still be returning from the old request.
        (self.inner.handle.current_observation_seq() == Some(observation.seq))
            .then_some(observation)
    }

    pub fn set_capture_target(&self, target: Option<Target>) {
        let mut current = self
            .inner
            .capture_target
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        if *current != target {
            self.inner
                .handle
                .set_expected_target(target.as_ref().map(target_identity));
            *current = target;
            *self
                .inner
                .latest_observation
                .lock()
                .unwrap_or_else(|p| p.into_inner()) = None;
            self.inner
                .recent_observations
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .clear();
        }
    }

    pub fn is_paused(&self) -> Option<String> {
        self.inner.handle.is_paused()
    }

    pub fn is_stopped(&self) -> bool {
        self.inner.stopped.load(Ordering::SeqCst)
    }

    /// Pause injection/capture, cancel active input, and record the stop.
    pub fn handle_stop(&self, source: StopSource) {
        self.inner.handle_stop(source);
    }

    /// Lock state notification: lock pauses and cancels input; unlock does not
    /// resume automatically.
    pub fn notify_lock(&self, locked: bool) {
        self.inner.handle.notify_lock(locked);
        if locked {
            self.inner
                .trigger_pause("lock", StopSource::Lock, Some("session_locked"));
        }
    }

    pub fn notify_suspend(&self) {
        self.inner.handle.notify_suspend();
        self.inner
            .trigger_pause("suspend", StopSource::Lock, Some("system_suspended"));
    }

    pub fn set_expected_vt(&self, vt: Option<u32>) {
        self.inner.handle.set_expected_vt(vt);
    }

    /// Apply a `org.freedesktop.login1` event fail-closed to the daemon guard
    /// and pause state. Never auto-resumes on unlock, wake, or VT return.
    pub fn apply_logind_event(&self, event: LogindEvent) {
        let pause = self
            .inner
            .handle
            .with_guard_mut(|guard| handle_logind_event(guard, event));
        if let Some((reason, detail)) = pause {
            self.inner
                .trigger_pause(reason, StopSource::Lock, Some(&detail));
        }
    }

    /// Keep watching even when capture is idle or frozen for confirmation.
    pub fn watch_compositor(&self, context: HyprlandContext, mut events: EventStream) {
        let service = self.clone();
        thread::spawn(move || {
            while !service.is_stopped() {
                match events.read_available() {
                    Ok(batch) => {
                        for event in batch {
                            service.apply_compositor_event(event);
                        }
                    }
                    Err(_) => {
                        service
                            .inner
                            .handle
                            .with_guard_mut(|g| g.compositor_connected(false));
                        service.inner.trigger_pause(
                            "compositor_disconnected",
                            StopSource::Lock,
                            None,
                        );
                        // Retry only the pinned instance. A replacement instance needs
                        // fresh Wayland objects and an explicitly authorised rebind.
                        loop {
                            if service
                                .inner
                                .cancel
                                .wait_timeout(Duration::from_millis(250))
                            {
                                return;
                            }
                            if let Ok(stream) = context.subscribe() {
                                events = stream;
                                service
                                    .inner
                                    .handle
                                    .with_guard_mut(|g| g.compositor_connected(true));
                                break;
                            }
                        }
                    }
                }
                service.inner.cancel.wait_timeout(Duration::from_millis(10));
            }
        });
    }

    pub fn apply_compositor_event(&self, event: HyprlandEvent) {
        match event {
            HyprlandEvent::Other { name, data } => match name.as_str() {
                "lock" => self.notify_lock(true),
                "unlock" => self.notify_lock(false),
                "sessionlock" | "lockstate" => self.notify_lock(data != "0"),
                "suspend" => self.notify_suspend(),
                "monitorremovedv2" => {
                    self.inner
                        .trigger_pause("monitor_removed", StopSource::Lock, None)
                }
                _ => {}
            },
            HyprlandEvent::MonitorRemoved { .. } => {
                self.inner
                    .trigger_pause("monitor_removed", StopSource::Lock, None);
            }
            HyprlandEvent::ActiveWindowV2 { address } => self.inner.handle.focus_changed(&address),
            HyprlandEvent::CloseWindow { address } => {
                let target = self.inner.capture_target.lock().expect("capture target");
                if target
                    .as_ref()
                    .and_then(|t| t.address.as_deref())
                    .is_some_and(|a| a.trim_start_matches("0x") == address.trim_start_matches("0x"))
                {
                    drop(target);
                    self.inner
                        .trigger_pause("window_closed", StopSource::Lock, None);
                }
            }
            _ => {}
        }
    }

    /// Explicit user action to clear a watchdog/lock/stop pause.
    pub fn resume_after_user_review(&self) -> bool {
        self.inner.resume_after_review()
    }

    /// Stop the service, release owned input, record the stop, and remove the
    /// runtime socket. Idempotent and safe from signal/control threads.
    pub fn stop(&self) {
        self.stop_with_detail(StopSource::Cli, "daemon_stop");
    }

    pub fn stop_with_detail(&self, source: StopSource, detail: &str) {
        if self.inner.stopped.swap(true, Ordering::SeqCst) {
            return;
        }
        self.inner.cancel.cancel();
        self.inner.pause_flag.store(true, Ordering::SeqCst);
        self.inner.handle.cancel_all_executions();
        self.inner.handle.pause("daemon_stopped");
        self.inner
            .handle
            .record_stop_with_detail(source, Some(detail));
        self.inner.handle.clear_stale_target();
        *self
            .inner
            .latest_observation
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        self.inner
            .recent_observations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clear();
        let session_id = self.inner.handle.active_session_id();
        let _ = self.inner.handle.append_service_journal(
            "daemon.stopping",
            session_id.as_deref(),
            json!({"reason": sanitize_message(detail)}),
        );
        self.inner.handle.shutdown_all_connections();
        let _ = fs::remove_file(&self.inner.socket_path);
    }

    /// Run the daemon accept loop and background lifecycle workers until stop.
    pub fn serve(&self) -> Result<(), ServiceError> {
        if self.inner.serving.swap(true, Ordering::SeqCst) {
            return Err(ServiceError::AlreadyServing);
        }
        let mut joined: Vec<JoinHandle<()>> = Vec::new();

        {
            let inner = self.inner.clone();
            joined.push(thread::spawn(move || confirmation_pump(inner)));
        }
        {
            let inner = self.inner.clone();
            joined.push(thread::spawn(move || watchdog_loop(inner)));
        }
        if let Some(stop_socket) = self.inner.stop_socket.clone() {
            let inner = self.inner.clone();
            let _ = thread::spawn(move || stop_subscription_loop(inner, stop_socket));
        }
        let capture_backend = self
            .inner
            .capture_backend
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(backend) = capture_backend {
            let inner = self.inner.clone();
            let _ = thread::spawn(move || capture_loop(inner, backend));
        }

        let mut accept_error: Option<ServiceError> = None;
        while !self.inner.cancel.is_cancelled() {
            match self.inner.server.accept_with_timeout(SERVICE_POLL_INTERVAL) {
                Ok(Some(connection)) => drop(connection),
                Ok(None) => {}
                Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(error) => {
                    if self.inner.cancel.is_cancelled() {
                        break;
                    }
                    let _ = self.inner.handle.append_service_journal(
                        "error",
                        None,
                        json!({
                            "code": "accept_failed",
                            "message": sanitize_message(&error.to_string()),
                        }),
                    );
                    accept_error = Some(ServiceError::Io(error));
                    break;
                }
            }
        }
        self.stop();
        for handle in joined {
            let _ = handle.join();
        }
        match accept_error {
            Some(error) => Err(error),
            None => Ok(()),
        }
    }
}

fn confirmation_pump(inner: Arc<ServiceInner>) {
    loop {
        if inner.cancel.is_cancelled() {
            break;
        }
        if inner.handle.injection_suspended() {
            if let Err(error) = inner.handle.poll_confirmation(SERVICE_POLL_INTERVAL) {
                let _ = inner.handle.append_service_journal(
                    "error",
                    inner.handle.active_session_id().as_deref(),
                    json!({
                        "code": "confirmation_poll_failed",
                        "message": sanitize_message(&error.to_string()),
                    }),
                );
            }
            // Yield the server state lock between surface polls so capture,
            // agent requests, and stop handling are not starved.
            if inner.cancel.wait_timeout(Duration::from_millis(5)) {
                break;
            }
        } else if inner.cancel.wait_timeout(SERVICE_POLL_INTERVAL) {
            break;
        }
    }
}

fn watchdog_loop(inner: Arc<ServiceInner>) {
    loop {
        if inner.cancel.wait_timeout(SERVICE_POLL_INTERVAL) {
            break;
        }
        if !inner.handle.has_bound_active_session() {
            continue;
        }
        if inner.handle.is_paused().is_some() {
            continue;
        }
        if inner.handle.injection_suspended() {
            // Do not expire a quiet client while the user is reviewing a confirmation card.
            inner.watchdog.heartbeat();
            continue;
        }
        if inner.watchdog.expired() && inner.handle.is_paused().is_none() {
            inner.trigger_pause(
                "watchdog_heartbeat_timeout",
                StopSource::Watchdog,
                Some("heartbeat_timeout"),
            );
        }
    }
}

fn stop_subscription_loop(inner: Arc<ServiceInner>, socket_path: PathBuf) {
    while !inner.cancel.is_cancelled() {
        match StopSubscription::connect(&socket_path) {
            Ok(mut subscription) => {
                while let Ok(event) = subscription.next_event() {
                    inner.handle_stop(event.source);
                    if inner.cancel.is_cancelled() {
                        return;
                    }
                }
            }
            Err(_) => {
                if inner.cancel.wait_timeout(Duration::from_millis(200)) {
                    return;
                }
            }
        }
    }
}

fn capture_loop(inner: Arc<ServiceInner>, mut backend: Box<dyn ServiceCapture + Send>) {
    let mut gate = SamplingGate::with_max_fps(inner.capture_max_fps);
    // The backend and daemon registries allocate independent sequences.
    // Only wait for damage after a successful publication in this session.
    let mut previous = None;
    let clear_target = |inner: &ServiceInner| {
        // Clear only the service cache here. The transition already invalidated
        // the server generation. Repeated invalidation can race a slow resume.
        *inner
            .latest_observation
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
        inner
            .recent_observations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clear();
    };
    loop {
        if inner.cancel.is_cancelled() {
            break;
        }
        if !inner.handle.has_bound_active_session() || inner.handle.is_paused().is_some() {
            previous = None;
            gate.pause();
            clear_target(&inner);
            if inner.cancel.wait_timeout(SERVICE_POLL_INTERVAL) {
                break;
            }
            continue;
        }
        if inner.handle.injection_suspended() {
            // Keep the observation the user is reviewing stable while the
            // confirmation surface is pending; do not drop it as stale.
            if inner.cancel.wait_timeout(SERVICE_POLL_INTERVAL) {
                break;
            }
            continue;
        }
        let target = inner
            .capture_target
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone();
        let Some(target) = target else {
            previous = None;
            gate.pause();
            if inner.cancel.wait_timeout(SERVICE_POLL_INTERVAL) {
                break;
            }
            continue;
        };
        let now = Instant::now();
        let request = CaptureRequest {
            target: target.clone(),
            fresh_after_seq: None,
            max_width: inner.capture_max_width,
            deadline: Some(now + CAPTURE_REQUEST_DEADLINE),
        };
        let Some(mut request) = gate.offer(request, true, now) else {
            let delay = gate
                .time_until_ready(Instant::now())
                .min(Duration::from_millis(20));
            if !delay.is_zero() && inner.cancel.wait_timeout(delay) {
                break;
            }
            continue;
        };
        if !inner.handle.desktop_ready() {
            clear_target(&inner);
            continue;
        }
        let Some(generation) = inner.handle.capture_generation() else {
            continue;
        };
        if let Some((epoch, last_target, seq)) = previous.take()
            && generation == epoch
            && target == last_target
        {
            request.fresh_after_seq = Some(seq);
        }
        match backend.capture(request) {
            Ok(captured) => {
                if inner.cancel.is_cancelled() {
                    break;
                }
                // Confirmation pending, pause, or session end while the
                // capture was in flight must drop that stale frame instead of
                // advancing the observation under a pending action.
                if inner.handle.injection_suspended()
                    || inner.handle.is_paused().is_some()
                    || !inner.handle.has_bound_active_session()
                    || !inner.handle.desktop_ready()
                {
                    continue;
                }
                let CapturedObservation { observation, frame } = captured;
                let current = inner
                    .capture_target
                    .lock()
                    .unwrap_or_else(|p| p.into_inner());
                let frame_target = match &frame {
                    CapturedFrameData::Pixels(pixels) => &pixels.target,
                    CapturedFrameData::Sealed(sealed) => &sealed.target,
                };
                if current.as_ref() != Some(&target)
                    || target_identity(&observation.target) != target_identity(&target)
                    || target_identity(frame_target) != target_identity(&target)
                {
                    continue;
                }
                let published = inner.handle.publish_capture(generation, frame);
                match published {
                    Ok(seq) => {
                        previous = Some((generation, target, observation.seq));
                        let mut observation = observation;
                        observation.seq = seq;
                        observation.target.observation_seq = seq;
                        *inner
                            .latest_observation
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner()) =
                            Some(observation.clone());
                        let mut history = inner
                            .recent_observations
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        history.insert(seq, observation);
                        if history.len() > 32 {
                            let minimum = seq.saturating_sub(32);
                            history.retain(|key, _| *key >= minimum);
                        }
                    }
                    Err(crate::frames::FrameError::InvalidFrame(msg))
                        if msg == crate::server::CAPTURE_SUSPENDED_MSG =>
                    {
                        continue;
                    }
                    Err(error) => {
                        inner.handle.clear_stale_target();
                        clear_target(&inner);
                        let session_id = inner.handle.active_session_id();
                        let _ = inner.handle.append_service_journal(
                            "error",
                            session_id.as_deref(),
                            json!({
                                "code": "frame_publish_failed",
                                "message": sanitize_message(&error.to_string()),
                            }),
                        );
                    }
                }
            }
            Err(error) => {
                if inner.cancel.is_cancelled() {
                    break;
                }
                if matches!(
                    error,
                    CaptureError::StaleTarget(_)
                        | CaptureError::WindowClosed { .. }
                        | CaptureError::UnknownMonitor(_)
                        | CaptureError::Context(_)
                        | CaptureError::Wayland(_)
                        | CaptureError::Io(_)
                ) {
                    inner.trigger_pause("target_invalidated", StopSource::Lock, Some(error.code()));
                    clear_target(&inner);
                }
                let session_id = inner.handle.active_session_id();
                let _ = inner.handle.append_service_journal(
                    "error",
                    session_id.as_deref(),
                    json!({
                        "code": error.code(),
                        "message": sanitize_message(&error.to_string()),
                    }),
                );
                if inner.cancel.wait_timeout(Duration::from_millis(50)) {
                    break;
                }
            }
        }
    }
}

/// Test/utility helper to validate a raw action value before sending it.
pub fn validate_service_action(value: &Value) -> Result<ActionProposal, String> {
    validate_action_value(value).map_err(|error| error.message)
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;

    use super::*;
    use crate::adapters::{AdapterConfig, AdapterRegistry};

    #[test]
    fn adapter_execution_fails_closed_when_observation_missing_with_resolver() {
        let dir = std::env::temp_dir().join(format!(
            "skynetd-service-stale-adapter-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        let marker = dir.join("ran");
        let script = dir.join("touch.sh");
        fs::write(
            &script,
            format!("#!/bin/sh\ntouch '{}'\n", marker.display()),
        )
        .expect("write script");
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).expect("chmod script");

        let cfg = AdapterConfig {
            allowed_executables: [script.display().to_string()].into_iter().collect(),
            ..AdapterConfig::default()
        };
        let executor = ServiceExecutor::spawn(
            None,
            Some(Arc::new(StaticTargetResolver::new(
                "HEADLESS-1",
                LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
            ))),
            Some(AdapterRegistry::new(cfg)),
            Arc::new(Mutex::new(HashMap::new())),
            CancellationToken::new(),
            Arc::new(AtomicBool::new(false)),
        )
        .expect("spawn service executor");

        let proposal = validate_action_value(&json!({
            "v": 1,
            "id": "rp-stale",
            "action": "run_program",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 99},
            "executable": script.display().to_string(),
            "argv": [],
            "shell": false,
            "effect": "unknown",
            "timeout_ms": 1000
        }))
        .expect("valid proposal");

        let outcome = executor.execute(&proposal, 1);
        assert!(!outcome.ok);
        assert_eq!(
            outcome.error.as_ref().map(|(code, _)| *code),
            Some(ErrorCode::StaleTarget)
        );
        assert!(!marker.exists(), "missing observation ran adapter");
        let _ = fs::remove_dir_all(&dir);
    }
}
