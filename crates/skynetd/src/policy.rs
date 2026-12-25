//! Daemon-side policy integration.
//!
//! This module keeps the daemon-authoritative evaluation front and center:
//! the protocol crate owns the pure policy ordering, while this module binds
//! it to live session mode, budget snapshots, and daemon observations, and
//! maps typed decisions onto wire error codes. Model labels and confidence
//! values never enter effect verification here.

use skynet_protocol::policy::{
    BudgetSnapshot, DenyReason, ObservationState, PolicyConfig, PolicyContext, PolicyDecision,
    PolicyEngine, SessionMode, TrustedAdapter,
};
use skynet_protocol::{ActionProposal, Effect, ErrorCode};

pub mod network;
pub mod rules;
pub mod secrets;

/// Daemon policy wrapper around the pure protocol policy engine.
#[derive(Debug, Clone)]
pub struct DaemonPolicy {
    engine: PolicyEngine,
}

impl Default for DaemonPolicy {
    fn default() -> Self {
        Self::new(PolicyConfig::default())
    }
}

impl DaemonPolicy {
    pub fn new(config: PolicyConfig) -> Self {
        Self {
            engine: PolicyEngine::new(config),
        }
    }

    pub fn engine(&self) -> &PolicyEngine {
        &self.engine
    }

    /// Register a daemon-trusted adapter implementation.
    ///
    /// This is a daemon-owned operation; agents cannot register adapters over
    /// the wire protocol.
    pub fn trust_adapter(&mut self, name: impl Into<String>, adapter: TrustedAdapter) {
        let name = name.into();
        let mut config = self.engine.config().clone();
        config.trusted_adapters.insert(name, adapter);
        self.engine = PolicyEngine::new(config);
    }

    /// Register an adapter that performs a routine, reversible effect.
    pub fn trust_routine_adapter(&mut self, name: impl Into<String>, effect: Effect) {
        self.trust_adapter(name, TrustedAdapter::routine(effect));
    }

    /// Evaluate a proposal using the live session's mode and budget snapshot.
    pub fn evaluate_for_session(
        &self,
        proposal: &ActionProposal,
        mode: SessionMode,
        budget: BudgetSnapshot,
        observation: Option<&ObservationState>,
    ) -> PolicyDecision {
        let context = PolicyContext::new(mode, true, budget, observation);
        let decision = self.engine.evaluate_proposal(proposal, &context);
        if !decision.is_deny()
            && let Some(reason) = rules::deny(proposal, self.engine.config())
        {
            return PolicyDecision::deny(reason);
        }
        decision
    }

    /// Evaluate a proposal when no session is acting. Used to prove the
    /// session boundary cannot be bypassed by a stale or missing handle.
    pub fn evaluate_without_session(
        &self,
        proposal: &ActionProposal,
        mode: SessionMode,
        budget: BudgetSnapshot,
        observation: Option<&ObservationState>,
    ) -> PolicyDecision {
        let context = PolicyContext::new(mode, false, budget, observation);
        self.engine.evaluate_proposal(proposal, &context)
    }
}

/// Map a deny decision onto the closest stable wire error code.
pub fn deny_error_code(reason: &DenyReason) -> ErrorCode {
    match reason {
        DenyReason::SchemaInvalid(code) => *code,
        DenyReason::OutOfRange => ErrorCode::OutOfRange,
        DenyReason::BudgetExhausted(_) | DenyReason::TypedCharsBudgetExceeded => {
            ErrorCode::BudgetExhausted
        }
        DenyReason::SessionNotActive => ErrorCode::SessionNotActive,
        DenyReason::StaleTarget => ErrorCode::StaleTarget,
        _ => ErrorCode::PolicyDenied,
    }
}

