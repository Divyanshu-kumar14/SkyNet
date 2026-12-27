//! Timeout-bounded AT-SPI provider over D-Bus (`zbus` blocking API).
//!
//! All returned nodes are untrusted UI metadata: labels never grant trusted
//! side-effect authority, sensitive roles (`password text`, etc.) are stripped
//! before leaving this module, and missing/disabled/slow/empty buses fail
//! closed to `None` so callers fall back to vision without restarting apps.

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use zbus::blocking::{Connection, connection::Builder};
use zbus::zvariant::{OwnedObjectPath, OwnedValue};

use crate::input::CancellationToken;

/// Default total deadline for a single focused-window AT-SPI lookup.
pub const DEFAULT_ATSPI_DEADLINE: Duration = Duration::from_millis(150);
/// Default TTL for per-window node snapshots.
pub const DEFAULT_ATSPI_CACHE_TTL: Duration = Duration::from_millis(250);
/// Maximum nodes returned from any accessibility tree traversal.
pub const MAX_ATSPI_NODES: usize = 256;
/// Maximum recursion depth for accessibility tree traversal.
pub const MAX_ATSPI_DEPTH: usize = 16;
/// Maximum cached items validated before falling back to bounded tree walking.
const MAX_ATSPI_CACHE_ITEMS: usize = 4096;

const PER_CALL_TIMEOUT: Duration = Duration::from_millis(40);
const MAX_APPS: i32 = 64;
const MAX_CHILDREN_PER_NODE: usize = 64;
const MAX_ROLE_CHARS: usize = 64;
const MAX_TEXT_CHARS: usize = 256;
const MAX_STATES: usize = 32;
const MAX_ACTIONS: usize = 16;
const ATSPI_COORD_TYPE_WINDOW: u32 = 1;
// Verified from `/usr/include/at-spi-2.0/atspi/atspi-constants.h` (`AtspiRelationType`).
const ATSPI_RELATION_LABELLED_BY: u32 = 2;

const REGISTRY_DEST: &str = "org.a11y.atspi.Registry";
const REGISTRY_ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE_IFACE: &str = "org.a11y.atspi.Accessible";
const COMPONENT_IFACE: &str = "org.a11y.atspi.Component";
const TEXT_IFACE: &str = "org.a11y.atspi.Text";
const VALUE_IFACE: &str = "org.a11y.atspi.Value";
const CACHE_IFACE: &str = "org.a11y.atspi.Cache";
const CACHE_PATH: &str = "/org/a11y/atspi/cache";
const PROPS_IFACE: &str = "org.freedesktop.DBus.Properties";
const DBUS_DEST: &str = "org.freedesktop.DBus";
const DBUS_PATH: &str = "/org/freedesktop/DBus";
const DBUS_IFACE: &str = "org.freedesktop.DBus";
const BUS_DEST: &str = "org.a11y.Bus";
const BUS_PATH: &str = "/org/a11y/bus";
const BUS_IFACE: &str = "org.a11y.Bus";

/// Window-relative logical bounds reported by AT-SPI `Component.GetExtents`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct NodeBounds {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

/// Intersect `bounds` with an enclosing viewport `clip` rectangle.
pub fn clip_bounds(bounds: NodeBounds, clip: NodeBounds) -> Option<NodeBounds> {
    if bounds.width <= 0 || bounds.height <= 0 || clip.width <= 0 || clip.height <= 0 {
        return None;
    }
    let left = bounds.x.max(clip.x);
    let top = bounds.y.max(clip.y);
    let right = bounds
        .x
        .saturating_add(bounds.width)
        .min(clip.x.saturating_add(clip.width));
    let bottom = bounds
        .y
        .saturating_add(bounds.height)
        .min(clip.y.saturating_add(clip.height));
    let width = right.saturating_sub(left);
    let height = bottom.saturating_sub(top);
    (width > 0 && height > 0).then_some(NodeBounds {
        x: left,
        y: top,
        width,
        height,
    })
}

/// Sanitized, untrusted AT-SPI node metadata.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiNode {
    pub role: String,
    pub name: String,
    pub state: Vec<String>,
    pub bounds: Option<NodeBounds>,
    pub actions: Vec<String>,
    pub sensitive: bool,
    pub trusted: bool,
    /// Non-empty indicator for non-sensitive editable text nodes only (`CharacterCount > 0`).
    /// Never contains text content or character counts, and is always `None` for sensitive roles.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub filled: Option<bool>,
    /// Current value as a percentage of the accessible slider range.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slider_percent: Option<u8>,
}

/// Target window metadata used to locate and cache the matching AT-SPI tree.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct AtspiWindow {
    pub address: String,
    pub app_class: String,
    pub title: String,
    pub pid: Option<u32>,
}

/// Typed failures produced by an `AtspiClient`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AtspiError {
    Disabled,
    Timeout,
    Cancelled,
    Unavailable(String),
}

/// Transport abstraction allowing deterministic timeout and trust-boundary tests.
pub trait AtspiClient: Send + Sync {
    fn fetch_window_nodes(
        &self,
        window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Result<Option<Vec<UiNode>>, AtspiError>;
}

struct CacheEntry {
    window: AtspiWindow,
    stored_at: Instant,
    nodes: Option<Vec<UiNode>>,
}

/// Cached, deadline-enforced AT-SPI enrichment provider.
pub struct AtspiProvider {
    client: Box<dyn AtspiClient>,
    cache_ttl: Duration,
    cache: Mutex<Option<CacheEntry>>,
}

impl AtspiProvider {
    pub fn new(client: Box<dyn AtspiClient>) -> Self {
        Self::with_cache_ttl(client, DEFAULT_ATSPI_CACHE_TTL)
    }

    pub fn with_cache_ttl(client: Box<dyn AtspiClient>, cache_ttl: Duration) -> Self {
        Self {
            client,
            cache_ttl,
            cache: Mutex::new(None),
        }
    }

    /// Fetch sanitized untrusted nodes for `window`, failing closed to `None`.
    pub fn focused_nodes(&self, window: &AtspiWindow, deadline: Duration) -> Option<Vec<UiNode>> {
        let cancel = CancellationToken::new();
        self.focused_nodes_cancellable(window, deadline, &cancel)
    }

