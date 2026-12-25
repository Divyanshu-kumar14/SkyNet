//! Daemon-authoritative session lifecycle and budget accounting.
//!
//! Session identifiers, connection leases, and recovery tokens are generated
//! by the daemon from `/dev/urandom`; clients never choose them. A raw
//! recovery token is returned once at session start and only its SHA-256 hash
//! is retained. Recovery/rebind requires both a valid token and an out-of-band
//! user authorization, atomically replaces the connection lease, and preserves
//! the handle, budgets, mode, and consent.

use std::collections::VecDeque;
use std::fmt;
use std::fs::File;
use std::io::Read;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use skynet_protocol::{
    BudgetSnapshot, PolicyDecision, SessionBudget, SessionHandle, SessionMode,
    canonical::sha256_hex,
};

/// Session wire identifier prefix.
pub const SESSION_ID_PREFIX: &str = "sess_";
/// Connection lease identifier prefix.
pub const CONNECTION_LEASE_PREFIX: &str = "conn_";

/// Errors from session lifecycle operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SessionError {
    UserAuthorizationRequired,
    AlreadyActive,
    NotActive,
    InvalidHandle,
    RecoveryRejected,
    RebindUnauthorized,
    BudgetExhausted,
    RandomnessUnavailable(String),
    InvalidBudget(String),
}

impl fmt::Display for SessionError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::UserAuthorizationRequired => {
                formatter.write_str("explicit user authorization is required")
            }
            Self::AlreadyActive => formatter.write_str("a session is already active"),
            Self::NotActive => formatter.write_str("no session is active"),
            Self::InvalidHandle => formatter.write_str("session handle is invalid"),
            Self::RecoveryRejected => formatter.write_str("recovery token rejected"),
            Self::RebindUnauthorized => formatter.write_str("rebind requires user authorization"),
            Self::BudgetExhausted => formatter.write_str("session budget is exhausted"),
            Self::RandomnessUnavailable(message) => {
                write!(formatter, "randomness unavailable: {message}")
            }
            Self::InvalidBudget(message) => write!(formatter, "invalid session budget: {message}"),
        }
    }
}

impl std::error::Error for SessionError {}

/// A daemon-issued connection lease bound to one live connection.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConnectionLease {
    pub id: String,
}

impl ConnectionLease {
    fn generate() -> Result<Self, SessionError> {
        Ok(Self {
            id: format!("{CONNECTION_LEASE_PREFIX}{}", random_hex(16)?),
        })
    }
}

/// Stable session policy/consent state preserved across rebind.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConsentState {
    pub mode: SessionMode,
    pub delegated_routine: bool,
}

impl ConsentState {
    pub const fn for_mode(mode: SessionMode) -> Self {
        Self {
            mode,
            delegated_routine: true,
        }
    }
}

/// Redacted persistent session state used to restore accounting after a daemon
/// restart. It never contains the raw recovery token.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionSnapshot {
    pub handle: SessionHandle,
    pub mode: SessionMode,
    pub delegated_routine: bool,
    pub steps_used: u64,
    pub cloud_calls_used: u64,
    pub consecutive_failures: u64,
    pub elapsed_seconds: u64,
    #[serde(default)]
    pub actions_last_second: u64,
}

/// Live session state including authoritative budget accounting.
#[derive(Debug)]
pub struct SessionState {
    handle: SessionHandle,
    consent: ConsentState,
    connection_lease: String,
    connection_id: u64,
    created: Instant,
    elapsed_offset_seconds: u64,
    steps_used: u64,
    cloud_calls_used: u64,
    action_times: VecDeque<Instant>,
    restored_actions: u64,
    consecutive_failures: u64,
}

impl SessionState {
    pub fn handle(&self) -> &SessionHandle {
        &self.handle
    }

    pub fn mode(&self) -> SessionMode {
        self.consent.mode
    }

    pub fn consent(&self) -> &ConsentState {
        &self.consent
    }

