//! Hyprland context queries and event subscription.
//!
//! Context comes from `hyprctl -j clients`, `-j monitors` and `-j layers`, plus
//! the compositor's event socket at
//! `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock`.

use std::fmt;
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;

use rustix::event::{PollFd, PollFlags, Timespec, poll};

use crate::context::{CompositorState, ContextProvider, HyprlandEvent};

/// Errors while reading or subscribing to compositor context.
#[derive(Debug)]
pub enum ContextError {
    MissingEnvironment(&'static str),
    Command { program: String, message: String },
    Io(io::Error),
    Malformed(String),
    UnknownWindow { address: String },
    UnknownMonitor { name: String },
    DisabledMonitor { name: String },
    StaleTarget(String),
    Socket { path: PathBuf, message: String },
}

impl fmt::Display for ContextError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::MissingEnvironment(name) => {
                write!(formatter, "required environment variable {name} is not set")
            }
            Self::Command { program, message } => {
                write!(formatter, "{program} failed: {message}")
            }
            Self::Io(error) => write!(formatter, "context io error: {error}"),
            Self::Malformed(message) => {
                write!(formatter, "malformed compositor context: {message}")
            }
            Self::UnknownWindow { address } => {
                write!(formatter, "window {address} is not open")
            }
            Self::UnknownMonitor { name } => {
                write!(formatter, "monitor {name} is not present")
            }
            Self::DisabledMonitor { name } => {
                write!(formatter, "monitor {name} is disabled")
            }
            Self::StaleTarget(reason) => write!(formatter, "stale target: {reason}"),
            Self::Socket { path, message } => {
                write!(formatter, "event socket {}: {message}", path.display())
            }
        }
    }
}

impl From<io::Error> for ContextError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl std::error::Error for ContextError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io(error) => Some(error),
            _ => None,
        }
    }
}

/// Handle to the Hyprland compositor running this session.
#[derive(Debug, Clone)]
pub struct HyprlandContext {
    runtime_dir: PathBuf,
    signature: String,
}

impl HyprlandContext {
    /// Build a context for an explicit runtime directory and instance signature.
    pub fn new(runtime_dir: impl Into<PathBuf>, signature: impl Into<String>) -> Self {
        Self {
            runtime_dir: runtime_dir.into(),
            signature: signature.into(),
        }
    }

    /// Read `XDG_RUNTIME_DIR` and `HYPRLAND_INSTANCE_SIGNATURE` from the environment.
    pub fn from_env() -> Result<Self, ContextError> {
        let runtime_dir = std::env::var_os("XDG_RUNTIME_DIR")
            .filter(|value| !value.is_empty())
            .ok_or(ContextError::MissingEnvironment("XDG_RUNTIME_DIR"))?;
        let signature = std::env::var("HYPRLAND_INSTANCE_SIGNATURE")
            .ok()
            .filter(|value| !value.is_empty())
            .ok_or(ContextError::MissingEnvironment(
                "HYPRLAND_INSTANCE_SIGNATURE",
            ))?;
        Ok(Self::new(PathBuf::from(runtime_dir), signature))
    }

    fn hypr_dir(&self) -> PathBuf {
        self.runtime_dir.join("hypr").join(&self.signature)
    }

    /// Command socket used by `hyprctl` (`.socket.sock`).
    pub fn command_socket_path(&self) -> PathBuf {
        self.hypr_dir().join(".socket.sock")
    }

    /// Event socket (`.socket2.sock`).
    pub fn event_socket_path(&self) -> PathBuf {
        self.hypr_dir().join(".socket2.sock")
    }

    /// Read a fresh snapshot of clients, monitors, layers and active window.
    pub fn query_state(&self) -> Result<CompositorState, ContextError> {
        let clients = self.hyprctl(&["-j", "clients"])?;
        let monitors = self.hyprctl(&["-j", "monitors"])?;
        let layers = self.hyprctl(&["-j", "layers"])?;
        let active = self.hyprctl(&["-j", "activewindow"])?;
        CompositorState::from_hyprctl_with_active(&clients, &monitors, Some(&layers), Some(&active))
    }

    /// A missing response does not establish that a mutation failed. Never
    /// replay a dispatch through hyprctl after a timeout or ambiguous reply.
    pub fn dispatch(&self, expression: &str) -> Result<String, ContextError> {
        if expression.is_empty()
            || expression
                .bytes()
                .any(|b| b == 0 || b == b'\r' || b == b'\n')
        {
            return Err(ContextError::Malformed(
                "invalid dispatch expression".to_owned(),
            ));
        }
        let response = self.command_query(&format!("dispatch {expression}"))?;
        if response.trim() != "ok" {
            return Err(ContextError::Command {
                program: "Hyprland".to_owned(),
                message: "dispatch not acknowledged".to_owned(),
            });
        }
        Ok(response)
    }

    /// Issue a Hyprland `eval` Lua string via `hyprctl` or command socket.
    pub fn eval(&self, lua: &str) -> Result<String, ContextError> {
        if lua.is_empty() || lua.bytes().any(|b| b == 0 || b == b'\r' || b == b'\n') {
            return Err(ContextError::Malformed(
                "invalid eval expression".to_owned(),
            ));
        }
        self.hyprctl_spawn(&["eval", lua])
    }

