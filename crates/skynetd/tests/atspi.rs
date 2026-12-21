//! Task 13 tests for optional AT-SPI enrichment, timeouts, caching, and trust boundaries.

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;
use skynetd::accessibility::{
    AtspiClient, AtspiError, AtspiProvider, AtspiWindow, DEFAULT_ATSPI_DEADLINE, MAX_ATSPI_NODES,
    NodeBounds, UiNode, ZbusAtspiClient, clip_bounds, sanitize_node,
};
use skynetd::context::{CompositorState, ContextProvider};
use skynetd::input::CancellationToken;
use skynetd::server::{MAX_CONTEXT_ATSPI_BYTES, ServerConfig, bounded_atspi_context_json};
use skynetd::service::{DaemonService, ServiceConfig};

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
fn disabled_or_empty_result_is_negative_cached_within_ttl() {
    let calls = Arc::new(AtomicUsize::new(0));
    let provider = AtspiProvider::with_cache_ttl(
        Box::new(StaticClient {
            calls: calls.clone(),
            result: Ok(None),
        }),
        Duration::from_millis(250),
    );
    let win = fixture_window("0xempty", Some(42));
    assert!(
        provider
            .focused_nodes(&win, DEFAULT_ATSPI_DEADLINE)
            .is_none()
    );
    assert!(
        provider
            .focused_nodes(&win, DEFAULT_ATSPI_DEADLINE)
            .is_none()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 1);

    // Switching windows bypasses the negative cache immediately.
    let other = fixture_window("0xother", Some(43));
    assert!(
        provider
            .focused_nodes(&other, DEFAULT_ATSPI_DEADLINE)
            .is_none()
    );
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[test]
fn bounded_atspi_context_json_caps_size_and_forces_untrusted() {
    let nodes: Vec<UiNode> = (0..120)
        .map(|i| node("button", &format!("Action-{i}-{}", "x".repeat(120))))
        .collect();
    let value = bounded_atspi_context_json(&nodes, MAX_CONTEXT_ATSPI_BYTES);
    let encoded = serde_json::to_vec(&value).expect("serialize bounded atspi");
    assert!(
        encoded.len() <= MAX_CONTEXT_ATSPI_BYTES,
        "encoded {} bytes > {MAX_CONTEXT_ATSPI_BYTES}",
        encoded.len()
    );
    assert_eq!(value["provenance"], "untrusted_atspi");
    assert_eq!(value["truncated"], true);
    let arr = value["nodes"].as_array().expect("nodes array");
    assert!(!arr.is_empty());
    assert!(arr.iter().all(|item| item["trusted"] == false));
}

struct FakeCompositor {
    state: CompositorState,
}

impl ContextProvider for FakeCompositor {
    fn snapshot(&self) -> Result<CompositorState, String> {
        Ok(self.state.clone())
    }
}

#[test]
fn daemon_context_get_attaches_untrusted_atspi_and_passes_window_pid() {
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::UnixStream;

    struct CaptureWindowClient {
        last_pid: Arc<std::sync::Mutex<Option<u32>>>,
    }
    impl AtspiClient for CaptureWindowClient {
        fn fetch_window_nodes(
            &self,
            window: &AtspiWindow,
            _deadline: Duration,
            _cancel: &CancellationToken,
        ) -> Result<Option<Vec<UiNode>>, AtspiError> {
            *self.last_pid.lock().unwrap() = window.pid;
            Ok(Some(vec![node("button", "Send")]))
        }
    }

    let state = CompositorState::from_hyprctl_with_active(
        r#"[{"address":"0x123","mapped":true,"hidden":false,"at":[0,0],"size":[800,600],"workspace":{"id":1,"name":"1"},"floating":false,"monitor":0,"class":"dev.skynet.fixture","title":"Fixture","fullscreen":0,"focusHistoryID":0,"pid":9876}]"#,
        r#"[{"id":0,"name":"HEADLESS-1","width":1920,"height":1080,"x":0,"y":0,"scale":1.0,"transform":0,"focused":true,"disabled":false,"activeWorkspace":{"id":1,"name":"1"}}]"#,
        None,
        Some(r#"{"address":"0x123","class":"dev.skynet.fixture","title":"Fixture","workspace":{"id":1,"name":"1"}}"#),
    )
    .expect("parse state");

    let dir = std::env::temp_dir().join(format!("skynet-atspi-svc-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("create temp dir");
    let sock = dir.join("daemon.sock");
    let last_pid = Arc::new(std::sync::Mutex::new(None));
    let mut cfg = ServiceConfig::new(&sock);
    cfg.journal_dir = Some(dir.join("journal"));
    cfg.server = ServerConfig {
        context_provider: Some(Arc::new(FakeCompositor { state })),
        atspi_provider: Some(Arc::new(AtspiProvider::new(Box::new(
            CaptureWindowClient {
                last_pid: last_pid.clone(),
            },
        )))),
        ..ServerConfig::default()
    };
    let service = DaemonService::start(cfg).expect("start service");
    service.handle().authorize_session_start();
    let serve_copy = service.clone();
    let thread = thread::spawn(move || serve_copy.serve());
    thread::sleep(Duration::from_millis(50));

    let mut stream = UnixStream::connect(&sock).expect("connect daemon");
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .expect("set timeout");
    let mut reader = BufReader::new(stream.try_clone().expect("clone stream"));
    let mut send = |id: &str, op: &str, handle: Option<&str>| -> serde_json::Value {
        let req = json!({
            "id": id,
            "op": op,
            "session_handle": handle,
            "payload": {},
        });
        writeln!(stream, "{req}").expect("write request");
        stream.flush().expect("flush request");
        let mut line = String::new();
        reader.read_line(&mut line).expect("read response");
        serde_json::from_str(&line).expect("parse response")
    };
    let start = send("s1", "session.start", None);
    let session_id = start["result"]["handle"]["id"]
        .as_str()
        .expect("session id")
        .to_owned();
    let ctx = send("c1", "context.get", Some(&session_id));
    service.stop();
    let _ = thread.join();
    let _ = std::fs::remove_dir_all(&dir);

    assert_eq!(ctx["ok"], true, "unexpected context.get error: {ctx}");
    assert_eq!(*last_pid.lock().unwrap(), Some(9876));
    assert_eq!(ctx["result"]["atspi"]["provenance"], "untrusted_atspi");
    assert_eq!(ctx["result"]["atspi"]["nodes"][0]["name"], "Send");
    assert_eq!(ctx["result"]["atspi"]["nodes"][0]["trusted"], false);
}

#[test]
fn clip_bounds_intersects_partially_and_drops_offscreen_nodes() {
    let viewport = NodeBounds {
        x: 12,
        y: 104,
        width: 855,
        height: 96,
    };
    assert_eq!(
        clip_bounds(
            NodeBounds {
                x: 12,
                y: 104,
                width: 855,
                height: 34,
            },
            viewport,
        ),
        Some(NodeBounds {
            x: 12,
            y: 104,
            width: 855,
            height: 34,
        })
    );
    assert_eq!(
        clip_bounds(
            NodeBounds {
                x: 12,
                y: 180,
                width: 855,
                height: 34,
            },
            viewport,
        ),
        Some(NodeBounds {
            x: 12,
            y: 180,
            width: 855,
            height: 20,
        })
    );
    assert_eq!(
        clip_bounds(
            NodeBounds {
                x: 12,
                y: 218,
                width: 855,
                height: 34,
            },
            viewport,
        ),
        None
    );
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
    assert!(
        nodes
            .iter()
            .any(|item| item.role == "scroll pane" && item.bounds.is_some_and(|b| b.height == 96))
    );
    assert!(
        nodes
            .iter()
            .any(|item| item.name == "item-1" && item.bounds.is_some())
    );
    assert!(
        nodes
            .iter()
            .any(|item| item.name == "item-12" && item.bounds.is_none()),
        "scrolled-out item-12 must not report clickable bounds"
    );
    assert!(
        nodes
            .iter()
            .any(|item| item.role == "slider" && item.name == "Slider:" && item.bounds.is_some()),
        "slider must resolve its LabelledBy relation and bounds"
    );
    for field_label in ["To", "Subject", "Body"] {
        assert!(
            nodes.iter().any(|item| item.role == "text box"
                && item.name == field_label
                && item.bounds.is_some()),
            "GTK4 Entry '{field_label}' must resolve LabelledBy name and bounds"
        );
    }
}