    pub fn connection_lease(&self) -> &str {
        &self.connection_lease
    }

    pub fn connection_id(&self) -> u64 {
        self.connection_id
    }

    /// True when this session is bound to a live client connection lease.
    pub fn is_bound(&self) -> bool {
        self.connection_id != 0 && !self.connection_lease.is_empty()
    }

    pub fn recovery_token_hash(&self) -> &str {
        &self.handle.recovery_token_hash
    }

    /// Redacted snapshot persisted in the daemon journal.
    pub fn snapshot(&mut self) -> SessionSnapshot {
        let elapsed = self
            .elapsed_offset_seconds
            .saturating_add(self.created.elapsed().as_secs());
        SessionSnapshot {
            handle: self.handle.clone(),
            mode: self.consent.mode,
            delegated_routine: self.consent.delegated_routine,
            steps_used: self.steps_used,
            cloud_calls_used: self.cloud_calls_used,
            consecutive_failures: self.consecutive_failures,
            elapsed_seconds: elapsed,
            actions_last_second: self.budget_snapshot().actions_last_second,
        }
    }

    fn from_snapshot(snapshot: SessionSnapshot) -> Self {
        // Charge downtime as well. Clock rollback cannot refund saved usage.
        let age = unix_now_seconds().saturating_sub(snapshot.handle.started_at);
        Self {
            handle: snapshot.handle,
            consent: ConsentState {
                mode: snapshot.mode,
                delegated_routine: snapshot.delegated_routine,
            },
            connection_lease: String::new(),
            connection_id: 0,
            created: Instant::now(),
            elapsed_offset_seconds: snapshot.elapsed_seconds.max(age),
            restored_actions: snapshot.actions_last_second,
            steps_used: snapshot.steps_used,
            cloud_calls_used: snapshot.cloud_calls_used,
            action_times: VecDeque::new(),
            consecutive_failures: snapshot.consecutive_failures,
        }
    }

    /// Current budget accounting snapshot with the elapsed session time and
    /// the action count in the trailing one-second window.
    pub fn budget_snapshot(&mut self) -> BudgetSnapshot {
        let now = Instant::now();
        while let Some(oldest) = self.action_times.front() {
            if now.duration_since(*oldest) >= Duration::from_secs(1) {
                self.action_times.pop_front();
            } else {
                break;
            }
        }
        let mut snapshot = BudgetSnapshot::from_budget(&self.handle.budget);
        snapshot.steps_used = self.steps_used;
        snapshot.elapsed_seconds = self
            .elapsed_offset_seconds
            .saturating_add(self.created.elapsed().as_secs())
            .min(snapshot.max_seconds.saturating_add(1));
        snapshot.cloud_calls_used = self.cloud_calls_used;
        // Monotonic instants do not survive a restart. Charge the saved
        // count for the first second without allocating per recovered action.
        snapshot.actions_last_second = self.action_times.len() as u64;
        if now.duration_since(self.created) < Duration::from_secs(1) {
            snapshot.actions_last_second = snapshot
                .actions_last_second
                .saturating_add(self.restored_actions);
        }
        snapshot.consecutive_failures = self.consecutive_failures;
        snapshot
    }

    /// A reserved step may finish at the count limit, but never past the deadline.
    pub(crate) fn expired(&self) -> bool {
        self.elapsed_offset_seconds
            .saturating_add(self.created.elapsed().as_secs())
            >= self.handle.budget.max_seconds
    }

    /// Record one proposed/executed action against the step and rate budgets.
    pub fn record_step(&mut self) -> Result<(), SessionError> {
        let snapshot = self.budget_snapshot();
        if snapshot.exhausted().is_some() {
            return Err(SessionError::BudgetExhausted);
        }
        self.steps_used = self.steps_used.saturating_add(1);
        self.action_times.push_back(Instant::now());
        Ok(())
    }

