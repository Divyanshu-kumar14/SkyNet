//! Compositor context: observed windows, monitors, layers, and events.
//!
//! Geometry types distinguish logical compositor coordinates (layout pixels)
//! from captured pixel dimensions. A window's logical rectangle and its
//! containing monitor's scale are the authority for coordinate mapping.

pub mod hyprland;
pub mod portal;

pub use hyprland::{ContextError, EventStream, HyprlandContext};

use std::collections::BTreeMap;

use serde::Deserialize;
use serde_json::{Value, json};
use skynet_protocol::{Target, TargetKind};

/// Output rotation/flip, matching `wl_output.transform`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Transform {
    Normal,
    Rotate90,
    Rotate180,
    Rotate270,
    Flipped,
    Flipped90,
    Flipped180,
    Flipped270,
}

impl Transform {
    /// Map a Hyprland `transform` integer to a typed transform.
    pub fn from_hyprland(value: u32) -> Option<Self> {
        match value {
            0 => Some(Self::Normal),
            1 => Some(Self::Rotate90),
            2 => Some(Self::Rotate180),
            3 => Some(Self::Rotate270),
            4 => Some(Self::Flipped),
            5 => Some(Self::Flipped90),
            6 => Some(Self::Flipped180),
            7 => Some(Self::Flipped270),
            _ => None,
        }
    }

    pub const fn as_hyprland(self) -> u32 {
        match self {
            Self::Normal => 0,
            Self::Rotate90 => 1,
            Self::Rotate180 => 2,
            Self::Rotate270 => 3,
            Self::Flipped => 4,
            Self::Flipped90 => 5,
            Self::Flipped180 => 6,
            Self::Flipped270 => 7,
        }
    }
}

/// Logical geometry in compositor layout coordinates plus the output scale.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct LogicalGeometry {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
    pub scale: f64,
}

impl LogicalGeometry {
    pub const fn new(x: f64, y: f64, width: f64, height: f64, scale: f64) -> Self {
        Self {
            x,
            y,
            width,
            height,
            scale,
        }
    }

    /// True when two rectangles overlap with positive area.
    pub fn intersects(&self, other: &Self) -> bool {
        self.x < other.x + other.width
            && other.x < self.x + self.width
            && self.y < other.y + other.height
            && other.y < self.y + self.height
    }
}

/// Captured pixel dimensions.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PixelGeometry {
    pub width: u32,
    pub height: u32,
}

/// A mapped Hyprland client window.
#[derive(Debug, Clone, PartialEq)]
pub struct ClientInfo {
    pub address: String,
    pub class: String,
    pub title: String,
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
    pub workspace_id: i64,
    pub workspace_name: String,
    pub monitor: i64,
    pub mapped: bool,
    pub hidden: bool,
    pub floating: bool,
    pub fullscreen: u32,
    pub focus_history_id: i64,
    pub pid: Option<u32>,
}

/// A Hyprland monitor/output.
#[derive(Debug, Clone, PartialEq)]
pub struct MonitorInfo {
    pub id: i64,
    pub name: String,
    pub x: i32,
    pub y: i32,
    /// Physical output mode width in pixels.
    pub width: u32,
    /// Physical output mode height in pixels.
    pub height: u32,
    pub scale: f64,
    pub transform: Transform,
    pub focused: bool,
    pub disabled: bool,
    pub active_workspace_id: Option<i64>,
}

impl MonitorInfo {
    /// Logical rectangle of the monitor in compositor layout coordinates.
    ///
    /// 90/270-degree rotations swap the physical mode dimensions before
    /// applying the output scale, because the compositor lays the output out
    /// in its post-transform orientation.
    pub fn logical_geometry(&self) -> LogicalGeometry {
        let scale = if self.scale > 0.0 { self.scale } else { 1.0 };
        let (physical_width, physical_height) = match self.transform {
            Transform::Rotate90
            | Transform::Rotate270
            | Transform::Flipped90
            | Transform::Flipped270 => (self.height, self.width),
            Transform::Normal
            | Transform::Rotate180
            | Transform::Flipped
            | Transform::Flipped180 => (self.width, self.height),
        };
        LogicalGeometry {
            x: f64::from(self.x),
            y: f64::from(self.y),
            width: f64::from(physical_width) / scale,
            height: f64::from(physical_height) / scale,
            scale,
        }
    }
}

