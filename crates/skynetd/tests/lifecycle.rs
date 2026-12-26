//! Task 8 lifecycle, watchdog, capture/input integration, journal, and audit
//! tests. Native compositor checks run through `scripts/test-lifecycle`.

use std::collections::HashSet;
use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use skynet_protocol::{
    ActionProposal, Effect, ErrorCode, PolicyConfig, Response, SessionBudget, Target, TargetKind,
    TrustedAdapter, sha256_hex,
};
use skynetd::capture::{CaptureError, CaptureRequest, Observation, Transform};
use skynetd::confirmation::SurfaceLauncher;
use skynetd::context::{LogicalGeometry, PixelGeometry};
use skynetd::coordinates::LayoutBounds;
use skynetd::frames::BgraFrame;
use skynetd::input::{CancellationToken, InputBackend, InputError, InputReceipt, NativeAction};
use skynetd::journal::{
    DaemonJournal, JOURNAL_FILE, JOURNAL_PREVIOUS_FILE, read_records, resolve_journal_dir_from,
};
use skynetd::server::{ActionExecutor, DaemonHandle, ExecutionOutcome, FrameReader, write_frame};
use skynetd::service::{
    CapturedFrameData, CapturedObservation, DaemonService, ServiceCapture, ServiceConfig,
};

static TEST_COUNTER: AtomicUsize = AtomicUsize::new(1);

