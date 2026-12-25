//! Fixed-argv `shell:false` subprocess runner with sanitized environment and
//! prompt `CancellationToken` child termination.

use std::collections::BTreeSet;
use std::io::Read;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use skynet_protocol::ErrorCode;

use crate::input::CancellationToken;

const MAX_CAPTURED_BYTES: u64 = 64 * 1024;
const POLL_SLICE: Duration = Duration::from_millis(5);
const SAFE_ENV_KEYS: [&str; 14] = [
    "HOME",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "WAYLAND_DISPLAY",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "DBUS_SESSION_BUS_ADDRESS",
    "GDK_BACKEND",
    "SKYNET_SESSION_MARKER",
    "SKYNET_FIXTURE_STATE_DIR",
    "LANG",
    "LC_ALL",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProgramOutput {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProgramError {
    pub code: ErrorCode,
    pub message: String,
}

impl ProgramError {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

fn validate_no_nul(text: &str, label: &str) -> Result<(), ProgramError> {
    if text.is_empty() && label == "executable" {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "executable must not be empty",
        ));
    }
    if text.bytes().any(|b| b == 0) {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            format!("{label} contains a NUL byte"),
        ));
    }
    Ok(())
}

pub fn build_sanitized_command(executable: &Path, argv: &[String]) -> Command {
    let mut cmd = Command::new(executable);
    cmd.args(argv);
    cmd.env_clear();
    for key in SAFE_ENV_KEYS {
        if let Some(val) = std::env::var_os(key) {
            cmd.env(key, val);
        }
    }
    cmd.env("PATH", "/usr/bin:/bin");
    cmd
}

fn read_bounded<R: Read + Send + 'static>(reader: Option<R>) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        let Some(reader) = reader else {
            return String::new();
        };
        let mut buf = Vec::new();
        let _ = reader.take(MAX_CAPTURED_BYTES).read_to_end(&mut buf);
        String::from_utf8_lossy(&buf).into_owned()
    })
}

fn kill_and_reap(child: &mut Child) {
    let pgid = child.id() as libc::pid_t;
    if pgid > 0 {
        // SAFETY: `pgid` is the child's own process group created via `process_group(0)`.
        unsafe {
            libc::killpg(pgid, libc::SIGKILL);
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Run an allowlisted executable with fixed `argv` (`shell: false`), controlled
/// environment, bounded timeout, and immediate kill on `cancel`.
pub fn run_program(
    executable: &str,
    argv: &[String],
    shell: bool,
    allowed_executables: &BTreeSet<String>,
    timeout: Duration,
    cancel: &CancellationToken,
) -> Result<ProgramOutput, ProgramError> {
    if shell {
        return Err(ProgramError::new(
            ErrorCode::SchemaInvalid,
            "run_program forbids shell=true",
        ));
    }
    if cancel.is_cancelled() {
        return Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before program execution",
        ));
    }
    validate_no_nul(executable, "executable")?;
    for arg in argv {
        validate_no_nul(arg, "argv")?;
    }
    let exe_path = Path::new(executable);
    if !exe_path.is_absolute() {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "executable must be an absolute path",
        ));
    }
    // A bare executable allowlist grants only the empty argument vector.
    if !argv.is_empty()
        || skynet_protocol::policy::is_dangerous_program(executable, argv)
        || executable == "/usr/bin/grim"
        || !allowed_executables.contains(executable)
    {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            format!("executable {executable:?} is not allowlisted"),
        ));
    }
    execute_sanitized_blocking(exe_path, argv, timeout, cancel)
}

/// Execute an already-authorized system binary without shell parsing.
pub(crate) fn execute_sanitized_blocking(
    exe_path: &Path,
    argv: &[String],
    timeout: Duration,
    cancel: &CancellationToken,
) -> Result<ProgramOutput, ProgramError> {
    execute_with_stdout(exe_path, argv, timeout, cancel, Stdio::piped())
}

fn check_cancel(cancel: &CancellationToken) -> Result<(), ProgramError> {
    if cancel.is_cancelled() {
        return Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before side effect",
        ));
    }
    Ok(())
}

/// Do not let grim open a model-supplied path or overwrite an existing file.
/// Its fixed stdout mode writes to a new file opened exclusively by the daemon.
pub(super) fn screenshot(
    argv: &[String],
    timeout: Duration,
    cancel: &CancellationToken,
) -> Result<ProgramOutput, ProgramError> {
    use std::os::unix::fs::OpenOptionsExt;
    let [flag, output, path] = argv else {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "invalid screenshot template",
        ));
    };
    let parent = Path::new(path).parent().ok_or_else(|| {
        ProgramError::new(ErrorCode::PolicyDenied, "missing screenshot directory")
    })?;
    if !parent.canonicalize().is_ok_and(|dir| dir == parent) {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "unsafe screenshot directory",
        ));
    }
    check_cancel(cancel)?;
    let file = std::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)
        .map_err(|_| ProgramError::new(ErrorCode::PolicyDenied, "cannot create screenshot"))?;
    execute_with_stdout(
        Path::new("/usr/bin/grim"),
        &[flag.clone(), output.clone(), "-".into()],
        timeout,
        cancel,
        file.into(),
    )
}

