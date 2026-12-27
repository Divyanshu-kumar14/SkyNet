//! Fail-closed xdg-desktop-portal ScreenCast capture backend (Task 20).
//!
//! The portal path is optional: native Hyprland capture remains the selected
//! backend. This module implements the documented ScreenCast request flow
//! (`CreateSession` → `SelectSources` → `Start` → `OpenPipeWireRemote`) behind
//! a small [`PortalClient`] boundary so tests can exercise denial, revoked
//! restore tokens, PipeWire disconnects, scope mistakes, timeouts, and
//! sensitive-content refusals without a live portal service.
//!
//! Frame transport is bounded memory (`Vec<u8>`, never base64 control
//! messages), capped at 12 fps, with persisted restore tokens written `0600`.
//! A live portal/PipeWire stream is provided by [`ZbusPortalClient`] plus the
//! local `gst-launch-1.0` `pipewiresrc` bridge; when either is unavailable the
//! backend returns an explicit error rather than silently escalating or
//! pretending capture succeeded.

use std::collections::HashMap;
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::Read;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;
use zbus::message::Type as MessageType;
use zbus::{
    Connection, DynamicType, MatchRule, MessageStream, ObjectPath, OwnedVariant, Proxy, Variant,
    block_on,
};

fn next_message(stream: &mut MessageStream) -> Option<zbus::Result<zbus::Message>> {
    use zbus::export::futures_core::Stream;
    block_on(std::future::poll_fn(|cx| {
        std::pin::Pin::new(&mut *stream).poll_next(cx)
    }))
}

use super::{CaptureRequest, DEFAULT_SAMPLING_FPS, MAX_SAMPLING_FPS};

/// Default portal request deadline.
pub const DEFAULT_PORTAL_TIMEOUT: Duration = Duration::from_secs(5);
/// Hard cap for any portal frame transported in memory.
pub const DEFAULT_MAX_PORTAL_FRAME_BYTES: usize = 16 * 1024 * 1024;
/// Maximum persisted restore token size.
pub const MAX_RESTORE_TOKEN_LEN: usize = 256;
/// Documented portal destination and object path.
pub const PORTAL_DESTINATION: &str = "org.freedesktop.portal.Desktop";
pub const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
pub const PORTAL_SCREENCAST_IFACE: &str = "org.freedesktop.portal.ScreenCast";
pub const PORTAL_REQUEST_IFACE: &str = "org.freedesktop.portal.Request";

/// Why portal capture was refused or failed. Every variant is fail-closed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PortalError {
    ConsentRequired,
    WrongScope,
    SensitiveContent,
    SourceSelectionRequired,
    SourceNotSelected { selected: String },
    PortalDenied { code: u32, reason: String },
    RevokedToken,
    Timeout,
    StreamDisconnected,
    RateLimited { retry_after_ms: u64 },
    Unavailable(String),
    Protocol(String),
    FrameTooLarge { bytes: usize, limit: usize },
    InvalidDimensions(String),
    RestoreToken(String),
    InvalidRequest(String),
}

impl PortalError {
    pub const fn code(&self) -> &'static str {
        match self {
            Self::ConsentRequired => "consent_required",
            Self::WrongScope => "wrong_consent_scope",
            Self::SensitiveContent => "sensitive_content_denied",
            Self::SourceSelectionRequired => "source_selection_required",
            Self::SourceNotSelected { .. } => "source_not_selected",
            Self::PortalDenied { .. } => "portal_denied",
            Self::RevokedToken => "restore_token_revoked",
            Self::Timeout => "timeout",
            Self::StreamDisconnected => "pipewire_disconnected",
            Self::RateLimited { .. } => "rate_limited",
            Self::Unavailable(_) => "unavailable",
            Self::Protocol(_) => "protocol_error",
            Self::FrameTooLarge { .. } => "frame_too_large",
            Self::InvalidDimensions(_) => "invalid_dimensions",
            Self::RestoreToken(_) => "restore_token_error",
            Self::InvalidRequest(_) => "invalid_request",
        }
    }
}

impl fmt::Display for PortalError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ConsentRequired => formatter.write_str("explicit ScreenCast consent is required"),
            Self::WrongScope => {
                formatter.write_str("portal consent scope does not allow ScreenCast")
            }
            Self::SensitiveContent => {
                formatter.write_str("portal capture is denied for sensitive content")
            }
            Self::SourceSelectionRequired => {
                formatter.write_str("explicit portal source selection is required")
            }
            Self::SourceNotSelected { selected } => {
                write!(
                    formatter,
                    "portal did not return the selected source {selected:?}"
                )
            }
            Self::PortalDenied { code, reason } => {
                write!(
                    formatter,
                    "portal denied request (response {code}): {reason}"
                )
            }
            Self::RevokedToken => formatter.write_str("portal restore token was revoked"),
            Self::Timeout => formatter.write_str("portal request timed out"),
            Self::StreamDisconnected => formatter.write_str("PipeWire screen stream disconnected"),
            Self::RateLimited { retry_after_ms } => {
                write!(
                    formatter,
                    "portal capture rate limited; retry in {retry_after_ms} ms"
                )
            }
            Self::Unavailable(reason) => write!(formatter, "portal unavailable: {reason}"),
            Self::Protocol(reason) => write!(formatter, "portal protocol error: {reason}"),
            Self::FrameTooLarge { bytes, limit } => {
                write!(
                    formatter,
                    "portal frame {bytes} bytes exceeds {limit} byte limit"
                )
            }
            Self::InvalidDimensions(reason) => {
                write!(formatter, "invalid portal frame dimensions: {reason}")
            }
            Self::RestoreToken(reason) => write!(formatter, "restore token error: {reason}"),
            Self::InvalidRequest(reason) => write!(formatter, "invalid portal request: {reason}"),
        }
    }
}

impl std::error::Error for PortalError {}

/// Consent scope explicitly granted for portal capture.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PortalScope {
    ScreenCast,
    RemoteDesktop,
    Other,
}