fn fresh_dir(name: &str) -> PathBuf {
    let path = std::env::temp_dir().join(format!(
        "skynetd-lifecycle-{}-{}-{}",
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

fn entity_target() -> Target {
    Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 0,
    }
}

fn wait_action(seq: u64) -> Value {
    json!({
        "v": 1,
        "id": "wait-1",
        "action": "wait",
        "target": {"kind": "window", "address": "0xabc", "observation_seq": seq},
        "ms": 10,
        "effect": "unknown",
        "timeout_ms": 1000
    })
}

fn click_action(seq: u64) -> Value {
    json!({
        "v": 1,
        "id": "click-1",
        "action": "click",
        "target": {"kind": "window", "address": "0xabc", "observation_seq": seq},
        "x": 0.5,
        "y": 0.5,
        "button": "left",
        "count": 1,
        "effect": "unknown",
        "timeout_ms": 1000
    })
}

fn drag_action(seq: u64) -> Value {
    json!({
        "v": 1,
        "id": "drag-1",
        "action": "drag",
        "target": {"kind": "window", "address": "0xabc", "observation_seq": seq},
        "from": {"x": 0.2, "y": 0.3},
        "to": {"x": 0.8, "y": 0.7},
        "duration_ms": 5000,
        "effect": "unknown",
        "timeout_ms": 6000
    })
}

fn type_action(seq: u64, text: &str) -> Value {
    json!({
        "v": 1,
        "id": "type-secret",
        "action": "type",
        "target": {"kind": "window", "address": "0xabc", "observation_seq": seq},
        "text": text,
        "effect": "unknown",
        "timeout_ms": 1000
    })
}

type CaptureRelease = Arc<(Mutex<bool>, std::sync::Condvar)>;

fn observation(target: &Target, seq: u64) -> Observation {
    let mut target = target.clone();
    target.observation_seq = seq;
    Observation {
        active_window: None,
        seq,
        target,
        captured_at: 1_766_000_000.123,
        logical_geometry: LogicalGeometry::new(0.0, 0.0, 1920.0, 1080.0, 1.0),
        pixel_geometry: PixelGeometry {
            width: 4,
            height: 3,
        },
        transform: Transform::Normal,
        cursor_present: false,
        overlays_present: false,
    }
}

struct FakeCapture {
    requests: Option<Sender<CaptureRequest>>,
    target: Target,
    calls: Arc<AtomicUsize>,
    entered: Option<Sender<()>>,
    release: Option<Arc<(Mutex<bool>, std::sync::Condvar)>>,
    fail: Arc<AtomicBool>,
}

impl FakeCapture {
    fn new(target: Target) -> (Self, Arc<AtomicUsize>) {
        let calls = Arc::new(AtomicUsize::new(1));
        (
            Self {
                target,
                calls: calls.clone(),
                requests: None,
                entered: None,
                release: None,
                fail: Arc::new(AtomicBool::new(false)),
            },
            calls,
        )
    }

    fn blocking(target: Target) -> (Self, Arc<AtomicUsize>, Receiver<()>, CaptureRelease) {
        let calls = Arc::new(AtomicUsize::new(1));
        let (tx, rx) = mpsc::channel();
        let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
        (
            Self {
                target,
                calls: calls.clone(),
                requests: None,
                entered: Some(tx),
                release: Some(release.clone()),
                fail: Arc::new(AtomicBool::new(false)),
            },
            calls,
            rx,
            release,
        )
    }
}

impl ServiceCapture for FakeCapture {
    fn capture(&mut self, request: CaptureRequest) -> Result<CapturedObservation, CaptureError> {
        if let Some(tx) = &self.requests {
            tx.send(request).unwrap();
        }
        let call_index = self.calls.fetch_add(1, Ordering::SeqCst);
        if let Some(entered) = &self.entered {
            let _ = entered.send(());
        }
        if let Some(release) = &self.release {
            let (lock, condition) = &**release;
            let mut guard = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            while !*guard {
                let (next, timeout) = condition
                    .wait_timeout(guard, Duration::from_millis(50))
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                guard = next;
                if timeout.timed_out() {
                    break;
                }
            }
        }
        if self.fail.load(Ordering::SeqCst) {
            return Err(CaptureError::CaptureFailed {
                reason: "fixture capture failure".to_owned(),
            });
        }
        let target = self.target.clone();
        let frame = BgraFrame {
            data: vec![0x40; 4 * 3 * 4],
            target: target.clone(),
            width: 4,
            height: 3,
            stride: 16,
            timestamp: 1_766_000_000.123 + call_index as f64,
        };
        let observation = observation(&target, 1000 + call_index as u64);
        Ok(CapturedObservation {
            observation,
            frame: CapturedFrameData::Pixels(frame),
        })
    }
}

struct FakeExecutor {
    calls: Mutex<Vec<String>>,
    connections: Mutex<Vec<u64>>,
    observation_seq: Mutex<Option<u64>>,
    started: Mutex<Option<Sender<String>>>,
    block: AtomicBool,
    release: AtomicBool,
    fail: AtomicBool,
    cancel_all: AtomicBool,
    cancel_all_calls: AtomicUsize,
    cancelled_connections: Mutex<HashSet<u64>>,
}

impl FakeExecutor {
    fn new() -> (Arc<Self>, Receiver<String>) {
        let (tx, rx) = mpsc::channel();
        (
            Arc::new(Self {
                calls: Mutex::new(Vec::new()),
                connections: Mutex::new(Vec::new()),
                observation_seq: Mutex::new(None),
                started: Mutex::new(Some(tx)),
                block: AtomicBool::new(false),
                release: AtomicBool::new(false),
                fail: AtomicBool::new(false),
                cancel_all: AtomicBool::new(false),
                cancel_all_calls: AtomicUsize::new(0),
                cancelled_connections: Mutex::new(HashSet::new()),
            }),
            rx,
        )
    }

    fn call_count(&self) -> usize {
        self.calls.lock().expect("calls").len()
    }

    fn set_blocking(&self) {
        self.block.store(true, Ordering::SeqCst);
        self.release.store(false, Ordering::SeqCst);
        self.cancel_all.store(false, Ordering::SeqCst);
    }

    fn set_failing(&self) {
        self.fail.store(true, Ordering::SeqCst);
    }

    fn release(&self) {
        self.release.store(true, Ordering::SeqCst);
    }
}

impl ActionExecutor for FakeExecutor {
    fn execute_observed(
        &self,
        proposal: &ActionProposal,
        connection_id: u64,
        token: CancellationToken,
        observation: Option<&Observation>,
    ) -> ExecutionOutcome {
        *self.observation_seq.lock().unwrap() = observation.map(|frame| frame.seq);
        self.execute_guarded(proposal, connection_id, token)
    }

    fn execute(&self, proposal: &ActionProposal, connection_id: u64) -> ExecutionOutcome {
        self.calls.lock().expect("calls").push(proposal.id.clone());
        self.connections
            .lock()
            .expect("connections")
            .push(connection_id);
        if let Some(started) = self.started.lock().expect("started").as_ref() {
            let _ = started.send(proposal.id.clone());
        }
        if self.block.load(Ordering::SeqCst) {
            loop {
                let cancelled = self.cancel_all.load(Ordering::SeqCst)
                    || self
                        .cancelled_connections
                        .lock()
                        .expect("cancelled connections")
                        .contains(&connection_id);
                if cancelled {
                    return ExecutionOutcome::failure(
                        1,
                        ErrorCode::InjectionSuspended,
                        "cancelled by daemon lifecycle",
                    );
                }
                if self.release.load(Ordering::SeqCst) {
                    break;
                }
                thread::sleep(Duration::from_millis(5));
            }
        }
        if self.fail.load(Ordering::SeqCst) {
            return ExecutionOutcome::failure(1, ErrorCode::PolicyDenied, "fake_failure");
        }
        ExecutionOutcome::success(1, 1)
    }

    fn cancel_connection(&self, connection_id: u64) {
        self.cancelled_connections
            .lock()
            .expect("cancelled connections")
            .insert(connection_id);
    }

    fn cancel_all(&self) {
        self.cancel_all.store(true, Ordering::SeqCst);
        self.cancel_all_calls.fetch_add(1, Ordering::SeqCst);
    }
}

struct LifeClient {
    stream: UnixStream,
    reader: FrameReader,
    next_id: u64,
}

impl LifeClient {
    fn connect(path: &Path) -> io::Result<Self> {
        let stream = UnixStream::connect(path)?;
        stream.set_read_timeout(Some(Duration::from_secs(10)))?;
        Ok(Self {
            stream,
            reader: FrameReader::new(),
            next_id: 1,
        })
    }

    fn request(&mut self, op: &str, handle: Option<&str>, payload: Value) -> Response {
        let id = format!("r{}", self.next_id);
        self.next_id += 1;
        let value = json!({
            "id": id,
            "op": op,
            "session_handle": handle,
            "payload": payload,
        });
        write_frame(&self.stream, &value, None).expect("write request");
        let frame = match self.reader.read(&self.stream) {
            Ok(Some(frame)) => frame,
            Ok(None) => panic!("read response failed: eof"),
            Err(error) => panic!("read response failed: {error:?}"),
        };
        let response: Response = serde_json::from_value(frame.value).expect("response");
        assert_eq!(response.id, id);
        response
    }

    fn send_value(&mut self, value: &Value) -> io::Result<()> {
        write_frame(&self.stream, value, None).map_err(|error| io::Error::other(error.message))
    }
}

fn wait_until(timeout_ms: u64, mut check: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    while Instant::now() < deadline {
        if check() {
            return true;
        }
        thread::sleep(Duration::from_millis(10));
    }
    check()
}

fn wait_socket(path: &Path) {
    assert!(
        wait_until(3_000, || path.exists()),
        "daemon socket did not appear at {}",
        path.display()
    );
}

fn start_session_full(client: &mut LifeClient, handle: &DaemonHandle) -> (String, String) {
    handle.authorize_session_start();
    let response = client.request("session.start", None, json!({}));
    assert!(response.ok, "session.start failed: {:?}", response.error);
    let result = response.result.expect("session result");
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

fn start_session(client: &mut LifeClient, handle: &DaemonHandle) -> String {
    start_session_full(client, handle).0
}

fn wait_for_observation(service: &DaemonService) -> Observation {
    let mut observation = None;
    assert!(
        wait_until(3_000, || {
            observation = service.latest_observation();
            observation.is_some()
        }),
        "capture did not publish an observation"
    );
    observation.expect("observation")
}

fn stop_service(
    service: &DaemonService,
    handle: JoinHandle<Result<(), skynetd::service::ServiceError>>,
) {
    service.stop();
    assert!(!service.resume_after_user_review());
    assert!(service.is_paused().is_some());
    match handle.join() {
        Ok(Ok(())) => {}
        Ok(Err(error)) => panic!("serve failed: {error}"),
        Err(_) => panic!("serve thread panicked"),
    }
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

fn base_config(
    name: &str,
    executor: Arc<dyn ActionExecutor>,
    capture: FakeCapture,
    target: Target,
) -> (ServiceConfig, PathBuf) {
    let dir = fresh_dir(name);
    let socket = dir.join("daemon.sock");
    let journal_dir = dir.join("state").join("skynet").join("daemon-journal");
    let mut config = ServiceConfig::new(&socket);
    config.journal_dir = Some(journal_dir.clone());
    config.capture_target = Some(target);
    config.capture = Some(Box::new(capture));
    config.capture_max_fps = 12;
    config.capture_max_width = Some(1280);
    config.server.executor = Some(executor);
    (config, dir)
}

#[test]
fn journal_resolves_default_overridden_and_state_directory_paths() {
    let home = PathBuf::from("/home/fixture");
    let xdg = PathBuf::from("/tmp/xdg-state");
    let state = PathBuf::from("/home/fixture/.local/state/skynet/daemon-journal");
    assert_eq!(
        resolve_journal_dir_from(Some(&home), None, None).expect("default"),
        home.join(".local/state/skynet/daemon-journal")
    );
    assert_eq!(
        resolve_journal_dir_from(Some(&home), Some(&xdg), None).expect("xdg"),
        xdg.join("skynet/daemon-journal")
    );
    assert_eq!(
        resolve_journal_dir_from(Some(&home), Some(&xdg), Some(&state)).expect("state dir"),
        state
    );
    assert_eq!(
        resolve_journal_dir_from(None, None, Some(Path::new("/custom/state:ignored")))
            .expect("colon list"),
        PathBuf::from("/custom/state")
    );
}

#[test]
fn journal_is_private_bounded_rotated_and_durable() {
    let dir = fresh_dir("journal-bounded");
    let journal_dir = dir.join("daemon-journal");
    let max_bytes = 2048_u64;
    {
        let mut journal = DaemonJournal::open(&journal_dir, max_bytes).expect("open");
        let first_epoch = journal.boot_epoch().to_owned();
        assert!(first_epoch.starts_with("boot_"));
        for index in 0..40 {
            journal
                .append(
                    "action.proposed",
                    Some("sess_0123456789abcdef0123456789abcdef"),
                    json!({"action_id": format!("a{index}"), "text": "x".repeat(40)}),
                )
                .expect("append");
        }
    }
    let dir_mode = fs::metadata(&journal_dir).expect("dir metadata").mode() & 0o777;
    let file_mode = fs::metadata(journal_dir.join(JOURNAL_FILE))
        .expect("file metadata")
        .mode()
        & 0o777;
    assert_eq!(dir_mode, 0o700);
    assert_eq!(file_mode, 0o600);
    let current_len = fs::metadata(journal_dir.join(JOURNAL_FILE))
        .expect("current")
        .len();
    let previous_len = fs::metadata(journal_dir.join(JOURNAL_PREVIOUS_FILE))
        .expect("previous")
        .len();
    assert!(current_len <= max_bytes, "current journal is unbounded");
    assert!(previous_len <= max_bytes, "previous journal is unbounded");
    let records = read_records(&journal_dir).expect("read");
    assert!(!records.is_empty());
    let seqs: Vec<u64> = records.iter().map(|record| record.seq).collect();
    assert!(
        seqs.windows(2).any(|pair| pair[0] + 1 == pair[1]),
        "rotated journal must preserve sequence order"
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn journal_repairs_partial_tail_before_next_append() {
    use std::io::Write as _;

    let dir = fresh_dir("journal-partial-tail");
    let journal_dir = dir.join("daemon-journal");
    {
        let mut journal = DaemonJournal::open(&journal_dir, 64 * 1024).expect("open");
        journal
            .append("daemon.started", None, json!({"pid": 1}))
            .expect("append");
    }
    let current = journal_dir.join(JOURNAL_FILE);
    {
        let mut file = fs::OpenOptions::new()
            .append(true)
            .open(&current)
            .expect("reopen tail");
        file.write_all(b"{\"v\":1,\"partial\":")
            .expect("partial write");
        file.sync_data().expect("sync partial");
    }
    {
        let mut journal = DaemonJournal::open(&journal_dir, 64 * 1024).expect("reopen repair");
        journal
            .append("daemon.started", None, json!({"pid": 2}))
            .expect("append after repair");
    }
    let text = fs::read_to_string(&current).expect("journal text");
    assert!(
        !text.contains("partial"),
        "incomplete trailing bytes must be truncated before the next append"
    );
    let records = read_records(&journal_dir).expect("records");
    assert_eq!(records.len(), 2);
    assert_eq!(records[0].kind, "daemon.started");
    assert_eq!(records[1].kind, "daemon.started");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn service_journals_boot_session_and_action_with_contiguous_sequences() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (mut config, dir) =
        base_config("journal-service", executor.clone(), capture, target.clone());
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    wait_socket(service.server().socket_path());

    let mut client = LifeClient::connect(service.server().socket_path()).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(response.ok, "wait action: {:?}", response.error);
    let rejected = client.request(
        "action.propose",
        Some("sess_0123456789abcdef0123456789abcdef"),
        json!({"action":wait_action(0)}),
    );
    assert!(!rejected.ok);
    let invalid = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action":{"text":"private-invalid-payload"}}),
    );
    assert!(!invalid.ok);

    let records = service.handle().journal_records().expect("journal");
    assert!(records.len() >= 3);
    let boot_epoch = service.boot_epoch().to_owned();
    for (index, record) in records.iter().enumerate() {
        assert_eq!(record.daemon_boot_epoch, boot_epoch);
        assert_eq!(record.seq, index as u64 + 1);
    }
    let kinds: Vec<&str> = records.iter().map(|record| record.kind.as_str()).collect();
    assert_eq!(kinds[0], "daemon.started");
    assert!(kinds.contains(&"session.started"));
    assert_eq!(
        kinds
            .iter()
            .filter(|kind| **kind == "action.proposed")
            .count(),
        1,
        "rejected cross-session and invalid requests must not create proposal records"
    );
    assert_eq!(kinds.iter().filter(|kind| **kind == "error").count(), 2);
    assert_eq!(
        kinds
            .iter()
            .filter(|kind| **kind == "action.dispatch")
            .count(),
        1
    );
    let raw = serde_json::to_string(&records).unwrap();
    assert!(!raw.contains("sess_0123456789abcdef0123456789abcdef"));
    assert!(!raw.contains("private-invalid-payload"));
    assert!(kinds.contains(&"policy.decision"));
    assert!(kinds.contains(&"action.dispatch"));
    assert!(kinds.contains(&"action.result"));
    assert_eq!(
        fs::metadata(service.journal_dir().join(JOURNAL_FILE))
            .expect("journal file")
            .mode()
            & 0o777,
        0o600
    );
    assert_eq!(
        fs::metadata(service.journal_dir())
            .expect("journal dir")
            .mode()
            & 0o777,
        0o700
    );

    stop_service(&service, serve_handle);
    assert!(!service.server().socket_path().exists());
    let _ = fs::remove_dir_all(&dir);
}

fn config_clone_without_backends(config: &mut ServiceConfig) -> ServiceConfig {
    let target = config.capture_target.clone();
    let socket = config.socket_path.clone();
    let journal_dir = config.journal_dir.clone();
    let capture = config.capture.take();
    let server = config.server.clone();
    ServiceConfig {
        socket_path: socket,
        server,
        journal_dir,
        journal_max_bytes: config.journal_max_bytes,
        watchdog_timeout: config.watchdog_timeout,
        stop_socket: config.stop_socket.clone(),
        capture_target: target,
        capture_max_width: config.capture_max_width,
        capture_max_fps: config.capture_max_fps,
        capture,
        input_factory: None,
        target_resolver: None,
        adapters: None,
    }
}

#[test]
fn stop_while_capture_is_waiting_returns_promptly() {
    let target = entity_target();
    let (capture, _calls, entered, release) = FakeCapture::blocking(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (config, dir) = base_config("stop-capture", executor, capture, target.clone());
    let service = DaemonService::start(config).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let _session = start_session(&mut client, &service.handle());
    assert!(
        entered.recv_timeout(Duration::from_secs(2)).is_ok(),
        "capture did not enter"
    );

    let started = Instant::now();
    service.stop();
    assert!(
        started.elapsed() < Duration::from_millis(600),
        "stop waited for blocked capture: {:?}",
        started.elapsed()
    );
    serve_handle.join().expect("serve join").expect("serve ok");
    let records = read_records(service.journal_dir()).expect("records");
    assert!(
        records
            .iter()
            .any(|record| record.kind == "stop" && record.data["source"] == "cli"),
        "stop must be journaled"
    );
    // Release the blocked fixture capture so the detached worker exits cleanly.
    {
        let (lock, condition) = &*release;
        *lock.lock().expect("release lock") = true;
        condition.notify_all();
    }
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn capture_pauses_when_idle_and_publishes_when_session_starts() {
    let target = entity_target();
    let (mut capture, calls) = FakeCapture::new(target.clone());
    let (tx, requests) = mpsc::channel();
    capture.requests = Some(tx);
    let (executor, _started) = FakeExecutor::new();
    let (config, dir) = base_config("capture-idle", executor, capture, target.clone());
    let service = DaemonService::start(config).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    thread::sleep(Duration::from_millis(150));
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "idle daemon must not capture"
    );

    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    assert!(wait_until(3_000, || calls.load(Ordering::SeqCst) >= 2));
    let observation = wait_for_observation(&service);
    assert!(observation.seq >= 1);
    assert_eq!(observation.target.observation_seq, observation.seq);

    let first = requests.recv_timeout(Duration::from_secs(1)).unwrap();
    let next = requests.recv_timeout(Duration::from_secs(1)).unwrap();
    assert_eq!(first.fresh_after_seq, None);
    assert_eq!(next.fresh_after_seq, Some(1001));
    assert!(next.deadline.is_some());

    // The backend continues returning the old window after replacement.
    let mut replacement = target.clone();
    replacement.address = Some("0xdef".into());
    service.set_capture_target(Some(replacement));
    let prior = calls.load(Ordering::SeqCst);
    assert!(wait_until(1_000, || calls.load(Ordering::SeqCst) >= prior + 2));
    assert!(service.latest_observation().is_none());
    let changed = requests
        .try_iter()
        .find(|r| r.target.address.as_deref() == Some("0xdef"))
        .unwrap();
    assert_eq!(changed.fresh_after_seq, None);
    let context = client.request("context.get", Some(&session_id), json!({}));
    assert!(context.result.unwrap()["observation"].is_null());
    service.set_capture_target(Some(target));
    assert!(wait_for_observation(&service).seq > observation.seq);

    service.handle().authorize_session_end(&session_id);
    let ended = client.request("session.end", Some(&session_id), json!({}));
    assert!(ended.ok, "session end: {:?}", ended.error);
    assert!(wait_until(1_000, || service.latest_observation().is_none()));
    let count_after_idle = calls.load(Ordering::SeqCst);
    thread::sleep(Duration::from_millis(200));
    assert_eq!(
        calls.load(Ordering::SeqCst),
        count_after_idle,
        "capture must pause once the session ends"
    );
    assert!(service.handle().outstanding_lease_count() == 0);
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn animated_monitor_screenshot_supplies_current_frame_to_executor() {
    let target = Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some("HEADLESS-1".into()),
        observation_seq: 0,
    };
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    let (mut config, dir) = base_config("shot-frame", executor.clone(), capture, target);
    let decision = dir.join("decision");
    config.server.surface_launcher = actor_launcher(&decision, "none");
    config.server.policy = PolicyConfig {
        screenshot_dir: Some(dir.clone()),
        ..PolicyConfig::default().allow_executable("/usr/bin/grim")
    };
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let server = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path();
    wait_socket(socket);
    let mut client = LifeClient::connect(socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let first = wait_for_observation(&service);
    assert!(wait_until(1500, || service
        .latest_observation()
        .is_some_and(|o| o.seq > first.seq)));
    let response = client.request(
        "action.propose",
        Some(&id),
        json!({"action":{
            "v":1,"id":"shot","action":"run_program","effect":"unknown","shell":false,
            "executable":"/usr/bin/grim","argv":["-o","HEADLESS-1",dir.join("shot.png")],
            "target":first.target,"timeout_ms":2000
        }}),
    );
    assert_eq!(response.result.unwrap()["decision"], "confirm");
    fs::write(decision, "approve\n").unwrap();
    started.recv_timeout(Duration::from_secs(3)).unwrap();
    let supplied = *executor.observation_seq.lock().unwrap();
    stop_service(&service, server);
    let _ = fs::remove_dir_all(dir);
    assert!(supplied.is_some_and(|seq| seq > first.seq), "{supplied:?}");
}

#[test]
fn approved_monitor_screenshot_survives_window_focus_changes() {
    use skynetd::context::{CompositorState, ContextProvider, HyprlandEvent};

    struct Focus {
        active: Option<&'static str>,
        on_snapshot: Mutex<Option<Box<dyn FnOnce() + Send>>>,
    }
    impl ContextProvider for Focus {
        fn snapshot(&self) -> Result<CompositorState, String> {
            if let Some(on_snapshot) = self.on_snapshot.lock().unwrap().take() {
                on_snapshot();
            }
            CompositorState::from_hyprctl_with_active(
                "[]",
                r#"[{"id":0,"name":"HEADLESS-1","width":1920,"height":1080,"focused":true}]"#,
                None,
                self.active,
            )
            .map_err(|error| error.to_string())
        }
    }

    let change_focus = |service: &DaemonService| {
        for event in ["activewindowv2>>", "activewindowv2>>def"] {
            service.apply_compositor_event(HyprlandEvent::parse(event).unwrap());
        }
    };
    for active in [Some(r#"{"address":"0xabc"}"#), None] {
        let target = Target {
            kind: TargetKind::Monitor,
            address: None,
            connector: Some("HEADLESS-1".into()),
            observation_seq: 0,
        };
        let (capture, _) = FakeCapture::new(target.clone());
        let (executor, started) = FakeExecutor::new();
        executor.set_blocking();
        let (mut config, dir) = base_config("shot-launch", executor.clone(), capture, target);
        let proceed = dir.join("proceed");
        let decision = dir.join("decision");
        let focus = Arc::new(Focus {
            active,
            on_snapshot: Mutex::new(None),
        });
        config.server.context_provider = Some(focus.clone());
        config.server.surface_launcher = SurfaceLauncher::new("sh")
            .args([
                "-c",
                "while [ ! -f \"$1\" ]; do sleep 0.01; done; shift; exec python3 \"$@\"",
                "sh",
            ])
            .arg(proceed.as_os_str())
            .arg(repo_root().join("tests/isolation/input_actor.py"))
            .args(["--surface-fd", "3", "--decision-file"])
            .arg(&decision);
        config.server.policy = PolicyConfig {
            screenshot_dir: Some(dir.clone()),
            ..PolicyConfig::default().allow_executable("/usr/bin/grim")
        };
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let server = thread::spawn(move || serving.serve());
        let mut client = LifeClient::connect(service.server().socket_path()).unwrap();
        let id = start_session(&mut client, &service.handle());
        let target = wait_for_observation(&service).target;
        let output = dir.join("shot.png");
        let proposal = thread::spawn(move || {
            let response = client.request(
                "action.propose",
                Some(&id),
                json!({"action":{
                    "v":1,"id":"shot","action":"run_program","effect":"unknown","shell":false,
                    "executable":"/usr/bin/grim","argv":["-o","HEADLESS-1",output],
                    "target":target,"timeout_ms":2000
                }}),
            );
            (client, response)
        });
        let launching = wait_until(1500, || service.handle().injection_suspended());
        change_focus(&service);
        fs::write(proceed, "").unwrap();
        let (_client, response) = proposal.join().unwrap();
        assert!(launching, "confirmation launch did not start: {response:?}");
        assert!(
            response.ok,
            "confirmation launch failed: {:?}",
            response.error
        );
        assert_eq!(response.result.unwrap()["decision"], "confirm");
        change_focus(&service);
        assert!(service.handle().pending_confirmation_view().is_some());
        assert_eq!(executor.call_count(), 0);

        // The dispatch focus check runs after redemption and before calling the executor.
        let handoff = service.clone();
        *focus.on_snapshot.lock().unwrap() = Some(Box::new(move || change_focus(&handoff)));
        fs::write(decision, "approve\n").unwrap();
        assert_eq!(
            started.recv_timeout(Duration::from_secs(3)),
            Ok("shot".into()),
            "handoff paused the daemon: {:?}",
            service.is_paused()
        );
        change_focus(&service);
        executor.release();
        assert!(wait_until(1_500, || service
            .handle()
            .last_confirmation_resolution()
            .is_some()));
        let resolution = service.handle().last_confirmation_resolution().unwrap();
        assert!(resolution.approved && resolution.executed, "{resolution:?}");
        assert!(service.is_paused().is_none());
        assert_eq!(executor.call_count(), 1);
        stop_service(&service, server);
        fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn approved_monitor_click_requires_the_bound_window_after_overlay_close() {
    use skynetd::context::{CompositorState, ContextProvider, HyprlandEvent};

    #[derive(Default)]
    struct Focus {
        target_closed: AtomicBool,
        on_snapshot: Mutex<Option<Box<dyn FnOnce() + Send>>>,
    }
    impl ContextProvider for Focus {
        fn snapshot(&self) -> Result<CompositorState, String> {
            if let Some(on_snapshot) = self.on_snapshot.lock().unwrap().take() {
                on_snapshot();
            }
            let window = r#"{"address":"0xabc","class":"fixture","monitor":0,"mapped":true}"#;
            let closed = self.target_closed.load(Ordering::SeqCst);
            let clients = if closed {
                "[]".to_owned()
            } else {
                format!("[{window}]")
            };
            CompositorState::from_hyprctl_with_active(
                &clients,
                r#"[{"id":0,"name":"HEADLESS-1","width":1920,"height":1080,"focused":true}]"#,
                None,
                (!closed).then_some(window),
            )
            .map_err(|error| error.to_string())
        }
    }

    for (case, pause, error) in [
        ("restored", None, None),
        (
            "different",
            Some("focus_changed"),
            Some("daemon is paused: focus_changed"),
        ),
        ("closed", Some("target_invalidated"), Some("stale_target")),
    ] {
        let target = Target {
            kind: TargetKind::Monitor,
            address: None,
            connector: Some("HEADLESS-1".into()),
            observation_seq: 0,
        };
        let (capture, _) = FakeCapture::new(target.clone());
        let (executor, _) = FakeExecutor::new();
        let (mut config, dir) =
            base_config("click-overlay-close", executor.clone(), capture, target);
        let decision = dir.join("decision");
        let focus = Arc::new(Focus::default());
        config.server.context_provider = Some(focus.clone());
        config.server.surface_launcher = actor_launcher(&decision, "none");
        config.capture_max_fps = 2;
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let server = thread::spawn(move || serving.serve());
        let mut client = LifeClient::connect(service.server().socket_path()).unwrap();
        let id = start_session(&mut client, &service.handle());
        let target = wait_for_observation(&service).target;
        let mut action = click_action(target.observation_seq);
        action["target"] = json!(target);
        let response = client.request("action.propose", Some(&id), json!({"action":action}));
        assert_eq!(response.result.unwrap()["decision"], "confirm");
        service.apply_compositor_event(
            HyprlandEvent::parse("openlayer>>skynet-confirmation").unwrap(),
        );

        // Hyprland 0.57.2 re-emits the target address on confirmation teardown.
        // Deliver the events after redemption, during the dispatch focus check.
        let handoff = service.clone();
        *focus.on_snapshot.lock().unwrap() = Some(Box::new(move || {
            for event in [
                "closelayer>>skynet-confirmation",
                "activewindow>>fixture,",
                "activewindowv2>>abc",
            ] {
                handoff.apply_compositor_event(HyprlandEvent::parse(event).unwrap());
            }
            if case == "different" {
                handoff
                    .apply_compositor_event(HyprlandEvent::parse("activewindowv2>>def").unwrap());
            }
        }));
        focus
            .target_closed
            .store(case == "closed", Ordering::SeqCst);
        fs::write(decision, "approve\n").unwrap();
        let handle = service.handle();
        assert!(wait_until(1500, || handle
            .last_confirmation_resolution()
            .is_some()));
        let resolution = handle.last_confirmation_resolution().unwrap();
        assert!(resolution.approved, "{case}: {resolution:?}");
        assert_eq!(resolution.error.as_deref(), error, "{case}: {resolution:?}");
        assert_eq!(resolution.executed, error.is_none(), "{case}");
        assert_eq!(service.is_paused().as_deref(), pause, "{case}");
        assert_eq!(
            executor.call_count(),
            usize::from(error.is_none()),
            "{case}"
        );
        stop_service(&service, server);
        fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn spatial_freshness_uses_the_pixels_around_the_click() {
    struct ChangingPixels {
        inner: FakeCapture,
        pixel: Arc<AtomicUsize>,
    }

    impl ServiceCapture for ChangingPixels {
        fn capture(
            &mut self,
            request: CaptureRequest,
        ) -> Result<CapturedObservation, CaptureError> {
            let CapturedObservation {
                mut observation,
                frame,
            } = self.inner.capture(request)?;
            let CapturedFrameData::Pixels(mut frame) = frame else {
                unreachable!("fixture returns BGRA pixels");
            };
            observation.pixel_geometry = PixelGeometry {
                width: 64,
                height: 64,
            };
            frame.width = 64;
            frame.height = 64;
            frame.stride = 64 * 4;
            frame.data.resize(64 * 64 * 4, 0x40);
            let pixel = self.pixel.load(Ordering::SeqCst);
            if pixel != 0 {
                frame.data[(pixel - 1) * 4] = 0xd0;
            }
            Ok(CapturedObservation {
                observation,
                frame: CapturedFrameData::Pixels(frame),
            })
        }
    }

    for (pixel, should_execute) in [(1, true), (32 * 64 + 32 + 1, false)] {
        let target = entity_target();
        let (placeholder, _) = FakeCapture::new(target.clone());
        let (inner, _) = FakeCapture::new(target.clone());
        let (executor, started) = FakeExecutor::new();
        let (mut config, dir) = base_config("action-pixel", executor.clone(), placeholder, target);
        let change = Arc::new(AtomicUsize::new(0));
        config.capture = Some(Box::new(ChangingPixels {
            inner,
            pixel: change.clone(),
        }));
        let decision = dir.join("decision.txt");
        config.server.surface_launcher = actor_launcher(&decision, "none");
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let server = thread::spawn(move || serving.serve());
        let socket = service.server().socket_path();
        wait_socket(socket);
        let mut client = LifeClient::connect(socket).unwrap();
        let id = start_session(&mut client, &service.handle());
        wait_for_observation(&service);
        let frame = client
            .request("frame.get", Some(&id), json!({}))
            .result
            .unwrap();
        let seq = frame["seq"].as_u64().unwrap();
        assert!(
            client
                .request(
                    "frame.release",
                    Some(&id),
                    json!({
                        "seq": seq, "lease": frame["lease"],
                    })
                )
                .ok
        );
        change.store(pixel, Ordering::SeqCst);
        let frame_advance = if should_execute { 33 } else { 2 };
        let handle = service.handle();
        assert!(wait_until(5000, || {
            handle.heartbeat();
            service
                .latest_observation()
                .is_some_and(|o| o.seq > seq + frame_advance)
        }));
        if !should_execute {
            for action in [type_action(seq, "test"), drag_action(seq)] {
                let stale = client.request("action.propose", Some(&id), json!({"action": action}));
                assert_eq!(stale.error.unwrap().code, ErrorCode::StaleTarget);
            }
        }
        let mut action = click_action(seq);
        action["x"] = json!(0.5);
        action["y"] = json!(0.5);
        let response = client.request("action.propose", Some(&id), json!({"action": action}));
        if should_execute {
            assert_eq!(response.result.unwrap()["decision"], "confirm");
            fs::write(decision, "approve\n").unwrap();
            started
                .recv_timeout(Duration::from_secs(3))
                .expect("click dispatched");
            assert_eq!(*executor.observation_seq.lock().unwrap(), Some(seq));
        } else {
            assert_eq!(response.error.unwrap().code, ErrorCode::StaleTarget);
            assert!(started.try_recv().is_err());
        }
        stop_service(&service, server);
        let _ = fs::remove_dir_all(&dir);
    }
}

#[test]
fn capture_keeps_running_while_action_execution_is_stalled() {
    let target = entity_target();
    let (capture, calls) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    let (mut config, dir) = base_config("model-stall", executor.clone(), capture, target.clone());
    config.capture_max_fps = 12;
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let _observation = wait_for_observation(&service);
    let before = calls.load(Ordering::SeqCst);

    let request = json!({
        "id": "stall-1",
        "op": "action.propose",
        "session_handle": session_id,
        "payload": {"action": wait_action(0)},
    });
    let worker = thread::spawn(move || client.request_value(&request));
    assert_eq!(
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("executor started"),
        "wait-1"
    );
    assert!(
        wait_until(1_500, || calls.load(Ordering::SeqCst) > before + 1),
        "capture stalled behind blocked action execution"
    );
    executor.release();
    let response = worker.join().expect("worker");
    assert!(response.ok, "stalled action response: {:?}", response.error);
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

fn response_from_frame(value: Value, expected_id: &str) -> Response {
    let response: Response = serde_json::from_value(value).expect("response");
    assert_eq!(response.id, expected_id);
    response
}

impl LifeClient {
    fn request_value(&mut self, value: &Value) -> Response {
        self.send_value(value).expect("write request");
        let frame = match self.reader.read(&self.stream) {
            Ok(Some(frame)) => frame,
            Ok(None) => panic!("read response failed: eof"),
            Err(error) => panic!("read response failed: {error:?}"),
        };
        response_from_frame(frame.value, value["id"].as_str().expect("request id"))
    }
}

#[test]
fn watchdog_timeout_pauses_cancels_input_and_explicit_resume_recovers() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    let (mut config, dir) = base_config("watchdog", executor.clone(), capture, target.clone());
    config.watchdog_timeout = Duration::from_secs(2);
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    service.handle().heartbeat();
    let _observation = wait_for_observation(&service);
    let request = json!({
        "id": "watch-1",
        "op": "action.propose",
        "session_handle": session_id,
        "payload": {"action": wait_action(0)},
    });
    // Watchdog recovery needs a live lease. Dropping this client would
    // additionally exercise agent disconnect, which requires a rebind.
    let worker = thread::spawn(move || (client.request_value(&request), client));
    assert_eq!(
        started
            .recv_timeout(Duration::from_secs(2))
            .expect("started"),
        "wait-1"
    );
    assert!(
        wait_until(3_500, || service
            .is_paused()
            .as_deref()
            .is_some_and(|reason| reason.contains("watchdog"))),
        "watchdog did not pause the daemon"
    );
    assert!(
        executor.cancel_all_calls.load(Ordering::SeqCst) >= 1,
        "watchdog must cancel owned input"
    );
    let (response, _live_client) = worker.join().expect("worker");
    assert!(!response.ok);
    assert_eq!(
        response.error.expect("error").code,
        ErrorCode::InjectionSuspended
    );
    let records = read_records(service.journal_dir()).expect("records");
    assert!(
        records
            .iter()
            .any(|record| { record.kind == "stop" && record.data["source"] == "watchdog" })
    );
    let paused_started = Instant::now();
    assert!(service.resume_after_user_review());
    service.handle().heartbeat();
    assert!(service.is_paused().is_none());
    assert!(service.latest_observation().is_none());
    assert!(wait_until(2_000, || service.latest_observation().is_some()));
    assert!(
        paused_started.elapsed() < Duration::from_secs(2),
        "watchdog recovery exceeded 2s"
    );
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn lock_and_suspend_pause_and_require_explicit_resume() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (config, dir) = base_config("lock-suspend", executor.clone(), capture, target.clone());
    let service = DaemonService::start(config).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let _observation = wait_for_observation(&service);
    service.notify_lock(true);
    assert_eq!(service.is_paused().as_deref(), Some("lock"));
    assert!(service.latest_observation().is_none());
    let rejected = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert_eq!(
        rejected.error.expect("error").code,
        ErrorCode::InjectionSuspended
    );
    // Resume is refused while still locked by SessionGuard.
    assert!(!service.resume_after_user_review());
    assert_eq!(service.is_paused().as_deref(), Some("lock"));
    // Unlock does not implicitly resume work after a lock pause.
    service.notify_lock(false);
    assert_eq!(service.is_paused().as_deref(), Some("lock"));
    assert_eq!(executor.call_count(), 0);
    assert!(service.resume_after_user_review());
    assert!(service.is_paused().is_none());
    let resumed = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(resumed.ok, "resumed action: {:?}", resumed.error);
    assert_eq!(executor.call_count(), 1);

    service.notify_suspend();
    assert_eq!(service.is_paused().as_deref(), Some("suspend"));
    let records = read_records(service.journal_dir()).expect("records");
    assert!(records.iter().any(|record| {
        record.kind == "stop"
            && record.data["source"] == "lock"
            && record.data["detail"] == "session_locked"
    }));
    assert!(records.iter().any(|record| {
        record.kind == "stop"
            && record.data["source"] == "lock"
            && record.data["detail"] == "system_suspended"
    }));
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn agent_disconnect_mid_drag_cancels_execution_and_releases_connection() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    let dir_for_decision = fresh_dir("disconnect-drag-decisions");
    let decision_file = dir_for_decision.join("decision.txt");
    let (mut config, dir) =
        base_config("disconnect-drag", executor.clone(), capture, target.clone());
    config.capture_max_fps = 2;
    config.server.surface_launcher = actor_launcher(&decision_file, "none");
    config.server.confirmation_ttl_seconds = 5;
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let seq = observation.target.observation_seq;
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": drag_action(seq)}),
    );
    assert!(response.ok, "drag confirm response: {:?}", response.error);
    assert_eq!(response.result.expect("result")["decision"], "confirm");
    fs::write(&decision_file, "approve\n").expect("approve");
    assert_eq!(
        started
            .recv_timeout(Duration::from_secs(3))
            .unwrap_or_else(|error| panic!(
                "drag started: {error}; pending={:?} resolution={:?} journal={:?}",
                service.handle().pending_confirmation_view(),
                service.handle().last_confirmation_resolution(),
                read_records(service.journal_dir())
            )),
        "drag-1"
    );
    // Drop the agent connection mid-drag: the daemon must cancel the owned
    // input and journal the disconnect stop.
    drop(client);
    let cancelled = wait_until(1_500, || {
        executor
            .cancelled_connections
            .lock()
            .expect("cancelled")
            .len()
            == 1
            && service.handle().active_connection_id().is_some()
    });
    assert!(cancelled, "disconnect did not cancel the in-flight drag");
    assert!(wait_until(1_500, || !service
        .handle()
        .has_bound_active_session()
        && service.latest_observation().is_none()));
    assert!(wait_until(1_500, || service.is_paused().as_deref()
        == Some("agent_disconnect")));
    assert!(wait_until(1_500, || {
        read_records(service.journal_dir())
            .expect("records")
            .iter()
            .any(|record| record.kind == "stop" && record.data["source"] == "agent_disconnect")
    }));
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&dir_for_decision);
}

#[test]
fn budget_exhaustion_blocks_next_event_and_model_overrides_are_rejected() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (mut config, dir) = base_config("budget", executor.clone(), capture, target.clone());
    config.server.budget = SessionBudget {
        max_steps: 2,
        max_seconds: 300,
        max_cloud_calls: 10,
        action_rate_per_s: 10,
        max_consecutive_failures: 3,
        max_typed_chars_per_action: 4000,
    };
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let mut start_value = json!({
        "id": "override-start",
        "op": "session.start",
        "session_handle": null,
        "payload": {"budget": {"max_steps": 999}}
    });
    service.handle().authorize_session_start();
    let override_response = client.request_value(&start_value);
    assert!(
        !override_response.ok,
        "session budget override must be rejected"
    );
    start_value["id"] = json!("override-start-2");
    let session_id = start_session(&mut client, &service.handle());
    let first = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(first.ok, "first action: {:?}", first.error);
    let second = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(second.ok, "second action: {:?}", second.error);
    let third = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert_eq!(
        third.error.expect("budget error").code,
        ErrorCode::BudgetExhausted
    );
    assert_eq!(
        executor.call_count(),
        2,
        "budget exhaustion must prevent dispatching the next event"
    );
    let status = client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    // A model-supplied action field cannot override budgets either.
    let mut overridden = wait_action(0);
    overridden["budget"] = json!({"max_steps": 100});
    let invalid = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": overridden}),
    );
    assert_eq!(
        invalid.error.expect("schema error").code,
        ErrorCode::SchemaInvalid
    );
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn consecutive_failure_budget_and_typed_chars_are_enforced_in_daemon() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    executor.set_failing();
    let (mut config, dir) =
        base_config("failures-budget", executor.clone(), capture, target.clone());
    config.server.budget = SessionBudget {
        max_steps: 40,
        max_seconds: 300,
        max_cloud_calls: 10,
        action_rate_per_s: 10,
        max_consecutive_failures: 3,
        max_typed_chars_per_action: 4,
    };
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let (session_id, recovery_token) = start_session_full(&mut client, &service.handle());
    for _ in 0..3 {
        let response = client.request(
            "action.propose",
            Some(&session_id),
            json!({"action": wait_action(0)}),
        );
        assert!(!response.ok, "failing action must fail");
        assert_eq!(response.error.expect("error").code, ErrorCode::PolicyDenied);
    }
    let blocked = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert_eq!(
        blocked.error.expect("budget error").code,
        ErrorCode::BudgetExhausted
    );
    assert_eq!(executor.call_count(), 3);

    // Replacement-session attempts cannot reset budgets while a session is live.
    service.handle().authorize_session_start();
    let concurrent = client.request("session.start", None, json!({}));
    assert_eq!(
        concurrent.error.expect("session exists").code,
        ErrorCode::SessionExists
    );

    // Recovery/rebind preserves consecutive failure accounting and limits.
    let status = client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    let budget = &status.result.expect("status")["budget"];
    assert_eq!(budget["consecutive_failures"], 3);
    assert_eq!(budget["max_consecutive_failures"], 3);
    assert_eq!(budget["max_typed_chars_per_action"], 4);

    let mut rebound_client = LifeClient::connect(&socket).expect("rebind connect");
    service.handle().authorize_session_rebind(&session_id);
    let rebound = rebound_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "rebind: {:?}", rebound.error);
    drop(client);
    assert!(service.resume_after_user_review());
    let rebound_status = rebound_client.request("session.status", Some(&session_id), json!({}));
    assert!(rebound_status.ok);
    let rebound_budget = &rebound_status.result.expect("status")["budget"];
    assert_eq!(rebound_budget["consecutive_failures"], 3);
    let still_blocked = rebound_client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert_eq!(
        still_blocked.error.expect("budget error").code,
        ErrorCode::BudgetExhausted
    );
    assert_eq!(executor.call_count(), 3);

    // Explicit user end allows a replacement session with fresh accounting but
    // the same daemon-enforced limits.
    service.handle().authorize_session_end(&session_id);
    let ended = rebound_client.request("session.end", Some(&session_id), json!({}));
    assert!(ended.ok, "session end: {:?}", ended.error);
    service.handle().authorize_session_start();
    let rejected_override = rebound_client.request(
        "session.start",
        None,
        json!({"budget": {"max_consecutive_failures": 99}}),
    );
    assert_eq!(
        rejected_override.error.expect("override rejected").code,
        ErrorCode::SchemaInvalid
    );
    let (new_session_id, _) = start_session_full(&mut rebound_client, &service.handle());
    assert_ne!(new_session_id, session_id);
    let fresh_status = rebound_client.request("session.status", Some(&new_session_id), json!({}));
    assert!(fresh_status.ok);
    let fresh_budget = &fresh_status.result.expect("status")["budget"];
    assert_eq!(fresh_budget["consecutive_failures"], 0);
    assert_eq!(fresh_budget["max_consecutive_failures"], 3);
    assert_eq!(fresh_budget["max_typed_chars_per_action"], 4);
    let oversized = rebound_client.request(
        "action.propose",
        Some(&new_session_id),
        json!({"action": type_action(0, "hello")}),
    );
    assert_eq!(
        oversized.error.expect("typed budget").code,
        ErrorCode::BudgetExhausted
    );
    // Model-supplied action fields cannot raise per-action limits either.
    let mut overridden = wait_action(0);
    overridden["budget"] = json!({"max_typed_chars_per_action": 9999});
    let invalid = rebound_client.request(
        "action.propose",
        Some(&new_session_id),
        json!({"action": overridden}),
    );
    assert_eq!(
        invalid.error.expect("schema error").code,
        ErrorCode::SchemaInvalid
    );
    drop(rebound_client);
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn typed_char_limit_rejects_oversized_text_and_journal_never_logs_secret_text() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let decision_dir = fresh_dir("redaction-decisions");
    let decision_file = decision_dir.join("decision.txt");
    let (mut config, dir) = base_config("redaction", executor, capture, target.clone());
    config.capture_max_fps = 2;
    config.server.surface_launcher = actor_launcher(&decision_file, "none");
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let secret = "TOP-SECRET-FIXTURE-TEXT-0123456789";
    let private_key =
        "-----BEGIN PRIVATE KEY-----\nfixture-secret-material\n-----END PRIVATE KEY-----";
    let credential = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": type_action(observation.target.observation_seq, private_key)}),
    );
    assert_eq!(
        credential.error.expect("credential denied").code,
        ErrorCode::PolicyDenied
    );
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": type_action(observation.target.observation_seq, secret)}),
    );
    assert!(response.ok, "type confirm response: {:?}", response.error);
    let _ = wait_until(300, || false);
    let second = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": type_action(observation.target.observation_seq, private_key)}),
    );
    // Pending confirmation suspends further agent injection.
    assert_eq!(
        second.error.expect("injection suspended").code,
        ErrorCode::InjectionSuspended
    );
    let journal_text = fs::read_to_string(service.journal_dir().join(JOURNAL_FILE))
        .expect("journal text")
        + &fs::read_to_string(service.journal_dir().join(JOURNAL_PREVIOUS_FILE))
            .unwrap_or_default();
    assert!(
        !journal_text.contains(secret),
        "secret leaked into daemon journal"
    );
    assert!(
        !journal_text.contains("fixture-secret-material"),
        "private key leaked into daemon journal"
    );
    assert!(
        journal_text.contains("\"type\":\"redacted\""),
        "journal must record a redacted text summary"
    );
    let digest = sha256_hex(secret.as_bytes());
    assert!(journal_text.contains(&digest[..16]));
    stop_service(&service, serve_handle);
    let final_records = read_records(service.journal_dir()).expect("final journal");
    assert!(
        final_records.iter().any(|record| {
            record.kind == "confirmation.resolved"
                && record.data["approved"] == false
                && record.data["executed"] == false
                && record.data["error"]
                    .as_str()
                    .is_some_and(|error| error.contains("daemon_stopped"))
        }),
        "cancelled pending confirmation must be journaled with its outcome"
    );
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&decision_dir);
}

#[test]
fn systemd_unit_contains_required_native_sandbox_and_state_directory() {
    let unit = fs::read_to_string(repo_root().join("config/skynetd.service"))
        .expect("config/skynetd.service");
    for required in [
        "Type=notify",
        "ExecStart=/usr/bin/skynetd",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "ReadWritePaths=%S/skynet/daemon-journal",
        // Owner decision: requested screenshots are the second home-write exception.
        "ExecStartPre=+/usr/bin/mkdir -p -m 0700 %h/Pictures/SkyNet",
        "ReadWritePaths=-%h/Pictures/SkyNet",
        "StateDirectory=skynet/daemon-journal",
        "StateDirectoryMode=0700",
        "RuntimeDirectory=skynet",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "RestrictNamespaces=yes",
        "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes",
        "SystemCallFilter=@system-service",
        "CapabilityBoundingSet=",
    ] {
        assert!(
            unit.contains(required),
            "missing systemd unit line: {required}"
        );
    }
    assert!(
        !unit.contains("IPAddressAllow=localhost"),
        "the daemon itself must have no external network route and no broad allow"
    );
    assert!(
        !unit.contains("udev") && !unit.contains("/dev/uinput"),
        "no udev rule or uinput permission belongs in skynetd.service"
    );
}

fn target_policy_config() -> PolicyConfig {
    PolicyConfig::default().trust_adapter("fixture", TrustedAdapter::routine(Effect::Navigate))
}

#[test]
fn forced_kill_child_helper() {
    let Ok(marker) = std::env::var("SKYNET_LIFECYCLE_KILL_MARKER") else {
        return;
    };
    let socket = PathBuf::from(std::env::var("SKYNET_LIFECYCLE_SOCKET").expect("socket"));
    let journal_dir = PathBuf::from(std::env::var("SKYNET_LIFECYCLE_JOURNAL").expect("journal"));
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    struct MarkerExecutor {
        marker: PathBuf,
        inner: Arc<FakeExecutor>,
    }
    impl ActionExecutor for MarkerExecutor {
        fn execute(&self, proposal: &ActionProposal, connection_id: u64) -> ExecutionOutcome {
            fs::write(&self.marker, proposal.id.clone()).expect("marker write");
            self.inner.execute(proposal, connection_id)
        }
        fn cancel_connection(&self, connection_id: u64) {
            self.inner.cancel_connection(connection_id);
        }
        fn cancel_all(&self) {
            self.inner.cancel_all();
        }
    }
    let mut config = ServiceConfig::new(&socket);
    config.journal_dir = Some(journal_dir);
    config.capture_target = Some(target.clone());
    config.capture = Some(Box::new(capture));
    config.capture_max_fps = 1;
    config.server.policy = target_policy_config();
    config.server.executor = Some(Arc::new(MarkerExecutor {
        marker: PathBuf::from(marker),
        inner: executor,
    }));
    let service = DaemonService::start(config).expect("start child service");
    let serving = service.clone();
    let _serve = thread::spawn(move || serving.serve());
    let socket_path = service.server().socket_path().to_path_buf();
    wait_socket(&socket_path);
    let mut client = LifeClient::connect(&socket_path).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let action = json!({
        "v": 1,
        "id": "killed-action",
        "action": "adapter.fixture",
        "target": {
            "kind": "window",
            "address": "0xabc",
            "observation_seq": observation.target.observation_seq
        },
        "parameters": {},
        "effect": "navigate",
        "timeout_ms": 1000
    });
    let _ = started;
    let _ = client.send_value(&json!({
        "id": "kill-request",
        "op": "action.propose",
        "session_handle": session_id,
        "payload": {"action": action},
    }));
    loop {
        thread::sleep(Duration::from_secs(1));
    }
}

#[test]
fn forced_kill_replays_pre_dispatch_record_as_in_doubt_after_restart() {
    let dir = fresh_dir("forced-kill");
    let socket = dir.join("daemon.sock");
    let journal_dir = dir.join("daemon-journal");
    let marker = dir.join("side-effect.marker");
    let executable = std::env::current_exe().expect("current test exe");
    let mut child = Command::new(executable)
        .args(["--exact", "forced_kill_child_helper", "--nocapture"])
        .env("SKYNET_LIFECYCLE_KILL_MARKER", &marker)
        .env("SKYNET_LIFECYCLE_SOCKET", &socket)
        .env("SKYNET_LIFECYCLE_JOURNAL", &journal_dir)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn child");
    assert!(
        wait_until(5_000, || marker.exists()),
        "child never reached the side effect; status={:?}",
        child.try_wait()
    );
    child.kill().expect("SIGKILL child");
    let _status = child.wait().expect("reap child");

    let before_restart = read_records(&journal_dir).expect("journal before restart");
    let first_epoch = before_restart
        .first()
        .expect("boot record")
        .daemon_boot_epoch
        .clone();
    assert!(before_restart.iter().any(|record| {
        record.kind == "action.dispatch"
            && record.data["action_id"] == "killed-action"
            && record.daemon_boot_epoch == first_epoch
    }));
    assert!(
        !before_restart.iter().any(|record| {
            record.kind == "action.result"
                && record.data["action_id"] == "killed-action"
                && record.daemon_boot_epoch == first_epoch
        }),
        "SIGKILL must happen before the result record"
    );

    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let mut config = ServiceConfig::new(dir.join("restarted.sock"));
    config.journal_dir = Some(journal_dir.clone());
    config.capture_target = Some(target.clone());
    config.capture = Some(Box::new(capture));
    config.server.executor = Some(executor);
    let restarted = DaemonService::start(config).expect("restart service");
    let second_epoch = restarted.boot_epoch().to_owned();
    assert_ne!(first_epoch, second_epoch);
    let after_restart = read_records(&journal_dir).expect("journal after restart");
    let in_doubt = after_restart
        .iter()
        .find(|record| {
            record.kind == "action.in_doubt"
                && record.data["action_id"] == "killed-action"
                && record.data["previous_boot_epoch"] == first_epoch
        })
        .expect("restart must append in_doubt reconciliation");
    assert_eq!(in_doubt.daemon_boot_epoch, second_epoch);
    assert_eq!(in_doubt.data["reason"], "unknown_outcome");
    assert_eq!(in_doubt.data["status"], "in_doubt");
    assert_eq!(in_doubt.data["target"]["address"], "0xabc");
    assert!(
        !after_restart.iter().any(|record| {
            record.kind == "action.result"
                && record.data["action_id"] == "killed-action"
                && record.daemon_boot_epoch == second_epoch
        }),
        "unknown outcome must never be rewritten as a success"
    );
    assert_eq!(
        restarted.is_paused().as_deref(),
        Some("in_doubt_reconciliation"),
        "recovered in_doubt must block further action until user review"
    );
    restarted.stop();
    // Reconciliation is idempotent, but its review gate must survive further boots.
    let restart = || {
        let mut config = ServiceConfig::new(dir.join("again.sock"));
        config.journal_dir = Some(journal_dir.clone());
        DaemonService::start(config).unwrap()
    };
    let restarted = restart();
    assert_eq!(
        restarted.is_paused().as_deref(),
        Some("in_doubt_reconciliation")
    );
    assert!(restarted.resume_after_user_review());
    assert!(restarted.is_paused().is_none());
    restarted.stop();
    let reviewed = restart();
    assert!(reviewed.is_paused().is_none());
    reviewed.stop();
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn daemon_restart_restores_session_budget_and_requires_user_authorized_rebind() {
    let target = entity_target();
    let dir = fresh_dir("restart-budget");
    let journal_dir = dir.join("daemon-journal");
    let socket = dir.join("daemon.sock");
    let (capture, calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let mut config = ServiceConfig::new(&socket);
    config.journal_dir = Some(journal_dir.clone());
    config.capture_target = Some(target.clone());
    config.capture = Some(Box::new(capture));
    config.capture_max_fps = 2;
    config.server.executor = Some(executor);
    let service = DaemonService::start(config).expect("start first service");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let (session_id, recovery_token) = start_session_full(&mut client, &service.handle());
    let first = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(first.ok, "first action: {:?}", first.error);
    wait_for_observation(&service);
    let old = client
        .request("frame.get", Some(&session_id), json!({}))
        .result
        .unwrap();
    assert_eq!(service.handle().outstanding_lease_count(), 1);
    stop_service(&service, serve_handle);
    drop(client);

    let _ = calls;
    let (capture2, calls2) = FakeCapture::new(target.clone());
    let (executor2, _started2) = FakeExecutor::new();
    let mut config2 = ServiceConfig::new(&socket);
    config2.journal_dir = Some(journal_dir);
    config2.capture_target = Some(target.clone());
    config2.capture = Some(Box::new(capture2));
    config2.capture_max_fps = 2;
    config2.server.executor = Some(executor2);
    let restarted = DaemonService::start(config2).expect("restart service");
    let serving2 = restarted.clone();
    let serve_handle2 = thread::spawn(move || serving2.serve());
    wait_socket(&socket);
    assert!(restarted.handle().has_active_session());
    assert!(
        !restarted.handle().has_bound_active_session(),
        "restored session must wait for an authorized rebind"
    );
    thread::sleep(Duration::from_millis(150));
    assert_eq!(
        calls2.load(Ordering::SeqCst),
        1,
        "capture must pause until the restored session is rebound"
    );

    let mut rebound_client = LifeClient::connect(&socket).expect("rebind connect");
    restarted.handle().authorize_session_start();
    let concurrent = rebound_client.request("session.start", None, json!({}));
    assert_eq!(
        concurrent.error.expect("session exists").code,
        ErrorCode::SessionExists
    );
    let stolen = rebound_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert_eq!(stolen.error.unwrap().code, ErrorCode::RebindUnauthorized);
    restarted.handle().authorize_session_rebind(&session_id);
    let wrong = rebound_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": "0".repeat(64)}),
    );
    assert_eq!(wrong.error.unwrap().code, ErrorCode::RecoveryRejected);
    assert!(!restarted.handle().has_bound_active_session());
    let rebound = rebound_client.request(
        "session.rebind",
        Some(&session_id),
        json!({"recovery_token": recovery_token}),
    );
    assert!(rebound.ok, "rebind after restart: {:?}", rebound.error);
    assert_eq!(restarted.is_paused().as_deref(), Some("session_rebound"));
    for (op, payload) in [
        ("context.get", json!({})),
        ("frame.get", json!({})),
        ("action.propose", json!({"action":wait_action(0)})),
    ] {
        let response = rebound_client.request(op, Some(&session_id), payload);
        assert_eq!(response.error.unwrap().code, ErrorCode::InjectionSuspended);
    }
    assert_eq!(restarted.handle().outstanding_lease_count(), 0);
    assert!(restarted.resume_after_user_review());
    wait_for_observation(&restarted);
    let fresh = rebound_client
        .request(
            "frame.get",
            Some(&session_id),
            json!({"fresh_after_seq":old["seq"]}),
        )
        .result
        .unwrap();
    assert!(fresh["seq"].as_u64().unwrap() > old["seq"].as_u64().unwrap());
    assert_ne!(old["lease"], fresh["lease"]);
    let release = |frame: &Value| json!({"seq": frame["seq"], "lease": frame["lease"]});
    let stale = rebound_client.request("frame.release", Some(&session_id), release(&old));
    assert_eq!(stale.error.unwrap().code, ErrorCode::UnknownLease);
    assert_eq!(restarted.handle().outstanding_lease_count(), 1);
    assert!(
        rebound_client
            .request("frame.release", Some(&session_id), release(&fresh))
            .ok
    );
    let stale = rebound_client.request(
        "action.propose",
        Some(&session_id),
        json!({"action":click_action(old["seq"].as_u64().unwrap())}),
    );
    assert_eq!(stale.error.unwrap().code, ErrorCode::StaleTarget);
    assert!(!restarted.handle().injection_suspended());
    let status = rebound_client.request("session.status", Some(&session_id), json!({}));
    assert!(status.ok);
    let budget = &status.result.expect("status")["budget"];
    assert_eq!(
        budget["steps_used"], 1,
        "daemon accounting must survive restart"
    );
    let second = rebound_client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": wait_action(0)}),
    );
    assert!(second.ok, "post-rebind action: {:?}", second.error);
    let status = rebound_client.request("session.status", Some(&session_id), json!({}));
    assert_eq!(status.result.expect("status")["budget"]["steps_used"], 2);
    restarted.handle().authorize_session_end(&session_id);
    let ended = rebound_client.request("session.end", Some(&session_id), json!({}));
    assert!(ended.ok, "end restored session: {:?}", ended.error);
    drop(rebound_client);
    stop_service(&restarted, serve_handle2);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn session_end_during_confirmed_execution_cancels_dispatch() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    let decision_dir = fresh_dir("end-during-drag-decisions");
    let decision_file = decision_dir.join("decision.txt");
    let (mut config, dir) =
        base_config("end-during-drag", executor.clone(), capture, target.clone());
    config.capture_max_fps = 2;
    config.server.surface_launcher = actor_launcher(&decision_file, "none");
    config.server.confirmation_ttl_seconds = 5;
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let (session_id, _token) = start_session_full(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": drag_action(observation.target.observation_seq)}),
    );
    assert!(response.ok, "drag confirm: {:?}", response.error);
    fs::write(&decision_file, "approve\n").expect("approve");
    assert_eq!(
        started
            .recv_timeout(Duration::from_secs(3))
            .expect("started"),
        "drag-1"
    );
    service.handle().authorize_session_end(&session_id);
    let ended = client.request("session.end", Some(&session_id), json!({}));
    assert!(ended.ok, "session.end during drag: {:?}", ended.error);
    assert!(
        wait_until(1_500, || {
            executor
                .cancelled_connections
                .lock()
                .expect("cancelled")
                .len()
                == 1
        }),
        "session end did not cancel the in-flight action"
    );
    assert!(
        wait_until(1_500, || {
            read_records(service.journal_dir())
                .expect("journal")
                .iter()
                .any(|record| {
                    record.kind == "action.result"
                        && record.data["action_id"] == "drag-1"
                        && record.data["ok"] == false
                })
        }),
        "cancelled action result was not journaled"
    );
    let journal = read_records(service.journal_dir()).expect("journal");
    assert!(
        !journal.iter().any(|record| {
            record.kind == "action.result"
                && record.data["action_id"] == "drag-1"
                && record.data["ok"] == true
        }),
        "session end must not allow a successful side effect result"
    );
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&decision_dir);
}

#[test]
fn service_executor_releases_owned_input_on_cancellation() {
    for interruption in ["stop", "disconnect", "rebind", "replace_target", "watchdog"] {
        interrupt_held_input(interruption);
    }
}

fn interrupt_held_input(interruption: &str) {
    struct ReleasingInput {
        pressed: Arc<AtomicBool>,
        released: Arc<AtomicBool>,
        entered: Sender<()>,
    }
    impl InputBackend for ReleasingInput {
        fn execute(
            &mut self,
            _action: NativeAction,
            _target: &skynetd::coordinates::CurrentTarget,
            cancel: &CancellationToken,
        ) -> Result<InputReceipt, InputError> {
            self.pressed.store(true, Ordering::SeqCst);
            let _ = self.entered.send(());
            loop {
                if cancel.is_cancelled() {
                    self.pressed.store(false, Ordering::SeqCst);
                    self.released.store(true, Ordering::SeqCst);
                    return Err(InputError::Cancelled);
                }
                thread::sleep(Duration::from_millis(5));
            }
        }
    }
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let dir = fresh_dir("service-executor");
    let decision_dir = fresh_dir("release-input-decisions");
    let decision_file = decision_dir.join("decision.txt");
    let socket = dir.join("daemon.sock");
    let mut config = ServiceConfig::new(&socket);
    config.journal_dir = Some(dir.join("daemon-journal"));
    config.capture_target = Some(target.clone());
    config.capture = Some(Box::new(capture));
    config.capture_max_fps = 2;
    config.server.surface_launcher = actor_launcher(&decision_file, "none");
    config.server.confirmation_ttl_seconds = 5;
    if interruption == "watchdog" {
        config.watchdog_timeout = Duration::from_millis(400);
    }
    let pressed = Arc::new(AtomicBool::new(false));
    let released = Arc::new(AtomicBool::new(false));
    let (entered_tx, entered_rx) = mpsc::channel();
    let pressed_for_factory = pressed.clone();
    let released_for_factory = released.clone();
    config.input_factory = Some(Box::new(move || {
        Ok(Box::new(ReleasingInput {
            pressed: pressed_for_factory.clone(),
            released: released_for_factory.clone(),
            entered: entered_tx,
        }) as Box<dyn InputBackend>)
    }));
    config.target_resolver = Some(Arc::new(skynetd::service::StaticTargetResolver::new(
        "HEADLESS-1",
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    )));
    let service = DaemonService::start(config).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let (session_id, token) = start_session_full(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let response = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action(observation.target.observation_seq)}),
    );
    assert!(response.ok, "click confirm: {:?}", response.error);
    assert_eq!(
        response.result.expect("click result")["decision"],
        "confirm"
    );
    fs::write(&decision_file, "approve\n").expect("approve");
    assert!(
        entered_rx.recv_timeout(Duration::from_secs(3)).is_ok(),
        "input never started: pending={:?} resolution={:?} journal={:?}",
        service.handle().pending_confirmation_view(),
        service.handle().last_confirmation_resolution(),
        read_records(service.journal_dir())
    );
    assert!(
        pressed.load(Ordering::SeqCst),
        "input should be held during execute"
    );
    let started = Instant::now();
    match interruption {
        "stop" => service.stop(),
        "disconnect" => drop(client),
        "replace_target" => service.set_capture_target(Some(Target {
            address: Some("0xdef".into()),
            ..entity_target()
        })),
        "rebind" => {
            service.handle().authorize_session_rebind(&session_id);
            assert!(
                client
                    .request(
                        "session.rebind",
                        Some(&session_id),
                        json!({"recovery_token":token})
                    )
                    .ok
            );
        }
        "watchdog" => assert!(wait_until(850, || service.is_paused().as_deref()
            == Some("watchdog_heartbeat_timeout"))),
        _ => unreachable!(),
    }
    assert!(
        wait_until(1_500, || released.load(Ordering::SeqCst)),
        "{interruption} did not release held input"
    );
    assert!(!pressed.load(Ordering::SeqCst));
    assert!(started.elapsed() < Duration::from_secs(1));
    if interruption == "replace_target" {
        thread::sleep(Duration::from_millis(550));
        assert!(
            service.latest_observation().is_none(),
            "old target republished"
        );
    }
    service.stop();
    serve_handle.join().expect("join").expect("serve");
    let records = read_records(service.journal_dir()).expect("records");
    assert!(
        records
            .iter()
            .any(|record| { record.kind == "action.result" && record.data["ok"] == false })
    );
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&decision_dir);
}

