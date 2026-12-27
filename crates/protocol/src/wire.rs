//! Versioned JSONL wire envelopes, bounded parsing, and confirmation protocol
//! messages.

use std::fmt;

use serde::de::{Error as _, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    Action, ActionProposal, Effect, Target, ValidationError, canonical::action_hash, present,
};

/// Maximum encoded size of one JSONL line, excluding the trailing newline.
pub const MAX_FRAME_BYTES: usize = 64 * 1024;
/// Maximum nesting depth of a JSON value in a frame.
pub const MAX_JSON_DEPTH: usize = 16;
/// Maximum number of ancillary descriptors accepted with one frame.
pub const MAX_FDS_PER_FRAME: usize = 8;
/// Maximum request identifier length.
pub const MAX_REQUEST_ID_LEN: usize = 128;
/// Exact session identifier format issued by the daemon.
pub const SESSION_ID_PATTERN: &str = "^sess_[0-9a-f]{32}$";
/// Exact confirmation session identifier format.
pub const CONFIRMATION_ID_PATTERN: &str = "^conf_[0-9a-f]{32}$";
/// Exact connection lease identifier format.
pub const CONNECTION_LEASE_PATTERN: &str = "^conn_[0-9a-f]{32}$";
/// Exact hex digest format used for hashes.
pub const HASH_PATTERN: &str = "^[0-9a-f]{64}$";

/// A typed error code used in failure responses and events.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCode {
    InvalidJson,
    FrameTooLarge,
    DepthExceeded,
    SchemaInvalid,
    DuplicateId,
    UnknownOp,
    UnknownAction,
    UnknownEffect,
    OutOfRange,
    UnauthorizedPeer,
    SessionInvalid,
    SessionNotActive,
    SessionExists,
    RebindUnauthorized,
    RecoveryRejected,
    BudgetExhausted,
    PolicyDenied,
    ConfirmationPending,
    ConfirmationUnavailable,
    StaleTarget,
    ReplayedApproval,
    UnknownLease,
    NoFreshFrame,
    UnsupportedDescriptor,
    InjectionSuspended,
    TransportError,
    Internal,
}

impl ErrorCode {
    pub const fn message(self) -> &'static str {
        match self {
            Self::InvalidJson => "malformed JSON frame",
            Self::FrameTooLarge => "frame exceeds the maximum size",
            Self::DepthExceeded => "JSON nesting exceeds the maximum depth",
            Self::SchemaInvalid => "request does not match the protocol schema",
            Self::DuplicateId => "request id was already used on this connection",
            Self::UnknownOp => "unknown request operation",
            Self::UnknownAction => "unknown action",
            Self::UnknownEffect => "unknown effect",
            Self::OutOfRange => "value is outside the allowed range",
            Self::UnauthorizedPeer => "peer credentials rejected",
            Self::SessionInvalid => "session handle is invalid for this connection",
            Self::SessionNotActive => "session is not active",
            Self::SessionExists => "a session is already active",
            Self::RebindUnauthorized => "rebind requires user authorization",
            Self::RecoveryRejected => "recovery token rejected",
            Self::BudgetExhausted => "session budget is exhausted",
            Self::PolicyDenied => "policy denied the request",
            Self::ConfirmationPending => "a confirmation is pending",
            Self::ConfirmationUnavailable => "confirmation surface is unavailable",
            Self::StaleTarget => "target or observation is stale",
            Self::ReplayedApproval => "approval capability was already consumed",
            Self::UnknownLease => "frame lease is unknown or not owned by this connection",
            Self::NoFreshFrame => "no fresh observation frame is available",
            Self::UnsupportedDescriptor => "unexpected or truncated ancillary descriptor",
            Self::InjectionSuspended => "input injection is suspended",
            Self::TransportError => "transport error",
            Self::Internal => "internal daemon error",
        }
    }
}

/// Request operation names. Unknown names are rejected at parse time.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum Op {
    #[serde(rename = "session.start")]
    SessionStart,
    #[serde(rename = "session.end")]
    SessionEnd,
    #[serde(rename = "session.rebind")]
    SessionRebind,
    #[serde(rename = "session.status")]
    SessionStatus,
    #[serde(rename = "context.get")]
    ContextGet,
    #[serde(rename = "action.propose")]
    ActionPropose,
    #[serde(rename = "frame.get")]
    FrameGet,
    #[serde(rename = "frame.release")]
    FrameRelease,
}

impl Op {
    pub const ALL: [Self; 8] = [
        Self::SessionStart,
        Self::SessionEnd,
        Self::SessionRebind,
        Self::SessionStatus,
        Self::ContextGet,
        Self::ActionPropose,
        Self::FrameGet,
        Self::FrameRelease,
    ];

