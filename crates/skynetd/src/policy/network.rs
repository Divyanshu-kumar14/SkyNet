//! Enforced local/cloud process boundary policy.
//!
//! Cloud is off by default. The daemon, local agent, and model server are
//! local-only processes; only a separately launched, explicitly consented
//! cloud broker may have an external network route. This module names those
//! boundaries, validates the deployed systemd unit directives against them,
//! and fails closed when a role is configured with an incompatible policy.

use std::collections::BTreeMap;
use std::fmt;

use serde::{Deserialize, Serialize};

/// Default cloud call cap per session (`SAFETY.md` §4.6).
pub const MAX_CLOUD_CALLS_PER_SESSION: u32 = 10;

/// Daemon/process network policy selected by configuration or environment.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NetworkPolicy {
    /// No external network route in any SkyNet process. Default.
    #[default]
    LocalOnly,
    /// Local execution by default; cloud broker may be enabled per session
    /// through explicit reviewed consent.
    HybridConsented,
    /// Cloud broker may be used with explicit consent; local agent/model
    /// server still have no external route.
    CloudConsented,
}

impl NetworkPolicy {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::LocalOnly => "local_only",
            Self::HybridConsented => "hybrid_consented",
            Self::CloudConsented => "cloud_consented",
        }
    }

    /// Parse the operator-facing environment/config value.
    ///
    /// Accepts `local`, `local_only`, `hybrid`, `hybrid_consented`, `cloud`,
    /// and `cloud_consented`. Unknown values are rejected (fail closed).
    pub fn parse(raw: &str) -> Result<Self, NetworkPolicyError> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "local" | "local_only" => Ok(Self::LocalOnly),
            "hybrid" | "hybrid_consented" | "hybrid-consented" => Ok(Self::HybridConsented),
            "cloud" | "cloud_consented" | "cloud-consented" => Ok(Self::CloudConsented),
            other => Err(NetworkPolicyError::InvalidPolicy(other.to_owned())),
        }
    }

    /// Read `SKYNET_NETWORK_POLICY` from the environment, defaulting to local.
    pub fn from_env() -> Result<Self, NetworkPolicyError> {
        match std::env::var("SKYNET_NETWORK_POLICY") {
            Ok(raw) if !raw.trim().is_empty() => Self::parse(&raw),
            Ok(_) => Ok(Self::LocalOnly),
            Err(std::env::VarError::NotPresent) => Ok(Self::LocalOnly),
            Err(std::env::VarError::NotUnicode(_)) => {
                Err(NetworkPolicyError::InvalidPolicy("non-utf8".to_owned()))
            }
        }
    }

    /// Whether this policy permits any provider call at all.
    pub const fn allows_cloud(self) -> bool {
        matches!(self, Self::HybridConsented | Self::CloudConsented)
    }

    /// Whether a cloud call is allowed for one request.
    ///
    /// Local mode never allows cloud calls. Hybrid/cloud also require an
    /// active, explicit consent; absence of consent fails closed.
    pub const fn allows_cloud_call(self, has_explicit_consent: bool) -> bool {
        self.allows_cloud() && has_explicit_consent
    }

    /// Required process boundary for one SkyNet process role.
    pub fn boundary_for(self, role: ProcessRole) -> Result<ProcessBoundary, NetworkPolicyError> {
        match role {
            ProcessRole::Daemon => Ok(ProcessBoundary {
                policy: self,
                role,
                allow_external_route: false,
                requires_private_network: false,
                requires_loopback_only: true,
                allowed_address_families: &["AF_UNIX"],
            }),
            ProcessRole::LocalAgent => Ok(ProcessBoundary {
                policy: self,
                role,
                allow_external_route: false,
                requires_private_network: true,
                requires_loopback_only: true,
                allowed_address_families: &["AF_UNIX", "AF_INET", "AF_INET6"],
            }),
            ProcessRole::ModelServer => Ok(ProcessBoundary {
                policy: self,
                role,
                allow_external_route: false,
                requires_private_network: true,
                requires_loopback_only: true,
                allowed_address_families: &["AF_UNIX"],
            }),
            ProcessRole::CloudBroker => {
                if !self.allows_cloud() {
                    return Err(NetworkPolicyError::RoleDisabled { policy: self, role });
                }
                Ok(ProcessBoundary {
                    policy: self,
                    role,
                    allow_external_route: true,
                    requires_private_network: true,
                    requires_loopback_only: false,
                    allowed_address_families: &["AF_UNIX", "AF_INET", "AF_INET6"],
                })
            }
        }
    }

    /// Validate that a deployed systemd unit matches this policy for `role`.
    pub fn validate_unit(
        self,
        role: ProcessRole,
        unit_text: &str,
    ) -> Result<ProcessBoundary, NetworkPolicyError> {
        let boundary = self.boundary_for(role)?;
        let directives = parse_service_directives(unit_text);

        match role {
            ProcessRole::Daemon => {
                let families = address_families(&directives);
                if families.as_deref() != Some(&["AF_UNIX".to_owned()]) {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "daemon RestrictAddressFamilies must be exactly AF_UNIX".to_owned(),
                    });
                }
                if directives
                    .get("IPAddressAllow")
                    .is_some_and(|values| !values.is_empty())
                {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "daemon must not have IPAddressAllow entries".to_owned(),
                    });
                }
            }
            ProcessRole::LocalAgent => {
                require_private_isolated(role, &directives)?;
                let families = address_families(&directives);
                if families.as_deref()
                    != Some(&[
                        "AF_UNIX".to_owned(),
                        "AF_INET".to_owned(),
                        "AF_INET6".to_owned(),
                    ])
                {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "local agent must allow only AF_UNIX, AF_INET, AF_INET6 for loopback and UDS".to_owned(),
                    });
                }
                let allows = directives
                    .get("IPAddressAllow")
                    .cloned()
                    .unwrap_or_default();
                if allows.is_empty() || allows.iter().any(|value| !is_loopback_host(value)) {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "local agent IPAddressAllow must be loopback-only".to_owned(),
                    });
                }
            }
            ProcessRole::ModelServer => {
                require_private_isolated(role, &directives)?;
                let families = address_families(&directives);
                if families.as_deref() != Some(&["AF_UNIX".to_owned()]) {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "model server RestrictAddressFamilies must be exactly AF_UNIX"
                            .to_owned(),
                    });
                }
            }
            ProcessRole::CloudBroker => {
                if directives
                    .get("NetworkNamespacePath")
                    .and_then(|v| v.last())
                    .map(String::as_str)
                    != Some("/run/netns/skynet-cloud")
                    || !directives
                        .get("InaccessiblePaths")
                        .is_some_and(|v| v.iter().any(|entry| entry == "-%t/skynet"))
                {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail:
                            "broker requires dedicated namespace and isolated runtime directory"
                                .to_owned(),
                    });
                }
                if directives
                    .get("PrivateNetwork")
                    .is_some_and(|values| values.iter().any(|value| value == "yes"))
                {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "cloud broker cannot reach a provider with PrivateNetwork=yes"
                            .to_owned(),
                    });
                }
                let families = address_families(&directives);
                let Some(families) = families else {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "cloud broker requires RestrictAddressFamilies".to_owned(),
                    });
                };
                for required in ["AF_UNIX", "AF_INET", "AF_INET6"] {
                    if !families.iter().any(|family| family == required) {
                        return Err(NetworkPolicyError::UnitBoundary {
                            role,
                            detail: format!("cloud broker missing {required}"),
                        });
                    }
                }
                for required in ["NoNewPrivileges", "ProtectSystem", "ProtectHome"] {
                    if !directives.contains_key(required) {
                        return Err(NetworkPolicyError::UnitBoundary {
                            role,
                            detail: format!("cloud broker missing {required}"),
                        });
                    }
                }
                if directives
                    .get("NoNewPrivileges")
                    .is_none_or(|values| values.iter().all(|v| v != "yes"))
                {
                    return Err(NetworkPolicyError::UnitBoundary {
                        role,
                        detail: "cloud broker requires NoNewPrivileges=yes".to_owned(),
                    });
                }
            }
        }
        Ok(boundary)
    }
}

