//! Wayland protocol inspection.
//!
//! The registry probe is read-only: it connects, enumerates globals, and never
//! binds or emits input events.

pub mod protocols;
pub mod registry;

pub use registry::{
    Capabilities, GLOBAL_SHORTCUTS_GLOBAL, ProbeError, SCREENCOPY_GLOBAL, TOPLEVEL_EXPORT_GLOBAL,
    VIRTUAL_KEYBOARD_GLOBAL, VIRTUAL_POINTER_GLOBAL, probe,
};
