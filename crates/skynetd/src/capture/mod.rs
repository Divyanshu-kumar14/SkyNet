//! Native capture: focused-window toplevel export, monitor screencopy fallback,
//! buffer normalization and frame publication into the sealed registry.

pub mod portal;
pub mod screencopy;
pub mod toplevel;

use std::ffi::c_void;
use std::fmt;
use std::io;
use std::os::fd::{AsFd, OwnedFd};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use rustix::fs::{MemfdFlags, ftruncate, memfd_create};
use rustix::mm::{MapFlags, ProtFlags, mmap, munmap};
use skynet_protocol::{Target, TargetKind};
use wayland_client::backend::ObjectId;
use wayland_client::globals::{GlobalListContents, registry_queue_init};
use wayland_client::protocol::{
    wl_buffer, wl_callback, wl_output, wl_registry, wl_shm, wl_shm_pool,
};
use wayland_client::{Connection, Dispatch, EventQueue, Proxy, QueueHandle, WEnum};
use wayland_protocols_wlr::screencopy::v1::client::{
    zwlr_screencopy_frame_v1, zwlr_screencopy_manager_v1,
};

use crate::context::{ContextError, EventStream, HyprlandContext, TargetTracker};
use crate::frames::{
    BgraFrame, FrameError, FrameLease, FrameRegistry, LeaseId, with_read_only_mapping,
};
use crate::wayland::protocols::hyprland_toplevel_export::{
    hyprland_toplevel_export_frame_v1, hyprland_toplevel_export_manager_v1,
};
use crate::wayland::{self, Outputs, SyncDone};

pub use crate::context::{LogicalGeometry, PixelGeometry, Transform};

/// Upper bound on how long a fresh-frame request waits for damage before it
/// falls back to an immediate capture on an unchanged screen.
pub const MAX_FRESH_WAIT: Duration = Duration::from_millis(500);

/// Time reserved after a damage wait so the immediate fallback still completes
/// inside the caller's deadline. This covers typical compositor frame scheduling
/// as well as local buffer publication.
pub const FRESH_FALLBACK_RESERVE: Duration = Duration::from_millis(60);

/// Default deadline for a single capture protocol roundtrip.
pub const DEFAULT_CAPTURE_DEADLINE: Duration = Duration::from_secs(2);

/// Hard cap for continuous observation sampling.
pub const MAX_SAMPLING_FPS: u32 = 30;
/// Default cap for native and portal capture.
pub const DEFAULT_SAMPLING_FPS: u32 = 12;

/// Paces continuous captures and keeps at most one pending request.
///
/// A session that is not active pauses capture: pending requests are dropped
/// and the pacing clock resets so the first frame of a new session is not
/// delayed. New requests replace older pending ones (latest wins).
#[derive(Debug)]
pub struct SamplingGate {
    max_fps: u32,
    min_interval: Duration,
    last_started: Option<Instant>,
    pending: Option<CaptureRequest>,
}

impl Default for SamplingGate {
    fn default() -> Self {
        Self::new()
    }
}

impl SamplingGate {
    /// Create a gate with the default capture cap.
    pub fn new() -> Self {
        Self::with_max_fps(DEFAULT_SAMPLING_FPS)
    }

    /// Create a gate with a lower fps cap.
    pub fn with_max_fps(fps: u32) -> Self {
        let max_fps = fps.clamp(1, MAX_SAMPLING_FPS);
        Self {
            max_fps,
            min_interval: Duration::from_secs_f64(1.0 / f64::from(max_fps)),
            last_started: None,
            pending: None,
        }
    }

    pub const fn max_fps(&self) -> u32 {
        self.max_fps
    }

    pub fn pending_count(&self) -> usize {
        usize::from(self.pending.is_some())
    }

    /// Offer a request. Returns it immediately when pacing allows starting
    /// now; otherwise keeps it as the single latest pending request.
    pub fn offer(
        &mut self,
        request: CaptureRequest,
        session_active: bool,
        now: Instant,
    ) -> Option<CaptureRequest> {
        if !session_active {
            self.pause();
            return None;
        }
        self.pending = Some(request);
        self.try_take(now)
    }

    /// Return the pending request if the rate limit allows starting at `now`.
    pub fn try_take(&mut self, now: Instant) -> Option<CaptureRequest> {
        self.pending.as_ref()?;
        if let Some(last) = self.last_started
            && now.saturating_duration_since(last) < self.min_interval
        {
            return None;
        }
        self.last_started = Some(now);
        self.pending.take()
    }

    /// Time until the next pending request may start under the rate cap.
    pub fn time_until_ready(&self, now: Instant) -> Duration {
        match self.last_started {
            Some(last) => self
                .min_interval
                .saturating_sub(now.saturating_duration_since(last)),
            None => Duration::ZERO,
        }
    }

    /// Pause capture and discard any pending request.
    pub fn pause(&mut self) {
        self.pending = None;
        self.last_started = None;
    }
}

/// A request for one observation of `target`.
#[derive(Debug, Clone)]
pub struct CaptureRequest {
    pub target: Target,
    /// When set, the caller already saw frame `fresh_after_seq` and needs a
    /// newer observation. On an unchanged screen the backend waits for damage
    /// only until the bounded fresh wait or the request deadline, then falls
    /// back to an immediate capture.
    pub fresh_after_seq: Option<u64>,
    /// Downscale the captured frame so its width does not exceed this value.
    /// `None` keeps the native capture resolution.
    pub max_width: Option<u32>,
    /// Absolute deadline for the whole request. `None` means capture
    /// immediately without waiting for damage.
    pub deadline: Option<Instant>,
}

/// Result of a successful observation: metadata for the published frame.
#[derive(Debug, Clone, PartialEq)]
pub struct Observation {
    pub active_window: Option<crate::context::ActiveWindowInfo>,
    pub seq: u64,
    pub target: Target,
    /// Seconds since the Unix epoch when the frame was captured.
    pub captured_at: f64,
    pub logical_geometry: LogicalGeometry,
    pub pixel_geometry: PixelGeometry,
    pub transform: Transform,
    pub cursor_present: bool,
    pub overlays_present: bool,
}

/// A native capture backend.
pub trait CaptureBackend {
    fn capture(&mut self, request: CaptureRequest) -> Result<Observation, CaptureError>;
}

/// Pixel format reported by a `wl_shm` buffer event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShmFormat {
    Argb8888,
    Xrgb8888,
}

impl ShmFormat {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Argb8888 => "argb8888",
            Self::Xrgb8888 => "xrgb8888",
        }
    }
}

/// Decision for a fresh-frame request before touching the compositor.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FreshPlan {
    /// How long to wait for damage on an unchanged screen before falling back.
    pub wait_for_damage: Option<Duration>,
    /// Whether a timed-out damage wait must be followed by an immediate copy.
    pub fallback_to_immediate: bool,
}