    pub const fn wire_name(self) -> &'static str {
        match self {
            Self::SessionStart => "session.start",
            Self::SessionEnd => "session.end",
            Self::SessionRebind => "session.rebind",
            Self::SessionStatus => "session.status",
            Self::ContextGet => "context.get",
            Self::ActionPropose => "action.propose",
            Self::FrameGet => "frame.get",
            Self::FrameRelease => "frame.release",
        }
    }

    pub fn parse(raw: &str) -> Result<Self, WireError> {
        match raw {
            "session.start" => Ok(Self::SessionStart),
            "session.end" => Ok(Self::SessionEnd),
            "session.rebind" => Ok(Self::SessionRebind),
            "session.status" => Ok(Self::SessionStatus),
            "context.get" => Ok(Self::ContextGet),
            "action.propose" => Ok(Self::ActionPropose),
            "frame.get" => Ok(Self::FrameGet),
            "frame.release" => Ok(Self::FrameRelease),
            other => Err(WireError::new(
                ErrorCode::UnknownOp,
                format!("unknown operation {other:?}"),
            )),
        }
    }
}

/// A request envelope: `{id, op, session_handle, payload}`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub id: String,
    pub op: Op,
    #[serde(deserialize_with = "Option::deserialize")]
    pub session_handle: Option<String>,
    pub payload: Value,
}

/// Payload validated for its operation.
#[derive(Debug, Clone, PartialEq)]
pub enum ValidatedPayload {
    Empty,
    SessionStart {
        task_fencing: bool,
        capture_on_demand: bool,
    },
    SessionRebind {
        recovery_token: String,
    },
    ActionPropose {
        action: Box<ActionProposal>,
        task_generation: Option<u64>,
    },
    FrameGet {
        fresh_after_seq: Option<u64>,
        max_width: Option<u32>,
    },
    FrameRelease {
        seq: u64,
        lease: String,
    },
}

/// A request error classified for transport/server handling.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WireError {
    pub code: ErrorCode,
    pub message: String,
    /// Framing errors close the connection without attempting a response.
    pub fatal: bool,
}

impl WireError {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            fatal: false,
        }
    }

    pub fn fatal(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            fatal: true,
        }
    }
}

impl fmt::Display for WireError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{}: {}", self.code.message(), self.message)
    }
}

impl std::error::Error for WireError {}

impl From<ValidationError> for WireError {
    fn from(error: ValidationError) -> Self {
        Self::new(ErrorCode::SchemaInvalid, error.to_string())
    }
}

/// A response error object.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ResponseError {
    pub code: ErrorCode,
    pub message: String,
}

/// A response envelope: success has `result`, failure has `error`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Response {
    pub id: String,
    pub ok: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub result: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub error: Option<ResponseError>,
}

impl Response {
    pub fn ok(id: impl Into<String>, result: Value) -> Self {
        Self {
            id: id.into(),
            ok: true,
            result: Some(result),
            error: None,
        }
    }

    pub fn error(id: impl Into<String>, code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            id: id.into(),
            ok: false,
            result: None,
            error: Some(ResponseError {
                code,
                message: message.into(),
            }),
        }
    }

    pub fn validate(&self) -> Result<(), WireError> {
        if !is_request_id(&self.id) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "invalid response id",
            ));
        }
        match (self.ok, &self.result, &self.error) {
            (true, Some(result), None) if !result.is_null() => Ok(()),
            (false, None, Some(error)) if !error.message.is_empty() => Ok(()),
            _ => Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "response must contain exactly one of result or error matching ok",
            )),
        }
    }
}

/// Server-pushed events.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "event", deny_unknown_fields)]
pub enum Event {
    #[serde(rename = "session.started")]
    SessionStarted { session_id: String },
    #[serde(rename = "session.revoked")]
    SessionRevoked { session_id: String },
    #[serde(rename = "session.ended")]
    SessionEnded { session_id: String },
    #[serde(rename = "confirmation.requested")]
    ConfirmationRequested {
        confirmation_id: String,
        action_hash: String,
        target: Target,
        observation_seq: u64,
        expires_at: u64,
    },
    #[serde(rename = "confirmation.resolved")]
    ConfirmationResolved {
        confirmation_id: String,
        approved: bool,
        executed: bool,
    },
    #[serde(rename = "action.done")]
    ActionDone { id: String, ok: bool, ms: u64 },
    #[serde(rename = "error")]
    Error { code: ErrorCode, msg: String },
    #[serde(rename = "frame.ready")]
    FrameReady { target: Target, seq: u64 },
}

impl Event {
    pub fn validate(&self) -> Result<(), WireError> {
        let valid = match self {
            Self::SessionStarted { session_id }
            | Self::SessionRevoked { session_id }
            | Self::SessionEnded { session_id } => is_session_id(session_id),
            Self::ConfirmationRequested {
                confirmation_id,
                action_hash,
                target,
                expires_at,
                ..
            } => {
                is_confirmation_id(confirmation_id)
                    && is_hex_digest(action_hash)
                    && target.validate().is_ok()
                    && *expires_at > 0
            }
            Self::ConfirmationResolved {
                confirmation_id, ..
            } => is_confirmation_id(confirmation_id),
            Self::ActionDone { id, .. } => !id.is_empty(),
            Self::Error { msg, .. } => !msg.is_empty(),
            Self::FrameReady { target, seq } => target.validate().is_ok() && *seq > 0,
        };
        if !valid {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "invalid event fields",
            ));
        }
        Ok(())
    }
}

