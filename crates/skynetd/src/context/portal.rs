//! Portal-derived compositor context for capture-only portability (Task 20).
//!
//! Portal ScreenCast exposes only the user-selected source, not Hyprland's
//! client list. This provider therefore reports a bounded, single-source
//! snapshot and fails closed when explicit ScreenCast consent is missing,
//! revoked, or scoped to anything but ScreenCast. Native Hyprland context
//! remains the primary provider; portal context never claims native input or
//! remote-desktop injection support.

use std::sync::Mutex;

use crate::capture::portal::{PortalConsent, PortalScope};
use crate::context::{
    ActiveWindowInfo, ClientInfo, CompositorState, ContextProvider, MonitorInfo, Transform,
};

/// Maximum displayed title/app id length in portal context.
pub const MAX_PORTAL_CONTEXT_TEXT: usize = 256;

/// Kind of source selected in the portal dialog.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PortalSourceKind {
    Monitor,
    Window,
}

/// User-selected portal source with logical dimensions.
#[derive(Debug, Clone, PartialEq)]
pub struct PortalSource {
    pub id: String,
    pub kind: PortalSourceKind,
    pub title: String,
    pub app_id: Option<String>,
    pub pid: Option<u32>,
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
    pub scale: f64,
}

impl PortalSource {
    pub fn token(&self) -> String {
        format!("stream:{}", self.id)
    }

    fn validate(&self) -> Result<(), String> {
        if self.id.trim().is_empty() || self.id.len() > 128 {
            return Err("portal source id must be 1..=128 characters".to_owned());
        }
        if !self.width.is_finite()
            || !self.height.is_finite()
            || self.width <= 0.0
            || self.height <= 0.0
            || self.width > 100_000.0
            || self.height > 100_000.0
        {
            return Err("portal source dimensions are invalid".to_owned());
        }
        if !self.x.is_finite() || !self.y.is_finite() {
            return Err("portal source position is invalid".to_owned());
        }
        if !self.scale.is_finite() || self.scale <= 0.0 || self.scale > 16.0 {
            return Err("portal source scale is invalid".to_owned());
        }
        Ok(())
    }
}

struct PortalContextState {
    consent: PortalConsent,
    revoked: bool,
}

/// Bounded context provider backed only by one portal-selected source.
pub struct PortalContext {
    source: PortalSource,
    state: Mutex<PortalContextState>,
}

impl std::fmt::Debug for PortalContext {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("PortalContext")
            .field("source_id", &self.source.id)
            .field("kind", &self.source.kind)
            .finish()
    }
}

impl PortalContext {
    pub fn new(source: PortalSource) -> Result<Self, String> {
        source.validate()?;
        Ok(Self {
            source,
            state: Mutex::new(PortalContextState {
                consent: PortalConsent::default(),
                revoked: false,
            }),
        })
    }

    /// Set explicit reviewed consent for this exact selected source.
    pub fn set_consent(&self, consent: PortalConsent) -> Result<(), String> {
        if consent.scope != PortalScope::ScreenCast {
            return Err("portal context requires ScreenCast consent scope".to_owned());
        }
        if !consent.explicit {
            return Err("explicit portal consent is required".to_owned());
        }
        if consent.sensitive_content {
            return Err("sensitive content cannot be exposed through portal context".to_owned());
        }
        if consent.selected_source.as_deref() != Some(self.source.token().as_str())
            && consent.selected_source.as_deref() != Some(self.source.id.as_str())
        {
            return Err("portal consent does not cover the selected source".to_owned());
        }
        let mut state = self
            .state
            .lock()
            .map_err(|_| "portal state lock poisoned".to_owned())?;
        state.consent = consent;
        state.revoked = false;
        Ok(())
    }

    /// Revoke consent immediately; all later context queries fail closed.
    pub fn revoke(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.revoked = true;
            state.consent.explicit = false;
        }
    }

    pub fn is_active(&self) -> bool {
        self.state
            .lock()
            .map(|state| !state.revoked && state.consent.validate().is_ok())
            .unwrap_or(false)
    }

    fn sanitized_text(value: &str) -> String {
        let cleaned: String = value
            .chars()
            .filter(|ch| !ch.is_control())
            .take(MAX_PORTAL_CONTEXT_TEXT)
            .collect();
        cleaned.trim().to_owned()
    }

    fn snapshot_inner(&self) -> Result<CompositorState, String> {
        let state = self
            .state
            .lock()
            .map_err(|_| "portal state lock poisoned".to_owned())?;
        if state.revoked {
            return Err("portal consent revoked".to_owned());
        }
        state
            .consent
            .validate()
            .map_err(|error| error.to_string())?;
        let source = &self.source;
        let title = Self::sanitized_text(&source.title);
        let app_id = source
            .app_id
            .as_deref()
            .map(Self::sanitized_text)
            .filter(|value| !value.is_empty());
        match source.kind {
            PortalSourceKind::Monitor => {
                let monitor_name = format!("portal:{}", source.id);
                let monitor = MonitorInfo {
                    id: 0,
                    name: monitor_name,
                    x: source.x.round() as i32,
                    y: source.y.round() as i32,
                    width: source.width.round().max(1.0) as u32,
                    height: source.height.round().max(1.0) as u32,
                    scale: source.scale,
                    transform: Transform::Normal,
                    focused: true,
                    disabled: false,
                    active_workspace_id: Some(0),
                };
                Ok(CompositorState {
                    clients: Vec::new(),
                    monitors: vec![monitor],
                    layers: Vec::new(),
                    active_window: None,
                })
            }
            PortalSourceKind::Window => {
                let address = format!("portal:{}", source.id);
                let class = app_id.unwrap_or_else(|| "portal-window".to_owned());
                let client = ClientInfo {
                    address: address.clone(),
                    class: class.clone(),
                    title: title.clone(),
                    x: source.x.round() as i32,
                    y: source.y.round() as i32,
                    width: source.width.round().max(1.0) as i32,
                    height: source.height.round().max(1.0) as i32,
                    workspace_id: 0,
                    workspace_name: "portal".to_owned(),
                    monitor: 0,
                    mapped: true,
                    hidden: false,
                    floating: true,
                    fullscreen: 0,
                    focus_history_id: 0,
                    pid: source.pid,
                };
                let monitor = MonitorInfo {
                    id: 0,
                    name: format!("portal-monitor:{}", source.id),
                    x: 0,
                    y: 0,
                    width: source.width.round().max(1.0) as u32,
                    height: source.height.round().max(1.0) as u32,
                    scale: source.scale,
                    transform: Transform::Normal,
                    focused: true,
                    disabled: false,
                    active_workspace_id: Some(0),
                };
                Ok(CompositorState {
                    clients: vec![client],
                    monitors: vec![monitor],
                    layers: Vec::new(),
                    active_window: Some(ActiveWindowInfo {
                        address,
                        class,
                        title,
                        workspace_id: 0,
                        workspace_name: "portal".to_owned(),
                    }),
                })
            }
        }
    }
}

impl ContextProvider for PortalContext {
    fn snapshot(&self) -> Result<CompositorState, String> {
        self.snapshot_inner()
    }
}
