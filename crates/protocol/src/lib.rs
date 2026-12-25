//! SkyNet protocol v1 types.

pub mod canonical;
pub mod policy;
pub mod wire;
pub use canonical::{
    CanonicalError, action_hash, canonical_action_bytes, canonical_json_bytes, sha256, sha256_hex,
};
pub use policy::{
    AllowReason, AskReason, BudgetLimit, BudgetSnapshot, ConfirmReason, DenyReason,
    ObservationState, PolicyConfig, PolicyContext, PolicyDecision, PolicyEngine, SessionMode,
    TrustedAdapter,
};
pub use wire::{
    ApprovalCapability, ApprovalChoice, ConfirmationCard, ErrorCode, Event, MAX_FDS_PER_FRAME,
    MAX_FRAME_BYTES, MAX_JSON_DEPTH, Op, Request, Response, ResponseError, SessionBudget,
    SessionHandle, SurfaceMessage, ValidatedPayload, WireError, encode_frame, parse_json_bounded,
    parse_request_line, summarize_action,
};

use std::fmt;

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use serde_json::{Map, Value};

/// Version of the v1 action proposal schema.
pub const SCHEMA_VERSION: u32 = 1;

/// Maximum number of characters accepted in typed or overlay text.
pub const MAX_TEXT_CHARS: usize = 4000;

/// Maximum `wait` duration in milliseconds.
pub const MAX_WAIT_MS: u64 = 5000;

/// Maximum action `timeout_ms` accepted in a v1 proposal.
pub const MAX_TIMEOUT_MS: u64 = 60_000;

/// Maximum absolute scroll delta accepted in a v1 proposal.
pub const MAX_SCROLL_DELTA: f64 = 100.0;

/// Maximum workspace identifier accepted in an expectation predicate.
pub const MAX_WORKSPACE: u32 = u32::MAX;

/// A validation failure for a protocol v1 value.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidationError(String);

impl ValidationError {
    /// Create a validation error with a human-readable message.
    pub fn new(message: impl Into<String>) -> Self {
        Self(message.into())
    }
}

impl fmt::Display for ValidationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ValidationError {}

/// A finite coordinate normalized to `0..=1` inside its observation target.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Normalized(f64);

impl Normalized {
    /// Construct a normalized coordinate, rejecting non-finite and out-of-range values.
    pub fn new(value: f64) -> Result<Self, ValidationError> {
        if !value.is_finite() {
            return Err(ValidationError::new("coordinate must be finite"));
        }
        if !(0.0..=1.0).contains(&value) {
            return Err(ValidationError::new(format!(
                "coordinate {value} is outside 0..=1"
            )));
        }
        Ok(Self(value))
    }

    /// The normalized value.
    pub fn get(self) -> f64 {
        self.0
    }
}

impl Serialize for Normalized {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        serializer.serialize_f64(self.0)
    }
}

impl<'de> Deserialize<'de> for Normalized {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let value = f64::deserialize(deserializer)?;
        Self::new(value).map_err(de::Error::custom)
    }
}

/// A normalized point inside an observation target.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Point {
    pub x: Normalized,
    pub y: Normalized,
}

/// A normalized bounding box inside an observation target.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bbox {
    pub x: Normalized,
    pub y: Normalized,
    pub w: Normalized,
    pub h: Normalized,
}

/// The kind of observation target an action refers to.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TargetKind {
    Window,
    Monitor,
}

// Absent optional fields use serde's default. Explicit null is not a v1 value.
fn present<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::<T>::deserialize(deserializer)?
        .map(Some)
        .ok_or_else(|| de::Error::custom("optional field must be omitted instead of null"))
}

/// Identity of the exact observation target an action refers to.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Target {
    pub kind: TargetKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub address: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub connector: Option<String>,
    pub observation_seq: u64,
}

impl Target {
    /// Validate that the identity fields match the target kind.
    pub fn validate(&self) -> Result<(), ValidationError> {
        match self.kind {
            TargetKind::Window => {
                require_non_empty(self.address.as_deref(), "target.address")?;
                if self.connector.is_some() {
                    return Err(ValidationError::new(
                        "target.connector is not valid for a window target",
                    ));
                }
            }
            TargetKind::Monitor => {
                require_non_empty(self.connector.as_deref(), "target.connector")?;
                if self.address.is_some() {
                    return Err(ValidationError::new(
                        "target.address is not valid for a monitor target",
                    ));
                }
            }
        }
        Ok(())
    }
}

