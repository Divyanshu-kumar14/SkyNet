//! Daemon-authoritative policy evaluation.
//!
//! Evaluation follows the safety contract's fixed order: schema, allowlist,
//! budget, session state, deny rules, confirm rules, unknown raw input,
//! target/freshness, and finally adapter-verified routine allowance. Model
//! labels and confidence are never treated as trusted effect metadata.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{
    Action, ActionProposal, Effect, Target,
    wire::{ErrorCode, Op, SessionBudget, validate_action_value},
};

/// Session policy mode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum SessionMode {
    /// Every action outside a small trusted set requires confirmation.
    Strict,
    /// Trusted adapter-verified routine actions may run automatically.
    #[default]
    Balanced,
    /// Like balanced for verified routines; raw input still confirm-or-deny.
    Permissive,
}

impl SessionMode {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Strict => "strict",
            Self::Balanced => "balanced",
            Self::Permissive => "permissive",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "strict" => Some(Self::Strict),
            "balanced" => Some(Self::Balanced),
            "permissive" => Some(Self::Permissive),
            _ => None,
        }
    }
}

/// Why an action was allowed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AllowReason {
    /// `wait`, `overlay.*`, or `stop` has no consequential side effect.
    DaemonLocalNoEffect,
    /// A daemon-trusted adapter verified a routine effect.
    RoutineAdapterVerified,
    /// Explicit app delegation and a daemon-verified pointer target.
    DelegatedAtspiPointer,
}

/// Why an action needs explicit user confirmation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConfirmReason {
    /// Strict mode requires confirmation for actions outside the trusted set.
    StrictModeRequiresConfirmation,
    /// The daemon-trusted effect is consequential or hard to reverse.
    TrustedEffectNeedsApproval,
    /// Raw input has `effect: "unknown"` and is never automatically allowed.
    UnknownRawInput,
    /// A non-adapter action has no daemon-verified effect.
    UnverifiedEffect,
    /// The target is not in the session's allowed target set.
    TargetNotAllowed,
}

/// Which cumulative budget was exhausted.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BudgetLimit {
    Steps,
    Seconds,
    CloudCalls,
    ActionRate,
    ConsecutiveFailures,
    TypedChars,
}

/// Why an action was denied.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DenyReason {
    /// The proposal failed schema validation with the given wire error code.
    SchemaInvalid(ErrorCode),
    /// The request operation is not allowlisted.
    OpNotAllowed,
    /// The action is not allowlisted.
    ActionNotAllowed,
    /// A cumulative session budget is exhausted.
    BudgetExhausted(BudgetLimit),
    /// The typed text exceeds the per-action character budget.
    TypedCharsBudgetExceeded,
    /// No acting session is active.
    SessionNotActive,
    /// A named unconditional default-deny rule matched.
    DefaultDenyRule(String),
    /// A real terminal or an unsupported fixture command.
    TerminalCommandDenied,
    /// Typed text matches a credential/secret export pattern.
    CredentialExport,
    /// A command or executable matches an unconditional dangerous pattern.
    DangerousCommand,
    /// The trusted effect is on the deny list.
    EffectDenied(Effect),
    /// The adapter is not daemon-trusted.
    UnknownAdapter,
    /// The declared effect label disagrees with the daemon-trusted adapter.
    EffectLabelRejected,
    /// The executable is not allowlisted for `run_program`.
    ExecutableNotAllowlisted,
    /// The command is not allowlisted for `launch`.
    CommandNotAllowlisted,
    /// The action refers to a stale observation or changed target.
    StaleTarget,
    /// The target is not allowed in strict mode.
    TargetNotAllowed,
    /// A payload mutation control field carried an out-of-range value.
    OutOfRange,
}

/// Why the agent should ask the user a question instead of acting.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AskReason {
    /// The intent is ambiguous and needs a user decision.
    AmbiguousUserIntent,
    /// The model reported uncertainty.
    ModelUnsure,
}

/// Typed policy decision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "decision", rename_all = "snake_case")]
pub enum PolicyDecision {
    Allow { reason: AllowReason },
    Confirm { reason: ConfirmReason },
    Deny { reason: DenyReason },
    Ask { reason: AskReason },
}

impl PolicyDecision {
    pub const fn allow(reason: AllowReason) -> Self {
        Self::Allow { reason }
    }

    pub const fn confirm(reason: ConfirmReason) -> Self {
        Self::Confirm { reason }
    }

    pub const fn deny(reason: DenyReason) -> Self {
        Self::Deny { reason }
    }

    pub const fn ask(reason: AskReason) -> Self {
        Self::Ask { reason }
    }

    pub const fn is_allow(&self) -> bool {
        matches!(self, Self::Allow { .. })
    }

    pub const fn is_confirm(&self) -> bool {
        matches!(self, Self::Confirm { .. })
    }

    pub const fn is_deny(&self) -> bool {
        matches!(self, Self::Deny { .. })
    }

    pub const fn is_ask(&self) -> bool {
        matches!(self, Self::Ask { .. })
    }
}

/// Point-in-time daemon budget accounting for one session.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetSnapshot {
    pub max_steps: u64,
    pub steps_used: u64,
    pub max_seconds: u64,
    pub elapsed_seconds: u64,
    pub max_cloud_calls: u64,
    pub cloud_calls_used: u64,
    pub action_rate_per_s: u64,
    pub actions_last_second: u64,
    pub max_consecutive_failures: u64,
    pub consecutive_failures: u64,
    pub max_typed_chars_per_action: u64,
}

impl BudgetSnapshot {
    pub fn from_budget(budget: &SessionBudget) -> Self {
        Self {
            max_steps: budget.max_steps,
            steps_used: 0,
            max_seconds: budget.max_seconds,
            elapsed_seconds: 0,
            max_cloud_calls: budget.max_cloud_calls,
            cloud_calls_used: 0,
            action_rate_per_s: budget.action_rate_per_s,
            actions_last_second: 0,
            max_consecutive_failures: budget.max_consecutive_failures,
            consecutive_failures: 0,
            max_typed_chars_per_action: budget.max_typed_chars_per_action,
        }
    }

