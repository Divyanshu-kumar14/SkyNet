//! Native virtual-pointer coordinate conversion and button codes.
//!
//! Hyprland's `zwlr_virtual_pointer_v1.motion_absolute` maps the request's
//! `(x, y)` against `(x_extent, y_extent)` onto the global layout bounding box:
//! `x=0` is the layout's minimum x (which may be negative when a monitor is
//! placed left/above the primary output) and `x=x_extent` is the maximum edge.
//! The conversion therefore works in layout-relative coordinates sized to the
//! bounding box, never in cropped observation pixels.

use skynet_protocol::Button;

use crate::coordinates::{CompositorPoint, LayoutBounds};
use crate::input::InputError;

/// Linux evdev button codes used by `wl_pointer.button`.
pub const BTN_LEFT: u32 = 0x110;
pub const BTN_RIGHT: u32 = 0x111;
pub const BTN_MIDDLE: u32 = 0x112;

/// One wheel notch in Wayland axis units.
pub const AXIS_UNITS_PER_NOTCH: f64 = 10.0;

/// Absolute virtual-pointer position and coordinate extents.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AbsolutePointer {
    pub x: u32,
    pub y: u32,
    pub x_extent: u32,
    pub y_extent: u32,
}

/// Scroll axis selector.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScrollAxis {
    Vertical,
    Horizontal,
}

impl ScrollAxis {
    pub const fn wayland_value(self) -> u32 {
        match self {
            Self::Vertical => 0,
            Self::Horizontal => 1,
        }
    }
}

/// Convert a protocol mouse button to the Linux evdev code.
pub const fn button_code(button: Button) -> u32 {
    match button {
        Button::Left => BTN_LEFT,
        Button::Right => BTN_RIGHT,
        Button::Middle => BTN_MIDDLE,
    }
}

/// Convert a global logical point to the `motion_absolute` extents Hyprland
/// expects for the current layout bounding box.
pub fn to_absolute(
    point: CompositorPoint,
    layout: &LayoutBounds,
) -> Result<AbsolutePointer, InputError> {
    if !point.x.is_finite() || !point.y.is_finite() {
        return Err(InputError::Coordinate(
            crate::coordinates::CoordinateError::NonFinite("pointer".to_owned()),
        ));
    }
    if !layout.x.is_finite()
        || !layout.y.is_finite()
        || !layout.width.is_finite()
        || !layout.height.is_finite()
        || layout.width <= 0.0
        || layout.height <= 0.0
    {
        return Err(InputError::Pointer(
            "compositor layout has no positive extent".to_owned(),
        ));
    }
    if !layout.contains(point) {
        return Err(InputError::Pointer(format!(
            "mapped point ({}, {}) is outside the compositor layout",
            point.x, point.y
        )));
    }

    let x_extent = layout.width.ceil().max(1.0) as u32;
    let y_extent = layout.height.ceil().max(1.0) as u32;
    let local_x = (point.x - layout.x).clamp(0.0, layout.width);
    let local_y = (point.y - layout.y).clamp(0.0, layout.height);
    let x = ((local_x / layout.width) * f64::from(x_extent))
        .round()
        .clamp(0.0, f64::from(x_extent)) as u32;
    let y = ((local_y / layout.height) * f64::from(y_extent))
        .round()
        .clamp(0.0, f64::from(y_extent)) as u32;
    Ok(AbsolutePointer {
        x,
        y,
        x_extent,
        y_extent,
    })
}

/// Interpolate between two absolute pointer positions for a bounded drag slice.
pub fn interpolate_absolute(
    start: AbsolutePointer,
    end: AbsolutePointer,
    fraction: f64,
) -> AbsolutePointer {
    let fraction = fraction.clamp(0.0, 1.0);
    let lerp = |a: u32, b: u32| -> u32 {
        let value = f64::from(a) + (f64::from(b) - f64::from(a)) * fraction;
        value.round().clamp(0.0, 65535.0) as u32
    };
    AbsolutePointer {
        x: lerp(start.x, end.x),
        y: lerp(start.y, end.y),
        x_extent: end.x_extent,
        y_extent: end.y_extent,
    }
}