/// A layer-shell surface reported by `hyprctl -j layers`.
#[derive(Debug, Clone, PartialEq)]
pub struct LayerSurface {
    pub address: String,
    pub namespace: String,
    pub monitor: String,
    pub level: u32,
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

impl LayerSurface {
    fn logical_geometry(&self, monitor: Option<&MonitorInfo>) -> LogicalGeometry {
        let scale = monitor.map(|m| m.scale).filter(|s| *s > 0.0).unwrap_or(1.0);
        LogicalGeometry {
            x: f64::from(self.x),
            y: f64::from(self.y),
            width: f64::from(self.width),
            height: f64::from(self.height),
            scale,
        }
    }
}

/// Snapshot of compositor clients, monitors and layer surfaces.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct CompositorState {
    pub clients: Vec<ClientInfo>,
    pub monitors: Vec<MonitorInfo>,
    pub layers: Vec<LayerSurface>,
    pub active_window: Option<ActiveWindowInfo>,
}

/// The currently focused window as reported by `hyprctl -j activewindow`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ActiveWindowInfo {
    pub address: String,
    pub class: String,
    pub title: String,
    pub workspace_id: i64,
    pub workspace_name: String,
}

#[derive(Debug, Deserialize)]
struct RawWorkspace {
    #[serde(default)]
    id: i64,
    #[serde(default)]
    name: String,
}

#[derive(Debug, Deserialize)]
struct RawClient {
    address: String,
    #[serde(default)]
    mapped: bool,
    #[serde(default)]
    hidden: bool,
    #[serde(default)]
    at: [i32; 2],
    #[serde(default)]
    size: [i32; 2],
    #[serde(default)]
    workspace: Option<RawWorkspace>,
    #[serde(default)]
    floating: bool,
    #[serde(default)]
    monitor: i64,
    #[serde(default)]
    class: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    fullscreen: u32,
    #[serde(default, rename = "focusHistoryID")]
    focus_history_id: i64,
    #[serde(default)]
    pid: Option<u32>,
}

#[derive(Debug, Deserialize)]
struct RawMonitor {
    id: i64,
    name: String,
    #[serde(default)]
    width: u32,
    #[serde(default)]
    height: u32,
    #[serde(default)]
    x: i32,
    #[serde(default)]
    y: i32,
    #[serde(default = "default_scale")]
    scale: f64,
    #[serde(default)]
    transform: u32,
    #[serde(default)]
    focused: bool,
    #[serde(default)]
    disabled: bool,
    #[serde(default, rename = "activeWorkspace")]
    active_workspace: Option<RawWorkspace>,
}

fn default_scale() -> f64 {
    1.0
}

#[derive(Debug, Deserialize)]
struct RawMonitorLayers {
    #[serde(default)]
    levels: BTreeMap<String, Vec<RawLayer>>,
}

#[derive(Debug, Deserialize)]
struct RawActiveWindow {
    #[serde(default)]
    address: String,
    #[serde(default)]
    class: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    workspace: Option<RawWorkspace>,
}

#[derive(Debug, Deserialize)]
struct RawLayer {
    #[serde(default)]
    address: String,
    #[serde(default, rename = "namespace")]
    namespace: String,
    #[serde(default)]
    x: i32,
    #[serde(default)]
    y: i32,
    #[serde(default)]
    w: u32,
    #[serde(default)]
    h: u32,
}

impl CompositorState {
    /// Parse `hyprctl -j clients`, `-j monitors` and optional `-j layers`.
    pub fn from_hyprctl(
        clients_json: &str,
        monitors_json: &str,
        layers_json: Option<&str>,
    ) -> Result<Self, ContextError> {
        Self::from_hyprctl_with_active(clients_json, monitors_json, layers_json, None)
    }

