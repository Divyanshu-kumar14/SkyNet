//! Conservative classification at the daemon input and logging boundaries.
use regex_lite::Regex;
use std::sync::LazyLock;

static SECRET: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i:-----BEGIN|(?:^|[^A-Za-z0-9])sk-[A-Za-z0-9_-]{6,}|ghp_|github_pat_|bearer\s+\S+)",
        r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
        r"|\bAIza[A-Za-z0-9_-]{35}",
        r"|\bxox[a-z](?:\.xox[a-z])?-[A-Za-z0-9-]+",
        r"|\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*){2,4}",
        r"|\b[A-Za-z0-9._~!$&'()*+,;=%-]+:[^\s/@]+@(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)",
    ))
    .expect("valid credential syntax")
});
static ASSIGNMENT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r#"(?i)(?:password|passwd|api[_-]?key|token|secret|private_key)["']?\s*(?P<separator>[:=])\s*"#,
        r#"(?:"[^"]*(?:"|\z)|'[^']*(?:'|\z)|\S+)"#,
    ))
    .expect("valid credential label syntax")
});
static PROSE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)^[ \t]+(?:",
        r"(?:choose|use|keep|rotate|avoid|never|do|please|remember|is|are|was|were|must|should)",
        r"[ \t]+[a-z]+[ \t]+[a-z]+\b|",
        r"(?:a|an|the|this|it|you|your|something)\b(?:[ \t]+[a-z]+){0,5}",
        r"[ \t]+(?:is|are|was|were|must|should|can|could|will|used|of|to|in|for)[ \t]+[a-z]+\b)",
    ))
    .expect("valid prose syntax")
});

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Classification {
    Allow,
    Handoff,
    Deny,
}

pub struct SecretDetector;

impl SecretDetector {
    pub fn redact_in_log(text: &str) -> bool {
        SECRET.is_match(text)
            || ASSIGNMENT.captures_iter(text).any(|capture| {
                let separator = capture
                    .name("separator")
                    .expect("credential label separator");
                separator.as_str() != ":" || !PROSE.is_match(&text[separator.end()..])
            })
    }

    pub fn classify(text: &str, target: &str) -> Classification {
        if SECRET.is_match(text) || ASSIGNMENT.is_match(text) {
            return Classification::Deny;
        }
        let target = target.to_ascii_lowercase();
        if [
            "keepass",
            "1password",
            "bitwarden",
            "password",
            "passphrase",
            "secret",
            "keyring",
            "gpg",
            "ssh",
            "pinentry",
            "verification code",
        ]
        .iter()
        .any(|name| target.contains(name))
        {
            return Classification::Handoff;
        }
        Classification::Allow
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_shared_secret_policy_cases() {
        let cases: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../proto/fixtures/secret-policy.json"
        ))
        .unwrap();
        for (group, expected) in [
            ("allow", Classification::Allow),
            ("deny", Classification::Deny),
        ] {
            for case in cases[group].as_array().unwrap() {
                let text = case.as_str().unwrap();
                assert_eq!(
                    SecretDetector::redact_in_log(text),
                    expected == Classification::Deny,
                    "{text:?}"
                );
            }
        }
        for case in cases["deny_parts"].as_array().unwrap() {
            let text: String = case
                .as_array()
                .unwrap()
                .iter()
                .map(|part| part.as_str().unwrap())
                .collect();
            assert!(SecretDetector::redact_in_log(&text), "{text:?}");
        }
        for (group, expected) in [
            ("allow_targets", Classification::Allow),
            ("handoff_targets", Classification::Handoff),
        ] {
            for case in cases[group].as_array().unwrap() {
                let target = case.as_str().unwrap();
                assert_eq!(
                    SecretDetector::classify("ordinary text", target),
                    expected,
                    "{target:?}"
                );
            }
        }
    }

    #[test]
    fn classify_secrets_before_handoff() {
        for text in [
            "token = 'fixture'",
            "API_KEY: fixture",
            "password: keep alpha secret",
            "password: keep <alpha-secret>",
            "-----BEGIN PRIVATE KEY-----",
            "Bearer fixture",
            "ghp_fixture",
            "sk-fixture-test",
        ] {
            assert_eq!(
                SecretDetector::classify(text, "password"),
                Classification::Deny
            );
        }
        assert_eq!(
            SecretDetector::classify("hello", "KeePassXC"),
            Classification::Handoff
        );
        assert_eq!(
            SecretDetector::classify("hello", "editor"),
            Classification::Allow
        );
        assert_eq!(
            SecretDetector::classify("task-description", "editor"),
            Classification::Allow
        );
    }
}