/// Explicit per-session portal consent and content classification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PortalConsent {
    pub explicit: bool,
    pub scope: PortalScope,
    /// Stable portal source token chosen by the user in the portal dialog/UI.
    pub selected_source: Option<String>,
    /// True when AT-SPI/password/banking/password-manager content is present.
    pub sensitive_content: bool,
}

impl Default for PortalConsent {
    fn default() -> Self {
        Self {
            explicit: false,
            scope: PortalScope::ScreenCast,
            selected_source: None,
            sensitive_content: false,
        }
    }
}

impl PortalConsent {
    /// Validate consent before a single portal D-Bus or PipeWire action.
    pub fn validate(&self) -> Result<(), PortalError> {
        if !self.explicit {
            return Err(PortalError::ConsentRequired);
        }
        if self.scope != PortalScope::ScreenCast {
            return Err(PortalError::WrongScope);
        }
        if self.sensitive_content {
            return Err(PortalError::SensitiveContent);
        }
        if self
            .selected_source
            .as_deref()
            .is_none_or(|value| value.trim().is_empty())
        {
            return Err(PortalError::SourceSelectionRequired);
        }
        Ok(())
    }
}

/// One ScreenCast stream returned by `Start`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PortalStreamInfo {
    pub id: u32,
    /// Portal `source_type`: 1 = monitor, 2 = window, 3 = virtual.
    pub source_type: u32,
    pub position: Option<(i32, i32)>,
    pub size: Option<(u32, u32)>,
}

impl PortalStreamInfo {
    pub fn token(&self) -> String {
        format!("stream:{}", self.id)
    }
}

/// Result of `ScreenCast.Start`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct PortalStart {
    pub streams: Vec<PortalStreamInfo>,
    pub restore_token: Option<String>,
}

/// Options passed to `CreateSession`.
#[derive(Debug, Clone)]
pub struct PortalSessionOptions {
    pub handle_token: String,
    pub session_handle_token: String,
}

/// Options passed to `SelectSources`.
#[derive(Debug, Clone)]
pub struct PortalSourceOptions {
    pub source_types: u32,
    pub cursor_mode: u32,
    pub persist_mode: u32,
    pub restore_token: Option<String>,
}

/// Abstraction over the portal D-Bus + PipeWire hand-off.
pub trait PortalClient: Send {
    fn create_session(&mut self, options: &PortalSessionOptions) -> Result<String, PortalError>;
    fn select_sources(
        &mut self,
        session: &str,
        options: &PortalSourceOptions,
    ) -> Result<(), PortalError>;
    fn start(&mut self, session: &str) -> Result<PortalStart, PortalError>;
    fn open_pipewire_remote(&mut self, session: &str) -> Result<OwnedFd, PortalError>;
    fn close_session(&mut self, _session: &str) {}
}

/// A bounded PipeWire frame stream. Implementations must never return more
/// than the negotiated `max_bytes`.
pub trait PortalStream: Send {
    fn next_frame(
        &mut self,
        deadline: Instant,
        max_bytes: usize,
    ) -> Result<PortalFrame, PortalError>;
}

/// One decoded BGRA frame held only in memory.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PortalFrame {
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub bytes: Vec<u8>,
}

impl PortalFrame {
    pub fn validate(&self, max_bytes: usize) -> Result<(), PortalError> {
        if self.width == 0 || self.height == 0 {
            return Err(PortalError::InvalidDimensions(
                "width and height must be positive".to_owned(),
            ));
        }
        let min_stride = self
            .width
            .checked_mul(4)
            .ok_or_else(|| PortalError::InvalidDimensions("stride overflow".to_owned()))?;
        if self.stride < min_stride {
            return Err(PortalError::InvalidDimensions(format!(
                "stride {} smaller than width*4 {min_stride}",
                self.stride
            )));
        }
        let expected = (self.stride as usize)
            .checked_mul(self.height as usize)
            .ok_or_else(|| PortalError::InvalidDimensions("frame size overflow".to_owned()))?;
        if expected > max_bytes {
            return Err(PortalError::FrameTooLarge {
                bytes: expected,
                limit: max_bytes,
            });
        }
        if self.bytes.len() < expected {
            return Err(PortalError::InvalidDimensions(format!(
                "frame has {} bytes, needs {expected}",
                self.bytes.len()
            )));
        }
        if self.bytes.len() > max_bytes {
            return Err(PortalError::FrameTooLarge {
                bytes: self.bytes.len(),
                limit: max_bytes,
            });
        }
        Ok(())
    }
}

/// Configuration for portal capture pacing and token storage.
#[derive(Debug, Clone)]
pub struct PortalCaptureConfig {
    /// Requested frame rate cap. Values above 12 are clamped to 12.
    pub max_fps: u32,
    pub max_frame_bytes: usize,
    pub request_timeout: Duration,
    /// Optional persisted restore-token path (`0600`, never a symlink).
    pub restore_token_path: Option<PathBuf>,
}

impl Default for PortalCaptureConfig {
    fn default() -> Self {
        Self {
            max_fps: DEFAULT_SAMPLING_FPS,
            max_frame_bytes: DEFAULT_MAX_PORTAL_FRAME_BYTES,
            request_timeout: DEFAULT_PORTAL_TIMEOUT,
            restore_token_path: None,
        }
    }
}

impl PortalCaptureConfig {
    pub fn clamped_fps(&self) -> u32 {
        self.max_fps.clamp(1, MAX_SAMPLING_FPS)
    }

    pub fn validate(&self) -> Result<(), PortalError> {
        if self.max_frame_bytes == 0 {
            return Err(PortalError::InvalidRequest(
                "max_frame_bytes must be positive".to_owned(),
            ));
        }
        if self.request_timeout.is_zero() {
            return Err(PortalError::InvalidRequest(
                "request_timeout must be positive".to_owned(),
            ));
        }
        Ok(())
    }
}

