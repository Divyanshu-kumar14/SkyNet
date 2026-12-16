//! Focused-window capture through `hyprland_toplevel_export_manager_v1`.
//!
//! The implementation lives in this crate and uses generated bindings from the
//! vendored `proto/xml/hyprland-toplevel-export-v1.xml`. Cursor compositing is
//! disabled (`overlay_cursor = 0`). Freshness requests use
//! `copy(..., ignore_damage = 0)`, which waits for damage; the caller retries
//! with `ignore_damage = 1` before its deadline when the screen is unchanged.

use std::time::Instant;

use wayland_client::QueueHandle;

use super::{
    BufferSpec, CaptureError, CapturedFrame, PendingFrame, ShmBuffer, WaylandSession, WaylandState,
};
use crate::wayland::protocols::hyprland_toplevel_export::hyprland_toplevel_export_frame_v1::HyprlandToplevelExportFrameV1;

pub(crate) fn capture(
    session: &mut WaylandSession,
    handle: u32,
    ignore_damage: bool,
    deadline: Instant,
) -> Result<CapturedFrame, CaptureError> {
    let manager = session.toplevel_manager().ok_or_else(|| {
        CaptureError::Unsupported(
            "compositor does not advertise hyprland_toplevel_export_manager_v1".to_owned(),
        )
    })?;
    let qh = session.qh();
    let frame = manager.capture_toplevel(0, handle, &qh, ());
    let request_frame = frame.clone();
    session.set_pending(PendingFrame::toplevel(frame));
    let result = run(session, &request_frame, &qh, ignore_damage, deadline);
    if let Some(pending) = session.take_pending() {
        pending.object.destroy();
    }
    let _ = session.flush();
    result
}

fn run(
    session: &mut WaylandSession,
    frame: &HyprlandToplevelExportFrameV1,
    qh: &QueueHandle<WaylandState>,
    ignore_damage: bool,
    deadline: Instant,
) -> Result<CapturedFrame, CaptureError> {
    session.flush()?;
    let negotiated = session.wait_pending(deadline, |pending| match pending {
        None => true,
        Some(pending) => {
            pending.failed.is_some()
                || pending.format_error.is_some()
                || (pending.buffer.is_some() && pending.buffer_done)
        }
    })?;
    if !negotiated {
        session.cancel_pending_object();
        let _ = session.flush();
        return Err(CaptureError::Timeout {
            operation: "toplevel buffer negotiation",
        });
    }

    let (spec, failed, format_error) = match session.pending() {
        Some(pending) => (
            pending.buffer,
            pending.failed.clone(),
            pending.format_error.clone(),
        ),
        None => {
            return Err(CaptureError::CaptureFailed {
                reason: "toplevel frame state disappeared".to_owned(),
            });
        }
    };
    if let Some(reason) = failed {
        return Err(CaptureError::CaptureFailed { reason });
    }
    if let Some(reason) = format_error {
        return Err(CaptureError::UnsupportedFormat(reason));
    }
    let spec: BufferSpec = spec.ok_or_else(|| {
        CaptureError::InvalidBuffer("toplevel frame advertised no wl_shm buffer".to_owned())
    })?;

    let shm = session.shm();
    let holder = ShmBuffer::new(&shm, qh, &spec)?;
    frame.copy(holder.buffer(), i32::from(ignore_damage));
    session.flush()?;

    let completed = session.wait_pending(deadline, |pending| match pending {
        None => true,
        Some(pending) => pending.ready || pending.failed.is_some(),
    })?;
    if !completed {
        // Cancel the copy before the shm buffer is destroyed and unmapped.
        session.cancel_pending_object();
        let _ = session.flush();
        return Err(CaptureError::Timeout {
            operation: "toplevel copy",
        });
    }

    let (ready, failed, flags) = match session.pending() {
        Some(pending) => (pending.ready, pending.failed.clone(), pending.flags),
        None => {
            return Err(CaptureError::CaptureFailed {
                reason: "toplevel frame state disappeared".to_owned(),
            });
        }
    };
    if let Some(reason) = failed {
        return Err(CaptureError::CaptureFailed { reason });
    }
    if !ready {
        return Err(CaptureError::CaptureFailed {
            reason: "toplevel frame ended without a ready event".to_owned(),
        });
    }
    let y_invert = flags & 1 != 0;
    let captured = CapturedFrame::from_shm(holder, y_invert)?;
    if let Some(pending) = session.take_pending() {
        pending.object.destroy();
    }
    let _ = session.flush();
    Ok(captured)
}
