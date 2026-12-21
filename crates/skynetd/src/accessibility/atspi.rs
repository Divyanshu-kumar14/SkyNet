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
const ACTION_IFACE: &str = "org.a11y.atspi.Action";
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
        let started = Instant::now();
        let fetched = self.client.fetch_window_nodes(window, deadline, cancel);
        if cancel.is_cancelled() || matches!(fetched, Err(AtspiError::Cancelled)) {
            return None;
        }
        let result = if started.elapsed() > deadline {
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
        };
        let mut guard = self
            .cache
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *guard = Some(CacheEntry {
            window: window.clone(),
            stored_at: Instant::now(),
            nodes: result.clone(),
        });
        result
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

/// Live `zbus` AT-SPI client using direct `call_method` (no per-node proxy builds).
pub struct ZbusAtspiClient {
    session_bus_address: Option<String>,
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
        }
    }

    pub fn with_session_bus(address: Option<String>) -> Self {
        Self {
            session_bus_address: address,
        }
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

fn should_read_actions(role: &str) -> bool {
    matches!(
        role,
        "button"
            | "toggle button"
            | "check box"
            | "radio button"
            | "combo box"
            | "entry"
            | "text"
            | "text box"
            | "slider"
            | "spin button"
            | "menu"
            | "menu item"
            | "list item"
            | "link"
    )
}

fn needs_label_relation(role: &str) -> bool {
    matches!(
        role,
        "entry" | "text" | "text box" | "combo box" | "spin button" | "slider"
    )
}

fn decode_states(words: &[u32]) -> Vec<String> {
    // Exact bit positions from `/usr/include/at-spi-2.0/atspi/atspi-constants.h`.
    const BITS: [(usize, u32, &str); 9] = [
        (0, 1 << 1, "active"),
        (0, 1 << 4, "checked"),
        (0, 1 << 7, "editable"),
        (0, 1 << 8, "enabled"),
        (0, 1 << 11, "focusable"),
        (0, 1 << 12, "focused"),
        (0, 1 << 23, "selected"),
        (0, 1 << 25, "showing"),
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

fn call_role(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<String, AtspiError> {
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

fn call_actions(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Vec<String> {
    if remaining(end, cancel).is_err() {
        return Vec::new();
    }
    let Ok(msg) = conn.call_method(Some(dest), path, Some(ACTION_IFACE), "GetActions", &()) else {
        return Vec::new();
    };
    msg.body()
        .deserialize::<Vec<(String, String, String)>>()
        .map(|items| items.into_iter().map(|(name, _, _)| name).collect())
        .unwrap_or_default()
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

fn matches_app(
    conn: &Connection,
    bus_name: &str,
    path: &str,
    window: &AtspiWindow,
    end: Instant,
    cancel: &CancellationToken,
) -> bool {
    if let Some(expected_pid) = window.pid
        && call_connection_pid(conn, bus_name, end, cancel) == Some(expected_pid)
    {
        return true;
    }
    let name = call_prop_string(conn, bus_name, path, ACCESSIBLE_IFACE, "Name", end, cancel)
        .to_ascii_lowercase();
    if name.is_empty() {
        return false;
    }
    let class_lower = window.app_class.to_ascii_lowercase();
    let title_lower = window.title.to_ascii_lowercase();
    (!class_lower.is_empty() && (class_lower.contains(&name) || name.contains(&class_lower)))
        || (!title_lower.is_empty() && (title_lower.contains(&name) || name.contains(&title_lower)))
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

    let state = if sensitive || is_bounds_role(&role_lower) || is_scroll_container {
        call_state(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        Vec::new()
    };
    let actions = if !sensitive && should_read_actions(&role_lower) {
        call_actions(ctx.conn, dest, path, ctx.end, ctx.cancel)
    } else {
        Vec::new()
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
            state,
            bounds,
            actions,
            sensitive,
            trusted: false,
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

impl AtspiClient for ZbusAtspiClient {
    fn fetch_window_nodes(
        &self,
        window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Result<Option<Vec<UiNode>>, AtspiError> {
        let end = Instant::now() + deadline;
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

        let app_count = call_prop_i32(
            &a11y,
            REGISTRY_DEST,
            REGISTRY_ROOT,
            ACCESSIBLE_IFACE,
            "ChildCount",
            end,
            cancel,
        )?
        .clamp(0, MAX_APPS);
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
            walk_node(&mut ctx, &app_dest, app_path.as_str(), None, None, 0)?;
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