/// Bounded freshness policy for `fresh_after_seq`.
///
/// * `fresh_after_seq == latest_seq` with a future deadline: wait for damage for
///   at most `MAX_FRESH_WAIT`, but leave `FRESH_FALLBACK_RESERVE` before the
///   deadline so the immediate fallback still finishes in time.
/// * Any other request (no freshness requirement, older sequence, or no
///   deadline) captures immediately and never blocks.
/// * A requested sequence newer than the latest published frame is invalid.
pub fn plan_fresh_capture(
    now: Instant,
    fresh_after_seq: Option<u64>,
    latest_seq: u64,
    deadline: Option<Instant>,
) -> Result<FreshPlan, CaptureError> {
    let immediate = FreshPlan {
        wait_for_damage: None,
        fallback_to_immediate: false,
    };
    let Some(requested) = fresh_after_seq else {
        return Ok(immediate);
    };
    if requested > latest_seq {
        return Err(CaptureError::InvalidFreshness {
            requested,
            latest: latest_seq,
        });
    }
    let Some(deadline) = deadline else {
        return Ok(immediate);
    };
    if requested != latest_seq || latest_seq == 0 {
        return Ok(immediate);
    }
    let Some(remaining) = deadline.checked_duration_since(now) else {
        return Ok(immediate);
    };
    let Some(budget) = remaining.checked_sub(FRESH_FALLBACK_RESERVE) else {
        return Ok(immediate);
    };
    let wait = budget.min(MAX_FRESH_WAIT);
    if wait.is_zero() {
        return Ok(immediate);
    }
    Ok(FreshPlan {
        wait_for_damage: Some(wait),
        fallback_to_immediate: true,
    })
}

fn map_image_error(error: crate::image::ImageError) -> CaptureError {
    match error {
        crate::image::ImageError::InvalidRequest(message)
        | crate::image::ImageError::Overflow(message) => CaptureError::InvalidRequest(message),
        crate::image::ImageError::InvalidBuffer(message) => CaptureError::InvalidBuffer(message),
    }
}

/// Compute the published dimensions after enforcing `max_width`.
pub fn fit_dimensions(
    width: u32,
    height: u32,
    max_width: Option<u32>,
) -> Result<(u32, u32), CaptureError> {
    crate::image::fit_dimensions(width, height, max_width).map_err(map_image_error)
}

/// Re-pack a `wl_shm` buffer event's pixels into tightly packed upright BGRA.
pub fn normalize_bgra(
    src: &[u8],
    src_width: u32,
    src_height: u32,
    src_stride: u32,
    format: ShmFormat,
    y_invert: bool,
) -> Result<Vec<u8>, CaptureError> {
    if src_width == 0 || src_height == 0 {
        return Err(CaptureError::InvalidBuffer(format!(
            "buffer dimensions must be positive (got {src_width}x{src_height})"
        )));
    }
    let row_bytes = u64::from(src_width)
        .checked_mul(4)
        .ok_or_else(|| CaptureError::InvalidBuffer("row size overflows".to_owned()))?;
    if u64::from(src_stride) < row_bytes {
        return Err(CaptureError::InvalidBuffer(format!(
            "stride {src_stride} is smaller than width {src_width} * 4"
        )));
    }
    let required = u64::from(src_stride)
        .checked_mul(u64::from(src_height))
        .ok_or_else(|| CaptureError::InvalidBuffer("buffer size overflows".to_owned()))?;
    let required = usize::try_from(required)
        .map_err(|_| CaptureError::InvalidBuffer("buffer size overflows".to_owned()))?;
    if src.len() < required {
        return Err(CaptureError::InvalidBuffer(format!(
            "buffer has {} bytes but stride * height needs {required}",
            src.len()
        )));
    }
    let row_bytes = usize::try_from(row_bytes)
        .map_err(|_| CaptureError::InvalidBuffer("row size overflows".to_owned()))?;
    let height = usize::try_from(src_height)
        .map_err(|_| CaptureError::InvalidBuffer("height overflows".to_owned()))?;
    let stride = usize::try_from(src_stride)
        .map_err(|_| CaptureError::InvalidBuffer("stride overflows".to_owned()))?;
    let mut out = Vec::with_capacity(row_bytes * height);
    for row in 0..height {
        let src_row = if y_invert { height - 1 - row } else { row };
        let src_start = src_row * stride;
        out.extend_from_slice(&src[src_start..src_start + row_bytes]);
    }
    if format == ShmFormat::Xrgb8888 {
        for pixel in out.as_chunks_mut::<4>().0 {
            pixel[3] = 0xff;
        }
    }
    Ok(out)
}

/// Downscale tightly packed BGRA pixels to `dst_width x dst_height`.
pub fn downscale_bgra(
    src: &[u8],
    src_width: u32,
    src_height: u32,
    dst_width: u32,
    dst_height: u32,
) -> Result<Vec<u8>, CaptureError> {
    crate::image::downscale_bgra(src, src_width, src_height, dst_width, dst_height)
        .map_err(map_image_error)
}

/// A completed compositor frame, before normalization or publication.
pub(crate) struct CapturedFrame {
    holder: ShmBuffer,
    y_invert: bool,
}

/// Shm buffer parameters reported by a capture frame object.
#[derive(Debug, Clone, Copy)]
pub(crate) struct BufferSpec {
    pub(crate) format: ShmFormat,
    pub(crate) width: u32,
    pub(crate) height: u32,
    pub(crate) stride: u32,
}

/// A client-side `wl_shm` buffer plus its writable mapping.
pub(crate) struct ShmBuffer {
    fd: Arc<OwnedFd>,
    buffer: wl_buffer::WlBuffer,
    ptr: *mut c_void,
    len: usize,
    width: u32,
    height: u32,
    stride: u32,
    format: ShmFormat,
    mapped: bool,
    proxies_destroyed: bool,
}

fn validate_buffer_spec(spec: &BufferSpec) -> Result<(), CaptureError> {
    let min_stride = u64::from(spec.width)
        .checked_mul(4)
        .ok_or_else(|| CaptureError::InvalidBuffer("shm row size overflows".to_owned()))?;
    if spec.width == 0 || spec.height == 0 || u64::from(spec.stride) < min_stride {
        return Err(CaptureError::InvalidBuffer(format!(
            "compositor proposed an invalid buffer: {}x{} stride {}",
            spec.width, spec.height, spec.stride
        )));
    }
    Ok(())
}