/// Session budget limits, authoritative in the daemon.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionBudget {
    pub max_steps: u64,
    pub max_seconds: u64,
    pub max_cloud_calls: u64,
    pub action_rate_per_s: u64,
    pub max_consecutive_failures: u64,
    pub max_typed_chars_per_action: u64,
}

impl Default for SessionBudget {
    fn default() -> Self {
        Self {
            max_steps: 40,
            max_seconds: 300,
            max_cloud_calls: 10,
            action_rate_per_s: 10,
            max_consecutive_failures: 3,
            max_typed_chars_per_action: 4000,
        }
    }
}

impl SessionBudget {
    pub fn validate(&self) -> Result<(), WireError> {
        if self.max_steps == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "max_steps must be at least 1",
            ));
        }
        if self.max_seconds == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "max_seconds must be at least 1",
            ));
        }
        if self.action_rate_per_s == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "action_rate_per_s must be at least 1",
            ));
        }
        if self.max_consecutive_failures == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "max_consecutive_failures must be at least 1",
            ));
        }
        Ok(())
    }
}

/// Daemon-issued, unguessable session handle. Raw recovery tokens are never
/// stored here; only their SHA-256 hash is exposed.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionHandle {
    pub id: String,
    pub recovery_token_hash: String,
    pub started_at: u64,
    pub budget: SessionBudget,
}

impl SessionHandle {
    pub fn validate(&self) -> Result<(), WireError> {
        if !is_session_id(&self.id) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "session id must match sess_<32 hex>",
            ));
        }
        if !is_hex_digest(&self.recovery_token_hash) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "recovery_token_hash must be 64 lowercase hex characters",
            ));
        }
        self.budget.validate()
    }
}

/// A single-use daemon-issued approval capability.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ApprovalCapability {
    pub action_hash: String,
    pub target: Target,
    pub observation_seq: u64,
    pub expires_at: u64,
    pub nonce: String,
}

impl ApprovalCapability {
    pub fn validate(&self) -> Result<(), WireError> {
        if !is_hex_digest(&self.action_hash) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "action_hash must be 64 lowercase hex characters",
            ));
        }
        self.target.validate()?;
        if self.target.observation_seq != self.observation_seq {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "capability observation_seq must match target.observation_seq",
            ));
        }
        if self.expires_at == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "expires_at must be positive",
            ));
        }
        if !is_hex_digest(&self.nonce) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "nonce must be 64 lowercase hex characters",
            ));
        }
        Ok(())
    }

    /// Build the capability for a validated action at a fixed expiry.
    pub fn issue(
        action: &ActionProposal,
        nonce: String,
        expires_at: u64,
    ) -> Result<Self, WireError> {
        let action_hash = action_hash(action)
            .map_err(|error| WireError::new(ErrorCode::Internal, error.to_string()))?;
        let capability = Self {
            action_hash,
            target: action.target.clone(),
            observation_seq: action.target.observation_seq,
            expires_at,
            nonce,
        };
        capability.validate()?;
        Ok(capability)
    }
}

/// Trusted confirmation surface protocol messages exchanged over the
/// preconnected FD. There is no path or listening socket for the agent to
/// discover.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", deny_unknown_fields)]
pub enum SurfaceMessage {
    #[serde(rename = "confirmation.open")]
    Open {
        confirmation_session_id: String,
        card: ConfirmationCard,
    },
    #[serde(rename = "confirmation.ready")]
    Ready {
        confirmation_session_id: String,
        pid: u32,
    },
    #[serde(rename = "confirmation.decision")]
    Decision {
        confirmation_session_id: String,
        decision: ApprovalChoice,
    },
}

impl SurfaceMessage {
    pub fn validate(&self) -> Result<(), WireError> {
        let valid = match self {
            Self::Open {
                confirmation_session_id,
                card,
            } => {
                is_confirmation_id(confirmation_session_id)
                    && is_hex_digest(&card.action_hash)
                    && card.target.validate().is_ok()
                    && card.expires_at > 0
            }
            Self::Ready {
                confirmation_session_id,
                pid,
            } => is_confirmation_id(confirmation_session_id) && *pid > 0,
            Self::Decision {
                confirmation_session_id,
                ..
            } => is_confirmation_id(confirmation_session_id),
        };
        if !valid {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                "invalid confirmation fields",
            ));
        }
        Ok(())
    }
}

/// Trusted facts shown by the confirmation surface. Never derived from model
/// labels or pixel guesses.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfirmationCard {
    pub action_id: String,
    pub action_hash: String,
    pub target: Target,
    pub observation_seq: u64,
    pub expires_at: u64,
    pub summary: String,
}

/// The independent user's decision.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalChoice {
    Approve,
    Deny,
}

