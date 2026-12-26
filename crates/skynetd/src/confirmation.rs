//! Minimal trusted confirmation surface broker.
//!
//! `skynetd` spawns the confirmation surface with a **preconnected** Unix
//! socket pair descriptor. No listening path or agent-visible socket exists.
//! The surface is bound to the spawned child's PID, the daemon UID, and a
//! one-time confirmation-session id. Every decision message is authenticated
//! with `SCM_CREDENTIALS` captured by the daemon (`SO_PASSCRED`), because
//! `SO_PEERCRED` on a pre-fork socket pair reports the original creator.
//!
//! Approval capabilities are daemon-issued, single-use, and bound to the
//! canonical action hash, target, observation sequence, expiry, and nonce.
//! There is intentionally no API for the agent to approve; attempts through
//! the agent transport are rejected.

use std::collections::HashMap;
use std::fmt;
use std::io::Write;
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::io::FdFlags;
use rustix::net::sockopt::set_socket_passcred;
use rustix::net::{RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, RecvMsg, recvmsg};
use serde_json::Value;
use skynet_protocol::{
    ActionProposal, ApprovalCapability, ApprovalChoice, ConfirmationCard, ErrorCode,
    SurfaceMessage, Target, WireError,
    canonical::{action_hash, sha256_hex},
    encode_frame, summarize_action,
};

use crate::session::{constant_time_eq, random_hex, unix_now_seconds};

/// Confirmation-session id prefix.
pub const CONFIRMATION_ID_PREFIX: &str = "conf_";
/// Default lifetime of a confirmation request and capability.
pub const DEFAULT_CONFIRMATION_TTL_SECONDS: u64 = 20;
/// Default wait for the surface Ready handshake and decisions.
pub const DEFAULT_SURFACE_TIMEOUT: Duration = Duration::from_secs(10);

/// Errors from the confirmation broker.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfirmationError {
    PendingExists,
    NoPending,
    Spawn(String),
    Io(String),
    Protocol(String),
    UnauthorizedPid { expected: u32, actual: Option<u32> },
    UnauthorizedUid { expected: u32, actual: Option<u32> },
    SessionIdMismatch,
    Timeout,
    Denied,
    ReplayedApproval,
    CapabilityInvalid(String),
    CapabilityExpired,
    ContentChanged,
    TargetChanged,
    ObservationChanged,
    AgentApprovalRejected,
    ChildrenExhausted,
}

impl ConfirmationError {
    pub const fn wire_code(&self) -> ErrorCode {
        match self {
            Self::Timeout | Self::Denied => ErrorCode::PolicyDenied,
            Self::ReplayedApproval => ErrorCode::ReplayedApproval,
            Self::CapabilityExpired
            | Self::ContentChanged
            | Self::TargetChanged
            | Self::ObservationChanged => ErrorCode::StaleTarget,
            Self::AgentApprovalRejected => ErrorCode::PolicyDenied,
            Self::PendingExists => ErrorCode::ConfirmationPending,
            Self::NoPending => ErrorCode::ConfirmationUnavailable,
            Self::UnauthorizedPid { .. }
            | Self::UnauthorizedUid { .. }
            | Self::SessionIdMismatch => ErrorCode::PolicyDenied,
            Self::CapabilityInvalid(_) => ErrorCode::PolicyDenied,
            Self::Spawn(_) | Self::Io(_) | Self::Protocol(_) | Self::ChildrenExhausted => {
                ErrorCode::ConfirmationUnavailable
            }
        }
    }
}