    pub fn with_budget_limit(budget: &SessionBudget) -> Self {
        Self::from_budget(budget)
    }

    /// Return the first exhausted cumulative limit, if any.
    pub fn exhausted(&self) -> Option<BudgetLimit> {
        if self.steps_used >= self.max_steps {
            Some(BudgetLimit::Steps)
        } else if self.elapsed_seconds >= self.max_seconds {
            Some(BudgetLimit::Seconds)
        } else if self.cloud_calls_used >= self.max_cloud_calls && self.max_cloud_calls > 0 {
            Some(BudgetLimit::CloudCalls)
        } else if self.actions_last_second >= self.action_rate_per_s {
            Some(BudgetLimit::ActionRate)
        } else if self.consecutive_failures >= self.max_consecutive_failures {
            Some(BudgetLimit::ConsecutiveFailures)
        } else {
            None
        }
    }

    pub fn has_capacity(&self) -> bool {
        self.exhausted().is_none()
    }
}

/// The daemon's latest observation for the current target.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObservationState {
    pub target: Target,
    pub seq: u64,
}

impl ObservationState {
    pub fn new(target: Target) -> Self {
        let seq = target.observation_seq;
        Self { target, seq }
    }

    /// Whether a proposal's target identity and observation sequence are fresh.
    pub fn is_fresh_for(&self, target: &Target) -> bool {
        self.seq == target.observation_seq && self.target == *target
    }
}

/// A daemon-registered adapter implementation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrustedAdapter {
    /// Canonical effect the daemon's adapter actually performs.
    pub effect: Effect,
    /// Whether this adapter operation is routine and reversible.
    pub routine: bool,
}

impl TrustedAdapter {
    pub const fn routine(effect: Effect) -> Self {
        Self {
            effect,
            routine: true,
        }
    }

    pub const fn consequential(effect: Effect) -> Self {
        Self {
            effect,
            routine: false,
        }
    }
}

/// Policy configuration. Defaults are deny-by-default for raw input and all
/// unverified effects.
#[derive(Debug, Clone)]
pub struct PolicyConfig {
    /// Request operations the server accepts.
    pub allowed_ops: Vec<Op>,
    /// Optional action wire name allowlist; `None` permits all schema-known
    /// action names (unconditional denies still apply).
    pub allowed_actions: Option<BTreeSet<String>>,
    /// Daemon-owned adapter trust registry keyed by adapter name without the
    /// `adapter.` prefix.
    pub trusted_adapters: BTreeMap<String, TrustedAdapter>,
    /// Allowlisted `launch` keys.
    pub allowed_commands: BTreeSet<String>,
    /// Allowlisted absolute executables for `run_program`.
    pub allowed_executables: BTreeSet<String>,
    /// Exact argument vectors. An executable without a template takes no arguments.
    pub program_argv: BTreeMap<String, Vec<String>>,
    /// Only the fixed grim output template may write here.
    pub screenshot_dir: Option<std::path::PathBuf>,
    /// Enabled exclusively by the daemon's isolated fixture configuration.
    pub restricted_terminal: Option<std::path::PathBuf>,
    /// Optional target address/connector allowlist.
    pub allowed_targets: Option<BTreeSet<String>>,
    /// Effects that always require confirmation when verified by an adapter.
    pub confirm_effects: Vec<Effect>,
    /// Effects that are unconditionally denied.
    pub deny_effects: Vec<Effect>,
}

impl Default for PolicyConfig {
    fn default() -> Self {
        Self {
            allowed_ops: Op::ALL.to_vec(),
            allowed_actions: None,
            trusted_adapters: BTreeMap::new(),
            allowed_commands: BTreeSet::new(),
            allowed_executables: BTreeSet::new(),
            program_argv: BTreeMap::new(),
            screenshot_dir: None,
            restricted_terminal: None,
            allowed_targets: None,
            confirm_effects: vec![
                Effect::Send,
                Effect::Delete,
                Effect::Purchase,
                Effect::Upload,
                Effect::Share,
                Effect::Permission,
                Effect::PackageInstall,
            ],
            deny_effects: Vec::new(),
        }
    }
}

impl PolicyConfig {
    /// Register a daemon-trusted adapter and its canonical effect.
    pub fn trust_adapter(mut self, name: impl Into<String>, adapter: TrustedAdapter) -> Self {
        self.trusted_adapters.insert(name.into(), adapter);
        self
    }

    pub fn allow_command(mut self, command: impl Into<String>) -> Self {
        self.allowed_commands.insert(command.into());
        self
    }

    pub fn allow_executable(mut self, executable: impl Into<String>) -> Self {
        self.allowed_executables.insert(executable.into());
        self
    }

    pub fn permits_program(&self, executable: &str, argv: &[String], target: &Target) -> bool {
        if !self.allowed_executables.contains(executable)
            || executable.contains(' ')
            || argv.iter().any(|arg| arg.contains(' '))
            || is_dangerous_program(executable, argv)
            || !std::path::Path::new(executable).is_absolute()
        {
            return false;
        }
        if executable != "/usr/bin/grim" {
            return self
                .program_argv
                .get(executable)
                .map_or(argv.is_empty(), |args| args == argv);
        }
        let Some(dir) = &self.screenshot_dir else {
            return false;
        };
        let [flag, output, path] = argv else {
            return false;
        };
        let Some(name) = std::path::Path::new(path)
            .file_name()
            .and_then(|s| s.to_str())
        else {
            return false;
        };
        flag == "-o"
            && is_safe_identifier(output)
            && !output.starts_with('-')
            && target
                .connector
                .as_ref()
                .is_none_or(|connector| connector == output)
            && dir.is_absolute()
            && dir.join(name).as_os_str() == path.as_str()
            && name.ends_with(".png")
            && !name.starts_with('.')
            && name.len() <= 255
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'))
    }

    pub fn allow_target(mut self, target: impl Into<String>) -> Self {
        self.allowed_targets
            .get_or_insert_with(BTreeSet::new)
            .insert(target.into());
        self
    }
}