impl ShmBuffer {
    pub(crate) fn new(
        shm: &wl_shm::WlShm,
        qh: &QueueHandle<WaylandState>,
        spec: &BufferSpec,
    ) -> Result<Self, CaptureError> {
        validate_buffer_spec(spec)?;
        let length = u64::from(spec.stride)
            .checked_mul(u64::from(spec.height))
            .ok_or_else(|| CaptureError::InvalidBuffer("shm buffer size overflows".to_owned()))?;
        let len = usize::try_from(length)
            .map_err(|_| CaptureError::InvalidBuffer("shm buffer size overflows".to_owned()))?;
        if len > crate::image::MAX_IMAGE_BYTES {
            return Err(CaptureError::InvalidBuffer(
                "shm buffer is too large".to_owned(),
            ));
        }
        let pool_len = i32::try_from(length)
            .map_err(|_| CaptureError::InvalidBuffer("shm buffer is too large".to_owned()))?;
        let width = i32::try_from(spec.width)
            .map_err(|_| CaptureError::InvalidBuffer("shm width is too large".to_owned()))?;
        let height = i32::try_from(spec.height)
            .map_err(|_| CaptureError::InvalidBuffer("shm height is too large".to_owned()))?;
        let stride = i32::try_from(spec.stride)
            .map_err(|_| CaptureError::InvalidBuffer("shm stride is too large".to_owned()))?;

        let fd = memfd_create(
            "skynet-capture",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )
        .map_err(io::Error::from)?;
        ftruncate(&fd, length).map_err(io::Error::from)?;
        // SAFETY: `fd` is a fresh memfd sized to `length`; the mapping is kept
        // alive for the lifetime of this buffer and unmapped in `Drop`.
        let ptr = unsafe {
            mmap(
                std::ptr::null_mut(),
                len,
                ProtFlags::READ | ProtFlags::WRITE,
                MapFlags::SHARED,
                fd.as_fd(),
                0,
            )
        }
        .map_err(io::Error::from)?;
        let pool = shm.create_pool(fd.as_fd(), pool_len, qh, ());
        let format = match spec.format {
            ShmFormat::Argb8888 => wl_shm::Format::Argb8888,
            ShmFormat::Xrgb8888 => wl_shm::Format::Xrgb8888,
        };
        let buffer = pool.create_buffer(0, width, height, stride, format, qh, ());
        // The pool can be destroyed once the buffer is created; the buffer stays valid.
        pool.destroy();
        Ok(Self {
            fd: Arc::new(fd),
            buffer,
            ptr,
            len,
            width: spec.width,
            height: spec.height,
            stride: spec.stride,
            format: spec.format,
            mapped: true,
            proxies_destroyed: false,
        })
    }

    pub(crate) fn buffer(&self) -> &wl_buffer::WlBuffer {
        &self.buffer
    }

    pub(crate) fn bytes(&self) -> &[u8] {
        debug_assert!(self.mapped, "shm mapping is no longer available");
        // SAFETY: the mapping covers `len` initialized bytes after the
        // compositor signals `ready`; the borrow is tied to `self`.
        unsafe { std::slice::from_raw_parts(self.ptr.cast::<u8>(), self.len) }
    }

    /// Unmap the client view and queue destruction of the shm pool/buffer.
    ///
    /// The compositor must have finished writing (a `ready` event). After the
    /// server processes the destroy requests, the underlying memfd can be
    /// sealed and handed directly to `FrameRegistry`.
    pub(crate) fn detach_for_sealing(&mut self) {
        if self.mapped {
            // SAFETY: `ptr` and `len` came from `mmap` in `new`.
            unsafe {
                let _ = munmap(self.ptr, self.len);
            }
            self.mapped = false;
        }
        if !self.proxies_destroyed {
            self.buffer.destroy();
            self.proxies_destroyed = true;
        }
    }

    /// Normalize the compositor mapping in place when the layout is tight.
    ///
    /// Returns `true` when the mapping is now upright, tightly packed BGRA;
    /// `false` when the caller must repack it into owned storage.
    pub(crate) fn normalize_in_place(&mut self, y_invert: bool) -> Result<bool, CaptureError> {
        let row_bytes = usize::try_from(
            u64::from(self.width)
                .checked_mul(4)
                .ok_or_else(|| CaptureError::InvalidBuffer("row size overflows".to_owned()))?,
        )
        .map_err(|_| CaptureError::InvalidBuffer("row size overflows".to_owned()))?;
        if self.stride as usize != row_bytes {
            return Ok(false);
        }
        let height = self.height as usize;
        let expected = row_bytes
            .checked_mul(height)
            .ok_or_else(|| CaptureError::InvalidBuffer("buffer size overflows".to_owned()))?;
        if self.len != expected {
            return Err(CaptureError::InvalidBuffer(
                "mapping size does not match stride * height".to_owned(),
            ));
        }
        // SAFETY: the mapping covers `len` writable bytes owned by this buffer.
        let data = unsafe { std::slice::from_raw_parts_mut(self.ptr.cast::<u8>(), self.len) };
        if y_invert {
            for index in 0..height / 2 {
                let top_start = index * row_bytes;
                let bottom_start = (height - 1 - index) * row_bytes;
                let (top, bottom) = data.split_at_mut(bottom_start);
                top[top_start..top_start + row_bytes].swap_with_slice(&mut bottom[..row_bytes]);
            }
        }
        if self.format == ShmFormat::Xrgb8888 {
            for pixel in data.as_chunks_mut::<4>().0 {
                pixel[3] = 0xff;
            }
        }
        Ok(true)
    }
}

impl Drop for ShmBuffer {
    fn drop(&mut self) {
        if !self.proxies_destroyed {
            self.buffer.destroy();
            if let Some(backend) = self.buffer.backend().upgrade() {
                let _ = backend.flush();
            }
        }
        if self.mapped {
            // SAFETY: `ptr` and `len` came from `mmap` in `new` and are unmapped once.
            unsafe {
                let _ = munmap(self.ptr, self.len);
            }
            self.mapped = false;
        }
    }
}

pub(crate) enum FrameObject {
    Toplevel(hyprland_toplevel_export_frame_v1::HyprlandToplevelExportFrameV1),
    Screencopy(zwlr_screencopy_frame_v1::ZwlrScreencopyFrameV1),
}

impl FrameObject {
    fn id(&self) -> ObjectId {
        match self {
            Self::Toplevel(frame) => frame.id(),
            Self::Screencopy(frame) => frame.id(),
        }
    }

    fn destroy(&self) {
        match self {
            Self::Toplevel(frame) => frame.destroy(),
            Self::Screencopy(frame) => frame.destroy(),
        }
    }
}

/// Per-frame state collected by the event dispatch loop.
pub(crate) struct PendingFrame {
    pub(crate) object: FrameObject,
    pub(crate) buffer: Option<BufferSpec>,
    pub(crate) buffer_done: bool,
    pub(crate) flags: u32,
    pub(crate) ready: bool,
    pub(crate) failed: Option<String>,
    pub(crate) format_error: Option<String>,
}

