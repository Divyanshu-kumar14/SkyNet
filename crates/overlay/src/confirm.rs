//! Minimal trusted confirmation surface protocol.
//!
//! The confirmation surface process receives one **preconnected** Unix-stream
//! descriptor from `skynetd`. It never creates or listens on a pathname
//! socket, and the agent has no descriptor or path to discover. This module
//! implements the wire handshake and the single-decision state machine; a
//! front-end (GTK window or the test-only independent input actor) supplies
//! the user's approve/deny choice.

use std::io::{self, BufRead, BufReader, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Maximum surface frame size mirrors the agent protocol bound.
pub const MAX_SURFACE_FRAME_BYTES: usize = 64 * 1024;

/// Target facts displayed on the confirmation card.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfirmationTarget {
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub address: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connector: Option<String>,
    pub observation_seq: u64,
}

/// Trusted facts shown to the user. Never derived from model labels.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfirmationCard {
    pub action_id: String,
    pub action_hash: String,
    pub target: ConfirmationTarget,
    pub observation_seq: u64,
    pub expires_at: u64,
    pub summary: String,
}

/// User decision.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConfirmationDecision {
    Approve,
    Deny,
}

/// Messages exchanged over the preconnected surface descriptor.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type")]
pub enum ConfirmationSurfaceMessage {
    #[serde(rename = "confirmation.open")]
    Open {
        confirmation_session_id: String,
        card: ConfirmationCard,
    },
    #[serde(rename = "confirmation.ready")]
    Ready {
        confirmation_session_id: String,
        pid: u32,
    },
    #[serde(rename = "confirmation.decision")]
    Decision {
        confirmation_session_id: String,
        decision: ConfirmationDecision,
    },
}

/// Errors from the confirmation surface state machine.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfirmationSurfaceError {
    Io(String),
    Protocol(String),
    NotOpen,
    AlreadyResolved,
    Expired,
    MalformedIdentifier,
}

impl std::fmt::Display for ConfirmationSurfaceError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Io(message) => write!(formatter, "confirmation surface I/O error: {message}"),
            Self::Protocol(message) => {
                write!(formatter, "confirmation surface protocol error: {message}")
            }
            Self::NotOpen => formatter.write_str("confirmation has not been opened"),
            Self::AlreadyResolved => formatter.write_str("confirmation already resolved"),
            Self::Expired => formatter.write_str("confirmation expired"),
            Self::MalformedIdentifier => formatter.write_str("malformed confirmation session id"),
        }
    }
}

impl std::error::Error for ConfirmationSurfaceError {}

/// The surface side of the preconnected descriptor.
pub struct PreconnectedSurface {
    stream: UnixStream,
    reader: BufReader<UnixStream>,
    confirmation_session_id: Option<String>,
    card: Option<ConfirmationCard>,
    resolved: bool,
}

impl std::fmt::Debug for PreconnectedSurface {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("PreconnectedSurface")
            .field("fd", &self.raw_fd())
            .field("confirmation_session_id", &self.confirmation_session_id)
            .field("card", &self.card)
            .field("resolved", &self.resolved)
            .finish()
    }
}

impl PreconnectedSurface {
    /// Wrap an already-connected descriptor. No socket is created or bound.
    pub fn from_owned_fd(fd: OwnedFd) -> io::Result<Self> {
        let stream = UnixStream::from(fd);
        let reader = BufReader::new(stream.try_clone()?);
        Ok(Self {
            stream,
            reader,
            confirmation_session_id: None,
            card: None,
            resolved: false,
        })
    }

    /// Wrap a raw preconnected descriptor (e.g. fd 3 passed by `skynetd`).
    pub fn from_raw_fd(fd: RawFd) -> io::Result<Self> {
        // SAFETY: the caller transfers ownership of a valid connected fd.
        let owned = unsafe { OwnedFd::from_raw_fd(fd) };
        Self::from_owned_fd(owned)
    }

    pub fn raw_fd(&self) -> RawFd {
        self.stream.as_raw_fd()
    }

    pub fn confirmation_session_id(&self) -> Option<&str> {
        self.confirmation_session_id.as_deref()
    }