/// Evaluation context for one session and observation.
#[derive(Debug, Clone)]
pub struct PolicyContext<'a> {
    pub mode: SessionMode,
    pub session_acting: bool,
    pub budget: BudgetSnapshot,
    pub observation: Option<&'a ObservationState>,
}

impl<'a> PolicyContext<'a> {
    pub fn new(
        mode: SessionMode,
        session_acting: bool,
        budget: BudgetSnapshot,
        observation: Option<&'a ObservationState>,
    ) -> Self {
        Self {
            mode,
            session_acting,
            budget,
            observation,
        }
    }
}

/// Stateless policy engine implementing the fixed safety evaluation order.
#[derive(Debug, Clone)]
pub struct PolicyEngine {
    config: PolicyConfig,
}

impl PolicyEngine {
    pub fn new(config: PolicyConfig) -> Self {
        Self { config }
    }

    pub fn config(&self) -> &PolicyConfig {
        &self.config
    }

    /// Evaluate a request operation against the allowlist.
    pub fn evaluate_op(&self, op: Op) -> PolicyDecision {
        if self.config.allowed_ops.contains(&op) {
            PolicyDecision::allow(AllowReason::DaemonLocalNoEffect)
        } else {
            PolicyDecision::deny(DenyReason::OpNotAllowed)
        }
    }

    /// Validate a raw JSON proposal value and evaluate it in contract order.
    pub fn evaluate_json(&self, value: &Value, context: &PolicyContext<'_>) -> PolicyDecision {
        match validate_action_value(value) {
            Ok(proposal) => self.evaluate_proposal(&proposal, context),
            Err(error) => PolicyDecision::deny(DenyReason::SchemaInvalid(error.code)),
        }
    }

    /// Evaluate a schema-valid action proposal in the fixed policy order.
    pub fn evaluate_proposal(
        &self,
        proposal: &ActionProposal,
        context: &PolicyContext<'_>,
    ) -> PolicyDecision {
        // 1. Schema valid?
        if let Err(error) = proposal.validate() {
            let code = if error.to_string().contains("must be at most")
                || error.to_string().contains("outside 0..=1")
                || error.to_string().contains("must be at least")
                || error.to_string().contains("must be 1 or 2")
            {
                ErrorCode::OutOfRange
            } else {
                ErrorCode::SchemaInvalid
            };
            return PolicyDecision::deny(DenyReason::SchemaInvalid(code));
        }

        // 2. Action allowlist?
        let wire_name = proposal.action.wire_name();
        if let Some(allowed) = &self.config.allowed_actions
            && !allowed.contains(&wire_name)
        {
            if proposal.action == Action::TerminalCommand
                && self.config.restricted_terminal.is_none()
            {
                return PolicyDecision::deny(DenyReason::TerminalCommandDenied);
            }
            return PolicyDecision::deny(DenyReason::ActionNotAllowed);
        }

        // 3. Budget available? (including per-action typed character budget)
        if let Some(limit) = context.budget.exhausted() {
            return PolicyDecision::deny(DenyReason::BudgetExhausted(limit));
        }
        if let Some(text) = typed_text(proposal) {
            let characters = text.chars().count() as u64;
            if characters > context.budget.max_typed_chars_per_action {
                return PolicyDecision::deny(DenyReason::TypedCharsBudgetExceeded);
            }
        }

        // 4. Session acting?
        if !context.session_acting {
            return PolicyDecision::deny(DenyReason::SessionNotActive);
        }

        // 5. Deny rules (first match wins).
        if let Some(reason) = self.deny_rule(proposal) {
            return PolicyDecision::deny(reason);
        }

        let verified_adapter = match &proposal.action {
            Action::Adapter(name) => match self.config.trusted_adapters.get(name) {
                Some(adapter) => {
                    if adapter.effect != proposal.effect {
                        return PolicyDecision::deny(DenyReason::EffectLabelRejected);
                    }
                    if self.config.deny_effects.contains(&adapter.effect) {
                        return PolicyDecision::deny(DenyReason::EffectDenied(adapter.effect));
                    }
                    if let Err(reason) = validate_adapter_parameters(
                        name,
                        adapter.effect,
                        proposal.parameters.as_ref(),
                        &self.config,
                    ) {
                        return PolicyDecision::deny(reason);
                    }
                    Some(adapter)
                }
                None => return PolicyDecision::deny(DenyReason::UnknownAdapter),
            },
            _ => None,
        };

        // 6–7. Classify the approval requirement using daemon metadata only.
        // Defer the prompt until the target checks have passed.
        let confirmation = match verified_adapter {
            Some(adapter)
                if !adapter.routine
                    || matches!(
                        adapter.effect,
                        Effect::Send
                            | Effect::Delete
                            | Effect::Upload
                            | Effect::Permission
                            | Effect::PackageInstall
                    )
                    || self.config.confirm_effects.contains(&adapter.effect) =>
            {
                Some(ConfirmReason::TrustedEffectNeedsApproval)
            }
            Some(_) if context.mode == SessionMode::Strict => {
                Some(ConfirmReason::StrictModeRequiresConfirmation)
            }
            None if is_raw_input(&proposal.action) => Some(ConfirmReason::UnknownRawInput),
            None if !is_daemon_local(&proposal.action) => Some(ConfirmReason::UnverifiedEffect),
            _ => None,
        };

        // 8. Target fresh? Stale non-daemon-local targets fail closed before any
        // confirmation prompt.
        if !is_daemon_local(&proposal.action) {
            let fresh = context
                .observation
                .is_some_and(|observation| observation.is_fresh_for(&proposal.target));
            if !fresh {
                return PolicyDecision::deny(DenyReason::StaleTarget);
            }
        }

        // 9. Target allowed? Strict mode denies a disallowed target.
        if !matches!(proposal.action, Action::Stop | Action::Wait)
            && let Some(allowed_targets) = &self.config.allowed_targets
        {
            let identity = target_identity(&proposal.target);
            if !allowed_targets.iter().any(|allowed| allowed == identity) {
                return if context.mode == SessionMode::Strict {
                    PolicyDecision::deny(DenyReason::TargetNotAllowed)
                } else {
                    PolicyDecision::confirm(ConfirmReason::TargetNotAllowed)
                };
            }
        }

        if let Some(reason) = confirmation {
            return PolicyDecision::confirm(reason);
        }

        // 10. Only daemon-verified routine adapters or local no-effect actions remain.
        if verified_adapter.is_some_and(|adapter| adapter.routine) {
            return PolicyDecision::allow(AllowReason::RoutineAdapterVerified);
        }
        if is_daemon_local(&proposal.action) {
            return PolicyDecision::allow(AllowReason::DaemonLocalNoEffect);
        }

        // Fail closed: anything not explicitly allowed above is denied.
        PolicyDecision::deny(DenyReason::DefaultDenyRule(
            "no matching allow rule".to_owned(),
        ))
    }