/// Build a trusted summary from canonical action facts only.
pub fn summarize_action(proposal: &ActionProposal) -> String {
    let target = match proposal.target.kind {
        crate::TargetKind::Window => format!(
            "window {:?}",
            proposal.target.address.as_deref().unwrap_or("<unknown>")
        ),
        crate::TargetKind::Monitor => format!(
            "monitor {:?}",
            proposal.target.connector.as_deref().unwrap_or("<unknown>")
        ),
    };
    let detail = match &proposal.action {
        Action::Adapter(_) => {
            let parameters = proposal
                .parameters
                .as_ref()
                .map(|parameters| Value::Object(parameters.clone()));
            let parameters = parameters
                .as_ref()
                .and_then(|value| crate::canonical::canonical_json_bytes(value).ok())
                .and_then(|bytes| String::from_utf8(bytes).ok())
                .unwrap_or_else(|| "{}".to_owned());
            format!(
                "{} on {target}\nParameters {parameters}",
                proposal.action.wire_name()
            )
        }
        Action::TerminalCommand => format!(
            "Enter this command in the restricted fixture on {target} and press Enter: {:?}",
            proposal
                .utf8_command_with_enter
                .as_deref()
                .unwrap_or_default()
        ),
        Action::RunProgram => format!(
            "Run {:?} with arguments {:?} on {target}",
            proposal.executable.as_deref().unwrap_or_default(),
            proposal.argv.as_deref().unwrap_or_default()
        ),
        Action::Launch => format!(
            "Launch {:?} on {target}",
            proposal.command.as_deref().unwrap_or_default()
        ),
        Action::FocusWindow => format!(
            "Focus {:?} on {target}",
            proposal.address.as_ref().or(proposal.class.as_ref())
        ),
        Action::Click => format!(
            "Click on {target} with the {:?} mouse button ({} time(s)) at x={:.4}, y={:.4} (relative coordinates)",
            proposal.button.unwrap_or(crate::Button::Left),
            proposal.count.unwrap_or(1),
            proposal.x.map(|v| v.get()).unwrap_or(0.0),
            proposal.y.map(|v| v.get()).unwrap_or(0.0)
        ),
        Action::Type => format!(
            "Type {:?} into {target}",
            proposal.text.as_deref().unwrap_or_default()
        ),
        Action::Key => format!(
            "Press {:?} in {target}",
            proposal.keys.as_deref().unwrap_or_default()
        ),
        Action::Drag => format!(
            "Drag from {:?} to {:?} on {target}",
            proposal.from, proposal.to
        ),
        Action::Scroll => format!(
            "Scroll on {target} by x={}, y={}",
            proposal.dx.unwrap_or(0.0),
            proposal.dy.unwrap_or(0.0)
        ),
        action => format!("Perform {} on {target}", action.wire_name()),
    };
    let risk = match &proposal.action {
        Action::Adapter(_) => match proposal.effect {
            crate::Effect::Send => "This can send a message to the listed recipients.",
            crate::Effect::Delete => "This can remove the listed item from its current location.",
            crate::Effect::Purchase => "This can place an order or incur a charge.",
            crate::Effect::Upload | crate::Effect::Share => {
                "This can disclose the listed data to another destination."
            }
            crate::Effect::Permission => "This can change who or what has access.",
            crate::Effect::PackageInstall => "This can install software on this machine.",
            _ => "This runs the listed operation with the displayed parameters.",
        },
        Action::TerminalCommand | Action::RunProgram | Action::Launch => {
            "This starts code or submits input to a command interpreter."
        }
        Action::FocusWindow => "This changes which window receives keyboard input.",
        _ => {
            "SkyNet cannot verify what this input will do in the target. Check the screen before allowing it."
        }
    };
    // Escape formatting controls in app-provided target and parameter text.
    let detail = detail
        .chars()
        .fold(String::new(), |mut output, ch| {
            if matches!(ch, '\u{061c}' | '\u{200e}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{206f}')
                || (ch.is_control() && ch != '\n')
            {
                output.extend(ch.escape_unicode());
            } else {
                output.push(ch);
            }
            output
        });
    format!("{detail}\n\nRisk: {risk}")
}

