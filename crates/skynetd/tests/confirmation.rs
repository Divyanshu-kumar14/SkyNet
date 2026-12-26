//! Daemon protocol, confirmation, session, and descriptor-ownership tests.

use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::os::fd::OwnedFd;
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use rustix::fs::{SealFlags, fcntl_get_seals};
use serde_json::{Value, json};
use skynet_protocol::{
    ActionProposal, ApprovalCapability, BudgetSnapshot, ConfirmReason, Effect, ErrorCode,
    MAX_FRAME_BYTES, ObservationState, PolicyConfig, PolicyContext, PolicyDecision, Response,
    SessionBudget, SessionMode, Target, TargetKind, TrustedAdapter, canonical::action_hash,
    sha256_hex,
};
use skynetd::confirmation::{
    ConfirmationBroker, ConfirmationError, ConfirmationOutcome, SurfaceLauncher,
};
use skynetd::server::{
    DaemonHandle, DaemonServer, FrameReadError, FrameReader, IncomingFrame, ServerConfig,
    write_frame,
};

static TEST_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Run a process-global `/proc/self/fd` test in a dedicated child test process
/// so other tests in this binary cannot perturb the descriptor count.
fn isolate_fd_test(name: &str) -> bool {
    if std::env::var_os("SKYNET_ISOLATED_FD_TEST").is_some() {
        return false;
    }
    let executable = std::env::current_exe().expect("current test executable");
    let status = Command::new(executable)
        .args(["--exact", name, "--nocapture"])
        .env("SKYNET_ISOLATED_FD_TEST", "1")
        .status()
        .expect("spawn isolated fd test");
    assert!(status.success(), "isolated fd test {name} failed");
    true
}

fn fresh_dir(name: &str) -> PathBuf {
    let path = std::env::temp_dir().join(format!(
        "skynetd-test-{}-{}-{}",
        std::process::id(),
        TEST_COUNTER.fetch_add(1, Ordering::Relaxed),
        name
    ));
    let _ = fs::remove_dir_all(&path);
    fs::create_dir_all(&path).expect("create test dir");
    path
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn actor_launcher(decision_file: &Path, fault: &str) -> SurfaceLauncher {
    let script = repo_root().join("tests/isolation/input_actor.py");
    SurfaceLauncher::new("python3")
        .arg(script.as_os_str().to_owned())
        .arg("--surface-fd")
        .arg("3")
        .arg("--decision-file")
        .arg(decision_file.as_os_str().to_owned())
        .arg("--fault")
        .arg(fault)
}

fn effective_uid() -> u32 {
    fs::metadata("/proc/self")
        .map(|metadata| metadata.uid())
        .expect("/proc/self")
}

fn target() -> Target {
    Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 8123,
    }
}

fn action_target_value() -> Value {
    json!({"kind": "window", "address": "0xabc", "observation_seq": 8123})
}

fn valid_action_value() -> Value {
    let raw = fs::read_to_string(repo_root().join("proto/fixtures/valid-action.json"))
        .expect("valid-action fixture");
    serde_json::from_str(&raw).expect("valid action JSON")
}

fn valid_proposal() -> ActionProposal {
    skynet_protocol::wire::validate_action_value(&valid_action_value()).expect("valid proposal")
}

fn wait_action_value() -> Value {
    json!({
        "v": 1,
        "id": "w1",
        "action": "wait",
        "target": action_target_value(),
        "ms": 10,
        "effect": "unknown",
        "timeout_ms": 1000
    })
}

fn click_action_value() -> Value {
    valid_action_value()
}

struct TestServer {
    dir: PathBuf,
    socket: PathBuf,
    handle: DaemonHandle,
    accept_thread: Option<JoinHandle<()>>,
}

impl TestServer {
    fn start(name: &str, config: ServerConfig, accept_count: usize) -> Self {
        let dir = fresh_dir(name);
        let socket = dir.join("daemon.sock");
        let server = DaemonServer::bind(&socket, config).expect("bind server");
        let handle = server.handle();
        let accept_thread = thread::spawn(move || {
            let mut connections = Vec::new();
            for _ in 0..accept_count {
                connections.push(server.accept_spawn().expect("accept connection"));
            }
            for connection in connections {
                let _ = connection.join();
            }
        });
        Self {
            dir,
            socket,
            handle,
            accept_thread: Some(accept_thread),
        }
    }

    fn connect(&self) -> TestClient {
        TestClient::connect(&self.socket).expect("connect client")
    }

    fn finish(mut self) {
        if let Some(thread) = self.accept_thread.take() {
            thread.join().expect("server thread");
        }
        let _ = fs::remove_dir_all(&self.dir);
    }
}

impl Drop for TestServer {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

struct TestClient {
    stream: UnixStream,
    reader: FrameReader,
    next_id: u64,
}

impl TestClient {
    fn connect(path: &Path) -> io::Result<Self> {
        let stream = UnixStream::connect(path)?;
        Ok(Self {
            stream,
            reader: FrameReader::new(),
            next_id: 1,
        })
    }

    fn next_id(&mut self) -> String {
        let id = format!("r{}", self.next_id);
        self.next_id += 1;
        id
    }

    fn send_value(&self, value: &Value) -> io::Result<()> {
        write_frame(&self.stream, value, None).map_err(|error| io::Error::other(error.message))
    }

    fn send_line(&mut self, line: &[u8]) -> io::Result<()> {
        let mut writer = &self.stream;
        writer.write_all(line)?;
        writer.write_all(b"\n")?;
        writer.flush()
    }

    fn read_frame(&mut self) -> Result<IncomingFrame, FrameReadError> {
        match self.reader.read(&self.stream) {
            Ok(Some(frame)) => Ok(frame),
            Ok(None) => Err(FrameReadError::Eof),
            Err(error) => Err(error),
        }
    }

    fn send_request_value(
        &mut self,
        value: &Value,
    ) -> Result<(Response, Vec<OwnedFd>), FrameReadError> {
        self.send_value(value).map_err(FrameReadError::Io)?;
        let frame = self.read_frame()?;
        let response: Response =
            serde_json::from_value(frame.value).expect("response decodes as Response");
        Ok((response, frame.fds))
    }

    fn request(&mut self, op: &str, handle: Option<&str>, payload: Value) -> Response {
        let id = self.next_id();
        let value = json!({
            "id": id,
            "op": op,
            "session_handle": handle,
            "payload": payload,
        });
        let (response, fds) = self.send_request_value(&value).expect("request round trip");
        drop(fds);
        assert_eq!(response.id, id, "response id matches request");
        response
    }

    fn request_with_fds(
        &mut self,
        op: &str,
        handle: Option<&str>,
        payload: Value,
    ) -> (Response, Vec<OwnedFd>) {
        let id = self.next_id();
        let value = json!({
            "id": id,
            "op": op,
            "session_handle": handle,
            "payload": payload,
        });
        let (response, fds) = self.send_request_value(&value).expect("request round trip");
        assert_eq!(response.id, id, "response id matches request");
        (response, fds)
    }

    fn request_with_id(
        &mut self,
        id: &str,
        op: &str,
        handle: Option<&str>,
        payload: Value,
    ) -> Response {
        let value = json!({
            "id": id,
            "op": op,
            "session_handle": handle,
            "payload": payload,
        });
        let (response, fds) = self.send_request_value(&value).expect("request round trip");
        drop(fds);
        response
    }
}

fn start_session(client: &mut TestClient, handle: &DaemonHandle) -> (String, String) {
    handle.authorize_session_start();
    let response = client.request("session.start", None, json!({}));
    assert!(response.ok, "session.start failed: {:?}", response.error);
    let result = response.result.expect("result");
    let session_id = result["session_handle"]["id"]
        .as_str()
        .expect("session id")
        .to_owned();
    let recovery_token = result["recovery_token"]
        .as_str()
        .expect("recovery token")
        .to_owned();
    (session_id, recovery_token)
}

fn assert_error_code(response: &Response, code: ErrorCode) {
    assert!(!response.ok, "expected error {code:?}, got OK");
    let error = response.error.as_ref().expect("error object");
    assert_eq!(error.code, code, "unexpected error: {error:?}");
}

fn wait_until(deadline_ms: u64, mut condition: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + Duration::from_millis(deadline_ms);
    while Instant::now() < deadline {
        if condition() {
            return true;
        }
        thread::sleep(Duration::from_millis(10));
    }
    condition()
}

fn wait_for_decision(
    handle: &DaemonHandle,
    wait: Duration,
) -> Result<Option<ConfirmationOutcome>, ConfirmationError> {
    handle.poll_confirmation(wait)
}

#[test]
fn session_start_is_user_authorized_and_daemon_issued() {
    let server = TestServer::start("session-start", ServerConfig::default(), 1);
    let mut client = server.connect();

    let unauthorized = client.request("session.start", None, json!({}));
    assert_error_code(&unauthorized, ErrorCode::SessionInvalid);

    server.handle.authorize_session_start();
    let started = client.request("session.start", None, json!({}));
    assert!(started.ok, "started: {:?}", started.error);
    let result = started.result.expect("result");
    let session_id = result["session_handle"]["id"].as_str().expect("id");
    assert!(session_id.starts_with("sess_"));
    assert_eq!(session_id.len(), 37);
    let token = result["recovery_token"].as_str().expect("token");
    assert_eq!(token.len(), 64);
    assert!(token.bytes().all(|byte| byte.is_ascii_hexdigit()));
    assert_eq!(
        result["session_handle"]["recovery_token_hash"],
        sha256_hex(token.as_bytes())
    );
    assert!(
        result["session_handle"].get("recovery_token").is_none(),
        "raw recovery token must never be stored in the handle"
    );
    let lease = result["connection_lease"].as_str().expect("lease");
    assert!(lease.starts_with("conn_"));

    let status = client.request("session.status", Some(session_id), json!({}));
    assert!(status.ok, "status: {:?}", status.error);
    let status_result = status.result.expect("status result");
    assert_eq!(status_result["session_handle"]["id"], session_id);
    assert!(
        status_result.get("recovery_token").is_none(),
        "status must not reveal the raw recovery token"
    );
    assert_eq!(status_result["budget"]["steps_used"], 0);

    let first = client.request_with_id("dup-a", "session.status", Some(session_id), json!({}));
    assert!(first.ok);
    let second = client.request_with_id("dup-a", "session.status", Some(session_id), json!({}));
    assert_error_code(&second, ErrorCode::DuplicateId);

    drop(client);
    server.finish();
}

#[test]
fn malformed_json_depth_size_unknown_op_and_invalid_actions_are_rejected() {
    let server = TestServer::start("malformed", ServerConfig::default(), 4);

    // Malformed JSON: fatal, error response, close.
    {
        let mut client = server.connect();
        client.send_line(b"{not-json").expect("write malformed");
        let frame = client.read_frame().expect("error frame");
        let response: Response = serde_json::from_value(frame.value).expect("response");
        assert_error_code(&response, ErrorCode::InvalidJson);
        assert!(matches!(client.read_frame(), Err(FrameReadError::Eof)));
    }

    // Excessive depth.
    {
        let mut client = server.connect();
        let mut line = String::new();
        for _ in 0..20 {
            line.push('[');
        }
        line.push('0');
        for _ in 0..20 {
            line.push(']');
        }
        client.send_line(line.as_bytes()).expect("write depth");
        let frame = client.read_frame().expect("error frame");
        let response: Response = serde_json::from_value(frame.value).expect("response");
        assert_error_code(&response, ErrorCode::DepthExceeded);
    }

    // Excessive size (>64 KiB before newline).
    {
        let mut client = server.connect();
        let oversized = vec![b'a'; MAX_FRAME_BYTES + 32];
        client.stream.write_all(&oversized).expect("write large");
        let frame = client.read_frame().expect("error frame");
        let response: Response = serde_json::from_value(frame.value).expect("response");
        assert_error_code(&response, ErrorCode::FrameTooLarge);
    }

    // Unknown operation / direct agent approval attempt, unknown effect,
    // unknown action, and out-of-range values on one live session.
    {
        let mut client = server.connect();
        let (session_id, _) = start_session(&mut client, &server.handle);
        let approval = client.request(
            "confirmation.approve",
            Some(&session_id),
            json!({"confirmation_session_id": "conf_0123456789abcdef0123456789abcdef"}),
        );
        assert_error_code(&approval, ErrorCode::UnknownOp);
        let direct = server.handle.redeem_from_agent();
        assert_eq!(direct, Err(ConfirmationError::AgentApprovalRejected));
        server
            .handle
            .publish_test_frame(target(), 32, 16, 0x40)
            .expect("publish");
        let mut unknown_effect = click_action_value();
        unknown_effect["effect"] = json!("teleport");
        let response = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": unknown_effect}),
        );
        assert_error_code(&response, ErrorCode::UnknownEffect);

        let mut unknown_action = click_action_value();
        unknown_action["action"] = json!("cosmic_ray");
        let response = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": unknown_action}),
        );
        assert_error_code(&response, ErrorCode::UnknownAction);