    /// Record one model/cloud call against `max_cloud_calls`.
    pub fn record_cloud_call(&mut self) -> Result<(), SessionError> {
        let snapshot = self.budget_snapshot();
        if snapshot.exhausted().is_some() {
            return Err(SessionError::BudgetExhausted);
        }
        // A zero cap means no cloud calls; `exhausted()` skips 0 only so local steps stay allowed.
        if self.cloud_calls_used >= self.handle.budget.max_cloud_calls {
            return Err(SessionError::BudgetExhausted);
        }
        self.cloud_calls_used = self.cloud_calls_used.saturating_add(1);
        Ok(())
    }

    /// Record an execution result for consecutive-failure accounting.
    pub fn record_outcome(&mut self, ok: bool) {
        if ok {
            self.consecutive_failures = 0;
        } else {
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        }
    }

    pub fn budget_usage(&mut self) -> Value {
        let snapshot = self.budget_snapshot();
        json!({
            "steps_used": snapshot.steps_used,
            "max_steps": snapshot.max_steps,
            "elapsed_seconds": snapshot.elapsed_seconds,
            "max_seconds": snapshot.max_seconds,
            "cloud_calls_used": snapshot.cloud_calls_used,
            "max_cloud_calls": snapshot.max_cloud_calls,
            "actions_last_second": snapshot.actions_last_second,
            "action_rate_per_s": snapshot.action_rate_per_s,
            "consecutive_failures": snapshot.consecutive_failures,
            "max_consecutive_failures": snapshot.max_consecutive_failures,
            "max_typed_chars_per_action": snapshot.max_typed_chars_per_action,
        })
    }
}

/// Result of an authorized session start.
pub struct StartedSession {
    pub handle: SessionHandle,
    /// Raw recovery token, shown exactly once and never retained or logged.
    pub recovery_token: String,
    pub connection_lease: ConnectionLease,
    pub mode: SessionMode,
}

impl fmt::Debug for StartedSession {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("StartedSession")
            .field("handle", &self.handle)
            .field("recovery_token", &"<redacted>")
            .field("connection_lease", &self.connection_lease)
            .field("mode", &self.mode)
            .finish()
    }
}

/// Result of an authorized session rebind.
#[derive(Debug, Clone)]
pub struct ReboundSession {
    pub handle: SessionHandle,
    pub connection_lease: ConnectionLease,
    pub revoked_connection_lease: String,
    pub revoked_connection_id: u64,
    pub mode: SessionMode,
}

/// Result of an authorized session end.
#[derive(Debug, Clone)]
pub struct EndedSession {
    pub session_id: String,
    pub revoked_connection_lease: String,
    pub revoked_connection_id: u64,
}

/// Daemon-side session manager: at most one active session.
#[derive(Debug)]
pub struct SessionManager {
    default_mode: SessionMode,
    default_budget: SessionBudget,
    active: Option<SessionState>,
}

impl SessionManager {
    pub fn new(mode: SessionMode, budget: SessionBudget) -> Result<Self, SessionError> {
        budget
            .validate()
            .map_err(|error| SessionError::InvalidBudget(error.to_string()))?;
        Ok(Self {
            default_mode: mode,
            default_budget: budget,
            active: None,
        })
    }

    pub fn active(&self) -> Option<&SessionState> {
        self.active.as_ref()
    }

    pub fn active_mut(&mut self) -> Option<&mut SessionState> {
        self.active.as_mut()
    }

    /// Clamp a requested budget so overrides can only lower daemon defaults.
    pub fn clamp_budget(&self, requested: &SessionBudget) -> SessionBudget {
        SessionBudget {
            max_steps: requested
                .max_steps
                .min(self.default_budget.max_steps)
                .max(1),
            max_seconds: requested
                .max_seconds
                .min(self.default_budget.max_seconds)
                .max(1),
            max_cloud_calls: requested
                .max_cloud_calls
                .min(self.default_budget.max_cloud_calls),
            action_rate_per_s: requested
                .action_rate_per_s
                .min(self.default_budget.action_rate_per_s)
                .max(1),
            max_consecutive_failures: requested
                .max_consecutive_failures
                .min(self.default_budget.max_consecutive_failures)
                .max(1),
            max_typed_chars_per_action: requested
                .max_typed_chars_per_action
                .min(self.default_budget.max_typed_chars_per_action),
        }
    }