impl fmt::Display for ConfirmationError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::PendingExists => formatter.write_str("a confirmation is already pending"),
            Self::NoPending => formatter.write_str("no confirmation is pending"),
            Self::Spawn(message) => {
                write!(formatter, "failed to spawn confirmation surface: {message}")
            }
            Self::Io(message) => write!(formatter, "confirmation transport error: {message}"),
            Self::Protocol(message) => write!(formatter, "confirmation protocol error: {message}"),
            Self::UnauthorizedPid { expected, actual } => {
                write!(
                    formatter,
                    "confirmation surface pid mismatch: expected {expected}, got {actual:?}"
                )
            }
            Self::UnauthorizedUid { expected, actual } => {
                write!(
                    formatter,
                    "confirmation surface uid mismatch: expected {expected}, got {actual:?}"
                )
            }
            Self::SessionIdMismatch => formatter.write_str("confirmation session id mismatch"),
            Self::Timeout => formatter.write_str("confirmation timed out"),
            Self::Denied => formatter.write_str("confirmation denied"),
            Self::ReplayedApproval => formatter.write_str("approval capability replayed"),
            Self::CapabilityInvalid(message) => {
                write!(formatter, "invalid approval capability: {message}")
            }
            Self::CapabilityExpired => formatter.write_str("approval capability expired"),
            Self::ContentChanged => formatter.write_str("action content changed after approval"),
            Self::TargetChanged => formatter.write_str("target changed after approval"),
            Self::ObservationChanged => formatter.write_str("observation changed after approval"),
            Self::AgentApprovalRejected => {
                formatter.write_str("approval through the agent channel is rejected")
            }
            Self::ChildrenExhausted => {
                formatter.write_str("confirmation surface children exhausted")
            }
        }
    }
}

impl std::error::Error for ConfirmationError {}

/// Immutable parameters needed to spawn a confirmation surface outside locks.
#[derive(Debug, Clone)]
pub struct ConfirmationSpawnSpec {
    pub(crate) prompt_generation: Option<String>,
    launcher: SurfaceLauncher,
    proposal: ActionProposal,
    ttl_seconds: u64,
    timeout: Duration,
    expected_uid: u32,
}

/// Handshaked confirmation surface awaiting installation into [`ConfirmationBroker`].
pub struct PreparedConfirmation(ConfirmationSession);

impl PreparedConfirmation {
    /// Terminate and reap a prepared surface that will not be installed.
    pub fn cancel(mut self) {
        self.0.cancel();
    }
}

/// Spawn the trusted confirmation surface and complete the PID/session-id handshake.
pub fn spawn_confirmation(
    spec: &ConfirmationSpawnSpec,
) -> Result<PreparedConfirmation, ConfirmationError> {
    let proposal = &spec.proposal;
    let action_hash =
        action_hash(proposal).map_err(|error| ConfirmationError::Protocol(error.to_string()))?;
    let confirmation_id = format!(
        "{CONFIRMATION_ID_PREFIX}{}",
        random_hex(16).map_err(|error| ConfirmationError::Protocol(error.to_string()))?
    );
    let nonce = random_hex(32).map_err(|error| ConfirmationError::Protocol(error.to_string()))?;
    let ttl = spec.ttl_seconds.max(1);
    let deadline = ConfirmationDeadline {
        unix_seconds: unix_now_seconds().saturating_add(ttl),
        monotonic: Instant::now()
            .checked_add(Duration::from_secs(ttl))
            .ok_or_else(|| ConfirmationError::Protocol("confirmation TTL out of range".into()))?,
    };
    let mut summary = summarize_action(proposal);
    if let Some(generation) = &spec.prompt_generation {
        summary.push_str(&format!(", clean prompt {generation}"));
    }
    let (daemon_end, surface_end) =
        UnixStream::pair().map_err(|error| ConfirmationError::Io(error.to_string()))?;
    let mut child = spec
        .launcher
        .spawn(surface_end.into())
        .map_err(|error| ConfirmationError::Spawn(error.to_string()))?;
    let child_pid = child.id();
    let mut channel = match SurfaceChannel::new(daemon_end) {
        Ok(channel) => channel,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    };
    let card = ConfirmationCard {
        // The model's action id is not a fact to display to the approver.
        action_id: confirmation_id.clone(),
        action_hash: action_hash.clone(),
        target: proposal.target.clone(),
        observation_seq: proposal.target.observation_seq,
        expires_at: deadline.unix_seconds,
        summary: summary.clone(),
    };
    let open = SurfaceMessage::Open {
        confirmation_session_id: confirmation_id.clone(),
        card,
    };
    if let Err(error) = channel.send(&open) {
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    }
    let ready = match channel.read_message(spec.timeout, child_pid, spec.expected_uid) {
        Ok(message) => message,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    };
    match ready {
        SurfaceMessage::Ready {
            confirmation_session_id,
            pid,
        } => {
            if confirmation_session_id != confirmation_id {
                let _ = child.kill();
                let _ = child.wait();
                return Err(ConfirmationError::SessionIdMismatch);
            }
            if pid != child_pid {
                let _ = child.kill();
                let _ = child.wait();
                return Err(ConfirmationError::UnauthorizedPid {
                    expected: child_pid,
                    actual: Some(pid),
                });
            }
        }
        other => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(ConfirmationError::Protocol(format!(
                "expected confirmation.ready, got {other:?}"
            )));
        }
    }
    Ok(PreparedConfirmation(ConfirmationSession {
        confirmation_id,
        action_hash,
        target: proposal.target.clone(),
        observation_seq: proposal.target.observation_seq,
        deadline,
        nonce,
        summary,
        child,
        channel,
        resolved: false,
    }))
}