    fn deny_rule(&self, proposal: &ActionProposal) -> Option<DenyReason> {
        match &proposal.action {
            Action::TerminalCommand => {
                let command = proposal
                    .utf8_command_with_enter
                    .as_deref()
                    .unwrap_or_default();
                if self.config.restricted_terminal.is_none()
                    || proposal.target.address.is_none()
                    || !restricted_command(command)
                {
                    Some(DenyReason::TerminalCommandDenied)
                } else if contains_credential_pattern(command) {
                    Some(DenyReason::CredentialExport)
                } else {
                    None
                }
            }
            Action::Type => proposal
                .text
                .as_deref()
                .filter(|text| contains_credential_pattern(text))
                .map(|_| DenyReason::CredentialExport),
            Action::Launch => {
                let Some(command) = proposal.command.as_deref() else {
                    return Some(DenyReason::SchemaInvalid(ErrorCode::SchemaInvalid));
                };
                if is_dangerous_command(command) {
                    return Some(DenyReason::DangerousCommand);
                }
                if !self.config.allowed_commands.contains(command) {
                    return Some(DenyReason::CommandNotAllowlisted);
                }
                None
            }
            Action::RunProgram => {
                let Some(executable) = proposal.executable.as_deref() else {
                    return Some(DenyReason::SchemaInvalid(ErrorCode::SchemaInvalid));
                };
                if proposal.shell != Some(false) {
                    return Some(DenyReason::SchemaInvalid(ErrorCode::SchemaInvalid));
                }
                let argv = proposal.argv.as_deref().unwrap_or(&[]);
                if is_dangerous_program(executable, argv) {
                    return Some(DenyReason::DangerousCommand);
                }
                if !self
                    .config
                    .permits_program(executable, argv, &proposal.target)
                {
                    return Some(DenyReason::ExecutableNotAllowlisted);
                }
                None
            }
            _ => None,
        }
    }
}

/// Grammar of the private one-shot fixture. No expansion, quoting or shell.
pub fn restricted_command(command: &str) -> bool {
    matches!(command, "help" | "status")
        || command.strip_prefix("echo ").is_some_and(|text| {
            !text.trim().is_empty()
                && text.len() <= 256
                && text
                    .chars()
                    .all(|c| c.is_alphanumeric() || matches!(c, ' ' | '.' | '-' | '_'))
        })
}

fn is_raw_input(action: &Action) -> bool {
    matches!(
        action,
        Action::Move | Action::Click | Action::Scroll | Action::Type | Action::Key | Action::Drag
    )
}

fn is_daemon_local(action: &Action) -> bool {
    matches!(
        action,
        Action::Wait
            | Action::OverlayPoint
            | Action::OverlayCircle
            | Action::OverlayText
            | Action::Stop
            | Action::OverlayClear
    )
}

fn typed_text(proposal: &ActionProposal) -> Option<&str> {
    match proposal.action {
        Action::Type => proposal.text.as_deref(),
        Action::TerminalCommand => proposal.utf8_command_with_enter.as_deref(),
        _ => None,
    }
}

fn target_identity(target: &Target) -> &str {
    target
        .address
        .as_deref()
        .or(target.connector.as_deref())
        .unwrap_or("")
}

fn contains_sk_key_pattern(normalized: &str) -> bool {
    let bytes = normalized.as_bytes();
    let mut idx = 0;
    while idx + 3 <= bytes.len() {
        let Some(rel) = normalized[idx..].find("sk-") else {
            break;
        };
        let pos = idx + rel;
        let left_ok = pos == 0 || !bytes[pos - 1].is_ascii_alphanumeric();
        let tail_len = bytes[pos + 3..]
            .iter()
            .take_while(|b| b.is_ascii_alphanumeric() || **b == b'_' || **b == b'-')
            .count();
        if left_ok && tail_len >= 6 {
            return true;
        }
        idx = pos + 3;
    }
    false
}

fn contains_credential_pattern(text: &str) -> bool {
    let normalized = text.to_ascii_lowercase();
    normalized.contains("-----begin") && normalized.contains("private key")
        || contains_sk_key_pattern(&normalized)
        || normalized.contains("ghp_")
        || normalized.contains("password=")
        || normalized.contains("api_key=")
        || normalized.contains("bearer ")
}

/// Programs denied by basename for both `launch` commands and `run_program` executables.
const DANGEROUS_PROGRAMS: [&str; 18] = [
    "sh",
    "bash",
    "zsh",
    "dash",
    "fish",
    "ksh",
    "sudo",
    "su",
    "pkexec",
    "doas",
    "mkfs",
    "dd",
    "fdisk",
    "parted",
    "wipefs",
    "shred",
    "grub-install",
    "efibootmgr",
];