fn apply_buffer_event(
    buffer: &mut Option<BufferSpec>,
    format_error: &mut Option<String>,
    format: WEnum<wl_shm::Format>,
    width: u32,
    height: u32,
    stride: u32,
) {
    let parsed = match format {
        WEnum::Value(wl_shm::Format::Argb8888) => Some(ShmFormat::Argb8888),
        WEnum::Value(wl_shm::Format::Xrgb8888) => Some(ShmFormat::Xrgb8888),
        WEnum::Value(_) | WEnum::Unknown(_) => None,
    };
    match parsed {
        Some(format) => {
            *format_error = None;
            *buffer = Some(BufferSpec {
                format,
                width,
                height,
                stride,
            });
        }
        None => {
            if buffer.is_none() {
                *format_error = Some(format!("unsupported wl_shm format {format:?}"));
            }
        }
    }
}

fn screencopy_negotiated(
    failed: Option<&str>,
    buffer_done: bool,
    buffer: Option<&BufferSpec>,
) -> bool {
    failed.is_some() || buffer_done || buffer.is_some()
}

impl PendingFrame {
    pub(crate) fn toplevel(
        frame: hyprland_toplevel_export_frame_v1::HyprlandToplevelExportFrameV1,
    ) -> Self {
        Self {
            object: FrameObject::Toplevel(frame),
            buffer: None,
            buffer_done: false,
            flags: 0,
            ready: false,
            failed: None,
            format_error: None,
        }
    }

    pub(crate) fn screencopy(frame: zwlr_screencopy_frame_v1::ZwlrScreencopyFrameV1) -> Self {
        Self {
            object: FrameObject::Screencopy(frame),
            buffer: None,
            buffer_done: false,
            flags: 0,
            ready: false,
            failed: None,
            format_error: None,
        }
    }

    pub(crate) fn id(&self) -> ObjectId {
        self.object.id()
    }

    pub(crate) fn screencopy_negotiated(&self) -> bool {
        screencopy_negotiated(
            self.failed.as_deref(),
            self.buffer_done,
            self.buffer.as_ref(),
        )
    }

    fn set_buffer(&mut self, format: WEnum<wl_shm::Format>, width: u32, height: u32, stride: u32) {
        apply_buffer_event(
            &mut self.buffer,
            &mut self.format_error,
            format,
            width,
            height,
            stride,
        );
    }
}

/// Wayland state shared with dispatch handlers.
pub(crate) struct WaylandState {
    outputs: Outputs,
    pending: Option<PendingFrame>,
}

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for WaylandState {
    fn event(
        state: &mut Self,
        proxy: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _data: &GlobalListContents,
        _connection: &Connection,
        queue: &QueueHandle<Self>,
    ) {
        state.outputs.registry_event(proxy, queue, event);
    }
}

impl Dispatch<wl_output::WlOutput, u32> for WaylandState {
    fn event(
        state: &mut Self,
        _proxy: &wl_output::WlOutput,
        event: wl_output::Event,
        data: &u32,
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        state.outputs.output_event(*data, event);
    }
}

impl Dispatch<wl_callback::WlCallback, SyncDone> for WaylandState {
    fn event(
        _: &mut Self,
        _: &wl_callback::WlCallback,
        event: wl_callback::Event,
        done: &SyncDone,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        wayland::sync_done(event, done);
    }
}

impl Dispatch<hyprland_toplevel_export_frame_v1::HyprlandToplevelExportFrameV1, ()>
    for WaylandState
{
    fn event(
        state: &mut Self,
        proxy: &hyprland_toplevel_export_frame_v1::HyprlandToplevelExportFrameV1,
        event: hyprland_toplevel_export_frame_v1::Event,
        _data: &(),
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        use hyprland_toplevel_export_frame_v1::Event;
        let Some(pending) = state.pending.as_mut() else {
            return;
        };
        if pending.id() != proxy.id() {
            return;
        }
        match event {
            Event::Buffer {
                format,
                width,
                height,
                stride,
            } => pending.set_buffer(format, width, height, stride),
            Event::BufferDone => pending.buffer_done = true,
            Event::Flags { flags } => {
                pending.flags = match flags {
                    WEnum::Value(flags) => flags.bits(),
                    WEnum::Unknown(raw) => raw,
                };
            }
            Event::Ready { .. } => pending.ready = true,
            Event::Failed => pending.failed = Some("toplevel frame copy failed".to_owned()),
            Event::Damage { .. } | Event::LinuxDmabuf { .. } => {}
        }
    }
}

impl Dispatch<zwlr_screencopy_frame_v1::ZwlrScreencopyFrameV1, ()> for WaylandState {
    fn event(
        state: &mut Self,
        proxy: &zwlr_screencopy_frame_v1::ZwlrScreencopyFrameV1,
        event: zwlr_screencopy_frame_v1::Event,
        _data: &(),
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        use zwlr_screencopy_frame_v1::Event;
        let Some(pending) = state.pending.as_mut() else {
            return;
        };
        if pending.id() != proxy.id() {
            return;
        }
        match event {
            Event::Buffer {
                format,
                width,
                height,
                stride,
            } => pending.set_buffer(format, width, height, stride),
            Event::BufferDone => pending.buffer_done = true,
            Event::Flags { flags } => {
                pending.flags = match flags {
                    WEnum::Value(flags) => flags.bits(),
                    WEnum::Unknown(raw) => raw,
                };
            }
            Event::Ready { .. } => pending.ready = true,
            Event::Failed => pending.failed = Some("screencopy frame copy failed".to_owned()),
            Event::Damage { .. } | Event::LinuxDmabuf { .. } => {}
            _ => {}
        }
    }
}

wayland_client::delegate_noop!(WaylandState: ignore wl_shm::WlShm);
wayland_client::delegate_noop!(WaylandState: ignore wl_shm_pool::WlShmPool);
wayland_client::delegate_noop!(WaylandState: ignore wl_buffer::WlBuffer);
wayland_client::delegate_noop!(
    WaylandState: ignore
    hyprland_toplevel_export_manager_v1::HyprlandToplevelExportManagerV1
);
wayland_client::delegate_noop!(
    WaylandState: ignore
    zwlr_screencopy_manager_v1::ZwlrScreencopyManagerV1
);

/// Owned Wayland connection, event queue and capture managers.
pub(crate) struct WaylandSession {
    connection: Connection,
    queue: EventQueue<WaylandState>,
    qh: QueueHandle<WaylandState>,
    state: WaylandState,
    shm: wl_shm::WlShm,
    toplevel_manager: Option<hyprland_toplevel_export_manager_v1::HyprlandToplevelExportManagerV1>,
    screencopy_manager: Option<zwlr_screencopy_manager_v1::ZwlrScreencopyManagerV1>,
}