/// Read a persisted restore token with strict symlink/size checks.
pub fn load_restore_token(path: &Path) -> Result<Option<String>, PortalError> {
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(PortalError::RestoreToken(error.to_string())),
    };
    if metadata.file_type().is_symlink() {
        return Err(PortalError::RestoreToken(
            "restore token file must not be a symlink".to_owned(),
        ));
    }
    if !metadata.is_file() {
        return Err(PortalError::RestoreToken(
            "restore token path is not a regular file".to_owned(),
        ));
    }
    if metadata.len() as usize > MAX_RESTORE_TOKEN_LEN {
        return Err(PortalError::RestoreToken(
            "restore token file exceeds maximum length".to_owned(),
        ));
    }
    if metadata.permissions().mode() & 0o077 != 0 {
        return Err(PortalError::RestoreToken(
            "restore token file permissions must not be group/world accessible".to_owned(),
        ));
    }
    let mut text = String::new();
    OpenOptions::new()
        .read(true)
        .open(path)
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?
        .take((MAX_RESTORE_TOKEN_LEN + 1) as u64)
        .read_to_string(&mut text)
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    validate_restore_token_text(&text)?;
    Ok(Some(text.trim().to_owned()))
}

/// Persist a restore token as `0600` in a private directory.
pub fn store_restore_token(path: &Path, token: &str) -> Result<(), PortalError> {
    validate_restore_token_text(token)?;
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent).map_err(|error| PortalError::RestoreToken(error.to_string()))?;
        let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    }
    if let Ok(metadata) = fs::symlink_metadata(path)
        && metadata.file_type().is_symlink()
    {
        return Err(PortalError::RestoreToken(
            "refusing to overwrite restore token symlink".to_owned(),
        ));
    }
    let temp = path.with_extension("tmp");
    let _ = fs::remove_file(&temp);
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    use std::io::Write;
    file.write_all(token.trim().as_bytes())
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    file.sync_all()
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    fs::set_permissions(&temp, fs::Permissions::from_mode(0o600))
        .map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    fs::rename(&temp, path).map_err(|error| PortalError::RestoreToken(error.to_string()))?;
    Ok(())
}

fn validate_restore_token_text(token: &str) -> Result<(), PortalError> {
    let trimmed = token.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_RESTORE_TOKEN_LEN {
        return Err(PortalError::RestoreToken(
            "restore token must be 1..=256 characters".to_owned(),
        ));
    }
    if trimmed
        .chars()
        .any(|ch| !ch.is_ascii_graphic() || ch == '\u{7f}')
    {
        return Err(PortalError::RestoreToken(
            "restore token contains invalid characters".to_owned(),
        ));
    }
    Ok(())
}

/// Fail-closed portal ScreenCast capture state machine.
pub struct PortalCapture {
    client: Box<dyn PortalClient>,
    config: PortalCaptureConfig,
    stream_factory: Option<Box<dyn FnOnce() -> Box<dyn PortalStream>>>,
    consent: PortalConsent,
    active: Option<ActivePortalSession>,
    last_capture: Option<Instant>,
    frame_seq: u64,
    restore_token: Option<String>,
    disconnected: bool,
}

struct ActivePortalSession {
    handle: String,
    stream: Box<dyn PortalStream>,
    info: PortalStreamInfo,
    width: u32,
    height: u32,
}

impl PortalCapture {
    pub fn new(
        client: Box<dyn PortalClient>,
        config: PortalCaptureConfig,
    ) -> Result<Self, PortalError> {
        config.validate()?;
        let restore_token = match config.restore_token_path.as_deref() {
            Some(path) => load_restore_token(path)?,
            None => None,
        };
        Ok(Self {
            client,
            config,
            stream_factory: None,
            consent: PortalConsent::default(),
            active: None,
            last_capture: None,
            frame_seq: 0,
            restore_token,
            disconnected: false,
        })
    }

    /// Inject a stream factory for tests (must be called before `open`).
    pub fn with_stream_factory(
        mut self,
        factory: Box<dyn FnOnce() -> Box<dyn PortalStream>>,
    ) -> Self {
        self.stream_factory = Some(factory);
        self
    }

    pub fn consent(&self) -> &PortalConsent {
        &self.consent
    }

    /// Set explicit per-session consent. An inactive session cannot be opened
    /// without calling this again.
    pub fn set_consent(&mut self, consent: PortalConsent) {
        self.consent = consent;
    }

    pub fn revoke_consent(&mut self) {
        self.consent.explicit = false;
        self.close();
    }

    pub fn active_session(&self) -> Option<&str> {
        self.active.as_ref().map(|session| session.handle.as_str())
    }

    pub fn restore_token(&self) -> Option<&str> {
        self.restore_token.as_deref()
    }

    pub fn max_fps(&self) -> u32 {
        self.config.clamped_fps()
    }

    /// Close any active portal session; safe to call repeatedly.
    pub fn close(&mut self) {
        if let Some(session) = self.active.take() {
            self.client.close_session(&session.handle);
        }
    }