    /// Subscribe to the compositor event socket.
    pub fn subscribe(&self) -> Result<EventStream, ContextError> {
        let path = self.event_socket_path();
        let stream = UnixStream::connect(&path).map_err(|error| ContextError::Socket {
            path,
            message: error.to_string(),
        })?;
        EventStream::from_stream(stream).map_err(|error| ContextError::Socket {
            path: self.event_socket_path(),
            message: error.to_string(),
        })
    }

    fn hyprctl(&self, args: &[&str]) -> Result<String, ContextError> {
        // Fast path: Hyprland's command socket answers the same JSON queries
        // as `hyprctl -j <query>` without spawning a process. Fall back to the
        // `hyprctl` binary if the socket is unavailable.
        if let ["-j", query] = args
            && let Ok(response) = self.command_query(&format!("j/{query}"))
        {
            return Ok(response);
        }
        self.hyprctl_spawn(args)
    }

    fn command_query(&self, request: &str) -> Result<String, ContextError> {
        let mut stream = UnixStream::connect(self.command_socket_path())?;
        let timeout = Some(std::time::Duration::from_secs(2));
        stream.set_read_timeout(timeout)?;
        stream.set_write_timeout(timeout)?;
        stream.write_all(request.as_bytes())?;
        stream.flush()?;
        stream.shutdown(std::net::Shutdown::Write)?;
        let mut output = Vec::new();
        stream.read_to_end(&mut output)?;
        String::from_utf8(output).map_err(|error| {
            ContextError::Malformed(format!("non-UTF-8 command socket response: {error}"))
        })
    }

    fn hyprctl_spawn(&self, args: &[&str]) -> Result<String, ContextError> {
        let output = std::process::Command::new("hyprctl")
            .args(args)
            .env("XDG_RUNTIME_DIR", &self.runtime_dir)
            .env("HYPRLAND_INSTANCE_SIGNATURE", &self.signature)
            .output()
            .map_err(|error| ContextError::Command {
                program: "hyprctl".to_owned(),
                message: error.to_string(),
            })?;
        if !output.status.success() {
            return Err(ContextError::Command {
                program: "hyprctl".to_owned(),
                message: String::from_utf8_lossy(&output.stderr).trim().to_owned(),
            });
        }
        String::from_utf8(output.stdout).map_err(|error| ContextError::Command {
            program: "hyprctl".to_owned(),
            message: format!("non-UTF-8 output: {error}"),
        })
    }
}

impl ContextProvider for HyprlandContext {
    fn snapshot(&self) -> Result<CompositorState, String> {
        self.query_state().map_err(|error| error.to_string())
    }
}

/// Nonblocking line-oriented reader for the Hyprland event socket.
#[derive(Debug)]
pub struct EventStream {
    stream: UnixStream,
    buffer: Vec<u8>,
}

impl EventStream {
    const READ_BUDGET: usize = 64 * 1024;

    /// Wrap a connected Unix stream; switches it to nonblocking mode.
    pub fn from_stream(stream: UnixStream) -> Result<Self, io::Error> {
        stream.set_nonblocking(true)?;
        Ok(Self {
            stream,
            buffer: Vec::new(),
        })
    }

    pub(crate) fn wait_available(&mut self) -> Result<Vec<HyprlandEvent>, ContextError> {
        let mut fds = [PollFd::new(&self.stream, PollFlags::IN)];
        let timeout = Timespec {
            tv_sec: 0,
            tv_nsec: 250_000_000,
        };
        match poll(&mut fds, Some(&timeout)) {
            Ok(0) | Err(rustix::io::Errno::INTR) => Ok(Vec::new()),
            Ok(_) => self.read_available(),
            Err(error) => Err(ContextError::Io(error.into())),
        }
    }

    /// Read currently available bytes and return parsed complete events.
    pub fn read_available(&mut self) -> Result<Vec<HyprlandEvent>, ContextError> {
        let mut chunk = [0_u8; 4096];
        let mut read = 0;
        while read < Self::READ_BUDGET {
            match self.stream.read(&mut chunk) {
                // Deliver the final complete lock event even if the compositor
                // closed its end in the same read cycle. EOF remains readable.
                Ok(0) if self.buffer.contains(&b'\n') => break,
                Ok(0) => {
                    return Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "Hyprland event socket closed",
                    )
                    .into());
                }
                Ok(count) => {
                    self.buffer.extend_from_slice(&chunk[..count]);
                    read += count;
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(ContextError::Io(error)),
            }
        }
        let mut lines = self.buffer.split_inclusive(|byte| *byte == b'\n');
        let mut events = Vec::new();
        let mut consumed = 0;
        for line in lines.by_ref().take_while(|line| line.ends_with(b"\n")) {
            if line.len() > Self::READ_BUDGET {
                return Err(ContextError::Malformed(
                    "Hyprland event line too long".to_owned(),
                ));
            }
            consumed += line.len();
            if let Some(event) = HyprlandEvent::parse(&String::from_utf8_lossy(line)) {
                events.push(event);
            }
        }
        if self.buffer.len() - consumed >= Self::READ_BUDGET {
            return Err(ContextError::Malformed(
                "Hyprland event line too long".to_owned(),
            ));
        }
        self.buffer.drain(..consumed);
        Ok(events)
    }
}