/// Description of how to spawn the trusted surface process. Tests supply the
/// independent test actor; production supplies the overlay binary.
#[derive(Debug, Clone)]
pub struct SurfaceLauncher {
    program: std::ffi::OsString,
    args: Vec<std::ffi::OsString>,
}

impl SurfaceLauncher {
    pub fn new(program: impl Into<std::ffi::OsString>) -> Self {
        Self {
            program: program.into(),
            args: Vec::new(),
        }
    }

    pub fn arg(mut self, arg: impl Into<std::ffi::OsString>) -> Self {
        self.args.push(arg.into());
        self
    }

    pub fn args<I, S>(mut self, args: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<std::ffi::OsString>,
    {
        for arg in args {
            self.args.push(arg.into());
        }
        self
    }

    /// Production launcher: the overlay binary in confirmation-surface mode.
    pub fn overlay_default() -> Self {
        let program = std::env::var_os("SKYNET_CONFIRMATION_SURFACE")
            .unwrap_or_else(|| std::ffi::OsString::from("skynet-overlay"));
        Self::new(program).args(["--confirm-fd", "3"])
    }

    fn spawn(&self, surface_fd: OwnedFd) -> std::io::Result<Child> {
        let raw = surface_fd.as_raw_fd();
        let mut command = Command::new(&self.program);
        command.args(&self.args);
        // Keep GTK4 confirmation surfaces off GL/Vulkan drivers blocked by @system-service.
        command.env("GSK_RENDERER", "cairo");
        command.stdin(Stdio::null());
        command.stdout(Stdio::null());
        command.stderr(Stdio::null());
        // SAFETY: the closure only performs async-signal-safe descriptor
        // operations between fork and exec.
        unsafe {
            command.pre_exec(move || {
                if raw != 3 {
                    let source = BorrowedFd::borrow_raw(raw);
                    let mut target = OwnedFd::from_raw_fd(3);
                    rustix::io::dup2(source, &mut target).map_err(std::io::Error::from)?;
                    std::mem::forget(target);
                }
                let target = BorrowedFd::borrow_raw(3);
                rustix::io::fcntl_setfd(target, FdFlags::empty()).map_err(std::io::Error::from)?;
                Ok(())
            });
        }
        command.spawn()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct ConfirmationDeadline {
    unix_seconds: u64,
    monotonic: Instant,
}

impl ConfirmationDeadline {
    fn remaining(self, now: u64) -> Duration {
        self.monotonic
            .saturating_duration_since(Instant::now())
            .min(Duration::from_secs(self.unix_seconds.saturating_sub(now)))
    }

    pub(crate) fn expired(self, now: u64) -> bool {
        self.remaining(now).is_zero()
    }
}

/// View of the active confirmation request returned to the server/agent.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfirmationView {
    pub confirmation_id: String,
    pub action_hash: String,
    pub target: Target,
    pub observation_seq: u64,
    pub expires_at: u64,
    pub(crate) deadline: ConfirmationDeadline,
    pub nonce: String,
    pub summary: String,
    pub surface_pid: u32,
}

/// Outcome of waiting for the user's decision.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfirmationOutcome {
    Approved(ApprovalCapability),
    Denied,
    TimedOut,
}

/// Authenticated surface channel receiving messages with `SCM_CREDENTIALS`.
struct SurfaceChannel {
    stream: UnixStream,
    buffer: Vec<u8>,
}

impl SurfaceChannel {
    fn new(stream: UnixStream) -> Result<Self, ConfirmationError> {
        set_socket_passcred(&stream, true)
            .map_err(|error| ConfirmationError::Io(error.to_string()))?;
        Ok(Self {
            stream,
            buffer: Vec::new(),
        })
    }