#[test]
fn daemon_typed_chars_budget_blocks_oversized_types_before_confirmation() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (mut config, dir) = base_config("typed-budget", executor.clone(), capture, target.clone());
    config.server.budget = SessionBudget {
        max_steps: 40,
        max_seconds: 300,
        max_cloud_calls: 10,
        action_rate_per_s: 10,
        max_consecutive_failures: 3,
        max_typed_chars_per_action: 4,
    };
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    let observation = wait_for_observation(&service);
    let rejected = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": type_action(observation.target.observation_seq, "hello")}),
    );
    let error = rejected.error.expect("budget error");
    assert_eq!(error.code, ErrorCode::BudgetExhausted);
    assert!(
        error.message.contains("typed_chars_budget_exceeded")
            || error.message.contains("budget_exhausted"),
        "unexpected budget error message: {}",
        error.message
    );
    assert_eq!(executor.call_count(), 0);
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn failed_session_start_does_not_consume_start_grant() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let (mut config, dir) = base_config("grant-retry", executor, capture, target);
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");

    let first_session = start_session(&mut client, &service.handle());

    service.handle().authorize_session_start();
    let conflict = client.request("session.start", None, json!({}));
    assert!(!conflict.ok, "expected conflict while session is active");
    assert_eq!(
        conflict.error.expect("conflict error").code,
        ErrorCode::SessionExists
    );

    service.handle().authorize_session_end(&first_session);
    let ended = client.request("session.end", Some(&first_session), json!({}));
    assert!(ended.ok, "session.end failed: {:?}", ended.error);

    let retried = client.request("session.start", None, json!({}));
    assert!(
        retried.ok,
        "pending start grant should survive failed session.start: {:?}",
        retried.error
    );

    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn watchdog_does_not_cancel_pending_confirmation() {
    let target = entity_target();
    let (capture, _calls) = FakeCapture::new(target.clone());
    let (executor, _started) = FakeExecutor::new();
    let decision_dir = fresh_dir("watchdog-confirm-decision");
    let decision_file = decision_dir.join("decision.txt");
    let (mut config, dir) = base_config("watchdog-confirm", executor, capture, target.clone());
    config.watchdog_timeout = Duration::from_secs(2);
    config.server.confirmation_ttl_seconds = 5;
    config.server.surface_launcher = actor_launcher(&decision_file, "none");
    let service = DaemonService::start(config_clone_without_backends(&mut config)).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let session_id = start_session(&mut client, &service.handle());
    service.handle().heartbeat();
    let obs = wait_for_observation(&service);

    let confirm = client.request(
        "action.propose",
        Some(&session_id),
        json!({"action": click_action(obs.target.observation_seq)}),
    );
    assert!(confirm.ok, "confirm propose: {:?}", confirm.error);
    assert!(service.handle().injection_suspended());

    // Stay completely silent well past the 2s watchdog timeout.
    thread::sleep(Duration::from_millis(2_300));
    assert_eq!(
        service.is_paused(),
        None,
        "watchdog must not pause the daemon while a confirmation card is pending"
    );
    assert!(
        service.handle().injection_suspended(),
        "pending confirmation must remain active past watchdog timeout"
    );

    fs::write(&decision_file, "deny\n").expect("deny confirmation");
    assert!(wait_until(2_000, || !service
        .handle()
        .injection_suspended()));
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
    let _ = fs::remove_dir_all(&decision_dir);
}

