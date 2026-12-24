//! Single-use, daemon-owned terminal fixture. No PTY, shell, history or ambient
//! input. One private socket, one clean prompt and one command per approval.
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use skynet_protocol::{ActionProposal, ErrorCode, policy::restricted_command};

use crate::input::CancellationToken;
use crate::server::ExecutionOutcome;
use crate::session::random_hex;

const DEADLINE: Duration = Duration::from_secs(1);

fn invalid() -> io::Error {
    io::Error::other("invalid restricted prompt")
}

fn read_line(reader: impl Read) -> io::Result<String> {
    let mut line = String::new();
    BufReader::new(reader.take(512)).read_line(&mut line)?;
    if !line.ends_with('\n') {
        return Err(invalid());
    }
    line.pop();
    Ok(line)
}

/// Private worker mode of skynetd. Never dispatch commands to another process.
pub fn fixture_worker() -> io::Result<()> {
    let generation = random_hex(16).map_err(|_| invalid())?;
    let mut output = io::stdout().lock();
    writeln!(output, "{generation}>")?;
    output.flush()?;
    let request = read_line(io::stdin().lock())?;
    let command = request
        .strip_prefix(&format!("{generation}>"))
        .ok_or_else(invalid)?;
    if !restricted_command(command) {
        return Err(invalid());
    }
    let reply = match command {
        "status" => "ready",
        "help" => "status help echo",
        other => other.strip_prefix("echo ").ok_or_else(invalid)?,
    };
    writeln!(output, "{reply}")
}

fn clean_generation(line: &str) -> io::Result<&str> {
    let (generation, input) = line.split_once('>').ok_or_else(invalid)?;
    if !input.is_empty()
        || generation.len() != 32
        || !generation.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return Err(invalid());
    }
    Ok(generation)
}

/// This object moves with the pending action. It cannot be cloned or reused.
pub(crate) struct Prompt {
    child: Child,
    channel: UnixStream,
    pub generation: String,
}

impl Prompt {
    pub fn start(binary: &Path) -> io::Result<Self> {
        let (channel, worker) = UnixStream::pair()?;
        channel.set_read_timeout(Some(DEADLINE))?;
        channel.set_write_timeout(Some(DEADLINE))?;
        let child = Command::new(binary)
            .arg("--restricted-terminal-fixture")
            .env_clear()
            .stdin(OwnedFd::from(worker.try_clone()?))
            .stdout(OwnedFd::from(worker))
            .stderr(Stdio::null())
            .spawn()?;
        let mut prompt = Self {
            child,
            channel,
            generation: String::new(),
        };
        prompt.generation = clean_generation(&read_line(&prompt.channel)?)?.to_owned();
        Ok(prompt)
    }

    pub fn submit(
        mut self,
        action: &ActionProposal,
        cancel: &CancellationToken,
    ) -> ExecutionOutcome {
        let started = std::time::Instant::now();
        let command = action
            .utf8_command_with_enter
            .as_deref()
            .unwrap_or_default();
        let request = format!("{}>{command}\n", self.generation);
        if !restricted_command(command)
            || !matches!(self.child.try_wait(), Ok(None))
            || cancel.is_cancelled()
        {
            return ExecutionOutcome::failure(
                0,
                ErrorCode::InjectionSuspended,
                "restricted prompt invalidated",
            );
        }
        if self.channel.write_all(request.as_bytes()).is_err()
            || read_line(&self.channel).is_err()
            || !self.child.wait().is_ok_and(|s| s.success())
        {
            return ExecutionOutcome::failure(0, ErrorCode::Internal, "restricted fixture failed");
        }
        ExecutionOutcome::success(started.elapsed().as_millis() as u64, 1)
    }
}

impl Drop for Prompt {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prompt_must_be_empty_and_identify_a_generation() {
        let generation = "a".repeat(32);
        assert_eq!(
            clean_generation(&format!("{generation}>")).unwrap(),
            generation
        );
        for suffix in ["typed", " ", "\r", "\0", ">"] {
            assert!(clean_generation(&format!("{generation}>{suffix}")).is_err());
        }
        assert!(clean_generation(">").is_err());
    }
}