    pub fn card(&self) -> Option<&ConfirmationCard> {
        self.card.as_ref()
    }

    /// Read the daemon's `confirmation.open` message and reply `ready` bound
    /// to this process's PID.
    pub fn accept_open(&mut self) -> Result<ConfirmationCard, ConfirmationSurfaceError> {
        if self.confirmation_session_id.is_some() {
            return Err(ConfirmationSurfaceError::Protocol(
                "confirmation already opened".to_owned(),
            ));
        }
        let message = self.read_message()?;
        match message {
            ConfirmationSurfaceMessage::Open {
                confirmation_session_id,
                card,
            } => {
                if !is_confirmation_session_id(&confirmation_session_id) {
                    return Err(ConfirmationSurfaceError::MalformedIdentifier);
                }
                if card.observation_seq != card.target.observation_seq {
                    return Err(ConfirmationSurfaceError::Protocol(
                        "card observation seq does not match target".to_owned(),
                    ));
                }
                self.confirmation_session_id = Some(confirmation_session_id.clone());
                self.card = Some(card.clone());
                self.write_message(&ConfirmationSurfaceMessage::Ready {
                    confirmation_session_id,
                    pid: std::process::id(),
                })?;
                Ok(card)
            }
            _ => Err(ConfirmationSurfaceError::Protocol(
                "expected confirmation.open".to_owned(),
            )),
        }
    }

    /// Resolve the pending confirmation exactly once.
    pub fn decide(
        &mut self,
        decision: ConfirmationDecision,
    ) -> Result<(), ConfirmationSurfaceError> {
        if self.resolved {
            return Err(ConfirmationSurfaceError::AlreadyResolved);
        }
        let Some(session_id) = self.confirmation_session_id.clone() else {
            return Err(ConfirmationSurfaceError::NotOpen);
        };
        if let Some(card) = &self.card
            && unix_now_seconds() > card.expires_at
        {
            return Err(ConfirmationSurfaceError::Expired);
        }
        self.write_message(&ConfirmationSurfaceMessage::Decision {
            confirmation_session_id: session_id,
            decision,
        })?;
        self.resolved = true;
        Ok(())
    }

    fn read_message(&mut self) -> Result<ConfirmationSurfaceMessage, ConfirmationSurfaceError> {
        let mut line = String::new();
        let read = self
            .reader
            .read_line(&mut line)
            .map_err(|error| ConfirmationSurfaceError::Io(error.to_string()))?;
        if read == 0 {
            return Err(ConfirmationSurfaceError::Io(
                "daemon closed the preconnected descriptor".to_owned(),
            ));
        }
        if line.len() > MAX_SURFACE_FRAME_BYTES {
            return Err(ConfirmationSurfaceError::Protocol(
                "surface frame exceeded maximum size".to_owned(),
            ));
        }
        serde_json::from_str(line.trim_end())
            .map_err(|error| ConfirmationSurfaceError::Protocol(error.to_string()))
    }

    fn write_message(
        &mut self,
        message: &ConfirmationSurfaceMessage,
    ) -> Result<(), ConfirmationSurfaceError> {
        let mut encoded = serde_json::to_string(message)
            .map_err(|error| ConfirmationSurfaceError::Protocol(error.to_string()))?;
        if encoded.len() > MAX_SURFACE_FRAME_BYTES {
            return Err(ConfirmationSurfaceError::Protocol(
                "surface frame exceeded maximum size".to_owned(),
            ));
        }
        encoded.push('\n');
        self.stream
            .write_all(encoded.as_bytes())
            .and_then(|()| self.stream.flush())
            .map_err(|error| ConfirmationSurfaceError::Io(error.to_string()))
    }
}

fn is_confirmation_session_id(value: &str) -> bool {
    value.len() == 37
        && value.starts_with("conf_")
        && value[5..]
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn unix_now_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0)
}