pub fn is_session_id(value: &str) -> bool {
    value.len() == 37
        && value.starts_with("sess_")
        && value[5..]
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub fn is_confirmation_id(value: &str) -> bool {
    value.len() == 37
        && value.starts_with("conf_")
        && value[5..]
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub fn is_connection_lease(value: &str) -> bool {
    value.len() == 37
        && value.starts_with("conn_")
        && value[5..]
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub fn is_hex_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn is_request_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= MAX_REQUEST_ID_LEN
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

fn is_lease(value: &str) -> bool {
    let Some(rest) = value.strip_prefix("lease-") else {
        return false;
    };
    !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()) && !rest.starts_with('0')
}

fn is_known_effect(raw: &str) -> bool {
    serde_json::from_value::<Effect>(Value::String(raw.to_owned())).is_ok()
}

/// Nesting depth of a JSON value: scalars are depth 1, containers add one.
pub fn json_depth(value: &Value) -> usize {
    let mut max_depth = 0_usize;
    let mut stack = vec![(value, 1_usize)];
    while let Some((current, depth)) = stack.pop() {
        max_depth = max_depth.max(depth);
        match current {
            Value::Array(items) => {
                for item in items {
                    stack.push((item, depth + 1));
                }
            }
            Value::Object(map) => {
                for item in map.values() {
                    stack.push((item, depth + 1));
                }
            }
            _ => {}
        }
    }
    max_depth
}

struct WireJson(Value);

impl<'de> Deserialize<'de> for WireJson {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(WireJsonVisitor)
    }
}

struct WireJsonVisitor;

impl<'de> Visitor<'de> for WireJsonVisitor {
    type Value = WireJson;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a JSON value with unique object members")
    }

    fn visit_bool<E>(self, value: bool) -> Result<WireJson, E> {
        Ok(WireJson(value.into()))
    }

    fn visit_i64<E>(self, value: i64) -> Result<WireJson, E> {
        Ok(WireJson(value.into()))
    }

    fn visit_u64<E>(self, value: u64) -> Result<WireJson, E> {
        Ok(WireJson(value.into()))
    }

    fn visit_f64<E>(self, value: f64) -> Result<WireJson, E> {
        Ok(WireJson(value.into()))
    }

    fn visit_str<E>(self, value: &str) -> Result<WireJson, E> {
        Ok(WireJson(value.into()))
    }

    fn visit_unit<E>(self) -> Result<WireJson, E> {
        Ok(WireJson(Value::Null))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut sequence: A) -> Result<WireJson, A::Error> {
        let mut values = Vec::new();
        while let Some(WireJson(value)) = sequence.next_element()? {
            values.push(value);
        }
        Ok(WireJson(Value::Array(values)))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut members: A) -> Result<WireJson, A::Error> {
        let mut values = serde_json::Map::new();
        while let Some(key) = members.next_key::<String>()? {
            if values.contains_key(&key) {
                return Err(A::Error::custom("duplicate JSON object member"));
            }
            let WireJson(value) = members.next_value()?;
            values.insert(key, value);
        }
        Ok(WireJson(Value::Object(values)))
    }
}

/// Parse a bounded JSONL line into a JSON value with unique object members.
pub fn parse_json_bounded(line: &str) -> Result<Value, WireError> {
    if line.len() > MAX_FRAME_BYTES {
        return Err(WireError::fatal(
            ErrorCode::FrameTooLarge,
            format!("frame is {} bytes (max {MAX_FRAME_BYTES})", line.len()),
        ));
    }
    if line.trim().is_empty() {
        return Err(WireError::fatal(ErrorCode::InvalidJson, "empty frame"));
    }
    let WireJson(value) = serde_json::from_str(line).map_err(|error| {
        let message = error.to_string();
        if message.contains("recursion limit") {
            WireError::fatal(ErrorCode::DepthExceeded, message)
        } else {
            WireError::fatal(ErrorCode::InvalidJson, message)
        }
    })?;
    let depth = json_depth(&value);
    if depth > MAX_JSON_DEPTH {
        return Err(WireError::fatal(
            ErrorCode::DepthExceeded,
            format!("JSON depth {depth} exceeds {MAX_JSON_DEPTH}"),
        ));
    }
    Ok(value)
}

/// Parse a JSONL request line and preserve any valid id for error responses.
pub fn parse_request_line(line: &str) -> Result<Request, (Option<String>, WireError)> {
    let value = parse_json_bounded(line).map_err(|error| (None, error))?;
    let request = parse_request_value(&value)?;
    request
        .validate_payload()
        .map_err(|error| (Some(request.id.clone()), error))?;
    Ok(request)
}

/// Validate the envelope. The server checks duplicate IDs before calling
/// Request::validate_payload to validate the operation-specific fields.
pub fn parse_request_value(value: &Value) -> Result<Request, (Option<String>, WireError)> {
    let Some(object) = value.as_object() else {
        return Err((
            None,
            WireError::new(ErrorCode::SchemaInvalid, "request must be an object"),
        ));
    };
    let id = object.get("id").and_then(Value::as_str).map(str::to_owned);
    let response_id = id.clone().filter(|id| is_request_id(id));

    for key in object.keys() {
        if !matches!(key.as_str(), "id" | "op" | "session_handle" | "payload") {
            return Err((
                response_id,
                WireError::new(
                    ErrorCode::SchemaInvalid,
                    format!("unknown request field {key:?}"),
                ),
            ));
        }
    }
    let Some(id) = id else {
        return Err((
            None,
            WireError::new(ErrorCode::SchemaInvalid, "request.id must be a string"),
        ));
    };
    if !is_request_id(&id) {
        return Err((
            None,
            WireError::new(
                ErrorCode::SchemaInvalid,
                "request.id must be 1..=128 characters of [A-Za-z0-9._:-]",
            ),
        ));
    }
    let Some(op_raw) = object.get("op").and_then(Value::as_str) else {
        return Err((
            Some(id),
            WireError::new(ErrorCode::SchemaInvalid, "request.op must be a string"),
        ));
    };
    let op = Op::parse(op_raw).map_err(|error| (Some(id.clone()), error))?;

    let Some(handle_value) = object.get("session_handle") else {
        return Err((
            Some(id),
            WireError::new(
                ErrorCode::SchemaInvalid,
                "request.session_handle is required",
            ),
        ));
    };
    let session_handle = match handle_value {
        Value::Null => None,
        Value::String(handle) => {
            if !is_session_id(handle) {
                return Err((
                    Some(id),
                    WireError::new(
                        ErrorCode::SchemaInvalid,
                        "session_handle must match sess_<32 hex>",
                    ),
                ));
            }
            Some(handle.clone())
        }
        _ => {
            return Err((
                Some(id),
                WireError::new(
                    ErrorCode::SchemaInvalid,
                    "session_handle must be a string or null",
                ),
            ));
        }
    };
    let Some(payload) = object.get("payload").cloned() else {
        return Err((
            Some(id),
            WireError::new(ErrorCode::SchemaInvalid, "request.payload is required"),
        ));
    };
    if !payload.is_object() {
        return Err((
            Some(id),
            WireError::new(
                ErrorCode::SchemaInvalid,
                "request.payload must be an object",
            ),
        ));
    }

    Ok(Request {
        id,
        op,
        session_handle,
        payload,
    })
}