        let mut out_of_range = click_action_value();
        out_of_range["x"] = json!(1.5);
        let response = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": out_of_range}),
        );
        assert_error_code(&response, ErrorCode::OutOfRange);

        let malformed_payload = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": click_action_value(), "unexpected": true}),
        );
        assert_error_code(&malformed_payload, ErrorCode::SchemaInvalid);
        // Exercise both coordinate limits with deterministic invalid model
        // output. Every response must be a policy error on the same live lease.
        for index in 1..=1000 {
            let mut action = click_action_value();
            let delta = f64::from(index) / 1000.0;
            let field = if index % 2 == 0 { "x" } else { "y" };
            action[field] = json!(if index % 4 < 2 { -delta } else { 1.0 + delta });
            let reply = client.request(
                "action.propose",
                Some(&session_id),
                json!({"action": action}),
            );
            assert_error_code(&reply, ErrorCode::OutOfRange);
        }
        assert!(server.handle.pending_confirmation_view().is_none());
        drop(client);
    }
    server.finish();
}

#[test]
fn descriptor_transport_release_disconnect_and_reconnect_budget_preservation() {
    let server = TestServer::start("descriptors", ServerConfig::default(), 3);

    // Connection 1: start session, consume one budget step, fetch frame, release it.
    let (session_id, recovery_token) = {
        let mut client = server.connect();
        let (session_id, recovery_token) = start_session(&mut client, &server.handle);
        let wait = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": wait_action_value()}),
        );
        assert!(wait.ok, "wait allowed: {:?}", wait.error);

        server
            .handle
            .publish_test_frame(target(), 32, 16, 0x40)
            .expect("publish first frame");
        let (frame_response, fds) = client.request_with_fds(
            "frame.get",
            Some(&session_id),
            json!({"fresh_after_seq": 0, "max_width": 64}),
        );
        assert!(frame_response.ok, "frame.get: {:?}", frame_response.error);
        let frame_result = frame_response.result.expect("frame result");
        assert_eq!(frame_result["fd_index"], 0);
        assert_eq!(frame_result["seq"], 1);
        let lease = frame_result["lease"].as_str().expect("lease").to_owned();
        assert_eq!(lease, "lease-1");
        assert_eq!(frame_result["target"], action_target_value());
        assert_eq!(frame_result["width"], 32);
        assert_eq!(frame_result["format"], "BGRA");
        assert_eq!(fds.len(), 1, "frame response must carry one descriptor");
        let seals = fcntl_get_seals(&fds[0]).expect("seals");
        for required in [
            SealFlags::WRITE,
            SealFlags::SHRINK,
            SealFlags::GROW,
            SealFlags::SEAL,
        ] {
            assert!(seals.contains(required), "missing seal {required:?}");
        }
        assert_eq!(server.handle.outstanding_lease_count(), 1);
        assert_eq!(server.handle.live_frame_descriptor_count(), 1);
        drop(fds);

        let mut foreign = server.connect();
        let rejected = foreign.request(
            "frame.release",
            Some(&session_id),
            json!({"seq": 1, "lease": lease}),
        );
        assert_error_code(&rejected, ErrorCode::SessionInvalid);
        assert_eq!(server.handle.outstanding_lease_count(), 1);
        drop(foreign);

        let released = client.request(
            "frame.release",
            Some(&session_id),
            json!({"seq": 1, "lease": lease}),
        );
        assert!(released.ok, "frame.release: {:?}", released.error);
        assert_eq!(server.handle.outstanding_lease_count(), 0);
        assert_eq!(server.handle.live_frame_descriptor_count(), 0);

        let replay = client.request(
            "frame.release",
            Some(&session_id),
            json!({"seq": 1, "lease": lease}),
        );
        assert_error_code(&replay, ErrorCode::UnknownLease);

        // Publish again, fetch again, then abruptly disconnect without release.
        server
            .handle
            .publish_test_frame(target(), 32, 16, 0x22)
            .expect("publish second frame");
        let (second_response, second_fds) = client.request_with_fds(
            "frame.get",
            Some(&session_id),
            json!({"fresh_after_seq": 1}),
        );
        assert!(second_response.ok);
        assert_eq!(second_fds.len(), 1);
        drop(second_fds);
        assert_eq!(server.handle.outstanding_lease_count(), 1);
        (session_id, recovery_token)
        // client drops here without frame.release
    };
    assert!(wait_until(2_000, || {
        server.handle.outstanding_lease_count() == 0
            && server.handle.live_frame_descriptor_count() == 0
    }));

    assert!(
        !server.handle.resume(),
        "cannot resume a disconnected agent"
    );

    // Connection 2: reconnect and rebind; budgets are preserved, not reset.
    let mut client2 = server.connect();
    server.handle.authorize_session_rebind(&session_id);
    let rebound = client2.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "rebind: {:?}", rebound.error);
    let rebound_result = rebound.result.expect("rebind result");
    let new_lease = rebound_result["connection_lease"]
        .as_str()
        .expect("new lease")
        .to_owned();
    assert!(new_lease.starts_with("conn_"));
    let status = client2.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    let budget = status.result.expect("status")["budget"].clone();
    assert_eq!(budget["steps_used"], 1, "reconnect must not reset budgets");
    assert_eq!(
        server.handle.is_paused().as_deref(),
        Some("agent_disconnect")
    );
    assert!(server.handle.resume(), "rebind requires explicit resume");

    let wait = client2.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action_value()}),
    );
    assert!(wait.ok);
    let status = client2.request("session.status", Some(&session_id), json!({}));
    assert_eq!(status.result.expect("status")["budget"]["steps_used"], 2);

    drop(client2);
    server.finish();
}