    /// Start a new daemon-issued session after explicit user authorization.
    pub fn start(
        &mut self,
        connection_id: u64,
        user_authorized: bool,
    ) -> Result<StartedSession, SessionError> {
        if self.active.is_some() {
            return Err(SessionError::AlreadyActive);
        }
        if !user_authorized {
            return Err(SessionError::UserAuthorizationRequired);
        }
        let raw_token = random_hex(32)?;
        let handle = SessionHandle {
            id: format!("{SESSION_ID_PREFIX}{}", random_hex(16)?),
            recovery_token_hash: sha256_hex(raw_token.as_bytes()),
            started_at: unix_now_seconds(),
            budget: self.default_budget.clone(),
        };
        let lease = ConnectionLease::generate()?;
        let state = SessionState {
            handle: handle.clone(),
            consent: ConsentState::for_mode(self.default_mode),
            connection_lease: lease.id.clone(),
            connection_id,
            created: Instant::now(),
            elapsed_offset_seconds: 0,
            restored_actions: 0,
            steps_used: 0,
            cloud_calls_used: 0,
            action_times: VecDeque::new(),
            consecutive_failures: 0,
        };
        self.active = Some(state);
        Ok(StartedSession {
            handle,
            recovery_token: raw_token,
            connection_lease: lease,
            mode: self.default_mode,
        })
    }

    /// Restore an unresolved active session snapshot after daemon restart.
    ///
    /// The restored session has no connection lease until an explicit
    /// user-authorized rebind with the matching recovery token succeeds.
    pub fn restore(&mut self, mut snapshot: SessionSnapshot) -> Result<(), SessionError> {
        if self.active.is_some() {
            return Err(SessionError::AlreadyActive);
        }
        snapshot
            .handle
            .validate()
            .map_err(|_| SessionError::InvalidHandle)?;
        snapshot.handle.budget = self.clamp_budget(&snapshot.handle.budget);
        self.active = Some(SessionState::from_snapshot(snapshot));
        Ok(())
    }

    /// Recover/rebind a live session with a valid token **and** an out-of-band
    /// user authorization. The old connection lease is revoked atomically and
    /// all budget/consent state is preserved.
    pub fn rebind(
        &mut self,
        connection_id: u64,
        handle_id: &str,
        recovery_token: &str,
        user_authorized: bool,
    ) -> Result<ReboundSession, SessionError> {
        let Some(state) = self.active.as_mut() else {
            return Err(SessionError::NotActive);
        };
        if state.handle.id != handle_id {
            return Err(SessionError::InvalidHandle);
        }
        let candidate_hash = sha256_hex(recovery_token.as_bytes());
        if !constant_time_eq(
            candidate_hash.as_bytes(),
            state.recovery_token_hash().as_bytes(),
        ) {
            return Err(SessionError::RecoveryRejected);
        }
        if !user_authorized {
            return Err(SessionError::RebindUnauthorized);
        }
        let lease = ConnectionLease::generate()?;
        let revoked_connection_lease = state.connection_lease.clone();
        let revoked_connection_id = state.connection_id;
        state.connection_lease = lease.id.clone();
        state.connection_id = connection_id;
        Ok(ReboundSession {
            handle: state.handle.clone(),
            connection_lease: lease,
            revoked_connection_lease,
            revoked_connection_id,
            mode: state.consent.mode,
        })
    }

