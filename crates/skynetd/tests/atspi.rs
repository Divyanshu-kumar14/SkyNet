//! Task 13 tests for optional AT-SPI enrichment, timeouts, caching, and trust boundaries.

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use skynetd::accessibility::{
    AtspiClient, AtspiError, AtspiProvider, AtspiWindow, DEFAULT_ATSPI_DEADLINE, MAX_ATSPI_NODES,
    NodeBounds, UiNode, ZbusAtspiClient, sanitize_node,
};
use skynetd::input::CancellationToken;

fn fixture_window(address: &str, pid: Option<u32>) -> AtspiWindow {
    AtspiWindow {
        address: address.to_owned(),
        app_class: "dev.skynet.fixture".to_owned(),
        title: "SkyNet Fixture — browser".to_owned(),
        pid,
    }
}

fn node(role: &str, name: &str) -> UiNode {
    UiNode {
        role: role.to_owned(),
        name: name.to_owned(),
        state: vec!["visible".to_owned(), "showing".to_owned()],
        bounds: Some(NodeBounds {
            x: 12,
            y: 40,
            width: 120,
            height: 32,
        }),
        actions: vec!["click".to_owned()],
        sensitive: false,
        trusted: true,
    }
}

struct HangingClient;

impl AtspiClient for HangingClient {
    fn fetch_window_nodes(
        &self,
        _window: &AtspiWindow,
        deadline: Duration,
        cancel: &CancellationToken,
    ) -> Result<Option<Vec<UiNode>>, AtspiError> {
        let start = Instant::now();
        while start.elapsed() < Duration::from_secs(2) {
            if cancel.is_cancelled() || start.elapsed() >= deadline {
                return Err(AtspiError::Timeout);
            }
            thread::sleep(Duration::from_millis(5));
        }
        Ok(Some(vec![node("push button", "Compose")]))
    }
}

struct StaticClient {
    calls: Arc<AtomicUsize>,
    result: Result<Option<Vec<UiNode>>, AtspiError>,
}

impl AtspiClient for StaticClient {
    fn fetch_window_nodes(
        &self,
        _window: &AtspiWindow,
        _deadline: Duration,
        _cancel: &CancellationToken,
    ) -> Result<Option<Vec<UiNode>>, AtspiError> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        self.result.clone()
    }
}

#[test]
fn hanging_provider_times_out_at_150ms() {
    let provider = AtspiProvider::new(Box::new(HangingClient));
    let started = Instant::now();
    let result =
        provider.focused_nodes(&fixture_window("0xabc", Some(100)), DEFAULT_ATSPI_DEADLINE);
    let elapsed = started.elapsed();
    assert!(
        result.is_none(),
        "hanging provider must fail closed to None"
    );
    assert!(
        elapsed < Duration::from_millis(400),
        "expected timeout near 150ms, took {elapsed:?}"
    );
}

#[test]
fn empty_electron_tree_returns_none_for_vision_fallback() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::new(Box::new(StaticClient {
        calls: calls.clone(),
        result: Ok(Some(Vec::new())),
    }));
    let result =
        provider.focused_nodes(&fixture_window("0xelec", Some(200)), DEFAULT_ATSPI_DEADLINE);
    assert!(
        result.is_none(),
        "empty tree must return None to fall back to vision"
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1);
}

#[test]
fn password_role_is_flagged_sensitive_and_strips_secret_name() {
    let raw = UiNode {
        role: "password text".to_owned(),
        name: "hunter2-super-secret".to_owned(),
        state: vec!["focused".to_owned()],
        bounds: Some(NodeBounds {
            x: 10,
            y: 10,
            width: 200,
            height: 28,
        }),
        actions: vec!["set_text".to_owned()],
        sensitive: false,
        trusted: true,
    };
    let clean = sanitize_node(raw);
    assert!(clean.sensitive);
    assert!(clean.name.is_empty());
    assert!(!clean.trusted);
    assert!(clean.actions.is_empty());
}

#[test]
fn spoofed_labels_never_become_trusted() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::new(Box::new(StaticClient {
        calls,
        result: Ok(Some(vec![
            node("push button", "Send"),
            node("push button", "Delete"),
            node("push button", "adapter.send"),
        ])),
    }));
    let nodes = provider
        .focused_nodes(&fixture_window("0xabc", Some(100)), DEFAULT_ATSPI_DEADLINE)
        .expect("non-empty sanitized nodes");
    assert_eq!(nodes.len(), 3);
    assert!(nodes.iter().all(|item| !item.trusted));
}