    /// Parse `hyprctl -j` context including the optional active window.
    pub fn from_hyprctl_with_active(
        clients_json: &str,
        monitors_json: &str,
        layers_json: Option<&str>,
        active_json: Option<&str>,
    ) -> Result<Self, ContextError> {
        let raw_clients: Vec<RawClient> = serde_json::from_str(clients_json)
            .map_err(|error| ContextError::Malformed(format!("clients JSON: {error}")))?;
        let clients = raw_clients
            .into_iter()
            .map(|raw| {
                let workspace = raw.workspace.unwrap_or(RawWorkspace {
                    id: 0,
                    name: String::new(),
                });
                ClientInfo {
                    address: raw.address,
                    class: raw.class,
                    title: raw.title,
                    x: raw.at[0],
                    y: raw.at[1],
                    width: raw.size[0],
                    height: raw.size[1],
                    workspace_id: workspace.id,
                    workspace_name: workspace.name,
                    monitor: raw.monitor,
                    mapped: raw.mapped,
                    hidden: raw.hidden,
                    floating: raw.floating,
                    fullscreen: raw.fullscreen,
                    focus_history_id: raw.focus_history_id,
                    pid: raw.pid,
                }
            })
            .collect();

        let raw_monitors: Vec<RawMonitor> = serde_json::from_str(monitors_json)
            .map_err(|error| ContextError::Malformed(format!("monitors JSON: {error}")))?;
        let mut monitors = Vec::with_capacity(raw_monitors.len());
        for raw in raw_monitors {
            let transform = Transform::from_hyprland(raw.transform).ok_or_else(|| {
                ContextError::Malformed(format!(
                    "monitor {} has invalid transform {}",
                    raw.name, raw.transform
                ))
            })?;
            monitors.push(MonitorInfo {
                id: raw.id,
                name: raw.name,
                x: raw.x,
                y: raw.y,
                width: raw.width,
                height: raw.height,
                scale: raw.scale,
                transform,
                focused: raw.focused,
                disabled: raw.disabled,
                active_workspace_id: raw.active_workspace.map(|workspace| workspace.id),
            });
        }

        let mut layers = Vec::new();
        if let Some(layers_json) = layers_json
            && !layers_json.trim().is_empty()
        {
            let per_monitor: BTreeMap<String, RawMonitorLayers> = serde_json::from_str(layers_json)
                .map_err(|error| ContextError::Malformed(format!("layers JSON: {error}")))?;
            for (monitor, monitor_layers) in per_monitor {
                for (level, surfaces) in monitor_layers.levels {
                    let level = level.parse::<u32>().map_err(|_| {
                        ContextError::Malformed(format!("invalid layer level {level}"))
                    })?;
                    for surface in surfaces {
                        layers.push(LayerSurface {
                            address: surface.address,
                            namespace: surface.namespace,
                            monitor: monitor.clone(),
                            level,
                            x: surface.x,
                            y: surface.y,
                            width: surface.w,
                            height: surface.h,
                        });
                    }
                }
            }
        }

        let mut active_window = None;
        if let Some(active_json) = active_json.map(str::trim).filter(|value| !value.is_empty()) {
            let raw: RawActiveWindow = serde_json::from_str(active_json)
                .map_err(|error| ContextError::Malformed(format!("activewindow JSON: {error}")))?;
            if !raw.address.is_empty() {
                let workspace = raw.workspace.unwrap_or(RawWorkspace {
                    id: 0,
                    name: String::new(),
                });
                active_window = Some(ActiveWindowInfo {
                    address: raw.address,
                    class: raw.class,
                    title: raw.title,
                    workspace_id: workspace.id,
                    workspace_name: workspace.name,
                });
            }
        }

        Ok(Self {
            clients,
            monitors,
            layers,
            active_window,
        })
    }

    pub fn client(&self, address: &str) -> Option<&ClientInfo> {
        self.clients.iter().find(|client| client.address == address)
    }

    pub fn monitor(&self, name: &str) -> Option<&MonitorInfo> {
        self.monitors.iter().find(|monitor| monitor.name == name)
    }

    pub fn monitor_for_client(&self, client: &ClientInfo) -> Option<&MonitorInfo> {
        self.monitors
            .iter()
            .find(|monitor| monitor.id == client.monitor)
    }

