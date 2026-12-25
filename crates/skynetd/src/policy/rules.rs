//! Additional daemon restrictions. These can only narrow protocol decisions.
use super::secrets::{Classification, SecretDetector};
use skynet_protocol::{
    Action, ActionProposal,
    policy::{DenyReason, PolicyConfig},
};

/// Pin the daemon to its configured capture target. Only the isolated test
/// session can opt into fixture writes and a private command worker.
pub fn production(target: &skynet_protocol::Target, fixture: bool) -> PolicyConfig {
    let mut actions = vec![
        "wait",
        "stop",
        "move",
        "click",
        "scroll",
        "type",
        "key",
        "drag",
        "overlay.point",
        "overlay.circle",
        "overlay.text",
        "overlay.clear",
        "launch",
        "focus_window",
        "run_program",
        "adapter.focus",
        "adapter.workspace",
        "adapter.launch",
        "adapter.media",
    ];
    if fixture {
        actions.extend([
            "adapter.send",
            "adapter.delete",
            "adapter.permission",
            "adapter.package_install",
            "terminal.command",
        ]);
    }
    PolicyConfig {
        allowed_actions: Some(actions.into_iter().map(str::to_owned).collect()),
        allowed_targets: Some(
            target
                .address
                .iter()
                .chain(target.connector.iter())
                .filter(|id| !id.is_empty())
                .cloned()
                .collect(),
        ),
        restricted_terminal: fixture.then(|| "/proc/self/exe".into()),
        ..PolicyConfig::default()
    }
}

pub fn handoff() -> DenyReason {
    DenyReason::DefaultDenyRule("secret_handoff".into())
}

pub fn keyboard(action: &ActionProposal, class: &str, title: &str) -> Option<DenyReason> {
    let text = action.text.as_deref().unwrap_or_default();
    if text
        .chars()
        .any(|ch| ch.is_control() || matches!(ch, '\u{2028}' | '\u{2029}'))
    {
        return Some(DenyReason::DefaultDenyRule("unsafe_raw_text".into()));
    }
    match SecretDetector::classify(text, &format!("{class} {title}")) {
        Classification::Deny => return Some(DenyReason::CredentialExport),
        Classification::Handoff => return Some(handoff()),
        Classification::Allow => {}
    }
    if terminal_name(class) {
        return Some(DenyReason::TerminalCommandDenied);
    }
    None
}

pub(crate) fn terminal_name(class: &str) -> bool {
    let class = class
        .rsplit('/')
        .next()
        .unwrap_or(class)
        .to_ascii_lowercase();
    [
        "terminal",
        "x-terminal-emulator",
        "gnome-terminal",
        "gnome-terminal-server",
        "org.gnome.terminal",
        "org.gnome.console",
        "kgx",
        "alacritty",
        "alacritty.alacritty",
        "kitty",
        "konsole",
        "org.kde.konsole",
        "xterm",
        "uxterm",
        "wezterm",
        "org.wezfurlong.wezterm",
        "ghostty",
        "com.mitchellh.ghostty",
        "foot",
        "footclient",
        "tilix",
        "com.gexperts.tilix",
        "terminator",
    ]
    .iter()
    .any(|name| {
        class == *name
            || class
                .strip_prefix(name)
                .is_some_and(|suffix| suffix.starts_with(['-', '_', '.']))
    })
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
    // A window selector is a second target, independent of the capture target.
    // Only the scoped address or a daemon-registered application can be selected.
    if let Some(targets) = &config.allowed_targets
        && (action.action == Action::FocusWindow
            || matches!(&action.action, Action::Adapter(name) if matches!(name.as_str(), "focus" | "workspace")))
    {
        let param = |name: &str| action.parameters.as_ref()?.get(name)?.as_str();
        if action
            .address
            .as_deref()
            .or_else(|| param("address"))
            .is_some_and(|id| !targets.contains(id))
            || action
                .class
                .as_deref()
                .or_else(|| param("class"))
                .is_some_and(|class| {
                    !config
                        .allowed_commands
                        .iter()
                        .any(|key| key.eq_ignore_ascii_case(class))
                })
        {
            return Some(DenyReason::TargetNotAllowed);
        }
    }
    if matches!(action.action, Action::Type | Action::Key) {
        return keyboard(action, "", "");
    }
    if action
        .argv
        .iter()
        .flatten()
        .chain(action.command.iter())
        .chain(action.utf8_command_with_enter.iter())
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
        let config = PolicyConfig {
            screenshot_dir: Some(format!("{FIXTURE_HOME}/Pictures/SkyNet").into()),
            ..PolicyConfig::default().allow_executable("/usr/bin/grim")
        };
        let policy = DaemonPolicy::new(config);
        let evaluate = |action: &ActionProposal| {
            policy.evaluate_for_session(action, SessionMode::Permissive, budget, Some(&observation))
        };

        assert!(evaluate(&proposal).is_confirm());
        proposal.argv.as_mut().unwrap()[2] =
            format!("{FIXTURE_HOME}/Pictures/SkyNet/sk-abcdef123456.png");
        assert_eq!(
            evaluate(&proposal),
            PolicyDecision::Deny {
                reason: DenyReason::CredentialExport
            }
        );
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
        for class in [
            "foot",
            "footclient",
            "kitty-dropterm",
            "foot-floating",
            "alacritty-quake",
            "xterm-256color",
            "kitty_dropdown",
            "foot.floating",
            "org.gnome.Terminal",
            "com.mitchellh.ghostty",
        ] {
            assert_eq!(
                keyboard(&proposal, class, ""),
                Some(DenyReason::TerminalCommandDenied)
            );
        }
        for class in ["football", "com.example.TerminalGuide", "footswitch-editor"] {
            assert_eq!(keyboard(&proposal, class, ""), None);
        }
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
        for text in [
            "a\nb",
            "a\rb",
            "a\0b",
            "a\x1bb",
            "a\x08b",
            "token = fixture",
        ] {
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