/// One SkyNet process role in the network boundary.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProcessRole {
    Daemon,
    LocalAgent,
    ModelServer,
    CloudBroker,
}

impl ProcessRole {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Daemon => "skynetd",
            Self::LocalAgent => "skynet-agent",
            Self::ModelServer => "llama-server",
            Self::CloudBroker => "skynet-cloud-broker",
        }
    }
}

/// Concrete boundary expected for a role under a policy.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProcessBoundary {
    pub policy: NetworkPolicy,
    pub role: ProcessRole,
    pub allow_external_route: bool,
    pub requires_private_network: bool,
    pub requires_loopback_only: bool,
    pub allowed_address_families: &'static [&'static str],
}

impl ProcessBoundary {
    /// Cloud broker boundary additionally has the 10-call/session cap applied
    /// by the broker/consent store; local roles always have zero cloud calls.
    pub fn max_cloud_calls_per_session(self) -> u32 {
        if self.role == ProcessRole::CloudBroker && self.policy.allows_cloud() {
            MAX_CLOUD_CALLS_PER_SESSION
        } else {
            0
        }
    }
}

/// Errors from policy parsing or unit boundary validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NetworkPolicyError {
    InvalidPolicy(String),
    RoleDisabled {
        policy: NetworkPolicy,
        role: ProcessRole,
    },
    UnitBoundary {
        role: ProcessRole,
        detail: String,
    },
}