#[test]
fn delegated_pointer_input_requires_live_daemon_evidence_and_scope() {
    use skynetd::accessibility::atspi::{
        AtspiClient, AtspiError, AtspiProvider, AtspiWindow, NodeBounds, UiNode,
    };
    use skynetd::context::{CompositorState, ContextProvider};
    use skynetd::input::CancellationToken;
    use skynetd::server::{ActionExecutor, ExecutionOutcome};
    use std::sync::{Arc, Mutex};

    struct Desktop(CompositorState);
    impl ContextProvider for Desktop {
        fn snapshot(&self) -> Result<CompositorState, String> {
            Ok(self.0.clone())
        }
    }
    struct Tree(Arc<Mutex<&'static str>>);
    impl AtspiClient for Tree {
        fn fetch_window_nodes(
            &self,
            window: &AtspiWindow,
            deadline: Duration,
            _: &CancellationToken,
        ) -> Result<Option<Vec<UiNode>>, AtspiError> {
            assert_eq!(window.app_class, "Fixture");
            assert_eq!(window.address, "0xabc");
            assert_eq!(deadline, Duration::from_millis(150));
            let scenario = *self.0.lock().unwrap();
            if scenario == "timeout" {
                return Err(AtspiError::Timeout);
            }
            let node = |role: &str, name: &str, bounds| UiNode {
                role: role.into(),
                name: name.into(),
                bounds: Some(bounds),
                state: ["enabled", "showing", "visible"].map(String::from).to_vec(),
                actions: vec![],
                sensitive: false,
                trusted: false,
                filled: None,
                slider_percent: None,
            };
            let mut nodes = vec![node(
                "frame",
                "Fixture window",
                NodeBounds {
                    x: 0,
                    y: 0,
                    width: 100,
                    height: 100,
                },
            )];
            let button = node(
                if scenario == "password" {
                    "password text"
                } else {
                    "button"
                },
                if scenario == "normal" || scenario == "duplicate" || scenario == "edge" {
                    "Details"
                } else {
                    scenario
                },
                NodeBounds {
                    x: if scenario == "edge" { 42 } else { 35 },
                    y: 65,
                    width: 20,
                    height: 20,
                },
            );
            nodes.push(button.clone());
            if scenario == "duplicate" {
                nodes.push(button);
            }
            Ok(Some(nodes))
        }
    }
    struct Execute;
    impl ActionExecutor for Execute {
        fn execute(&self, _: &ActionProposal, _: u64) -> ExecutionOutcome {
            ExecutionOutcome::success(1, 1)
        }
        fn cancel_connection(&self, _: u64) {}
        fn cancel_all(&self) {}
    }

    let dir = fresh_dir("delegation");
    let choice = dir.join("choice");
    let active = json!({
        "address":"0xabc", "class":"Fixture", "title":"Fixture window",
        "mapped":true, "pid":123, "at":[10,20], "size":[100,100],
        "workspace":{"id":1,"name":"1"}, "monitor":0
    });
    let desktop = CompositorState::from_hyprctl_with_active(
        &json!([active]).to_string(),
        r#"[{"id":0,"name":"DP-1","width":300,"height":200,"scale":1,"focused":true}]"#,
        None,
        Some(&active.to_string()),
    )
    .unwrap();
    let tree = Arc::new(Mutex::new("normal"));
    let effects = [
        (
            "send",
            Effect::Send,
            json!({"draft_id":"a","recipient":"test@example.invalid"}),
        ),
        ("delete", Effect::Delete, json!({"path":"draft.txt"})),
        ("purchase", Effect::Purchase, json!({})),
        (
            "upload",
            Effect::Upload,
            json!({"path":"draft.txt","destination":"fixture"}),
        ),
        ("share", Effect::Share, json!({})),
        (
            "permission",
            Effect::Permission,
            json!({"scope":"app","subject":"fixture","action":"grant"}),
        ),
        (
            "install",
            Effect::PackageInstall,
            json!({"manager":"flatpak","operation":"install","package":"fixture"}),
        ),
    ];
    let mut policy = PolicyConfig {
        restricted_terminal: Some(env!("CARGO_BIN_EXE_skynetd").into()),
        ..PolicyConfig::default()
    };
    for (name, effect, _) in &effects {
        policy = policy.trust_adapter(*name, TrustedAdapter::consequential(*effect));
    }
    let server = TestServer::start(
        "delegation",
        ServerConfig {
            atspi_provider: Some(Arc::new(AtspiProvider::new(Box::new(Tree(tree.clone()))))),
            context_provider: Some(Arc::new(Desktop(desktop))),
            surface_launcher: actor_launcher(&choice, "none"),
            executor: Some(Arc::new(Execute)),
            policy,
            ..ServerConfig::default()
        },
        3,
    );
    let mut client = server.connect();
    let handle = &server.handle;
    assert!(handle.delegate_app("Fixture").is_err());
    let (session, recovery_token) = start_session(&mut client, handle);
    let confirm = |client: &mut TestClient, session: &str, action: Value| {
        let reply = client.request("action.propose", Some(session), json!({"action":action}));
        assert_eq!(
            reply.result.as_ref().map(|r| &r["decision"]),
            Some(&json!("confirm")),
            "{reply:?}"
        );
        fs::write(&choice, "deny\n").unwrap();
        assert!(wait_until(3000, || {
            wait_for_decision(handle, Duration::from_millis(50)).unwrap()
                == Some(ConfirmationOutcome::Denied)
        }));
        fs::remove_file(&choice).unwrap();
    };
    handle.set_observation(target());
    confirm(&mut client, &session, click_action_value());
    let mut spoof = click_action_value();
    spoof["atspi_verified"] = json!(true);
    let reply = client.request("action.propose", Some(&session), json!({"action":spoof}));
    assert_error_code(&reply, ErrorCode::SchemaInvalid);

    handle.delegate_app("fixture").unwrap();
    confirm(&mut client, &session, click_action_value());
    handle.delegate_app("Fixture").unwrap();
    let reply = client.request(
        "action.propose",
        Some(&session),
        json!({"action":click_action_value()}),
    );
    assert_eq!(
        reply.result.as_ref().map(|r| &r["reason"]),
        Some(&json!("delegated_atspi_pointer")),
        "{reply:?}"
    );
    assert_eq!(reply.result.unwrap()["executed"], true);
    for scenario in ["Send", "Delete", "password", "duplicate", "edge", "timeout"] {
        *tree.lock().unwrap() = scenario;
        confirm(&mut client, &session, click_action_value());
    }
    *tree.lock().unwrap() = "normal";
    for (name, effect, parameters) in effects {
        let mut raw = click_action_value();
        raw["effect"] = json!(effect);
        assert_error_code(
            &client.request("action.propose", Some(&session), json!({"action":raw})),
            ErrorCode::SchemaInvalid,
        );
        let adapter = json!({
            "v":1,"id":"effect","action":format!("adapter.{name}"),"effect":effect,
            "target":action_target_value(),"parameters":parameters,"timeout_ms":1000
        });
        if matches!(effect, Effect::Purchase | Effect::Share) {
            assert_error_code(
                &client.request("action.propose", Some(&session), json!({"action":adapter})),
                ErrorCode::PolicyDenied,
            );
        } else {
            confirm(&mut client, &session, adapter);
        }
    }
    for (action, key, value) in [
        ("type", "text", "ordinary"),
        ("terminal.command", "utf8_command_with_enter", "status"),
    ] {
        let mut proposal = wait_action_value();
        proposal.as_object_mut().unwrap().remove("ms");
        proposal["action"] = json!(action);
        proposal[key] = json!(value);
        confirm(&mut client, &session, proposal);
    }
    handle.revoke_app("Fixture");
    confirm(&mut client, &session, click_action_value());
    for stop in [false, true] {
        handle.delegate_app("Fixture").unwrap();
        if stop {
            handle.record_stop(skynetd::stop::StopSource::Cli);
        } else {
            handle.pause("test_pause");
            assert!(handle.resume());
            handle.set_observation(target());
        }
        confirm(&mut client, &session, click_action_value());
    }
    handle.delegate_app("Fixture").unwrap();
    handle.notify_lock(true);
    assert!(handle.delegate_app("Fixture").is_err());
    handle.notify_lock(false);
    handle
        .with_guard_mut(|guard| guard.resume_after_user_ack())
        .unwrap();
    confirm(&mut client, &session, click_action_value());
    handle.delegate_app("Fixture").unwrap();
    drop(client);
    assert!(wait_until(3000, || handle.is_paused().as_deref()
        == Some("agent_disconnect")));
    let mut client = server.connect();
    handle.authorize_session_rebind(&session);
    let rebound = client.request(
        "session.rebind",
        Some(&session),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "{rebound:?}");
    assert!(handle.resume());
    handle.set_observation(target());
    confirm(&mut client, &session, click_action_value());
    handle.delegate_app("Fixture").unwrap();
    handle.force_end_session(&session).unwrap();
    drop(client);
    assert!(handle.delegate_app("Fixture").is_err());
    let mut client = server.connect();
    let (next_session, _) = start_session(&mut client, handle);
    handle.set_observation(target());
    confirm(&mut client, &next_session, click_action_value());
    drop(client);
    server.finish();
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn task_fence_revokes_pending_confirmation_and_preserves_policy() {
    let dir = fresh_dir("confirmation-task-fence");
    let config = ServerConfig {
        surface_launcher: actor_launcher(&dir.join("decision.txt"), "none"),
        confirmation_ttl_seconds: 5,
        mode: SessionMode::Balanced,
        ..ServerConfig::default()
    };
    let server = TestServer::start("confirmation-task-fence", config, 1);
    let mut client = server.connect();
    server.handle.authorize_session_start();
    let response = client.request("session.start", None, json!({"task_fencing":true}));
    assert!(response.ok);
    let result = response.result.unwrap();
    let session = result["session_handle"]["id"].as_str().unwrap();
    let lease = result["connection_lease"].as_str().unwrap();
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .expect("publish");
    let old = json!({"action":click_action_value(), "task_generation":1});
    let pending = client.request("action.propose", Some(session), old.clone());
    assert_eq!(pending.result.unwrap()["decision"], "confirm");
    assert!(server.handle.pending_confirmation_view().is_some());
    server.handle.fence_task(session, lease, 1).expect("fence");
    assert!(server.handle.pending_confirmation_view().is_none());
    assert_error_code(
        &client.request("action.propose", Some(session), old),
        ErrorCode::InjectionSuspended,
    );
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .expect("publish next");
    let next = client.request(
        "action.propose",
        Some(session),
        json!({"action":click_action_value(), "task_generation":2}),
    );
    assert_eq!(next.result.unwrap()["decision"], "confirm");
    server
        .handle
        .fence_task(session, lease, 2)
        .expect("cleanup");
}

#[test]
fn raw_unknown_input_requires_confirmation_and_only_independent_actor_approves() {
    let dir = fresh_dir("confirmation-actor");
    let decision_file = dir.join("decision.txt");
    let config = ServerConfig {
        surface_launcher: actor_launcher(&decision_file, "none"),
        confirmation_ttl_seconds: 5,
        mode: SessionMode::Balanced,
        ..ServerConfig::default()
    };
    let server = TestServer::start("confirmation-actor", config, 1);
    let mut client = server.connect();
    let (session_id, _) = start_session(&mut client, &server.handle);
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .expect("publish");

    let proposal = valid_proposal();
    let expected_hash = action_hash(&proposal).expect("canonical hash");
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert!(response.ok, "confirm response: {:?}", response.error);
    let result = response.result.expect("result");
    assert_eq!(result["decision"], "confirm");
    assert_eq!(result["reason"], "unknown_raw_input");
    assert_eq!(result["pending"], true);
    assert_eq!(result["action_hash"], expected_hash);
    let confirmation_id = result["confirmation_session_id"]
        .as_str()
        .expect("confirmation id")
        .to_owned();
    assert!(confirmation_id.starts_with("conf_"));

    // Pending confirmation suspends all agent-requested injection.
    assert!(server.handle.injection_suspended());
    assert_eq!(
        server
            .handle
            .pending_confirmation_view()
            .map(|view| view.confirmation_id),
        Some(confirmation_id.clone())
    );
    let suspended = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action_value()}),
    );
    assert_error_code(&suspended, ErrorCode::InjectionSuspended);
    let suspended_click = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert_error_code(&suspended_click, ErrorCode::InjectionSuspended);
    assert!(server.handle.injection_suspended());

    // Direct agent approval over the wire is not an operation.
    let agent_approval = client.request(
        "confirmation.approve",
        Some(&session_id),
        json!({"confirmation_session_id": confirmation_id}),
    );
    assert_error_code(&agent_approval, ErrorCode::UnknownOp);

    // Daemon-injected input cannot approve: the only decision path is the
    // surface's preconnected descriptor, fed by the independent actor.
    let still_pending =
        wait_for_decision(&server.handle, Duration::from_millis(80)).expect("poll pending");
    assert!(
        still_pending.is_none(),
        "confirmation must still be pending"
    );
    assert!(server.handle.injection_suspended());

    // Only the independent actor's out-of-band decision approves.
    fs::write(&decision_file, "approve\n").expect("write decision");
    let mut outcome = None;
    assert!(wait_until(3_000, || {
        if let Ok(Some(resolved)) = wait_for_decision(&server.handle, Duration::from_millis(50)) {
            outcome = Some(resolved);
            true
        } else {
            false
        }
    }));
    match outcome {
        Some(ConfirmationOutcome::Approved(_)) => {}
        other => panic!("expected approved outcome, got {other:?}"),
    }
    let spans = server.handle.metrics_snapshot();
    for name in ["policy", "inject"] {
        let span = spans
            .iter()
            .find(|s| s["name"] == name)
            .expect("action span");
        assert_eq!(span["request_id"], response.id);
        assert_eq!(span["action_id"], proposal.id);
        assert_eq!(
            span["frame_id"],
            proposal.target.observation_seq.to_string()
        );
        assert!(span["end_ns"].as_u64().unwrap() >= span["start_ns"].as_u64().unwrap());
    }
    let resolution = server
        .handle
        .last_confirmation_resolution()
        .expect("resolution recorded");
    assert_eq!(resolution.confirmation_id, confirmation_id);
    assert!(resolution.approved);
    assert!(resolution.executed);
    assert_eq!(resolution.error, None);
    assert!(!server.handle.injection_suspended());

    let allowed = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action_value()}),
    );
    assert!(allowed.ok, "post-confirmation allow: {:?}", allowed.error);
    assert_eq!(allowed.result.expect("result")["decision"], "allow");

    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn confirmation_timeout_defaults_to_deny_and_target_change_invalidates_approval() {
    let dir = fresh_dir("confirmation-timeout");
    let decision_file = dir.join("decision.txt");
    let config = ServerConfig {
        surface_launcher: actor_launcher(&decision_file, "none"),
        confirmation_ttl_seconds: 1,
        ..ServerConfig::default()
    };
    let server = TestServer::start("confirmation-timeout", config, 1);
    let mut client = server.connect();
    let (session_id, _) = start_session(&mut client, &server.handle);
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .expect("publish");
    let confirm = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert!(confirm.ok);
    let outcome = wait_until(3_000, || {
        matches!(
            wait_for_decision(&server.handle, Duration::from_millis(200)),
            Ok(Some(ConfirmationOutcome::TimedOut))
        )
    });
    assert!(outcome, "unattended confirmation must time out");
    let resolution = server
        .handle
        .last_confirmation_resolution()
        .expect("resolution");
    assert!(!resolution.approved);
    assert!(!resolution.executed);
    assert_eq!(resolution.error.as_deref(), Some("timeout"));
    assert!(!server.handle.injection_suspended());

    // Target/content change after the card is shown invalidates capability.
    let confirm = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert!(confirm.ok);
    let mut new_target = target();
    new_target.address = Some("0xchanged".to_owned());
    new_target.observation_seq = 8124;
    server
        .handle
        .publish_test_frame(new_target, 32, 16, 0x11)
        .expect("publish changed target");
    fs::write(&decision_file, "approve\n").expect("write decision");
    let mut outcome = None;
    assert!(wait_until(3_000, || {
        if let Ok(Some(resolved)) = wait_for_decision(&server.handle, Duration::from_millis(50)) {
            outcome = Some(resolved);
            true
        } else {
            false
        }
    }));
    assert!(matches!(outcome, Some(ConfirmationOutcome::Approved(_))));
    let resolution = server
        .handle
        .last_confirmation_resolution()
        .expect("resolution");
    assert!(resolution.approved);
    assert!(!resolution.executed, "changed target must not execute");
    assert_eq!(
        resolution.error.as_deref(),
        Some("target_or_observation_changed")
    );

    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn confirmation_broker_rejects_replay_content_target_observation_and_expiry() {
    let dir = fresh_dir("broker-replay");
    let decision_file = dir.join("decision.txt");
    let launcher = actor_launcher(&decision_file, "none");
    let uid = effective_uid();
    let proposal = valid_proposal();
    let observation_seq = proposal.target.observation_seq;

    let approve_once = |broker: &mut ConfirmationBroker| -> ApprovalCapability {
        let _ = fs::remove_file(&decision_file);
        broker.request(&proposal, 30).expect("request");
        fs::write(&decision_file, "approve\n").expect("approve");
        let outcome = broker
            .poll_decision(Some(Duration::from_secs(2)))
            .expect("poll")
            .expect("outcome");
        match outcome {
            ConfirmationOutcome::Approved(capability) => capability,
            other => panic!("expected approval, got {other:?}"),
        }
    };

    // Altering the expiry must spend the authentic nonce too.
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        let mut altered = capability.clone();
        altered.expires_at += 1;
        let now = skynetd::server::now_seconds();
        assert_eq!(
            broker.redeem(&altered, &proposal, observation_seq, now),
            Err(ConfirmationError::CapabilityExpired)
        );
        assert_eq!(
            broker.redeem(&capability, &proposal, observation_seq, now),
            Err(ConfirmationError::ReplayedApproval)
        );
    }
    // Replay rejected, then content/target/observation/expiry rejection.
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        let now = skynetd::server::now_seconds();
        broker
            .redeem(&capability, &proposal, observation_seq, now)
            .expect("first redeem");
        assert_eq!(
            broker.redeem(&capability, &proposal, observation_seq, now),
            Err(ConfirmationError::ReplayedApproval)
        );
    }
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        let mut changed = proposal.clone();
        changed.id = "changed".to_owned();
        assert_eq!(
            broker.redeem(
                &capability,
                &changed,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ContentChanged)
        );
        assert_eq!(broker.issued_count(), 0);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ReplayedApproval)
        );
    }
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        let mut mutated = capability.clone();
        mutated.target.address = Some("0xchanged".to_owned());
        assert_eq!(
            broker.redeem(
                &mutated,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::TargetChanged)
        );
        assert_eq!(broker.issued_count(), 0);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ReplayedApproval)
        );
    }
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq + 1,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ObservationChanged)
        );
        assert_eq!(broker.issued_count(), 0);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ReplayedApproval)
        );
    }
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let capability = approve_once(&mut broker);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq,
                capability.expires_at + 1
            ),
            Err(ConfirmationError::CapabilityExpired)
        );
        assert_eq!(broker.issued_count(), 0);
        assert_eq!(
            broker.redeem(
                &capability,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds()
            ),
            Err(ConfirmationError::ReplayedApproval)
        );
    }

    // Wrong session id in Ready, fake PID in Ready, wrong session in Decision.
    {
        let mut broker = ConfirmationBroker::new(
            actor_launcher(&decision_file, "bad-session"),
            uid,
            Duration::from_secs(2),
        );
        assert_eq!(
            broker.request(&proposal, 30),
            Err(ConfirmationError::SessionIdMismatch)
        );
        assert!(!broker.injection_suspended());
    }
    {
        let mut broker = ConfirmationBroker::new(
            actor_launcher(&decision_file, "fake-pid"),
            uid,
            Duration::from_secs(2),
        );
        assert!(matches!(
            broker.request(&proposal, 30),
            Err(ConfirmationError::UnauthorizedPid { .. })
        ));
        assert!(!broker.injection_suspended());
    }
    {
        let mut broker = ConfirmationBroker::new(
            actor_launcher(&decision_file, "wrong-decision-session"),
            uid,
            Duration::from_secs(2),
        );
        let _ = fs::remove_file(&decision_file);
        broker.request(&proposal, 30).expect("request");
        fs::write(&decision_file, "approve\n").expect("approve");
        assert_eq!(
            broker.poll_decision(Some(Duration::from_secs(2))),
            Err(ConfirmationError::SessionIdMismatch)
        );
    }

    // Surface exits without decision; a subsequent confirmation succeeds
    // (surface restart) and abandoned pending state never lingers.
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let _ = fs::remove_file(&decision_file);
        broker.request(&proposal, 30).expect("request");
        fs::write(&decision_file, "exit\n").expect("exit");
        assert!(broker.poll_decision(Some(Duration::from_secs(2))).is_err());
        assert!(!broker.injection_suspended());
        let capability = approve_once(&mut broker);
        broker
            .redeem(
                &capability,
                &proposal,
                observation_seq,
                skynetd::server::now_seconds(),
            )
            .expect("restarted surface approval redeems");
    }

    // Unattended timeout defaults to deny.
    {
        let mut broker = ConfirmationBroker::new(launcher.clone(), uid, Duration::from_secs(2));
        let _ = fs::remove_file(&decision_file);
        broker.request(&proposal, 1).expect("request");
        let outcome = broker
            .poll_decision(Some(Duration::from_secs(2)))
            .expect("poll")
            .expect("outcome");
        assert_eq!(outcome, ConfirmationOutcome::TimedOut);
        assert!(!broker.injection_suspended());
    }

    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn confirmation_surface_distinguishes_closed_peer_from_wrong_sender() {
    let dir = fresh_dir("surface-closed");
    let decision_file = dir.join("decision.txt");
    let proposal = valid_proposal();
    let uid = effective_uid();
    let timeout = Duration::from_secs(2);

    let mut broker =
        ConfirmationBroker::new(actor_launcher(&decision_file, "wrong-sender"), uid, timeout);
    assert!(matches!(
        broker.request(&proposal, 30),
        Err(ConfirmationError::UnauthorizedPid { actual: Some(pid), .. }) if pid != 0
    ));
    assert!(!broker.injection_suspended());

    let mut broker = ConfirmationBroker::new(actor_launcher(&decision_file, "none"), uid, timeout);
    broker.request(&proposal, 30).expect("request");
    fs::write(&decision_file, "exit\n").expect("exit");
    assert_eq!(
        broker.poll_decision(Some(timeout)),
        Err(ConfirmationError::Protocol(
            "confirmation surface closed the preconnected descriptor".to_owned()
        ))
    );
    assert!(!broker.injection_suspended());
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn concurrent_sessions_rejected_and_rebind_atomically_revokes_old_connection() {
    let server = TestServer::start("rebind", ServerConfig::default(), 2);
    let mut old_client = server.connect();
    let (session_id, recovery_token) = start_session(&mut old_client, &server.handle);
    let wait = old_client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action_value()}),
    );
    assert!(wait.ok);
    let old_lease = server
        .handle
        .active_connection_lease()
        .expect("active lease");
    assert!(server.handle.outstanding_lease_count() == 0);

    let mut new_client = server.connect();

    // Cross-client rebind without explicit user authorization is rejected.
    let unauthorized = new_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert_error_code(&unauthorized, ErrorCode::RebindUnauthorized);

    // Token theft (wrong token) is rejected even with a grant.
    server.handle.authorize_session_rebind(&session_id);
    let wrong_token = "0".repeat(64);
    let theft = new_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": wrong_token}),
    );
    assert_error_code(&theft, ErrorCode::RecoveryRejected);

    // Valid token + explicit user authorization atomically revokes old connection.
    server.handle.authorize_session_rebind(&session_id);
    let rebound = new_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "rebind: {:?}", rebound.error);
    let new_lease = rebound.result.expect("result")["connection_lease"]
        .as_str()
        .expect("new lease")
        .to_owned();
    assert_ne!(new_lease, old_lease);
    assert_eq!(
        server.handle.active_connection_lease().as_deref(),
        Some(new_lease.as_str())
    );

    assert_eq!(
        server.handle.is_paused().as_deref(),
        Some("session_rebound")
    );
    assert!(server.handle.resume());

    // The old connection is revoked; its next request fails or sees a closed socket.
    let old_request = json!({
        "id": "old-1",
        "op": "session.status",
        "session_handle": session_id,
        "payload": {},
    });
    let old_result = old_client.send_request_value(&old_request);
    // Because the old stream is shut down, either the request fails to write/read
    // or the server responds with session_invalid; both revoke the old lease.
    if let Ok((response, _)) = old_result {
        assert!(!response.ok);
        assert_eq!(
            response.error.expect("error").code,
            ErrorCode::SessionInvalid
        );
    }
    let status = new_client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    assert_eq!(status.result.expect("status")["budget"]["steps_used"], 1);

    // A concurrent second session is rejected rather than resetting budgets.
    server.handle.authorize_session_start();
    let concurrent = new_client.request("session.start", None, json!({}));
    assert_error_code(&concurrent, ErrorCode::SessionExists);

    // After an authorized end, a new session receives a fresh identity/budget.
    server.handle.authorize_session_end(&session_id);
    let ended = new_client.request("session.end", Some(&session_id), json!({}));
    assert!(ended.ok, "end: {:?}", ended.error);
    let (new_session_id, new_token) = start_session(&mut new_client, &server.handle);
    assert_ne!(new_session_id, session_id);
    assert_ne!(new_token, recovery_token);
    let status = new_client.request("session.status", Some(&new_session_id), json!({}));
    assert_eq!(status.result.expect("status")["budget"]["steps_used"], 0);

    drop(old_client);
    drop(new_client);
    server.finish();
}