    /// Perform the ScreenCast handshake and open one bounded stream.
    pub fn open(&mut self, width: u32, height: u32) -> Result<PortalStreamInfo, PortalError> {
        if self.active.is_some() {
            return Err(PortalError::InvalidRequest(
                "portal session is already open".to_owned(),
            ));
        }
        self.consent.validate()?;
        if self.disconnected {
            return Err(PortalError::StreamDisconnected);
        }
        if width == 0 || height == 0 {
            return Err(PortalError::InvalidDimensions(
                "selected source must have positive dimensions".to_owned(),
            ));
        }
        let selected = self
            .consent
            .selected_source
            .clone()
            .ok_or(PortalError::SourceSelectionRequired)?;
        let session_token = format!("skynet_session_{}", self.frame_seq);
        let options = PortalSessionOptions {
            handle_token: format!("skynet_create_{}", self.frame_seq),
            session_handle_token: session_token,
        };
        let handle = self.client.create_session(&options)?;
        let select = PortalSourceOptions {
            // Monitor (1) | Window (2); explicit source selection happens in
            // the portal dialog; no RemoteDesktop permission is requested.
            source_types: 3,
            cursor_mode: 1,
            persist_mode: 2,
            restore_token: self.restore_token.clone(),
        };
        if let Err(error) = self.client.select_sources(&handle, &select) {
            self.client.close_session(&handle);
            return Err(error);
        }
        let started = match self.client.start(&handle) {
            Ok(started) => started,
            Err(error) => {
                self.client.close_session(&handle);
                return Err(error);
            }
        };
        let Some(info) = started
            .streams
            .iter()
            .find(|stream| stream.token() == selected || stream.id.to_string() == selected)
            .cloned()
        else {
            self.client.close_session(&handle);
            return Err(PortalError::SourceNotSelected { selected });
        };
        if let (Some((stream_width, stream_height)), Some((requested_width, requested_height))) =
            (info.size, Some((width, height)))
            && (stream_width != requested_width || stream_height != requested_height)
        {
            self.client.close_session(&handle);
            return Err(PortalError::InvalidDimensions(format!(
                "negotiated stream is {stream_width}x{stream_height}, expected {requested_width}x{requested_height}"
            )));
        }
        if let Some(token) = started.restore_token {
            validate_restore_token_text(&token)?;
            if let Some(path) = self.config.restore_token_path.as_deref() {
                store_restore_token(path, &token)?;
            }
            self.restore_token = Some(token.trim().to_owned());
        }
        let remote = match self.client.open_pipewire_remote(&handle) {
            Ok(fd) => fd,
            Err(error) => {
                self.client.close_session(&handle);
                return Err(error);
            }
        };
        let stream = if let Some(factory) = self.stream_factory.take() {
            drop(remote);
            factory()
        } else {
            match GStreamerPipeWireStream::spawn(info.id, width, height, self.max_fps(), remote) {
                Ok(stream) => Box::new(stream) as Box<dyn PortalStream>,
                Err(error) => {
                    self.client.close_session(&handle);
                    return Err(error);
                }
            }
        };
        self.active = Some(ActivePortalSession {
            handle,
            stream,
            info: info.clone(),
            width,
            height,
        });
        Ok(info)
    }

    /// Capture one frame at the configured bounded rate and memory limit.
    pub fn capture_frame(
        &mut self,
        request: &CaptureRequest,
    ) -> Result<(u64, PortalFrame), PortalError> {
        self.consent.validate()?;
        let now = Instant::now();
        let min_interval = Duration::from_secs_f64(1.0 / f64::from(self.config.clamped_fps()));
        if let Some(last) = self.last_capture {
            let elapsed = now.saturating_duration_since(last);
            if elapsed < min_interval {
                let remaining = min_interval - elapsed;
                return Err(PortalError::RateLimited {
                    retry_after_ms: remaining.as_millis().min(u128::from(u64::MAX)) as u64,
                });
            }
        }
        let deadline = match request.deadline {
            Some(deadline) if deadline <= now => return Err(PortalError::Timeout),
            Some(deadline) => deadline.min(now + self.config.request_timeout),
            None => now + self.config.request_timeout,
        };
        let session = self
            .active
            .as_mut()
            .ok_or(PortalError::StreamDisconnected)?;
        let frame = match session
            .stream
            .next_frame(deadline, self.config.max_frame_bytes)
        {
            Ok(frame) => frame,
            Err(PortalError::StreamDisconnected) => {
                self.disconnected = true;
                self.close();
                return Err(PortalError::StreamDisconnected);
            }
            Err(error) => return Err(error),
        };
        if frame.width != session.width || frame.height != session.height {
            return Err(PortalError::InvalidDimensions(format!(
                "frame is {}x{}, expected {}x{}",
                frame.width, frame.height, session.width, session.height
            )));
        }
        frame.validate(self.config.max_frame_bytes)?;
        self.last_capture = Some(now);
        self.frame_seq = self.frame_seq.saturating_add(1);
        let _ = session.info.id;
        Ok((self.frame_seq, frame))
    }
}

/// Real PipeWire frame bridge using the documented portal remote fd and the
/// local `gst-launch-1.0` `pipewiresrc` element.
///
/// The remote fd is inherited as fd 3 in the child process. Output is raw
/// tightly packed BGRA over a pipe (memory transport, no temp files/base64).
pub struct GStreamerPipeWireStream {
    child: Child,
    stdout: ChildStdout,
    frame_bytes: usize,
    width: u32,
    height: u32,
    disconnected: bool,
}

