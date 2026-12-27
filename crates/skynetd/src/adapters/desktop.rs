use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use serde::Deserialize;
use skynet_protocol::SessionMode;
use skynet_protocol::policy::is_dangerous_program;

use super::{AdapterConfig, ProgramSpec};
use crate::policy::network::NetworkPolicy;
use crate::policy::rules::terminal_name;
use crate::stop::effective_uid;

const MAX_FILE_BYTES: u64 = 64 * 1024;
const SYSTEM_APPLICATIONS_DIR: &str = "/usr/share/applications";
const UID_MAP_PATH: &str = "/proc/self/uid_map";
const OVERFLOW_UID_PATH: &str = "/proc/sys/kernel/overflowuid";
const DEFAULT_OVERFLOW_UID: u32 = 65_534;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OwnerPolicy {
    Exact(u32),
    SystemDesktop {
        overflow_uid: u32,
        root_unmapped: bool,
    },
}

impl OwnerPolicy {
    fn system() -> Self {
        let overflow_uid = overflow_uid();
        let root_unmapped = overflow_represents_unmapped_root(&uid_map_in_proc(), overflow_uid);
        Self::SystemDesktop {
            overflow_uid,
            root_unmapped,
        }
    }

    fn permits(self, uid: u32) -> bool {
        match self {
            Self::Exact(expected) => uid == expected,
            Self::SystemDesktop {
                overflow_uid,
                root_unmapped,
            } => uid == 0 || (root_unmapped && uid == overflow_uid),
        }
    }
}

/// Prove that `overflow_uid` in `/proc/self/uid_map` names only an unmapped
/// host root. A valid map must be non-empty, parse cleanly without overflow,
/// leave host uid 0 outside the `outside` ranges, and leave `overflow_uid`
/// outside the `inside` ranges so it cannot alias a real local account.
fn overflow_represents_unmapped_root(uid_map: &str, overflow_uid: u32) -> bool {
    let mut found = false;
    let mut root_mapped = false;
    let mut overflow_mapped = false;
    for line in uid_map.lines() {
        let mut fields = line.split_whitespace();
        let (Some(inside), Some(outside), Some(len), None) =
            (fields.next(), fields.next(), fields.next(), fields.next())
        else {
            if line.trim().is_empty() {
                continue;
            }
            return false;
        };
        let (Ok(inside), Ok(outside), Ok(len)) = (
            inside.parse::<u64>(),
            outside.parse::<u64>(),
            len.parse::<u64>(),
        ) else {
            return false;
        };
        if len == 0 {
            return false;
        }
        let (Some(inside_end), Some(outside_end)) =
            (inside.checked_add(len), outside.checked_add(len))
        else {
            return false;
        };
        found = true;
        if (outside..outside_end).contains(&0) {
            root_mapped = true;
        }
        if (inside..inside_end).contains(&u64::from(overflow_uid)) {
            overflow_mapped = true;
        }
    }
    found && !root_mapped && !overflow_mapped
}

fn uid_map_in_proc() -> String {
    fs::read_to_string(UID_MAP_PATH).unwrap_or_default()
}

fn overflow_uid() -> u32 {
    fs::read_to_string(OVERFLOW_UID_PATH)
        .ok()
        .and_then(|value| value.trim().parse::<u32>().ok())
        .unwrap_or(DEFAULT_OVERFLOW_UID)
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct UserConfig {
    allowed_commands: BTreeMap<String, PathBuf>,
    denied_commands: Vec<String>,
    pub capture: CaptureConfig,
    input: InputConfig,
    model: ModelConfig,
    pub policy: PolicyMode,
    privacy: PrivacyMode,
    voice: VoiceConfig,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct CaptureConfig {
    target: Option<String>,
    pub max_fps: Option<u32>,
    pub max_width: Option<u32>,
    transport: Option<String>,
    pause_when_idle: Option<bool>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct InputConfig {
    backend: Option<String>,
    animate_pointer: Option<bool>,
    terminal_mode: Option<String>,
    restore_focus: Option<bool>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct ModelConfig {
    provider: Option<String>,
    socket: Option<String>,
    name: Option<String>,
    context: Option<u32>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct PolicyMode {
    pub mode: Option<SessionMode>,
    max_steps: Option<u32>,
    max_seconds: Option<u32>,
    max_cloud_calls: Option<u32>,
    unknown_raw_input: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct PrivacyMode {
    mode: Option<String>,
    debug_recording: Option<bool>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct VoiceConfig {
    enabled: Option<bool>,
    backend: Option<String>,
}

fn open_regular(path: &Path, owner: OwnerPolicy) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || !owner.permits(meta.uid()) || meta.mode() & 0o022 != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "unsafe file ownership or mode",
        ));
    }
    Ok(file)
}

fn read_bounded(file: File) -> io::Result<String> {
    let mut text = String::new();
    file.take(MAX_FILE_BYTES + 1).read_to_string(&mut text)?;
    if text.len() as u64 > MAX_FILE_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "file exceeds size limit",
        ));
    }
    Ok(text)
}

