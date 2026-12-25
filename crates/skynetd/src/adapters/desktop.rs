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

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct UserConfig {
    allowed_commands: BTreeMap<String, PathBuf>,
    denied_commands: Vec<String>,
    pub capture: CaptureConfig,
    pub policy: PolicyMode,
    privacy: PrivacyMode,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct CaptureConfig {
    pub max_fps: Option<u32>,
    pub max_width: Option<u32>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct PolicyMode {
    pub mode: Option<SessionMode>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct PrivacyMode {
    mode: Option<String>,
}

fn open_regular(path: &Path, uid: u32) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.uid() != uid || meta.mode() & 0o022 != 0 {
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
        let file = match open_regular(path, effective_uid()) {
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
        let uid = if dir == Path::new("/usr/share/applications") {
            0
        } else {
            effective_uid()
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
            let Ok(text) = open_regular(&path, uid).and_then(read_bounded) else {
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