fn execute_with_stdout(
    exe_path: &Path,
    argv: &[String],
    timeout: Duration,
    cancel: &CancellationToken,
    stdout: Stdio,
) -> Result<ProgramOutput, ProgramError> {
    if cancel.is_cancelled() {
        return Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before command execution",
        ));
    }
    let deadline = Instant::now().checked_add(timeout).ok_or_else(|| {
        ProgramError::new(ErrorCode::OutOfRange, "program timeout overflows clock")
    })?;
    let mut cmd = build_sanitized_command(exe_path, argv);
    cmd.stdin(Stdio::null());
    cmd.stdout(stdout);
    cmd.stderr(Stdio::piped());
    // Own process group so cancellation kills the full process subtree and
    // closes inherited pipes immediately.
    cmd.process_group(0);
    check_cancel(cancel)?;
    let mut child = cmd.spawn().map_err(|error| {
        ProgramError::new(
            ErrorCode::Internal,
            format!("failed to spawn {}: {error}", exe_path.display()),
        )
    })?;

    let stdout_handle = read_bounded(child.stdout.take());
    let stderr_handle = read_bounded(child.stderr.take());

    let status = loop {
        if cancel.is_cancelled() {
            kill_and_reap(&mut child);
            let _ = stdout_handle.join();
            let _ = stderr_handle.join();
            return Err(ProgramError::new(
                ErrorCode::InjectionSuspended,
                "program execution cancelled",
            ));
        }
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                let now = Instant::now();
                if now >= deadline {
                    kill_and_reap(&mut child);
                    let _ = stdout_handle.join();
                    let _ = stderr_handle.join();
                    return Err(ProgramError::new(
                        ErrorCode::Internal,
                        "program execution timed out",
                    ));
                }
                let wait = deadline.saturating_duration_since(now).min(POLL_SLICE);
                if cancel.wait_timeout(wait) {
                    kill_and_reap(&mut child);
                    let _ = stdout_handle.join();
                    let _ = stderr_handle.join();
                    return Err(ProgramError::new(
                        ErrorCode::InjectionSuspended,
                        "program execution cancelled",
                    ));
                }
            }
            Err(error) => {
                kill_and_reap(&mut child);
                let _ = stdout_handle.join();
                let _ = stderr_handle.join();
                return Err(ProgramError::new(
                    ErrorCode::Internal,
                    format!("wait failed: {error}"),
                ));
            }
        }
    };

    let stdout = stdout_handle.join().unwrap_or_default();
    let stderr = stderr_handle.join().unwrap_or_default();
    let exit_code = status.code().unwrap_or(-1);
    Ok(ProgramOutput {
        exit_code,
        stdout,
        stderr,
    })
}

/// Spawn a detached GUI application without shell parsing.
pub(crate) fn spawn_detached(
    exe_path: &Path,
    argv: &[String],
    cancel: &CancellationToken,
) -> Result<u32, ProgramError> {
    if cancel.is_cancelled() {
        return Err(ProgramError::new(
            ErrorCode::InjectionSuspended,
            "cancelled before launch",
        ));
    }
    if !exe_path.is_absolute()
        || skynet_protocol::policy::is_dangerous_program(&exe_path.to_string_lossy(), argv)
    {
        return Err(ProgramError::new(
            ErrorCode::PolicyDenied,
            "launch executable is forbidden or not absolute",
        ));
    }
    validate_no_nul(&exe_path.to_string_lossy(), "executable")?;
    for arg in argv {
        validate_no_nul(arg, "argv")?;
    }
    let mut cmd = build_sanitized_command(exe_path, argv);
    cmd.stdin(Stdio::null());
    cmd.stdout(Stdio::null());
    cmd.stderr(Stdio::null());
    // Isolate launched GUI app into its own process group so daemon stop does
    // not terminate user applications implicitly.
    cmd.process_group(0);
    check_cancel(cancel)?;
    let mut child = cmd.spawn().map_err(|error| {
        ProgramError::new(
            ErrorCode::Internal,
            format!("failed to launch {}: {error}", exe_path.display()),
        )
    })?;
    let pid = child.id();
    thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(pid)
}