impl GStreamerPipeWireStream {
    pub fn spawn(
        node_id: u32,
        width: u32,
        height: u32,
        max_fps: u32,
        remote_fd: OwnedFd,
    ) -> Result<Self, PortalError> {
        if width == 0 || height == 0 {
            return Err(PortalError::InvalidDimensions(
                "stream dimensions must be positive".to_owned(),
            ));
        }
        let frame_bytes = (width as usize)
            .checked_mul(height as usize)
            .and_then(|pixels| pixels.checked_mul(4))
            .ok_or_else(|| PortalError::InvalidDimensions("frame size overflow".to_owned()))?;
        let fps = max_fps.clamp(1, MAX_SAMPLING_FPS);
        let pipeline = format!(
            "pipewiresrc fd=3 path={node_id} ! videorate max-rate={fps} ! videoconvert ! video/x-raw,format=BGRA,width={width},height={height},framerate={fps}/1 ! fdsink fd=1"
        );
        let mut command = Command::new("gst-launch-1.0");
        command
            .arg("-q")
            .arg(pipeline)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        let child_fd = remote_fd.as_raw_fd();
        unsafe {
            use std::os::unix::process::CommandExt;
            command.pre_exec(move || {
                // Move the portal PipeWire remote fd to fd 3; `pipewiresrc
                // fd=3` reads it. CLOEXEC is cleared for the inherited fd.
                if child_fd != 3 && libc::dup2(child_fd, 3) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                let flags = libc::fcntl(3, libc::F_GETFD);
                if flags < 0 || libc::fcntl(3, libc::F_SETFD, flags & !libc::FD_CLOEXEC) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let mut child = command.spawn().map_err(|error| {
            PortalError::Unavailable(format!(
                "cannot start gst-launch-1.0 pipewiresrc bridge: {error}"
            ))
        })?;
        drop(remote_fd);
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| PortalError::Unavailable("gst-launch-1.0 has no stdout".to_owned()))?;
        Ok(Self {
            child,
            stdout,
            frame_bytes,
            width,
            height,
            disconnected: false,
        })
    }
}

impl PortalStream for GStreamerPipeWireStream {
    fn next_frame(
        &mut self,
        deadline: Instant,
        max_bytes: usize,
    ) -> Result<PortalFrame, PortalError> {
        if self.disconnected {
            return Err(PortalError::StreamDisconnected);
        }
        if self.frame_bytes > max_bytes {
            return Err(PortalError::FrameTooLarge {
                bytes: self.frame_bytes,
                limit: max_bytes,
            });
        }
        let now = Instant::now();
        if now >= deadline {
            return Err(PortalError::Timeout);
        }
        let remaining = deadline.saturating_duration_since(now);
        let timeout_ms = remaining.as_millis().min(i32::MAX as u128) as i32;
        let mut poll_fd = [rustix::event::PollFd::new(
            &self.stdout,
            rustix::event::PollFlags::IN,
        )];
        let timespec = rustix::event::Timespec {
            tv_sec: i64::from(timeout_ms / 1000),
            tv_nsec: i64::from((timeout_ms % 1000) * 1_000_000),
        };
        match rustix::event::poll(&mut poll_fd, Some(&timespec)) {
            Ok(0) => return Err(PortalError::Timeout),
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => return Err(PortalError::Timeout),
            Err(_error) => {
                self.disconnected = true;
                return Err(PortalError::StreamDisconnected);
            }
        }
        let mut bytes = vec![0_u8; self.frame_bytes];
        let mut read = 0;
        while read < self.frame_bytes {
            match self.stdout.read(&mut bytes[read..]) {
                Ok(0) => {
                    self.disconnected = true;
                    return Err(PortalError::StreamDisconnected);
                }
                Ok(count) => read += count,
                Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(error) => {
                    self.disconnected = true;
                    return Err(PortalError::Unavailable(error.to_string()));
                }
            }
        }
        let frame = PortalFrame {
            width: self.width,
            height: self.height,
            stride: self.width * 4,
            bytes,
        };
        frame.validate(max_bytes)?;
        Ok(frame)
    }
}

impl Drop for GStreamerPipeWireStream {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Live portal client using zbus blocking API and request/response signals.
pub struct ZbusPortalClient {
    connection: Connection,
    next_token: u64,
}

impl ZbusPortalClient {
    pub fn connect() -> Result<Self, PortalError> {
        let connection = block_on(Connection::session()).map_err(|error| {
            PortalError::Unavailable(format!("session D-Bus unavailable: {error}"))
        })?;
        Ok(Self {
            connection,
            next_token: 0,
        })
    }

    fn sender_component(&self) -> Result<String, PortalError> {
        let unique = self
            .connection
            .unique_name()
            .ok_or_else(|| PortalError::Protocol("session bus has no unique name".to_owned()))?;
        Ok(unique.as_str().trim_start_matches(':').replace('.', "_"))
    }

    fn request_path(&self, token: &str) -> Result<String, PortalError> {
        Ok(format!(
            "/org/freedesktop/portal/desktop/request/{}/{token}",
            self.sender_component()?
        ))
    }

    fn session_path(&self, token: &str) -> Result<String, PortalError> {
        Ok(format!(
            "/org/freedesktop/portal/desktop/session/{}/{token}",
            self.sender_component()?
        ))
    }

    fn call_options(
        &self,
        method: &str,
        body: impl serde::Serialize + DynamicType,
        request_path: &str,
    ) -> Result<HashMap<String, OwnedVariant>, PortalError> {
        // Subscribe before sending the request so a fast portal reply cannot
        // race the signal subscription.
        let rule = MatchRule::builder()
            .msg_type(MessageType::Signal)
            .interface(PORTAL_REQUEST_IFACE)
            .member("Response")
            .path(request_path.to_owned())
            .build()
            .map_err(|error| PortalError::Protocol(error.to_string()))?;
        let mut iterator = block_on(MessageStream::for_match_rule(
            rule,
            &self.connection,
            std::num::NonZeroUsize::new(4),
        ))
        .map_err(|error| PortalError::Protocol(error.to_string()))?;
        block_on(self.connection.call_method(
            Some(PORTAL_DESTINATION),
            PORTAL_PATH,
            Some(PORTAL_SCREENCAST_IFACE),
            method,
            &body,
        ))
        .map_err(|error| PortalError::Unavailable(error.to_string()))?;
        // Wait for the matching Response signal with a bounded timeout. The
        // match rule was registered before the method call, so an early reply
        // is buffered; the worker only drains that first response.
        let (sender, receiver) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            if let Some(item) = next_message(&mut iterator) {
                let _ = sender.send(item);
            }
        });
        let response = match receiver.recv_timeout(DEFAULT_PORTAL_TIMEOUT) {
            Ok(Ok(message)) => message,
            Ok(Err(error)) => return Err(PortalError::Protocol(error.to_string())),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                return Err(PortalError::Timeout);
            }
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                return Err(PortalError::Protocol("signal stream closed".to_owned()));
            }
        };
        let header = response.header();
        if header.member().map(|m| m.as_str()) != Some("Response") {
            return Err(PortalError::Protocol("unexpected portal signal".to_owned()));
        }
        let (code, results): (u32, HashMap<String, OwnedVariant>) =
            response
                .body()
                .deserialize()
                .map_err(|error| PortalError::Protocol(error.to_string()))?;
        if code != 0 {
            let reason = results
                .get("reason")
                .and_then(|value| String::try_from(value.clone()).ok())
                .unwrap_or_else(|| "portal request cancelled or denied".to_owned());
            return match code {
                1 => Err(PortalError::PortalDenied { code, reason }),
                2 => Err(PortalError::RevokedToken),
                _ => Err(PortalError::PortalDenied { code, reason }),
            };
        }
        Ok(results)
    }

    fn options_owned(
        values: &[(&str, Value)],
    ) -> Result<HashMap<String, OwnedVariant>, PortalError> {
        let mut map = HashMap::new();
        for (key, value) in values {
            let zv = match value {
                Value::String(text) => Variant::from(text.clone()),
                Value::Number(number) => {
                    if let Some(value) = number.as_u64() {
                        Variant::from(value as u32)
                    } else {
                        return Err(PortalError::Protocol(
                            "unsupported option number".to_owned(),
                        ));
                    }
                }
                _ => {
                    return Err(PortalError::Protocol(
                        "unsupported portal option".to_owned(),
                    ));
                }
            };
            map.insert(
                (*key).to_owned(),
                zv.try_to_owned()
                    .map_err(|error| PortalError::Protocol(error.to_string()))?,
            );
        }
        Ok(map)
    }
}

