//! Timeout-bounded AT-SPI provider over D-Bus (`zbus` blocking API).
//!
//! All returned nodes are untrusted UI metadata: labels never grant trusted
//! side-effect authority, sensitive roles (`password text`, etc.) are stripped
//! before leaving this module, and missing/disabled/slow/empty buses fail
//! closed to `None` so callers fall back to vision without restarting apps.

use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use zbus::blocking::{Connection, Proxy, connection::Builder};
use zbus::zvariant::OwnedObjectPath;

use crate::input::CancellationToken;

/// Default total deadline for a single focused-window AT-SPI lookup.
pub const DEFAULT_ATSPI_DEADLINE: Duration = Duration::from_millis(150);
/// Default TTL for per-window node snapshots.
pub const DEFAULT_ATSPI_CACHE_TTL: Duration = Duration::from_millis(250);
/// Maximum nodes returned from any accessibility tree traversal.
pub const MAX_ATSPI_NODES: usize = 256;
/// Maximum recursion depth for accessibility tree traversal.
pub const MAX_ATSPI_DEPTH: usize = 16;

const MAX_APPS: i32 = 64;
const MAX_CHILDREN_PER_NODE: i32 = 64;
const MAX_ROLE_CHARS: usize = 64;
const MAX_TEXT_CHARS: usize = 256;
const MAX_STATES: usize = 32;
const MAX_ACTIONS: usize = 16;
const ATSPI_COORD_TYPE_WINDOW: u32 = 1;

const REGISTRY_DEST: &str = "org.a11y.atspi.Registry";
const REGISTRY_ROOT: &str = "/org/a11y/atspi/accessible/root";
const ACCESSIBLE_IFACE: &str = "org.a11y.atspi.Accessible";
const COMPONENT_IFACE: &str = "org.a11y.atspi.Component";
const ACTION_IFACE: &str = "org.a11y.atspi.Action";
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
    nodes: Vec<UiNode>,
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
                return Some(entry.nodes.clone());
            }
        }
        let started = Instant::now();
        let fetched = self.client.fetch_window_nodes(window, deadline, cancel);
        if cancel.is_cancelled() || started.elapsed() > deadline {
            return None;
        }
        let Ok(Some(raw_nodes)) = fetched else {
            return None;
        };
        let mut nodes: Vec<UiNode> = raw_nodes
            .into_iter()
            .take(MAX_ATSPI_NODES)
            .map(sanitize_node)
            .collect();
        if nodes.is_empty() {
            return None;
        }
        nodes.shrink_to_fit();
        let mut guard = self
            .cache
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *guard = Some(CacheEntry {
            window: window.clone(),
            stored_at: Instant::now(),
            nodes: nodes.clone(),
        });
        Some(nodes)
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

/// Live `zbus` AT-SPI client using explicit per-call `method_timeout`.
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
            | "link"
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

