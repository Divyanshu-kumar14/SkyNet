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
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use rustix::io::{IoSlice, IoSliceMut};
use rustix::net::sockopt::socket_peercred;
use rustix::net::{
    RecvAncillaryBuffer, RecvAncillaryMessage, SendAncillaryBuffer, SendAncillaryMessage,
    SendFlags, recvmsg, sendmsg,
};
use serde::Serialize;
use serde_json::{Value, json};
use skynet_protocol::{
    ActionProposal, ErrorCode, Event, MAX_FDS_PER_FRAME, MAX_FRAME_BYTES, Op, PolicyConfig,
    Request, Response, SessionBudget, SessionMode, ValidatedPayload, WireError, encode_frame,
    parse_json_bounded,
};

use crate::confirmation::{
    ConfirmationBroker, ConfirmationError, ConfirmationOutcome, ConfirmationView,
    DEFAULT_CONFIRMATION_TTL_SECONDS, DEFAULT_SURFACE_TIMEOUT, SurfaceLauncher,
};
use crate::frames::{
    BgraFrame, Frame, FrameError, FrameLease as DaemonFrameLease, FrameRegistry, LeaseId,
};
use crate::policy::{
    DaemonPolicy, allow_reason_name, ask_reason_name, confirm_reason_name, deny_error_code,
    deny_reason_name,
};
use crate::session::{EndedSession, SessionError, SessionManager, SessionState, unix_now_seconds};

/// Default daemon directory name under `$XDG_RUNTIME_DIR`.
pub const DAEMON_DIR_NAME: &str = "skynet";
/// Default daemon socket file name.
pub const DAEMON_SOCKET_NAME: &str = "daemon.sock";