/// The declared effect of a proposal. Raw actions use `Unknown`; only
/// daemon-trusted adapters may declare a verified effect.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Effect {
    Unknown,
    Navigate,
    Launch,
    Focus,
    Workspace,
    Media,
    Send,
    Delete,
    Purchase,
    Upload,
    Share,
    Permission,
    PackageInstall,
}

/// Mouse button accepted by `click`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Button {
    Left,
    Right,
    Middle,
}

/// The supported v1 action operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Action {
    Move,
    Click,
    Scroll,
    Type,
    Key,
    Drag,
    Wait,
    FocusWindow,
    Launch,
    TerminalCommand,
    RunProgram,
    Adapter(String),
    OverlayPoint,
    OverlayCircle,
    OverlayText,
    OverlayClear,
    Stop,
}

impl Action {
    /// Parse a wire action name.
    pub fn parse(raw: &str) -> Result<Self, ValidationError> {
        Ok(match raw {
            "move" => Self::Move,
            "click" => Self::Click,
            "scroll" => Self::Scroll,
            "type" => Self::Type,
            "key" => Self::Key,
            "drag" => Self::Drag,
            "wait" => Self::Wait,
            "focus_window" => Self::FocusWindow,
            "launch" => Self::Launch,
            "terminal.command" => Self::TerminalCommand,
            "run_program" => Self::RunProgram,
            "overlay.point" => Self::OverlayPoint,
            "overlay.circle" => Self::OverlayCircle,
            "overlay.text" => Self::OverlayText,
            "overlay.clear" => Self::OverlayClear,
            "stop" => Self::Stop,
            other => match other.strip_prefix("adapter.") {
                Some(name) if is_adapter_name(name) => Self::Adapter(name.to_owned()),
                _ => return Err(ValidationError::new(format!("unknown action {raw:?}"))),
            },
        })
    }

    /// The canonical wire action name.
    pub fn wire_name(&self) -> String {
        match self {
            Self::Move => "move".to_owned(),
            Self::Click => "click".to_owned(),
            Self::Scroll => "scroll".to_owned(),
            Self::Type => "type".to_owned(),
            Self::Key => "key".to_owned(),
            Self::Drag => "drag".to_owned(),
            Self::Wait => "wait".to_owned(),
            Self::FocusWindow => "focus_window".to_owned(),
            Self::Launch => "launch".to_owned(),
            Self::TerminalCommand => "terminal.command".to_owned(),
            Self::RunProgram => "run_program".to_owned(),
            Self::Adapter(name) => format!("adapter.{name}"),
            Self::OverlayPoint => "overlay.point".to_owned(),
            Self::OverlayCircle => "overlay.circle".to_owned(),
            Self::OverlayText => "overlay.text".to_owned(),
            Self::OverlayClear => "overlay.clear".to_owned(),
            Self::Stop => "stop".to_owned(),
        }
    }

    /// Whether this is an adapter action whose effect is adapter-verified.
    pub fn is_adapter(&self) -> bool {
        matches!(self, Self::Adapter(_))
    }

    fn allowed_fields(&self) -> &'static [&'static str] {
        match self {
            Self::Move => &["x", "y"],
            Self::Click => &["x", "y", "button", "count"],
            Self::Scroll => &["x", "y", "dx", "dy"],
            Self::Type => &["text"],
            Self::Key => &["keys"],
            Self::Drag => &["from", "to", "duration_ms"],
            Self::Wait => &["ms"],
            Self::FocusWindow => &["class", "address"],
            Self::Launch => &["command"],
            Self::TerminalCommand => &["utf8_command_with_enter"],
            Self::RunProgram => &["executable", "argv", "shell"],
            Self::Adapter(_) => &["parameters"],
            Self::OverlayPoint => &["x", "y", "label"],
            Self::OverlayCircle => &["bbox", "label"],
            Self::OverlayText => &["text", "anchor"],
            Self::OverlayClear | Self::Stop => &[],
        }
    }

    fn required_fields(&self) -> &'static [&'static str] {
        match self {
            Self::Move => &["x", "y"],
            Self::Click => &["x", "y", "button", "count"],
            Self::Scroll => &["x", "y", "dx", "dy"],
            Self::Type => &["text"],
            Self::Key => &["keys"],
            Self::Drag => &["from", "to", "duration_ms"],
            Self::Wait => &["ms"],
            Self::FocusWindow => &[],
            Self::Launch => &["command"],
            Self::TerminalCommand => &["utf8_command_with_enter"],
            Self::RunProgram => &["executable", "argv", "shell"],
            Self::Adapter(_) => &["parameters"],
            Self::OverlayPoint => &["x", "y", "label"],
            Self::OverlayCircle => &["bbox", "label"],
            Self::OverlayText => &["text", "anchor"],
            Self::OverlayClear | Self::Stop => &[],
        }
    }
}