    fn send(&mut self, message: &SurfaceMessage) -> Result<(), ConfirmationError> {
        let encoded =
            encode_frame(message).map_err(|error| ConfirmationError::Protocol(error.message))?;
        self.stream
            .write_all(encoded.as_bytes())
            .and_then(|()| self.stream.write_all(b"\n"))
            .and_then(|()| self.stream.flush())
            .map_err(|error| ConfirmationError::Io(error.to_string()))
    }

    fn read_message(
        &mut self,
        timeout: Duration,
        expected_pid: u32,
        expected_uid: u32,
    ) -> Result<SurfaceMessage, ConfirmationError> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(message) = self.take_buffered()? {
                return Ok(message);
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(ConfirmationError::Timeout);
            }
            let timespec = Timespec {
                tv_sec: remaining.as_secs() as i64,
                tv_nsec: remaining.subsec_nanos() as i64,
            };
            let mut poll_fds = [PollFd::new(
                &self.stream,
                PollFlags::IN | PollFlags::HUP | PollFlags::ERR,
            )];
            let ready = poll(&mut poll_fds, Some(&timespec))
                .map_err(|error| ConfirmationError::Io(error.to_string()))?;
            if ready == 0 {
                return Err(ConfirmationError::Timeout);
            }
            let mut data = [0_u8; 8192];
            let mut control_space = [std::mem::MaybeUninit::<u8>::uninit();
                rustix::cmsg_space!(ScmRights(0), ScmCredentials(1))];
            let mut control = RecvAncillaryBuffer::new(&mut control_space);
            let mut iov = [std::io::IoSliceMut::new(&mut data)];
            let received: RecvMsg = recvmsg(
                self.stream.as_fd(),
                &mut iov,
                &mut control,
                RecvFlags::CMSG_CLOEXEC | RecvFlags::DONTWAIT,
            )
            .map_err(|error| {
                if error == rustix::io::Errno::AGAIN || error == rustix::io::Errno::WOULDBLOCK {
                    ConfirmationError::Timeout
                } else {
                    ConfirmationError::Io(error.to_string())
                }
            })?;
            // Linux may attach zero-valued credentials to a zero-byte EOF.
            if received.bytes == 0 {
                return Err(ConfirmationError::Protocol(
                    "confirmation surface closed the preconnected descriptor".to_owned(),
                ));
            }
            if received.flags.contains(rustix::net::ReturnFlags::CTRUNC) {
                return Err(ConfirmationError::Protocol(
                    "ancillary credentials were truncated".to_owned(),
                ));
            }
            let mut credentials: Option<(u32, u32)> = None;
            let mut unexpected_fds = 0_usize;
            for message in control.drain() {
                match message {
                    RecvAncillaryMessage::ScmCredentials(cred) => {
                        credentials =
                            Some((cred.pid.as_raw_nonzero().get() as u32, cred.uid.as_raw()));
                    }
                    RecvAncillaryMessage::ScmRights(fds) => {
                        unexpected_fds += fds.count();
                    }
                    _ => {}
                }
            }
            if unexpected_fds > 0 {
                return Err(ConfirmationError::Protocol(
                    "confirmation surface sent unexpected descriptors".to_owned(),
                ));
            }
            let Some((pid, uid)) = credentials else {
                return Err(ConfirmationError::Protocol(
                    "confirmation message lacked sender credentials".to_owned(),
                ));
            };
            if pid != expected_pid {
                return Err(ConfirmationError::UnauthorizedPid {
                    expected: expected_pid,
                    actual: Some(pid),
                });
            }
            if uid != expected_uid {
                return Err(ConfirmationError::UnauthorizedUid {
                    expected: expected_uid,
                    actual: Some(uid),
                });
            }
            self.buffer.extend_from_slice(&data[..received.bytes]);
        }
    }

    fn take_buffered(&mut self) -> Result<Option<SurfaceMessage>, ConfirmationError> {
        let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') else {
            if self.buffer.len() > skynet_protocol::MAX_FRAME_BYTES {
                return Err(ConfirmationError::Protocol(
                    "confirmation frame exceeded maximum size".to_owned(),
                ));
            }
            return Ok(None);
        };
        let line = self.buffer.drain(..=position).collect::<Vec<_>>();
        let text = std::str::from_utf8(&line[..line.len() - 1])
            .map_err(|error| ConfirmationError::Protocol(error.to_string()))?;
        let value: Value = skynet_protocol::wire::parse_json_bounded(text)
            .map_err(|error| ConfirmationError::Protocol(error.message))?;
        let message: SurfaceMessage = serde_json::from_value(value)
            .map_err(|error| ConfirmationError::Protocol(error.to_string()))?;
        message
            .validate()
            .map_err(|error| ConfirmationError::Protocol(error.message))?;
        Ok(Some(message))
    }
}