impl WaylandSession {
    pub(crate) fn connect() -> Result<Self, CaptureError> {
        let connection = Connection::connect_to_env()
            .map_err(|error| CaptureError::Wayland(format!("connect: {error}")))?;
        let (globals, mut queue) = registry_queue_init::<WaylandState>(&connection)
            .map_err(|error| CaptureError::Wayland(format!("registry: {error}")))?;
        let qh = queue.handle();
        let mut state = WaylandState {
            outputs: Outputs::default(),
            pending: None,
        };

        let shm = globals
            .bind::<wl_shm::WlShm, _, _>(&qh, 1..=1, ())
            .map_err(|error| CaptureError::Wayland(format!("wl_shm unavailable: {error:?}")))?;
        let toplevel_manager = globals
            .bind::<hyprland_toplevel_export_manager_v1::HyprlandToplevelExportManagerV1, _, _>(
                &qh,
                1..=2,
                (),
            )
            .ok();
        let screencopy_manager = globals
            .bind::<zwlr_screencopy_manager_v1::ZwlrScreencopyManagerV1, _, _>(&qh, 1..=2, ())
            .ok();

        state.outputs.bind_initial(&globals, &qh);
        connection
            .flush()
            .map_err(|error| CaptureError::Wayland(format!("flush: {error}")))?;
        queue
            .roundtrip(&mut state)
            .map_err(|error| CaptureError::Wayland(format!("output roundtrip: {error}")))?;

        Ok(Self {
            connection,
            queue,
            qh,
            state,
            shm,
            toplevel_manager,
            screencopy_manager,
        })
    }

    pub(crate) fn qh(&self) -> QueueHandle<WaylandState> {
        self.qh.clone()
    }

    pub(crate) fn shm(&self) -> wl_shm::WlShm {
        self.shm.clone()
    }

    pub(crate) fn toplevel_manager(
        &self,
    ) -> Option<hyprland_toplevel_export_manager_v1::HyprlandToplevelExportManagerV1> {
        self.toplevel_manager.clone()
    }

    pub(crate) fn screencopy_manager(
        &self,
    ) -> Option<zwlr_screencopy_manager_v1::ZwlrScreencopyManagerV1> {
        self.screencopy_manager.clone()
    }

    fn output_for(
        &mut self,
        name: &str,
        deadline: Instant,
    ) -> Result<wl_output::WlOutput, CaptureError> {
        wayland::dispatch_ready(&mut self.queue, &mut self.state).map_err(CaptureError::Wayland)?;
        if self.state.outputs.get(name).is_none() {
            // Hyprland IPC can see the output before the Wayland name arrives.
            let deadline = deadline.min(Instant::now() + Duration::from_millis(100));
            wayland::dispatch_until(&mut self.queue, &mut self.state, deadline, |state| {
                state.outputs.get(name).is_some()
            })
            .map_err(CaptureError::Wayland)?;
        }
        self.state
            .outputs
            .get(name)
            .cloned()
            .ok_or_else(|| CaptureError::UnknownMonitor(name.to_owned()))
    }

    pub(crate) fn flush(&self) -> Result<(), CaptureError> {
        self.connection
            .flush()
            .map_err(|error| CaptureError::Wayland(format!("flush: {error}")))
    }

    fn sync(&mut self, deadline: Instant) -> Result<(), CaptureError> {
        let completed = wayland::sync(&self.connection, &mut self.queue, &mut self.state, deadline)
            .map_err(CaptureError::Wayland)?;
        if completed {
            Ok(())
        } else {
            Err(CaptureError::Timeout {
                operation: "shm buffer release",
            })
        }
    }

    pub(crate) fn set_pending(&mut self, pending: PendingFrame) {
        if let Some(old) = self.state.pending.take() {
            old.object.destroy();
        }
        self.state.pending = Some(pending);
    }

    pub(crate) fn pending(&self) -> Option<&PendingFrame> {
        self.state.pending.as_ref()
    }

    pub(crate) fn finish_pending(&mut self) {
        if let Some(pending) = self.state.pending.take() {
            pending.object.destroy();
            let _ = self.flush();
        }
    }

    pub(crate) fn finish_pending_on_copy_error(&mut self, completed: &Result<bool, CaptureError>) {
        if !matches!(completed, Ok(true)) {
            self.finish_pending();
        }
    }

    /// Dispatch events until `predicate` holds or `deadline` expires.
    ///
    /// Returns `Ok(true)` when satisfied, `Ok(false)` on deadline expiry.
    pub(crate) fn wait_pending<F>(
        &mut self,
        deadline: Instant,
        mut predicate: F,
    ) -> Result<bool, CaptureError>
    where
        F: FnMut(Option<&PendingFrame>) -> bool,
    {
        wayland::dispatch_until(&mut self.queue, &mut self.state, deadline, |state| {
            predicate(state.pending.as_ref())
        })
        .map_err(CaptureError::Wayland)
    }
}

/// Native Wayland capture backend.
pub struct WaylandCapture {
    context: HyprlandContext,
    registry: FrameRegistry,
    latest_lease: Option<FrameLease>,
    session: WaylandSession,
    events: Option<EventStream>,
    tracker: Option<TargetTracker>,
    last_timings: CaptureTimings,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct CaptureTimings {
    pub ipc: Duration,
    pub screencopy: Duration,
    pub copy_seal: Duration,
}

impl WaylandCapture {
    /// Connect to the compositor named by `WAYLAND_DISPLAY`.
    pub fn connect(context: HyprlandContext) -> Result<Self, CaptureError> {
        let session = WaylandSession::connect()?;
        let events = context.subscribe().ok();
        Ok(Self {
            context,
            registry: FrameRegistry::new(),
            latest_lease: None,
            session,
            events,
            tracker: None,
            last_timings: CaptureTimings::default(),
        })
    }

    pub fn last_timings(&self) -> CaptureTimings {
        self.last_timings
    }

    /// Take the lease for the most recently published frame.
    pub fn take_frame(&mut self, seq: u64) -> Option<FrameLease> {
        if self
            .latest_lease
            .as_ref()
            .is_some_and(|lease| lease.seq() == seq)
        {
            self.latest_lease.take()
        } else {
            None
        }
    }

    /// Release a lease previously handed out by [`Self::take_frame`].
    pub fn release_frame(&mut self, lease: FrameLease) -> Result<(), FrameError> {
        let seq = lease.seq();
        let id = lease.lease();
        self.registry.release(seq, id)
    }