    /// End the active session after explicit user authorization.
    pub fn end(
        &mut self,
        connection_id: u64,
        handle_id: &str,
        user_authorized: bool,
    ) -> Result<EndedSession, SessionError> {
        let Some(state) = self.active.as_ref() else {
            return Err(SessionError::NotActive);
        };
        if state.handle.id != handle_id
            || (state.connection_id != 0 && state.connection_id != connection_id)
        {
            return Err(SessionError::InvalidHandle);
        }
        if !user_authorized {
            return Err(SessionError::UserAuthorizationRequired);
        }
        let state = self.active.take().expect("checked active session");
        Ok(EndedSession {
            session_id: state.handle.id,
            revoked_connection_lease: state.connection_lease,
            revoked_connection_id: state.connection_id,
        })
    }

    /// Evaluate the active session's budget against a policy context snapshot.
    pub fn budget_snapshot(&mut self) -> Option<BudgetSnapshot> {
        self.active.as_mut().map(SessionState::budget_snapshot)
    }

    /// User-authorized decision for a pending confirmation approval is
    /// represented outside this manager; this helper is an explicit consent
    /// sanitizer for future policy callers.
    pub fn mode_for(&self, decision: &PolicyDecision) -> Option<SessionMode> {
        let _ = decision;
        self.active.as_ref().map(SessionState::mode)
    }
}

/// Unix epoch seconds.
pub fn unix_now_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0)
}

pub(crate) fn random_hex(byte_count: usize) -> Result<String, SessionError> {
    let mut file = File::open("/dev/urandom")
        .map_err(|error| SessionError::RandomnessUnavailable(error.to_string()))?;
    let mut bytes = vec![0_u8; byte_count];
    file.read_exact(&mut bytes)
        .map_err(|error| SessionError::RandomnessUnavailable(error.to_string()))?;
    let mut output = String::with_capacity(byte_count * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(output, "{byte:02x}");
    }
    Ok(output)
}