impl PortalClient for ZbusPortalClient {
    fn create_session(&mut self, options: &PortalSessionOptions) -> Result<String, PortalError> {
        self.next_token += 1;
        let request_path = self.request_path(&options.handle_token)?;
        let session_path = self.session_path(&options.session_handle_token)?;
        let opts = Self::options_owned(&[
            ("handle_token", Value::String(options.handle_token.clone())),
            (
                "session_handle_token",
                Value::String(options.session_handle_token.clone()),
            ),
        ])?;
        let _ = self.call_options("CreateSession", &(opts,), &request_path)?;
        Ok(session_path)
    }

    fn select_sources(
        &mut self,
        session: &str,
        options: &PortalSourceOptions,
    ) -> Result<(), PortalError> {
        self.next_token += 1;
        let token = format!("skynet_select_{}", self.next_token);
        let request_path = self.request_path(&token)?;
        let mut values = vec![
            ("handle_token", Value::String(token)),
            (
                "types",
                Value::Number(serde_json::Number::from(options.source_types)),
            ),
            (
                "cursor_mode",
                Value::Number(serde_json::Number::from(options.cursor_mode)),
            ),
            (
                "persist_mode",
                Value::Number(serde_json::Number::from(options.persist_mode)),
            ),
        ];
        if let Some(restore) = &options.restore_token {
            values.push(("restore_token", Value::String(restore.clone())));
        }
        let opts = Self::options_owned(&values)?;
        let session_path = ObjectPath::try_from(session.to_owned())
            .map_err(|error| PortalError::Protocol(error.to_string()))?;
        self.call_options("SelectSources", (session_path, opts), &request_path)?;
        Ok(())
    }

    fn start(&mut self, session: &str) -> Result<PortalStart, PortalError> {
        self.next_token += 1;
        let token = format!("skynet_start_{}", self.next_token);
        let request_path = self.request_path(&token)?;
        let opts = Self::options_owned(&[("handle_token", Value::String(token))])?;
        let session_path = ObjectPath::try_from(session.to_owned())
            .map_err(|error| PortalError::Protocol(error.to_string()))?;
        let results = self.call_options("Start", (session_path, "", opts), &request_path)?;
        let stream_value = results
            .get("streams")
            .ok_or_else(|| PortalError::Protocol("Start response has no streams".to_owned()))?;
        let streams = parse_streams(stream_value)?;
        let restore_token = results
            .get("restore_token")
            .and_then(|value| String::try_from(value.clone()).ok());
        Ok(PortalStart {
            streams,
            restore_token,
        })
    }

    fn open_pipewire_remote(&mut self, session: &str) -> Result<OwnedFd, PortalError> {
        let opts = HashMap::<String, OwnedVariant>::new();
        let session_path = ObjectPath::try_from(session.to_owned())
            .map_err(|error| PortalError::Protocol(error.to_string()))?;
        let message = block_on(self.connection.call_method(
            Some(PORTAL_DESTINATION),
            PORTAL_PATH,
            Some(PORTAL_SCREENCAST_IFACE),
            "OpenPipeWireRemote",
            &(session_path, opts),
        ))
        .map_err(|error| PortalError::Unavailable(error.to_string()))?;
        let owned: zbus::OwnedFd = message
            .body()
            .deserialize()
            .map_err(|error| PortalError::Protocol(error.to_string()))?;
        Ok(owned.into())
    }

    fn close_session(&mut self, session: &str) {
        let _ = block_on(self.connection.call_method(
            Some(PORTAL_DESTINATION),
            session,
            Some("org.freedesktop.portal.Session"),
            "Close",
            &(),
        ));
    }
}

fn parse_streams(value: &OwnedVariant) -> Result<Vec<PortalStreamInfo>, PortalError> {
    // Streams are `a(ua{sv})`; zbus wire types can deserialize owned variants.
    let raw: Vec<(u32, HashMap<String, OwnedVariant>)> = value
        .try_clone()
        .map_err(|error| PortalError::Protocol(error.to_string()))?
        .try_into()
        .map_err(|error| PortalError::Protocol(format!("invalid portal streams: {error}")))?;
    let mut streams = Vec::with_capacity(raw.len());
    for (id, props) in raw {
        let source_type = props
            .get("source_type")
            .and_then(|v| u32::try_from(v.clone()).ok())
            .unwrap_or(0);
        let position = props
            .get("position")
            .and_then(|v| <(i32, i32)>::try_from(v.clone()).ok());
        let size = props
            .get("size")
            .and_then(|v| <(u32, u32)>::try_from(v.clone()).ok());
        streams.push(PortalStreamInfo {
            id,
            source_type,
            position,
            size,
        });
    }
    Ok(streams)
}

impl From<zbus::OwnedFd> for PortalOwnedFdAdapter {
    fn from(value: zbus::OwnedFd) -> Self {
        Self(std::os::fd::OwnedFd::from(value))
    }
}

pub struct PortalOwnedFdAdapter(pub std::os::fd::OwnedFd);