struct ConfirmationSession {
    confirmation_id: String,
    action_hash: String,
    target: Target,
    observation_seq: u64,
    deadline: ConfirmationDeadline,
    nonce: String,
    summary: String,
    child: Child,
    channel: SurfaceChannel,
    resolved: bool,
}

impl ConfirmationSession {
    fn view(&self) -> ConfirmationView {
        ConfirmationView {
            confirmation_id: self.confirmation_id.clone(),
            action_hash: self.action_hash.clone(),
            target: self.target.clone(),
            observation_seq: self.observation_seq,
            expires_at: self.deadline.unix_seconds,
            deadline: self.deadline,
            nonce: self.nonce.clone(),
            summary: self.summary.clone(),
            surface_pid: self.child.id(),
        }
    }

    fn cancel(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }

    fn reap(&mut self) {
        match self.child.try_wait() {
            Ok(Some(_)) => {}
            Ok(None) => {
                let _ = self.child.kill();
                let _ = self.child.wait();
            }
            Err(_) => {
                let _ = self.child.kill();
                let _ = self.child.wait();
            }
        }
    }
}

impl Drop for ConfirmationSession {
    fn drop(&mut self) {
        self.reap();
    }
}

/// Daemon-owned confirmation broker. Only one confirmation may be pending at
/// a time; while pending, agent injection is suspended.
pub struct ConfirmationBroker {
    launcher: SurfaceLauncher,
    expected_uid: u32,
    timeout: Duration,
    pending: Option<ConfirmationSession>,
    issued: HashMap<String, (ApprovalCapability, ConfirmationDeadline)>,
    consumed: HashMap<String, ConfirmationDeadline>,
}

impl fmt::Debug for ConfirmationBroker {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ConfirmationBroker")
            .field("launcher", &self.launcher)
            .field("expected_uid", &self.expected_uid)
            .field("timeout", &self.timeout)
            .field(
                "pending",
                &self.pending.as_ref().map(ConfirmationSession::view),
            )
            .field("issued_count", &self.issued.len())
            .field("consumed_count", &self.consumed.len())
            .finish()
    }
}

impl ConfirmationBroker {
    pub fn new(launcher: SurfaceLauncher, expected_uid: u32, timeout: Duration) -> Self {
        Self {
            launcher,
            expected_uid,
            timeout,
            pending: None,
            issued: HashMap::new(),
            consumed: HashMap::new(),
        }
    }

    pub fn pending_view(&self) -> Option<ConfirmationView> {
        self.pending.as_ref().map(ConfirmationSession::view)
    }

    /// Pending confirmation suspends all agent-requested injection.
    pub fn injection_suspended(&self) -> bool {
        self.pending.is_some()
    }

    /// Build a spawn specification so callers can fork/exec and wait for `Ready`
    /// without holding the daemon state mutex.
    pub fn spawn_spec(
        &self,
        proposal: &ActionProposal,
        ttl_seconds: u64,
    ) -> Result<ConfirmationSpawnSpec, ConfirmationError> {
        if self.pending.is_some() {
            return Err(ConfirmationError::PendingExists);
        }
        Ok(ConfirmationSpawnSpec {
            prompt_generation: None,
            launcher: self.launcher.clone(),
            proposal: proposal.clone(),
            ttl_seconds,
            timeout: self.timeout,
            expected_uid: self.expected_uid,
        })
    }

    /// Install a surface session prepared outside the daemon lock.
    pub fn install_prepared(
        &mut self,
        prepared: PreparedConfirmation,
    ) -> Result<ConfirmationView, ConfirmationError> {
        if self.pending.is_some() {
            prepared.cancel();
            return Err(ConfirmationError::PendingExists);
        }
        let view = prepared.0.view();
        self.pending = Some(prepared.0);
        Ok(view)
    }