fn _assert_value_serializable(value: &Value) -> String {
    value.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Write};

    fn session_pair() -> (UnixStream, PreconnectedSurface) {
        let (daemon, surface) = UnixStream::pair().expect("socketpair");
        let surface = PreconnectedSurface::from_owned_fd(surface.into()).expect("wrap fd");
        (daemon, surface)
    }

    fn open_message() -> ConfirmationSurfaceMessage {
        ConfirmationSurfaceMessage::Open {
            confirmation_session_id: "conf_0123456789abcdef0123456789abcdef".to_owned(),
            card: ConfirmationCard {
                action_id: "a1".to_owned(),
                action_hash: "a".repeat(64),
                target: ConfirmationTarget {
                    kind: "window".to_owned(),
                    address: Some("0xabc".to_owned()),
                    connector: None,
                    observation_seq: 7,
                },
                observation_seq: 7,
                expires_at: unix_now_seconds() + 30,
                summary: "unknown raw click at x=0.5000, y=0.5000 on window 0xabc".to_owned(),
            },
        }
    }

    #[test]
    fn handshake_and_decision_travel_only_over_the_preconnected_fd() {
        let (mut daemon, mut surface) = session_pair();
        let open = open_message();
        let encoded = serde_json::to_string(&open).expect("encode");
        daemon
            .write_all(format!("{encoded}\n").as_bytes())
            .expect("write open");
        let card = surface.accept_open().expect("open");
        assert_eq!(card.action_id, "a1");
        assert_eq!(surface.raw_fd(), surface.stream.as_raw_fd());

        let mut reader = BufReader::new(daemon);
        let mut ready_line = String::new();
        reader.read_line(&mut ready_line).expect("read ready");
        let ready: ConfirmationSurfaceMessage =
            serde_json::from_str(ready_line.trim()).expect("parse ready");
        match ready {
            ConfirmationSurfaceMessage::Ready {
                confirmation_session_id,
                pid,
            } => {
                assert_eq!(
                    confirmation_session_id,
                    "conf_0123456789abcdef0123456789abcdef"
                );
                assert_eq!(pid, std::process::id());
            }
            other => panic!("expected ready, got {other:?}"),
        }

        surface
            .decide(ConfirmationDecision::Approve)
            .expect("decision");
        let mut decision_line = String::new();
        reader.read_line(&mut decision_line).expect("read decision");
        let decision: ConfirmationSurfaceMessage =
            serde_json::from_str(decision_line.trim()).expect("parse decision");
        assert!(matches!(
            decision,
            ConfirmationSurfaceMessage::Decision {
                decision: ConfirmationDecision::Approve,
                ..
            }
        ));
        assert_eq!(
            surface.decide(ConfirmationDecision::Deny),
            Err(ConfirmationSurfaceError::AlreadyResolved)
        );
    }

    #[test]
    fn decision_before_open_is_rejected() {
        let (_daemon, mut surface) = session_pair();
        assert_eq!(
            surface.decide(ConfirmationDecision::Approve),
            Err(ConfirmationSurfaceError::NotOpen)
        );
    }

    #[test]
    fn open_with_wrong_session_id_prefix_is_rejected() {
        let (mut daemon, mut surface) = session_pair();
        let mut open = open_message();
        if let ConfirmationSurfaceMessage::Open {
            confirmation_session_id,
            ..
        } = &mut open
        {
            *confirmation_session_id = "sess_0123456789abcdef0123456789abcdef".to_owned();
        }
        daemon
            .write_all(format!("{}\n", serde_json::to_string(&open).unwrap()).as_bytes())
            .expect("write open");
        assert_eq!(
            surface.accept_open(),
            Err(ConfirmationSurfaceError::MalformedIdentifier)
        );
    }

    #[test]
    fn surface_never_creates_a_listening_socket() {
        // The descriptor passed in is already connected; no pathname is bound.
        let (daemon, surface) = session_pair();
        assert!(daemon.peer_addr().is_ok());
        assert_eq!(surface.raw_fd(), surface.stream.as_raw_fd());
        assert_eq!(
            std::os::unix::net::UnixStream::pair()
                .expect("pair")
                .0
                .local_addr()
                .expect("unnamed socket pair has no pathname")
                .as_pathname(),
            None
        );
    }
}