fn is_adapter_name(name: &str) -> bool {
    let mut chars = name.chars();
    matches!(chars.next(), Some(first) if first.is_ascii_lowercase())
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

impl Serialize for Action {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        serializer.serialize_str(&self.wire_name())
    }
}

impl<'de> Deserialize<'de> for Action {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let raw = String::deserialize(deserializer)?;
        Self::parse(&raw).map_err(de::Error::custom)
    }
}

/// Machine-checkable post-condition predicates.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Expectation {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub active_window_class: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub title_contains: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub workspace: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub fixture_state: Option<String>,
}

impl Expectation {
    /// Validate that at least one predicate is present and well-formed.
    pub fn validate(&self) -> Result<(), ValidationError> {
        if self.active_window_class.is_none()
            && self.title_contains.is_none()
            && self.workspace.is_none()
            && self.fixture_state.is_none()
        {
            return Err(ValidationError::new(
                "expectation must contain at least one predicate",
            ));
        }
        if let Some(class) = &self.active_window_class {
            require_non_empty(Some(class), "expect.active_window_class")?;
        }
        if let Some(title) = &self.title_contains {
            require_non_empty(Some(title), "expect.title_contains")?;
        }
        if self.workspace == Some(0) {
            return Err(ValidationError::new("expect.workspace must be at least 1"));
        }
        if let Some(state) = &self.fixture_state {
            require_non_empty(Some(state), "expect.fixture_state")?;
        }
        Ok(())
    }
}

/// A schema version 1 action proposal.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActionProposal {
    pub v: u32,
    pub id: String,
    pub action: Action,
    pub target: Target,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub x: Option<Normalized>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub y: Option<Normalized>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub dx: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub dy: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub text: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub keys: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub from: Option<Point>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub to: Option<Point>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub duration_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub class: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub address: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub command: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub executable: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub argv: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub shell: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub utf8_command_with_enter: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub parameters: Option<Map<String, Value>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub bbox: Option<Bbox>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub anchor: Option<Point>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub button: Option<Button>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub count: Option<u32>,
    pub effect: Effect,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub expect: Option<Expectation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde(deserialize_with = "present")]
    pub confidence: Option<Normalized>,
    pub timeout_ms: u64,
}