impl UserConfig {
    pub fn load(path: &Path) -> io::Result<Option<Self>> {
        let file = match open_regular(path, OwnerPolicy::Exact(effective_uid())) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
        };
        let config: Self = yaml_serde::from_str(&read_bounded(file)?)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "invalid config.yaml"))?;
        if config.capture.max_fps == Some(0) || config.capture.max_width == Some(0) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "capture limits must be positive",
            ));
        }
        if config
            .capture
            .target
            .as_deref()
            .is_some_and(|v| v != "focused-window")
            || config
                .capture
                .transport
                .as_deref()
                .is_some_and(|v| v != "memfd")
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "unsupported capture configuration",
            ));
        }
        if config
            .input
            .backend
            .as_deref()
            .is_some_and(|v| v != "native")
            || config.input.animate_pointer == Some(true)
            || config
                .input
                .terminal_mode
                .as_deref()
                .is_some_and(|v| v != "disabled")
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "unsupported input configuration",
            ));
        }
        if config
            .model
            .provider
            .as_deref()
            .is_some_and(|v| v != "llama.cpp")
            || config.model.context == Some(0)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "unsupported model configuration",
            ));
        }
        if config.policy.max_steps == Some(0)
            || config.policy.max_seconds == Some(0)
            || config
                .policy
                .unknown_raw_input
                .as_deref()
                .is_some_and(|v| v != "confirm_or_deny")
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "unsupported policy configuration",
            ));
        }
        if config.privacy.debug_recording == Some(true) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "privacy.debug_recording cannot be enabled via config.yaml",
            ));
        }
        if config
            .privacy
            .mode
            .as_deref()
            .is_some_and(|mode| NetworkPolicy::parse(mode) != Ok(NetworkPolicy::LocalOnly))
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "privacy.mode must be local",
            ));
        }
        Ok(Some(config))
    }

    pub fn network_policy(&self) -> Option<NetworkPolicy> {
        self.privacy.mode.as_ref().map(|_| NetworkPolicy::LocalOnly)
    }

    pub fn apply(&self, adapters: &mut AdapterConfig) {
        for (name, path) in &self.allowed_commands {
            if program_allowed(name, path, &[]) {
                adapters.allowed_commands.insert(
                    name.clone(),
                    ProgramSpec {
                        executable: path.clone(),
                        argv: Vec::new(),
                    },
                );
            }
        }
        adapters.denied_commands.extend(
            self.denied_commands
                .iter()
                .map(|name| name.to_ascii_lowercase()),
        );
        adapters.remove_denied_commands();
    }
}

pub(crate) fn names(path: &Path) -> impl Iterator<Item = String> {
    let basename = |path: &Path| {
        path.file_name()
            .map(|name| name.to_string_lossy().into_owned())
    };
    basename(path).into_iter().chain(
        path.canonicalize()
            .ok()
            .and_then(|resolved| basename(&resolved)),
    )
}

pub(crate) fn hard_denied(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    let name = name.rsplit('/').next().unwrap_or(&name);
    is_dangerous_program(name, &[])
        || [
            "sh",
            "bash",
            "zsh",
            "dash",
            "fish",
            "sudo",
            "su",
            "pkexec",
            "doas",
            "mkfs",
            "dd",
            "rm",
            "chmod",
            "chown",
            "env",
            "python",
            "python3",
            "perl",
            "curl",
            "wget",
            "keepassxc",
            "1password",
            "bitwarden",
            "pinentry",
            "polkit",
            "gcr-prompter",
            "ssh-askpass",
            "seahorse",
            "busybox",
            "systemd-run",
            "flatpak",
            "bwrap",
            "xdg-open",
            "gio",
            "dbus-send",
            "gnome-keyring",
            "kwallet",
            "secret-tool",
            "pass",
            "gopass",
            "gpg",
            "passwd",
            "sudoedit",
            "visudo",
            "systemctl",
            "pacman",
            "yay",
            "paru",
            "ssh",
            "scp",
            "rsync",
            "node",
            "ruby",
            "lua",
            "awk",
            "sed",
            "nc",
            "socat",
        ]
        .iter()
        .any(|blocked| {
            name.strip_prefix(blocked)
                .is_some_and(|tail| tail.is_empty() || tail.starts_with(['-', '_', '.']))
        })
}