fn is_dangerous_command(command: &str) -> bool {
    let normalized = command.trim().to_ascii_lowercase();
    let first = normalized
        .split_whitespace()
        .next()
        .unwrap_or_default()
        .trim_end_matches(';');
    let basename = first.rsplit('/').next().unwrap_or(first);
    if DANGEROUS_PROGRAMS.contains(&basename) {
        return true;
    }
    if normalized.contains("rm -rf /")
        || normalized.contains("rm -fr /")
        || normalized.contains("rm -rf ~")
        || normalized.contains("rm -rf $home")
        || normalized.contains("chmod 777 /")
        || (normalized.contains("curl") && normalized.contains("| sh"))
        || (normalized.contains("curl") && normalized.contains("| bash"))
        || (normalized.contains("wget") && normalized.contains("| bash"))
        || (normalized.contains("wget") && normalized.contains("| sh"))
    {
        return true;
    }
    false
}

pub fn is_dangerous_program(executable: &str, argv: &[String]) -> bool {
    let basename = executable.rsplit('/').next().unwrap_or(executable);
    if DANGEROUS_PROGRAMS.contains(&basename) {
        return true;
    }
    if basename == "rm" {
        let recursive = argv.iter().any(|arg| {
            let arg = arg.trim_start_matches('-');
            arg.contains('r') || arg.contains('R')
        });
        let force = argv.iter().any(|arg| {
            let arg = arg.trim_start_matches('-');
            arg.contains('f')
        });
        let dangerous_target = argv
            .iter()
            .any(|arg| !arg.starts_with('-') && is_dangerous_delete_path(arg));
        if recursive && force && dangerous_target {
            return true;
        }
    }
    false
}