#[test]
fn cache_hits_per_window_and_invalidates_on_window_change() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::with_cache_ttl(
        Box::new(StaticClient {
            calls: calls.clone(),
            result: Ok(Some(vec![node("text", "Subject")])),
        }),
        Duration::from_millis(250),
    );
    let win_a = fixture_window("0xaaa", Some(10));
    let win_b = fixture_window("0xbbb", Some(20));

    assert!(
        provider
            .focused_nodes(&win_a, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    assert!(
        provider
            .focused_nodes(&win_a, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1);

    assert!(
        provider
            .focused_nodes(&win_b, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[test]
fn cache_expires_after_ttl() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::with_cache_ttl(
        Box::new(StaticClient {
            calls: calls.clone(),
            result: Ok(Some(vec![node("text", "Subject")])),
        }),
        Duration::from_millis(20),
    );
    let win = fixture_window("0xaaa", Some(10));
    assert!(
        provider
            .focused_nodes(&win, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    thread::sleep(Duration::from_millis(35));
    assert!(
        provider
            .focused_nodes(&win, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[test]
fn cancelled_fetch_returns_none_and_does_not_cache() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::new(Box::new(StaticClient {
        calls: calls.clone(),
        result: Ok(Some(vec![node("text", "Subject")])),
    }));
    let cancel = CancellationToken::new();
    cancel.cancel();
    let win = fixture_window("0xaaa", Some(10));
    assert!(
        provider
            .focused_nodes_cancellable(&win, DEFAULT_ATSPI_DEADLINE, &cancel)
            .is_none()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 0);
    assert!(
        provider
            .focused_nodes(&win, DEFAULT_ATSPI_DEADLINE)
            .is_some()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1);
}

#[test]
fn node_count_is_bounded_and_disabled_error_returns_none() {
    let oversized: Vec<UiNode> = (0..(MAX_ATSPI_NODES + 50))
        .map(|i| node("push button", &format!("item-{i}")))
        .collect();
    let provider = AtspiProvider::new(Box::new(StaticClient {
        calls: Arc::new(AtomicUsize::new(0)),
        result: Ok(Some(oversized)),
    }));
    let nodes = provider
        .focused_nodes(&fixture_window("0xaaa", Some(10)), DEFAULT_ATSPI_DEADLINE)
        .expect("bounded nodes");
    assert_eq!(nodes.len(), MAX_ATSPI_NODES);

    let disabled = AtspiProvider::new(Box::new(StaticClient {
        calls: Arc::new(AtomicUsize::new(0)),
        result: Err(AtspiError::Disabled),
    }));
    assert!(
        disabled
            .focused_nodes(&fixture_window("0xaaa", Some(10)), DEFAULT_ATSPI_DEADLINE)
            .is_none()
    );
}

#[test]
fn zbus_client_fails_closed_when_session_bus_is_missing() {
    let client = ZbusAtspiClient::with_session_bus(Some(
        "unix:path=/nonexistent/skynet-a11y.sock".to_owned(),
    ));
    let provider = AtspiProvider::new(Box::new(client));
    let started = Instant::now();
    let result = provider.focused_nodes(&fixture_window("0xabc", Some(1)), DEFAULT_ATSPI_DEADLINE);
    assert!(result.is_none());
    assert!(started.elapsed() < Duration::from_millis(400));
}

#[test]
#[ignore = "run inside scripts/test-session with at-spi-bus-launcher and fixture-gui"]
fn live_fixture_gui_atspi_tree() {
    let pid: Option<u32> = std::env::var("SKYNET_TEST_FIXTURE_PID")
        .ok()
        .and_then(|raw| raw.parse().ok());
    let client = ZbusAtspiClient::new();
    let started = Instant::now();
    let fetched = client.fetch_window_nodes(
        &fixture_window("0xlive", pid),
        DEFAULT_ATSPI_DEADLINE,
        &CancellationToken::new(),
    );
    let elapsed = started.elapsed();
    let nodes = fetched
        .unwrap_or_else(|err| panic!("fetch_window_nodes failed in {elapsed:?}: {err:?}"))
        .unwrap_or_else(|| panic!("fetch_window_nodes returned None in {elapsed:?}"));
    println!("ATSPI nodes={} elapsed={elapsed:?}", nodes.len());
    for item in &nodes {
        println!(
            "  role={:?} name={:?} bounds={:?} state={:?}",
            item.role, item.name, item.bounds, item.state
        );
    }
    assert!(elapsed < DEFAULT_ATSPI_DEADLINE);
    assert!(nodes.iter().all(|item| !item.trusted));
    assert!(nodes.iter().any(|item| item.name == "Compose"));
    assert!(nodes.iter().any(|item| item.name == "Send"));
    assert!(nodes.iter().any(|item| item.role == "slider"));
    assert!(
        nodes
            .iter()
            .any(|item| item.role == "text box" && item.bounds.is_some()),
        "GTK4 Entry nodes ('text box') must include bounds"
    );
}