impl ActionProposal {
    /// Validate the proposal against the protocol invariants.
    pub fn validate(&self) -> Result<(), ValidationError> {
        if self.v != SCHEMA_VERSION {
            return Err(ValidationError::new(format!(
                "v must be {SCHEMA_VERSION}, got {}",
                self.v
            )));
        }
        require_non_empty(Some(&self.id), "id")?;
        self.target.validate()?;
        if let Some(expect) = &self.expect {
            expect.validate()?;
        }
        if self.action.is_adapter() && self.effect == Effect::Unknown {
            return Err(ValidationError::new(
                "adapter actions must declare a verified effect",
            ));
        } else if !self.action.is_adapter() && self.effect != Effect::Unknown {
            return Err(ValidationError::new(
                "non-adapter actions must use effect \"unknown\"",
            ));
        }

        let presence: [(&str, bool); 23] = [
            ("x", self.x.is_some()),
            ("y", self.y.is_some()),
            ("dx", self.dx.is_some()),
            ("dy", self.dy.is_some()),
            ("text", self.text.is_some()),
            ("keys", self.keys.is_some()),
            ("from", self.from.is_some()),
            ("to", self.to.is_some()),
            ("duration_ms", self.duration_ms.is_some()),
            ("ms", self.ms.is_some()),
            ("class", self.class.is_some()),
            ("address", self.address.is_some()),
            ("command", self.command.is_some()),
            ("executable", self.executable.is_some()),
            ("argv", self.argv.is_some()),
            ("shell", self.shell.is_some()),
            (
                "utf8_command_with_enter",
                self.utf8_command_with_enter.is_some(),
            ),
            ("parameters", self.parameters.is_some()),
            ("label", self.label.is_some()),
            ("bbox", self.bbox.is_some()),
            ("anchor", self.anchor.is_some()),
            ("button", self.button.is_some()),
            ("count", self.count.is_some()),
        ];

        let allowed = self.action.allowed_fields();
        for &(name, present) in &presence {
            if present && !allowed.contains(&name) {
                return Err(ValidationError::new(format!(
                    "field {name:?} is not allowed for action {:?}",
                    self.action.wire_name()
                )));
            }
        }
        for &name in self.action.required_fields() {
            let present = presence
                .iter()
                .any(|&(field, is_present)| field == name && is_present);
            if !present {
                return Err(ValidationError::new(format!(
                    "action {:?} requires field {name:?}",
                    self.action.wire_name()
                )));
            }
        }

        if self.timeout_ms == 0 {
            return Err(ValidationError::new("timeout_ms must be at least 1"));
        }
        if self.timeout_ms > MAX_TIMEOUT_MS {
            return Err(ValidationError::new(format!(
                "timeout_ms must be at most {MAX_TIMEOUT_MS}"
            )));
        }
        for (name, value) in [("dx", self.dx), ("dy", self.dy)] {
            if let Some(value) = value {
                if !value.is_finite() {
                    return Err(ValidationError::new(format!("{name} must be finite")));
                }
                if !(-MAX_SCROLL_DELTA..=MAX_SCROLL_DELTA).contains(&value) {
                    return Err(ValidationError::new(format!(
                        "{name} must be at most {MAX_SCROLL_DELTA} in magnitude"
                    )));
                }
            }
        }

        match &self.action {
            Action::Click => {
                if let Some(count) = self.count
                    && !(1..=2).contains(&count)
                {
                    return Err(ValidationError::new("click count must be 1 or 2"));
                }
            }
            Action::Type | Action::OverlayText => {
                if let Some(text) = &self.text {
                    check_text(text, "text")?;
                }
            }
            Action::Key => {
                if let Some(keys) = &self.keys {
                    if keys.is_empty() {
                        return Err(ValidationError::new("keys must not be empty"));
                    }
                    for key in keys {
                        require_non_empty(Some(key), "keys[]")?;
                    }
                }
            }
            Action::Drag => {
                if self.duration_ms == Some(0) {
                    return Err(ValidationError::new("duration_ms must be at least 1"));
                }
            }
            Action::Wait => {
                if let Some(ms) = self.ms
                    && ms > MAX_WAIT_MS
                {
                    return Err(ValidationError::new(format!(
                        "ms must be at most {MAX_WAIT_MS}"
                    )));
                }
            }
            Action::FocusWindow => match (&self.class, &self.address) {
                (Some(class), None) => require_non_empty(Some(class), "class")?,
                (None, Some(address)) => require_non_empty(Some(address), "address")?,
                _ => {
                    return Err(ValidationError::new(
                        "focus_window requires exactly one of class or address",
                    ));
                }
            },
            Action::Launch => require_non_empty(self.command.as_deref(), "command")?,
            Action::TerminalCommand => {
                if let Some(command) = &self.utf8_command_with_enter {
                    check_text(command, "utf8_command_with_enter")?;
                    if command.chars().any(|c| matches!(c, '\r' | '\n' | '\0')) {
                        return Err(ValidationError::new(
                            "utf8_command_with_enter must not contain CR, LF, or NUL",
                        ));
                    }
                }
            }
            Action::RunProgram => {
                require_non_empty(self.executable.as_deref(), "executable")?;
                if self.shell != Some(false) {
                    return Err(ValidationError::new("run_program requires shell: false"));
                }
            }
            Action::Move
            | Action::Scroll
            | Action::Adapter(_)
            | Action::OverlayPoint
            | Action::OverlayCircle
            | Action::OverlayClear
            | Action::Stop => {}
        }
        Ok(())
    }
}

