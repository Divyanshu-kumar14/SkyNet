//! SkyNet click-through overlay contracts.
//!
//! The live overlay process in `src/main.rs` uses GTK4 and `gtk4-layer-shell`
//! with these contracts: initialize layer-shell before realization, overlay
//! layer, anchored across each output, empty input region, keyboard mode none,
//! and exclusive zone zero. No interactive annotation widgets are used.
//! Confirmation UI is deliberately a separate surface type/config and never
//! reuses the click-through overlay.

pub mod annotation;
pub mod confirm;

use serde::{Deserialize, Serialize};

pub use annotation::{
    Annotation, AnnotationError, DEFAULT_POINT_RADIUS, DEFAULT_TEXT_SIZE, MAX_TEXT_CHARS,
    OverlayState,
};

/// Namespace advertised on the compositor layer surface.
pub const OVERLAY_NAMESPACE: &str = "skynet-overlay";
/// Namespace for the separate confirmation surface.
pub const CONFIRMATION_NAMESPACE: &str = "skynet-confirmation";

/// Logical surface role.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SurfaceRole {
    ClickThroughOverlay,
    Confirmation,
}

/// Layer-shell layer selection.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SurfaceLayer {
    Overlay,
    Top,
}

/// Layer-shell keyboard interactivity selection.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum KeyboardModeSpec {
    None,
    OnDemand,
    Exclusive,
}

/// Contract for a layer-shell surface. The click-through overlay and the
/// confirmation surface have distinct contracts.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct SurfaceSpec {
    pub role: SurfaceRole,
    pub namespace: &'static str,
    pub layer: SurfaceLayer,
    pub keyboard_mode: KeyboardModeSpec,
    pub exclusive_zone: i32,
    pub empty_input_region: bool,
    pub full_output_anchors: bool,
    pub interactive_widgets: bool,
}

impl SurfaceSpec {
    /// Click-through annotation overlay: no input region, no keyboard mode,
    /// no exclusive zone, overlay layer, anchored to every output edge.
    pub const fn click_through_overlay() -> Self {
        Self {
            role: SurfaceRole::ClickThroughOverlay,
            namespace: OVERLAY_NAMESPACE,
            layer: SurfaceLayer::Overlay,
            keyboard_mode: KeyboardModeSpec::None,
            exclusive_zone: 0,
            empty_input_region: true,
            full_output_anchors: true,
            interactive_widgets: false,
        }
    }
}

/// Separate confirmation surface. It is interactive and never the
/// click-through overlay; full capability/policy binding is implemented in
/// Task 7.
#[derive(Debug, Clone, Copy)]
pub struct ConfirmationSurface;

impl ConfirmationSurface {
    pub const fn surface_spec() -> SurfaceSpec {
        SurfaceSpec {
            role: SurfaceRole::Confirmation,
            namespace: CONFIRMATION_NAMESPACE,
            layer: SurfaceLayer::Top,
            keyboard_mode: KeyboardModeSpec::OnDemand,
            exclusive_zone: 0,
            empty_input_region: false,
            full_output_anchors: false,
            interactive_widgets: true,
        }
    }
}

/// Newline-delimited JSON control commands accepted by the overlay process.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "command", rename_all = "snake_case")]
pub enum OverlayCommand {
    Annotate {
        annotation: Annotation,
        #[serde(default)]
        layout_coordinates: bool,
    },
    Clear,
    Status,
    Quit,
}
