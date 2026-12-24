//! Conservative classification at the daemon input and logging boundaries.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Classification {
    Allow,
    Handoff,
    Deny,
}

pub struct SecretDetector;

impl SecretDetector {
    pub fn classify(text: &str, target: &str) -> Classification {
        let lower = text.to_ascii_lowercase();
        let compact: String = lower
            .chars()
            .filter(|c| !c.is_whitespace() && !matches!(c, '"' | '\''))
            .collect();
        let key_prefix = lower
            .match_indices("sk-")
            .any(|(i, _)| i == 0 || !lower.as_bytes()[i - 1].is_ascii_alphanumeric());
        if key_prefix
            || ["ghp_", "github_pat_", "-----begin", "bearer ", "bearer\t"]
                .iter()
                .any(|marker| lower.contains(marker))
            || [
                "password",
                "passwd",
                "api_key",
                "apikey",
                "api-key",
                "token",
                "secret",
                "private_key",
            ]
            .iter()
            .any(|key| compact.contains(&format!("{key}=")) || compact.contains(&format!("{key}:")))
        {
            return Classification::Deny;
        }
        let target = target.to_ascii_lowercase();
        if [
            "keepass",
            "1password",
            "bitwarden",
            "password",
            "keyring",
            "pinentry",
            "secret",
            "gpg",
            "ssh",
            "passphrase",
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
    fn classify_secrets_before_handoff() {
        for text in [
            "token = 'fixture'",
            "API_KEY: fixture",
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