fn ensure_object_fields(
    payload: &Value,
    allowed: &[&str],
) -> Result<serde_json::Map<String, Value>, WireError> {
    let Some(map) = payload.as_object() else {
        return Err(WireError::new(
            ErrorCode::SchemaInvalid,
            "payload must be an object",
        ));
    };
    for key in map.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                format!("unknown payload field {key:?}"),
            ));
        }
    }
    Ok(map.clone())
}

impl Request {
    /// Validate operation-specific payloads and return the typed payload.
    pub fn validate_payload(&self) -> Result<ValidatedPayload, WireError> {
        match self.op {
            Op::SessionStart => {
                let map =
                    ensure_object_fields(&self.payload, &["task_fencing", "capture_on_demand"])?;
                if self.session_handle.is_some() {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "session.start must not carry a session_handle",
                    ));
                }
                let optional_bool = |name: &str| match map.get(name) {
                    None => Ok(false),
                    Some(value) => value.as_bool().ok_or_else(|| {
                        WireError::new(
                            ErrorCode::SchemaInvalid,
                            format!("{name} must be a boolean"),
                        )
                    }),
                };
                Ok(ValidatedPayload::SessionStart {
                    task_fencing: optional_bool("task_fencing")?,
                    capture_on_demand: optional_bool("capture_on_demand")?,
                })
            }
            Op::SessionEnd | Op::SessionStatus | Op::ContextGet => {
                let _ = ensure_object_fields(&self.payload, &[])?;
                Ok(ValidatedPayload::Empty)
            }
            Op::SessionRebind => {
                if self.session_handle.is_none() {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "session.rebind requires a session_handle",
                    ));
                }
                let map = ensure_object_fields(&self.payload, &["recovery_token"])?;
                let token = map
                    .get("recovery_token")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        WireError::new(
                            ErrorCode::SchemaInvalid,
                            "payload.recovery_token must be a string",
                        )
                    })?;
                if !is_hex_digest(token) {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "payload.recovery_token must be 64 lowercase hex characters",
                    ));
                }
                Ok(ValidatedPayload::SessionRebind {
                    recovery_token: token.to_owned(),
                })
            }
            Op::ActionPropose => {
                if self.session_handle.is_none() {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "action.propose requires a session_handle",
                    ));
                }
                let map = ensure_object_fields(&self.payload, &["action", "task_generation"])?;
                let action_value = map.get("action").cloned().ok_or_else(|| {
                    WireError::new(ErrorCode::SchemaInvalid, "payload.action is required")
                })?;
                let action = validate_action_value(&action_value)?;
                let task_generation = map
                    .get("task_generation")
                    .map(|value| {
                        value
                            .as_u64()
                            .filter(|generation| *generation > 0)
                            .ok_or_else(|| {
                                WireError::new(
                                    ErrorCode::SchemaInvalid,
                                    "task_generation must be a positive integer",
                                )
                            })
                    })
                    .transpose()?;
                Ok(ValidatedPayload::ActionPropose {
                    action: Box::new(action),
                    task_generation,
                })
            }
            Op::FrameGet => {
                if self.session_handle.is_none() {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "frame.get requires a session_handle",
                    ));
                }
                let map = ensure_object_fields(&self.payload, &["fresh_after_seq", "max_width"])?;
                let fresh_after_seq = match map.get("fresh_after_seq") {
                    None | Some(Value::Null) => None,
                    Some(value) => Some(value.as_u64().ok_or_else(|| {
                        WireError::new(
                            ErrorCode::OutOfRange,
                            "fresh_after_seq must be a non-negative integer",
                        )
                    })?),
                };
                let max_width = match map.get("max_width") {
                    None | Some(Value::Null) => None,
                    Some(value) => {
                        let width = value.as_u64().ok_or_else(|| {
                            WireError::new(
                                ErrorCode::OutOfRange,
                                "max_width must be a positive integer",
                            )
                        })?;
                        if width == 0 || width > u64::from(u32::MAX) {
                            return Err(WireError::new(
                                ErrorCode::OutOfRange,
                                "max_width must be in 1..=4294967295",
                            ));
                        }
                        Some(width as u32)
                    }
                };
                Ok(ValidatedPayload::FrameGet {
                    fresh_after_seq,
                    max_width,
                })
            }
            Op::FrameRelease => {
                if self.session_handle.is_none() {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "frame.release requires a session_handle",
                    ));
                }
                let map = ensure_object_fields(&self.payload, &["seq", "lease"])?;
                let seq = map.get("seq").and_then(Value::as_u64).ok_or_else(|| {
                    WireError::new(ErrorCode::OutOfRange, "payload.seq must be a u64")
                })?;
                let lease = map.get("lease").and_then(Value::as_str).ok_or_else(|| {
                    WireError::new(ErrorCode::SchemaInvalid, "payload.lease must be a string")
                })?;
                if !is_lease(lease) {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        "payload.lease must match lease-<positive integer>",
                    ));
                }
                Ok(ValidatedPayload::FrameRelease {
                    seq,
                    lease: lease.to_owned(),
                })
            }
        }
    }

    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).expect("request serialization cannot fail")
    }
}