pub fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0_u8;
    for (left, right) in left.iter().zip(right.iter()) {
        difference |= left ^ right;
    }
    difference == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn manager() -> SessionManager {
        SessionManager::new(SessionMode::Balanced, SessionBudget::default()).expect("manager")
    }

    #[test]
    fn start_requires_user_authorization_and_rejects_concurrent_sessions() {
        let mut sessions = manager();
        assert_eq!(
            sessions.start(1, false).unwrap_err(),
            SessionError::UserAuthorizationRequired
        );
        let started = sessions.start(1, true).expect("authorized start");
        assert!(started.handle.id.starts_with("sess_"));
        assert_eq!(started.handle.recovery_token_hash.len(), 64);
        assert!(started.recovery_token.len() == 64);
        assert!(started.connection_lease.id.starts_with("conn_"));
        let debug = format!("{started:?}");
        assert!(!debug.contains(&started.recovery_token));
        assert_eq!(
            sessions.start(2, true).unwrap_err(),
            SessionError::AlreadyActive
        );
    }

    #[test]
    fn rebind_requires_token_and_user_authorization_and_preserves_budget() {
        let mut sessions = manager();
        let started = sessions.start(1, true).expect("start");
        sessions
            .active_mut()
            .expect("active")
            .record_step()
            .expect("step");
        let steps_before = sessions.budget_snapshot().expect("snapshot").steps_used;
        assert_eq!(
            sessions
                .rebind(2, &started.handle.id, &started.recovery_token, false)
                .unwrap_err(),
            SessionError::RebindUnauthorized
        );
        assert_eq!(
            sessions
                .rebind(2, &started.handle.id, "0".repeat(64).as_str(), true)
                .unwrap_err(),
            SessionError::RecoveryRejected
        );
        let rebound = sessions
            .rebind(2, &started.handle.id, &started.recovery_token, true)
            .expect("rebind");
        assert_eq!(rebound.handle.id, started.handle.id);
        assert_ne!(rebound.connection_lease.id, started.connection_lease.id);
        assert_eq!(rebound.revoked_connection_id, 1);
        assert_eq!(
            sessions.budget_snapshot().expect("snapshot").steps_used,
            steps_before
        );
        assert_eq!(sessions.active().expect("active").connection_id(), 2);
    }

    #[test]
    fn restart_preserves_accounting_and_requires_a_new_authorized_lease() {
        let mut sessions = manager();
        let started = sessions.start(1, true).unwrap();
        let session = sessions.active_mut().unwrap();
        session.record_step().unwrap();
        session.record_cloud_call().unwrap();
        session.record_outcome(false);
        let mut snapshot = session.snapshot();
        snapshot.handle.budget.action_rate_per_s = 1;
        snapshot.handle.started_at = unix_now_seconds() - 10;
        let saved = serde_json::to_string(&snapshot).unwrap();
        assert!(!saved.contains(&started.recovery_token));
        assert!(!saved.contains(&started.connection_lease.id));
        let mut restarted = manager();
        restarted
            .restore(serde_json::from_str(&saved).unwrap())
            .unwrap();
        let id = &started.handle.id;
        let token = &started.recovery_token;
        assert_eq!(
            restarted.rebind(2, id, token, false).unwrap_err(),
            SessionError::RebindUnauthorized
        );
        assert_eq!(
            restarted.rebind(2, id, "wrong", true).unwrap_err(),
            SessionError::RecoveryRejected
        );
        assert!(!restarted.active().unwrap().is_bound());
        let rebound = restarted.rebind(2, id, token, true).unwrap();
        assert_ne!(rebound.connection_lease.id, started.connection_lease.id);
        let session = restarted.active_mut().unwrap();
        let restored = session.snapshot();
        assert!(restored.elapsed_seconds >= 10);
        snapshot.elapsed_seconds = restored.elapsed_seconds;
        assert_eq!(restored, snapshot);
        assert_eq!(session.record_step(), Err(SessionError::BudgetExhausted));
        assert_eq!(
            session.record_cloud_call(),
            Err(SessionError::BudgetExhausted)
        );
        session.created -= Duration::from_secs(1);
        assert_eq!(session.budget_snapshot().actions_last_second, 0);
        session.record_step().unwrap();
    }

    #[test]
    fn end_requires_authorization_and_matching_connection() {
        let mut sessions = manager();
        let started = sessions.start(1, true).expect("start");
        assert_eq!(
            sessions.end(2, &started.handle.id, true).unwrap_err(),
            SessionError::InvalidHandle
        );
        assert_eq!(
            sessions.end(1, &started.handle.id, false).unwrap_err(),
            SessionError::UserAuthorizationRequired
        );
        let ended = sessions.end(1, &started.handle.id, true).expect("end");
        assert_eq!(ended.session_id, started.handle.id);
        assert!(sessions.active().is_none());
    }

    #[test]
    fn budget_override_can_only_lower_limits() {
        let sessions = manager();
        let requested = SessionBudget {
            max_steps: 999,
            max_seconds: 1,
            max_cloud_calls: 999,
            action_rate_per_s: 999,
            max_consecutive_failures: 1,
            max_typed_chars_per_action: 9999,
        };
        let clamped = sessions.clamp_budget(&requested);
        assert_eq!(clamped.max_steps, 40);
        assert_eq!(clamped.max_seconds, 1);
        assert_eq!(clamped.max_cloud_calls, 10);
        assert_eq!(clamped.action_rate_per_s, 10);
        assert_eq!(clamped.max_consecutive_failures, 1);
        assert_eq!(clamped.max_typed_chars_per_action, 4000);
    }

    #[test]
    fn zero_cloud_call_budget_refuses_every_cloud_call_but_not_local_steps() {
        let budget = SessionBudget {
            max_cloud_calls: 0,
            ..SessionBudget::default()
        };
        let mut sessions = SessionManager::new(SessionMode::Balanced, budget).expect("manager");
        sessions.start(1, true).expect("start");
        let session = sessions.active_mut().expect("active");
        assert_eq!(
            session.record_cloud_call().unwrap_err(),
            SessionError::BudgetExhausted
        );
        session.record_step().expect("local step still allowed");
    }
}