#[test]
fn resume_cannot_clear_a_newer_pause() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (config, dir) = base_config("resume-race", executor, capture, target);
    let service = DaemonService::start(config).unwrap();
    let handle = service.handle();
    handle.pause("stop_requested");
    let concurrent = handle.clone();
    handle.set_desktop_check(move || {
        concurrent.pause("stop_requested");
        true
    });
    assert!(!service.resume_after_user_review());
    assert_eq!(service.is_paused().as_deref(), Some("stop_requested"));
    handle.set_desktop_check(|| true);
    assert!(service.resume_after_user_review());
    service.stop();
    assert!(!handle.resume());
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn compositor_eof_is_not_an_idle_stream() {
    let (writer, reader) = UnixStream::pair().unwrap();
    let mut events = skynetd::context::EventStream::from_stream(reader).unwrap();
    assert!(events.read_available().unwrap().is_empty());
    // Concurrent fixture launches can inherit the descriptor until exec.
    // Shut down the socket itself so the nonblocking read sees EOF immediately.
    writer.shutdown(std::net::Shutdown::Write).unwrap();
    drop(writer);
    assert!(matches!(
        events.read_available(),
        Err(skynetd::context::ContextError::Io(error))
            if error.kind() == io::ErrorKind::UnexpectedEof
    ));
}