/// Probe only whether the session portal exposes ScreenCast (no dialog).
pub fn portal_available() -> Result<u32, PortalError> {
    let connection = block_on(Connection::session())
        .map_err(|error| PortalError::Unavailable(format!("session D-Bus unavailable: {error}")))?;
    let proxy = block_on(Proxy::new(
        &connection,
        PORTAL_DESTINATION,
        PORTAL_PATH,
        PORTAL_SCREENCAST_IFACE,
    ))
    .map_err(|error| PortalError::Unavailable(error.to_string()))?;
    let version: u32 = block_on(proxy.get_property("version"))
        .map_err(|error| PortalError::Unavailable(error.to_string()))?;
    Ok(version)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};

    #[derive(Default)]
    struct FakeClient {
        calls: Arc<Mutex<Vec<String>>>,
        create_result: Option<Result<String, PortalError>>,
        select_result: Option<Result<(), PortalError>>,
        start_result: Option<Result<PortalStart, PortalError>>,
        closed: Arc<Mutex<Vec<String>>>,
    }

    impl PortalClient for FakeClient {
        fn create_session(
            &mut self,
            options: &PortalSessionOptions,
        ) -> Result<String, PortalError> {
            self.calls
                .lock()
                .unwrap()
                .push(format!("create:{}", options.handle_token));
            self.create_result
                .clone()
                .unwrap_or_else(|| Ok(format!("/session/{}", options.session_handle_token)))
        }

        fn select_sources(
            &mut self,
            session: &str,
            options: &PortalSourceOptions,
        ) -> Result<(), PortalError> {
            self.calls
                .lock()
                .unwrap()
                .push(format!("select:{session}:{:?}", options.restore_token));
            self.select_result.clone().unwrap_or(Ok(()))
        }

        fn start(&mut self, session: &str) -> Result<PortalStart, PortalError> {
            self.calls.lock().unwrap().push(format!("start:{session}"));
            self.start_result.clone().unwrap_or_else(|| {
                Ok(PortalStart {
                    streams: vec![PortalStreamInfo {
                        id: 7,
                        source_type: 1,
                        position: Some((0, 0)),
                        size: Some((100, 50)),
                    }],
                    restore_token: Some("token-1".to_owned()),
                })
            })
        }

        fn open_pipewire_remote(&mut self, session: &str) -> Result<OwnedFd, PortalError> {
            self.calls.lock().unwrap().push(format!("remote:{session}"));
            let (read, _write) = std::os::unix::net::UnixStream::pair().unwrap();
            Ok(OwnedFd::from(read))
        }

        fn close_session(&mut self, session: &str) {
            self.closed.lock().unwrap().push(session.to_owned());
        }
    }

    struct FakeStream {
        frames: Vec<Result<PortalFrame, PortalError>>,
    }

    impl PortalStream for FakeStream {
        fn next_frame(
            &mut self,
            _deadline: Instant,
            max_bytes: usize,
        ) -> Result<PortalFrame, PortalError> {
            if self.frames.is_empty() {
                return Err(PortalError::StreamDisconnected);
            }
            let frame = self.frames.remove(0)?;
            frame.validate(max_bytes)?;
            Ok(frame)
        }
    }

    fn frame(width: u32, height: u32, value: u8) -> PortalFrame {
        PortalFrame {
            width,
            height,
            stride: width * 4,
            bytes: vec![value; (width * height * 4) as usize],
        }
    }

    fn consent() -> PortalConsent {
        PortalConsent {
            explicit: true,
            scope: PortalScope::ScreenCast,
            selected_source: Some("stream:7".to_owned()),
            sensitive_content: false,
        }
    }

    fn request(deadline: Option<Instant>) -> CaptureRequest {
        CaptureRequest {
            target: skynet_protocol::Target {
                kind: skynet_protocol::TargetKind::Monitor,
                address: None,
                connector: Some("portal:stream:7".to_owned()),
                observation_seq: 0,
            },
            fresh_after_seq: None,
            max_width: None,
            deadline,
        }
    }

    fn capture_with(
        client: FakeClient,
        stream_factory: Option<Box<dyn FnOnce() -> Box<dyn PortalStream>>>,
        config: PortalCaptureConfig,
    ) -> PortalCapture {
        let mut capture = PortalCapture::new(Box::new(client), config).expect("capture");
        if let Some(factory) = stream_factory {
            capture = capture.with_stream_factory(factory);
        }
        capture
    }

    #[test]
    fn no_consent_never_calls_portal_or_pipewire() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let client = FakeClient {
            calls: Arc::clone(&calls),
            ..FakeClient::default()
        };
        let mut capture = capture_with(client, None, PortalCaptureConfig::default());
        assert_eq!(capture.open(100, 50), Err(PortalError::ConsentRequired));
        assert_eq!(
            capture.capture_frame(&request(None)),
            Err(PortalError::ConsentRequired)
        );
        assert!(calls.lock().unwrap().is_empty());
    }

    #[test]
    fn wrong_scope_and_sensitive_content_fail_closed() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let client = FakeClient {
            calls: Arc::clone(&calls),
            ..FakeClient::default()
        };
        let mut capture = capture_with(client, None, PortalCaptureConfig::default());
        let mut remote_desktop = consent();
        remote_desktop.scope = PortalScope::RemoteDesktop;
        capture.set_consent(remote_desktop);
        assert_eq!(capture.open(100, 50), Err(PortalError::WrongScope));
        let mut sensitive = consent();
        sensitive.sensitive_content = true;
        capture.set_consent(sensitive);
        assert_eq!(capture.open(100, 50), Err(PortalError::SensitiveContent));
        let no_source = PortalConsent {
            selected_source: None,
            ..consent()
        };
        capture.set_consent(no_source);
        assert_eq!(
            capture.open(100, 50),
            Err(PortalError::SourceSelectionRequired)
        );
        assert!(calls.lock().unwrap().is_empty());
    }

    #[test]
    fn portal_denial_and_revoked_restore_token_fail_closed() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let client = FakeClient {
            calls,
            create_result: Some(Err(PortalError::PortalDenied {
                code: 1,
                reason: "cancelled".to_owned(),
            })),
            ..FakeClient::default()
        };
        let mut capture = capture_with(client, None, PortalCaptureConfig::default());
        capture.set_consent(consent());
        assert_eq!(
            capture.open(100, 50),
            Err(PortalError::PortalDenied {
                code: 1,
                reason: "cancelled".to_owned()
            })
        );

        let revoked = FakeClient {
            select_result: Some(Err(PortalError::RevokedToken)),
            ..FakeClient::default()
        };
        let mut capture = capture_with(revoked, None, PortalCaptureConfig::default());
        capture.set_consent(consent());
        assert_eq!(capture.open(100, 50), Err(PortalError::RevokedToken));
    }

    #[test]
    fn unselected_source_closes_session_and_never_opens_stream() {
        let closed = Arc::new(Mutex::new(Vec::new()));
        let client = FakeClient {
            closed: Arc::clone(&closed),
            start_result: Some(Ok(PortalStart {
                streams: vec![PortalStreamInfo {
                    id: 9,
                    source_type: 1,
                    position: None,
                    size: Some((100, 50)),
                }],
                restore_token: None,
            })),
            ..FakeClient::default()
        };
        let mut capture = capture_with(client, None, PortalCaptureConfig::default());
        capture.set_consent(consent());
        assert_eq!(
            capture.open(100, 50),
            Err(PortalError::SourceNotSelected {
                selected: "stream:7".to_owned()
            })
        );
        assert_eq!(*closed.lock().unwrap(), vec!["/session/skynet_session_0"]);
    }

    #[test]
    fn pipewire_disconnect_requires_new_explicit_session() {
        let closed = Arc::new(Mutex::new(Vec::new()));
        let client = FakeClient {
            closed: Arc::clone(&closed),
            ..FakeClient::default()
        };
        let stream = FakeStream {
            frames: vec![Ok(frame(100, 50, 1)), Err(PortalError::StreamDisconnected)],
        };
        let mut capture = capture_with(
            client,
            Some(Box::new(move || Box::new(stream) as Box<dyn PortalStream>)),
            PortalCaptureConfig {
                max_fps: 12,
                ..PortalCaptureConfig::default()
            },
        );
        capture.set_consent(consent());
        assert!(capture.open(100, 50).is_ok());
        let (seq, first) = capture.capture_frame(&request(None)).expect("first frame");
        assert_eq!(seq, 1);
        assert_eq!(first.bytes.len(), 100 * 50 * 4);
        // Rate limit applies within the 12 fps window.
        assert!(matches!(
            capture.capture_frame(&request(None)),
            Err(PortalError::RateLimited { .. })
        ));
        std::thread::sleep(Duration::from_millis(90));
        assert_eq!(
            capture.capture_frame(&request(None)),
            Err(PortalError::StreamDisconnected)
        );
        assert!(capture.active_session().is_none());
        assert_eq!(closed.lock().unwrap().len(), 1);
        // Reopen is refused until a fresh explicit consent is set.
        capture.revoke_consent();
        assert_eq!(capture.open(100, 50), Err(PortalError::ConsentRequired));
    }

    #[test]
    fn timeout_and_oversized_frames_fail_closed() {
        struct SlowStream;
        impl PortalStream for SlowStream {
            fn next_frame(
                &mut self,
                deadline: Instant,
                _max_bytes: usize,
            ) -> Result<PortalFrame, PortalError> {
                if Instant::now() >= deadline {
                    Err(PortalError::Timeout)
                } else {
                    std::thread::sleep(Duration::from_millis(20));
                    Err(PortalError::Timeout)
                }
            }
        }
        let client = FakeClient::default();
        let mut capture = capture_with(
            client,
            Some(Box::new(|| Box::new(SlowStream) as Box<dyn PortalStream>)),
            PortalCaptureConfig {
                request_timeout: Duration::from_millis(1),
                ..PortalCaptureConfig::default()
            },
        );
        capture.set_consent(consent());
        capture.open(100, 50).unwrap();
        assert_eq!(
            capture.capture_frame(&request(Some(Instant::now() + Duration::from_millis(1)))),
            Err(PortalError::Timeout)
        );

        let big = PortalFrame {
            width: 100,
            height: 50,
            stride: 400,
            bytes: vec![0; 100 * 50 * 4],
        };
        assert!(matches!(
            big.validate(1024),
            Err(PortalError::FrameTooLarge { .. })
        ));
        capture.close();
    }

    #[test]
    fn restore_token_is_persisted_0600_and_rejects_symlinks() {
        let dir = std::env::temp_dir().join(format!(
            "skynet-portal-token-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("restore.token");
        store_restore_token(&path, "abc123").unwrap();
        let metadata = fs::symlink_metadata(&path).unwrap();
        assert_eq!(metadata.permissions().mode() & 0o777, 0o600);
        assert_eq!(
            load_restore_token(&path).unwrap().as_deref(),
            Some("abc123")
        );

        let link = dir.join("link.token");
        std::os::unix::fs::symlink(&path, &link).unwrap();
        assert!(matches!(
            load_restore_token(&link),
            Err(PortalError::RestoreToken(_))
        ));
        assert!(matches!(
            store_restore_token(&link, "other"),
            Err(PortalError::RestoreToken(_))
        ));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn consent_validation_covers_all_fail_closed_cases() {
        assert_eq!(
            PortalConsent::default().validate(),
            Err(PortalError::ConsentRequired)
        );
        let mut wrong = consent();
        wrong.scope = PortalScope::Other;
        assert_eq!(wrong.validate(), Err(PortalError::WrongScope));
        let mut sensitive = consent();
        sensitive.sensitive_content = true;
        assert_eq!(sensitive.validate(), Err(PortalError::SensitiveContent));
        let mut no_source = consent();
        no_source.selected_source = Some(" ".to_owned());
        assert_eq!(
            no_source.validate(),
            Err(PortalError::SourceSelectionRequired)
        );
        assert_eq!(consent().validate(), Ok(()));
    }
}