    /// Start a confirmation session for a proposal. This spawns the trusted
    /// surface with a preconnected descriptor and completes the PID/session-id
    /// handshake.
    pub fn request(
        &mut self,
        proposal: &ActionProposal,
        ttl_seconds: u64,
    ) -> Result<ConfirmationView, ConfirmationError> {
        let spec = self.spawn_spec(proposal, ttl_seconds)?;
        let prepared = spawn_confirmation(&spec)?;
        self.install_prepared(prepared)
    }

    /// Cancel a pending confirmation (for example when the session ends or
    /// the connection is revoked).
    pub fn cancel_pending(&mut self) {
        if let Some(mut pending) = self.pending.take() {
            pending.cancel();
        }
    }

    /// Wait up to `wait` for a surface decision. Returns `Ok(None)` while the
    /// confirmation is still pending and unexpired, or `Some(TimedOut)` once
    /// the expiry has elapsed (clearing the pending state). On denial or
    /// approval the pending confirmation is cleared and the surface process is
    /// reaped.
    pub fn poll_decision(
        &mut self,
        wait: Option<Duration>,
    ) -> Result<Option<ConfirmationOutcome>, ConfirmationError> {
        let wait = wait.unwrap_or(self.timeout);
        let now = unix_now_seconds();
        let (expected_pid, deadline) = {
            let pending = self.pending.as_ref().ok_or(ConfirmationError::NoPending)?;
            (pending.child.id(), pending.deadline)
        };
        let remaining_capability = deadline.remaining(now);
        if remaining_capability.is_zero() {
            if let Some(mut pending) = self.pending.take() {
                pending.cancel();
            }
            return Ok(Some(ConfirmationOutcome::TimedOut));
        }
        let bounded_timeout = wait.min(remaining_capability);
        let result = {
            let pending = self.pending.as_mut().ok_or(ConfirmationError::NoPending)?;
            if pending.resolved {
                return Err(ConfirmationError::ReplayedApproval);
            }
            pending
                .channel
                .read_message(bounded_timeout, expected_pid, self.expected_uid)
        };
        match result {
            Ok(SurfaceMessage::Decision {
                confirmation_session_id,
                decision,
            }) => {
                let Some(mut pending) = self.pending.take() else {
                    return Err(ConfirmationError::NoPending);
                };
                if confirmation_session_id != pending.confirmation_id {
                    pending.cancel();
                    return Err(ConfirmationError::SessionIdMismatch);
                }
                if deadline.expired(unix_now_seconds()) {
                    pending.cancel();
                    return Ok(Some(ConfirmationOutcome::TimedOut));
                }
                pending.resolved = true;
                pending.reap();
                match decision {
                    ApprovalChoice::Deny => Ok(Some(ConfirmationOutcome::Denied)),
                    ApprovalChoice::Approve => {
                        let capability = ApprovalCapability {
                            action_hash: pending.action_hash.clone(),
                            target: pending.target.clone(),
                            observation_seq: pending.observation_seq,
                            expires_at: deadline.unix_seconds,
                            nonce: pending.nonce.clone(),
                        };
                        let now = unix_now_seconds();
                        self.issued.retain(|_, (_, expiry)| !expiry.expired(now));
                        self.consumed.retain(|_, expiry| !expiry.expired(now));
                        self.issued
                            .insert(capability.nonce.clone(), (capability.clone(), deadline));
                        Ok(Some(ConfirmationOutcome::Approved(capability)))
                    }
                }
            }
            Ok(other) => {
                if let Some(mut pending) = self.pending.take() {
                    pending.cancel();
                }
                Err(ConfirmationError::Protocol(format!(
                    "expected confirmation.decision, got {other:?}"
                )))
            }
            Err(ConfirmationError::Timeout) => {
                if deadline.expired(unix_now_seconds()) {
                    if let Some(mut pending) = self.pending.take() {
                        pending.cancel();
                    }
                    Ok(Some(ConfirmationOutcome::TimedOut))
                } else {
                    Ok(None)
                }
            }
            Err(error) => {
                let expired = matches!(
                    error,
                    ConfirmationError::Protocol(_) | ConfirmationError::Io(_)
                ) && deadline.expired(unix_now_seconds());
                if let Some(mut pending) = self.pending.take() {
                    pending.cancel();
                }
                if expired {
                    Ok(Some(ConfirmationOutcome::TimedOut))
                } else {
                    Err(error)
                }
            }
        }
    }