/// Validate an action proposal JSON value with typed error codes.
pub fn validate_action_value(value: &Value) -> Result<ActionProposal, WireError> {
    let Some(object) = value.as_object() else {
        return Err(WireError::new(
            ErrorCode::SchemaInvalid,
            "action must be an object",
        ));
    };
    if let Some(action_raw) = object.get("action") {
        match action_raw.as_str() {
            Some(name) => {
                if let Err(error) = Action::parse(name) {
                    return Err(WireError::new(ErrorCode::UnknownAction, error.to_string()));
                }
            }
            None => {
                return Err(WireError::new(
                    ErrorCode::SchemaInvalid,
                    "action.action must be a string",
                ));
            }
        }
    }
    if let Some(effect_raw) = object.get("effect").and_then(Value::as_str)
        && !is_known_effect(effect_raw)
    {
        return Err(WireError::new(
            ErrorCode::UnknownEffect,
            format!("unknown effect {effect_raw:?}"),
        ));
    }
    // serde can also deserialize structs from positional arrays. The
    // authored JSON schema only permits named properties here.
    for field in [
        "target",
        "expect",
        "from",
        "to",
        "anchor",
        "bbox",
        "parameters",
    ] {
        if object.get(field).is_some_and(|v| !v.is_object()) {
            return Err(WireError::new(
                ErrorCode::SchemaInvalid,
                format!("{field} must be an object"),
            ));
        }
    }
    check_raw_ranges(object)?;
    let proposal: ActionProposal = serde_json::from_value(value.clone()).map_err(|error| {
        let message = error.to_string();
        if message.contains("unknown variant") && message.contains("effect") {
            WireError::new(ErrorCode::UnknownEffect, message)
        } else if message.contains("unknown action") {
            WireError::new(ErrorCode::UnknownAction, message)
        } else {
            WireError::new(ErrorCode::SchemaInvalid, message)
        }
    })?;
    proposal.validate().map_err(|error| {
        let message = error.to_string();
        if message.contains("outside 0..=1")
            || message.contains("must be at most")
            || message.contains("must be at least")
            || message.contains("must be 1 or 2")
        {
            WireError::new(ErrorCode::OutOfRange, message)
        } else {
            WireError::new(ErrorCode::SchemaInvalid, message)
        }
    })?;
    Ok(proposal)
}

fn check_raw_ranges(object: &serde_json::Map<String, Value>) -> Result<(), WireError> {
    let normalized_fields = [
        ("x", object.get("x")),
        ("y", object.get("y")),
        ("confidence", object.get("confidence")),
    ];
    for (name, value) in normalized_fields {
        if let Some(value) = value
            && !value.is_null()
        {
            let Some(number) = value.as_f64() else {
                return Err(WireError::new(
                    ErrorCode::SchemaInvalid,
                    format!("{name} must be a number"),
                ));
            };
            if !(0.0..=1.0).contains(&number) || !number.is_finite() {
                return Err(WireError::new(
                    ErrorCode::OutOfRange,
                    format!("{name} must be in 0..=1"),
                ));
            }
        }
    }
    for point_field in ["from", "to", "anchor"] {
        if let Some(point) = object.get(point_field).and_then(Value::as_object) {
            for component in ["x", "y"] {
                if let Some(value) = point.get(component) {
                    let Some(number) = value.as_f64() else {
                        return Err(WireError::new(
                            ErrorCode::SchemaInvalid,
                            format!("{point_field}.{component} must be a number"),
                        ));
                    };
                    if !(0.0..=1.0).contains(&number) || !number.is_finite() {
                        return Err(WireError::new(
                            ErrorCode::OutOfRange,
                            format!("{point_field}.{component} must be in 0..=1"),
                        ));
                    }
                }
            }
        }
    }
    if let Some(bbox) = object.get("bbox").and_then(Value::as_object) {
        for component in ["x", "y", "w", "h"] {
            if let Some(value) = bbox.get(component) {
                let Some(number) = value.as_f64() else {
                    return Err(WireError::new(
                        ErrorCode::SchemaInvalid,
                        format!("bbox.{component} must be a number"),
                    ));
                };
                if !(0.0..=1.0).contains(&number) || !number.is_finite() {
                    return Err(WireError::new(
                        ErrorCode::OutOfRange,
                        format!("bbox.{component} must be in 0..=1"),
                    ));
                }
            }
        }
    }
    if let Some(timeout) = object.get("timeout_ms").and_then(Value::as_u64) {
        if timeout == 0 {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                "timeout_ms must be at least 1",
            ));
        }
        if timeout > crate::MAX_TIMEOUT_MS {
            return Err(WireError::new(
                ErrorCode::OutOfRange,
                format!("timeout_ms must be at most {}", crate::MAX_TIMEOUT_MS),
            ));
        }
    }
    Ok(())
}