impl fmt::Display for NetworkPolicyError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidPolicy(value) => {
                write!(formatter, "unknown network policy {value:?}")
            }
            Self::RoleDisabled { policy, role } => write!(
                formatter,
                "process role {} is disabled by network policy {}",
                role.as_str(),
                policy.as_str()
            ),
            Self::UnitBoundary { role, detail } => {
                write!(formatter, "{} network boundary: {detail}", role.as_str())
            }
        }
    }
}

impl std::error::Error for NetworkPolicyError {}

/// Parse active `Key=Value` directives from systemd `[Service]` sections.
///
/// Continuation lines and comments are handled; other unit sections are
/// ignored so `[Unit]`/`[Install]` keys cannot satisfy service checks.
pub fn parse_service_directives(unit_text: &str) -> BTreeMap<String, Vec<String>> {
    let mut directives: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut section = String::new();
    let mut logical = String::new();
    for raw in unit_text.lines() {
        let line = raw.trim_end();
        logical.push_str(line);
        if logical.ends_with('\\') {
            logical.pop();
            if !logical.ends_with(char::is_whitespace) {
                logical.push(' ');
            }
            continue;
        }
        let complete = std::mem::take(&mut logical);
        let trimmed = complete.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with(';') {
            continue;
        }
        if trimmed.starts_with('[') && trimmed.ends_with(']') {
            section = trimmed.trim_matches(['[', ']']).to_owned();
            continue;
        }
        if section != "Service" {
            continue;
        }
        if let Some((key, value)) = trimmed.split_once('=') {
            directives
                .entry(key.trim().to_owned())
                .or_default()
                .push(value.trim().to_owned());
        }
    }
    directives
}

fn require_private_isolated(
    role: ProcessRole,
    directives: &BTreeMap<String, Vec<String>>,
) -> Result<(), NetworkPolicyError> {
    let private = directives
        .get("PrivateNetwork")
        .is_some_and(|values| values.last().is_some_and(|value| value == "yes"));
    let deny = directives
        .get("IPAddressDeny")
        .is_some_and(|values| values.last().is_some_and(|value| value == "any"));
    if !private || !deny || directives.contains_key("NetworkNamespacePath") {
        return Err(NetworkPolicyError::UnitBoundary {
            role,
            detail: "requires PrivateNetwork=yes and IPAddressDeny=any".to_owned(),
        });
    }
    Ok(())
}

fn address_families(directives: &BTreeMap<String, Vec<String>>) -> Option<Vec<String>> {
    let values = directives.get("RestrictAddressFamilies")?;
    let mut families = Vec::new();
    for value in values {
        for token in value.split_whitespace() {
            families.push(token.to_owned());
        }
    }
    Some(families)
}