    /// Release a capture registry slot after its sealed descriptor was adopted
    /// by the daemon frame registry.
    pub fn release_sealed(&mut self, seq: u64, lease: LeaseId) -> Result<(), FrameError> {
        self.registry.release(seq, lease)
    }

    /// Read-only access to the frame registry.
    pub fn registry(&self) -> &FrameRegistry {
        &self.registry
    }

    /// Context handle used by this backend.
    pub fn context(&self) -> &HyprlandContext {
        &self.context
    }

    fn drain_events(&mut self) -> Result<bool, CaptureError> {
        let Some(stream) = self.events.as_mut() else {
            return Ok(false);
        };
        let events = match stream.read_available() {
            Ok(events) => events,
            Err(_) => {
                self.events = None;
                return Ok(false);
            }
        };
        if events.is_empty() {
            return Ok(false);
        }
        if let Some(tracker) = self.tracker.as_mut() {
            let mut became_invalid = false;
            for event in &events {
                if tracker.observe(event) {
                    became_invalid = true;
                }
            }
            if became_invalid
                && tracker.target().kind == TargetKind::Window
                && tracker.reason() == Some("window closed")
            {
                let address = tracker.target().address.clone().unwrap_or_default();
                self.tracker = None;
                return Err(CaptureError::WindowClosed { address });
            }
        }
        Ok(events
            .iter()
            .any(|event| matches!(event, crate::context::HyprlandEvent::ActiveWindowV2 { .. })))
    }

    fn resolve(
        &mut self,
        target: &Target,
    ) -> Result<
        (
            crate::context::ResolvedTarget,
            Option<crate::context::ActiveWindowInfo>,
        ),
        CaptureError,
    > {
        if let Some(tracker) = &self.tracker
            && !tracker.is_valid()
        {
            self.tracker = None;
        }
        let state = self.context.query_state()?;
        let resolved = state.resolve_target(target)?;
        self.tracker = Some(resolved.tracker());
        Ok((resolved, state.active_window))
    }

    fn publish(
        &mut self,
        request: &CaptureRequest,
        deadline: Instant,
        resolved: &crate::context::ResolvedTarget,
        captured: CapturedFrame,
        active_window: Option<crate::context::ActiveWindowInfo>,
    ) -> Result<Observation, CaptureError> {
        let captured_at = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_secs_f64())
            .unwrap_or(0.0);
        let CapturedFrame {
            mut holder,
            y_invert,
        } = captured;
        let observation = {
            let (width, height) = fit_dimensions(holder.width, holder.height, request.max_width)?;
            if let Some(old) = self.latest_lease.take() {
                let _ = self.registry.release(old.seq(), old.lease());
            }
            let seq = self.registry.next_seq();
            let mut target = request.target.clone();
            target.observation_seq = seq;
            let lease = if (width, height) == (holder.width, holder.height)
                && holder.normalize_in_place(y_invert)?
            {
                holder.detach_for_sealing();
                self.session.flush()?;
                let publish_shm = |registry: &mut FrameRegistry| {
                    registry.publish_owned_fd(
                        Arc::clone(&holder.fd),
                        holder.len,
                        target.clone(),
                        width,
                        height,
                        width * 4,
                        captured_at,
                    )
                };
                let mut sealed = publish_shm(&mut self.registry);
                if matches!(&sealed, Err(FrameError::Sealing(error))
                        if error.raw_os_error() == Some(rustix::io::Errno::BUSY.raw_os_error()))
                {
                    match self.session.sync(deadline) {
                        Ok(()) => sealed = publish_shm(&mut self.registry),
                        // The pixels are ready, even if the compositor has not unmapped shm.
                        Err(CaptureError::Timeout { .. }) => {}
                        Err(error) => return Err(error),
                    }
                }
                match sealed {
                    Ok(lease) => lease,
                    Err(FrameError::Sealing(_)) => {
                        // The compositor may still hold a writable mapping of
                        // the shm memfd. Fall back to a sealed copy.
                        with_read_only_mapping(&holder.fd, holder.len, |slice| {
                            self.registry.publish_from_fd(
                                holder.fd.as_fd(),
                                slice,
                                target.clone(),
                                width,
                                height,
                                width * 4,
                                captured_at,
                            )
                        })??
                    }
                    Err(error) => return Err(CaptureError::Frame(error)),
                }
            } else {
                let pixels = if (width, height) == (holder.width, holder.height) {
                    normalize_bgra(
                        holder.bytes(),
                        width,
                        height,
                        holder.stride,
                        holder.format,
                        y_invert,
                    )?
                } else {
                    crate::image::sample_bgra(
                        holder.bytes(),
                        [holder.width as usize, holder.height as usize],
                        holder.stride as usize,
                        [width as usize, height as usize],
                        y_invert,
                        holder.format == ShmFormat::Xrgb8888,
                    )
                };
                self.registry.publish_slice(
                    &pixels,
                    target.clone(),
                    width,
                    height,
                    width * 4,
                    captured_at,
                )?
            };
            let seq = lease.seq();
            self.latest_lease = Some(lease);
            Observation {
                active_window,
                seq,
                target,
                captured_at,
                logical_geometry: resolved.logical,
                pixel_geometry: PixelGeometry { width, height },
                transform: resolved.transform,
                cursor_present: false,
                overlays_present: resolved.overlays_present,
            }
        };
        Ok(observation)
    }
}

impl CaptureBackend for WaylandCapture {
    fn capture(&mut self, request: CaptureRequest) -> Result<Observation, CaptureError> {
        request
            .target
            .validate()
            .map_err(|error| CaptureError::InvalidRequest(error.to_string()))?;
        if request.max_width == Some(0) {
            return Err(CaptureError::InvalidRequest(
                "max_width must be positive".to_owned(),
            ));
        }
        let plan = plan_fresh_capture(
            Instant::now(),
            request.fresh_after_seq,
            self.registry.latest_seq(),
            request.deadline,
        )?;

        let started = Instant::now();
        let deadline = request
            .deadline
            .unwrap_or(started + DEFAULT_CAPTURE_DEADLINE);
        self.drain_events()?;
        let (resolved, active_window) = self.resolve(&request.target)?;
        let resolved_at = Instant::now();

        let captured = match request.target.kind {
            TargetKind::Window => {
                let address =
                    request.target.address.as_deref().ok_or_else(|| {
                        CaptureError::InvalidRequest("missing address".to_owned())
                    })?;
                let handle = window_handle(address)?;
                run_fresh_fallback(
                    &plan,
                    request.deadline,
                    deadline,
                    |ignore_damage, attempt_deadline| {
                        toplevel::capture(
                            &mut self.session,
                            handle,
                            ignore_damage,
                            attempt_deadline,
                        )
                    },
                )?
            }
            TargetKind::Monitor => {
                let output = self.session.output_for(&resolved.monitor, deadline)?;
                run_fresh_fallback(
                    &plan,
                    request.deadline,
                    deadline,
                    |immediate, attempt_deadline| {
                        screencopy::capture(&mut self.session, &output, immediate, attempt_deadline)
                    },
                )?
            }
        };

        let copied_at = Instant::now();
        let focus_changed = self.drain_events()?;
        if focus_changed
            || self
                .tracker
                .as_ref()
                .is_some_and(|tracker| !tracker.is_valid())
        {
            let (current, current_active) = self.resolve(&request.target)?;
            if current != resolved || !same_focus(active_window.as_ref(), current_active.as_ref()) {
                return Err(CaptureError::GeometryChangedDuringCapture);
            }
        }
        let observation = self.publish(&request, deadline, &resolved, captured, active_window)?;
        self.last_timings = CaptureTimings {
            ipc: resolved_at - started,
            screencopy: copied_at - resolved_at,
            copy_seal: copied_at.elapsed(),
        };
        Ok(observation)
    }
}