/// Stable machine-readable name for a deny reason, used in error messages.
pub fn deny_reason_name(reason: &DenyReason) -> String {
    match reason {
        DenyReason::SchemaInvalid(code) => {
            format!(
                "schema_invalid:{}",
                serde_json::to_value(code)
                    .map(|v| v.to_string())
                    .unwrap_or_default()
                    .trim_matches('"')
                    .to_owned()
            )
        }
        DenyReason::OpNotAllowed => "op_not_allowed".to_owned(),
        DenyReason::ActionNotAllowed => "action_not_allowed".to_owned(),
        DenyReason::BudgetExhausted(limit) => format!(
            "budget_exhausted:{}",
            match limit {
                skynet_protocol::policy::BudgetLimit::Steps => "steps",
                skynet_protocol::policy::BudgetLimit::Seconds => "seconds",
                skynet_protocol::policy::BudgetLimit::CloudCalls => "cloud_calls",
                skynet_protocol::policy::BudgetLimit::ActionRate => "action_rate",
                skynet_protocol::policy::BudgetLimit::ConsecutiveFailures => {
                    "consecutive_failures"
                }
                skynet_protocol::policy::BudgetLimit::TypedChars => "typed_chars",
            }
        ),
        DenyReason::TypedCharsBudgetExceeded => "typed_chars_budget_exceeded".to_owned(),
        DenyReason::SessionNotActive => "session_not_active".to_owned(),
        DenyReason::DefaultDenyRule(name) => format!("default_deny_rule:{name}"),
        DenyReason::TerminalCommandDenied => "terminal_command_denied".to_owned(),
        DenyReason::CredentialExport => "credential_export".to_owned(),
        DenyReason::DangerousCommand => "dangerous_command".to_owned(),
        DenyReason::EffectDenied(effect) => format!("effect_denied:{effect:?}"),
        DenyReason::UnknownAdapter => "unknown_adapter".to_owned(),
        DenyReason::EffectLabelRejected => "effect_label_rejected".to_owned(),
        DenyReason::ExecutableNotAllowlisted => "executable_not_allowlisted".to_owned(),
        DenyReason::CommandNotAllowlisted => "command_not_allowlisted".to_owned(),
        DenyReason::StaleTarget => "stale_target".to_owned(),
        DenyReason::TargetNotAllowed => "target_not_allowed".to_owned(),
        DenyReason::OutOfRange => "out_of_range".to_owned(),
    }
}

/// Stable machine-readable name for a confirm reason.
pub fn confirm_reason_name(reason: &skynet_protocol::policy::ConfirmReason) -> &'static str {
    match reason {
        skynet_protocol::policy::ConfirmReason::StrictModeRequiresConfirmation => {
            "strict_mode_requires_confirmation"
        }
        skynet_protocol::policy::ConfirmReason::TrustedEffectNeedsApproval => {
            "trusted_effect_needs_approval"
        }
        skynet_protocol::policy::ConfirmReason::UnknownRawInput => "unknown_raw_input",
        skynet_protocol::policy::ConfirmReason::UnverifiedEffect => "unverified_effect",
        skynet_protocol::policy::ConfirmReason::TargetNotAllowed => "target_not_allowed",
    }
}

/// Stable machine-readable name for an allow reason.
pub fn allow_reason_name(reason: &skynet_protocol::policy::AllowReason) -> &'static str {
    match reason {
        skynet_protocol::policy::AllowReason::DaemonLocalNoEffect => "daemon_local_no_effect",
        skynet_protocol::policy::AllowReason::RoutineAdapterVerified => "routine_adapter_verified",
        skynet_protocol::policy::AllowReason::DelegatedAtspiPointer => "delegated_atspi_pointer",
    }
}

