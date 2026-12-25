//! Additional daemon restrictions. These can only narrow protocol decisions.
use super::secrets::{Classification, SecretDetector};
use skynet_protocol::{
    Action, ActionProposal,
    policy::{DenyReason, PolicyConfig},
};

pub fn handoff() -> DenyReason {
    DenyReason::DefaultDenyRule("secret_handoff".into())
}

pub fn keyboard(action: &ActionProposal, class: &str, title: &str) -> Option<DenyReason> {
    let text = action.text.as_deref().unwrap_or_default();
    if text.contains(['\r', '\n', '\0', '\u{85}', '\u{2028}', '\u{2029}']) {
        return Some(DenyReason::DefaultDenyRule("unsafe_raw_text".into()));
    }
    match SecretDetector::classify(text, &format!("{class} {title}")) {
        Classification::Deny => return Some(DenyReason::CredentialExport),
        Classification::Handoff => return Some(handoff()),
        Classification::Allow => {}
    }
    let class = class.to_ascii_lowercase();
    if [
        "terminal",
        "alacritty",
        "kitty",
        "konsole",
        "xterm",
        "wezterm",
        "ghostty",
        "foot",
        "tilix",
        "terminator",
    ]
    .iter()
    .any(|app| class.contains(app))
    {
        return Some(DenyReason::TerminalCommandDenied);
    }
    None
}

pub fn deny(action: &ActionProposal, config: &PolicyConfig) -> Option<DenyReason> {
    if let Some(targets) = &config.allowed_targets
        && !matches!(action.action, Action::Stop | Action::Wait)
        && !action
            .target
            .address
            .as_ref()
            .or(action.target.connector.as_ref())
            .is_some_and(|id| targets.contains(id))
    {
        return Some(DenyReason::TargetNotAllowed);
    }
    if matches!(action.action, Action::Type | Action::Key) {
        return keyboard(action, "", "");
    }
    if action
        .argv
        .iter()
        .flatten()
        .chain(action.command.iter())
        .any(|arg| SecretDetector::classify(arg, "") == Classification::Deny)
        || action.parameters.as_ref().is_some_and(|params| {
            params
                .values()
                .filter_map(|v| v.as_str())
                .any(|v| SecretDetector::classify(v, "") == Classification::Deny)
        })
    {
        return Some(DenyReason::CredentialExport);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::DaemonPolicy;
    use serde_json::json;
    use skynet_protocol::{
        BudgetSnapshot, ObservationState, SessionBudget, SessionMode, policy::PolicyDecision,
    };

    const FIXTURE_HOME: &str = "/tmp/sky-a1b2c3d4/home";

    #[test]
    fn screenshot_argv_for_fixture_home_reaches_confirmation_but_secrets_are_denied() {
        let output = format!("{FIXTURE_HOME}/Pictures/SkyNet/skynet-shot.png");
        let mut proposal: ActionProposal = serde_json::from_value(json!({
            "v": 1, "id": "fixture-shot", "action": "run_program", "effect": "unknown",
            "executable": "/usr/bin/grim", "shell": false, "argv": ["-o", "HEADLESS-1", output],
            "timeout_ms": 1000,
            "target": {"kind": "monitor", "connector": "HEADLESS-1", "observation_seq": 1}
        }))
        .unwrap();
        let observation = ObservationState::new(proposal.target.clone());
        let budget = BudgetSnapshot::from_budget(&SessionBudget::default());
        let policy = DaemonPolicy::new(PolicyConfig::default().allow_executable("/usr/bin/grim"));
        let evaluate = |action: &ActionProposal| {
            policy.evaluate_for_session(action, SessionMode::Permissive, budget, Some(&observation))
        };

        assert!(evaluate(&proposal).is_confirm());
        for secret in ["sk-abcdef123456", "Bearer example-test-token"] {
            proposal.argv.as_mut().unwrap()[2] = secret.into();
            assert_eq!(
                evaluate(&proposal),
                PolicyDecision::Deny {
                    reason: DenyReason::CredentialExport
                }
            );
        }
    }

    #[test]
    fn typing_fixture_home_is_not_a_credential_export() {
        let proposal: ActionProposal = serde_json::from_value(json!({
            "v": 1, "id": "fixture-home", "action": "type", "effect": "unknown",
            "text": format!("Fixture directory: {FIXTURE_HOME}"), "timeout_ms": 500,
            "target": {"kind": "window", "address": "0x1", "observation_seq": 1}
        }))
        .unwrap();
        assert_eq!(keyboard(&proposal, "fixture-editor", "Notes"), None);
    }

    #[test]
    fn keyboard_scope_and_secret_denials_precede_confirmation() {
        let mut proposal: ActionProposal = serde_json::from_value(json!({
            "v":1,"id":"a", "action":"type","effect":"unknown", "text":"hello", "timeout_ms":500,
            "target":{"kind":"window","address":"0x1","observation_seq":1}
        }))
        .unwrap();
        let observation = ObservationState::new(proposal.target.clone());
        let budget = BudgetSnapshot::from_budget(&SessionBudget::default());
        assert_eq!(
            keyboard(&proposal, "org.kde.konsole", ""),
            Some(DenyReason::TerminalCommandDenied)
        );
        assert_eq!(keyboard(&proposal, "browser", "Password"), Some(handoff()));
        let scoped = DaemonPolicy::new(PolicyConfig::default().allow_target("0x2"));
        assert!(
            scoped
                .evaluate_for_session(
                    &proposal,
                    SessionMode::Permissive,
                    budget,
                    Some(&observation)
                )
                .is_deny()
        );
        for text in ["a\nb", "a\rb", "a\0b", "token = fixture"] {
            proposal.text = Some(text.into());
            assert!(
                DaemonPolicy::default()
                    .evaluate_for_session(
                        &proposal,
                        SessionMode::Permissive,
                        budget,
                        Some(&observation)
                    )
                    .is_deny()
            );
        }
    }
}