fn require_non_empty(value: Option<&str>, field: &str) -> Result<(), ValidationError> {
    match value {
        Some(text) if !text.is_empty() => Ok(()),
        _ => Err(ValidationError::new(format!(
            "{field} must be a non-empty string"
        ))),
    }
}

fn check_text(text: &str, field: &str) -> Result<(), ValidationError> {
    if text.is_empty() {
        return Err(ValidationError::new(format!(
            "{field} must be a non-empty string"
        )));
    }
    if text.chars().count() > MAX_TEXT_CHARS {
        return Err(ValidationError::new(format!(
            "{field} must be at most {MAX_TEXT_CHARS} characters"
        )));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::path::PathBuf;

    use serde_json::{Value, json};

    use super::*;

    fn repo_path(relative: &str) -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../")
            .join(relative)
    }

    fn read_repo_file(relative: &str) -> String {
        fs::read_to_string(repo_path(relative))
            .unwrap_or_else(|error| panic!("missing test data {relative}: {error}"))
    }

    fn parse_and_validate(json: &str) -> Result<ActionProposal, String> {
        let proposal: ActionProposal =
            serde_json::from_str(json).map_err(|error| error.to_string())?;
        proposal.validate().map_err(|error| error.to_string())?;
        Ok(proposal)
    }

    fn valid_action() -> Value {
        serde_json::from_str(&read_repo_file("proto/fixtures/valid-action.json")).unwrap()
    }

    fn click_with(edit: impl FnOnce(&mut Value)) -> String {
        let mut value = valid_action();
        edit(&mut value);
        value.to_string()
    }

    fn run_program(extra: impl FnOnce(&mut Value)) -> String {
        let mut value = json!({
            "v": 1,
            "id": "a44",
            "action": "run_program",
            "target": {"kind": "window", "address": "0xdef", "observation_seq": 42},
            "executable": "/usr/bin/true",
            "argv": ["--flag", "value"],
            "shell": false,
            "effect": "unknown",
            "timeout_ms": 1000
        });
        extra(&mut value);
        value.to_string()
    }

    #[test]
    fn valid_fixture_is_accepted() {
        let json = read_repo_file("proto/fixtures/valid-action.json");
        assert!(
            parse_and_validate(&json).is_ok(),
            "valid fixture was rejected"
        );
    }

    #[test]
    fn invalid_fixture_is_rejected() {
        let json = read_repo_file("proto/fixtures/invalid-action.json");
        assert!(
            parse_and_validate(&json).is_err(),
            "invalid fixture was accepted"
        );
    }

    #[test]
    fn missing_effect_is_rejected() {
        let json = click_with(|value| {
            value.as_object_mut().unwrap().remove("effect");
        });
        assert!(parse_and_validate(&json).is_err());
    }

    #[test]
    fn out_of_range_coordinates_are_rejected() {
        assert!(parse_and_validate(&click_with(|value| value["x"] = json!(1.5))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["y"] = json!(-0.001))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["confidence"] = json!(1.1))).is_err());
    }

    #[test]
    fn non_finite_numbers_are_rejected() {
        let valid = read_repo_file("proto/fixtures/valid-action.json");
        for (from, to) in [
            ("0.42", "NaN"),
            ("0.42", "Infinity"),
            ("0.42", "-Infinity"),
            ("0.42", "1e400"),
            ("0.82", "1e400"),
        ] {
            let json = valid.replace(from, to);
            assert!(
                parse_and_validate(&json).is_err(),
                "non-finite value {to} was accepted"
            );
        }
    }

    #[test]
    fn extra_keys_are_rejected() {
        let json = click_with(|value| value["unexpected"] = json!(true));
        assert!(parse_and_validate(&json).is_err());
        let nested = click_with(|value| value["target"]["extra"] = json!(1));
        assert!(parse_and_validate(&nested).is_err());
    }

    #[test]
    fn string_typed_numbers_and_booleans_are_rejected() {
        assert!(parse_and_validate(&click_with(|value| value["x"] = json!("0.42"))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["count"] = json!("1"))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["count"] = json!(true))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["x"] = json!(true))).is_err());
        assert!(parse_and_validate(&run_program(|value| value["shell"] = json!("false"))).is_err());
        assert!(parse_and_validate(&run_program(|value| value["shell"] = json!(true))).is_err());
    }

    #[test]
    fn raw_actions_cannot_declare_trusted_effects() {
        for effect in ["send", "navigate", "launch", "focus"] {
            let json = click_with(|value| value["effect"] = json!(effect));
            assert!(
                parse_and_validate(&json).is_err(),
                "raw click accepted effect {effect}"
            );
        }
    }

    #[test]
    fn adapter_actions_require_verified_effect_and_parameters() {
        let adapter = json!({
            "v": 1,
            "id": "a45",
            "action": "adapter.send",
            "target": {"kind": "window", "address": "0xdef", "observation_seq": 43},
            "effect": "send",
            "parameters": {"draft_id": "fixture-17", "recipient": "test@example.invalid"},
            "expect": {"fixture_state": "sent"},
            "timeout_ms": 2000
        });
        assert!(parse_and_validate(&adapter.to_string()).is_ok());

        let mut unknown_effect = adapter.clone();
        unknown_effect["effect"] = json!("unknown");
        assert!(parse_and_validate(&unknown_effect.to_string()).is_err());

        let mut no_parameters = adapter.clone();
        no_parameters.as_object_mut().unwrap().remove("parameters");
        assert!(parse_and_validate(&no_parameters.to_string()).is_err());

        let mut bad_action = adapter;
        bad_action["action"] = json!("adapter.");
        assert!(parse_and_validate(&bad_action.to_string()).is_err());
    }

    #[test]
    fn target_identity_must_match_kind() {
        let window_with_connector = click_with(|value| {
            value["target"] = json!({"kind": "window", "connector": "eDP-1", "observation_seq": 1});
        });
        assert!(parse_and_validate(&window_with_connector).is_err());

        let monitor_with_address = click_with(|value| {
            value["target"] = json!({"kind": "monitor", "address": "0xabc", "observation_seq": 1});
        });
        assert!(parse_and_validate(&monitor_with_address).is_err());

        let monitor = click_with(|value| {
            value["target"] =
                json!({"kind": "monitor", "connector": "eDP-1", "observation_seq": 1});
        });
        assert!(parse_and_validate(&monitor).is_ok());
    }

    #[test]
    fn schema_version_must_be_one() {
        assert!(parse_and_validate(&click_with(|value| value["v"] = json!(2))).is_err());
        assert!(parse_and_validate(&click_with(|value| value["v"] = json!("1"))).is_err());
    }

    #[test]
    fn schema_document_is_valid_json() {
        let raw = read_repo_file("proto/v1/action.schema.json");
        let schema: Value = serde_json::from_str(&raw).unwrap_or_else(|error| {
            panic!("proto/v1/action.schema.json is not valid JSON: {error}")
        });
        assert_eq!(
            schema["$schema"],
            "https://json-schema.org/draft/2020-12/schema"
        );
    }

    #[test]
    fn timeout_ms_and_scroll_deltas_are_bounded() {
        let huge_timeout = click_with(|value| value["timeout_ms"] = json!(u64::MAX));
        assert!(parse_and_validate(&huge_timeout).is_err());
        let over_cap_timeout = click_with(|value| value["timeout_ms"] = json!(60_001));
        assert!(parse_and_validate(&over_cap_timeout).is_err());
        let at_cap_timeout = click_with(|value| value["timeout_ms"] = json!(60_000));
        assert!(parse_and_validate(&at_cap_timeout).is_ok());

        for (dx, dy) in [(1e308, 0.0), (0.0, -1e308), (100.1, 0.0), (0.0, -100.1)] {
            let scroll = json!({
                "v": 1,
                "id": "s1",
                "action": "scroll",
                "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
                "x": 0.5,
                "y": 0.5,
                "dx": dx,
                "dy": dy,
                "effect": "unknown",
                "timeout_ms": 1000
            });
            assert!(
                parse_and_validate(&scroll.to_string()).is_err(),
                "expected scroll ({dx}, {dy}) to be rejected"
            );
        }
        let valid_scroll = json!({
            "v": 1,
            "id": "s2",
            "action": "scroll",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
            "x": 0.5,
            "y": 0.5,
            "dx": -100.0,
            "dy": 100.0,
            "effect": "unknown",
            "timeout_ms": 1000
        });
        assert!(parse_and_validate(&valid_scroll.to_string()).is_ok());
    }
}