/// Server configuration supplied by the daemon entry point or tests.
#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub mode: SessionMode,
    pub budget: SessionBudget,
    pub policy: PolicyConfig,
    /// Expected peer UID. `None` means the daemon process's own effective UID.
    pub allowed_uid: Option<u32>,
    pub surface_launcher: SurfaceLauncher,
    pub surface_timeout: Duration,
    pub confirmation_ttl_seconds: u64,
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            mode: SessionMode::Balanced,
            budget: SessionBudget::default(),
            policy: PolicyConfig::default(),
            allowed_uid: None,
            surface_launcher: SurfaceLauncher::overlay_default(),
            surface_timeout: DEFAULT_SURFACE_TIMEOUT,
            confirmation_ttl_seconds: DEFAULT_CONFIRMATION_TTL_SECONDS,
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
            let read_length = remaining.min(8192);
            let mut data = [0_u8; 8192];
            let mut control_space = [std::mem::MaybeUninit::<u8>::uninit();
                rustix::cmsg_space!(ScmRights(MAX_FDS_PER_FRAME))];
            let mut control = RecvAncillaryBuffer::new(&mut control_space);
            let mut iov = [IoSliceMut::new(&mut data[..read_length])];
            let received = match recvmsg(
                stream.as_fd(),
                &mut iov,
                &mut control,
                rustix::net::RecvFlags::CMSG_CLOEXEC,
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

struct PendingAction {
    view: ConfirmationView,
    proposal: ActionProposal,
    connection_id: u64,
}

#[derive(Default)]
struct UserGrants {
    start: bool,
    end: Option<String>,
    rebind: Option<String>,
}

struct ConnectionRecord {
    lease: String,
    notify: UnixStream,
}

struct ServerState {
    sessions: SessionManager,
    policy: DaemonPolicy,
    frames: FrameRegistry,
    pending_frames: VecDeque<DaemonFrameLease>,
    observation: Option<skynet_protocol::ObservationState>,
    confirmation: ConfirmationBroker,
    confirmation_ttl_seconds: u64,
    grants: UserGrants,
    connections: HashMap<u64, ConnectionRecord>,
    outstanding_leases: HashMap<u64, Vec<(u64, LeaseId)>>,
    pending_action: Option<PendingAction>,
    last_resolution: Option<ConfirmationResolution>,
}

type RequestResult = Result<(Value, Option<OwnedFd>), (ErrorCode, String)>;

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

impl ServerState {
    fn new(config: &ServerConfig, allowed_uid: u32) -> Result<Self, ServerError> {
        let sessions = SessionManager::new(config.mode, config.budget.clone())
            .map_err(ServerError::Session)?;
        Ok(Self {
            sessions,
            policy: DaemonPolicy::new(config.policy.clone()),
            frames: FrameRegistry::new(),
            pending_frames: VecDeque::new(),
            observation: None,
            confirmation: ConfirmationBroker::new(
                config.surface_launcher.clone(),
                allowed_uid,
                config.surface_timeout,
            ),
            confirmation_ttl_seconds: config.confirmation_ttl_seconds,
            grants: UserGrants::default(),
            connections: HashMap::new(),
            outstanding_leases: HashMap::new(),
            pending_action: None,
            last_resolution: None,
        })
    }

    fn publish_frame(&mut self, frame: BgraFrame) -> Result<u64, FrameError> {
        let target = frame.target.clone();
        let lease = self.frames.publish(frame)?;
        let seq = lease.seq();
        while let Some(old) = self.pending_frames.pop_back() {
            let _ = self.frames.release(old.seq(), old.lease());
        }
        self.observation = Some(skynet_protocol::ObservationState::new(target));
        self.pending_frames.push_back(lease);
        Ok(seq)
    }

    fn release_connection_leases(&mut self, connection_id: u64) {
        if let Some(leases) = self.outstanding_leases.remove(&connection_id) {
            for (seq, lease) in leases {
                let _ = self.frames.release(seq, lease);
            }
        }
    }

    fn cancel_pending_confirmation(&mut self, reason: &str) {
        if self.confirmation.injection_suspended() {
            self.confirmation.cancel_pending();
        }
        if let Some(pending) = self.pending_action.take() {
            self.last_resolution = Some(ConfirmationResolution {
                confirmation_id: pending.view.confirmation_id,
                approved: false,
                executed: false,
                error: Some(reason.to_owned()),
            });
        }
    }

    fn cleanup_connection(&mut self, connection_id: u64) {
        self.release_connection_leases(connection_id);
        if self
            .pending_action
            .as_ref()
            .is_some_and(|pending| pending.connection_id == connection_id)
        {
            self.cancel_pending_confirmation("connection_closed");
        }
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
    }

    fn revoke_connection(&mut self, connection_id: u64, reason: &str) {
        self.release_connection_leases(connection_id);
        if self
            .pending_action
            .as_ref()
            .is_some_and(|pending| pending.connection_id == connection_id)
        {
            self.cancel_pending_confirmation(reason);
        }
        if let Some(record) = self.connections.remove(&connection_id) {
            let _ = record.notify.shutdown(Shutdown::Both);
        }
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

    fn pump_confirmation(
        &mut self,
        wait: Duration,
    ) -> Result<Option<ConfirmationOutcome>, ConfirmationError> {
        if !self.confirmation.injection_suspended() {
            return Ok(None);
        }
        let outcome = match self.confirmation.poll_decision(Some(wait)) {
            Ok(Some(outcome)) => outcome,
            Ok(None) => return Ok(None),
            Err(error) => {
                if let Some(pending) = self.pending_action.take() {
                    self.last_resolution = Some(ConfirmationResolution {
                        confirmation_id: pending.view.confirmation_id,
                        approved: false,
                        executed: false,
                        error: Some(error.to_string()),
                    });
                }
                return Err(error);
            }
        };
        let Some(pending) = self.pending_action.take() else {
            return Ok(Some(outcome));
        };
        match &outcome {
            ConfirmationOutcome::Approved(capability) => {
                let observation_fresh = self
                    .observation
                    .as_ref()
                    .is_some_and(|observation| observation.is_fresh_for(&pending.proposal.target));
                if !observation_fresh {
                    self.confirmation.invalidate(capability);
                    self.last_resolution = Some(ConfirmationResolution {
                        confirmation_id: pending.view.confirmation_id,
                        approved: true,
                        executed: false,
                        error: Some("target_or_observation_changed".to_owned()),
                    });
                    return Ok(Some(outcome));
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
                        let (executed, error) = match recorded {
                            Ok(Some(())) => (true, None),
                            Ok(None) => (false, Some("session_not_active".to_owned())),
                            Err(error) => (false, Some(error.to_string())),
                        };
                        self.last_resolution = Some(ConfirmationResolution {
                            confirmation_id: pending.view.confirmation_id,
                            approved: true,
                            executed,
                            error,
                        });
                    }
                    Err(error) => {
                        self.last_resolution = Some(ConfirmationResolution {
                            confirmation_id: pending.view.confirmation_id,
                            approved: true,
                            executed: false,
                            error: Some(error.to_string()),
                        });
                    }
                }
            }
            ConfirmationOutcome::Denied => {
                self.last_resolution = Some(ConfirmationResolution {
                    confirmation_id: pending.view.confirmation_id,
                    approved: false,
                    executed: false,
                    error: Some("denied".to_owned()),
                });
            }
            ConfirmationOutcome::TimedOut => {
                self.last_resolution = Some(ConfirmationResolution {
                    confirmation_id: pending.view.confirmation_id,
                    approved: false,
                    executed: false,
                    error: Some("timeout".to_owned()),
                });
            }
        }
        Ok(Some(outcome))
    }

    fn handle_request(
        &mut self,
        connection_id: u64,
        request: &Request,
        validated: ValidatedPayload,
        notify_stream: Option<UnixStream>,
    ) -> RequestResult {
        let op_decision = self.policy.engine().evaluate_op(request.op);
        if !op_decision.is_allow() {
            return fail(ErrorCode::PolicyDenied, "op_not_allowed");
        }
        match (request.op, validated) {
            (Op::SessionStart, ValidatedPayload::Empty) => {
                let authorized = self.grants.start;
                self.grants.start = false;
                let started = match self.sessions.start(connection_id, authorized) {
                    Ok(started) => started,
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
                Ok((
                    json!({
                        "session_handle": started.handle,
                        "handle": started.handle,
                        "recovery_token": started.recovery_token,
                        "connection_lease": started.connection_lease.id,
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
                let grant = self.grants.rebind.take();
                let authorized = grant.as_deref() == Some(handle_id.as_str());
                let rebound = match self.sessions.rebind(
                    connection_id,
                    &handle_id,
                    &recovery_token,
                    authorized,
                ) {
                    Ok(rebound) => rebound,
                    Err(error) => {
                        let (code, message) = session_error(error);
                        return fail(code, message);
                    }
                };
                self.revoke_connection(rebound.revoked_connection_id, "connection_revoked");
                if let Some(stream) = notify_stream {
                    self.connections.insert(
                        connection_id,
                        ConnectionRecord {
                            lease: rebound.connection_lease.id.clone(),
                            notify: stream,
                        },
                    );
                }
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
                if active.connection_id() != connection_id {
                    return fail(
                        ErrorCode::SessionInvalid,
                        "connection does not hold the active session lease",
                    );
                }
                let grant = self.grants.end.take();
                let authorized = grant.as_deref() == Some(target_id.as_str());
                let ended: EndedSession =
                    match self.sessions.end(connection_id, &target_id, authorized) {
                        Ok(ended) => ended,
                        Err(error) => {
                            let (code, message) = session_error(error);
                            return fail(code, message);
                        }
                    };
                self.cancel_pending_confirmation("session_ended");
                self.release_connection_leases(connection_id);
                self.connections.remove(&connection_id);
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
                Ok((
                    json!({
                        "active": Value::Null,
                        "monitors": [],
                        "clients": [],
                        "observation": observation,
                        "source": "daemon",
                    }),
                    None,
                ))
            }
            (Op::ActionPropose, ValidatedPayload::ActionPropose { action }) => {
                let action = *action;
                let Some(handle) = request.session_handle.as_deref() else {
                    return fail(
                        ErrorCode::SchemaInvalid,
                        "action.propose requires a session_handle",
                    );
                };
                if let Err((code, message)) = self.verify_connection(connection_id, Some(handle)) {
                    return fail(code, message);
                }
                if self.confirmation.injection_suspended() {
                    return fail(
                        ErrorCode::InjectionSuspended,
                        "pending confirmation suspends all agent-requested injection",
                    );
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
                let decision =
                    self.policy
                        .evaluate_for_session(&action, mode, snapshot, observation.as_ref());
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
                        Ok((
                            json!({
                                "decision": "allow",
                                "reason": allow_reason_name(&reason),
                                "action_id": action.id,
                                "executed": true,
                            }),
                            None,
                        ))
                    }
                    skynet_protocol::PolicyDecision::Deny { reason } => {
                        fail(deny_error_code(&reason), deny_reason_name(&reason))
                    }
                    skynet_protocol::PolicyDecision::Confirm { reason } => {
                        let view = match self
                            .confirmation
                            .request(&action, self.confirmation_ttl_seconds)
                        {
                            Ok(view) => view,
                            Err(error) => return fail(error.wire_code(), error.to_string()),
                        };
                        self.pending_action = Some(PendingAction {
                            view: view.clone(),
                            proposal: action,
                            connection_id,
                        });
                        self.last_resolution = None;
                        Ok((
                            json!({
                                "decision": "confirm",
                                "reason": confirm_reason_name(&reason),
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
                let Some(index) = self.pending_frames.iter().rposition(|lease| {
                    fresh_after_seq.is_none_or(|minimum| lease.seq() > minimum)
                        && max_width.is_none_or(|width| lease.frame().width <= width)
                }) else {
                    return fail(ErrorCode::NoFreshFrame, "no fresh frame available");
                };
                let lease = self
                    .pending_frames
                    .remove(index)
                    .expect("selected pending frame exists");
                let frame = lease.into_frame();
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

/// Shared daemon handle used by connections and test/daemon orchestration.
#[derive(Clone)]
pub struct DaemonHandle {
    state: Arc<Mutex<ServerState>>,
    allowed_uid: u32,
    next_connection_id: Arc<AtomicU64>,
}

impl DaemonHandle {
    fn new(state: ServerState, allowed_uid: u32) -> Self {
        Self {
            state: Arc::new(Mutex::new(state)),
            allowed_uid,
            next_connection_id: Arc::new(AtomicU64::new(1)),
        }
    }

    pub fn allowed_uid(&self) -> u32 {
        self.allowed_uid
    }

    /// Explicit user authorization for a one-time session start.
    pub fn authorize_session_start(&self) {
        let mut state = self.state.lock().expect("server state lock");
        state.grants.start = true;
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
        state.observation = Some(skynet_protocol::ObservationState::new(target));
    }

    /// Register a routine adapter in the daemon trust registry.
    pub fn trust_routine_adapter(&self, name: impl Into<String>, effect: skynet_protocol::Effect) {
        let mut state = self.state.lock().expect("server state lock");
        state.policy.trust_routine_adapter(name, effect);
    }

    /// Wait up to `wait` for a pending confirmation decision.
    pub fn poll_confirmation(
        &self,
        wait: Duration,
    ) -> Result<Option<ConfirmationOutcome>, ConfirmationError> {
        let mut state = self.state.lock().expect("server state lock");
        state.pump_confirmation(wait)
    }

    pub fn injection_suspended(&self) -> bool {
        let state = self.state.lock().expect("server state lock");
        state.confirmation.injection_suspended()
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

    fn process_request(
        &self,
        connection_id: u64,
        request: &Request,
        validated: ValidatedPayload,
        notify_stream: Option<UnixStream>,
    ) -> RequestResult {
        let mut state = self.state.lock().expect("server state lock");
        if state.confirmation.injection_suspended() {
            let _ = state.pump_confirmation(Duration::from_millis(1));
        }
        state.handle_request(connection_id, request, validated, notify_stream)
    }

    fn cleanup_connection(&self, connection_id: u64) {
        let mut state = self.state.lock().expect("server state lock");
        state.cleanup_connection(connection_id);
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
        let state = ServerState::new(&config, allowed_uid)?;
        let handle = DaemonHandle::new(state, allowed_uid);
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
    let notify = stream.try_clone().ok();
    let mut reader = FrameReader::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    loop {
        let frame = match reader.read(&stream) {
            Ok(Some(frame)) => frame,
            Ok(None) | Err(FrameReadError::Eof) => break,
            Err(FrameReadError::Io(_)) => break,
            Err(FrameReadError::Protocol(error)) => {
                let response = Response::error("invalid", error.code, error.message);
                let _ = write_frame(&stream, &response, None);
                break;
            }
        };
        if !frame.fds.is_empty() {
            drop(frame.fds);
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
                let id = id.unwrap_or_else(|| "invalid".to_owned());
                let response = Response::error(id, error.code, error.message);
                if write_frame(&stream, &response, None).is_err() || error.fatal {
                    break;
                }
                continue;
            }
        };
        if !seen_ids.insert(request.id.clone()) {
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
        let validated = match request.validate_payload() {
            Ok(validated) => validated,
            Err(error) => {
                let response = Response::error(request.id.clone(), error.code, error.message);
                if write_frame(&stream, &response, None).is_err() {
                    break;
                }
                continue;
            }
        };
        let outcome = handle.process_request(
            connection_id,
            &request,
            validated,
            notify.as_ref().and_then(|stream| stream.try_clone().ok()),
        );
        match outcome {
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
}