    /// Same as `focused_nodes`, honoring a cooperative cancellation token.
    pub fn focused_nodes_cancellable(
        &self,
        window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Option<Vec<UiNode>> {
        if cancel.is_cancelled() || deadline.is_zero() {
            return None;
        }
        {
            let guard = self
                .cache
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if let Some(entry) = guard.as_ref()
                && entry.window == *window
                && entry.stored_at.elapsed() < self.cache_ttl
            {
                return entry.nodes.clone();
            }
        }
        let result = self.fresh_focused_nodes(window, deadline, cancel);
        if !cancel.is_cancelled() {
            let mut guard = self
                .cache
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            *guard = Some(CacheEntry {
                window: window.clone(),
                stored_at: Instant::now(),
                nodes: result.clone(),
            });
        }
        result
    }

    pub(crate) fn fresh_focused_nodes(
        &self,
        window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Option<Vec<UiNode>> {
        if cancel.is_cancelled() || deadline.is_zero() {
            return None;
        }
        let started = Instant::now();
        let fetched = self.client.fetch_window_nodes(window, deadline, cancel);
        if cancel.is_cancelled() || matches!(fetched, Err(AtspiError::Cancelled)) {
            return None;
        }
        if started.elapsed() > deadline {
            None
        } else {
            match fetched {
                Ok(Some(raw_nodes)) => {
                    let mut nodes: Vec<UiNode> = raw_nodes
                        .into_iter()
                        .take(MAX_ATSPI_NODES)
                        .map(sanitize_node)
                        .collect();
                    if nodes.is_empty() {
                        None
                    } else {
                        nodes.shrink_to_fit();
                        Some(nodes)
                    }
                }
                _ => None,
            }
        }
    }
}

fn truncate_chars(value: &str, max_chars: usize) -> String {
    value.chars().take(max_chars).collect()
}

fn is_sensitive_role(role: &str) -> bool {
    let lowered = role.to_ascii_lowercase();
    lowered == "password text"
        || lowered == "pin"
        || lowered == "secret"
        || lowered.contains("password")
}

/// Strip secrets, drop degenerate bounds, cap sizes, and force `trusted = false`.
pub fn sanitize_node(mut node: UiNode) -> UiNode {
    node.role = truncate_chars(node.role.trim(), MAX_ROLE_CHARS).to_ascii_lowercase();
    node.trusted = false;
    node.sensitive = node.sensitive || is_sensitive_role(&node.role);
    if node.sensitive {
        node.name.clear();
        node.actions.clear();
        node.filled = None;
    } else {
        node.name = truncate_chars(&node.name, MAX_TEXT_CHARS);
        node.actions = node
            .actions
            .into_iter()
            .map(|action| truncate_chars(action.trim(), MAX_ROLE_CHARS))
            .filter(|action| !action.is_empty())
            .take(MAX_ACTIONS)
            .collect();
    }
    if node.sensitive || node.role != "slider" || node.slider_percent.is_some_and(|v| v > 100) {
        node.slider_percent = None;
    }
    node.state = node
        .state
        .into_iter()
        .map(|state| truncate_chars(state.trim(), MAX_ROLE_CHARS).to_ascii_lowercase())
        .filter(|state| !state.is_empty())
        .take(MAX_STATES)
        .collect();
    node.bounds = node
        .bounds
        .filter(|bounds| bounds.width > 0 && bounds.height > 0);
    node
}

/// Live `zbus` AT-SPI client using direct `call_method` (no per-node proxy builds)
/// and persistent session/a11y D-Bus connections.
pub struct ZbusAtspiClient {
    session_bus_address: Option<String>,
    connections: Mutex<Option<(Connection, Connection)>>,
}

impl Default for ZbusAtspiClient {
    fn default() -> Self {
        Self::new()
    }
}

impl ZbusAtspiClient {
    pub fn new() -> Self {
        Self {
            session_bus_address: None,
            connections: Mutex::new(None),
        }
    }

    pub fn with_session_bus(address: Option<String>) -> Self {
        Self {
            session_bus_address: address,
            connections: Mutex::new(None),
        }
    }

    fn connect_pair(
        &self,
        end: Instant,
        cancel: &CancellationToken,
    ) -> Result<Option<(Connection, Connection)>, AtspiError> {
        let rem = remaining(end, cancel)?;
        let session_builder = match &self.session_bus_address {
            Some(addr) => Builder::address(addr.as_str())
                .map_err(|err| AtspiError::Unavailable(err.to_string()))?,
            None => Builder::session().map_err(|_| AtspiError::Disabled)?,
        };
        let session = session_builder
            .method_timeout(rem.min(PER_CALL_TIMEOUT))
            .build()
            .map_err(|_| AtspiError::Disabled)?;
        remaining(end, cancel)?;
        let a11y_addr: String = match session
            .call_method(Some(BUS_DEST), BUS_PATH, Some(BUS_IFACE), "GetAddress", &())
            .and_then(|msg| msg.body().deserialize())
        {
            Ok(addr) => addr,
            Err(_) => return Ok(None),
        };
        if a11y_addr.is_empty() {
            return Ok(None);
        }
        let rem = remaining(end, cancel)?;
        let a11y = Builder::address(a11y_addr.as_str())
            .map_err(|err| AtspiError::Unavailable(err.to_string()))?
            .method_timeout(rem.min(PER_CALL_TIMEOUT))
            .build()
            .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
        Ok(Some((session, a11y)))
    }
}

fn remaining(end: Instant, cancel: &CancellationToken) -> Result<Duration, AtspiError> {
    if cancel.is_cancelled() {
        return Err(AtspiError::Cancelled);
    }
    let now = Instant::now();
    if now >= end {
        return Err(AtspiError::Timeout);
    }
    Ok(end - now)
}

fn is_bounds_role(role: &str) -> bool {
    matches!(
        role,
        "window"
            | "dialog"
            | "frame"
            | "label"
            | "heading"
            | "button"
            | "toggle button"
            | "check box"
            | "radio button"
            | "combo box"
            | "entry"
            | "text"
            | "text box"
            | "password text"
            | "slider"
            | "spin button"
            | "menu"
            | "menu item"
            | "list item"
            | "scroll pane"
            | "viewport"
            | "link"
    )
}

fn is_clip_role(role: &str) -> bool {
    matches!(
        role,
        "window" | "dialog" | "frame" | "scroll pane" | "viewport" | "document web"
    )
}

fn is_leaf_role(role: &str) -> bool {
    matches!(
        role,
        "button"
            | "toggle button"
            | "check box"
            | "radio button"
            | "label"
            | "entry"
            | "text"
            | "text box"
            | "password text"
            | "slider"
            | "spin button"
            | "link"
            | "menu item"
            | "scroll bar"
    )
}

pub(crate) fn is_interactive_role(role: &str) -> bool {
    matches!(
        role,
        "button"
            | "push button"
            | "toggle button"
            | "check box"
            | "radio button"
            | "combo box"
            | "entry"
            | "text"
            | "text box"
            | "password text"
            | "slider"
            | "spin button"
            | "menu"
            | "menu item"
            | "check menu item"
            | "radio menu item"
            | "list item"
            | "link"
            | "page tab"
            | "tree item"
            | "table cell"
            | "list box"
            | "switch"
    )
}

fn should_read_state(role: &str, sensitive: bool) -> bool {
    sensitive || is_interactive_role(role)
}

fn should_read_filled(role: &str, sensitive: bool) -> bool {
    !sensitive && matches!(role, "entry" | "text" | "text box" | "document text")
}

fn call_text_filled(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<bool> {
    call_prop_i32(conn, dest, path, TEXT_IFACE, "CharacterCount", end, cancel)
        .ok()
        .map(|count| count > 0)
}

fn slider_percent(current: f64, minimum: f64, maximum: f64) -> Option<u8> {
    if !current.is_finite()
        || !minimum.is_finite()
        || !maximum.is_finite()
        || minimum >= maximum
        || !(maximum - minimum).is_finite()
        || current < minimum
        || current > maximum
    {
        return None;
    }
    let fraction = (current - minimum) / (maximum - minimum);
    fraction
        .is_finite()
        .then_some((fraction * 100.0).round() as u8)
}

fn call_slider_percent(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<u8> {
    let get = |prop: &str| -> Option<f64> {
        remaining(end, cancel).ok()?;
        let msg = conn
            .call_method(
                Some(dest),
                path,
                Some(PROPS_IFACE),
                "Get",
                &(VALUE_IFACE, prop),
            )
            .ok()?;
        let value: OwnedValue = msg.body().deserialize().ok()?;
        f64::try_from(value).ok()
    };
    slider_percent(
        get("CurrentValue")?,
        get("MinimumValue")?,
        get("MaximumValue")?,
    )
}

fn atspi_role_name(role_id: u32) -> String {
    let name = match role_id {
        0 => "invalid",
        1 => "accelerator label",
        2 => "alert",
        3 => "animation",
        4 => "arrow",
        5 => "calendar",
        6 => "canvas",
        7 => "check box",
        8 => "check menu item",
        9 => "color chooser",
        10 => "column header",
        11 => "combo box",
        12 => "date editor",
        13 => "desktop icon",
        14 => "desktop frame",
        15 => "dial",
        16 => "dialog",
        17 => "directory pane",
        18 => "drawing area",
        19 => "file chooser",
        20 => "filler",
        21 => "focus traversable",
        22 => "font chooser",
        23 => "frame",
        24 => "glass pane",
        25 => "html container",
        26 => "icon",
        27 => "image",
        28 => "internal frame",
        29 => "label",
        30 => "layered pane",
        31 => "list",
        32 => "list item",
        33 => "menu",
        34 => "menu bar",
        35 => "menu item",
        36 => "option pane",
        37 => "page tab",
        38 => "page tab list",
        39 => "panel",
        40 => "password text",
        41 => "popup menu",
        42 => "progress bar",
        43 => "button",
        44 => "radio button",
        45 => "radio menu item",
        46 => "root pane",
        47 => "row header",
        48 => "scroll bar",
        49 => "scroll pane",
        50 => "separator",
        51 => "slider",
        52 => "spin button",
        53 => "split pane",
        54 => "status bar",
        55 => "table",
        56 => "table cell",
        57 => "table column header",
        58 => "table row header",
        59 => "tearoff menu item",
        60 => "terminal",
        61 => "text",
        62 => "toggle button",
        63 => "tool bar",
        64 => "tool tip",
        65 => "tree",
        66 => "tree table",
        67 => "unknown",
        68 => "viewport",
        69 => "window",
        70 => "extended",
        71 => "header",
        72 => "footer",
        73 => "paragraph",
        74 => "ruler",
        75 => "application",
        76 => "autocomplete",
        77 => "editbar",
        78 => "embedded",
        79 => "entry",
        80 => "chart",
        81 => "caption",
        82 => "document frame",
        83 => "heading",
        84 => "page",
        85 => "section",
        86 => "redundant object",
        87 => "form",
        88 => "link",
        89 => "input method window",
        90 => "table row",
        91 => "tree item",
        92 => "document spreadsheet",
        93 => "document presentation",
        94 => "document text",
        95 => "document web",
        96 => "document email",
        97 => "comment",
        98 => "list box",
        99 => "grouping",
        100 => "image map",
        101 => "notification",
        102 => "info bar",
        103 => "level bar",
        104 => "title bar",
        105 => "block quote",
        106 => "audio",
        107 => "video",
        108 => "definition",
        109 => "article",
        110 => "landmark",
        111 => "log",
        112 => "marquee",
        113 => "math",
        114 => "rating",
        115 => "timer",
        116 => "static",
        117 => "math fraction",
        118 => "math root",
        119 => "subscript",
        120 => "superscript",
        121 => "description list",
        122 => "description term",
        123 => "description value",
        124 => "footnote",
        125 => "content deletion",
        126 => "content insertion",
        127 => "mark",
        128 => "suggestion",
        129 => "push button menu",
        130 => "switch",
        131 => "last defined",
        132 => "button",
        _ => "unknown",
    };
    name.to_owned()
}

fn needs_label_relation(role: &str) -> bool {
    matches!(
        role,
        "entry" | "text" | "text box" | "combo box" | "spin button" | "slider"
    )
}

fn decode_states(words: &[u32]) -> Vec<String> {
    // Exact bit positions from `/usr/include/at-spi-2.0/atspi/atspi-constants.h`.
    const BITS: [(usize, u32, &str); 13] = [
        (0, 1 << 1, "active"),
        (0, 1 << 4, "checked"),
        (0, 1 << 7, "editable"),
        (0, 1 << 8, "enabled"),
        (0, 1 << 11, "focusable"),
        (0, 1 << 12, "focused"),
        (0, 1 << 14, "horizontal"),
        (0, 1 << 16, "modal"),
        (0, 1 << 23, "selected"),
        (0, 1 << 24, "sensitive"),
        (0, 1 << 25, "showing"),
        (0, 1 << 29, "vertical"),
        (0, 1 << 30, "visible"),
    ];
    let mut out = Vec::new();
    for (word_index, mask, label) in BITS {
        if words.get(word_index).is_some_and(|word| word & mask != 0) {
            out.push(label.to_owned());
        }
    }
    out
}

fn role_from_id(role_id: u32) -> Option<String> {
    if role_id == 0 {
        return None;
    }
    let name = atspi_role_name(role_id);
    (name != "unknown").then_some(name)
}

fn call_role(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<String, AtspiError> {
    remaining(end, cancel)?;
    // Prefer numeric GetRole because GTK4 exposes ATSPI_ROLE_PASSWORD_TEXT (40)
    // via GetRole while returning generic "text box" from GetRoleName.
    if let Ok(msg) = conn.call_method(Some(dest), path, Some(ACCESSIBLE_IFACE), "GetRole", &())
        && let Ok(role_id) = msg.body().deserialize::<u32>()
        && let Some(role) = role_from_id(role_id)
    {
        return Ok(role);
    }
    remaining(end, cancel)?;
    let msg = conn
        .call_method(Some(dest), path, Some(ACCESSIBLE_IFACE), "GetRoleName", &())
        .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
    msg.body()
        .deserialize::<String>()
        .map(|role| role.trim().to_ascii_lowercase())
        .map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn call_prop_i32(
    conn: &Connection,
    dest: &str,
    path: &str,
    iface: &str,
    prop: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<i32, AtspiError> {
    remaining(end, cancel)?;
    let msg = conn
        .call_method(Some(dest), path, Some(PROPS_IFACE), "Get", &(iface, prop))
        .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
    let val: OwnedValue = msg
        .body()
        .deserialize()
        .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
    i32::try_from(val).map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn call_prop_string(
    conn: &Connection,
    dest: &str,
    path: &str,
    iface: &str,
    prop: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> String {
    if remaining(end, cancel).is_err() {
        return String::new();
    }
    let Ok(msg) = conn.call_method(Some(dest), path, Some(PROPS_IFACE), "Get", &(iface, prop))
    else {
        return String::new();
    };
    let Ok(val) = msg.body().deserialize::<OwnedValue>() else {
        return String::new();
    };
    String::try_from(val).unwrap_or_default()
}

fn call_child_at(
    conn: &Connection,
    dest: &str,
    path: &str,
    index: i32,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<(String, OwnedObjectPath), AtspiError> {
    remaining(end, cancel)?;
    let msg = conn
        .call_method(
            Some(dest),
            path,
            Some(ACCESSIBLE_IFACE),
            "GetChildAtIndex",
            &(index,),
        )
        .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
    msg.body()
        .deserialize()
        .map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn call_children(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Vec<(String, OwnedObjectPath)> {
    if remaining(end, cancel).is_err() {
        return Vec::new();
    }
    let Ok(msg) = conn.call_method(Some(dest), path, Some(ACCESSIBLE_IFACE), "GetChildren", &())
    else {
        return Vec::new();
    };
    msg.body()
        .deserialize::<Vec<(String, OwnedObjectPath)>>()
        .unwrap_or_default()
        .into_iter()
        .take(MAX_CHILDREN_PER_NODE)
        .collect()
}

fn call_state(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Vec<String> {
    if remaining(end, cancel).is_err() {
        return Vec::new();
    }
    let Ok(msg) = conn.call_method(Some(dest), path, Some(ACCESSIBLE_IFACE), "GetState", &())
    else {
        return Vec::new();
    };
    msg.body()
        .deserialize::<Vec<u32>>()
        .map(|words| decode_states(&words))
        .unwrap_or_default()
}

fn call_extents(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<NodeBounds> {
    remaining(end, cancel).ok()?;
    let msg = conn
        .call_method(
            Some(dest),
            path,
            Some(COMPONENT_IFACE),
            "GetExtents",
            &(ATSPI_COORD_TYPE_WINDOW,),
        )
        .ok()?;
    let (x, y, width, height): (i32, i32, i32, i32) = msg.body().deserialize().ok()?;
    (width > 0 && height > 0).then_some(NodeBounds {
        x,
        y,
        width,
        height,
    })
}

fn call_labelled_by(
    conn: &Connection,
    dest: &str,
    path: &str,
    label_names: &mut HashMap<(String, String), String>,
    end: Instant,
    cancel: &CancellationToken,
) -> String {
    if remaining(end, cancel).is_err() {
        return String::new();
    }
    let Ok(msg) = conn.call_method(
        Some(dest),
        path,
        Some(ACCESSIBLE_IFACE),
        "GetRelationSet",
        &(),
    ) else {
        return String::new();
    };
    let Ok(relations) = msg
        .body()
        .deserialize::<Vec<(u32, Vec<(String, OwnedObjectPath)>)>>()
    else {
        return String::new();
    };
    for (rel_type, targets) in relations {
        if rel_type != ATSPI_RELATION_LABELLED_BY {
            continue;
        }
        for (target_dest, target_path) in targets {
            let key = (target_dest.clone(), target_path.as_str().to_owned());
            if let Some(cached) = label_names.get(&key) {
                if !cached.is_empty() {
                    return cached.clone();
                }
                continue;
            }
            let name = call_prop_string(
                conn,
                &target_dest,
                target_path.as_str(),
                ACCESSIBLE_IFACE,
                "Name",
                end,
                cancel,
            );
            let trimmed = name.trim().to_owned();
            label_names.insert(key, trimmed.clone());
            if !trimmed.is_empty() {
                return trimmed;
            }
        }
    }
    String::new()
}

fn call_connection_pid(
    conn: &Connection,
    bus_name: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<u32> {
    remaining(end, cancel).ok()?;
    let msg = conn
        .call_method(
            Some(DBUS_DEST),
            DBUS_PATH,
            Some(DBUS_IFACE),
            "GetConnectionUnixProcessID",
            &(bus_name,),
        )
        .ok()?;
    msg.body().deserialize::<u32>().ok()
}

fn matches_app_with(
    expected_pid: Option<u32>,
    lookup_pid: impl FnOnce() -> Option<u32>,
    lookup_name: impl FnOnce() -> String,
    app_class: &str,
    title: &str,
) -> bool {
    if let Some(expected_pid) = expected_pid {
        return lookup_pid() == Some(expected_pid);
    }
    let name = lookup_name().to_ascii_lowercase();
    if name.is_empty() {
        return false;
    }
    let class_lower = app_class.to_ascii_lowercase();
    let title_lower = title.to_ascii_lowercase();
    (!class_lower.is_empty() && (class_lower.contains(&name) || name.contains(&class_lower)))
        || (!title_lower.is_empty() && (title_lower.contains(&name) || name.contains(&title_lower)))
}

fn matches_app(
    conn: &Connection,
    bus_name: &str,
    path: &str,
    window: &AtspiWindow,
    end: Instant,
    cancel: &CancellationToken,
) -> bool {
    matches_app_with(
        window.pid,
        || call_connection_pid(conn, bus_name, end, cancel),
        || call_prop_string(conn, bus_name, path, ACCESSIBLE_IFACE, "Name", end, cancel),
        &window.app_class,
        &window.title,
    )
}

type CacheRef = (String, OwnedObjectPath);
type CacheItemNew = (
    CacheRef,
    CacheRef,
    CacheRef,
    i32,
    i32,
    Vec<String>,
    String,
    u32,
    String,
    Vec<u32>,
);
type CacheItemOld = (
    CacheRef,
    CacheRef,
    CacheRef,
    Vec<CacheRef>,
    Vec<String>,
    String,
    u32,
    String,
    Vec<u32>,
);

#[derive(Debug, Clone)]
struct CachedItem {
    dest: String,
    path: String,
    parent_dest: String,
    parent_path: String,
    index: i32,
    child_count: i32,
    interfaces: Vec<String>,
    name: String,
    role: String,
    states: Vec<String>,
    child_refs: Option<Vec<(String, String)>>,
}

fn cache_children_map(items: &[CachedItem]) -> HashMap<(String, String), Vec<usize>> {
    let mut map: HashMap<(String, String), Vec<usize>> = HashMap::new();
    for (idx, item) in items.iter().enumerate() {
        map.entry((item.parent_dest.clone(), item.parent_path.clone()))
            .or_default()
            .push(idx);
    }
    for children in map.values_mut() {
        children.sort_by_key(|&idx| (items[idx].index.max(-1), idx));
    }
    map
}

fn cache_item_index(items: &[CachedItem]) -> HashMap<(&str, &str), usize> {
    let mut index = HashMap::with_capacity(items.len());
    for (idx, item) in items.iter().enumerate() {
        index.insert((item.dest.as_str(), item.path.as_str()), idx);
    }
    index
}

fn cache_child_indices(
    by_ref: &HashMap<(&str, &str), usize>,
    by_parent: &HashMap<(String, String), Vec<usize>>,
    item: &CachedItem,
) -> Vec<usize> {
    if let Some(refs) = &item.child_refs {
        return refs
            .iter()
            .filter_map(|(dest, path)| by_ref.get(&(dest.as_str(), path.as_str())).copied())
            .collect();
    }
    by_parent
        .get(&(item.dest.clone(), item.path.clone()))
        .cloned()
        .unwrap_or_default()
}

fn cache_tree_is_usable(
    items: &[CachedItem],
    root: &(String, String),
    end: Instant,
    cancel: &CancellationToken,
) -> bool {
    if items.len() > MAX_ATSPI_CACHE_ITEMS || remaining(end, cancel).is_err() {
        return false;
    }
    let by_ref = cache_item_index(items);
    let Some(&root_idx) = by_ref.get(&(root.0.as_str(), root.1.as_str())) else {
        return false;
    };
    let by_parent = cache_children_map(items);
    for item in items {
        if remaining(end, cancel).is_err() {
            return false;
        }
        if let Some(ref refs) = item.child_refs {
            for (dest, path) in refs {
                if !by_ref.contains_key(&(dest.as_str(), path.as_str())) {
                    return false;
                }
            }
        } else if item.child_count >= 0 {
            let count = by_parent
                .get(&(item.dest.clone(), item.path.clone()))
                .map_or(0, Vec::len);
            if count != item.child_count as usize {
                return false;
            }
        }
    }
    let mut visited = std::collections::HashSet::with_capacity(items.len());
    let mut stack = vec![root_idx];
    while let Some(idx) = stack.pop() {
        if remaining(end, cancel).is_err() {
            return false;
        }
        if !visited.insert(idx) {
            continue;
        }
        for child in cache_child_indices(&by_ref, &by_parent, &items[idx]) {
            stack.push(child);
        }
    }
    visited.len() == items.len()
}

fn cache_item_from_new(item: CacheItemNew) -> CachedItem {
    let (
        accessible,
        _application,
        parent,
        index,
        child_count,
        interfaces,
        name,
        role_id,
        _description,
        states,
    ) = item;
    CachedItem {
        dest: accessible.0,
        path: accessible.1.as_str().to_owned(),
        parent_dest: parent.0,
        parent_path: parent.1.as_str().to_owned(),
        index,
        child_count,
        interfaces,
        name,
        role: atspi_role_name(role_id),
        states: decode_states(&states),
        child_refs: None,
    }
}

fn cache_item_from_old(item: CacheItemOld) -> CachedItem {
    let (
        accessible,
        _application,
        parent,
        children,
        interfaces,
        name,
        role_id,
        _description,
        states,
    ) = item;
    let child_refs: Vec<(String, String)> = children
        .into_iter()
        .map(|(dest, path)| (dest, path.as_str().to_owned()))
        .collect();
    CachedItem {
        dest: accessible.0,
        path: accessible.1.as_str().to_owned(),
        parent_dest: parent.0,
        parent_path: parent.1.as_str().to_owned(),
        index: -1,
        child_count: child_refs.len() as i32,
        interfaces,
        name,
        role: atspi_role_name(role_id),
        states: decode_states(&states),
        child_refs: Some(child_refs),
    }
}

fn call_cache_items(
    conn: &Connection,
    dest: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<Vec<CachedItem>> {
    remaining(end, cancel).ok()?;
    let msg = conn
        .call_method(Some(dest), CACHE_PATH, Some(CACHE_IFACE), "GetItems", &())
        .ok()?;
    let body = msg.body();
    if let Ok(items) = body.deserialize::<Vec<CacheItemNew>>() {
        return Some(items.into_iter().map(cache_item_from_new).collect());
    }
    if let Ok(items) = body.deserialize::<Vec<CacheItemOld>>() {
        return Some(items.into_iter().map(cache_item_from_old).collect());
    }
    None
}

struct WalkCtx<'a> {
    conn: &'a Connection,
    end: Instant,
    cancel: &'a CancellationToken,
    label_names: HashMap<(String, String), String>,
    out: Vec<UiNode>,
}

fn walk_node(
    ctx: &mut WalkCtx<'_>,
    dest: &str,
    path: &str,
    prefetched_role: Option<String>,
    clip: Option<NodeBounds>,
    depth: usize,
) -> Result<(), AtspiError> {
    if depth > MAX_ATSPI_DEPTH || ctx.out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    remaining(ctx.end, ctx.cancel)?;
    let role_lower = match prefetched_role {
        Some(role) => role,
        None => call_role(ctx.conn, dest, path, ctx.end, ctx.cancel)?,
    };
    let sensitive = is_sensitive_role(&role_lower);
    let is_structural = matches!(role_lower.as_str(), "generic" | "panel" | "filler");

    let mut name = if sensitive || is_structural {
        String::new()
    } else {
        call_prop_string(
            ctx.conn,
            dest,
            path,
            ACCESSIBLE_IFACE,
            "Name",
            ctx.end,
            ctx.cancel,
        )
    };
    if !sensitive && role_lower == "label" && !name.is_empty() {
        ctx.label_names
            .insert((dest.to_owned(), path.to_owned()), name.trim().to_owned());
    }
    if !sensitive && name.is_empty() && needs_label_relation(&role_lower) {
        name = call_labelled_by(
            ctx.conn,
            dest,
            path,
            &mut ctx.label_names,
            ctx.end,
            ctx.cancel,
        );
    }

    let can_descend =
        !is_leaf_role(&role_lower) && depth < MAX_ATSPI_DEPTH && ctx.out.len() < MAX_ATSPI_NODES;
    // Fetch children before extents on structural containers so GTK4 `GtkScrolledWindow`
    // (which reports role "generic" with a direct "scroll bar" child) can clip descendants.
    let children_with_roles: Vec<(String, OwnedObjectPath, String)> =
        if can_descend && is_structural {
            call_children(ctx.conn, dest, path, ctx.end, ctx.cancel)
                .into_iter()
                .filter_map(|(child_dest, child_path)| {
                    let role = call_role(
                        ctx.conn,
                        &child_dest,
                        child_path.as_str(),
                        ctx.end,
                        ctx.cancel,
                    )
                    .ok()?;
                    Some((child_dest, child_path, role))
                })
                .collect()
        } else {
            Vec::new()
        };
    let is_scroll_container = is_structural
        && children_with_roles
            .iter()
            .any(|(_, _, child_role)| child_role == "scroll bar");

    let raw_bounds = if is_bounds_role(&role_lower) || is_scroll_container {
        call_extents(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let bounds = match (raw_bounds, clip) {
        (Some(b), Some(c)) => clip_bounds(b, c),
        (Some(b), None) => Some(b),
        (None, _) => None,
    };
    let next_clip = if is_clip_role(&role_lower) || is_scroll_container {
        bounds.or(clip)
    } else {
        clip
    };

    let state = if should_read_state(&role_lower, sensitive) {
        call_state(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        Vec::new()
    };
    let filled = if should_read_filled(&role_lower, sensitive) {
        call_text_filled(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let slider_percent = if role_lower == "slider" && !sensitive {
        call_slider_percent(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let actions = Vec::new();
    let emitted_role = if is_scroll_container {
        "scroll pane".to_owned()
    } else {
        role_lower.clone()
    };
    if !is_structural || is_scroll_container || !name.is_empty() {
        ctx.out.push(sanitize_node(UiNode {
            role: emitted_role,
            name,
            state,
            bounds,
            actions,
            sensitive,
            trusted: false,
            filled,
            slider_percent,
        }));
    }
    if !can_descend || ctx.out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    if is_structural {
        for (child_dest, child_path, child_role) in children_with_roles {
            if ctx.out.len() >= MAX_ATSPI_NODES {
                break;
            }
            remaining(ctx.end, ctx.cancel)?;
            let _ = walk_node(
                ctx,
                &child_dest,
                child_path.as_str(),
                Some(child_role),
                next_clip,
                depth + 1,
            );
        }
    } else {
        for (child_dest, child_path) in call_children(ctx.conn, dest, path, ctx.end, ctx.cancel) {
            if ctx.out.len() >= MAX_ATSPI_NODES {
                break;
            }
            remaining(ctx.end, ctx.cancel)?;
            let _ = walk_node(
                ctx,
                &child_dest,
                child_path.as_str(),
                None,
                next_clip,
                depth + 1,
            );
        }
    }
    Ok(())
}

fn walk_cache_node(
    ctx: &mut WalkCtx<'_>,
    items: &[CachedItem],
    by_ref: &HashMap<(&str, &str), usize>,
    by_parent: &HashMap<(String, String), Vec<usize>>,
    index: usize,
    clip: Option<NodeBounds>,
    depth: usize,
) -> Result<(), AtspiError> {
    if depth > MAX_ATSPI_DEPTH || ctx.out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    remaining(ctx.end, ctx.cancel)?;
    let item = &items[index];
    let role_lower = item.role.clone();
    let sensitive = is_sensitive_role(&role_lower);
    let is_structural = matches!(role_lower.as_str(), "generic" | "panel" | "filler");

    let mut name = if sensitive || is_structural {
        String::new()
    } else {
        item.name.clone()
    };
    if !sensitive && role_lower == "label" && !name.is_empty() {
        ctx.label_names.insert(
            (item.dest.clone(), item.path.clone()),
            name.trim().to_owned(),
        );
    }
    if !sensitive && name.is_empty() && needs_label_relation(&role_lower) {
        name = call_labelled_by(
            ctx.conn,
            &item.dest,
            &item.path,
            &mut ctx.label_names,
            ctx.end,
            ctx.cancel,
        );
    }

    let can_descend =
        !is_leaf_role(&role_lower) && depth < MAX_ATSPI_DEPTH && ctx.out.len() < MAX_ATSPI_NODES;
    let child_indices = if can_descend {
        cache_child_indices(by_ref, by_parent, item)
    } else {
        Vec::new()
    };
    let is_scroll_container = is_structural
        && child_indices
            .iter()
            .any(|&child_idx| items[child_idx].role == "scroll bar");

    let supports_component = item.interfaces.is_empty()
        || item
            .interfaces
            .iter()
            .any(|interface| interface == COMPONENT_IFACE);
    let raw_bounds = if (is_bounds_role(&role_lower) || is_scroll_container) && supports_component {
        call_extents(ctx.conn, &item.dest, &item.path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let bounds = match (raw_bounds, clip) {
        (Some(b), Some(c)) => clip_bounds(b, c),
        (Some(b), None) => Some(b),
        (None, _) => None,
    };
    let next_clip = if is_clip_role(&role_lower) || is_scroll_container {
        bounds.or(clip)
    } else {
        clip
    };

    let supports_text = item.interfaces.is_empty()
        || item
            .interfaces
            .iter()
            .any(|interface| interface == TEXT_IFACE);
    let filled = if should_read_filled(&role_lower, sensitive) && supports_text {
        call_text_filled(ctx.conn, &item.dest, &item.path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let slider_percent = if role_lower == "slider"
        && !sensitive
        && (item.interfaces.is_empty()
            || item
                .interfaces
                .iter()
                .any(|interface| interface == VALUE_IFACE))
    {
        call_slider_percent(ctx.conn, &item.dest, &item.path, ctx.end, ctx.cancel)
    } else {
        None
    };
    let emitted_role = if is_scroll_container {
        "scroll pane".to_owned()
    } else {
        role_lower.clone()
    };
    if !is_structural || is_scroll_container || !name.is_empty() {
        ctx.out.push(sanitize_node(UiNode {
            role: emitted_role,
            name,
            state: item.states.clone(),
            bounds,
            actions: Vec::new(),
            sensitive,
            trusted: false,
            filled,
            slider_percent,
        }));
    }
    if !can_descend || ctx.out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    for child_idx in child_indices {
        if ctx.out.len() >= MAX_ATSPI_NODES {
            break;
        }
        remaining(ctx.end, ctx.cancel)?;
        let _ = walk_cache_node(
            ctx,
            items,
            by_ref,
            by_parent,
            child_idx,
            next_clip,
            depth + 1,
        );
    }
    Ok(())
}

impl AtspiClient for ZbusAtspiClient {
    fn fetch_window_nodes(
        &self,
        window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Result<Option<Vec<UiNode>>, AtspiError> {
        let end = Instant::now() + deadline;
        remaining(end, cancel)?;
        let a11y = {
            let mut guard = self
                .connections
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if guard.is_none() {
                match self.connect_pair(end, cancel)? {
                    Some(pair) => *guard = Some(pair),
                    None => return Ok(None),
                }
            }
            guard
                .as_ref()
                .expect("connection pair initialized")
                .1
                .clone()
        };

        let app_count = match call_prop_i32(
            &a11y,
            REGISTRY_DEST,
            REGISTRY_ROOT,
            ACCESSIBLE_IFACE,
            "ChildCount",
            end,
            cancel,
        ) {
            Ok(count) => count.clamp(0, MAX_APPS),
            Err(err @ AtspiError::Unavailable(_)) => {
                // Bus may have restarted; drop cached connections and retry once if time remains.
                let mut guard = self
                    .connections
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                *guard = None;
                let Some(pair) = self.connect_pair(end, cancel)? else {
                    return Ok(None);
                };
                let retry_a11y = pair.1.clone();
                *guard = Some(pair);
                drop(guard);
                call_prop_i32(
                    &retry_a11y,
                    REGISTRY_DEST,
                    REGISTRY_ROOT,
                    ACCESSIBLE_IFACE,
                    "ChildCount",
                    end,
                    cancel,
                )
                .map_err(|_| err)?
                .clamp(0, MAX_APPS)
            }
            Err(err) => return Err(err),
        };
        let a11y = self
            .connections
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .as_ref()
            .map(|pair| pair.1.clone())
            .unwrap_or(a11y);
        let mut ctx = WalkCtx {
            conn: &a11y,
            end,
            cancel,
            label_names: HashMap::new(),
            out: Vec::new(),
        };
        for idx in 0..app_count {
            remaining(end, cancel)?;
            let Ok((app_dest, app_path)) =
                call_child_at(&a11y, REGISTRY_DEST, REGISTRY_ROOT, idx, end, cancel)
            else {
                continue;
            };
            if !matches_app(&a11y, &app_dest, app_path.as_str(), window, end, cancel) {
                continue;
            }
            let root_key = (app_dest.clone(), app_path.as_str().to_owned());
            let mut used_cache = false;
            if let Some(items) = call_cache_items(&a11y, &app_dest, end, cancel)
                && cache_tree_is_usable(&items, &root_key, end, cancel)
            {
                let by_ref = cache_item_index(&items);
                if let Some(&root_idx) = by_ref.get(&(root_key.0.as_str(), root_key.1.as_str())) {
                    let by_parent = cache_children_map(&items);
                    walk_cache_node(&mut ctx, &items, &by_ref, &by_parent, root_idx, None, 0)?;
                    used_cache = !ctx.out.is_empty();
                }
            }
            if !used_cache {
                walk_node(&mut ctx, &app_dest, app_path.as_str(), None, None, 0)?;
            }
            if !ctx.out.is_empty() {
                break;
            }
        }
        if ctx.out.is_empty() {
            return Ok(None);
        }
        Ok(Some(ctx.out))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gtk_state_bits_preserve_actionability_and_orientation() {
        assert_eq!(
            decode_states(&[(1 << 11) | (1 << 14) | (1 << 24) | (1 << 25) | (1 << 30)]),
            ["focusable", "horizontal", "sensitive", "showing", "visible"]
        );
        assert_eq!(
            decode_states(&[(1 << 16) | (1 << 29)]),
            ["modal", "vertical"]
        );
        assert!(decode_states(&[]).is_empty());
    }

    #[test]
    fn slider_range_readback_is_normalized_and_rejects_invalid_values() {
        assert_eq!(slider_percent(15.0, 10.0, 20.0), Some(50));
        assert_eq!(slider_percent(-2.0, -2.0, 3.0), Some(0));
        assert_eq!(slider_percent(3.0, -2.0, 3.0), Some(100));
        assert_eq!(slider_percent(99.0, 0.0, 10.0), None);
        assert_eq!(slider_percent(f64::NAN, 0.0, 10.0), None);
        assert_eq!(slider_percent(0.0, 0.0, 0.0), None);
        assert_eq!(slider_percent(0.0, -f64::MAX, f64::MAX), None);
    }

    fn cached(path: &str, parent: (&str, &str), child_count: i32, role: &str) -> CachedItem {
        CachedItem {
            dest: "app".to_owned(),
            path: path.to_owned(),
            parent_dest: parent.0.to_owned(),
            parent_path: parent.1.to_owned(),
            index: 0,
            child_count,
            interfaces: Vec::new(),
            name: String::new(),
            role: role.to_owned(),
            states: Vec::new(),
            child_refs: None,
        }
    }

    #[test]
    fn atspi_role_names_map_numeric_roles() {
        assert_eq!(atspi_role_name(43), "button");
        assert_eq!(atspi_role_name(32), "list item");
        assert_eq!(atspi_role_name(79), "entry");
        assert_eq!(atspi_role_name(49), "scroll pane");
        assert_eq!(atspi_role_name(69), "window");
        assert_eq!(atspi_role_name(132), "button");
        assert_eq!(atspi_role_name(999), "unknown");
        assert_eq!(role_from_id(40).as_deref(), Some("password text"));
        assert!(is_sensitive_role(&role_from_id(40).unwrap()));
        assert_eq!(role_from_id(0), None);
        assert_eq!(role_from_id(999), None);
    }

    #[test]
    fn state_is_read_only_for_interactive_or_sensitive_nodes() {
        assert!(should_read_state("button", false));
        assert!(should_read_state("text box", false));
        assert!(should_read_state("list item", false));
        assert!(should_read_state("label", true));
        assert!(!should_read_state("label", false));
        assert!(!should_read_state("window", false));
        assert!(!should_read_state("panel", false));
        assert!(!should_read_state("scroll pane", false));
    }

    #[test]
    fn filled_is_read_only_for_non_sensitive_text_roles() {
        assert!(should_read_filled("entry", false));
        assert!(should_read_filled("text", false));
        assert!(should_read_filled("text box", false));
        assert!(should_read_filled("document text", false));
        assert!(!should_read_filled("password text", false));
        assert!(!should_read_filled("entry", true));
        assert!(!should_read_filled("button", false));
        assert!(!should_read_filled("label", false));
    }

    #[test]
    fn cache_tree_requires_complete_children_and_root() {
        let end = Instant::now() + Duration::from_secs(5);
        let cancel = CancellationToken::new();
        let root = ("app".to_owned(), "/root".to_owned());
        let complete = vec![
            cached("/root", ("", ""), 1, "application"),
            cached("/window", ("app", "/root"), 1, "window"),
            cached("/button", ("app", "/window"), 0, "button"),
        ];
        assert!(cache_tree_is_usable(&complete, &root, end, &cancel));

        let lazy = vec![
            cached("/root", ("", ""), 5, "application"),
            cached("/window", ("app", "/root"), 3, "window"),
        ];
        assert!(!cache_tree_is_usable(&lazy, &root, end, &cancel));
        assert!(!cache_tree_is_usable(&complete[1..], &root, end, &cancel));
    }

    #[test]
    fn cache_tree_rejects_oversized_item_lists_and_respects_cancel() {
        let end = Instant::now() + Duration::from_secs(5);
        let cancel = CancellationToken::new();
        let root = ("app".to_owned(), "/root".to_owned());
        let count = MAX_ATSPI_CACHE_ITEMS + 1;
        let mut items = Vec::with_capacity(count);
        items.push(cached("/root", ("", ""), (count - 1) as i32, "application"));
        for idx in 1..count {
            items.push(cached(&format!("/n{idx}"), ("app", "/root"), 0, "button"));
        }
        assert!(
            !cache_tree_is_usable(&items, &root, end, &cancel),
            "oversized AT-SPI cache must fall back to bounded walk"
        );

        let complete = vec![
            cached("/root", ("", ""), 1, "application"),
            cached("/window", ("app", "/root"), 0, "window"),
        ];
        let cancelled = CancellationToken::new();
        cancelled.cancel();
        assert!(!cache_tree_is_usable(&complete, &root, end, &cancelled));
        let expired = Instant::now()
            .checked_sub(Duration::from_millis(1))
            .unwrap();
        assert!(!cache_tree_is_usable(&complete, &root, expired, &cancel));
    }

    #[test]
    fn matches_app_never_falls_back_to_substring_when_pid_is_present() {
        let name_called = std::cell::Cell::new(false);
        assert!(!matches_app_with(
            Some(123),
            || Some(456),
            || {
                name_called.set(true);
                "firefox".to_owned()
            },
            "firefox",
            "Firefox",
        ));
        assert!(!name_called.get());

        assert!(!matches_app_with(
            Some(123),
            || None,
            || {
                name_called.set(true);
                "firefox".to_owned()
            },
            "firefox",
            "Firefox",
        ));
        assert!(!name_called.get());

        assert!(matches_app_with(
            Some(123),
            || Some(123),
            || {
                name_called.set(true);
                String::new()
            },
            "other",
            "Other",
        ));
        assert!(!name_called.get());

        assert!(matches_app_with(
            None,
            || None,
            || "firefox".to_owned(),
            "firefox",
            "Window",
        ));
    }
}