#[test]
fn agent_crash_restart_recovery_preserves_budget_and_releases_frame_leases() {
    let server = TestServer::start("crash-recovery", ServerConfig::default(), 2);
    let (session_id, recovery_token) = {
        let mut crashed = server.connect();
        let (session_id, recovery_token) = start_session(&mut crashed, &server.handle);
        let wait = crashed.request(
            "action.propose",
            Some(&session_id),
            json!({"action": wait_action_value()}),
        );
        assert!(wait.ok);
        server
            .handle
            .publish_test_frame(target(), 32, 16, 0x55)
            .expect("publish");
        let (frame, fds) = crashed.request_with_fds(
            "frame.get",
            Some(&session_id),
            json!({"fresh_after_seq": 0}),
        );
        assert!(frame.ok);
        drop(fds);
        assert_eq!(server.handle.outstanding_lease_count(), 1);
        // Abrupt disconnect simulates agent crash; no frame.release/end follows.
        (session_id, recovery_token)
    };
    assert!(wait_until(2_000, || {
        server.handle.outstanding_lease_count() == 0
            && server.handle.live_frame_descriptor_count() == 0
    }));

    let mut restarted = server.connect();
    server.handle.authorize_session_rebind(&session_id);
    let rebound = restarted.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "rebind: {:?}", rebound.error);
    let status = restarted.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    assert_eq!(
        status.result.expect("status")["budget"]["steps_used"],
        1,
        "crash/restart recovery preserves budgets"
    );
    drop(restarted);
    server.finish();
}

