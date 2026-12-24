//! Monitor capture fallback through `zwlr_screencopy_manager_v1`.
//!
//! Uses the generated bindings from `wayland-protocols-wlr` (wlr-protocols).
//! Cursor compositing is disabled. Version 2 supports damage waits, with
//! immediate copy for older compositors and the deadline fallback.

use std::time::Instant;

use wayland_client::protocol::wl_output;
use wayland_client::{Proxy, QueueHandle};

use super::{CaptureError, CapturedFrame, PendingFrame, ShmBuffer, WaylandSession, WaylandState};
use wayland_protocols_wlr::screencopy::v1::client::zwlr_screencopy_frame_v1::ZwlrScreencopyFrameV1;

pub(crate) fn capture(
    session: &mut WaylandSession,
    output: &wl_output::WlOutput,
    immediate: bool,
    deadline: Instant,
) -> Result<CapturedFrame, CaptureError> {
    let manager = session.screencopy_manager().ok_or_else(|| {
        CaptureError::Unsupported(
            "compositor does not advertise zwlr_screencopy_manager_v1".to_owned(),
        )
    })?;
    let qh = session.qh();
    let frame = manager.capture_output(0, output, &qh, ());
    let request_frame = frame.clone();
    session.set_pending(PendingFrame::screencopy(frame));
    let result = run(session, &request_frame, &qh, immediate, deadline);
    if let Some(pending) = session.take_pending() {
        pending.object.destroy();
    }
    let _ = session.flush();
    result
}

fn run(
    session: &mut WaylandSession,
    frame: &ZwlrScreencopyFrameV1,
    qh: &QueueHandle<WaylandState>,
    immediate: bool,
    deadline: Instant,
) -> Result<CapturedFrame, CaptureError> {
    session.flush()?;
    let negotiated = session.wait_pending(deadline, |pending| match pending {
        None => true,
        Some(pending) => pending.screencopy_negotiated(),
    })?;
    if !negotiated {
        session.cancel_pending_object();
        let _ = session.flush();
        return Err(CaptureError::Timeout {
            operation: "screencopy buffer negotiation",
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
                reason: "screencopy frame state disappeared".to_owned(),
            });
        }
    };
    if let Some(reason) = failed {
        return Err(CaptureError::CaptureFailed { reason });
    }
    if let Some(reason) = format_error {
        return Err(CaptureError::UnsupportedFormat(reason));
    }
    let spec = spec.ok_or_else(|| {
        CaptureError::InvalidBuffer("screencopy frame advertised no wl_shm buffer".to_owned())
    })?;

    let shm = session.shm();
    let holder = ShmBuffer::new(&shm, qh, &spec)?;
    if !immediate && frame.version() >= 2 {
        frame.copy_with_damage(holder.buffer());
    } else {
        frame.copy(holder.buffer());
    }
    session.flush()?;

    let completed = session.wait_pending(deadline, |pending| match pending {
        None => true,
        Some(pending) => pending.ready || pending.failed.is_some(),
    })?;
    if !completed {
        session.cancel_pending_object();
        let _ = session.flush();
        return Err(CaptureError::Timeout {
            operation: "screencopy copy",
        });
    }

    let (ready, failed, flags) = match session.pending() {
        Some(pending) => (pending.ready, pending.failed.clone(), pending.flags),
        None => {
            return Err(CaptureError::CaptureFailed {
                reason: "screencopy frame state disappeared".to_owned(),
            });
        }
    };
    if let Some(reason) = failed {
        return Err(CaptureError::CaptureFailed { reason });
    }
    if !ready {
        return Err(CaptureError::CaptureFailed {
            reason: "screencopy frame ended without a ready event".to_owned(),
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