fn same_focus(
    before: Option<&crate::context::ActiveWindowInfo>,
    after: Option<&crate::context::ActiveWindowInfo>,
) -> bool {
    before.map(|window| (&window.address, &window.class))
        == after.map(|window| (&window.address, &window.class))
}

/// Execute a fresh capture: try damage-driven copy first when planned, then
/// retry immediately before the caller's deadline if the damage wait times out.
fn run_fresh_fallback<T, F>(
    plan: &FreshPlan,
    request_deadline: Option<Instant>,
    immediate_deadline: Instant,
    mut capture: F,
) -> Result<T, CaptureError>
where
    F: FnMut(bool, Instant) -> Result<T, CaptureError>,
{
    if let Some(wait) = plan.wait_for_damage {
        let now = Instant::now();
        let attempt_deadline = match request_deadline {
            Some(deadline) => {
                let cutoff = deadline.checked_sub(FRESH_FALLBACK_RESERVE).unwrap_or(now);
                (now + wait).min(cutoff)
            }
            None => now + wait,
        };
        if attempt_deadline > now {
            match capture(false, attempt_deadline) {
                Ok(value) => return Ok(value),
                Err(error @ CaptureError::Timeout { .. }) => {
                    if !plan.fallback_to_immediate {
                        return Err(error);
                    }
                }
                Err(error) => return Err(error),
            }
        }
    }
    if request_deadline.is_some_and(|deadline| deadline <= Instant::now()) {
        return Err(CaptureError::Timeout {
            operation: "capture deadline exhausted",
        });
    }
    capture(true, immediate_deadline)
}

/// Parse the low 32 bits of a Hyprland window address into the protocol handle.
pub fn window_handle(address: &str) -> Result<u32, CaptureError> {
    let trimmed = address
        .trim()
        .strip_prefix("0x")
        .or_else(|| address.trim().strip_prefix("0X"))
        .unwrap_or(address.trim());
    let value = u64::from_str_radix(trimmed, 16)
        .map_err(|_| CaptureError::InvalidRequest(format!("invalid window address {address:?}")))?;
    Ok((value & 0xffff_ffff) as u32)
}

/// Typed capture failures. Errors are never reported as a stale success.
#[derive(Debug)]
pub enum CaptureError {
    Unsupported(String),
    Context(ContextError),
    StaleTarget(String),
    GeometryChangedDuringCapture,
    WindowClosed { address: String },
    UnknownMonitor(String),
    InvalidRequest(String),
    InvalidFreshness { requested: u64, latest: u64 },
    InvalidBuffer(String),
    UnsupportedFormat(String),
    Timeout { operation: &'static str },
    CaptureFailed { reason: String },
    Wayland(String),
    Frame(FrameError),
    Io(io::Error),
}

impl CaptureError {
    /// Stable error code for JSON diagnostics and the test script.
    pub fn code(&self) -> &'static str {
        match self {
            Self::Unsupported(_) => "unsupported",
            Self::Context(_) => "context",
            Self::StaleTarget(_) | Self::GeometryChangedDuringCapture => "target_stale",
            Self::WindowClosed { .. } => "window_closed",
            Self::UnknownMonitor(_) => "unknown_monitor",
            Self::InvalidRequest(_) => "invalid_request",
            Self::InvalidFreshness { .. } => "invalid_freshness",
            Self::InvalidBuffer(_) => "invalid_buffer",
            Self::UnsupportedFormat(_) => "unsupported_format",
            Self::Timeout { .. } => "timeout",
            Self::CaptureFailed { .. } => "capture_failed",
            Self::Wayland(_) => "wayland",
            Self::Frame(_) => "frame",
            Self::Io(_) => "io",
        }
    }
}

impl fmt::Display for CaptureError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unsupported(reason) => write!(formatter, "unsupported: {reason}"),
            Self::Context(error) => write!(formatter, "context error: {error}"),
            Self::StaleTarget(reason) => write!(formatter, "stale target: {reason}"),
            Self::GeometryChangedDuringCapture => {
                write!(
                    formatter,
                    "target geometry or overlays changed during capture"
                )
            }
            Self::WindowClosed { address } => write!(formatter, "window {address} is closed"),
            Self::UnknownMonitor(name) => write!(formatter, "unknown monitor {name}"),
            Self::InvalidRequest(reason) => write!(formatter, "invalid capture request: {reason}"),
            Self::InvalidFreshness { requested, latest } => write!(
                formatter,
                "fresh_after_seq {requested} is newer than the latest published frame {latest}"
            ),
            Self::InvalidBuffer(reason) => write!(formatter, "invalid shm buffer: {reason}"),
            Self::UnsupportedFormat(reason) => {
                write!(formatter, "unsupported buffer format: {reason}")
            }
            Self::Timeout { operation } => {
                write!(formatter, "capture timed out during {operation}")
            }
            Self::CaptureFailed { reason } => write!(formatter, "capture failed: {reason}"),
            Self::Wayland(message) => write!(formatter, "Wayland error: {message}"),
            Self::Frame(error) => write!(formatter, "frame publication failed: {error}"),
            Self::Io(error) => write!(formatter, "capture io error: {error}"),
        }
    }
}

impl std::error::Error for CaptureError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Context(error) => Some(error),
            Self::Frame(error) => Some(error),
            Self::Io(error) => Some(error),
            _ => None,
        }
    }
}

impl From<ContextError> for CaptureError {
    fn from(error: ContextError) -> Self {
        match error {
            ContextError::UnknownWindow { address } => Self::WindowClosed { address },
            ContextError::UnknownMonitor { name } => Self::UnknownMonitor(name),
            ContextError::DisabledMonitor { name } => {
                Self::StaleTarget(format!("monitor {name} is disabled"))
            }
            ContextError::StaleTarget(reason) => Self::StaleTarget(reason),
            other => Self::Context(other),
        }
    }
}