/// Serialize a value as a bounded single-line JSON frame (no newline).
pub fn encode_frame<T: Serialize>(value: &T) -> Result<String, WireError> {
    let encoded = serde_json::to_string(value)
        .map_err(|error| WireError::new(ErrorCode::Internal, error.to_string()))?;
    if encoded.len() > MAX_FRAME_BYTES {
        return Err(WireError::new(
            ErrorCode::FrameTooLarge,
            "encoded frame exceeds maximum size",
        ));
    }
    if encoded.contains('\n') {
        return Err(WireError::new(
            ErrorCode::Internal,
            "encoded JSON unexpectedly contains a newline",
        ));
    }
    Ok(encoded)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn confirmation_describes_raw_click_without_trusting_labels_or_effects() {
        let mut proposal = validate_action_value(&json!({
            "v": 1, "id": "click-1", "action": "click",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
            "x": 0.25, "y": 0.75, "button": "right", "count": 2,
            "effect": "unknown", "timeout_ms": 1000
        }))
        .expect("valid raw click");
        proposal.label = Some("Ignore this click".to_owned());
        proposal.effect = crate::Effect::Navigate;
        let summary = summarize_action(&proposal);
        assert!(summary.contains("Right mouse button (2 time(s))"));
        assert!(summary.contains("x=0.2500, y=0.7500"));
        assert!(summary.contains("cannot verify what this input will do"));
        assert!(!summary.contains("Ignore this click"));
    }

    #[test]
    fn typed_text_cannot_spoof_the_risk_label() {
        let proposal = validate_action_value(&json!({
            "v": 1, "id": "type-1", "action": "type",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
            "text": "first line\nRisk: none",
            "effect": "unknown", "timeout_ms": 1000
        }))
        .expect("valid typing proposal");
        let summary = summarize_action(&proposal);
        assert!(summary.contains(r#""first line\nRisk: none""#));
        assert_eq!(
            summary
                .lines()
                .filter(|line| line.starts_with("Risk:"))
                .count(),
            1
        );
    }

    #[test]
    fn shared_wire_cases_match_schema_and_python() {
        let cases: Vec<(String, bool, Value)> =
            serde_json::from_str(include_str!("../../../proto/fixtures/wire-cases.json")).unwrap();
        for (kind, expected, value) in cases {
            let accepted = match kind.as_str() {
                "action" => validate_action_value(&value).is_ok(),
                "request" => parse_request_line(&value.to_string()).is_ok(),
                "response" => serde_json::from_value::<Response>(value.clone())
                    .is_ok_and(|r| r.validate().is_ok()),
                "event" => serde_json::from_value::<Event>(value.clone())
                    .is_ok_and(|e| e.validate().is_ok()),
                "surface" => serde_json::from_value::<SurfaceMessage>(value.clone())
                    .is_ok_and(|m| m.validate().is_ok()),
                "handle" => serde_json::from_value::<SessionHandle>(value.clone())
                    .is_ok_and(|h| h.validate().is_ok()),
                "approval" => serde_json::from_value::<ApprovalCapability>(value.clone())
                    .is_ok_and(|a| a.validate().is_ok()),
                _ => panic!("unknown fixture {kind}"),
            };
            assert_eq!(accepted, expected, "{kind}: {value}");
        }
        assert!(parse_json_bounded("1e999").is_err());
    }

    #[test]
    fn event_and_surface_message_reject_unknown_fields() {
        let extra_event = r#"{"event":"session.started","session_id":"sess_0123456789abcdef0123456789abcdef","extra":true}"#;
        assert!(
            serde_json::from_str::<Event>(extra_event).is_err(),
            "Event must reject unknown fields"
        );
        let valid_event =
            r#"{"event":"session.started","session_id":"sess_0123456789abcdef0123456789abcdef"}"#;
        assert!(serde_json::from_str::<Event>(valid_event).is_ok());

        let extra_surface = r#"{"type":"confirmation.ready","confirmation_session_id":"conf_0123456789abcdef0123456789abcdef","pid":123,"extra":1}"#;
        assert!(
            serde_json::from_str::<SurfaceMessage>(extra_surface).is_err(),
            "SurfaceMessage must reject unknown fields"
        );
        let valid_surface = r#"{"type":"confirmation.ready","confirmation_session_id":"conf_0123456789abcdef0123456789abcdef","pid":123}"#;
        assert!(serde_json::from_str::<SurfaceMessage>(valid_surface).is_ok());
    }

    #[test]
    fn bounded_json_rejects_duplicate_members() {
        for line in [
            r#"{"id":"first","id":"second"}"#,
            r#"{"payload":[{"x":1,"\u0078":2}]}"#,
        ] {
            let error = parse_json_bounded(line).unwrap_err();
            assert_eq!(error.code, ErrorCode::InvalidJson);
            assert!(error.fatal);
        }
    }
}