    /// Resolve a protocol target against this snapshot.
    pub fn resolve_target(&self, target: &Target) -> Result<ResolvedTarget, ContextError> {
        match target.kind {
            TargetKind::Window => {
                let address = target.address.as_deref().ok_or_else(|| {
                    ContextError::Malformed("window target has no address".to_owned())
                })?;
                let client = self
                    .client(address)
                    .ok_or_else(|| ContextError::UnknownWindow {
                        address: address.to_owned(),
                    })?;
                if !client.mapped || client.hidden {
                    return Err(ContextError::StaleTarget(format!(
                        "window {address} is not mapped and visible"
                    )));
                }
                if client.width <= 0 || client.height <= 0 {
                    return Err(ContextError::StaleTarget(format!(
                        "window {address} has an empty geometry"
                    )));
                }
                let monitor = self.monitor_for_client(client).ok_or_else(|| {
                    ContextError::StaleTarget(format!("window {address} has no monitor"))
                })?;
                if monitor.disabled {
                    return Err(ContextError::StaleTarget(format!(
                        "monitor {} is disabled",
                        monitor.name
                    )));
                }
                if monitor.scale <= 0.0 {
                    return Err(ContextError::StaleTarget(format!(
                        "monitor {} has invalid scale",
                        monitor.name
                    )));
                }
                let logical = LogicalGeometry {
                    x: f64::from(client.x),
                    y: f64::from(client.y),
                    width: f64::from(client.width),
                    height: f64::from(client.height),
                    scale: monitor.scale,
                };
                let overlays_present = self.overlays_over_monitor(&logical, Some(&monitor.name));
                Ok(ResolvedTarget {
                    target: target.clone(),
                    logical,
                    transform: Transform::Normal,
                    monitor: monitor.name.clone(),
                    overlays_present,
                })
            }
            TargetKind::Monitor => {
                let name = target.connector.as_deref().ok_or_else(|| {
                    ContextError::Malformed("monitor target has no connector".to_owned())
                })?;
                let monitor = self
                    .monitor(name)
                    .ok_or_else(|| ContextError::UnknownMonitor {
                        name: name.to_owned(),
                    })?;
                if monitor.disabled {
                    return Err(ContextError::DisabledMonitor {
                        name: name.to_owned(),
                    });
                }
                if monitor.scale <= 0.0 || monitor.width == 0 || monitor.height == 0 {
                    return Err(ContextError::StaleTarget(format!(
                        "monitor {name} has an invalid mode"
                    )));
                }
                let logical = monitor.logical_geometry();
                let overlays_present = self.overlays_over_monitor(&logical, Some(&monitor.name));
                Ok(ResolvedTarget {
                    target: target.clone(),
                    logical,
                    transform: monitor.transform,
                    monitor: monitor.name.clone(),
                    overlays_present,
                })
            }
        }
    }

    /// True when any layer surface overlaps `rect` in logical coordinates.
    pub fn overlays_over(&self, rect: &LogicalGeometry) -> bool {
        self.overlays_over_monitor(rect, None)
    }

    /// True when a layer surface on `monitor_name` (or any monitor) overlaps `rect`.
    pub fn overlays_over_monitor(
        &self,
        rect: &LogicalGeometry,
        monitor_name: Option<&str>,
    ) -> bool {
        self.layers
            .iter()
            .filter(|layer| monitor_name.is_none_or(|name| layer.monitor == name))
            .any(|layer| {
                let monitor = self.monitor(&layer.monitor);
                let geometry = layer.logical_geometry(monitor);
                geometry.width > 0.0 && geometry.height > 0.0 && rect.intersects(&geometry)
            })
    }
}

/// A target resolved to concrete geometry.
#[derive(Debug, Clone, PartialEq)]
pub struct ResolvedTarget {
    pub target: Target,
    pub logical: LogicalGeometry,
    pub transform: Transform,
    pub monitor: String,
    pub overlays_present: bool,
}

/// Parsed Hyprland event socket message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HyprlandEvent {
    OpenWindow {
        address: String,
        workspace: String,
        class: String,
        title: String,
    },
    CloseWindow {
        address: String,
    },
    ActiveWindow {
        class: String,
        title: String,
    },
    ActiveWindowV2 {
        address: String,
    },
    MoveWindow {
        address: String,
        workspace: String,
    },
    MoveWindowV2 {
        address: String,
        workspace_id: String,
        workspace_name: String,
    },
    WindowTitleV2 {
        address: String,
        title: String,
    },
    WorkspaceV2 {
        id: i64,
        name: String,
    },
    FocusedMonV2 {
        monitor: String,
        workspace_id: i64,
        workspace_name: String,
    },
    MonitorAddedV2 {
        id: i64,
        name: String,
        description: String,
    },
    MonitorRemoved {
        name: String,
    },
    Fullscreen {
        state: String,
    },
    ChangeFloatingMode {
        address: String,
        floating: bool,
    },
    OpenLayer {
        address: String,
    },
    CloseLayer {
        address: String,
    },
    ConfigReloaded,
    Other {
        name: String,
        data: String,
    },
}