impl From<FrameError> for CaptureError {
    fn from(error: FrameError) -> Self {
        Self::Frame(error)
    }
}

impl From<io::Error> for CaptureError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

/// Construct a [`BgraFrame`] ready for the sealed registry.
pub fn build_bgra_frame(
    pixels: Vec<u8>,
    target: Target,
    width: u32,
    height: u32,
    timestamp: f64,
) -> BgraFrame {
    BgraFrame {
        data: pixels,
        target,
        width,
        height,
        stride: width * 4,
        timestamp,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn focus_switch_invalidates_capture_even_when_monitor_geometry_is_unchanged() {
        use crate::context::ActiveWindowInfo;

        let before = ActiveWindowInfo {
            address: "0x1".into(),
            class: "firefox".into(),
            title: "Loading".into(),
            workspace_id: 2,
            workspace_name: "2".into(),
        };
        let mut after = before.clone();
        after.title = "Loaded".into();
        assert!(same_focus(Some(&before), Some(&after)));
        after.address = "0x2".into();
        assert!(!same_focus(Some(&before), Some(&after)));
        assert!(!same_focus(Some(&before), None));
    }

    #[test]
    fn fresh_fallback_runs_immediate_after_damage_timeout() {
        let now = Instant::now();
        let deadline = now + Duration::from_millis(300);
        let plan = FreshPlan {
            wait_for_damage: Some(Duration::from_millis(285)),
            fallback_to_immediate: true,
        };
        let mut calls = Vec::new();
        let value = run_fresh_fallback(&plan, Some(deadline), deadline, |immediate, at| {
            calls.push((immediate, at));
            if immediate {
                Ok(7_u32)
            } else {
                Err(CaptureError::Timeout {
                    operation: "damage wait",
                })
            }
        })
        .expect("fallback succeeds");
        assert_eq!(value, 7);
        assert_eq!(calls.len(), 2);
        assert!(!calls[0].0);
        assert!(calls[1].0);
        assert!(calls[0].1 <= deadline);
        assert_eq!(calls[1].1, deadline);
    }

    #[test]
    fn fresh_fallback_does_not_swallow_other_errors() {
        let deadline = Instant::now() + Duration::from_millis(300);
        let plan = FreshPlan {
            wait_for_damage: Some(Duration::from_millis(285)),
            fallback_to_immediate: true,
        };
        let mut calls = 0;
        let error = run_fresh_fallback::<u32, _>(&plan, Some(deadline), deadline, |_, _| {
            calls += 1;
            Err(CaptureError::WindowClosed {
                address: "0xabc".to_owned(),
            })
        })
        .expect_err("window close must not fall back");
        assert_eq!(calls, 1);
        assert_eq!(error.code(), "window_closed");
    }

    #[test]
    fn fresh_fallback_respects_disabled_fallback_and_immediate_plans() {
        let deadline = Instant::now() + Duration::from_millis(300);
        let no_fallback = FreshPlan {
            wait_for_damage: Some(Duration::from_millis(285)),
            fallback_to_immediate: false,
        };
        let mut calls = 0;
        let error =
            run_fresh_fallback::<u32, _>(&no_fallback, Some(deadline), deadline, |immediate, _| {
                calls += 1;
                assert!(!immediate);
                Err(CaptureError::Timeout {
                    operation: "damage wait",
                })
            })
            .expect_err("timeout without fallback must surface");
        assert_eq!(calls, 1);
        assert_eq!(error.code(), "timeout");

        let immediate = FreshPlan {
            wait_for_damage: None,
            fallback_to_immediate: false,
        };
        let mut calls = Vec::new();
        let value = run_fresh_fallback(&immediate, Some(deadline), deadline, |flag, _| {
            calls.push(flag);
            Ok(9_u32)
        })
        .expect("immediate capture");
        assert_eq!(value, 9);
        assert_eq!(calls, vec![true]);
    }

    #[test]
    fn validate_buffer_spec_uses_checked_64bit_stride_math() {
        let huge = BufferSpec {
            format: ShmFormat::Xrgb8888,
            width: 0x4000_0000,
            height: 1,
            stride: 4,
        };
        assert!(matches!(
            validate_buffer_spec(&huge),
            Err(CaptureError::InvalidBuffer(_))
        ));
        let ok = BufferSpec {
            format: ShmFormat::Xrgb8888,
            width: 1920,
            height: 1080,
            stride: 1920 * 4,
        };
        assert!(validate_buffer_spec(&ok).is_ok());
    }

    #[test]
    fn multi_format_buffer_negotiation_prefers_supported_format() {
        let mut buffer = None;
        let mut format_error = None;

        // Unsupported 10-bit format arrives first; negotiation must keep waiting.
        apply_buffer_event(
            &mut buffer,
            &mut format_error,
            WEnum::Value(wl_shm::Format::Xbgr2101010),
            1920,
            1080,
            1920 * 4,
        );
        assert!(buffer.is_none());
        assert!(format_error.is_some());
        assert!(!screencopy_negotiated(None, false, buffer.as_ref()));

        // Supported Xrgb8888 arrives next; clears format_error and completes negotiation.
        apply_buffer_event(
            &mut buffer,
            &mut format_error,
            WEnum::Value(wl_shm::Format::Xrgb8888),
            1920,
            1080,
            1920 * 4,
        );
        assert_eq!(buffer.map(|spec| spec.format), Some(ShmFormat::Xrgb8888));
        assert!(format_error.is_none());
        assert!(screencopy_negotiated(None, false, buffer.as_ref()));

        // Trailing unsupported format must not overwrite or set format_error.
        apply_buffer_event(
            &mut buffer,
            &mut format_error,
            WEnum::Value(wl_shm::Format::Xbgr2101010),
            1920,
            1080,
            1920 * 4,
        );
        assert_eq!(buffer.map(|spec| spec.format), Some(ShmFormat::Xrgb8888));
        assert!(format_error.is_none());

        // When only unsupported formats arrive, buffer_done finishes wait with format_error.
        let mut only_bad_buffer = None;
        let mut only_bad_err = None;
        apply_buffer_event(
            &mut only_bad_buffer,
            &mut only_bad_err,
            WEnum::Value(wl_shm::Format::Xbgr2101010),
            1920,
            1080,
            1920 * 4,
        );
        assert!(!screencopy_negotiated(
            None,
            false,
            only_bad_buffer.as_ref()
        ));
        assert!(screencopy_negotiated(None, true, only_bad_buffer.as_ref()));
        assert!(only_bad_err.is_some());
    }
}
