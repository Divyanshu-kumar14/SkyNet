//! Task 15 network boundary tests against the real deployed unit files.

use std::fs;
use std::path::PathBuf;

use skynetd::policy::network::{
    NetworkPolicy, NetworkPolicyError, ProcessRole, parse_service_directives,
};

fn repo_config(name: &str) -> String {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../config")
        .join(name);
    fs::read_to_string(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))
}

#[test]
fn deployed_local_units_match_local_only_boundary() {
    let daemon = repo_config("skynetd.service");
    let agent = repo_config("skynet-agent-local.service");
    let model = repo_config("llama-server.service");
    assert!(
        NetworkPolicy::LocalOnly
            .validate_unit(ProcessRole::Daemon, &daemon)
            .is_ok()
    );
    assert!(
        NetworkPolicy::LocalOnly
            .validate_unit(ProcessRole::LocalAgent, &agent)
            .is_ok()
    );
    assert!(
        NetworkPolicy::LocalOnly
            .validate_unit(ProcessRole::ModelServer, &model)
            .is_ok()
    );
}

#[test]
fn cloud_broker_unit_is_explicit_opt_in_and_not_isolated_from_provider() {
    let broker = repo_config("skynet-cloud-broker.service");
    assert!(
        NetworkPolicy::LocalOnly
            .validate_unit(ProcessRole::CloudBroker, &broker)
            .is_err()
    );
    let boundary = NetworkPolicy::HybridConsented
        .validate_unit(ProcessRole::CloudBroker, &broker)
        .expect("cloud broker unit valid under explicit hybrid policy");
    assert!(boundary.allow_external_route);
    assert_eq!(boundary.max_cloud_calls_per_session(), 10);

    let directives = parse_service_directives(&broker);
    assert_eq!(
        directives.get("PrivateNetwork").map(Vec::as_slice),
        None,
        "broker must not claim PrivateNetwork=yes while needing provider access"
    );
    assert!(
        directives
            .get("ExecStart")
            .is_some_and(|lines| lines.join(" ").contains("--mode hybrid")),
        "unit must require explicit provider mode"
    );
    assert!(
        directives
            .get("ExecStart")
            .is_some_and(|lines| lines.join(" ").contains("cloud-provider.json")),
        "unit must require explicit provider config"
    );
}

#[test]
fn broker_boundary_violations_fail_closed() {
    let broker = repo_config("skynet-cloud-broker.service");
    let private = broker.replace(
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "PrivateNetwork=yes\nRestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    );
    assert!(matches!(
        NetworkPolicy::CloudConsented.validate_unit(ProcessRole::CloudBroker, &private),
        Err(NetworkPolicyError::UnitBoundary { .. })
    ));
    let no_unix = broker.replace(
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "RestrictAddressFamilies=AF_INET AF_INET6",
    );
    assert!(matches!(
        NetworkPolicy::CloudConsented.validate_unit(ProcessRole::CloudBroker, &no_unix),
        Err(NetworkPolicyError::UnitBoundary { .. })
    ));
    let no_sandbox = broker.replace("NoNewPrivileges=yes", "NoNewPrivileges=no");
    assert!(matches!(
        NetworkPolicy::CloudConsented.validate_unit(ProcessRole::CloudBroker, &no_sandbox),
        Err(NetworkPolicyError::UnitBoundary { .. })
    ));
}

#[test]
fn local_agent_egress_drift_is_rejected() {
    let agent = repo_config("skynet-agent-local.service");
    let no_private = agent.replace("PrivateNetwork=yes", "PrivateNetwork=no");
    assert!(matches!(
        NetworkPolicy::LocalOnly.validate_unit(ProcessRole::LocalAgent, &no_private),
        Err(NetworkPolicyError::UnitBoundary { .. })
    ));
    let broad = agent.replace("IPAddressAllow=localhost", "IPAddressAllow=any");
    assert!(matches!(
        NetworkPolicy::LocalOnly.validate_unit(ProcessRole::LocalAgent, &broad),
        Err(NetworkPolicyError::UnitBoundary { .. })
    ));
}

#[test]
fn broker_requires_its_own_namespace_and_no_daemon_runtime() {
    let broker = repo_config("skynet-cloud-broker.service");
    for directive in [
        "NetworkNamespacePath=/run/netns/skynet-cloud",
        "InaccessiblePaths=-%t/skynet",
    ] {
        assert!(
            NetworkPolicy::HybridConsented
                .validate_unit(ProcessRole::CloudBroker, &broker.replace(directive, ""))
                .is_err()
        );
    }
    let agent = repo_config("skynet-agent-local.service");
    assert!(agent.contains("Environment=SKYNET_NETWORK_POLICY=local_only"));
    for unit in [agent, broker] {
        assert!(unit.contains(
            "UnsetEnvironment=HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy"
        ));
    }
}