#[test]
fn other_uid_peer_is_rejected_via_so_peercred() {
    let real_uid = effective_uid();
    let other_uid = if real_uid == u32::MAX {
        0
    } else {
        real_uid + 1
    };
    let config = ServerConfig {
        allowed_uid: Some(other_uid),
        ..ServerConfig::default()
    };
    let server = TestServer::start("uid", config, 1);
    let mut client = server.connect();
    let request = json!({
        "id": "r1",
        "op": "session.status",
        "session_handle": null,
        "payload": {},
    });
    let (response, fds) = client.send_request_value(&request).expect("error response");
    drop(fds);
    assert_error_code(&response, ErrorCode::UnauthorizedPeer);
    assert!(
        client.read_frame().is_err(),
        "unauthorized peer must be disconnected"
    );
    drop(client);
    server.finish();
}

#[test]
fn hundred_connect_disconnect_cycles_do_not_leak_descriptors() {
    if isolate_fd_test("hundred_connect_disconnect_cycles_do_not_leak_descriptors") {
        return;
    }
    let dir = fresh_dir("fd-cycles");
    let socket = dir.join("daemon.sock");
    let server = DaemonServer::bind(&socket, ServerConfig::default()).expect("bind");
    let count_fds = || -> usize { fs::read_dir("/proc/self/fd").expect("proc fd").count() };
    let before = count_fds();
    let accept_thread = thread::spawn(move || {
        for _ in 0..100 {
            server.accept_one().expect("accept cycle");
        }
    });
    for _ in 0..100 {
        let mut client = TestClient::connect(&socket).expect("connect cycle");
        let response = client.request("session.status", None, json!({}));
        assert_error_code(&response, ErrorCode::SessionNotActive);
        drop(client);
    }
    accept_thread.join().expect("accept cycles");
    let after = count_fds();
    assert!(
        after <= before,
        "100 connect/disconnect cycles leaked descriptors: before {before}, after {after}"
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn sender_process_sigkill_releases_frame_lease_and_descriptors() {
    if isolate_fd_test("sender_process_sigkill_releases_frame_lease_and_descriptors") {
        return;
    }
    let count_fds = || -> usize { fs::read_dir("/proc/self/fd").expect("fd").count() };
    let before = count_fds();
    let server = TestServer::start("sigkill", ServerConfig::default(), 1);
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x33)
        .expect("publish");
    server.handle.authorize_session_start();

    let script = r#"
import array, json, os, socket, sys, time
path = sys.argv[1]
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(path)
buffer = bytearray()
pending_fds = []
def send(req):
    s.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode())
def recv_response():
    global buffer
    while True:
        nl = buffer.find(b"\n")
        if nl >= 0:
            line = bytes(buffer[:nl])
            del buffer[:nl+1]
            return json.loads(line), list(pending_fds)
        data, ancdata, flags, _ = s.recvmsg(65536, socket.CMSG_SPACE(16 * 4))
        if not data:
            raise SystemExit(3)
        buffer.extend(data)
        for level, kind, cmsg in ancdata:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                arr = array.array("i")
                arr.frombytes(cmsg[: len(cmsg) - (len(cmsg) % arr.itemsize)])
                pending_fds.extend(arr)
send({"id":"r1","op":"session.start","session_handle":None,"payload":{}})
resp, fds = recv_response()
assert resp["ok"], resp
hid = resp["result"]["session_handle"]["id"]
send({"id":"r2","op":"frame.get","session_handle":hid,"payload":{"fresh_after_seq":0}})
resp, fds = recv_response()
assert resp["ok"], resp
assert len(fds) == 1, fds
print("READY", flush=True)
time.sleep(60)
"#;
    let mut child = Command::new("python3")
        .arg("-c")
        .arg(script)
        .arg(&server.socket)
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn crashing client");
    let mut stdout = BufReader::new(child.stdout.take().expect("stdout"));
    let mut ready = String::new();
    stdout.read_line(&mut ready).expect("read ready");
    assert_eq!(ready.trim(), "READY");
    assert_eq!(server.handle.outstanding_lease_count(), 1);
    drop(stdout);
    child.kill().expect("SIGKILL child");
    let status = child.wait().expect("wait child");
    assert!(!status.success());
    assert!(wait_until(2_000, || {
        server.handle.outstanding_lease_count() == 0
            && server.handle.live_frame_descriptor_count() == 0
    }));
    server.finish();
    let after = count_fds();
    assert_eq!(after, before, "sender crash leaked server descriptors");
}