fn proxy<'a>(
    conn: &'a Connection,
    dest: &'a str,
    path: &'a str,
    iface: &'a str,
) -> Result<Proxy<'a>, AtspiError> {
    zbus::blocking::proxy::Builder::new(conn)
        .destination(dest)
        .and_then(|b| b.path(path))
        .and_then(|b| b.interface(iface))
        .map(|b| b.cache_properties(zbus::proxy::CacheProperties::No))
        .and_then(|b| b.build())
        .map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn child_count(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<i32, AtspiError> {
    remaining(end, cancel)?;
    let p = proxy(conn, dest, path, ACCESSIBLE_IFACE)?;
    p.get_property::<i32>("ChildCount")
        .map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn child_at(
    conn: &Connection,
    dest: &str,
    path: &str,
    index: i32,
    end: Instant,
    cancel: &CancellationToken,
) -> Result<(String, OwnedObjectPath), AtspiError> {
    remaining(end, cancel)?;
    let p = proxy(conn, dest, path, ACCESSIBLE_IFACE)?;
    p.call("GetChildAtIndex", &(index,))
        .map_err(|err| AtspiError::Unavailable(err.to_string()))
}

fn connection_pid(
    conn: &Connection,
    bus_name: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<u32> {
    remaining(end, cancel).ok()?;
    let p = proxy(
        conn,
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
    )
    .ok()?;
    p.call("GetConnectionUnixProcessID", &(bus_name,)).ok()
}

fn read_name(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> String {
    if remaining(end, cancel).is_err() {
        return String::new();
    }
    proxy(conn, dest, path, ACCESSIBLE_IFACE)
        .and_then(|p| {
            p.get_property::<String>("Name")
                .map_err(|err| AtspiError::Unavailable(err.to_string()))
        })
        .unwrap_or_default()
}

fn read_bounds(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Option<NodeBounds> {
    remaining(end, cancel).ok()?;
    let p = proxy(conn, dest, path, COMPONENT_IFACE).ok()?;
    let (x, y, width, height): (i32, i32, i32, i32) =
        p.call("GetExtents", &(ATSPI_COORD_TYPE_WINDOW,)).ok()?;
    (width > 0 && height > 0).then_some(NodeBounds {
        x,
        y,
        width,
        height,
    })
}

fn read_actions(
    conn: &Connection,
    dest: &str,
    path: &str,
    end: Instant,
    cancel: &CancellationToken,
) -> Vec<String> {
    if remaining(end, cancel).is_err() {
        return Vec::new();
    }
    proxy(conn, dest, path, ACTION_IFACE)
        .and_then(|p| {
            p.call::<_, _, Vec<(String, String, String)>>("GetActions", &())
                .map_err(|err| AtspiError::Unavailable(err.to_string()))
        })
        .map(|items| items.into_iter().map(|(name, _, _)| name).collect())
        .unwrap_or_default()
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
        && connection_pid(conn, bus_name, end, cancel) == Some(expected_pid)
    {
        return true;
    }
    let name = read_name(conn, bus_name, path, end, cancel).to_ascii_lowercase();
    if name.is_empty() {
        return false;
    }
    let class_lower = window.app_class.to_ascii_lowercase();
    let title_lower = window.title.to_ascii_lowercase();
    (!class_lower.is_empty() && (class_lower.contains(&name) || name.contains(&class_lower)))
        || (!title_lower.is_empty() && (title_lower.contains(&name) || name.contains(&title_lower)))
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

fn walk_node(
    conn: &Connection,
    dest: &str,
    path: &str,
    depth: usize,
    end: Instant,
    cancel: &CancellationToken,
    out: &mut Vec<UiNode>,
) -> Result<(), AtspiError> {
    if depth > MAX_ATSPI_DEPTH || out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    remaining(end, cancel)?;
    let acc = proxy(conn, dest, path, ACCESSIBLE_IFACE)?;
    let role: String = acc
        .call("GetRoleName", &())
        .map_err(|err| AtspiError::Unavailable(err.to_string()))?;
    let role_lower = role.trim().to_ascii_lowercase();
    let sensitive = is_sensitive_role(&role_lower);
    let is_structural = matches!(role_lower.as_str(), "generic" | "panel" | "filler");
    let name = if sensitive || is_structural {
        String::new()
    } else {
        acc.get_property::<String>("Name").unwrap_or_default()
    };
    let state = if sensitive || is_bounds_role(&role_lower) {
        acc.call::<_, _, Vec<u32>>("GetState", &())
            .map(|words| decode_states(&words))
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    let bounds = if is_bounds_role(&role_lower) {
        read_bounds(conn, dest, path, end, cancel)
    } else {
        None
    };
    let actions = if !sensitive && should_read_actions(&role_lower) {
        read_actions(conn, dest, path, end, cancel)
    } else {
        Vec::new()
    };
    if !is_structural || !name.is_empty() {
        out.push(sanitize_node(UiNode {
            role: role_lower.clone(),
            name,
            state,
            bounds,
            actions,
            sensitive,
            trusted: false,
        }));
    }
    if is_leaf_role(&role_lower) || depth == MAX_ATSPI_DEPTH || out.len() >= MAX_ATSPI_NODES {
        return Ok(());
    }
    remaining(end, cancel)?;
    let children: Vec<(String, OwnedObjectPath)> = acc
        .call::<_, _, Vec<(String, OwnedObjectPath)>>("GetChildren", &())
        .unwrap_or_default()
        .into_iter()
        .take(usize::try_from(MAX_CHILDREN_PER_NODE).unwrap_or(64))
        .collect();
    for (child_dest, child_path) in children {
        if out.len() >= MAX_ATSPI_NODES {
            break;
        }
        remaining(end, cancel)?;
        let _ = walk_node(
            conn,
            &child_dest,
            child_path.as_str(),
            depth + 1,
            end,
            cancel,
            out,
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
        let rem = remaining(end, cancel)?;
        let session_builder = match &self.session_bus_address {
            Some(addr) => Builder::address(addr.as_str())
                .map_err(|err| AtspiError::Unavailable(err.to_string()))?,
            None => Builder::session().map_err(|_| AtspiError::Disabled)?,
        };
        let session = session_builder
            .method_timeout(rem)
            .build()
            .map_err(|_| AtspiError::Disabled)?;
        let bus_proxy = proxy(&session, BUS_DEST, BUS_PATH, BUS_IFACE)?;
        remaining(end, cancel)?;
        let a11y_addr: String = match bus_proxy.call("GetAddress", &()) {
            Ok(addr) => addr,
            Err(_) => return Ok(None),
        };
        if a11y_addr.is_empty() {
            return Ok(None);
        }
        let rem = remaining(end, cancel)?;
        let a11y = Builder::address(a11y_addr.as_str())
            .map_err(|err| AtspiError::Unavailable(err.to_string()))?
            .method_timeout(rem)
            .build()
            .map_err(|err| AtspiError::Unavailable(err.to_string()))?;

        let app_count =
            child_count(&a11y, REGISTRY_DEST, REGISTRY_ROOT, end, cancel)?.clamp(0, MAX_APPS);
        let mut nodes = Vec::new();
        for idx in 0..app_count {
            remaining(end, cancel)?;
            let Ok((app_dest, app_path)) =
                child_at(&a11y, REGISTRY_DEST, REGISTRY_ROOT, idx, end, cancel)
            else {
                continue;
            };
            if !matches_app(&a11y, &app_dest, app_path.as_str(), window, end, cancel) {
                continue;
            }
            walk_node(
                &a11y,
                &app_dest,
                app_path.as_str(),
                0,
                end,
                cancel,
                &mut nodes,
            )?;
            if !nodes.is_empty() {
                break;
            }
        }
        if nodes.is_empty() {
            return Ok(None);
        }
        Ok(Some(nodes))
    }
}