pub(crate) fn hard_denied_class(class: &str) -> bool {
    hard_denied(class)
        || class
            .match_indices('.')
            .any(|(index, _)| hard_denied(&class[index + 1..]))
}

pub(crate) fn program_allowed(key: &str, path: &Path, argv: &[String]) -> bool {
    path.is_absolute()
        && fs::metadata(path).is_ok_and(|meta| meta.is_file() && meta.mode() & 0o111 != 0)
        && !hard_denied(key)
        && !names(path).any(|name| hard_denied(&name) || (!argv.is_empty() && terminal_name(&name)))
        && (argv.is_empty() || !terminal_name(key))
}

impl AdapterConfig {
    pub fn discover_desktop_apps(&mut self, dir: &Path) {
        let owner = if dir == Path::new(SYSTEM_APPLICATIONS_DIR) {
            OwnerPolicy::system()
        } else {
            OwnerPolicy::Exact(effective_uid())
        };
        let Ok(entries) = fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let Some(key) = path.file_stem().and_then(|name| name.to_str()) else {
                continue;
            };
            if path.extension().is_none_or(|ext| ext != "desktop") {
                continue;
            }
            let Ok(text) = open_regular(&path, owner).and_then(read_bounded) else {
                continue;
            };
            let mut lines = text.lines().map(str::trim);
            if !lines.any(|line| line == "[Desktop Entry]") {
                continue;
            }
            let fields: BTreeMap<_, _> = lines
                .take_while(|line| !line.starts_with('['))
                .filter_map(|line| line.split_once('='))
                .collect();
            if fields.get("Hidden") == Some(&"true") {
                self.allowed_commands.remove(key);
            }
            if fields.get("Type") != Some(&"Application")
                || fields.get("NoDisplay") == Some(&"true")
                || fields.get("Hidden") == Some(&"true")
            {
                continue;
            }
            let Some(words) = fields.get("Exec").and_then(|exec| shlex::split(exec)) else {
                continue;
            };
            let Some((exe, args)) = words.split_first() else {
                continue;
            };
            if exe.contains('%') || exe.is_empty() || exe.chars().any(char::is_control) {
                continue;
            }
            let exe = Path::new(exe);
            let executable = if exe.is_absolute() {
                exe.to_owned()
            } else if exe.components().count() == 1 && exe.file_name().is_some() {
                Path::new("/usr/bin").join(exe)
            } else {
                continue;
            };
            let mut argv = Vec::new();
            let mut args = args.iter().peekable();
            while let Some(arg) = args.next() {
                if !arg.contains('%')
                    && !(matches!(arg.as_str(), "-f" | "--file" | "--uri" | "--url")
                        && args
                            .peek()
                            .is_some_and(|value| !value.starts_with('-') && value.contains('%')))
                {
                    argv.push(arg.clone());
                }
            }
            let class = fields.get("StartupWMClass").copied().unwrap_or(key);
            let terminal = fields.get("Terminal") == Some(&"true") || terminal_name(class);
            if terminal {
                self.terminal_apps
                    .extend([key.to_ascii_lowercase(), class.to_ascii_lowercase()]);
                self.terminal_apps
                    .extend(names(&executable).map(|name| name.to_ascii_lowercase()));
            }
            if !program_allowed(key, &executable, &argv)
                || hard_denied_class(class)
                || argv.iter().any(|arg| arg.chars().any(char::is_control))
                || (terminal && !argv.is_empty())
            {
                continue;
            }
            self.allowed_commands
                .insert(key.to_owned(), ProgramSpec { executable, argv });
        }
    }
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;
    use std::sync::atomic::{AtomicU64, Ordering};

    use super::*;

    static COUNTER: AtomicU64 = AtomicU64::new(1);

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "skynet-desktop-test-{label}-{}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&dir).expect("create temp dir");
        fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).expect("chmod temp dir");
        dir
    }

    fn write_executable(path: &Path) {
        fs::write(path, "#!/bin/sh\nexit 0\n").expect("write executable");
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).expect("chmod executable");
    }

    fn desktop_entry(executable: &Path, extra: &str) -> String {
        format!(
            "[Desktop Entry]\nType=Application\nExec={}\n{extra}",
            executable.display()
        )
    }

    #[test]
    fn uid_map_requires_valid_proof_that_overflow_uid_is_unmapped_root() {
        assert!(!overflow_represents_unmapped_root("1000 0 1\n", 65_534));
        assert!(!overflow_represents_unmapped_root(
            "65534 65534 1\n",
            65_534
        ));
        assert!(!overflow_represents_unmapped_root("0 0 1\n", 65_534));
        assert!(overflow_represents_unmapped_root("1000 1000 1\n", 65_534));
        assert!(overflow_represents_unmapped_root(
            "1000 1000 1\n2000 2000 1\n",
            65_534
        ));
        assert!(!overflow_represents_unmapped_root("", 65_534));
        assert!(!overflow_represents_unmapped_root("   \n", 65_534));
        assert!(!overflow_represents_unmapped_root("0 0\n", 65_534));
        assert!(!overflow_represents_unmapped_root("0 0 0\n", 65_534));
        assert!(!overflow_represents_unmapped_root(
            "18446744073709551615 0 2\n",
            65_534
        ));
        assert!(!overflow_represents_unmapped_root(
            "1000 18446744073709551615 2\n",
            65_534
        ));
        assert!(!overflow_represents_unmapped_root(
            "not a uid map\n",
            65_534
        ));
    }

    #[test]
    fn owner_policy_limits_overflowuid_to_unmapped_root_system_entries() {
        let unmapped_system = OwnerPolicy::SystemDesktop {
            overflow_uid: 65_534,
            root_unmapped: true,
        };
        assert!(unmapped_system.permits(0));
        assert!(unmapped_system.permits(65_534));
        assert!(!unmapped_system.permits(1000));

        let mapped_system = OwnerPolicy::SystemDesktop {
            overflow_uid: 65_534,
            root_unmapped: false,
        };
        assert!(mapped_system.permits(0));
        assert!(!mapped_system.permits(65_534));

        let user_entry = OwnerPolicy::Exact(1000);
        assert!(user_entry.permits(1000));
        assert!(!user_entry.permits(0));
        assert!(!user_entry.permits(65_534));
    }

    #[test]
    fn discover_desktop_apps_rejects_group_or_world_writable_entries() {
        let dir = temp_dir("writable");
        let app = dir.join("app");
        write_executable(&app);
        let desktop = dir.join("writable.desktop");
        fs::write(&desktop, desktop_entry(&app, "")).expect("write desktop file");
        fs::set_permissions(&desktop, fs::Permissions::from_mode(0o666)).expect("chmod desktop");

        let mut config = AdapterConfig::default();
        config.discover_desktop_apps(&dir);
        assert!(config.allowed_commands.is_empty());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn user_config_accepts_shipped_example_yaml_and_rejects_unsafe_overrides() {
        let dir = temp_dir("example-yaml");
        let path = dir.join("config.yaml");
        let example = include_str!("../../../../config/example.yaml");
        fs::write(&path, example).expect("write example config");
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).expect("chmod config");
        let loaded = UserConfig::load(&path)
            .expect("shipped example.yaml must load cleanly")
            .expect("config must be present");
        assert_eq!(loaded.capture.max_fps, Some(12));
        assert_eq!(loaded.capture.max_width, Some(1280));
        assert_eq!(loaded.policy.mode, Some(SessionMode::Balanced));
        assert_eq!(loaded.network_policy(), Some(NetworkPolicy::LocalOnly));

        for invalid in [
            "unknown_key: true\n",
            "capture:\n  target: invalid\n",
            "input:\n  terminal_mode: enabled\n",
            "privacy:\n  mode: cloud\n",
            "privacy:\n  debug_recording: true\n",
            "policy:\n  unknown_raw_input: allow\n",
        ] {
            fs::write(&path, invalid).expect("write invalid config");
            assert!(
                UserConfig::load(&path).is_err(),
                "expected error for {invalid:?}"
            );
        }
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn discover_desktop_apps_preserves_hard_denied_boundaries() {
        let dir = temp_dir("hard-denied");
        let app = dir.join("app");
        write_executable(&app);
        let denied_exe = dir.join("keepassxc");
        write_executable(&denied_exe);

        for (name, executable) in [
            ("sudo.desktop", &app),
            ("harmless.desktop", &denied_exe),
            ("good.desktop", &app),
        ] {
            let path = dir.join(name);
            fs::write(&path, desktop_entry(executable, "")).expect("write desktop entry");
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600))
                .expect("chmod desktop entry");
        }

        let mut config = AdapterConfig::default();
        config.discover_desktop_apps(&dir);
        assert_eq!(
            config
                .allowed_commands
                .keys()
                .map(String::as_str)
                .collect::<Vec<_>>(),
            ["good"]
        );
        fs::remove_dir_all(dir).unwrap();
    }
}