impl HyprlandEvent {
    /// Parse one line from `$XDG_RUNTIME_DIR/hypr/$SIG/.socket2.sock`.
    pub fn parse(line: &str) -> Option<Self> {
        let line = line.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            return None;
        }
        let (name, data) = line.split_once(">>")?;
        if name.is_empty() {
            return None;
        }
        let other = || Self::Other {
            name: name.to_owned(),
            data: data.to_owned(),
        };
        Some(match name {
            "openwindow" => {
                let mut parts = data.splitn(4, ',');
                let address = parts.next()?.to_owned();
                let workspace = parts.next()?.to_owned();
                let class = parts.next()?.to_owned();
                let title = parts.next().unwrap_or("").to_owned();
                Self::OpenWindow {
                    address,
                    workspace,
                    class,
                    title,
                }
            }
            "closewindow" => Self::CloseWindow {
                address: data.trim().to_owned(),
            },
            "activewindow" => {
                let (class, title) = data.split_once(',').unwrap_or((data, ""));
                Self::ActiveWindow {
                    class: class.to_owned(),
                    title: title.to_owned(),
                }
            }
            "activewindowv2" => Self::ActiveWindowV2 {
                address: data.trim().to_owned(),
            },
            "movewindow" => match data.split_once(',') {
                Some((address, workspace)) => Self::MoveWindow {
                    address: address.to_owned(),
                    workspace: workspace.to_owned(),
                },
                None => other(),
            },
            "movewindowv2" => {
                let mut parts = data.splitn(3, ',');
                match (parts.next(), parts.next(), parts.next()) {
                    (Some(address), Some(workspace_id), Some(workspace_name)) => {
                        Self::MoveWindowV2 {
                            address: address.to_owned(),
                            workspace_id: workspace_id.to_owned(),
                            workspace_name: workspace_name.to_owned(),
                        }
                    }
                    _ => other(),
                }
            }
            "windowtitlev2" => match data.split_once(',') {
                Some((address, title)) => Self::WindowTitleV2 {
                    address: address.to_owned(),
                    title: title.to_owned(),
                },
                None => other(),
            },
            "workspacev2" => match data.split_once(',') {
                Some((id, workspace)) => match id.parse::<i64>() {
                    Ok(id) => Self::WorkspaceV2 {
                        id,
                        name: workspace.to_owned(),
                    },
                    Err(_) => other(),
                },
                None => other(),
            },
            "focusedmonv2" => {
                let mut parts = data.splitn(3, ',');
                match (parts.next(), parts.next(), parts.next()) {
                    (Some(monitor), Some(workspace_id), Some(workspace_name)) => {
                        match workspace_id.parse::<i64>() {
                            Ok(id) => Self::FocusedMonV2 {
                                monitor: monitor.to_owned(),
                                workspace_id: id,
                                workspace_name: workspace_name.to_owned(),
                            },
                            Err(_) => other(),
                        }
                    }
                    _ => other(),
                }
            }
            "monitoraddedv2" => {
                let mut parts = data.splitn(3, ',');
                match (parts.next(), parts.next(), parts.next()) {
                    (Some(id), Some(monitor), Some(description)) => match id.parse::<i64>() {
                        Ok(id) => Self::MonitorAddedV2 {
                            id,
                            name: monitor.to_owned(),
                            description: description.to_owned(),
                        },
                        Err(_) => other(),
                    },
                    _ => other(),
                }
            }
            "monitorremoved" => Self::MonitorRemoved {
                name: data.trim().to_owned(),
            },
            "fullscreen" => Self::Fullscreen {
                state: data.trim().to_owned(),
            },
            "changefloatingmode" => match data.split_once(',') {
                Some((address, flag)) => match flag {
                    "1" => Self::ChangeFloatingMode {
                        address: address.to_owned(),
                        floating: true,
                    },
                    "0" => Self::ChangeFloatingMode {
                        address: address.to_owned(),
                        floating: false,
                    },
                    _ => other(),
                },
                None => other(),
            },
            "openlayer" => Self::OpenLayer {
                address: data.trim().to_owned(),
            },
            "closelayer" => Self::CloseLayer {
                address: data.trim().to_owned(),
            },
            "configreloaded" => Self::ConfigReloaded,
            _ => other(),
        })
    }
}

/// Tracks whether a resolved target is still valid after compositor events.
#[derive(Debug, Clone)]
pub struct TargetTracker {
    target: Target,
    monitor: String,
    invalidated: Option<String>,
}

impl TargetTracker {
    pub fn new(resolved: &ResolvedTarget) -> Self {
        Self {
            target: resolved.target.clone(),
            monitor: resolved.monitor.clone(),
            invalidated: None,
        }
    }