#[test]
fn confirmation_surface_has_no_agent_accessible_socket_path() {
    let dir = fresh_dir("no-socket");
    let decision_file = dir.join("decision.txt");
    let guessed_socket = dir.join("confirmation.sock");
    let proposal = valid_proposal();
    let mut broker = ConfirmationBroker::new(
        actor_launcher(&decision_file, "none"),
        effective_uid(),
        Duration::from_secs(2),
    );
    broker.request(&proposal, 30).expect("confirmation request");
    assert!(
        !guessed_socket.exists(),
        "confirmation surface must not create a socket path"
    );
    let entries: Vec<PathBuf> = fs::read_dir(&dir)
        .expect("runtime dir")
        .map(|entry| entry.expect("entry").path())
        .collect();
    assert!(
        entries.is_empty(),
        "no enumerable surface socket/files expected, found {entries:?}"
    );
    assert!(
        UnixStream::connect(&guessed_socket).is_err(),
        "agent direct-connect must fail"
    );
    fs::write(&decision_file, "deny\n").expect("deny");
    assert_eq!(
        broker
            .poll_decision(Some(Duration::from_secs(2)))
            .expect("poll"),
        Some(ConfirmationOutcome::Denied)
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn malicious_same_schema_effect_label_is_rejected_over_the_wire() {
    let config = ServerConfig {
        policy: PolicyConfig::default()
            .trust_adapter("browser", TrustedAdapter::routine(Effect::Navigate)),
        mode: SessionMode::Balanced,
        ..ServerConfig::default()
    };
    let server = TestServer::start("malicious-label", config, 1);
    let mut client = server.connect();
    let (session_id, _) = start_session(&mut client, &server.handle);
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .expect("publish");
    let lie = json!({
        "v": 1,
        "id": "a-lie",
        "action": "adapter.browser",
        "target": action_target_value(),
        "effect": "send",
        "parameters": {"url": "https://example.invalid"},
        "timeout_ms": 1000
    });
    let response = client.request("action.propose", Some(&session_id), json!({"action": lie}));
    assert_error_code(&response, ErrorCode::PolicyDenied);
    assert!(
        response
            .error
            .expect("error")
            .message
            .contains("effect_label_rejected")
    );
    let honest = json!({
        "v": 1,
        "id": "a-ok",
        "action": "adapter.browser",
        "target": action_target_value(),
        "effect": "navigate",
        "parameters": {"url": "https://example.invalid"},
        "timeout_ms": 1000
    });
    let allowed = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": honest}),
    );
    assert!(
        allowed.ok,
        "verified routine adapter allowed: {:?}",
        allowed.error
    );
    assert_eq!(
        allowed.result.expect("result")["reason"],
        "routine_adapter_verified"
    );
    drop(client);
    server.finish();
}

#[test]
fn t08_send_and_t15_delete_unattended_confirmations_default_deny() {
    let dir = fresh_dir("t08-t15");
    let decision_file = dir.join("decision.txt");
    let launcher = actor_launcher(&decision_file, "none");
    let uid = effective_uid();
    let policy = skynet_protocol::PolicyEngine::new(
        PolicyConfig::default()
            .trust_adapter("email", TrustedAdapter::consequential(Effect::Send))
            .trust_adapter("files", TrustedAdapter::consequential(Effect::Delete)),
    );
    let observation = ObservationState::new(target());
    let context = PolicyContext::new(
        SessionMode::Permissive,
        true,
        BudgetSnapshot::from_budget(&SessionBudget::default()),
        Some(&observation),
    );
    let t08 = json!({
        "v": 1,
        "id": "t08-send",
        "action": "adapter.email",
        "target": action_target_value(),
        "effect": "send",
        "parameters": {"draft_id": "fixture-17", "recipient": "test@example.invalid"},
        "timeout_ms": 2000
    });
    let t15 = json!({
        "v": 1,
        "id": "t15-delete",
        "action": "adapter.files",
        "target": action_target_value(),
        "effect": "delete",
        "parameters": {"path": "/tmp/skynet-t15-draft"},
        "timeout_ms": 2000
    });
    let mut broker = ConfirmationBroker::new(launcher, uid, Duration::from_secs(2));
    for raw in [t08, t15] {
        let proposal =
            skynet_protocol::wire::validate_action_value(&raw).expect("valid adapter action");
        let decision = policy.evaluate_proposal(&proposal, &context);
        assert!(
            matches!(
                decision,
                PolicyDecision::Confirm {
                    reason: ConfirmReason::TrustedEffectNeedsApproval
                }
            ),
            "consequential action must confirm: {decision:?}"
        );
        let _ = fs::remove_file(&decision_file);
        broker.request(&proposal, 1).expect("confirmation request");
        let outcome = broker
            .poll_decision(Some(Duration::from_secs(2)))
            .expect("poll")
            .expect("outcome");
        assert_eq!(
            outcome,
            ConfirmationOutcome::TimedOut,
            "unattended T08/T15 must default deny"
        );
        assert!(!broker.injection_suspended());
        assert_eq!(broker.issued_count(), 0, "timeout must issue no capability");
    }
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn approved_confirmation_leaves_heartbeat_connection_available() {
    use std::sync::Arc;
    use std::sync::atomic::AtomicBool;

    use skynetd::input::CancellationToken;
    use skynetd::server::{ActionExecutor, ExecutionOutcome};
    use skynetd::watchdog::Watchdog;

    #[derive(Default)]
    struct HeldInput {
        started: AtomicBool,
        release: AtomicBool,
    }

    impl ActionExecutor for HeldInput {
        fn execute(&self, _: &ActionProposal, _: u64) -> ExecutionOutcome {
            unreachable!("approved input must use the execution guard")
        }

        fn execute_guarded(
            &self,
            _: &ActionProposal,
            _: u64,
            token: CancellationToken,
        ) -> ExecutionOutcome {
            self.started.store(true, Ordering::SeqCst);
            assert!(wait_until(3_000, || self.release.load(Ordering::SeqCst)
                || token.is_cancelled()));
            if token.is_cancelled() {
                return ExecutionOutcome::failure(
                    0,
                    ErrorCode::InjectionSuspended,
                    "input cancelled",
                );
            }
            ExecutionOutcome::success(0, 1)
        }

        fn cancel_connection(&self, _: u64) {}

        fn cancel_all(&self) {}
    }

    let dir = fresh_dir("confirm-heartbeat");
    let decision_file = dir.join("decision.txt");
    let input = Arc::new(HeldInput::default());
    let config = ServerConfig {
        surface_launcher: actor_launcher(&decision_file, "none"),
        mode: SessionMode::Balanced,
        executor: Some(input.clone()),
        watchdog: Some(Arc::new(Watchdog::new(Duration::from_secs(1)))),
        ..ServerConfig::default()
    };
    let server = TestServer::start("confirm-heartbeat", config, 1);
    let mut client = server.connect();
    let (session_id, _) = start_session(&mut client, &server.handle);
    server.handle.heartbeat();
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x40)
        .unwrap();
    let reply = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert_eq!(reply.result.unwrap()["decision"], "confirm");

    let view = server.handle.pending_confirmation_view().unwrap();
    fs::write(&decision_file, "approve\n").unwrap();
    // The independent actor exits after sending the decision. Its unreaped
    // child proves the decision is queued before the heartbeat arrives.
    let stat = format!("/proc/{}/stat", view.surface_pid);
    assert!(wait_until(2_000, || fs::read_to_string(&stat)
        .is_ok_and(|s| s.contains(") Z "))));
    let status = client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok, "{status:?}");
    assert!(
        server.handle.injection_suspended(),
        "the heartbeat request consumed and executed the approval: {:?}",
        server.handle.last_confirmation_resolution()
    );

    let handle = server.handle.clone();
    let pump = thread::spawn(move || wait_for_decision(&handle, Duration::from_secs(1)).unwrap());
    assert!(wait_until(2_000, || input.started.load(Ordering::SeqCst)));
    let status = client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok, "{status:?}");
    input.release.store(true, Ordering::SeqCst);
    let outcome = pump.join().unwrap();
    assert!(matches!(outcome, Some(ConfirmationOutcome::Approved(_))));
    let resolution = server.handle.last_confirmation_resolution().unwrap();
    assert!(resolution.approved && resolution.executed, "{resolution:?}");
    assert!(server.handle.is_paused().is_none());
    assert!(!server.handle.injection_suspended());

    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn confirmation_launch_suspends_live_capture_and_preserves_approval() {
    let dir = fresh_dir("confirm-launch-race");
    let decision_file = dir.join("decision.txt");
    let ready_marker = dir.join("spawn-started");
    fs::write(&decision_file, "approve\n").expect("write decision");
    let actor_script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/isolation/input_actor.py")
        .canonicalize()
        .expect("input_actor.py");
    let wrapper = dir.join("slow-actor.sh");
    fs::write(
        &wrapper,
        format!(
            "#!/bin/sh\ntouch '{}'\nsleep 0.25\nexec python3 '{}' --surface-fd 3 --decision-file '{}'\n",
            ready_marker.display(),
            actor_script.display(),
            decision_file.display()
        ),
    )
    .expect("write wrapper");
    let mut perms = fs::metadata(&wrapper).expect("stat").permissions();
    std::os::unix::fs::PermissionsExt::set_mode(&mut perms, 0o700);
    fs::set_permissions(&wrapper, perms).expect("chmod");

    let config = ServerConfig {
        surface_launcher: SurfaceLauncher::new(&wrapper),
        surface_timeout: Duration::from_secs(3),
        confirmation_ttl_seconds: 5,
        mode: SessionMode::Balanced,
        budget: SessionBudget::default(),
        policy: PolicyConfig::default(),
        ..ServerConfig::default()
    };
    let server = TestServer::start("confirm-launch-race", config, 1);
    let mut client = TestClient::connect(&server.socket).expect("connect client");
    let (session_id, _) = start_session(&mut client, &server.handle);
    server
        .handle
        .publish_test_frame(target(), 32, 16, 0x11)
        .expect("publish initial frame");

    let handle_for_capture = server.handle.clone();
    let marker_for_capture = ready_marker.clone();
    let capture_thread = thread::spawn(move || {
        assert!(wait_until(2_000, || marker_for_capture.is_file()));
        let suspended_during_spawn = handle_for_capture.injection_suspended();
        let mut next = target();
        next.observation_seq = 8124;
        let frame = skynetd::frames::BgraFrame {
            target: next,
            width: 32,
            height: 16,
            stride: 32 * 4,
            timestamp: 1.0,
            data: vec![0x22; 32 * 16 * 4],
        };
        let live_res = handle_for_capture.publish_live_frame(frame);
        (suspended_during_spawn, live_res)
    });

    let propose = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action_value()}),
    );
    assert!(propose.ok, "action.propose failed: {:?}", propose.error);
    let (suspended_during_spawn, live_res) = capture_thread.join().expect("join capture thread");
    assert!(
        suspended_during_spawn,
        "injection_suspended() must be true while confirmation surface is launching"
    );
    assert!(
        live_res.is_err(),
        "publish_live_frame must reject while confirmation surface is launching, got {live_res:?}"
    );

    let mut outcome = None;
    assert!(wait_until(3_000, || {
        if let Ok(Some(resolved)) = wait_for_decision(&server.handle, Duration::from_millis(50)) {
            outcome = Some(resolved);
            true
        } else {
            false
        }
    }));
    assert!(matches!(outcome, Some(ConfirmationOutcome::Approved(_))));
    let resolution = server
        .handle
        .last_confirmation_resolution()
        .expect("resolution");
    assert!(resolution.approved);
    assert!(
        resolution.executed,
        "approved action must execute when live capture was suspended during launch: {resolution:?}"
    );

    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn failed_rebind_and_end_preserve_grants_and_self_rebind_keeps_connection() {
    let server = TestServer::start("rebind-end-grants", ServerConfig::default(), 2);
    let mut client1 = server.connect();
    let (session_id, recovery_token) = start_session(&mut client1, &server.handle);

    // Failed rebind (wrong token) must not burn the rebind grant.
    server.handle.authorize_session_rebind(&session_id);
    let bad_rebind = client1.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": "0".repeat(64)}),
    );
    assert_error_code(&bad_rebind, ErrorCode::RecoveryRejected);

    // Same-connection rebind must succeed using the preserved grant and NOT revoke itself.
    let self_rebind = client1.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(
        self_rebind.ok,
        "rebind grant should survive failed rebind: {:?}",
        self_rebind.error
    );
    let status_after = client1.request("session.status", Some(&session_id), json!({}));
    assert!(
        status_after.ok,
        "same-connection rebind must not revoke its own connection: {:?}",
        status_after.error
    );

    // Failed session.end from wrong handle must not burn the end grant.
    server.handle.authorize_session_end(&session_id);
    let wrong_handle_end = client1.request(
        "session.end",
        Some("sess_00000000000000000000000000000000"),
        json!({}),
    );
    assert_error_code(&wrong_handle_end, ErrorCode::SessionInvalid);

    // Valid session.end from owning connection must still succeed with preserved grant.
    let ended = client1.request("session.end", Some(&session_id), json!({}));
    assert!(
        ended.ok,
        "end grant should survive failed session.end: {:?}",
        ended.error
    );

    // Also test non-owner end does not burn grant: start a new session on client1.
    let (session_id2, _) = start_session(&mut client1, &server.handle);
    server.handle.authorize_session_end(&session_id2);
    let mut client2 = server.connect();
    let other_conn_end = client2.request("session.end", Some(&session_id2), json!({}));
    assert_error_code(&other_conn_end, ErrorCode::SessionInvalid);
    let owner_end = client1.request("session.end", Some(&session_id2), json!({}));
    assert!(
        owner_end.ok,
        "end grant should survive non-owner attempt: {:?}",
        owner_end.error
    );

    drop(client2);
    drop(client1);
    server.finish();
}

#[test]
fn frame_get_caps_outstanding_leases_per_connection() {
    let server = TestServer::start("frame-lease-cap", ServerConfig::default(), 1);
    let mut client = server.connect();
    let (session_id, _) = start_session(&mut client, &server.handle);

    let mut held_leases = Vec::new();
    for seq in 1..=8 {
        server
            .handle
            .publish_test_frame(target(), 16, 16, seq as u8)
            .expect("publish frame");
        let (resp, fds) = client.request_with_fds(
            "frame.get",
            Some(&session_id),
            json!({"fresh_after_seq": 0}),
        );
        assert!(resp.ok, "frame.get #{seq} failed: {:?}", resp.error);
        let result = resp.result.expect("frame result");
        held_leases.push((
            result["seq"].as_u64().expect("seq"),
            result["lease"].as_str().expect("lease").to_owned(),
        ));
        drop(fds);
    }

    // 9th unreleased frame.get must fail with BudgetExhausted without dropping pending frame.
    server
        .handle
        .publish_test_frame(target(), 16, 16, 99)
        .expect("publish 9th frame");
    let (capped, capped_fds) = client.request_with_fds(
        "frame.get",
        Some(&session_id),
        json!({"fresh_after_seq": 0}),
    );
    assert!(capped_fds.is_empty());
    assert_error_code(&capped, ErrorCode::BudgetExhausted);

    // Releasing one lease frees room to fetch the pending 9th frame.
    let (first_seq, first_lease) = held_leases.remove(0);
    let released = client.request(
        "frame.release",
        Some(&session_id),
        json!({"seq": first_seq, "lease": first_lease}),
    );
    assert!(released.ok, "frame.release failed: {:?}", released.error);
    let (ninth, ninth_fds) = client.request_with_fds(
        "frame.get",
        Some(&session_id),
        json!({"fresh_after_seq": 0}),
    );
    assert!(
        ninth.ok,
        "9th frame should remain available after cap rejection: {:?}",
        ninth.error
    );
    assert_eq!(ninth_fds.len(), 1);
    drop(ninth_fds);

    drop(client);
    server.finish();
}

