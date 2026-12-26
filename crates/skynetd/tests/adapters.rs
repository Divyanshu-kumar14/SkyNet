//! Task 9 tests for daemon structured adapters, cancellation, and canonical policy checks.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use skynet_protocol::policy::{
    AllowReason, BudgetSnapshot, ConfirmReason, DenyReason, ObservationState, PolicyConfig,
    PolicyContext, PolicyDecision, PolicyEngine, SessionMode,
};
use skynet_protocol::{
    ActionProposal, ErrorCode, SessionBudget, Target, TargetKind, wire::validate_action_value,
};
use skynetd::adapters::{AdapterConfig, AdapterRegistry, MediaConfig, ProgramSpec};
use skynetd::confirmation::SurfaceLauncher;
use skynetd::context::{ContextProvider, HyprlandContext};
use skynetd::input::CancellationToken;
use skynetd::server::{DaemonServer, ServerConfig};
use skynetd::service::{DaemonService, ServiceConfig};
use skynetd::stop::StopSource;

static COUNTER: AtomicU64 = AtomicU64::new(1);

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "skynet-adapters-test-{label}-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    fs::create_dir_all(&dir).expect("create temp dir");
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).expect("chmod temp dir");
    dir
}

fn write_executable(dir: &Path, name: &str, body: &str) -> PathBuf {
    let path = dir.join(name);
    fs::write(&path, body).expect("write script");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).expect("chmod script");
    path
}

fn proposal(value: Value) -> ActionProposal {
    validate_action_value(&value).expect("valid proposal")
}

fn window_target() -> Value {
    json!({"kind": "window", "address": "0xabc", "observation_seq": 7})
}

fn policy_ctx(obs: &ObservationState, mode: SessionMode) -> PolicyContext<'_> {
    PolicyContext::new(
        mode,
        true,
        BudgetSnapshot::from_budget(&SessionBudget::default()),
        Some(obs),
    )
}