    /// Feed one event; returns true when it newly invalidates the target.
    pub fn observe(&mut self, event: &HyprlandEvent) -> bool {
        if self.invalidated.is_some() {
            return false;
        }
        let is_window = matches!(self.target.kind, TargetKind::Window);
        let address = self.target.address.as_deref().map(strip_hex_prefix);
        let matches_target_window = |event_address: &str| {
            is_window
                && address.is_some_and(|target| {
                    target.eq_ignore_ascii_case(strip_hex_prefix(event_address))
                })
        };
        let reason = match event {
            HyprlandEvent::CloseWindow {
                address: event_address,
            } if matches_target_window(event_address) => Some("window closed"),
            HyprlandEvent::MoveWindow {
                address: event_address,
                ..
            }
            | HyprlandEvent::MoveWindowV2 {
                address: event_address,
                ..
            } if matches_target_window(event_address) => Some("window moved"),
            HyprlandEvent::WindowTitleV2 {
                address: event_address,
                ..
            } if matches_target_window(event_address) => Some("window title changed"),
            HyprlandEvent::ChangeFloatingMode {
                address: event_address,
                ..
            } if matches_target_window(event_address) => Some("window floating state changed"),
            HyprlandEvent::Fullscreen { .. } if is_window => Some("fullscreen state changed"),
            HyprlandEvent::MonitorRemoved { name } if *name == self.monitor => {
                Some("monitor removed")
            }
            HyprlandEvent::MonitorAddedV2 { .. } => Some("monitor layout changed"),
            HyprlandEvent::OpenLayer { .. } | HyprlandEvent::CloseLayer { .. } => {
                Some("layer surface changed")
            }
            HyprlandEvent::ConfigReloaded => Some("compositor configuration reloaded"),
            _ => None,
        };
        if let Some(reason) = reason {
            self.invalidated = Some(reason.to_owned());
            true
        } else {
            false
        }
    }

    pub fn is_valid(&self) -> bool {
        self.invalidated.is_none()
    }

    pub fn reason(&self) -> Option<&str> {
        self.invalidated.as_deref()
    }

    pub fn target(&self) -> &Target {
        &self.target
    }

    pub fn monitor_name(&self) -> &str {
        &self.monitor
    }
}

impl ResolvedTarget {
    /// Create a tracker for this resolved target.
    pub fn tracker(&self) -> TargetTracker {
        TargetTracker::new(self)
    }
}

/// Live compositor context provider for `context.get` and adapters.
pub trait ContextProvider: Send + Sync {
    fn snapshot(&self) -> Result<CompositorState, String>;
}

/// Convenience: target kind display for diagnostics.
pub fn target_kind_name(kind: TargetKind) -> &'static str {
    match kind {
        TargetKind::Window => "window",
        TargetKind::Monitor => "monitor",
    }
}

fn strip_hex_prefix(value: &str) -> &str {
    value
        .strip_prefix("0x")
        .or_else(|| value.strip_prefix("0X"))
        .unwrap_or(value)
}

impl CompositorState {
    /// Render live compositor state for `context.get` responses.
    pub fn to_context_json(&self) -> Value {
        let active = self.active_window.as_ref().map(|window| {
            let client = self.client(&window.address);
            let rect = client
                .map(|c| json!([c.x, c.y, c.width, c.height]))
                .unwrap_or_else(|| json!([0, 0, 0, 0]));
            let floating = client.is_some_and(|c| c.floating);
            json!({
                "address": window.address,
                "class": window.class,
                "title": window.title,
                "workspace": window.workspace_id,
                "workspace_name": window.workspace_name,
                "rect": rect,
                "floating": floating,
            })
        });
        let monitors: Vec<Value> = self
            .monitors
            .iter()
            .filter(|m| !m.disabled)
            .map(|monitor| {
                json!({
                    "id": monitor.id,
                    "name": monitor.name,
                    "x": monitor.x,
                    "y": monitor.y,
                    "w": monitor.width,
                    "h": monitor.height,
                    "scale": monitor.scale,
                    "transform": monitor.transform.as_hyprland(),
                    "focused": monitor.focused,
                    "active_workspace": monitor.active_workspace_id,
                })
            })
            .collect();
        let clients: Vec<Value> = self
            .clients
            .iter()
            .filter(|c| c.mapped)
            .map(|client| {
                json!({
                    "address": client.address,
                    "pid": client.pid,
                    "class": client.class,
                    "title": client.title,
                    "workspace": client.workspace_id,
                    "workspace_name": client.workspace_name,
                    "rect": [client.x, client.y, client.width, client.height],
                    "floating": client.floating,
                    "hidden": client.hidden,
                    "monitor": client.monitor,
                })
            })
            .collect();
        json!({
            "active": active,
            "monitors": monitors,
            "clients": clients,
        })
    }
}