fn is_loopback_host(value: &str) -> bool {
    matches!(
        value.trim().to_ascii_lowercase().as_str(),
        "localhost" | "127.0.0.1" | "::1"
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    const DAEMON_UNIT: &str = r#"
[Unit]
Description=test
[Service]
RestrictAddressFamilies=AF_UNIX
"#;

    const AGENT_UNIT: &str = r#"
[Service]
PrivateNetwork=yes
IPAddressDeny=any
IPAddressAllow=localhost
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
"#;

    const MODEL_UNIT: &str = r#"
[Service]
PrivateNetwork=yes
IPAddressDeny=any
RestrictAddressFamilies=AF_UNIX
"#;

    const BROKER_UNIT: &str = r#"
[Service]
NetworkNamespacePath=/run/netns/skynet-cloud
InaccessiblePaths=-%t/skynet
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
"#;

    #[test]
    fn local_is_default_and_cloud_requires_consent_even_when_enabled() {
        assert_eq!(NetworkPolicy::default(), NetworkPolicy::LocalOnly);
        assert!(!NetworkPolicy::LocalOnly.allows_cloud_call(true));
        assert!(!NetworkPolicy::HybridConsented.allows_cloud_call(false));
        assert!(NetworkPolicy::HybridConsented.allows_cloud_call(true));
        assert!(NetworkPolicy::CloudConsented.allows_cloud_call(true));
    }

    #[test]
    fn parse_accepts_only_known_policies() {
        assert_eq!(NetworkPolicy::parse("local"), Ok(NetworkPolicy::LocalOnly));
        assert_eq!(
            NetworkPolicy::parse("hybrid"),
            Ok(NetworkPolicy::HybridConsented)
        );
        assert_eq!(
            NetworkPolicy::parse("cloud_consented"),
            Ok(NetworkPolicy::CloudConsented)
        );
        assert!(NetworkPolicy::parse("hybrid-ish").is_err());
    }

    #[test]
    fn cloud_broker_disabled_in_local_and_all_local_roles_have_no_external_route() {
        assert!(matches!(
            NetworkPolicy::LocalOnly.boundary_for(ProcessRole::CloudBroker),
            Err(NetworkPolicyError::RoleDisabled { .. })
        ));
        for policy in [
            NetworkPolicy::LocalOnly,
            NetworkPolicy::HybridConsented,
            NetworkPolicy::CloudConsented,
        ] {
            for role in [
                ProcessRole::Daemon,
                ProcessRole::LocalAgent,
                ProcessRole::ModelServer,
            ] {
                let boundary = policy.boundary_for(role).expect("local role boundary");
                assert!(!boundary.allow_external_route);
                assert_eq!(boundary.max_cloud_calls_per_session(), 0);
            }
        }
        let broker = NetworkPolicy::HybridConsented
            .boundary_for(ProcessRole::CloudBroker)
            .expect("broker boundary");
        assert!(broker.allow_external_route);
        assert_eq!(broker.max_cloud_calls_per_session(), 10);
    }

    #[test]
    fn unit_validation_accepts_expected_boundaries_and_rejects_drift() {
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::Daemon, DAEMON_UNIT)
                .is_ok()
        );
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::LocalAgent, AGENT_UNIT)
                .is_ok()
        );
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::ModelServer, MODEL_UNIT)
                .is_ok()
        );
        assert!(
            NetworkPolicy::HybridConsented
                .validate_unit(ProcessRole::CloudBroker, BROKER_UNIT)
                .is_ok()
        );
        // Local-only policy must reject a cloud broker unit entirely.
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::CloudBroker, BROKER_UNIT)
                .is_err()
        );
        // Lost PrivateNetwork fails closed.
        let agent_without_private = AGENT_UNIT.replace("PrivateNetwork=yes", "");
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::LocalAgent, &agent_without_private)
                .is_err()
        );
        // Broad internet allow on the local agent fails closed.
        let broad_allow = AGENT_UNIT.replace("IPAddressAllow=localhost", "IPAddressAllow=any");
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::LocalAgent, &broad_allow)
                .is_err()
        );
        // Daemon gaining AF_INET fails closed.
        let daemon_inet = DAEMON_UNIT.replace("AF_UNIX", "AF_UNIX AF_INET");
        assert!(
            NetworkPolicy::LocalOnly
                .validate_unit(ProcessRole::Daemon, &daemon_inet)
                .is_err()
        );
    }

    #[test]
    fn parser_ignores_non_service_sections_and_handles_continuations() {
        let directives = parse_service_directives(
            "[Unit]\nRestrictAddressFamilies=AF_UNIX\n[Service]\nPrivateNetwork=yes\n# service comment\nRestrictAddressFamilies=AF_UNIX \\\nAF_INET\nIPAddressDeny=any\n",
        );
        assert_eq!(
            directives.get("RestrictAddressFamilies"),
            Some(&vec!["AF_UNIX AF_INET".to_owned()])
        );
        assert_eq!(
            directives.get("PrivateNetwork"),
            Some(&vec!["yes".to_owned()])
        );
        assert_eq!(
            directives.get("IPAddressDeny"),
            Some(&vec!["any".to_owned()])
        );
    }
}