/// Stable machine-readable name for an ask reason.
pub fn ask_reason_name(reason: &skynet_protocol::policy::AskReason) -> &'static str {
    match reason {
        skynet_protocol::policy::AskReason::AmbiguousUserIntent => "ambiguous_user_intent",
        skynet_protocol::policy::AskReason::ModelUnsure => "model_unsure",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use skynet_protocol::Target;

    #[test]
    fn deny_mapping_preserves_actionable_codes() {
        assert_eq!(
            deny_error_code(&DenyReason::BudgetExhausted(
                skynet_protocol::policy::BudgetLimit::Steps
            )),
            ErrorCode::BudgetExhausted
        );
        assert_eq!(
            deny_error_code(&DenyReason::StaleTarget),
            ErrorCode::StaleTarget
        );
        assert_eq!(
            deny_error_code(&DenyReason::TerminalCommandDenied),
            ErrorCode::PolicyDenied
        );
    }

    #[test]
    fn daemon_policy_trusts_only_registered_adapters() {
        let mut policy = DaemonPolicy::default();
        policy.trust_routine_adapter("navigate", Effect::Navigate);
        assert!(
            policy
                .engine()
                .config()
                .trusted_adapters
                .contains_key("navigate")
        );
        let observation = ObservationState::new(Target {
            kind: skynet_protocol::TargetKind::Window,
            address: Some("0xabc".to_owned()),
            connector: None,
            observation_seq: 9,
        });
        let proposal = skynet_protocol::wire::validate_action_value(&serde_json::json!({
            "v": 1,
            "id": "a1",
            "action": "adapter.navigate",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 9},
            "effect": "navigate",
            "parameters": {"url": "https://example.invalid"},
            "timeout_ms": 1000
        }))
        .expect("valid adapter proposal");
        let budget = BudgetSnapshot::from_budget(&skynet_protocol::SessionBudget::default());
        let decision = policy.evaluate_for_session(
            &proposal,
            SessionMode::Balanced,
            budget,
            Some(&observation),
        );
        assert!(
            decision.is_allow(),
            "trusted routine adapter should allow: {decision:?}"
        );
    }

    #[test]
    fn deny_error_codes_and_reason_names_cover_safety_branches() {
        use skynet_protocol::policy::{AllowReason, AskReason, BudgetLimit, ConfirmReason};
        assert_eq!(
            deny_error_code(&DenyReason::SchemaInvalid(ErrorCode::SchemaInvalid)),
            ErrorCode::SchemaInvalid
        );
        assert_eq!(
            deny_error_code(&DenyReason::OutOfRange),
            ErrorCode::OutOfRange
        );
        assert_eq!(
            deny_error_code(&DenyReason::TypedCharsBudgetExceeded),
            ErrorCode::BudgetExhausted
        );
        assert_eq!(
            deny_error_code(&DenyReason::SessionNotActive),
            ErrorCode::SessionNotActive
        );
        assert_eq!(
            deny_error_code(&DenyReason::CredentialExport),
            ErrorCode::PolicyDenied
        );
        assert_eq!(
            deny_reason_name(&DenyReason::BudgetExhausted(BudgetLimit::ActionRate)),
            "budget_exhausted:action_rate"
        );
        assert_eq!(
            deny_reason_name(&DenyReason::CredentialExport),
            "credential_export"
        );
        assert_eq!(
            confirm_reason_name(&ConfirmReason::StrictModeRequiresConfirmation),
            "strict_mode_requires_confirmation"
        );
        assert_eq!(
            allow_reason_name(&AllowReason::RoutineAdapterVerified),
            "routine_adapter_verified"
        );
        assert_eq!(
            ask_reason_name(&AskReason::AmbiguousUserIntent),
            "ambiguous_user_intent"
        );
    }

    #[test]
    fn daemon_policy_enforces_session_freshness_and_strict_mode() {
        use skynet_protocol::policy::ConfirmReason;
        let mut policy = DaemonPolicy::default();
        policy.trust_routine_adapter("navigate", Effect::Navigate);
        let observation = ObservationState::new(Target {
            kind: skynet_protocol::TargetKind::Window,
            address: Some("0xabc".to_owned()),
            connector: None,
            observation_seq: 9,
        });
        let proposal = skynet_protocol::wire::validate_action_value(&serde_json::json!({
            "v": 1,
            "id": "a1",
            "action": "adapter.navigate",
            "target": {"kind": "window", "address": "0xabc", "observation_seq": 9},
            "effect": "navigate",
            "parameters": {"url": "https://example.invalid"},
            "timeout_ms": 1000
        }))
        .expect("valid adapter proposal");
        let budget = BudgetSnapshot::from_budget(&skynet_protocol::SessionBudget::default());

        assert!(matches!(
            policy.evaluate_without_session(
                &proposal,
                SessionMode::Permissive,
                budget,
                Some(&observation)
            ),
            PolicyDecision::Deny {
                reason: DenyReason::SessionNotActive
            }
        ));

        let stale = ObservationState::new(Target {
            kind: skynet_protocol::TargetKind::Window,
            address: Some("0xabc".to_owned()),
            connector: None,
            observation_seq: 10,
        });
        assert!(matches!(
            policy.evaluate_for_session(&proposal, SessionMode::Balanced, budget, Some(&stale)),
            PolicyDecision::Deny {
                reason: DenyReason::StaleTarget
            }
        ));

        assert!(matches!(
            policy.evaluate_for_session(&proposal, SessionMode::Strict, budget, Some(&observation)),
            PolicyDecision::Confirm {
                reason: ConfirmReason::StrictModeRequiresConfirmation
            }
        ));
    }
}