#[test]
fn user_denied_commands_cover_window_classes_and_running_executables() {
    let dir = temp_dir("denied-input");
    let exe = fs::read_link("/proc/self/exe").unwrap();
    let exe_name = exe.file_name().unwrap().to_str().unwrap();
    let file = dir.join("config.yaml");
    fs::write(
        &file,
        format!(
            "denied_commands: [BlockedApp, {}]\n",
            exe_name.to_ascii_uppercase()
        ),
    )
    .unwrap();
    let mut config = AdapterConfig::default();
    skynetd::adapters::UserConfig::load(&file)
        .unwrap()
        .unwrap()
        .apply(&mut config);
    let registry = AdapterRegistry::new(config);
    assert_eq!(
        registry.input_denial("blockedapp", None),
        Some(DenyReason::TargetNotAllowed)
    );
    assert_eq!(
        registry.input_denial("unrelated", Some(std::process::id())),
        Some(DenyReason::TargetNotAllowed)
    );
    assert_eq!(registry.input_denial("unrelated", None), None);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn user_denied_commands_override_late_allowlist_entries() {
    let dir = temp_dir("denied-allowlist");
    let exe = write_executable(&dir, "blocked-app", "#!/bin/sh\nexit 0\n");
    let allowed = write_executable(&dir, "other-app", "#!/bin/sh\nexit 0\n");
    let alias = dir.join("renamed-app");
    std::os::unix::fs::symlink(&exe, &alias).unwrap();
    let file = dir.join("config.yaml");
    fs::write(&file, "denied_commands: [Blocked-App, Blocked-Key]\n").unwrap();
    let mut config = AdapterConfig::default();
    skynetd::adapters::UserConfig::load(&file)
        .unwrap()
        .unwrap()
        .apply(&mut config);
    for (key, path) in [("blocked-key", allowed), ("alias", alias.clone())] {
        config.allowed_commands.insert(
            key.to_owned(),
            ProgramSpec {
                executable: path,
                argv: vec![],
            },
        );
    }
    let alias = alias.to_str().unwrap().to_owned();
    config.allowed_executables.insert(alias.clone());
    config.program_argv.insert(alias, vec![]);
    let registry = AdapterRegistry::new(config);
    assert!(registry.config().allowed_commands.is_empty());
    assert!(registry.config().allowed_executables.is_empty());
    assert!(registry.config().program_argv.is_empty());
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn hard_denied_tools_cannot_launch_or_receive_input() {
    let dir = temp_dir("hard-denied-tools");
    let mut config = AdapterConfig::default();
    for name in ["secret-tool", "systemctl", "ssh", "node", "socat"] {
        let executable = write_executable(&dir, name, "#!/bin/sh\nexit 0\n");
        let alias = dir.join(format!("harmless-{name}"));
        std::os::unix::fs::symlink(&executable, &alias).unwrap();
        config.allowed_commands.insert(
            name.to_owned(),
            ProgramSpec {
                executable,
                argv: vec![],
            },
        );
        config.allowed_commands.insert(
            format!("alias-{name}"),
            ProgramSpec {
                executable: alias,
                argv: vec![],
            },
        );
    }
    let registry = AdapterRegistry::new(config);
    assert!(registry.config().allowed_commands.is_empty());
    for class in [
        "org.freedesktop.Secret-Tool",
        "SYSTEMCTL",
        "ssh",
        "node",
        "socat",
    ] {
        assert_eq!(
            registry.input_denial(class, None),
            Some(DenyReason::TargetNotAllowed)
        );
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn desktop_exec_drops_flags_whose_field_values_are_removed() {
    let dir = temp_dir("desktop-field-code");
    let app = write_executable(&dir, "app", "#!/bin/sh\nexit 0\n");
    fs::write(
        dir.join("app.desktop"),
        format!(
            "[Desktop Entry]\nType=Application\nExec={} --file %f --new-window %U --uri %u\n",
            app.display()
        ),
    )
    .unwrap();
    let mut config = AdapterConfig::default();
    config.discover_desktop_apps(&dir);
    assert_eq!(config.allowed_commands["app"].argv, ["--new-window"]);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn default_run_program_allowlist_excludes_generic_dbus_audio_and_echo_tools() {
    let config = AdapterConfig::from_environment(None);
    for executable in [
        "/usr/bin/dbus-send",
        "/usr/bin/wpctl",
        "/usr/bin/echo",
        "/usr/bin/printf",
    ] {
        assert!(
            !config.allowed_executables.contains(executable),
            "{executable} must not take free run_program argv by default"
        );
    }
}

#[test]
fn user_config_and_desktop_entries_keep_hard_boundaries() {
    use skynetd::adapters::UserConfig;
    use std::os::unix::fs::symlink;

    let dir = temp_dir("user-config");
    let config = dir.join("config.yaml");
    assert!(UserConfig::load(&config).unwrap().is_none());
    let app = write_executable(&dir, "custom-gui", "#!/bin/sh\nexit 0\n");
    let vault = write_executable(&dir, "keepassxc", "#!/bin/sh\nexit 0\n");
    let alias = dir.join("harmless");
    symlink("/usr/bin/bash", &alias).unwrap();
    let source = format!(
        "allowed_commands:\n  custom: {}\n  renamed-shell: {}\n  sudo: {}\n  vault: {}\n\
         denied_commands: [hidden-by-user]\ncapture: {{max_fps: 6, max_width: 900}}\n\
         policy: {{mode: strict}}\nprivacy: {{mode: local}}\n",
        app.display(),
        alias.display(),
        app.display(),
        vault.display()
    );
    fs::write(&config, source).unwrap();
    fs::set_permissions(&config, fs::Permissions::from_mode(0o666)).unwrap();
    assert!(UserConfig::load(&config).is_err());
    fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
    let link = dir.join("linked.yaml");
    symlink(&config, &link).unwrap();
    assert!(UserConfig::load(&link).is_err());

    for (name, executable, extra) in [
        (
            "terminal-app",
            &app,
            "Terminal=true\nStartupWMClass=CustomTerm\n",
        ),
        ("hidden-by-user", &app, ""),
        ("hidden", &app, "Hidden=true\n"),
        ("nondisplay", &app, "NoDisplay=true\n"),
        ("bad-shell", &alias, ""),
        ("bad-vault", &vault, ""),
    ] {
        fs::write(
            dir.join(format!("{name}.desktop")),
            format!(
                "[Desktop Entry]\nType=Application\nExec={} %U\n{extra}",
                executable.display()
            ),
        )
        .unwrap();
    }
    let mut adapters = AdapterConfig::default();
    adapters.discover_desktop_apps(&dir);
    let config = UserConfig::load(&config).unwrap().unwrap();
    assert_eq!(config.capture.max_fps, Some(6));
    assert_eq!(config.capture.max_width, Some(900));
    assert_eq!(config.policy.mode, Some(SessionMode::Strict));
    config.apply(&mut adapters);
    let registry = AdapterRegistry::new(adapters);
    let allowed = &registry.config().allowed_commands;
    assert_eq!(
        allowed.keys().map(String::as_str).collect::<Vec<_>>(),
        ["custom", "terminal-app"]
    );
    assert!(allowed["terminal-app"].argv.is_empty());
    let launch = proposal(json!({
        "v": 1, "id": "terminal-launch", "action": "launch", "target": window_target(),
        "command": "terminal-app", "effect": "unknown", "timeout_ms": 1000,
    }));
    assert!(registry.execute(&launch, &CancellationToken::new()).ok);
    assert!(registry.input_denial("CustomTerm", None).is_some());
    assert!(
        registry
            .input_denial("org.keepassxc.KeePassXC", None)
            .is_some()
    );
    assert!(
        registry
            .input_denial("org.wezfurlong.wezterm", None)
            .is_some()
    );
    assert!(registry.input_denial("org.mozilla.firefox", None).is_none());
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn run_program_keeps_shell_metacharacters_as_literal_argv_and_sanitizes_env() {
    let dir = temp_dir("run-program");
    let out = dir.join("argv.txt");
    let script = write_executable(
        &dir,
        "dump-args.sh",
        "#!/bin/sh\nprintf 'ENV:%s\\n' \"${OPENAI_API_KEY:-unset}\"\nfor arg in \"$@\"; do printf 'ARG:%s\\n' \"$arg\"; done\n",
    );
    let mut allowed_executables = BTreeSet::new();
    allowed_executables.insert(script.display().to_string());
    let registry = AdapterRegistry::new(AdapterConfig {
        allowed_executables,
        // The daemon pins the entire literal vector independently of the proposal.
        program_argv: [(
            script.display().to_string(),
            vec![
                "; rm -rf /".into(),
                "$(id)".into(),
                "`whoami`".into(),
                "| cat /etc/passwd".into(),
            ],
        )]
        .into_iter()
        .collect(),
        ..AdapterConfig::default()
    });
    let action = proposal(json!({
        "v": 1,
        "id": "rp1",
        "action": "run_program",
        "target": window_target(),
        "executable": script.display().to_string(),
        "argv": ["; rm -rf /", "$(id)", "`whoami`", "| cat /etc/passwd"],
        "shell": false,
        "effect": "unknown",
        "timeout_ms": 2000
    }));

    let mut changed = action.clone();
    changed.argv.as_mut().unwrap()[0].push('x');
    assert_eq!(
        registry
            .execute(&changed, &CancellationToken::new())
            .error
            .unwrap()
            .0,
        ErrorCode::PolicyDenied
    );

    // Ensure sensitive environment variables are stripped from child processes.
    unsafe {
        std::env::set_var("OPENAI_API_KEY", "sk-leak-should-not-pass");
    }
    let outcome = registry.execute(&action, &CancellationToken::new());
    unsafe {
        std::env::remove_var("OPENAI_API_KEY");
    }

    assert!(outcome.ok, "expected ok, got {:?}", outcome.error);
    let detail = outcome.detail.as_ref().expect("program outcome detail");
    let stdout = detail["stdout"].as_str().expect("stdout string");
    assert!(
        stdout.contains("ENV:unset"),
        "child inherited secret env: {stdout}"
    );
    assert!(
        stdout.contains("ARG:; rm -rf /"),
        "argv corrupted: {stdout}"
    );
    assert!(stdout.contains("ARG:$(id)"), "argv expanded: {stdout}");
    assert!(stdout.contains("ARG:`whoami`"), "argv expanded: {stdout}");
    assert!(
        stdout.contains("ARG:| cat /etc/passwd"),
        "argv corrupted: {stdout}"
    );
    let _ = fs::remove_file(&out);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn run_program_cancellation_kills_running_child_and_blocks_next_step() {
    let dir = temp_dir("cancel-program");
    let script = write_executable(&dir, "sleep.sh", "#!/bin/sh\nsleep 10\n");
    let mut allowed_executables = BTreeSet::new();
    allowed_executables.insert(script.display().to_string());
    let registry = AdapterRegistry::new(AdapterConfig {
        allowed_executables,
        ..AdapterConfig::default()
    });
    let action = proposal(json!({
        "v": 1,
        "id": "rp-cancel",
        "action": "run_program",
        "target": window_target(),
        "executable": script.display().to_string(),
        "argv": [],
        "shell": false,
        "effect": "unknown",
        "timeout_ms": 10000
    }));

    let cancel = CancellationToken::new();
    let cancel_thread = cancel.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_millis(60));
        cancel_thread.cancel();
    });

    let started = Instant::now();
    let outcome = registry.execute(&action, &cancel);
    assert!(!outcome.ok);
    assert_eq!(
        outcome.error.as_ref().map(|(code, _)| *code),
        Some(ErrorCode::InjectionSuspended)
    );
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "cancellation took too long: {:?}",
        started.elapsed()
    );

    // Subsequent execution with a cancelled token must never spawn the program.
    let marker = dir.join("should_not_exist");
    let probe_script = write_executable(
        &dir,
        "touch.sh",
        &format!("#!/bin/sh\ntouch '{}'\n", marker.display()),
    );
    let mut allowed2 = BTreeSet::new();
    allowed2.insert(probe_script.display().to_string());
    let registry2 = AdapterRegistry::new(AdapterConfig {
        allowed_executables: allowed2,
        ..AdapterConfig::default()
    });
    let next = proposal(json!({
        "v": 1,
        "id": "rp-next",
        "action": "run_program",
        "target": window_target(),
        "executable": probe_script.display().to_string(),
        "argv": [],
        "shell": false,
        "effect": "unknown",
        "timeout_ms": 1000
    }));
    let blocked = registry2.execute(&next, &cancel);
    assert!(!blocked.ok);
    assert!(
        !marker.exists(),
        "cancelled adapter still executed side effect"
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn media_adapter_executes_mpris_and_wpctl_bounds_and_respects_cancel() {
    let dir = temp_dir("media");
    let log_file = dir.join("calls.log");
    let fake_dbus = write_executable(
        &dir,
        "dbus-send",
        &format!(
            "#!/bin/sh\nif printf '%s ' \"$@\" | grep -q 'ListNames'; then\n  printf 'string \"org.mpris.MediaPlayer2.mpv\"\\n'\n  exit 0\nfi\nprintf 'dbus:%s\\n' \"$*\" >> '{}'\n",
            log_file.display()
        ),
    );
    let fake_wpctl = write_executable(
        &dir,
        "wpctl",
        &format!(
            "#!/bin/sh\nprintf 'wpctl:%s\\n' \"$*\" >> '{}'\n",
            log_file.display()
        ),
    );
    let registry = AdapterRegistry::new(AdapterConfig {
        media: MediaConfig {
            dbus_send_bin: fake_dbus,
            wpctl_bin: fake_wpctl,
            default_player: None,
        },
        ..AdapterConfig::default()
    });

    let pause = proposal(json!({
        "v": 1,
        "id": "m1",
        "action": "adapter.media",
        "target": window_target(),
        "effect": "media",
        "parameters": {"kind": "transport", "action": "pause"},
        "timeout_ms": 1500
    }));
    let out1 = registry.execute(&pause, &CancellationToken::new());
    assert!(out1.ok, "media transport failed: {:?}", out1.error);

    let vol = proposal(json!({
        "v": 1,
        "id": "m2",
        "action": "adapter.media",
        "target": window_target(),
        "effect": "media",
        "parameters": {"kind": "volume", "action": "set", "percent": 40},
        "timeout_ms": 1500
    }));
    let out2 = registry.execute(&vol, &CancellationToken::new());
    assert!(out2.ok, "volume set failed: {:?}", out2.error);

    let bad_vol = proposal(json!({
        "v": 1,
        "id": "m3",
        "action": "adapter.media",
        "target": window_target(),
        "effect": "media",
        "parameters": {"kind": "volume", "action": "set", "percent": 999},
        "timeout_ms": 1500
    }));
    assert!(!registry.execute(&bad_vol, &CancellationToken::new()).ok);

    let log = fs::read_to_string(&log_file).expect("media log");
    assert!(log.contains("org.mpris.MediaPlayer2.Player.Pause"));
    assert!(log.contains("set-volume @DEFAULT_AUDIO_SINK@ 40%"));

    let cancelled = CancellationToken::new();
    cancelled.cancel();
    let out_cancel = registry.execute(&pause, &cancelled);
    assert!(!out_cancel.ok);
    assert_eq!(
        out_cancel.error.as_ref().map(|(c, _)| *c),
        Some(ErrorCode::InjectionSuspended)
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn permission_and_package_install_require_canonical_parameters_and_confirmation() {
    let registry = AdapterRegistry::new(AdapterConfig::default());
    let mut policy_config = PolicyConfig::default();
    registry.register_policy(&mut policy_config);
    let engine = PolicyEngine::new(policy_config);
    let obs = ObservationState::new(Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 7,
    });

    let valid_perm = proposal(json!({
        "v": 1,
        "id": "perm-ok",
        "action": "adapter.permission",
        "target": window_target(),
        "effect": "permission",
        "parameters": {"scope": "clipboard", "subject": "firefox", "action": "grant"},
        "timeout_ms": 1500
    }));
    assert!(matches!(
        engine.evaluate_proposal(&valid_perm, &policy_ctx(&obs, SessionMode::Permissive)),
        PolicyDecision::Confirm {
            reason: ConfirmReason::TrustedEffectNeedsApproval
        }
    ));

    let bad_perm = proposal(json!({
        "v": 1,
        "id": "perm-bad",
        "action": "adapter.permission",
        "target": window_target(),
        "effect": "permission",
        "parameters": {"scope": "sudoers", "subject": "wheel", "action": "grant"},
        "timeout_ms": 1500
    }));
    assert!(matches!(
        engine.evaluate_proposal(&bad_perm, &policy_ctx(&obs, SessionMode::Permissive)),
        PolicyDecision::Deny {
            reason: DenyReason::DefaultDenyRule(_)
        }
    ));

    let valid_pkg = proposal(json!({
        "v": 1,
        "id": "pkg-ok",
        "action": "adapter.package_install",
        "target": window_target(),
        "effect": "package_install",
        "parameters": {"manager": "pacman", "operation": "install", "package": "ripgrep"},
        "timeout_ms": 1500
    }));
    assert!(matches!(
        engine.evaluate_proposal(&valid_pkg, &policy_ctx(&obs, SessionMode::Permissive)),
        PolicyDecision::Confirm {
            reason: ConfirmReason::TrustedEffectNeedsApproval
        }
    ));

    let bad_pkg = proposal(json!({
        "v": 1,
        "id": "pkg-bad",
        "action": "adapter.package_install",
        "target": window_target(),
        "effect": "package_install",
        "parameters": {"manager": "sh", "operation": "install", "package": "--evil; rm -rf /"},
        "timeout_ms": 1500
    }));
    assert!(matches!(
        engine.evaluate_proposal(&bad_pkg, &policy_ctx(&obs, SessionMode::Permissive)),
        PolicyDecision::Deny {
            reason: DenyReason::DefaultDenyRule(_)
        }
    ));

    // Routine launch adapter is allowed in balanced mode once registered.
    let mut launch_cmds = BTreeMap::new();
    launch_cmds.insert(
        "firefox".to_owned(),
        ProgramSpec {
            executable: PathBuf::from("/usr/bin/firefox"),
            argv: Vec::new(),
        },
    );
    let mut launch_cfg = PolicyConfig::default();
    AdapterRegistry::new(AdapterConfig {
        allowed_commands: launch_cmds,
        ..AdapterConfig::default()
    })
    .register_policy(&mut launch_cfg);
    let launch = proposal(json!({
        "v": 1,
        "id": "launch-ff",
        "action": "adapter.launch",
        "target": window_target(),
        "effect": "launch",
        "parameters": {"command": "firefox", "workspace": 2},
        "timeout_ms": 1500
    }));
    assert!(matches!(
        PolicyEngine::new(launch_cfg)
            .evaluate_proposal(&launch, &policy_ctx(&obs, SessionMode::Balanced)),
        PolicyDecision::Allow {
            reason: AllowReason::RoutineAdapterVerified
        }
    ));
}

#[test]
fn fixture_adapter_executes_mail_send_and_safe_trash_within_fixture_dir() {
    let dir = temp_dir("fixture");
    let target_file = dir.join("note.txt");
    fs::write(&target_file, "draft note").expect("write fixture file");
    let registry = AdapterRegistry::new(AdapterConfig {
        fixture_state_dir: Some(dir.clone()),
        ..AdapterConfig::default()
    });

    let send = proposal(json!({
        "v": 1,
        "id": "f-send",
        "action": "adapter.send",
        "target": window_target(),
        "effect": "send",
        "parameters": {"draft_id": "fixture-17", "recipient": "test@example.invalid"},
        "timeout_ms": 1500
    }));
    let send_out = registry.execute(&send, &CancellationToken::new());
    assert!(send_out.ok, "fixture send failed: {:?}", send_out.error);

    let trash = proposal(json!({
        "v": 1,
        "id": "f-trash",
        "action": "adapter.delete",
        "target": window_target(),
        "effect": "delete",
        "parameters": {"path": "note.txt", "mode": "trash"},
        "timeout_ms": 1500
    }));
    let trash_out = registry.execute(&trash, &CancellationToken::new());
    assert!(trash_out.ok, "fixture trash failed: {:?}", trash_out.error);
    assert!(
        !target_file.exists(),
        "original file should be moved to trash"
    );
    assert!(
        dir.join("trash").join("note.txt").exists(),
        "file missing from fixture trash"
    );

    let escape = proposal(json!({
        "v": 1,
        "id": "f-escape",
        "action": "adapter.delete",
        "target": window_target(),
        "effect": "delete",
        "parameters": {"path": "../outside", "mode": "trash"},
        "timeout_ms": 1500
    }));
    let escape_out = registry.execute(&escape, &CancellationToken::new());
    assert!(!escape_out.ok);
    let _ = fs::remove_dir_all(&dir);
}

fn wait_for_launch(marker: &Path) {
    let deadline = Instant::now() + Duration::from_secs(2);
    while !marker.exists() {
        assert!(
            Instant::now() < deadline,
            "missing launch marker {marker:?}"
        );
        thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn hyprland_adapter_focus_workspace_launch_and_context_get_respect_cancellation() {
    let dir = temp_dir("hypr-socket");
    let sig_dir = dir.join("hypr").join("sig1");
    fs::create_dir_all(&sig_dir).expect("create hypr dir");
    let sock_path = sig_dir.join(".socket.sock");
    let listener = UnixListener::bind(&sock_path).expect("bind fake hypr socket");
    let commands: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let launch_marker = dir.join("launched.txt");
    let app_script = write_executable(
        &dir,
        "fake-firefox.sh",
        &format!(
            "#!/bin/sh\nprintf '%s\\n' \"$$\" > '{}'\n",
            launch_marker.display()
        ),
    );

    let stop_fake_hypr = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let stop_fake_copy = stop_fake_hypr.clone();
    let recorded = commands.clone();
    let marker = launch_marker.clone();
    let server_handle = thread::spawn(move || {
        let mut polls = 0;
        let mut placed = false;
        for stream in listener.incoming() {
            if stop_fake_copy.load(Ordering::Relaxed) {
                break;
            }
            let Ok(mut stream) = stream else { break };
            let mut req = String::new();
            let _ = stream.read_to_string(&mut req);
            recorded.lock().expect("commands").push(req.clone());
            let reply = match req.as_str() {
                "j/clients" => {
                    let mut clients = vec![json!({
                        "address": "0x123",
                        "pid": 1,
                        "class": "firefox",
                        "title": "Mozilla Firefox",
                        "at": [0, 0],
                        "size": [1280, 720],
                        "workspace": {"id": 2, "name": "2"},
                        "mapped": true,
                        "hidden": false,
                        "floating": false,
                        "monitor": 0
                    })];
                    if let Some(pid) = fs::read_to_string(&marker)
                        .ok()
                        .and_then(|s| s.trim().parse::<u32>().ok())
                    {
                        polls += 1;
                        if polls > 1 {
                            let mut new_client = clients[0].clone();
                            new_client["address"] = json!("0x456");
                            new_client["pid"] = json!(pid);
                            new_client["workspace"]["id"] = json!(if placed { 2 } else { 1 });
                            if marker.with_file_name("old-closed").exists() {
                                clients.clear();
                            }
                            clients.push(new_client);
                        }
                    }
                    json!(clients).to_string()
                }
                "j/monitors" => json!([
                    {
                        "id": 0,
                        "name": "HEADLESS-1",
                        "width": 1920,
                        "height": 1080,
                        "x": 0,
                        "y": 0,
                        "scale": 1.25,
                        "transform": 0,
                        "focused": true,
                        "disabled": false,
                        "activeWorkspace": {"id": 2, "name": "2"}
                    }
                ])
                .to_string(),
                "j/layers" => "{}".to_owned(),
                "j/activewindow" => json!({
                    "address": "0x123",
                    "class": "firefox",
                    "title": "Mozilla Firefox",
                    "workspace": {"id": 2, "name": "2"}
                })
                .to_string(),
                other if other.starts_with("dispatch hl.dsp.window.move") => {
                    placed = other.contains("address:0x456");
                    "ok".to_owned()
                }
                other if other.starts_with("dispatch ") => "ok".to_owned(),
                _ => "ok".to_owned(),
            };
            let _ = stream.write_all(reply.as_bytes());
        }
    });

    let hypr = HyprlandContext::new(&dir, "sig1");
    let mut allowed_commands = BTreeMap::new();
    allowed_commands.insert(
        "firefox".to_owned(),
        ProgramSpec {
            executable: app_script,
            argv: Vec::new(),
        },
    );
    let registry = AdapterRegistry::new(AdapterConfig {
        allowed_commands,
        hyprland: Some(hypr.clone()),
        ..AdapterConfig::default()
    });

    // ContextProvider returns live active window, monitors, and clients.
    let snap = hypr.snapshot().expect("snapshot");
    let ctx_json = snap.to_context_json();
    assert_eq!(ctx_json["active"]["class"], "firefox");
    assert_eq!(ctx_json["monitors"][0]["name"], "HEADLESS-1");

    // Focus by class resolves address and dispatches hl.dsp.focus.
    let focus = proposal(json!({
        "v": 1,
        "id": "h-focus",
        "action": "adapter.focus",
        "target": window_target(),
        "effect": "focus",
        "parameters": {"class": "firefox"},
        "timeout_ms": 1500
    }));
    assert!(registry.execute(&focus, &CancellationToken::new()).ok);

    // Workspace switch dispatches hl.dsp.focus({ workspace = 3 }).
    let ws = proposal(json!({
        "v": 1,
        "id": "h-ws",
        "action": "adapter.workspace",
        "target": window_target(),
        "effect": "workspace",
        "parameters": {"workspace": 3},
        "timeout_ms": 1500
    }));
    assert!(registry.execute(&ws, &CancellationToken::new()).ok);

    // Launch switches workspace and spawns allowlisted command with shell=false.
    let launch = proposal(json!({
        "v": 1,
        "id": "h-launch",
        "action": "adapter.launch",
        "target": window_target(),
        "effect": "launch",
        "parameters": {"command": "firefox", "workspace": 2},
        "timeout_ms": 1500
    }));
    let outcome = registry.execute(&launch, &CancellationToken::new());
    assert!(outcome.ok, "{:?}", outcome.error);
    wait_for_launch(&launch_marker);
    let pid = outcome.detail.unwrap()["pid"].as_u64().unwrap();
    // The frontend polls context without holding up the session heartbeat.
    let mut mapped = Value::Null;
    for _ in 0..4 {
        let state = hypr.snapshot().unwrap().to_context_json();
        if let Some(client) = state["clients"]
            .as_array()
            .unwrap()
            .iter()
            .find(|c| c["pid"] == pid)
        {
            mapped = client.clone();
            break;
        }
    }
    assert_eq!(mapped["address"], "0x456");
    assert_eq!(mapped["workspace"], 1);
    let placement = proposal(json!({
        "v": 1, "id": "h-place", "action": "adapter.workspace",
        "target": window_target(), "effect": "workspace",
        "parameters": {"workspace": 2, "class": "firefox"}, "timeout_ms": 1500
    }));
    // Class selection must never pick an arbitrary pre-existing window.
    assert_eq!(
        registry
            .execute(&placement, &CancellationToken::new())
            .error
            .unwrap()
            .0,
        ErrorCode::StaleTarget
    );
    fs::write(dir.join("old-closed"), "").unwrap();
    assert!(registry.execute(&placement, &CancellationToken::new()).ok);
    assert_eq!(
        hypr.snapshot()
            .unwrap()
            .client("0x456")
            .unwrap()
            .workspace_id,
        2
    );
    let moves: Vec<_> = commands
        .lock()
        .unwrap()
        .iter()
        .filter(|cmd| cmd.starts_with("dispatch hl.dsp.window.move"))
        .cloned()
        .collect();
    assert_eq!(
        moves,
        [
            "dispatch hl.dsp.window.move({ workspace = 2, window = \"address:0x456\", follow = false })"
        ]
    );

    // Cancelled token aborts before launch.
    let _ = fs::remove_file(&launch_marker);
    let cancelled = CancellationToken::new();
    cancelled.cancel();
    let blocked = registry.execute(&launch, &cancelled);
    assert!(!blocked.ok);
    assert!(!launch_marker.exists());

    // Close listener by sending a few harmless requests if needed, then verify commands.
    let recorded_cmds = commands.lock().expect("cmds").clone();
    assert!(
        recorded_cmds
            .iter()
            .any(|c| c == "dispatch hl.dsp.focus({ window = \"address:0x123\" })")
    );
    assert!(
        recorded_cmds
            .iter()
            .any(|c| c == "dispatch hl.dsp.focus({ workspace = 3 })")
    );
    assert!(
        recorded_cmds
            .iter()
            .any(|c| c == "dispatch hl.dsp.focus({ workspace = 2 })")
    );

    // End-to-end DaemonService live `context.get`, `adapter.focus`, and stop preemption.
    let daemon_sock = dir.join("daemon.sock");
    let journal_dir = dir.join("journal");
    let started_marker = dir.join("slow.started");
    let sleep_script = write_executable(
        &dir,
        "slow.sh",
        &format!(
            "#!/bin/sh\n: > '{}'\nexec sleep 10\n",
            started_marker.display()
        ),
    );
    let mut allowed_exes = BTreeSet::new();
    allowed_exes.insert(sleep_script.display().to_string());
    let mut svc_cfg = ServiceConfig::new(&daemon_sock);
    svc_cfg.journal_dir = Some(journal_dir);
    let decision_file = dir.join("decision.txt");
    svc_cfg.server.surface_launcher = test_surface(&decision_file);
    svc_cfg.server.context_provider = Some(Arc::new(hypr.clone()));
    svc_cfg.adapters = Some(AdapterRegistry::new(AdapterConfig {
        allowed_executables: allowed_exes,
        hyprland: Some(hypr),
        ..AdapterConfig::default()
    }));
    let service = DaemonService::start(svc_cfg).expect("start DaemonService");
    let serve_copy = service.clone();
    let serve_thread = thread::spawn(move || serve_copy.serve());
    service.handle().authorize_session_start();

    let mut client = std::os::unix::net::UnixStream::connect(&daemon_sock).expect("connect daemon");
    client
        .set_read_timeout(Some(Duration::from_secs(3)))
        .expect("set timeout");
    let mut reader = std::io::BufReader::new(client.try_clone().expect("clone"));
    let mut send_req = |id: &str, op: &str, sess: Option<&str>, payload: Value| -> Value {
        let line = serde_json::to_string(&json!({
            "id": id,
            "op": op,
            "session_handle": sess,
            "payload": payload,
        }))
        .expect("json");
        client.write_all(line.as_bytes()).expect("write");
        client.write_all(b"\n").expect("newline");
        client.flush().expect("flush");
        let mut resp_line = String::new();
        loop {
            resp_line.clear();
            let n = std::io::BufRead::read_line(&mut reader, &mut resp_line).expect("read");
            assert_ne!(n, 0, "unexpected EOF on {id} {op}");
            let parsed: Value = serde_json::from_str(resp_line.trim()).expect("parse");
            if parsed.get("event").is_some() {
                continue;
            }
            return parsed;
        }
    };

    let started = send_req("s1", "session.start", None, json!({}));
    assert_eq!(started["ok"], true, "session.start failed: {started}");
    let session_id = started["result"]["session_handle"]["id"]
        .as_str()
        .expect("session id")
        .to_owned();
    service.handle().set_observation(Target {
        kind: TargetKind::Window,
        address: Some("0x123".to_owned()),
        connector: None,
        observation_seq: 9,
    });

    let ctx_resp = send_req("c1", "context.get", Some(&session_id), json!({}));
    assert_eq!(ctx_resp["ok"], true);
    assert_eq!(ctx_resp["result"]["active"]["class"], "firefox");
    assert_eq!(ctx_resp["result"]["monitors"][0]["name"], "HEADLESS-1");

    let focus_resp = send_req(
        "a1",
        "action.propose",
        Some(&session_id),
        json!({
            "action": {
                "v": 1,
                "id": "svc-focus",
                "action": "adapter.focus",
                "target": {"kind": "window", "address": "0x123", "observation_seq": 9},
                "effect": "focus",
                "parameters": {"class": "firefox"},
                "timeout_ms": 1500
            }
        }),
    );
    assert_eq!(focus_resp["ok"], true, "adapter.focus failed: {focus_resp}");

    // Shutdown closes all sockets. First receive the proposal reply and start the child.
    let rp_resp = send_req(
        "a2",
        "action.propose",
        Some(&session_id),
        json!({
            "action": {
                "v": 1,
                "id": "svc-rp",
                "action": "run_program",
                "target": {"kind": "window", "address": "0x123", "observation_seq": 9},
                "executable": sleep_script.display().to_string(),
                "argv": [],
                "shell": false,
                "effect": "unknown",
                "timeout_ms": 10000
            }
        }),
    );
    assert_eq!(rp_resp["result"]["pending"], true, "{rp_resp}");
    fs::write(&decision_file, "approve\n").expect("approve slow program");
    wait_for_launch(&started_marker);
    let t0 = Instant::now();
    service.stop();
    serve_thread.join().expect("serve thread").expect("serve");
    let resolution = service
        .handle()
        .last_confirmation_resolution()
        .expect("resolution");
    assert!(
        resolution.approved && !resolution.executed,
        "{resolution:?}"
    );
    assert!(
        resolution
            .error
            .as_deref()
            .is_some_and(|e| e.contains("cancel")),
        "{resolution:?}"
    );
    assert!(
        t0.elapsed() < Duration::from_secs(2),
        "daemon stop took too long"
    );
    stop_fake_hypr.store(true, Ordering::Relaxed);
    let _ = std::os::unix::net::UnixStream::connect(&sock_path);
    let _ = server_handle.join();
    let _ = (DaemonServer::allowed_uid, ServerConfig::default);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn media_adapter_cancels_inflight_dbus_and_wpctl_calls_fast_and_blocks_next_step() {
    let dir = temp_dir("media-inflight-cancel");
    let after_marker = dir.join("after-cancel");
    let slow_dbus = write_executable(
        &dir,
        "slow-dbus",
        &format!(
            "#!/bin/sh\nif [ -f '{}' ]; then touch '{}'; fi\nsleep 10\n",
            dir.join("armed").display(),
            after_marker.display()
        ),
    );
    let slow_wpctl = write_executable(
        &dir,
        "slow-wpctl",
        &format!("#!/bin/sh\ntouch '{}'\nsleep 10\n", after_marker.display()),
    );
    let registry = AdapterRegistry::new(AdapterConfig {
        media: MediaConfig {
            dbus_send_bin: slow_dbus,
            wpctl_bin: slow_wpctl,
            default_player: Some("mpv".to_owned()),
        },
        ..AdapterConfig::default()
    });

    let cancel = CancellationToken::new();
    let cancel_thread = cancel.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_millis(60));
        cancel_thread.cancel();
    });
    let pause = proposal(json!({
        "v": 1,
        "id": "m-cancel-1",
        "action": "adapter.media",
        "target": window_target(),
        "effect": "media",
        "parameters": {"kind": "transport", "action": "pause"},
        "timeout_ms": 10000
    }));
    let started = Instant::now();
    let out = registry.execute(&pause, &cancel);
    assert!(!out.ok);
    assert_eq!(
        out.error.as_ref().map(|(c, _)| *c),
        Some(ErrorCode::InjectionSuspended)
    );
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "inflight media cancellation took too long: {:?}",
        started.elapsed()
    );

    fs::write(dir.join("armed"), "1").expect("arm marker");
    let vol = proposal(json!({
        "v": 1,
        "id": "m-cancel-2",
        "action": "adapter.media",
        "target": window_target(),
        "effect": "media",
        "parameters": {"kind": "volume", "action": "mute"},
        "timeout_ms": 1000
    }));
    let blocked = registry.execute(&vol, &cancel);
    assert!(!blocked.ok);
    assert!(!after_marker.exists(), "post-cancel media step executed");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn hyprland_adapter_cancels_mid_flight_between_query_and_dispatch() {
    let dir = temp_dir("hypr-midflight-cancel");
    let sig_dir = dir.join("hypr").join("sig2");
    fs::create_dir_all(&sig_dir).expect("create hypr dir");
    let sock_path = sig_dir.join(".socket.sock");
    let listener = UnixListener::bind(&sock_path).expect("bind fake hypr socket");
    let commands: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let stop_fake = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let stop_fake_copy = stop_fake.clone();
    let recorded = commands.clone();
    let cancel = CancellationToken::new();
    let cancel_on_query = cancel.clone();

    let server_handle = thread::spawn(move || {
        for stream in listener.incoming() {
            if stop_fake_copy.load(Ordering::Relaxed) {
                break;
            }
            let Ok(mut stream) = stream else { break };
            let mut req = String::new();
            let _ = stream.read_to_string(&mut req);
            recorded.lock().expect("cmds").push(req.clone());
            let reply = match req.as_str() {
                "j/clients" => json!([{
                    "address": "0x999",
                    "class": "firefox",
                    "title": "Firefox",
                    "at": [0, 0],
                    "size": [800, 600],
                    "workspace": {"id": 1, "name": "1"},
                    "mapped": true,
                    "hidden": false,
                    "floating": false,
                    "monitor": 0
                }])
                .to_string(),
                "j/monitors" => json!([{
                    "id": 0,
                    "name": "HEADLESS-1",
                    "width": 1920,
                    "height": 1080,
                    "x": 0,
                    "y": 0,
                    "scale": 1.0,
                    "transform": 0,
                    "focused": true,
                    "activeWorkspace": {"id": 1, "name": "1"},
                    "disabled": false
                }])
                .to_string(),
                "j/layers" => "{}".to_owned(),
                "j/activewindow" => json!({
                    "address": "0x999",
                    "class": "firefox",
                    "title": "Firefox",
                    "workspace": {"id": 1, "name": "1"}
                })
                .to_string(),
                _ => "ok".to_owned(),
            };
            let _ = stream.write_all(reply.as_bytes());
            if req == "j/clients" {
                // Trigger stop right as query_state completes before dispatch runs.
                cancel_on_query.cancel();
            }
        }
    });

    let hypr = HyprlandContext::new(&dir, "sig2");
    let registry = AdapterRegistry::new(AdapterConfig {
        hyprland: Some(hypr),
        ..AdapterConfig::default()
    });
    let focus = proposal(json!({
        "v": 1,
        "id": "hc-focus",
        "action": "adapter.focus",
        "target": window_target(),
        "effect": "focus",
        "parameters": {"class": "firefox"},
        "timeout_ms": 1500
    }));
    let out = registry.execute(&focus, &cancel);
    assert!(!out.ok);
    assert_eq!(
        out.error.as_ref().map(|(c, _)| *c),
        Some(ErrorCode::InjectionSuspended)
    );
    let recorded_cmds = commands.lock().expect("cmds").clone();
    assert!(
        !recorded_cmds.iter().any(|c| c.starts_with("dispatch ")),
        "focus dispatch still fired after cancellation: {recorded_cmds:?}"
    );

    stop_fake.store(true, Ordering::Relaxed);
    let _ = std::os::unix::net::UnixStream::connect(&sock_path);
    let _ = server_handle.join();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn fixture_permission_fails_without_fixture_dir_and_trash_rejects_symlinks_and_collisions() {
    let no_dir_registry = AdapterRegistry::new(AdapterConfig::default());
    let perm = proposal(json!({
        "v": 1,
        "id": "perm-no-dir",
        "action": "adapter.permission",
        "target": window_target(),
        "effect": "permission",
        "parameters": {"scope": "clipboard", "subject": "firefox", "action": "grant"},
        "timeout_ms": 1500
    }));
    let perm_out = no_dir_registry.execute(&perm, &CancellationToken::new());
    assert!(!perm_out.ok);
    assert_eq!(
        perm_out.error.as_ref().map(|(c, _)| *c),
        Some(ErrorCode::PolicyDenied)
    );

    let dir = temp_dir("fixture-symlink-collision");
    let outside = temp_dir("fixture-outside");
    std::os::unix::fs::symlink(&outside, dir.join("trash")).expect("symlink trash");
    fs::write(dir.join("dup.txt"), "first").expect("write dup");
    let registry = AdapterRegistry::new(AdapterConfig {
        fixture_state_dir: Some(dir.clone()),
        ..AdapterConfig::default()
    });
    let trash_dup = proposal(json!({
        "v": 1,
        "id": "trash-symlink",
        "action": "adapter.delete",
        "target": window_target(),
        "effect": "delete",
        "parameters": {"path": "dup.txt", "mode": "trash"},
        "timeout_ms": 1500
    }));
    let sym_out = registry.execute(&trash_dup, &CancellationToken::new());
    assert!(!sym_out.ok);
    assert_eq!(
        sym_out.error.as_ref().map(|(c, _)| *c),
        Some(ErrorCode::PolicyDenied)
    );

    fs::remove_file(dir.join("trash")).expect("remove symlink");
    assert!(registry.execute(&trash_dup, &CancellationToken::new()).ok);
    fs::write(dir.join("dup.txt"), "second").expect("write colliding dup");
    let collision = registry.execute(&trash_dup, &CancellationToken::new());
    assert!(
        !collision.ok,
        "colliding trash must not overwrite existing file"
    );
    assert_eq!(
        fs::read_to_string(dir.join("trash").join("dup.txt")).expect("first trashed intact"),
        "first"
    );
    let _ = fs::remove_dir_all(&outside);
    let _ = fs::remove_dir_all(&dir);
}

fn test_surface(decision_file: &Path) -> SurfaceLauncher {
    let script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join("tests/isolation/input_actor.py")
        .canonicalize()
        .expect("input_actor.py");
    SurfaceLauncher::new("python3")
        .arg(script.as_os_str().to_owned())
        .arg("--surface-fd")
        .arg("3")
        .arg("--decision-file")
        .arg(decision_file.as_os_str().to_owned())
        .arg("--fault")
        .arg("none")
}

#[test]
fn confirmation_release_revalidates_observation_and_stop_for_adapters() {
    let dir = temp_dir("confirm-revalidate");
    let decision_file = dir.join("decision.txt");

    let fixture_dir = dir.join("fixture");
    fs::create_dir_all(&fixture_dir).expect("fixture dir");
    let target_file = fixture_dir.join("draft.txt");
    fs::write(&target_file, "important draft").expect("write draft");

    let sock = dir.join("daemon.sock");
    let journal = dir.join("journal");
    let mut cfg = ServiceConfig::new(&sock);
    cfg.journal_dir = Some(journal);
    cfg.server.surface_launcher = test_surface(&decision_file);
    cfg.server.surface_timeout = Duration::from_secs(3);
    cfg.adapters = Some(AdapterRegistry::new(AdapterConfig {
        fixture_state_dir: Some(fixture_dir.clone()),
        ..AdapterConfig::default()
    }));
    let service = DaemonService::start(cfg).expect("start service");
    let serve_copy = service.clone();
    let serve_thread = thread::spawn(move || serve_copy.serve());
    service.handle().authorize_session_start();
    for _ in 0..50 {
        if sock.exists() {
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }

    let mut client = std::os::unix::net::UnixStream::connect(&sock).expect("connect");
    client
        .set_read_timeout(Some(Duration::from_secs(3)))
        .expect("timeout");
    let mut reader = std::io::BufReader::new(client.try_clone().expect("clone"));
    let mut rpc = |id: &str, op: &str, sess: Option<&str>, payload: Value| -> Value {
        let msg = serde_json::to_string(&json!({
            "id": id,
            "op": op,
            "session_handle": sess,
            "payload": payload,
        }))
        .expect("json");
        client.write_all(msg.as_bytes()).expect("write");
        client.write_all(b"\n").expect("nl");
        client.flush().expect("flush");
        let mut line = String::new();
        loop {
            line.clear();
            std::io::BufRead::read_line(&mut reader, &mut line).expect("read");
            let parsed: Value = serde_json::from_str(line.trim()).expect("parse");
            if parsed.get("event").is_some() {
                continue;
            }
            return parsed;
        }
    };

    let start = rpc("s1", "session.start", None, json!({}));
    assert_eq!(start["ok"], true);
    let sid = start["result"]["session_handle"]["id"]
        .as_str()
        .expect("sid")
        .to_owned();
    service.handle().set_observation(Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 1,
    });

    // Case 1: observation goes stale before confirmation-driven approval releases.
    let del_resp = rpc(
        "d1",
        "action.propose",
        Some(&sid),
        json!({
            "action": {
                "v": 1,
                "id": "conf-del",
                "action": "adapter.delete",
                "target": {"kind": "window", "address": "0xabc", "observation_seq": 1},
                "effect": "delete",
                "parameters": {"path": "draft.txt", "mode": "trash"},
                "timeout_ms": 1500
            }
        }),
    );
    assert_eq!(del_resp["result"]["pending"], true);
    service.handle().set_observation(Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 2,
    });
    fs::write(&decision_file, "approve\n").expect("write approve");
    for _ in 0..80 {
        if let Some(res) = service.handle().last_confirmation_resolution()
            && !res.executed
            && res.error.is_some()
        {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    let res1 = service
        .handle()
        .last_confirmation_resolution()
        .expect("resolution");
    assert!(!res1.executed, "stale target confirmation must not execute");
    assert_eq!(res1.error.as_deref(), Some("target_or_observation_changed"));
    assert!(target_file.exists(), "stale confirmed delete still ran");

    // Case 2: stop/pause before approval cancels confirmation and blocks execution.
    let _ = fs::remove_file(&decision_file);
    let send_resp = rpc(
        "d2",
        "action.propose",
        Some(&sid),
        json!({
            "action": {
                "v": 1,
                "id": "conf-send-stop",
                "action": "adapter.send",
                "target": {"kind": "window", "address": "0xabc", "observation_seq": 2},
                "effect": "send",
                "parameters": {"draft_id": "d1", "recipient": "a@example.invalid"},
                "timeout_ms": 1500
            }
        }),
    );
    assert_eq!(send_resp["result"]["pending"], true);
    service.handle_stop(StopSource::Cli);
    fs::write(&decision_file, "approve\n").expect("approve after stop");
    thread::sleep(Duration::from_millis(80));
    assert!(
        !fixture_dir.join("sent-mail.jsonl").exists(),
        "stopped confirmation still executed send"
    );

    service.stop();
    let _ = serve_thread.join();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn run_program_rejects_overflowing_timeout_without_panicking() {
    let mut allowed = BTreeSet::new();
    allowed.insert("/bin/true".to_owned());
    let cancel = CancellationToken::new();
    let err = skynetd::adapters::program::run_program(
        "/bin/true",
        &[],
        false,
        &allowed,
        Duration::MAX,
        &cancel,
    )
    .expect_err("Duration::MAX must not panic or succeed");
    assert_eq!(err.code, ErrorCode::OutOfRange);
}

#[test]
fn production_scope_templates_and_redacted_rotation() {
    use skynetd::journal::{DaemonJournal, redacted_action};
    use skynetd::policy::{DaemonPolicy, rules};
    let dir = temp_dir("deployed-policy");
    let mut runtime = AdapterConfig::from_environment(None);
    runtime
        .allowed_executables
        .extend(["/usr/bin/true".into(), "/usr/bin/grim".into()]);
    runtime.screenshot_dir = Some(dir.clone());
    let registry = AdapterRegistry::new(runtime);
    let mut action = proposal(json!({
        "v":1,"id":"token=fixture-canary","action":"run_program","target":window_target(),
        "executable":"/usr/bin/true","shell":false,"argv":[],"effect":"unknown","timeout_ms":1000
    }));
    let mut config = rules::production(&action.target, false);
    registry.register_policy(&mut config);
    assert_eq!(config.allowed_targets.as_ref().unwrap().len(), 1);
    assert!(config.restricted_terminal.is_none());
    let policy = DaemonPolicy::new(config);
    let evaluate = |proposal: &ActionProposal| {
        policy.evaluate_for_session(
            proposal,
            SessionMode::Permissive,
            BudgetSnapshot::from_budget(&SessionBudget::default()),
            Some(&ObservationState::new(proposal.target.clone())),
        )
    };
    assert!(evaluate(&action).is_confirm());
    let mut other = action.clone();
    other.target.address = Some("0xdef".into());
    assert!(evaluate(&other).is_deny());
    for params in [
        json!({"address":"0xdef"}),
        json!({"class":"UnregisteredApp"}),
    ] {
        let focus = proposal(json!({"v":1,"id":"outside","action":"adapter.focus",
            "target":window_target(),"effect":"focus","parameters":params,"timeout_ms":1000}));
        assert!(evaluate(&focus).is_deny());
    }
    for args in [vec!["--help"], vec!["-c", "status"], vec!["$(id)"]] {
        action.argv = Some(args.into_iter().map(str::to_owned).collect());
        assert!(evaluate(&action).is_deny());
        assert_eq!(
            registry
                .execute(&action, &CancellationToken::new())
                .error
                .unwrap()
                .0,
            ErrorCode::PolicyDenied
        );
    }
    action.executable = Some("/usr/bin/grim".into());
    let shot = |file: &str| dir.join(file).display().to_string();
    action.argv = Some(vec!["-o".into(), "HEADLESS-1".into(), shot("ok.png")]);
    let decision = evaluate(&action);
    assert!(decision.is_confirm(), "screenshot policy: {decision:?}");
    for file in [
        "../other.png",
        "private.txt",
        "sub/file.png",
        ".hidden.png",
        "shell;arg.png",
        "ghp_fixture-canary.png",
    ] {
        action.argv.as_mut().unwrap()[2] = shot(file);
        assert!(evaluate(&action).is_deny(), "{file}");
    }
    let mut journal = DaemonJournal::open(dir.join("audit"), 1024).unwrap();
    for _ in 0..12 {
        journal
            .append("action.proposed", None, redacted_action(&action))
            .unwrap();
    }
    for path in [journal.previous_path(), journal.current_path()] {
        let text = fs::read_to_string(path).unwrap();
        assert!(text.contains("action_hash"));
        assert!(!text.contains("fixture-canary"));
        assert_eq!(
            fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn mismatched_effects_and_ambiguous_parameters_never_dispatch() {
    let registry = AdapterRegistry::new(AdapterConfig::default());
    let mut config = PolicyConfig::default();
    registry.register_policy(&mut config);
    let engine = PolicyEngine::new(config);
    for (name, effect, params) in [
        (
            "permission",
            "package_install",
            json!({"manager":"pacman","operation":"install","package":"ripgrep"}),
        ),
        (
            "media",
            "media",
            json!({"kind":"volume","action":"set","percent":10,"delta":5}),
        ),
        (
            "workspace",
            "workspace",
            json!({"workspace":1,"address":"0xabc","class":"firefox"}),
        ),
        (
            "permission",
            "permission",
            json!({"scope":"camera","subject":"test","action":"grant","extra":0}),
        ),
        (
            "package_install",
            "package_install",
            json!({"manager":"pacman","operation":"install","package":"--option"}),
        ),
    ] {
        let action = proposal(
            json!({"v":1,"id":"invalid","action":format!("adapter.{name}"),
            "target":window_target(),"effect":effect,"parameters":params,"timeout_ms":500}),
        );
        let obs = ObservationState::new(action.target.clone());
        assert!(
            engine
                .evaluate_proposal(&action, &policy_ctx(&obs, SessionMode::Permissive))
                .is_deny()
        );
        assert_eq!(
            registry
                .execute(&action, &CancellationToken::new())
                .error
                .unwrap()
                .0,
            ErrorCode::PolicyDenied
        );
    }
}

#[test]
fn stop_after_workspace_dispatch_prevents_launch() {
    let root = temp_dir("stop-workspace");
    let context = HyprlandContext::new(&root, "isolated");
    let socket = context.command_socket_path();
    fs::create_dir_all(socket.parent().unwrap()).unwrap();
    let listener = UnixListener::bind(socket).unwrap();
    let token = CancellationToken::new();
    let stop = token.clone();
    let peer = thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        let mut request = String::new();
        socket.read_to_string(&mut request).unwrap();
        assert_eq!(request, "dispatch hl.dsp.focus({ workspace = 2 })");
        stop.cancel();
        socket.write_all(b"ok").unwrap();
    });
    let marker = root.join("forbidden");
    let commands = BTreeMap::from([(
        "app".into(),
        ProgramSpec {
            executable: "/usr/bin/touch".into(),
            argv: vec![marker.display().to_string()],
        },
    )]);
    let result = skynetd::adapters::hyprland::execute_launch(
        Some(&context),
        &commands,
        "app",
        Some(2),
        &token,
    );
    peer.join().unwrap();
    assert_eq!(result.unwrap_err().code, ErrorCode::InjectionSuspended);
    assert!(!marker.exists());
    fs::remove_dir_all(root).unwrap();
}
