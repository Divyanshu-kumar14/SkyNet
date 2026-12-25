//! Daemon-trusted structured adapters (Hyprland, fixed-argv programs, media, fixtures).

pub(crate) mod desktop;
pub mod fixture;
pub mod hyprland;
pub mod media;
pub mod program;
pub mod terminal;

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use skynet_protocol::policy::{
    DenyReason, PolicyConfig, TrustedAdapter, validate_adapter_parameters,
};
use skynet_protocol::{Action, ActionProposal, Effect, ErrorCode};

use crate::adapters::program::ProgramError;
use crate::context::HyprlandContext;
use crate::input::CancellationToken;
use crate::policy::deny_reason_name;
use crate::server::ExecutionOutcome;

pub use desktop::UserConfig;

pub(crate) fn raw_input_denial(
    class: &str,
    pid: Option<u32>,
    config: Option<&AdapterConfig>,
) -> Option<DenyReason> {
    if desktop::hard_denied_class(class) {
        return Some(DenyReason::TargetNotAllowed);
    }
    let executable = pid.and_then(|pid| std::fs::read_link(format!("/proc/{pid}/exe")).ok());
    let identities = std::iter::once(class.to_owned())
        .chain(executable.iter().flat_map(|path| desktop::names(path)));
    let mut terminal = false;
    for name in identities {
        let normalized = name.to_ascii_lowercase();
        if desktop::hard_denied(&name)
            || config.is_some_and(|config| config.denied_commands.contains(&normalized))
        {
            return Some(DenyReason::TargetNotAllowed);
        }
        terminal |= crate::policy::rules::terminal_name(&name)
            || config.is_some_and(|config| config.terminal_apps.contains(&normalized));
    }
    terminal.then_some(DenyReason::TerminalCommandDenied)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProgramSpec {
    pub executable: PathBuf,
    pub argv: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MediaConfig {
    pub dbus_send_bin: PathBuf,
    pub wpctl_bin: PathBuf,
    pub default_player: Option<String>,
}

impl Default for MediaConfig {
    fn default() -> Self {
        Self {
            dbus_send_bin: PathBuf::from("/usr/bin/dbus-send"),
            wpctl_bin: PathBuf::from("/usr/bin/wpctl"),
            default_player: None,
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct AdapterConfig {
    pub allowed_commands: BTreeMap<String, ProgramSpec>,
    pub denied_commands: BTreeSet<String>,
    pub allowed_executables: BTreeSet<String>,
    pub program_argv: BTreeMap<String, Vec<String>>,
    pub terminal_apps: BTreeSet<String>,
    pub screenshot_dir: Option<PathBuf>,
    pub fixture_state_dir: Option<PathBuf>,
    pub hyprland: Option<HyprlandContext>,
    pub media: MediaConfig,
}

impl AdapterConfig {
    /// Build runtime defaults for installed Arch Linux desktop tooling and any
    /// explicit isolated fixture state directory.
    pub fn from_environment(hyprland: Option<HyprlandContext>) -> Self {
        let mut allowed_commands = BTreeMap::new();
        for (name, path) in [
            ("firefox", "/usr/bin/firefox"),
            ("alacritty", "/usr/bin/alacritty"),
            ("code", "/usr/bin/code"),
            ("nautilus", "/usr/bin/nautilus"),
            ("mpv", "/usr/bin/mpv"),
            ("gimp", "/usr/bin/gimp"),
        ] {
            if PathBuf::from(path).is_file() {
                allowed_commands.insert(
                    name.to_owned(),
                    ProgramSpec {
                        executable: PathBuf::from(path),
                        argv: Vec::new(),
                    },
                );
            }
        }
        let mut allowed_executables = BTreeSet::new();
        // Generic launchers, shells and bus clients are never model-selectable.
        for path in ["/usr/bin/grim", "/usr/bin/true"] {
            if PathBuf::from(path).is_file() {
                allowed_executables.insert(path.to_owned());
            }
        }
        let fixture_state_dir = std::env::var_os("SKYNET_FIXTURE_STATE_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from);
        let mut config = Self {
            allowed_commands,
            denied_commands: BTreeSet::new(),
            allowed_executables,
            program_argv: BTreeMap::new(),
            terminal_apps: BTreeSet::new(),
            screenshot_dir: std::env::var_os("HOME")
                .map(PathBuf::from)
                .filter(|home| home.is_absolute())
                .map(|home| home.join("Pictures/SkyNet")),
            fixture_state_dir,
            hyprland,
            media: MediaConfig::default(),
        };
        config.discover_desktop_apps(Path::new("/usr/share/applications"));
        if let Some(home) = std::env::var_os("HOME")
            .map(PathBuf::from)
            .filter(|home| home.is_absolute())
        {
            config.discover_desktop_apps(&home.join(".local/share/applications"));
        }
        config
    }

    fn remove_denied_commands(&mut self) {
        let denied = &self.denied_commands;
        if denied.is_empty() {
            return;
        }
        let name_denied = |name: &str| denied.contains(&name.to_ascii_lowercase());
        let path_denied = |path: &Path| {
            path.to_str().is_some_and(name_denied)
                || desktop::names(path).any(|name| name_denied(&name))
        };
        self.allowed_commands
            .retain(|key, spec| !name_denied(key) && !path_denied(&spec.executable));
        self.allowed_executables
            .retain(|path| !path_denied(Path::new(path)));
        self.program_argv
            .retain(|path, _| !path_denied(Path::new(path)));
    }
}

#[derive(Debug, Clone)]
pub struct AdapterRegistry {
    config: AdapterConfig,
}

impl AdapterRegistry {
    pub fn new(mut config: AdapterConfig) -> Self {
        config.remove_denied_commands();
        config.allowed_commands.retain(|key, spec| {
            !desktop::hard_denied_class(key)
                && desktop::program_allowed(key, &spec.executable, &spec.argv)
        });
        let terminal_apps = &config.terminal_apps;
        let program_allowed = |path: &str, argv: &[String]| {
            desktop::program_allowed(path, Path::new(path), argv)
                && !desktop::names(Path::new(path)).any(|name| {
                    crate::policy::rules::terminal_name(&name)
                        || terminal_apps.contains(&name.to_ascii_lowercase())
                })
        };
        config
            .allowed_executables
            .retain(|path| program_allowed(path, &[]));
        config
            .program_argv
            .retain(|path, argv| program_allowed(path, argv));
        Self { config }
    }

    pub fn input_denial(&self, class: &str, pid: Option<u32>) -> Option<DenyReason> {
        raw_input_denial(class, pid, Some(&self.config))
    }

    pub fn config(&self) -> &AdapterConfig {
        &self.config
    }

    /// Register daemon-trusted adapters and command/executable allowlists into
    /// [`PolicyConfig`].
    pub fn register_policy(&self, policy: &mut PolicyConfig) {
        policy
            .trusted_adapters
            .insert("focus".to_owned(), TrustedAdapter::routine(Effect::Focus));
        policy.trusted_adapters.insert(
            "workspace".to_owned(),
            TrustedAdapter::routine(Effect::Workspace),
        );
        policy
            .trusted_adapters
            .insert("launch".to_owned(), TrustedAdapter::routine(Effect::Launch));
        policy
            .trusted_adapters
            .insert("media".to_owned(), TrustedAdapter::routine(Effect::Media));
        policy.trusted_adapters.insert(
            "send".to_owned(),
            TrustedAdapter::consequential(Effect::Send),
        );
        policy.trusted_adapters.insert(
            "delete".to_owned(),
            TrustedAdapter::consequential(Effect::Delete),
        );
        policy.trusted_adapters.insert(
            "permission".to_owned(),
            TrustedAdapter::consequential(Effect::Permission),
        );
        policy.trusted_adapters.insert(
            "package_install".to_owned(),
            TrustedAdapter::consequential(Effect::PackageInstall),
        );
        for key in self.config.allowed_commands.keys() {
            policy.allowed_commands.insert(key.clone());
        }
        policy
            .screenshot_dir
            .clone_from(&self.config.screenshot_dir);
        policy.program_argv.clone_from(&self.config.program_argv);
        for exe in &self.config.allowed_executables {
            policy.allowed_executables.insert(exe.clone());
        }
    }

    pub fn supports(&self, action: &Action) -> bool {
        matches!(
            action,
            Action::FocusWindow | Action::Launch | Action::RunProgram | Action::Adapter(_)
        )
    }

    pub fn execute(
        &self,
        proposal: &ActionProposal,
        cancel: &CancellationToken,
    ) -> ExecutionOutcome {
        let started = Instant::now();
        let elapsed = || u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
        if cancel.is_cancelled() {
            return ExecutionOutcome::failure(
                elapsed(),
                ErrorCode::InjectionSuspended,
                "cancelled before structured execution",
            );
        }
        let result = self.dispatch(proposal, cancel);
        match result {
            Ok(detail) => ExecutionOutcome::success_with_detail(elapsed(), 1, detail),
            Err(error) => ExecutionOutcome::failure(elapsed(), error.code, error.message),
        }
    }

    fn dispatch(
        &self,
        proposal: &ActionProposal,
        cancel: &CancellationToken,
    ) -> Result<Value, ProgramError> {
        proposal.validate().map_err(|_| {
            ProgramError::new(ErrorCode::SchemaInvalid, "invalid structured action")
        })?;
        let timeout = Duration::from_millis(proposal.timeout_ms);
        match &proposal.action {
            Action::RunProgram => {
                let executable = proposal.executable.as_deref().ok_or_else(|| {
                    ProgramError::new(ErrorCode::SchemaInvalid, "run_program requires executable")
                })?;
                let argv = proposal.argv.as_deref().unwrap_or(&[]);
                let mut policy = PolicyConfig::default();
                self.register_policy(&mut policy);
                if !policy.permits_program(executable, argv, &proposal.target)
                    || !desktop::program_allowed(executable, Path::new(executable), argv)
                    || crate::policy::rules::terminal_name(executable)
                {
                    return Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        "program template mismatch",
                    ));
                }
                let out = if executable == "/usr/bin/grim" {
                    program::screenshot(argv, timeout, cancel)?
                } else {
                    program::execute_sanitized_blocking(
                        std::path::Path::new(executable),
                        argv,
                        timeout,
                        cancel,
                    )?
                };
                if out.exit_code != 0 {
                    return Err(ProgramError::new(
                        ErrorCode::Internal,
                        format!("program exited {}", out.exit_code),
                    ));
                }
                Ok(json!({
                    "executable": executable,
                    "exit_code": out.exit_code,
                    "stdout": out.stdout,
                    "stderr": out.stderr,
                }))
            }
            Action::FocusWindow => hyprland::execute_focus(
                self.config.hyprland.as_ref(),
                proposal.address.as_deref(),
                proposal.class.as_deref(),
                cancel,
            ),
            Action::Launch => {
                let command = proposal.command.as_deref().ok_or_else(|| {
                    ProgramError::new(ErrorCode::SchemaInvalid, "launch requires command")
                })?;
                hyprland::execute_launch(
                    self.config.hyprland.as_ref(),
                    &self.config.allowed_commands,
                    command,
                    None,
                    cancel,
                )
            }
            Action::Adapter(name) => {
                let mut policy_check = PolicyConfig::default();
                self.register_policy(&mut policy_check);
                if policy_check
                    .trusted_adapters
                    .get(name)
                    .is_none_or(|adapter| adapter.effect != proposal.effect)
                {
                    return Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        "unverified adapter effect",
                    ));
                }
                if let Err(reason) = validate_adapter_parameters(
                    name,
                    proposal.effect,
                    proposal.parameters.as_ref(),
                    &policy_check,
                ) {
                    return Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        deny_reason_name(&reason),
                    ));
                }
                let params = proposal
                    .parameters
                    .as_ref()
                    .map(|map| Value::Object(map.clone()))
                    .unwrap_or(Value::Null);
                match name.as_str() {
                    "focus" => hyprland::execute_focus(
                        self.config.hyprland.as_ref(),
                        params.get("address").and_then(Value::as_str),
                        params.get("class").and_then(Value::as_str),
                        cancel,
                    ),
                    "workspace" => {
                        hyprland::execute_workspace(self.config.hyprland.as_ref(), &params, cancel)
                    }
                    "launch" => {
                        let command =
                            params
                                .get("command")
                                .and_then(Value::as_str)
                                .ok_or_else(|| {
                                    ProgramError::new(
                                        ErrorCode::SchemaInvalid,
                                        "adapter.launch requires command",
                                    )
                                })?;
                        let workspace = params.get("workspace").and_then(Value::as_u64);
                        hyprland::execute_launch(
                            self.config.hyprland.as_ref(),
                            &self.config.allowed_commands,
                            command,
                            workspace,
                            cancel,
                        )
                    }
                    "media" => media::execute_media(&self.config.media, &params, cancel),
                    "send" => fixture::execute_send(
                        self.config.fixture_state_dir.as_deref(),
                        &params,
                        cancel,
                    ),
                    "delete" => fixture::execute_delete_trash(
                        self.config.fixture_state_dir.as_deref(),
                        &params,
                        cancel,
                    ),
                    "permission" => fixture::execute_permission(
                        self.config.fixture_state_dir.as_deref(),
                        &params,
                        cancel,
                    ),
                    "package_install" => fixture::execute_package_install(
                        self.config.fixture_state_dir.as_deref(),
                        &params,
                        cancel,
                    ),
                    other => Err(ProgramError::new(
                        ErrorCode::PolicyDenied,
                        format!("unknown adapter {other:?}"),
                    )),
                }
            }
            other => Err(ProgramError::new(
                ErrorCode::PolicyDenied,
                format!("unsupported structured action {}", other.wire_name()),
            )),
        }
    }
}