/// Validate canonical parameters for daemon-trusted adapters.
///
/// Unrecognized keys or values fail closed (`DenyReason`) before any
/// confirmation card is presented.
pub fn validate_adapter_parameters(
    adapter_name: &str,
    effect: Effect,
    parameters: Option<&serde_json::Map<String, Value>>,
    config: &PolicyConfig,
) -> Result<(), DenyReason> {
    let Some(map) = parameters else {
        return Err(DenyReason::DefaultDenyRule(format!(
            "invalid_{adapter_name}_parameters"
        )));
    };
    let reject = |detail: &str| DenyReason::DefaultDenyRule(detail.to_owned());
    let non_empty_safe_str = |key: &str, max_len: usize| -> Result<&str, DenyReason> {
        let Some(text) = map.get(key).and_then(Value::as_str) else {
            return Err(reject(&format!("invalid_{adapter_name}_parameters")));
        };
        if text.is_empty()
            || text.len() > max_len
            || text.trim() != text
            || text.chars().any(|c| {
                c.is_control() || matches!(c, '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
            })
        {
            return Err(reject(&format!("invalid_{adapter_name}_parameters")));
        }
        Ok(text)
    };
    let only_keys = |allowed: &[&str]| -> Result<(), DenyReason> {
        if map.keys().any(|key| !allowed.contains(&key.as_str())) {
            return Err(reject(&format!("invalid_{adapter_name}_parameters")));
        }
        Ok(())
    };

    match effect {
        Effect::Permission => {
            only_keys(&["scope", "subject", "action"])?;
            let scope = non_empty_safe_str("scope", 64)?;
            let subject = non_empty_safe_str("subject", 128)?;
            let action = non_empty_safe_str("action", 32)?;
            if !matches!(
                scope,
                "app" | "workspace" | "clipboard" | "mic" | "camera" | "notifications"
            ) {
                return Err(reject("invalid_permission_parameters"));
            }
            if !matches!(action, "grant" | "revoke") {
                return Err(reject("invalid_permission_parameters"));
            }
            if !is_safe_identifier(subject)
                || subject.eq_ignore_ascii_case("root")
                || subject.eq_ignore_ascii_case("sudoers")
                || subject.eq_ignore_ascii_case("wheel")
            {
                return Err(reject("invalid_permission_parameters"));
            }
            Ok(())
        }
        Effect::PackageInstall => {
            only_keys(&["manager", "operation", "package"])?;
            let manager = non_empty_safe_str("manager", 32)?;
            let operation = non_empty_safe_str("operation", 32)?;
            let package = non_empty_safe_str("package", 128)?;
            if !matches!(manager, "pacman" | "flatpak") {
                return Err(reject("invalid_package_install_parameters"));
            }
            if !matches!(operation, "install" | "remove") {
                return Err(reject("invalid_package_install_parameters"));
            }
            if !is_safe_package_name(package) {
                return Err(reject("invalid_package_install_parameters"));
            }
            Ok(())
        }
        Effect::Delete => {
            only_keys(&["path", "mode"])?;
            let path = non_empty_safe_str("path", 512)?;
            if let Some(mode_val) = map.get("mode")
                && mode_val.as_str() != Some("trash")
            {
                return Err(reject("invalid_delete_mode"));
            }
            if is_dangerous_delete_path(path) {
                return Err(reject("mass_deletion_denied"));
            }
            Ok(())
        }
        Effect::Send => {
            only_keys(&["draft_id", "recipient"])?;
            let _ = non_empty_safe_str("draft_id", 128)?;
            let _ = non_empty_safe_str("recipient", 256)?;
            Ok(())
        }
        Effect::Launch => {
            only_keys(&["command", "workspace"])?;
            let command = non_empty_safe_str("command", 128)?;
            if is_dangerous_command(command) {
                return Err(DenyReason::DangerousCommand);
            }
            if !config.allowed_commands.contains(command) {
                return Err(DenyReason::CommandNotAllowlisted);
            }
            if let Some(ws) = map.get("workspace") {
                let Some(ws_num) = ws.as_u64() else {
                    return Err(reject("invalid_launch_parameters"));
                };
                if ws_num == 0 || ws_num > u64::from(u32::MAX) {
                    return Err(reject("invalid_launch_parameters"));
                }
            }
            Ok(())
        }
        Effect::Workspace => {
            only_keys(&["workspace", "address", "class"])?;
            let Some(ws_num) = map.get("workspace").and_then(Value::as_u64) else {
                return Err(reject("invalid_workspace_parameters"));
            };
            if ws_num == 0 || ws_num > u64::from(u32::MAX) {
                return Err(reject("invalid_workspace_parameters"));
            }
            if map.contains_key("address") && map.contains_key("class") {
                return Err(reject("invalid_workspace_parameters"));
            }
            if map.get("address").is_some() {
                let address = non_empty_safe_str("address", 64)?;
                if !is_safe_identifier(address) {
                    return Err(reject("invalid_workspace_parameters"));
                }
            }
            if map.get("class").is_some() {
                let class_name = non_empty_safe_str("class", 128)?;
                if !is_safe_identifier(class_name) {
                    return Err(reject("invalid_workspace_parameters"));
                }
            }
            Ok(())
        }
        Effect::Focus => {
            only_keys(&["address", "class"])?;
            let has_addr = map.get("address").is_some();
            let has_class = map.get("class").is_some();
            if has_addr == has_class {
                return Err(reject("invalid_focus_parameters"));
            }
            if has_addr {
                let address = non_empty_safe_str("address", 64)?;
                if !is_safe_identifier(address) {
                    return Err(reject("invalid_focus_parameters"));
                }
            } else {
                let class_name = non_empty_safe_str("class", 128)?;
                if !is_safe_identifier(class_name) {
                    return Err(reject("invalid_focus_parameters"));
                }
            }
            Ok(())
        }
        Effect::Media => {
            only_keys(&["kind", "action", "player", "percent", "delta", "sink"])?;
            let kind = non_empty_safe_str("kind", 32)?;
            let action = non_empty_safe_str("action", 32)?;
            match kind {
                "transport" => {
                    if !matches!(
                        action,
                        "play" | "pause" | "play_pause" | "next" | "previous" | "stop"
                    ) {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if map.get("percent").is_some()
                        || map.get("delta").is_some()
                        || map.get("sink").is_some()
                    {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if map.get("player").is_some() {
                        let player = non_empty_safe_str("player", 128)?;
                        if !is_safe_identifier(player) || player.contains(':') {
                            return Err(reject("invalid_media_parameters"));
                        }
                    }
                }
                "volume" => {
                    if !matches!(action, "set" | "adjust" | "mute" | "unmute" | "toggle_mute") {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if map.get("player").is_some() {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if (action == "set" && map.contains_key("delta"))
                        || (action == "adjust" && map.contains_key("percent"))
                    {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if action == "set" {
                        let Some(pct) = map.get("percent").and_then(Value::as_u64) else {
                            return Err(reject("invalid_media_parameters"));
                        };
                        if pct > 150 {
                            return Err(reject("invalid_media_parameters"));
                        }
                    } else if action == "adjust" {
                        let Some(delta) = map.get("delta").and_then(Value::as_i64) else {
                            return Err(reject("invalid_media_parameters"));
                        };
                        if !(-100..=100).contains(&delta) {
                            return Err(reject("invalid_media_parameters"));
                        }
                    } else if map.get("percent").is_some() || map.get("delta").is_some() {
                        return Err(reject("invalid_media_parameters"));
                    }
                    if map.get("sink").is_some() {
                        let sink = non_empty_safe_str("sink", 64)?;
                        if !matches!(sink, "@DEFAULT_AUDIO_SINK@" | "@DEFAULT_SINK@") {
                            return Err(reject("invalid_media_parameters"));
                        }
                    }
                }
                _ => return Err(reject("invalid_media_parameters")),
            }
            Ok(())
        }
        Effect::Navigate => {
            only_keys(&["url"])?;
            if !map.is_empty() {
                let url = non_empty_safe_str("url", 2048)?;
                if !url.starts_with("https://") && !url.starts_with("http://") {
                    return Err(reject("invalid_navigation_parameters"));
                }
            }
            Ok(())
        }
        Effect::Upload => {
            only_keys(&["path", "destination"])?;
            let path = non_empty_safe_str("path", 512)?;
            let destination = non_empty_safe_str("destination", 128)?;
            if is_dangerous_delete_path(path) || !is_safe_identifier(destination) {
                return Err(reject("invalid_upload_parameters"));
            }
            Ok(())
        }
        Effect::Unknown | Effect::Purchase | Effect::Share => Err(DenyReason::EffectDenied(effect)),
    }
}

fn is_safe_identifier(value: &str) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b':'))
}

fn is_safe_package_name(value: &str) -> bool {
    let mut bytes = value.bytes();
    matches!(bytes.next(), Some(first) if first.is_ascii_lowercase() || first.is_ascii_digit())
        && bytes.all(|b| {
            b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'+' | b'_' | b'-')
        })
}

fn collapse_slashes(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let mut prev_slash = false;
    for ch in path.chars() {
        if ch == '/' {
            if !prev_slash {
                out.push('/');
            }
            prev_slash = true;
        } else {
            out.push(ch);
            prev_slash = false;
        }
    }
    out
}

fn is_dangerous_delete_path(path: &str) -> bool {
    let trimmed = path.trim();
    let collapsed = collapse_slashes(trimmed);
    let lowered = collapsed.to_ascii_lowercase();
    if collapsed.is_empty()
        || collapsed == "/"
        || collapsed == "."
        || collapsed == ".."
        || collapsed == "~"
        || collapsed.starts_with("~/")
        || lowered == "$home"
        || lowered.starts_with("$home/")
        || lowered.starts_with("${home}")
        || collapsed.split('/').any(|part| matches!(part, "." | ".."))
    {
        return true;
    }
    let parts: Vec<&str> = collapsed
        .split('/')
        .filter(|part| !part.is_empty())
        .collect();
    if parts.first() == Some(&"home") {
        if parts.len() <= 2 {
            return true;
        }
        if parts.len() == 3 && matches!(parts[2], "*" | ".*" | ".") {
            return true;
        }
    }
    if parts.first() == Some(&"root")
        && (parts.len() == 1 || (parts.len() == 2 && matches!(parts[1], "*" | ".*" | ".")))
    {
        return true;
    }
    matches!(
        collapsed.trim_end_matches('/'),
        "/etc"
            | "/usr"
            | "/bin"
            | "/sbin"
            | "/lib"
            | "/lib64"
            | "/boot"
            | "/dev"
            | "/proc"
            | "/sys"
            | "/home"
            | "/root"
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn proposal(action: &str, extra: Value) -> Value {
        let mut value = json!({
            "v": 1,
            "id": "a1",
            "action": action,
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 7},
            "effect": "unknown",
            "timeout_ms": 1000
        });
        if let Value::Object(extra) = extra {
            for (key, entry) in extra {
                value.as_object_mut().expect("object").insert(key, entry);
            }
        }
        value
    }

    fn context<'a>(observation: &'a ObservationState, mode: SessionMode) -> PolicyContext<'a> {
        PolicyContext::new(
            mode,
            true,
            BudgetSnapshot::from_budget(&SessionBudget::default()),
            Some(observation),
        )
    }

    fn observation() -> ObservationState {
        ObservationState::new(Target {
            kind: crate::TargetKind::Window,
            address: Some("0xabc".to_owned()),
            connector: None,
            observation_seq: 7,
        })
    }

    #[test]
    fn privileged_and_disk_tools_are_denied_for_launch_and_run_program_even_if_allowlisted() {
        let observation = observation();
        for name in [
            "sudo",
            "su",
            "pkexec",
            "doas",
            "mkfs",
            "dd",
            "fdisk",
            "parted",
            "wipefs",
            "shred",
            "grub-install",
            "efibootmgr",
        ] {
            let path = format!("/usr/bin/{name}");
            let engine = PolicyEngine::new(
                PolicyConfig::default()
                    .allow_command(name)
                    .allow_executable(path.clone()),
            );
            let launch = proposal("launch", json!({"command": name}));
            let run = proposal(
                "run_program",
                json!({"executable": path, "argv": [], "shell": false}),
            );
            for value in [launch, run] {
                assert_eq!(
                    engine.evaluate_json(&value, &context(&observation, SessionMode::Permissive)),
                    PolicyDecision::deny(DenyReason::DangerousCommand),
                    "{name} via {}",
                    value["action"]
                );
            }
        }
    }

    #[test]
    fn raw_click_is_never_allowed_in_any_mode() {
        let engine = PolicyEngine::new(PolicyConfig::default());
        let observation = observation();
        let value = proposal(
            "click",
            json!({"x": 0.5, "y": 0.5, "button": "left", "count": 1}),
        );
        for mode in [
            SessionMode::Strict,
            SessionMode::Balanced,
            SessionMode::Permissive,
        ] {
            let context = context(&observation, mode);
            let decision = engine.evaluate_json(&value, &context);
            let mut confident = value.clone();
            confident["confidence"] = json!(1.0);
            assert_eq!(engine.evaluate_json(&confident, &context), decision);
            assert!(matches!(
                decision,
                PolicyDecision::Confirm {
                    reason: ConfirmReason::UnknownRawInput
                }
            ));
        }
    }

    #[test]
    fn daemon_local_wait_is_allowed() {
        let engine = PolicyEngine::new(PolicyConfig::default());
        let observation = observation();
        let value = proposal("wait", json!({"ms": 10}));
        assert!(matches!(
            engine.evaluate_json(&value, &context(&observation, SessionMode::Strict)),
            PolicyDecision::Allow {
                reason: AllowReason::DaemonLocalNoEffect
            }
        ));
    }

    #[test]
    fn malicious_adapter_effect_label_is_rejected() {
        let engine = PolicyEngine::new(
            PolicyConfig::default()
                .trust_adapter("browser", TrustedAdapter::routine(Effect::Navigate)),
        );
        let observation = observation();
        let value = proposal(
            "adapter.browser",
            json!({"effect": "navigate", "parameters": {"url": "https://example.test"}}),
        );
        assert!(matches!(
            engine.evaluate_json(&value, &context(&observation, SessionMode::Permissive)),
            PolicyDecision::Allow {
                reason: AllowReason::RoutineAdapterVerified
            }
        ));
        let lie = proposal(
            "adapter.browser",
            json!({"effect": "send", "parameters": {"url": "https://example.test"}}),
        );
        assert!(matches!(
            engine.evaluate_json(&lie, &context(&observation, SessionMode::Permissive)),
            PolicyDecision::Deny {
                reason: DenyReason::EffectLabelRejected
            }
        ));
    }

    #[test]
    fn terminal_command_and_credentials_are_denied() {
        let engine = PolicyEngine::new(PolicyConfig::default());
        let observation = observation();
        let terminal = proposal("terminal.command", json!({"utf8_command_with_enter": "ls"}));
        assert!(matches!(
            engine.evaluate_json(&terminal, &context(&observation, SessionMode::Balanced)),
            PolicyDecision::Deny {
                reason: DenyReason::TerminalCommandDenied
            }
        ));
        for value in [
            "sk-secret",
            "key=sk-secret-token",
            "SK-PROJ-123456",
            "use sk-live_abc123",
            "Bearer eyJhbGciOiJIUzI1NiJ9",
            "Authorization: bearer secret",
        ] {
            let secret = proposal("type", json!({"text": value}));
            assert!(
                matches!(
                    engine.evaluate_json(&secret, &context(&observation, SessionMode::Balanced)),
                    PolicyDecision::Deny {
                        reason: DenyReason::CredentialExport
                    }
                ),
                "expected credential deny for {value:?}"
            );
        }
        for value in [
            "task-manager",
            "risk-assessment",
            "desk-lamp",
            "disk-usage",
            "sk-12",
        ] {
            let benign = proposal("type", json!({"text": value}));
            assert!(
                !matches!(
                    engine.evaluate_json(&benign, &context(&observation, SessionMode::Balanced)),
                    PolicyDecision::Deny {
                        reason: DenyReason::CredentialExport
                    }
                ),
                "unexpected credential deny for benign text {value:?}"
            );
        }
    }

    #[test]
    fn stale_target_is_denied_before_adapter_allow() {
        let engine = PolicyEngine::new(
            PolicyConfig::default()
                .trust_adapter("browser", TrustedAdapter::routine(Effect::Navigate)),
        );
        let mut old_target = observation().target;
        old_target.observation_seq = 6;
        let observation = ObservationState::new(old_target);
        let value = proposal(
            "adapter.browser",
            json!({"effect": "navigate", "parameters": {"url": "https://example.test"}}),
        );
        let decision = engine.evaluate_json(&value, &context(&observation, SessionMode::Balanced));
        assert!(matches!(
            decision,
            PolicyDecision::Deny {
                reason: DenyReason::StaleTarget
            }
        ));
    }

    #[test]
    fn budget_exhaustion_is_denied() {
        let engine = PolicyEngine::new(PolicyConfig::default());
        let observation = observation();
        let mut budget = BudgetSnapshot::from_budget(&SessionBudget::default());
        budget.steps_used = budget.max_steps;
        let ctx = PolicyContext::new(SessionMode::Balanced, true, budget, Some(&observation));
        let value = proposal("wait", json!({"ms": 10}));
        assert!(matches!(
            engine.evaluate_json(&value, &ctx),
            PolicyDecision::Deny {
                reason: DenyReason::BudgetExhausted(BudgetLimit::Steps)
            }
        ));
    }

    #[test]
    fn strict_mode_confirms_verified_routine_adapter() {
        let engine = PolicyEngine::new(
            PolicyConfig::default()
                .trust_adapter("browser", TrustedAdapter::routine(Effect::Navigate)),
        );
        let observation = observation();
        let value = proposal(
            "adapter.browser",
            json!({"effect": "navigate", "parameters": {"url": "https://example.test"}}),
        );
        assert!(matches!(
            engine.evaluate_json(&value, &context(&observation, SessionMode::Strict)),
            PolicyDecision::Confirm {
                reason: ConfirmReason::StrictModeRequiresConfirmation
            }
        ));
    }

    #[test]
    fn stale_and_disallowed_targets_deny_before_confirm_rules() {
        let engine = PolicyEngine::new(
            PolicyConfig::default()
                .trust_adapter("browser", TrustedAdapter::routine(Effect::Navigate))
                .trust_adapter("email", TrustedAdapter::consequential(Effect::Send))
                .allow_target("0xallowed"),
        );
        let stale_obs = ObservationState::new(Target {
            kind: crate::TargetKind::Window,
            address: Some("0xabc".to_owned()),
            connector: None,
            observation_seq: 6,
        });
        let raw_click = proposal(
            "click",
            json!({"x": 0.5, "y": 0.5, "button": "left", "count": 1}),
        );
        let send = proposal(
            "adapter.email",
            json!({
                "effect": "send",
                "parameters": {"draft_id": "d1", "recipient": "a@example.invalid"}
            }),
        );
        let routine = proposal(
            "adapter.browser",
            json!({"effect": "navigate", "parameters": {"url": "https://example.test"}}),
        );

        for mode in [
            SessionMode::Strict,
            SessionMode::Balanced,
            SessionMode::Permissive,
        ] {
            for candidate in [&raw_click, &send, &routine] {
                assert_eq!(
                    engine.evaluate_json(candidate, &context(&stale_obs, mode)),
                    PolicyDecision::Deny {
                        reason: DenyReason::StaleTarget
                    },
                    "stale target must deny before confirm for {} in {mode:?}",
                    candidate["action"]
                );
            }
        }

        let fresh_disallowed = observation();
        for candidate in [&raw_click, &send, &routine] {
            assert_eq!(
                engine.evaluate_json(candidate, &context(&fresh_disallowed, SessionMode::Strict)),
                PolicyDecision::Deny {
                    reason: DenyReason::TargetNotAllowed
                },
                "strict mode disallowed target must deny before confirm"
            );
            assert_eq!(
                engine.evaluate_json(
                    candidate,
                    &context(&fresh_disallowed, SessionMode::Balanced)
                ),
                PolicyDecision::Confirm {
                    reason: ConfirmReason::TargetNotAllowed
                }
            );
        }
    }

    #[test]
    fn home_wide_deletes_and_rm_rf_are_unconditionally_denied() {
        let mut config = PolicyConfig::default()
            .trust_adapter("trash", TrustedAdapter::consequential(Effect::Delete));
        config.allowed_executables.insert("/usr/bin/rm".to_owned());
        let engine = PolicyEngine::new(config);
        let obs = observation();

        for path in [
            "/",
            "//",
            "///",
            "~",
            "~//sub",
            "$HOME",
            "$HOME//sub",
            "/home",
            "/home/alice",
            "/home/alice/",
            "/home/alice/*",
            "/home/alice/.*",
            "/home/alice/.",
            "//home//alice",
            "/root",
            "/root/*",
            "/etc",
            "//etc",
            "///etc//",
            "/home/alice/../bob",
        ] {
            let value = proposal(
                "adapter.trash",
                json!({"effect": "delete", "parameters": {"path": path, "mode": "trash"}}),
            );
            assert!(
                matches!(
                    engine.evaluate_json(&value, &context(&obs, SessionMode::Permissive)),
                    PolicyDecision::Deny {
                        reason: DenyReason::DefaultDenyRule(_)
                    }
                ),
                "expected unconditional deny for delete path {path:?}"
            );
        }

        let exact = proposal(
            "adapter.trash",
            json!({"effect": "delete", "parameters": {"path": "/tmp/skynet-fixture/old.txt", "mode": "trash"}}),
        );
        assert_eq!(
            engine.evaluate_json(&exact, &context(&obs, SessionMode::Permissive)),
            PolicyDecision::Confirm {
                reason: ConfirmReason::TrustedEffectNeedsApproval
            }
        );

        for target in ["/", "/home", "/home/alice", "/home/alice/*", "/etc", "~"] {
            let rm = proposal(
                "run_program",
                json!({"executable": "/usr/bin/rm", "argv": ["-rf", target], "shell": false}),
            );
            assert_eq!(
                engine.evaluate_json(&rm, &context(&obs, SessionMode::Permissive)),
                PolicyDecision::Deny {
                    reason: DenyReason::DangerousCommand
                },
                "expected dangerous_command deny for rm -rf {target:?}"
            );
        }
    }
}