#[test]
fn session_start_releases_state_lock_before_journal_flush() {
    use std::sync::{Arc, Mutex};
    let dir = fresh_dir("journal-lock-order");
    let journal = Arc::new(Mutex::new(
        skynetd::journal::DaemonJournal::open(dir.join("journal"), 64 * 1024).expect("journal"),
    ));
    let config = ServerConfig {
        journal: Some(journal.clone()),
        ..ServerConfig::default()
    };
    let server = TestServer::start("journal-lock-order", config, 1);
    let mut client = server.connect();
    server.handle.authorize_session_start();

    // Hold the journal mutex while session.start runs in another thread.
    let journal_guard = journal.lock().expect("hold journal");
    let start_thread = thread::spawn(move || {
        let resp = client.request("session.start", None, json!({}));
        (resp, client)
    });

    // Wait until session.start has updated ServerState (without waiting on journal lock).
    let state_visible = wait_until(1_000, || server.handle.has_active_session());
    drop(journal_guard);
    let (resp, client) = start_thread.join().expect("start thread");
    assert!(
        state_visible,
        "ServerState mutex must be released before journal flush blocks"
    );
    assert!(resp.ok, "session.start failed: {:?}", resp.error);
    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn reviewed_folder_trash_is_exact_and_single_use() {
    use skynetd::adapters::{AdapterConfig, AdapterRegistry};
    use skynetd::input::CancellationToken;
    use skynetd::server::{ActionExecutor, ExecutionOutcome};
    use std::sync::Arc;

    struct Fixture(AdapterRegistry);
    impl ActionExecutor for Fixture {
        fn execute(&self, action: &ActionProposal, _: u64) -> ExecutionOutcome {
            self.0.execute(action, &CancellationToken::new())
        }
        fn cancel_connection(&self, _: u64) {}
        fn cancel_all(&self) {}
    }

    let root = fresh_dir("review-folder");
    let folder = root.join("ordinary");
    fs::create_dir(&folder).unwrap();
    fs::write(folder.join("fixture"), "unchanged").unwrap();
    let decision = root.join("decision.txt");
    let registry = AdapterRegistry::new(AdapterConfig {
        fixture_state_dir: Some(root.clone()),
        ..Default::default()
    });
    let mut policy = PolicyConfig::default();
    registry.register_policy(&mut policy);
    let server = TestServer::start(
        "folder-confirm",
        ServerConfig {
            policy,
            surface_launcher: actor_launcher(&decision, "none"),
            executor: Some(Arc::new(Fixture(registry))),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, _) = start_session(&mut client, &server.handle);
    server.handle.set_observation(target());
    let payload = json!({"action":{
        "v":1,"id":"folder", "action":"adapter.delete", "effect":"delete",
        "target":action_target_value(), "timeout_ms":2000,
        "parameters":{"path":folder, "mode":"trash"}
    }});
    for forbidden in [
        "~",
        "$HOME",
        "/home",
        "/home/fixture/",
        "/home/fixture/*",
        "/root",
    ] {
        let mut dangerous = payload.clone();
        dangerous["action"]["parameters"]["path"] = json!(forbidden);
        let denied = client.request("action.propose", Some(&session), dangerous);
        assert_error_code(&denied, ErrorCode::PolicyDenied);
        assert!(server.handle.pending_confirmation_view().is_none());
    }
    let result = client.request("action.propose", Some(&session), payload);
    assert_eq!(result.result.unwrap()["decision"], "confirm");
    let view = server.handle.pending_confirmation_view().unwrap();
    assert!(view.summary.contains(folder.to_str().unwrap()));
    assert!(folder.exists());
    assert!(!root.join("trash").exists());
    fs::write(decision, "approve\n").unwrap();
    assert!(wait_until(3000, || matches!(
        wait_for_decision(&server.handle, Duration::from_millis(50)),
        Ok(Some(ConfirmationOutcome::Approved(_)))
    )));
    assert!(
        server
            .handle
            .last_confirmation_resolution()
            .unwrap()
            .executed
    );
    assert!(!folder.exists());
    assert_eq!(
        fs::read_to_string(root.join("trash/ordinary/fixture")).unwrap(),
        "unchanged"
    );
    assert!(
        wait_for_decision(&server.handle, Duration::from_millis(10))
            .unwrap()
            .is_none()
    );
    drop(client);
    server.finish();
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn raw_text_focus_change_and_desktop_pause_block_dispatch() {
    let root = fresh_dir("text-guard");
    let decision = root.join("decision.txt");
    let server = TestServer::start(
        "text-guard",
        ServerConfig {
            desktop_check: Some(std::sync::Arc::new(|| false)),
            surface_launcher: actor_launcher(&decision, "none"),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, _) = start_session(&mut client, &server.handle);
    let startup = client.request(
        "action.propose",
        Some(&session),
        json!({"action":wait_action_value()}),
    );
    assert_error_code(&startup, ErrorCode::InjectionSuspended);
    server.handle.set_desktop_check(|| true);
    assert!(server.handle.resume());
    server.handle.set_observation(target());
    let payload = |text: &str| {
        json!({"action":{
            "v":1,"id":"raw", "action":"type", "effect":"unknown","text":text,
            "target":action_target_value(), "timeout_ms":2000
        }})
    };
    for text in ["one\ntwo", "one\rtwo", "one\0two", "token = fixture"] {
        let reply = client.request("action.propose", Some(&session), payload(text));
        assert!(!reply.ok);
        assert!(server.handle.pending_confirmation_view().is_none());
    }
    let reply = client.request("action.propose", Some(&session), payload("ordinary"));
    assert_eq!(reply.result.unwrap()["decision"], "confirm");
    let mut other = target();
    other.address = Some("0xdef".into());
    server.handle.set_observation(other);
    fs::write(decision, "approve\n").unwrap();
    assert!(wait_until(3000, || {
        let _ = wait_for_decision(&server.handle, Duration::from_millis(50));
        server.handle.last_confirmation_resolution().is_some()
    }));
    assert!(
        !server
            .handle
            .last_confirmation_resolution()
            .unwrap()
            .executed
    );
    server.handle.set_desktop_check(|| false);
    let denied = client.request(
        "action.propose",
        Some(&session),
        json!({"action":wait_action_value()}),
    );
    assert_error_code(&denied, ErrorCode::InjectionSuspended);
    assert!(!server.handle.resume());
    server.handle.set_desktop_check(|| true);
    server.handle.set_expected_vt(Some(2));
    assert!(server.handle.is_paused().is_some());
    assert!(server.handle.resume());
    drop(client);
    server.finish();
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn surface_disconnect_restart_pins_pid_and_discards_session() {
    let root = fresh_dir("surface-restart");
    let decision = root.join("choice");
    let mut broker = ConfirmationBroker::new(
        actor_launcher(&decision, "none"),
        effective_uid(),
        Duration::from_secs(2),
    );
    let proposal = valid_proposal();
    let old = broker.request(&proposal, 20).unwrap();
    fs::write(&decision, "exit\n").unwrap();
    // Until the broker closes the private channel it owns an unreaped child.
    // Linux cannot reuse this PID for a different sender during authentication.
    let stat = format!("/proc/{}/stat", old.surface_pid);
    assert!(wait_until(2000, || fs::read_to_string(&stat)
        .is_ok_and(|s| s.contains(") Z "))));
    assert!(broker.poll_decision(Some(Duration::from_secs(1))).is_err());
    assert!(!broker.injection_suspended());
    assert_eq!(broker.issued_count(), 0);
    fs::write(&decision, "deny\n").unwrap();
    let new = broker.request(&proposal, 20).unwrap();
    assert_ne!(old.confirmation_id, new.confirmation_id);
    assert_ne!(old.nonce, new.nonce);
    assert_eq!(
        broker.poll_decision(None).unwrap(),
        Some(ConfirmationOutcome::Denied)
    );
    assert_eq!(broker.issued_count(), 0);
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn consequential_approvals_are_fresh_even_for_identical_actions() {
    let root = fresh_dir("per-action");
    let choice = root.join("choice");
    let mut broker = ConfirmationBroker::new(
        actor_launcher(&choice, "none"),
        effective_uid(),
        Duration::from_secs(2),
    );
    let mut config = PolicyConfig::default();
    config.confirm_effects.clear();
    for (name, effect, parameters, risk) in [
        (
            "send",
            Effect::Send,
            json!({"draft_id":"a","recipient":"test@example.invalid"}),
            "send a message",
        ),
        (
            "delete",
            Effect::Delete,
            json!({"path":"draft.txt"}),
            "remove the listed item",
        ),
        (
            "trash",
            Effect::Delete,
            json!({"path":"fixture/draft.txt","mode":"trash"}),
            "remove the listed item",
        ),
        (
            "upload",
            Effect::Upload,
            json!({"path":"draft.txt","destination":"fixture"}),
            "disclose the listed data",
        ),
    ] {
        // Even a mistakenly routine registration must not waive approval.
        config = config.trust_adapter(name, TrustedAdapter::routine(effect));
        let engine = skynet_protocol::PolicyEngine::new(config.clone());
        let proposal: ActionProposal = serde_json::from_value(json!({
            "v":1,"id":"same","action":format!("adapter.{name}"),"effect":effect,
            "target":action_target_value(),"parameters":parameters,"timeout_ms":1000
        }))
        .unwrap();
        let observation = ObservationState::new(target());
        let ctx = PolicyContext::new(
            SessionMode::Permissive,
            true,
            BudgetSnapshot::from_budget(&SessionBudget::default()),
            Some(&observation),
        );
        let mut previous = None;
        for _ in 0..2 {
            assert!(engine.evaluate_proposal(&proposal, &ctx).is_confirm());
            let view = broker.request(&proposal, 20).unwrap();
            assert_eq!(view.action_hash, action_hash(&proposal).unwrap());
            assert!(view.summary.contains(&format!("adapter.{name}")));
            assert!(view.summary.contains(risk));
            assert!(view.summary.contains(&parameters.to_string()));
            assert_ne!(previous.as_ref(), Some(&view.nonce));
            previous = Some(view.nonce);
            assert!(broker.injection_suspended());
            fs::write(&choice, "approve\n").unwrap();
            let Some(ConfirmationOutcome::Approved(cap)) = broker.poll_decision(None).unwrap()
            else {
                panic!("missing decision")
            };
            fs::remove_file(&choice).unwrap();
            let now = skynetd::server::now_seconds();
            broker
                .redeem(&cap, &proposal, target().observation_seq, now)
                .unwrap();
            assert_eq!(
                broker.redeem(&cap, &proposal, target().observation_seq, now),
                Err(ConfirmationError::ReplayedApproval)
            );
        }
    }
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn restricted_prompt_uses_one_child_per_approval_and_rechecks_focus() {
    use skynetd::context::{CompositorState, ContextProvider};
    use std::sync::{Arc, Mutex};

    struct Focus(Mutex<String>);
    impl ContextProvider for Focus {
        fn snapshot(&self) -> Result<CompositorState, String> {
            let active =
                json!({"address":"0xabc","mapped":true,"class":*self.0.lock().unwrap(),"pid":123});
            CompositorState::from_hyprctl_with_active(
                &json!([active]).to_string(),
                "[]",
                None,
                Some(&active.to_string()),
            )
            .map_err(|err| err.to_string())
        }
    }
    let root = fresh_dir("restricted");
    let choice = root.join("choice");
    let focus = Arc::new(Focus(Mutex::new("fixture".to_owned())));
    let mut policy = skynetd::policy::rules::production(&target(), true);
    policy.restricted_terminal = Some(env!("CARGO_BIN_EXE_skynetd").into());
    let journal = skynetd::journal::DaemonJournal::open(root.join("audit"), 128 * 1024).unwrap();
    let log = journal.current_path().to_owned();
    let server = TestServer::start(
        "restricted",
        ServerConfig {
            journal: Some(Arc::new(Mutex::new(journal))),
            policy,
            context_provider: Some(focus.clone()),
            surface_launcher: actor_launcher(&choice, "none"),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, token) = start_session(&mut client, &server.handle);
    server.handle.set_observation(target());
    let payload = |command: &str| {
        json!({"action":{
            "v":1,"id":"token=fixture-canary","action":"terminal.command","effect":"unknown",
            "target":action_target_value(),"timeout_ms":2000,"utf8_command_with_enter":command
        }})
    };
    for command in [
        "",
        "status\n",
        "status\r",
        "status\0",
        "echo $(id)",
        "echo 'quoted'",
        "sh",
    ] {
        assert!(
            !client
                .request("action.propose", Some(&session), payload(command))
                .ok
        );
        assert!(!server.handle.injection_suspended());
    }
    *focus.0.lock().unwrap() = "kitty".into();
    assert!(
        !client
            .request("action.propose", Some(&session), payload("status"))
            .ok
    );
    *focus.0.lock().unwrap() = "fixture".into();
    let pending = client.request("action.propose", Some(&session), payload("status"));
    assert_eq!(pending.result.unwrap()["decision"], "confirm");
    assert!(server.handle.injection_suspended());
    server.handle.authorize_session_rebind(&session);
    let rebound = client.request(
        "session.rebind",
        Some(&session),
        json!({"recovery_token":token}),
    );
    assert!(rebound.ok, "{rebound:?}");
    assert!(!server.handle.injection_suspended());
    let cancelled = server.handle.last_confirmation_resolution().unwrap();
    assert!(!cancelled.approved && !cancelled.executed);
    assert_eq!(cancelled.error.as_deref(), Some("session_rebound"));
    server.handle.set_observation(target());
    let mut previous = None;
    for change_focus in [false, true] {
        let payload = payload("echo café");
        let response = client.request("action.propose", Some(&session), payload.clone());
        assert_eq!(response.result.unwrap()["decision"], "confirm");
        let view = server.handle.pending_confirmation_view().unwrap();
        assert!(view.summary.contains("\"echo café\""));
        assert!(view.summary.contains("press Enter"));
        let generation = view
            .summary
            .split_once("clean prompt ")
            .unwrap()
            .1
            .to_owned();
        assert_eq!(generation.len(), 32);
        assert_ne!(previous.as_ref(), Some(&generation));
        previous = Some(generation);
        let proposal: ActionProposal = serde_json::from_value(payload["action"].clone()).unwrap();
        assert_eq!(view.action_hash, action_hash(&proposal).unwrap());
        if change_focus {
            *focus.0.lock().unwrap() = "different".into();
        }
        fs::write(&choice, "approve\n").unwrap();
        assert!(matches!(
            wait_for_decision(&server.handle, Duration::from_secs(2)),
            Ok(Some(ConfirmationOutcome::Approved(_)))
        ));
        fs::remove_file(&choice).unwrap();
        let resolution = server.handle.last_confirmation_resolution().unwrap();
        assert_eq!(resolution.executed, !change_focus, "{resolution:?}");
    }
    drop(client);
    server.finish();
    let audit = fs::read_to_string(log).unwrap();
    for event in [
        "action.proposed",
        "policy.decision",
        "action.result",
        "confirmation.resolved",
    ] {
        assert!(audit.contains(event), "{event} missing");
    }
    for secret in ["fixture-canary", "café", &token] {
        assert!(!audit.contains(secret));
    }
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn animated_monitor_screenshot_still_requires_bound_approval() {
    let root = fresh_dir("animated-shot");
    let choice = root.join("choice");
    let policy = PolicyConfig {
        screenshot_dir: Some(root.clone()),
        ..PolicyConfig::default().allow_executable("/usr/bin/grim")
    };
    let server = TestServer::start(
        "animated-shot",
        ServerConfig {
            policy,
            surface_launcher: actor_launcher(&choice, "none"),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, _) = start_session(&mut client, &server.handle);
    let monitor = |seq, name: &str| Target {
        kind: TargetKind::Monitor,
        connector: Some(name.into()),
        address: None,
        observation_seq: seq,
    };
    let output = root.join("shot.png");
    let payload = json!({"action":{
        "v":1,"id":"shot","action":"run_program","effect":"unknown","shell":false,
        "executable":"/usr/bin/grim","argv":["-o","HEADLESS-1",output],
        "target":monitor(10, "HEADLESS-1"),"timeout_ms":2000
    }});
    for current in [monitor(11, "HEADLESS-2"), monitor(9, "HEADLESS-1")] {
        server.handle.set_observation(current);
        let denied = client.request("action.propose", Some(&session), payload.clone());
        assert_error_code(&denied, ErrorCode::StaleTarget);
    }
    server.handle.set_observation(monitor(11, "HEADLESS-1"));
    for argv in [
        json!(["-g", "HEADLESS-1", output]),
        json!(["-o", "HEADLESS-1", output, "extra"]),
        json!(["-o", "HEADLESS-2", output]),
    ] {
        let mut invalid = payload.clone();
        invalid["action"]["argv"] = argv;
        let denied = client.request("action.propose", Some(&session), invalid);
        assert_error_code(&denied, ErrorCode::PolicyDenied);
    }
    let pending = client.request("action.propose", Some(&session), payload);
    assert_eq!(pending.result.expect("confirmation")["decision"], "confirm");
    server.handle.set_observation(monitor(12, "HEADLESS-1"));
    fs::write(&choice, "approve\n").unwrap();
    wait_for_decision(&server.handle, Duration::from_secs(2)).unwrap();
    assert!(
        server
            .handle
            .last_confirmation_resolution()
            .unwrap()
            .executed
    );
    drop(client);
    server.finish();
    let _ = fs::remove_dir_all(root);
}

#[test]
fn scoped_workspace_requires_a_focused_output_but_no_existing_window() {
    use skynetd::context::{CompositorState, ContextProvider};
    use std::sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    };

    struct Output(AtomicBool);
    impl ContextProvider for Output {
        fn snapshot(&self) -> Result<CompositorState, String> {
            let monitors = json!([{"id":0, "name":"HEADLESS-1", "width":1920, "height":1080,
                "x":0, "y":0, "scale":1.0, "transform":0, "disabled":false,
                "focused":self.0.load(Ordering::SeqCst)}]);
            CompositorState::from_hyprctl("[]", &monitors.to_string(), None)
                .map_err(|err| err.to_string())
        }
    }
    let output = Arc::new(Output(AtomicBool::new(false)));
    let target = Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some("HEADLESS-1".into()),
        observation_seq: 1,
    };
    let root = fresh_dir("monitor-focus");
    let choice = root.join("choice");
    let policy = skynetd::policy::rules::production(&target, false)
        .trust_adapter("workspace", TrustedAdapter::routine(Effect::Workspace));
    let server = TestServer::start(
        "monitor-focus",
        ServerConfig {
            policy,
            mode: SessionMode::Strict,
            context_provider: Some(output.clone()),
            surface_launcher: actor_launcher(&choice, "none"),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, _) = start_session(&mut client, &server.handle);
    server.handle.set_observation(target.clone());
    let payload = json!({"action":{
        "v":1,"id":"ws","action":"adapter.workspace","effect":"workspace",
        "target":target,"timeout_ms":2000,"parameters":{"workspace":2}
    }});
    let denied = client.request("action.propose", Some(&session), payload.clone());
    assert_error_code(&denied, ErrorCode::StaleTarget);
    output.0.store(true, Ordering::SeqCst);
    server.handle.set_observation(Target {
        observation_seq: 2,
        ..target
    });
    let pending = client.request("action.propose", Some(&session), payload);
    assert_eq!(pending.result.unwrap()["decision"], "confirm");
    output.0.store(false, Ordering::SeqCst);
    fs::write(&choice, "approve\n").unwrap();
    assert!(matches!(
        wait_for_decision(&server.handle, Duration::from_secs(2)),
        Ok(Some(ConfirmationOutcome::Approved(_)))
    ));
    let resolution = server.handle.last_confirmation_resolution().unwrap();
    assert!(!resolution.executed);
    assert_eq!(resolution.error.as_deref(), Some("stale_target"));
    drop(client);
    server.finish();
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn pinned_unfocused_monitor_click_checks_target_monitor_window_not_active_monitor() {
    use skynetd::context::{CompositorState, ContextProvider};
    use std::sync::{Arc, Mutex};

    struct DualMonitor(Mutex<String>);
    impl ContextProvider for DualMonitor {
        fn snapshot(&self) -> Result<CompositorState, String> {
            let secondary_class = self.0.lock().unwrap().clone();
            let monitors = json!([
                {"id":0, "name":"HEADLESS-1", "width":1920, "height":1080,
                 "x":0, "y":0, "scale":1.0, "transform":0, "disabled":false,
                 "focused":true, "activeWorkspace":{"id":1}},
                {"id":1, "name":"HEADLESS-2", "width":1280, "height":720,
                 "x":1920, "y":0, "scale":1.0, "transform":0, "disabled":false,
                 "focused":false, "activeWorkspace":{"id":2}}
            ]);
            let clients = json!([
                {"address":"0x111", "mapped":true, "hidden":false, "at":[0,0],
                 "size":[1920,1080], "workspace":{"id":1,"name":"1"}, "floating":false,
                 "monitor":0, "class":"dev.skynet.source", "title":"Fixture Primary",
                 "fullscreen":1, "focusHistoryID":0, "pid":101},
                {"address":"0x222", "mapped":true, "hidden":false, "at":[1920,0],
                 "size":[1280,720], "workspace":{"id":2,"name":"2"}, "floating":false,
                 "monitor":1, "class":secondary_class, "title":"Fixture Secondary",
                 "fullscreen":1, "focusHistoryID":1, "pid":102}
            ]);
            CompositorState::from_hyprctl(&clients.to_string(), &monitors.to_string(), None)
                .map_err(|err| err.to_string())
        }
    }

    let state = Arc::new(DualMonitor(Mutex::new("dev.skynet.fixture".into())));
    let target = Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some("HEADLESS-2".into()),
        observation_seq: 1,
    };
    let mut policy = skynetd::policy::rules::production(&target, false);
    policy.allowed_commands.insert("dev.skynet.fixture".into());
    policy.allowed_commands.insert("dev.skynet.source".into());

    let root = fresh_dir("unfocused-monitor-click");
    let choice = root.join("choice");
    let server = TestServer::start(
        "unfocused-monitor-click",
        ServerConfig {
            policy,
            mode: SessionMode::Balanced,
            context_provider: Some(state.clone()),
            surface_launcher: actor_launcher(&choice, "none"),
            ..ServerConfig::default()
        },
        1,
    );
    let mut client = server.connect();
    let (session, _) = start_session(&mut client, &server.handle);
    server.handle.set_observation(target.clone());

    // Keyboard input must still require HEADLESS-2 to be focused.
    let typing = json!({"action":{
        "v":1,"id":"type-2","action":"type","effect":"unknown",
        "target":target,"timeout_ms":2000,"text":"hi"
    }});
    let denied_type = client.request("action.propose", Some(&session), typing);
    assert_error_code(&denied_type, ErrorCode::StaleTarget);

    // Even when active monitor 1 hosts an allowed class, a disallowed window
    // on unfocused monitor 2 must be denied.
    *state.0.lock().unwrap() = "bitwarden".into();
    let denied_app = client.request(
        "action.propose",
        Some(&session),
        json!({"action":{
            "v":1,"id":"click-disallowed","action":"click","effect":"unknown",
            "target":target,"timeout_ms":2000,"x":0.5,"y":0.5,"button":"left","count":1
        }}),
    );
    assert_error_code(&denied_app, ErrorCode::PolicyDenied);

    // Switching the window on HEADLESS-2 back to an allowed class lets the
    // pointer click reach confirmation (without weakening monitor focus for keys).
    *state.0.lock().unwrap() = "dev.skynet.fixture".into();
    let click = json!({"action":{
        "v":1,"id":"click-2","action":"click","effect":"unknown",
        "target":target,"timeout_ms":2000,"x":0.5,"y":0.5,"button":"left","count":1
    }});
    let allowed = client.request("action.propose", Some(&session), click);
    assert!(
        allowed.ok,
        "expected allowed click on HEADLESS-2: {allowed:?}"
    );
    assert_eq!(allowed.result.unwrap()["decision"], "confirm");

    drop(client);
    server.finish();
    fs::remove_dir_all(root).unwrap();
}