#[test]
fn independent_lock_sources_and_vt_invalidate_approval() {
    use skynetd::service::LogindEvent;

    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("dual-lock", executor.clone(), capture, target);
    let decision = dir.join("decision.txt");
    config.server.surface_launcher = actor_launcher(&decision, "none");
    config.capture_max_fps = 2;
    let service = DaemonService::start(config).unwrap();
    service.set_expected_vt(Some(2));
    let serving = service.clone();
    let server = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let seq = wait_for_observation(&service).target.observation_seq;
    let response = client.request(
        "action.propose",
        Some(&id),
        json!({"action": drag_action(seq)}),
    );
    assert_eq!(response.result.unwrap()["decision"], "confirm");
    service.apply_compositor_event(skynetd::context::HyprlandEvent::parse("lock>>1").unwrap());
    service.apply_logind_event(LogindEvent::LockChanged(false));
    fs::write(decision, "approve\n").unwrap();
    assert!(
        !service.resume_after_user_review(),
        "logind cannot unlock Hyprland"
    );
    assert!(service.handle().pending_confirmation_view().is_none());
    for op in ["context.get", "frame.get"] {
        let blocked = client.request(op, Some(&id), json!({}));
        assert_eq!(blocked.error.unwrap().code, ErrorCode::InjectionSuspended);
    }
    service.apply_logind_event(LogindEvent::LockChanged(true));
    service.apply_compositor_event(skynetd::context::HyprlandEvent::parse("unlock>>0").unwrap());
    assert!(
        !service.resume_after_user_review(),
        "Hyprland cannot unlock logind"
    );
    service.apply_logind_event(LogindEvent::LockChanged(false));
    for (lost, restored) in [
        (
            LogindEvent::SessionActive(false),
            LogindEvent::SessionActive(true),
        ),
        (
            LogindEvent::ActiveVt(Some(3)),
            LogindEvent::ActiveVt(Some(2)),
        ),
        (
            LogindEvent::PrepareForSleep(true),
            LogindEvent::PrepareForSleep(false),
        ),
    ] {
        assert!(service.resume_after_user_review());
        service.apply_logind_event(lost);
        let denied = client.request(
            "action.propose",
            Some(&id),
            json!({"action": wait_action(0)}),
        );
        assert!(!denied.ok);
        assert!(!service.resume_after_user_review());
        service.apply_logind_event(restored);
        assert!(service.is_paused().is_some());
    }
    assert!(service.resume_after_user_review());
    assert_eq!(executor.call_count(), 0);
    stop_service(&service, server);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn compositor_reconnect_and_monitor_loss_require_review() {
    use skynetd::context::{EventStream, HyprlandContext};
    use std::io::Write;
    use std::os::unix::net::UnixListener;

    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (config, dir) = base_config("reconnect", executor.clone(), capture, target);
    let service = DaemonService::start(config).unwrap();
    let context = HyprlandContext::new(&dir, "mock");
    let path = context.event_socket_path();
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let (writer, reader) = UnixStream::pair().unwrap();
    service.watch_compositor(context, EventStream::from_stream(reader).unwrap());
    drop(writer);
    assert!(wait_until(1500, || service.is_paused().as_deref()
        == Some("compositor_disconnected")));
    assert!(!service.resume_after_user_review());
    let listener = UnixListener::bind(path).unwrap();
    listener.set_nonblocking(true).unwrap();
    let mut writer = None;
    assert!(wait_until(1500, || {
        writer = listener.accept().ok().map(|pair| pair.0);
        writer.is_some()
    }));
    let mut writer = writer.unwrap();
    assert!(service.is_paused().is_some());
    assert!(service.resume_after_user_review());
    writer.write_all(b"monitorremoved>>HEADLESS-1\n").unwrap();
    assert!(wait_until(1500, || service.is_paused().as_deref()
        == Some("monitor_removed")));
    assert!(service.latest_observation().is_none());
    assert_eq!(executor.call_count(), 0);
    service.stop();
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn model_death_during_confirmation_blocks_visual_release() {
    for replace in [false, true] {
        check_model_loss(replace);
    }
}

fn check_model_loss(replace: bool) {
    use std::os::unix::net::UnixListener;
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("model-loss", executor.clone(), capture, target);
    let decision = dir.join("decision.txt");
    let model = dir.join("model.sock");
    let listener = UnixListener::bind(&model).unwrap();
    config.server.model_socket = Some(model.clone());
    config.server.surface_launcher = actor_launcher(&decision, "none");
    config.capture_max_fps = 2;
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let server = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let seq = wait_for_observation(&service).target.observation_seq;
    let response = client.request(
        "action.propose",
        Some(&id),
        json!({"action": click_action(seq)}),
    );
    assert_eq!(response.result.unwrap()["decision"], "confirm");
    let _replacement = replace.then(|| {
        let new_path = dir.join("replacement.sock");
        let new_listener = UnixListener::bind(&new_path).unwrap();
        fs::rename(new_path, &model).unwrap();
        new_listener
    });
    drop(listener);
    fs::write(decision, "approve\n").unwrap();
    assert!(wait_until(1500, || service.is_paused().as_deref()
        == Some("model_unavailable")));
    assert_eq!(executor.call_count(), 0);
    stop_service(&service, server);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn pending_approval_is_retired_across_target_loss_and_disconnect() {
    use skynetd::context::HyprlandEvent;

    for (reason, event) in [
        ("focus_changed", "activewindowv2>>def"),
        ("monitor_removed", "monitorremoved>>HEADLESS-1"),
        ("window_closed", "closewindow>>abc"),
        ("agent_disconnect", ""),
    ] {
        let target = entity_target();
        let (capture, _) = FakeCapture::new(target.clone());
        let (executor, _) = FakeExecutor::new();
        let (mut config, dir) = base_config(reason, executor.clone(), capture, target);
        let decision = dir.join("decision.txt");
        config.server.surface_launcher = actor_launcher(&decision, "none");
        config.capture_max_fps = 2;
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let server = thread::spawn(move || serving.serve());
        let socket = service.server().socket_path().to_path_buf();
        wait_socket(&socket);
        let mut client = LifeClient::connect(&socket).unwrap();
        let handle = service.handle();
        let (id, token) = start_session_full(&mut client, &handle);
        let seq = wait_for_observation(&service).seq;
        let payload = json!({"action":click_action(seq)});
        let response = client.request("action.propose", Some(&id), payload.clone());
        assert_eq!(response.result.unwrap()["decision"], "confirm");
        let pending = handle.pending_confirmation_view().unwrap();
        if event.is_empty() {
            drop(client);
            assert!(wait_until(1500, || service.is_paused().is_some()));
            assert!(!service.resume_after_user_review());
            client = LifeClient::connect(&socket).unwrap();
            handle.authorize_session_rebind(&id);
            assert!(
                client
                    .request("session.rebind", Some(&id), json!({"recovery_token":token}))
                    .ok
            );
        } else {
            service.apply_compositor_event(HyprlandEvent::parse(event).unwrap());
            service.apply_compositor_event(HyprlandEvent::parse("activewindowv2>>abc").unwrap());
        }
        assert_eq!(service.is_paused().as_deref(), Some(reason));
        assert!(service.latest_observation().is_none());
        assert!(!handle.injection_suspended());
        let cancelled = handle.last_confirmation_resolution().unwrap();
        assert_eq!(cancelled.confirmation_id, pending.confirmation_id);
        assert!(!cancelled.approved && !cancelled.executed);
        fs::write(&decision, "approve\n").unwrap();
        let blocked = client.request("action.propose", Some(&id), payload.clone());
        assert_eq!(blocked.error.unwrap().code, ErrorCode::InjectionSuspended);
        if reason != "window_closed" {
            assert!(service.resume_after_user_review());
            assert!(wait_for_observation(&service).seq > seq);
            let stale = client.request("action.propose", Some(&id), payload);
            assert_eq!(stale.error.unwrap().code, ErrorCode::StaleTarget);
        }
        assert!(handle.pending_confirmation_view().is_none());
        assert_eq!(executor.call_count(), 0);
        stop_service(&service, server);
        let records = read_records(service.journal_dir()).unwrap();
        assert!(!records.iter().any(|r| r.kind == "action.dispatch"));
        assert!(records.iter().any(|r| r.kind == "confirmation.resolved"
            && r.data["confirmation_id"] == pending.confirmation_id
            && r.data["approved"] == false
            && r.data["executed"] == false));
        fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn focus_change_without_a_new_frame_blocks_confirmed_pointer() {
    use skynetd::context::{CompositorState, ContextProvider};
    struct Focus(AtomicBool);
    impl ContextProvider for Focus {
        fn snapshot(&self) -> Result<CompositorState, String> {
            let address = if self.0.load(Ordering::SeqCst) {
                "0xdef"
            } else {
                "0xabc"
            };
            let active = json!({
                "address": address, "class": "fixture", "mapped": true,
                "monitor": 0, "at": [0, 0], "size": [640, 480]
            });
            CompositorState::from_hyprctl_with_active(
                &json!([active]).to_string(),
                r#"[{"id":0,"name":"HEADLESS-1","width":1920,"height":1080,"focused":true}]"#,
                None,
                Some(&active.to_string()),
            )
            .map_err(|e| e.to_string())
        }
    }
    let focus = Arc::new(Focus(AtomicBool::new(false)));
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("focus-loss", executor.clone(), capture, target);
    let decision = dir.join("decision.txt");
    config.server.context_provider = Some(focus.clone());
    config.server.surface_launcher = actor_launcher(&decision, "none");
    config.capture_max_fps = 2;
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let server = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let seq = wait_for_observation(&service).target.observation_seq;
    let response = client.request(
        "action.propose",
        Some(&id),
        json!({"action": click_action(seq)}),
    );
    assert_eq!(response.result.unwrap()["decision"], "confirm");
    focus.0.store(true, Ordering::SeqCst);
    fs::write(decision, "approve\n").unwrap();
    assert!(wait_until(1500, || service
        .handle()
        .last_confirmation_resolution()
        .is_some()));
    let resolution = service.handle().last_confirmation_resolution().unwrap();
    assert!(!resolution.executed);
    assert_eq!(service.is_paused().as_deref(), Some("target_invalidated"));
    assert_eq!(executor.call_count(), 0);
    stop_service(&service, server);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn rotated_journal_preserves_distinct_intents_and_review() {
    let dir = fresh_dir("rotate-doubt");
    let mut journal = DaemonJournal::open(&dir, 4096).unwrap();
    let emit = |journal: &mut DaemonJournal| {
        for _ in 0..80 {
            journal
                .append("error", None, json!({"code":"fixture"}))
                .unwrap();
        }
        assert_eq!(journal.records(), read_records(&dir).unwrap());
    };
    let first = journal
        .append("action.dispatch", Some("one"), json!({"action_id":"same"}))
        .unwrap();
    journal
        .append(
            "action.result",
            Some("one"),
            json!({"action_id":"same","dispatch_seq":first.seq,"ok":true}),
        )
        .unwrap();
    let second = journal
        .append("action.dispatch", Some("one"), json!({"action_id":"same"}))
        .unwrap();
    journal
        .append(
            "action.result",
            Some("two"),
            json!({"action_id":"same","dispatch_seq":second.seq,"ok":true}),
        )
        .unwrap();
    emit(&mut journal);
    drop(journal);
    let mut journal = DaemonJournal::open(&dir, 4096).unwrap();
    let recovered = journal.recover_unresolved_intents().unwrap();
    assert_eq!(recovered.len(), 1);
    assert_eq!(recovered[0].data["dispatch_seq"], second.seq);
    emit(&mut journal);
    drop(journal);
    let mut config = ServiceConfig::new(dir.join("daemon.sock"));
    config.journal_dir = Some(dir.clone());
    let service = DaemonService::start(config).unwrap();
    assert_eq!(
        service.is_paused().as_deref(),
        Some("in_doubt_reconciliation")
    );
    service.stop();
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn default_budget_limits_survive_rotation_downtime_and_authorized_rebind() {
    use skynet_protocol::SessionMode;
    use skynetd::session::SessionManager;
    for limit in [
        "steps",
        "seconds",
        "cloud",
        "rate",
        "failures",
        "typing",
        "typing_lower",
    ] {
        let mut sessions =
            SessionManager::new(SessionMode::Balanced, SessionBudget::default()).unwrap();
        let started = sessions.start(1, true).unwrap();
        let session = sessions.active_mut().unwrap();
        let mut snapshot = session.snapshot();
        match limit {
            "steps" => snapshot.steps_used = 39,
            "seconds" => snapshot.handle.started_at -= 301,
            "cloud" => {
                for _ in 0..10 {
                    session.record_cloud_call().unwrap();
                }
                assert!(session.record_cloud_call().is_err());
                snapshot = session.snapshot();
            }
            "rate" => {
                for _ in 0..10 {
                    session.record_step().unwrap();
                }
                assert!(session.record_step().is_err());
                snapshot = session.snapshot();
            }
            "failures" => {
                for _ in 0..3 {
                    session.record_outcome(false);
                }
                snapshot = session.snapshot();
            }
            "typing" => snapshot.handle.budget.max_typed_chars_per_action = 9999,
            "typing_lower" => snapshot.handle.budget.max_typed_chars_per_action = 3999,
            _ => unreachable!(),
        }
        let target = entity_target();
        let (capture, _) = FakeCapture::new(target.clone());
        let (executor, _) = FakeExecutor::new();
        let (mut config, dir) = base_config(limit, executor.clone(), capture, target);
        let id = &started.handle.id;
        let mut journal = DaemonJournal::open(config.journal_dir.as_ref().unwrap(), 4096).unwrap();
        journal
            .append("session.snapshot", Some(id), json!(snapshot))
            .unwrap();
        for _ in 0..60 {
            journal
                .append("error", None, json!({"code":"fixture"}))
                .unwrap();
        }
        drop(journal);
        let socket = config.socket_path.clone();
        config.journal_max_bytes = 4096;
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let worker = thread::spawn(move || serving.serve());
        let mut client = LifeClient::connect(&socket).unwrap();
        service.handle().authorize_session_start();
        assert_eq!(
            client
                .request("session.start", None, json!({}))
                .error
                .unwrap()
                .code,
            ErrorCode::SessionExists
        );
        service.handle().authorize_session_rebind(id);
        assert!(
            client
                .request(
                    "session.rebind",
                    Some(id),
                    json!({"recovery_token":started.recovery_token})
                )
                .ok
        );
        assert!(service.resume_after_user_review());
        if limit == "steps" {
            let last = client.request("action.propose", Some(id), json!({"action":wait_action(0)}));
            assert!(last.ok, "step 40: {:?}", last.error);
            assert_eq!(executor.call_count(), 1);
        }
        let action = if limit.starts_with("typing") {
            let status = client
                .request("session.status", Some(id), json!({}))
                .result
                .unwrap();
            let max = if limit == "typing" { 4000 } else { 3999 };
            assert_eq!(status["budget"]["max_typed_chars_per_action"], max);
            type_action(wait_for_observation(&service).seq, &"x".repeat(max + 1))
        } else {
            wait_action(0)
        };
        let denied = client.request("action.propose", Some(id), json!({"action":action}));
        let error = denied.error.unwrap();
        if limit == "typing" {
            // The wire format enforces the absolute ceiling before session accounting.
            assert_eq!(error.code, ErrorCode::OutOfRange);
            assert!(error.message.contains("4000"), "{}", error.message);
        } else {
            assert_eq!(error.code, ErrorCode::BudgetExhausted, "{limit}");
        }
        assert_eq!(
            executor.call_count(),
            usize::from(limit == "steps"),
            "{limit}"
        );
        assert!(!service.handle().injection_suspended());
        stop_service(&service, worker);
        let _ = fs::remove_dir_all(dir);
    }
}

#[test]
fn unauthorized_traffic_cannot_keep_an_idle_lease_alive() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("idle-lease", executor.clone(), capture, target);
    config.watchdog_timeout = Duration::from_millis(200);
    let socket = config.socket_path.clone();
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let worker = thread::spawn(move || serving.serve());
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let mut other = LifeClient::connect(&socket).unwrap();
    let unauthorized = other.request(
        "action.propose",
        Some(&id),
        json!({"action":wait_action(0)}),
    );
    assert_eq!(unauthorized.error.unwrap().code, ErrorCode::SessionInvalid);
    assert!(
        service
            .handle()
            .journal_records()
            .unwrap()
            .iter()
            .all(|record| record.kind != "action.proposed")
    );
    for _ in 0..12 {
        assert!(!other.request("session.status", Some(&id), json!({})).ok);
        thread::sleep(Duration::from_millis(25));
    }
    assert_eq!(
        service.is_paused().as_deref(),
        Some("watchdog_heartbeat_timeout")
    );
    assert!(
        !client
            .request(
                "action.propose",
                Some(&id),
                json!({"action":wait_action(0)})
            )
            .ok
    );
    assert_eq!(executor.call_count(), 0);
    stop_service(&service, worker);
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn losing_the_stop_subscription_pauses_the_daemon() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("stop-subscription", executor, capture, target);
    let stop_socket = dir.join("stop.sock");
    let listener = UnixListener::bind(&stop_socket).expect("bind fake stop service");
    config.stop_socket = Some(stop_socket);
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let worker = thread::spawn(move || serving.serve());
    let (mut subscription, _) = listener.accept().expect("stop subscriber");
    let mut line = String::new();
    BufReader::new(&subscription).read_line(&mut line).unwrap();
    assert_eq!(line.trim(), r#"{"command":"subscribe"}"#);
    subscription
        .write_all(b"{\"ok\":true,\"subscribed\":true}\n")
        .unwrap();
    drop(subscription);
    drop(listener);
    assert!(wait_until(500, || {
        service.is_paused().as_deref() == Some("stop_subscription_lost")
    }));
    stop_service(&service, worker);
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn session_status_reports_watchdog_pause_after_agent_stalls() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (mut config, dir) = base_config("status-watchdog", executor, capture, target);
    config.watchdog_timeout = Duration::from_millis(200);
    let socket = config.socket_path.clone();
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let worker = thread::spawn(move || serving.serve());
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    let status = client.request("session.status", Some(&id), json!({}));
    assert_eq!(status.result.unwrap().get("paused"), Some(&Value::Null));
    // Leave the lease connected but silent for the watchdog and its polling tick.
    assert!(wait_until(500, || service.is_paused().is_some()));
    let status = client.request("session.status", Some(&id), json!({}));
    assert_eq!(
        status.result.unwrap()["paused"],
        "watchdog_heartbeat_timeout"
    );
    stop_service(&service, worker);
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn context_get_reports_pause_reason_instead_of_opaque_message() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (config, dir) = base_config("context-pause-reason", executor, capture, target);
    let socket = config.socket_path.clone();
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let worker = thread::spawn(move || serving.serve());
    let mut client = LifeClient::connect(&socket).unwrap();
    let id = start_session(&mut client, &service.handle());
    service.handle().pause("watchdog_heartbeat_timeout");
    let response = client.request("context.get", Some(&id), json!({}));
    assert!(!response.ok);
    let error = response.error.expect("context.get error");
    assert_eq!(error.code, ErrorCode::InjectionSuspended);
    assert!(
        error.message.contains("watchdog_heartbeat_timeout"),
        "expected pause reason in error message, got: {:?}",
        error.message
    );
    stop_service(&service, worker);
    let _ = fs::remove_dir_all(dir);
}

#[test]
fn desktop_focus_change_latches_only_for_pins_or_pending_input() {
    use skynetd::context::HyprlandEvent;
    for case in ["idle", "window", "click", "type", "executing"] {
        let window = case == "window";
        let target = if window {
            entity_target()
        } else {
            Target {
                kind: TargetKind::Monitor,
                connector: Some("HEADLESS-1".into()),
                address: None,
                observation_seq: 0,
            }
        };
        let (capture, _) = FakeCapture::new(target.clone());
        let (executor, started) = FakeExecutor::new();
        executor.set_blocking();
        let (mut config, dir) = base_config("desktop-focus", executor.clone(), capture, target);
        config.capture_max_fps = 2;
        config.server.surface_launcher = actor_launcher(&dir.join("decision"), "none");
        let service = DaemonService::start(config).unwrap();
        let serving = service.clone();
        let server = thread::spawn(move || serving.serve());
        let socket = service.server().socket_path();
        wait_socket(socket);
        let mut client = LifeClient::connect(socket).unwrap();
        let id = start_session(&mut client, &service.handle());
        let seq = wait_for_observation(&service).target.observation_seq;
        if matches!(case, "click" | "type" | "executing") {
            let mut action = if case == "type" {
                type_action(seq, "example")
            } else {
                click_action(seq)
            };
            action["target"] =
                json!({"kind":"monitor","connector":"HEADLESS-1","observation_seq":seq});
            let response = client.request("action.propose", Some(&id), json!({"action":action}));
            assert_eq!(response.result.unwrap()["decision"], "confirm");
        }
        if case == "executing" {
            fs::write(dir.join("decision"), "approve\n").unwrap();
            started.recv_timeout(Duration::from_secs(3)).unwrap();
        }
        service.apply_compositor_event(HyprlandEvent::parse("activewindowv2>>def").unwrap());
        assert_eq!(
            service.is_paused().as_deref(),
            (case != "idle").then_some("focus_changed"),
            "{case}"
        );
        assert!(!service.handle().injection_suspended());
        assert_eq!(executor.call_count(), usize::from(case == "executing"));
        stop_service(&service, server);
        fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn desktop_control_end_session_retires_orphan_and_requires_fresh_start() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, _) = FakeExecutor::new();
    let (config, dir) = base_config("desktop-orphan", executor, capture, target);
    let service = DaemonService::start(config).unwrap();
    let serving = service.clone();
    let server = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path();
    wait_socket(socket);
    let handle = service.handle();
    let mut client = LifeClient::connect(socket).unwrap();
    let id = start_session(&mut client, &handle);
    wait_for_observation(&service);
    drop(client);
    assert!(wait_until(1500, || service.is_paused().as_deref()
        == Some("agent_disconnect")));
    handle.authorize_session_start();
    for wrong in ["", "sess_00000000000000000000000000000000"] {
        assert!(handle.force_end_session(wrong).is_err());
        assert_eq!(handle.active_session_id().as_deref(), Some(id.as_str()));
    }
    handle.force_end_session(&id).unwrap();
    assert!(handle.active_session_id().is_none());
    assert!(service.latest_observation().is_none());
    let records = read_records(service.journal_dir()).unwrap();
    assert!(records.iter().any(|r| r.kind == "session.ended"
        && r.session_id.as_deref() == Some(id.as_str())
        && r.data["reason"] == "control_force_end"));
    let mut next = LifeClient::connect(socket).unwrap();
    assert!(!next.request("session.start", None, json!({})).ok);
    assert_ne!(start_session(&mut next, &handle), id);
    wait_for_observation(&service);
    stop_service(&service, server);
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn task_fence_and_health_are_independent_of_blocked_execution() {
    let target = entity_target();
    let (capture, _) = FakeCapture::new(target.clone());
    let (executor, started) = FakeExecutor::new();
    executor.set_blocking();
    let (mut config, dir) = base_config("task-fence", executor.clone(), capture, target);
    config.watchdog_timeout = Duration::from_secs(10);
    let service = DaemonService::start(config).expect("start");
    let serving = service.clone();
    let serve_handle = thread::spawn(move || serving.serve());
    let socket = service.server().socket_path().to_path_buf();
    wait_socket(&socket);
    let mut client = LifeClient::connect(&socket).expect("connect");
    let handle = service.handle();
    handle.authorize_session_start();
    let response = client.request("session.start", None, json!({"task_fencing":true}));
    assert!(response.ok);
    let result = response.result.unwrap();
    let session = result["session_handle"]["id"].as_str().unwrap().to_owned();
    let lease = result["connection_lease"].as_str().unwrap().to_owned();
    let _ = wait_for_observation(&service);
    let request = json!({"id":"blocked", "op":"action.propose", "session_handle":session,
        "payload":{"action":wait_action(0),"task_generation":1}});
    let worker = thread::spawn(move || (client.request_value(&request), client));
    started
        .recv_timeout(Duration::from_secs(2))
        .expect("execution entered");
    let mut observer = LifeClient::connect(&socket).expect("second authenticated connection");
    let status = observer.request("session.status", Some(&session), json!({}));
    assert!(
        !status.ok,
        "ordinary connection must not inherit session authority"
    );
    assert!(handle.task_session_health(&session, "invalid").is_err());
    assert!(handle.fence_task(&session, "invalid", 1).is_err());
    assert_eq!(
        handle.task_session_health(&session, &lease).unwrap()["active"],
        true
    );
    assert!(
        !worker.is_finished(),
        "status must finish while execution is blocked"
    );
    handle.fence_task(&session, &lease, 1).expect("fence");
    let (response, mut client) = worker.join().expect("worker");
    assert!(!response.ok);
    for payload in [
        json!({"action":wait_action(0),"task_generation":1}),
        json!({"action":wait_action(0)}),
    ] {
        let stale = client.request("action.propose", Some(&session), payload);
        assert_eq!(stale.error.unwrap().code, ErrorCode::InjectionSuspended);
    }
    assert_eq!(executor.call_count(), 1);
    executor.cancelled_connections.lock().unwrap().clear();
    for invalid in [json!(0), json!(true), json!("2"), Value::Null] {
        let malformed = client.request(
            "action.propose",
            Some(&session),
            json!({"action":wait_action(0),"task_generation":invalid}),
        );
        assert_eq!(malformed.error.unwrap().code, ErrorCode::SchemaInvalid);
    }
    executor.release();
    let next = client.request(
        "action.propose",
        Some(&session),
        json!({"action":wait_action(0),"task_generation":2}),
    );
    assert!(next.ok, "new task generation: {:?}", next.error);
    handle
        .fence_task(&session, &lease, 1)
        .expect("duplicate stale fence");
    let next = client.request(
        "action.propose",
        Some(&session),
        json!({"action":wait_action(0),"task_generation":2}),
    );
    assert!(next.ok);
    assert_eq!(executor.call_count(), 3);
    drop(client);
    drop(observer);
    stop_service(&service, serve_handle);
    let _ = fs::remove_dir_all(&dir);
}