    /// Redeem a capability against the exact proposal, observation, and time.
    /// Replayed capabilities, forged nonces, changed actions/targets, and
    /// expired capabilities are all rejected.
    pub fn redeem(
        &mut self,
        capability: &ApprovalCapability,
        proposal: &ActionProposal,
        observation_seq: u64,
        now: u64,
    ) -> Result<(), ConfirmationError> {
        if self.consumed.contains_key(&capability.nonce) {
            return Err(ConfirmationError::ReplayedApproval);
        }
        let Some((issued, deadline)) = self.issued.remove(&capability.nonce) else {
            return Err(ConfirmationError::CapabilityInvalid(
                "capability was not issued by this daemon".to_owned(),
            ));
        };
        // A failed binding or expiry check also spends the capability.
        self.consumed.insert(issued.nonce.clone(), deadline);
        if !constant_time_eq(issued.nonce.as_bytes(), capability.nonce.as_bytes()) {
            return Err(ConfirmationError::CapabilityInvalid(
                "capability nonce mismatch".to_owned(),
            ));
        }
        if deadline.expired(now) || capability.expires_at != issued.expires_at {
            return Err(ConfirmationError::CapabilityExpired);
        }
        let expected_hash = action_hash(proposal)
            .map_err(|error| ConfirmationError::CapabilityInvalid(error.to_string()))?;
        if capability.action_hash != expected_hash || issued.action_hash != expected_hash {
            return Err(ConfirmationError::ContentChanged);
        }
        if capability.target != proposal.target || issued.target != proposal.target {
            return Err(ConfirmationError::TargetChanged);
        }
        if capability.observation_seq != observation_seq
            || issued.observation_seq != observation_seq
            || proposal.target.observation_seq != observation_seq
        {
            return Err(ConfirmationError::ObservationChanged);
        }
        Ok(())
    }

    /// Permanently consume/invalidate an issued capability (for example when
    /// the observation or target changed before execution).
    pub fn invalidate(&mut self, capability: &ApprovalCapability) {
        if let Some((_, deadline)) = self.issued.remove(&capability.nonce) {
            self.consumed.insert(capability.nonce.clone(), deadline);
        }
    }

    /// There is no agent approval channel. Any attempt is rejected.
    pub fn redeem_from_agent(&mut self) -> Result<(), ConfirmationError> {
        Err(ConfirmationError::AgentApprovalRejected)
    }

    /// Verify a wire-level approval attempt is rejected before policy runs.
    pub fn reject_agent_approval_value(&self, value: &Value) -> Result<(), ConfirmationError> {
        let _ = value;
        Err(ConfirmationError::AgentApprovalRejected)
    }

    pub fn issued_count(&self) -> usize {
        self.issued.len()
    }

    pub fn consumed_count(&self) -> usize {
        self.consumed.len()
    }
}

/// Validate SHA-256 hex helper used by approval nonce binding tests.
pub fn nonce_is_digest(nonce: &str) -> bool {
    nonce.len() == 64
        && nonce
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
}

/// Build the error payload used when a wire approval attempt is rejected.
pub fn agent_approval_wire_error() -> WireError {
    WireError::new(
        ErrorCode::PolicyDenied,
        "approval through the agent channel is rejected",
    )
}

/// Hash a nonce for logging-safe diagnostics; raw nonces are never logged.
pub fn nonce_digest(nonce: &str) -> String {
    sha256_hex(nonce.as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn confirmation_deadline_expires_even_if_wall_clock_moves_back() {
        let deadline = ConfirmationDeadline {
            unix_seconds: 1_000,
            monotonic: Instant::now(),
        };
        assert!(deadline.expired(900));
        let deadline = ConfirmationDeadline {
            monotonic: Instant::now() + Duration::from_secs(5),
            ..deadline
        };
        assert!(!deadline.expired(999));
        assert!(deadline.expired(1_000));
    }
}
