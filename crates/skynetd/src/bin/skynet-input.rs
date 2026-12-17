//! Native input diagnostic and integration binary.
//!
//! Reads an observation JSON document (for example the output of
//! `skynet-capture`), revalidates it against live compositor context, then
//! executes one native input action through `zwlr_virtual_pointer_v1` and
//! `zwp_virtual_keyboard_v1`.
//!
//! Optional external stop wiring:
//! - `--stop-socket PATH` subscribes to the local stop service and cancels an
//!   in-flight action immediately on a stop event.
//! - `--supervise PATH` runs an independent input supervisor that owns the
//!   virtual devices and executes worker requests; if a worker dies (including
//!   `SIGKILL`), the supervisor cancels and releases held input.
//! - `--supervisor-socket PATH` sends one request to that supervisor.
//!
//! Exit codes: 0 success, 1 typed input failure, 2 usage error.

use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::{Value, json};
use skynet_protocol::{Button, Target};
use skynetd::capture::Observation;
use skynetd::context::{HyprlandContext, LogicalGeometry, PixelGeometry, Transform};
use skynetd::coordinates::CurrentTarget;
use skynetd::input::{
    CancellationToken, InputBackend, InputError, Keymap, NativeAction, NativeInput, ReleasedInput,
};
use skynetd::stop::{StopSource, StopSubscription, unix_now_ns};

#[derive(Debug, Deserialize)]
struct GeometryJson {
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    scale: f64,
}

#[derive(Debug, Deserialize)]
struct PixelJson {
    width: u32,
    height: u32,
}

#[derive(Debug, Deserialize)]
struct ObservationJson {
    seq: u64,
    target: Target,
    captured_at: f64,
    logical_geometry: GeometryJson,
    pixel_geometry: PixelJson,
    transform: String,
    #[serde(default)]
    cursor_present: bool,
    #[serde(default)]
    overlays_present: bool,
}

#[derive(Debug, Clone)]
struct Options {
    observation_json: Option<String>,
    observation_file: Option<String>,
    action: Option<String>,
    x: Option<f64>,
    y: Option<f64>,
    dx: Option<f64>,
    dy: Option<f64>,
    button: Button,
    count: u8,
    from_x: Option<f64>,
    from_y: Option<f64>,
    to_x: Option<f64>,
    to_y: Option<f64>,
    duration_ms: Option<u64>,
    text: Option<String>,
    keys: Option<Vec<String>>,
    layout: String,
    variant: String,
    cancel_after_ms: Option<u64>,
    stop_socket: Option<String>,
    ready_file: Option<String>,
    supervise: Option<String>,
    supervisor_socket: Option<String>,
    event_log: Option<String>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            observation_json: None,
            observation_file: None,
            action: None,
            x: None,
            y: None,
            dx: None,
            dy: None,
            button: Button::Left,
            count: 1,
            from_x: None,
            from_y: None,
            to_x: None,
            to_y: None,
            duration_ms: None,
            text: None,
            keys: None,
            layout: "us".to_owned(),
            variant: String::new(),
            cancel_after_ms: None,
            stop_socket: None,
            ready_file: None,
            supervise: None,
            supervisor_socket: None,
            event_log: None,
        }
    }
}

fn usage(message: impl Into<String>) -> ExitCode {
    let message = message.into();
    println!(
        "{}",
        json!({"ok": false, "code": "invalid_request", "error": message})
    );
    ExitCode::from(2)
}

fn require_f64(value: Option<f64>, name: &str) -> Result<f64, String> {
    value.ok_or_else(|| format!("{name} is required for this action"))
}

fn parse_u64(value: &str, name: &str) -> Result<u64, String> {
    value
        .parse::<u64>()
        .map_err(|_| format!("{name} expects a non-negative integer, got {value:?}"))
}

fn parse_f64(value: &str, name: &str) -> Result<f64, String> {
    value
        .parse::<f64>()
        .map_err(|_| format!("{name} expects a number, got {value:?}"))
}

fn parse_options() -> Result<Options, String> {
    let mut options = Options::default();
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        let mut value = |name: &str| {
            args.next()
                .ok_or_else(|| format!("{name} requires a value"))
        };
        match arg.as_str() {
            "--observation-json" => {
                options.observation_json = Some(value("--observation-json")?);
            }
            "--observation-file" => {
                options.observation_file = Some(value("--observation-file")?);
            }
            "--action" => options.action = Some(value("--action")?),
            "--x" => options.x = Some(parse_f64(&value("--x")?, "--x")?),
            "--y" => options.y = Some(parse_f64(&value("--y")?, "--y")?),
            "--dx" => options.dx = Some(parse_f64(&value("--dx")?, "--dx")?),
            "--dy" => options.dy = Some(parse_f64(&value("--dy")?, "--dy")?),
            "--button" => {
                options.button = match value("--button")?.as_str() {
                    "left" => Button::Left,
                    "right" => Button::Right,
                    "middle" => Button::Middle,
                    other => return Err(format!("unknown button {other:?}")),
                };
            }
            "--count" => {
                let count = parse_u64(&value("--count")?, "--count")?;
                options.count =
                    u8::try_from(count).map_err(|_| "--count does not fit in u8".to_owned())?;
            }
            "--from-x" => options.from_x = Some(parse_f64(&value("--from-x")?, "--from-x")?),
            "--from-y" => options.from_y = Some(parse_f64(&value("--from-y")?, "--from-y")?),
            "--to-x" => options.to_x = Some(parse_f64(&value("--to-x")?, "--to-x")?),
            "--to-y" => options.to_y = Some(parse_f64(&value("--to-y")?, "--to-y")?),
            "--duration-ms" => {
                options.duration_ms = Some(parse_u64(&value("--duration-ms")?, "--duration-ms")?)
            }
            "--text" => options.text = Some(value("--text")?),
            "--keys" => {
                let raw = value("--keys")?;
                options.keys = Some(
                    raw.split(',')
                        .map(|item| item.trim().to_owned())
                        .filter(|item| !item.is_empty())
                        .collect(),
                );
            }
            "--layout" => options.layout = value("--layout")?,
            "--layout-variant" => options.variant = value("--layout-variant")?,
            "--cancel-after-ms" => {
                options.cancel_after_ms = Some(parse_u64(
                    &value("--cancel-after-ms")?,
                    "--cancel-after-ms",
                )?)
            }
            "--stop-socket" => options.stop_socket = Some(value("--stop-socket")?),
            "--ready-file" => options.ready_file = Some(value("--ready-file")?),
            "--supervise" => options.supervise = Some(value("--supervise")?),
            "--supervisor-socket" => {
                options.supervisor_socket = Some(value("--supervisor-socket")?)
            }
            "--event-log" => options.event_log = Some(value("--event-log")?),
            "-h" | "--help" => {
                return Err(
                    "usage: skynet-input (--observation-json JSON | --observation-file PATH) \
                     --action move|click|scroll|drag|type|key|hold [action fields] \
                     [--layout us|ru] [--cancel-after-ms N] [--stop-socket PATH] \
                     [--ready-file PATH] [--supervisor-socket PATH]\n\
                     \x20      skynet-input --supervise PATH [--stop-socket PATH] \
                     [--ready-file PATH] [--event-log PATH]"
                        .to_owned(),
                );
            }
            other => return Err(format!("unknown argument {other:?}")),
        }
    }
    if options.supervise.is_some() {
        if options.observation_json.is_some()
            || options.observation_file.is_some()
            || options.action.is_some()
        {
            return Err(
                "--supervise starts a supervisor and cannot take an observation or action"
                    .to_owned(),
            );
        }
        if options.supervisor_socket.is_some() {
            return Err("--supervise and --supervisor-socket cannot be combined".to_owned());
        }
        return Ok(options);
    }
    if options.observation_json.is_none() && options.observation_file.is_none() {
        return Err("--observation-json or --observation-file is required".to_owned());
    }
    if options.action.is_none() {
        return Err("--action is required".to_owned());
    }
    Ok(options)
}

fn parse_transform(raw: &str) -> Result<Transform, String> {
    match raw {
        "normal" => Ok(Transform::Normal),
        "rotate90" => Ok(Transform::Rotate90),
        "rotate180" => Ok(Transform::Rotate180),
        "rotate270" => Ok(Transform::Rotate270),
        "flipped" => Ok(Transform::Flipped),
        "flipped90" => Ok(Transform::Flipped90),
        "flipped180" => Ok(Transform::Flipped180),
        "flipped270" => Ok(Transform::Flipped270),
        other => Err(format!("unknown transform {other:?}")),
    }
}

fn raw_observation(options: &Options) -> Result<String, String> {
    if let Some(json) = &options.observation_json {
        Ok(json.clone())
    } else {
        let path = options
            .observation_file
            .as_deref()
            .expect("observation source checked");
        std::fs::read_to_string(path)
            .map_err(|error| format!("cannot read observation file {path}: {error}"))
    }
}

fn parse_observation_raw(raw: &str) -> Result<Observation, String> {
    let parsed: ObservationJson =
        serde_json::from_str(raw).map_err(|error| format!("invalid observation JSON: {error}"))?;
    Ok(Observation {
        seq: parsed.seq,
        target: parsed.target,
        captured_at: parsed.captured_at,
        logical_geometry: LogicalGeometry::new(
            parsed.logical_geometry.x,
            parsed.logical_geometry.y,
            parsed.logical_geometry.width,
            parsed.logical_geometry.height,
            parsed.logical_geometry.scale,
        ),
        pixel_geometry: PixelGeometry {
            width: parsed.pixel_geometry.width,
            height: parsed.pixel_geometry.height,
        },
        transform: parse_transform(&parsed.transform)?,
        cursor_present: parsed.cursor_present,
        overlays_present: parsed.overlays_present,
    })
}

fn parse_action(options: &Options) -> Result<NativeAction, String> {
    let action = options.action.as_deref().unwrap_or_default();
    Ok(match action {
        "move" => NativeAction::Move {
            x: require_f64(options.x, "--x")?,
            y: require_f64(options.y, "--y")?,
        },
        "click" => NativeAction::Click {
            x: require_f64(options.x, "--x")?,
            y: require_f64(options.y, "--y")?,
            button: options.button,
            count: options.count,
        },
        "scroll" => NativeAction::Scroll {
            x: require_f64(options.x, "--x")?,
            y: require_f64(options.y, "--y")?,
            dx: options
                .dx
                .ok_or_else(|| "--dx is required for scroll".to_owned())?,
            dy: options
                .dy
                .ok_or_else(|| "--dy is required for scroll".to_owned())?,
        },
        "drag" => NativeAction::Drag {
            from_x: require_f64(options.from_x, "--from-x")?,
            from_y: require_f64(options.from_y, "--from-y")?,
            to_x: require_f64(options.to_x, "--to-x")?,
            to_y: require_f64(options.to_y, "--to-y")?,
            duration_ms: options
                .duration_ms
                .ok_or_else(|| "--duration-ms is required for drag".to_owned())?,
        },
        "type" => NativeAction::Type {
            text: options
                .text
                .clone()
                .ok_or_else(|| "--text is required for type".to_owned())?,
        },
        "key" => NativeAction::Key {
            keys: options
                .keys
                .clone()
                .filter(|keys| !keys.is_empty())
                .ok_or_else(|| "--keys is required for key".to_owned())?,
        },
        "hold" => NativeAction::Hold {
            keys: options
                .keys
                .clone()
                .filter(|keys| !keys.is_empty())
                .ok_or_else(|| "--keys is required for hold".to_owned())?,
            duration_ms: options
                .duration_ms
                .ok_or_else(|| "--duration-ms is required for hold".to_owned())?,
        },
        other => return Err(format!("unknown action {other:?}")),
    })
}

fn released_json(released: &[ReleasedInput]) -> Vec<Value> {
    released
        .iter()
        .map(|item| match item {
            ReleasedInput::Key(keycode) => json!({"kind": "key", "keycode": keycode}),
            ReleasedInput::Button(button) => json!({"kind": "button", "button": button}),
        })
        .collect()
}

#[derive(Debug, Clone, Default)]
struct ObservedStop {
    source: Option<StopSource>,
    seq: Option<u64>,
    event_unix_ns: Option<u64>,
    received_unix_ns: Option<u64>,
}

impl ObservedStop {
    fn is_present(&self) -> bool {
        self.source.is_some()
            || self.seq.is_some()
            || self.event_unix_ns.is_some()
            || self.received_unix_ns.is_some()
    }
}

fn observed_stop_json(stop: Option<&ObservedStop>) -> Value {
    match stop {
        Some(stop) if stop.is_present() => json!({
            "source": stop.source.map(StopSource::as_str),
            "seq": stop.seq,
            "event_unix_ns": stop.event_unix_ns,
            "received_unix_ns": stop.received_unix_ns,
        }),
        _ => Value::Null,
    }
}

fn write_ready_file(path: &str, payload: Value) -> Result<(), InputError> {
    if let Some(parent) = Path::new(path).parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent).map_err(|error| InputError::Io(error.to_string()))?;
    }
    let mut bytes =
        serde_json::to_vec(&payload).map_err(|error| InputError::Io(error.to_string()))?;
    bytes.push(b'\n');
    fs::write(path, bytes).map_err(|error| InputError::Io(format!("ready file {path}: {error}")))
}

fn report_ok(
    action: &str,
    layout: &str,
    receipt: &skynetd::input::InputReceipt,
    elapsed_ms: f64,
    cancel_latency_ms: Option<f64>,
    last_event_unix_ns: Option<u64>,
    stop: Option<&ObservedStop>,
) -> Value {
    json!({
        "ok": true,
        "action": receipt.action,
        "requested_action": action,
        "layout": layout,
        "target": receipt.target,
        "event_count": receipt.event_count,
        "pointer": receipt.pointer.map(|pointer| json!({
            "x": pointer.x,
            "y": pointer.y,
            "x_extent": pointer.x_extent,
            "y_extent": pointer.y_extent,
        })),
        "released": released_json(&receipt.released),
        "elapsed_ms": elapsed_ms,
        "cancel_latency_ms": cancel_latency_ms,
        "last_event_unix_ns": last_event_unix_ns,
        "stop": observed_stop_json(stop),
    })
}

fn failure_json(failure: &RunFailure, extra: Option<Value>) -> Value {
    let mut value = json!({
        "ok": false,
        "code": failure.error.code(),
        "error": failure.error.to_string(),
        "elapsed_ms": failure.elapsed_ms,
        "cancel_latency_ms": failure.cancel_latency_ms,
        "last_event_unix_ns": failure.last_event_unix_ns,
        "released": released_json(&failure.released),
        "stop": observed_stop_json(failure.stop.as_deref()),
    });
    if let (Some(extra), Some(object)) = (extra, value.as_object_mut())
        && let Some(extra_object) = extra.as_object()
    {
        for (key, item) in extra_object {
            object.insert(key.clone(), item.clone());
        }
    }
    value
}

struct RunFailure {
    error: Box<InputError>,
    elapsed_ms: f64,
    cancel_latency_ms: Option<f64>,
    last_event_unix_ns: Option<u64>,
    released: Vec<ReleasedInput>,
    stop: Option<Box<ObservedStop>>,
}

impl RunFailure {
    fn early(started: Instant, error: InputError) -> Self {
        Self {
            error: Box::new(error),
            elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
            cancel_latency_ms: None,
            last_event_unix_ns: None,
            released: Vec::new(),
            stop: None,
        }
    }
}

fn spawn_one_shot_stop_watcher(
    mut subscription: StopSubscription,
    cancel: CancellationToken,
    cancel_time: Arc<Mutex<Option<Instant>>>,
    observed: Arc<Mutex<ObservedStop>>,
) {
    std::thread::spawn(move || match subscription.next_event() {
        Ok(event) => {
            let now = Instant::now();
            let received = unix_now_ns();
            {
                let mut info = observed
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                *info = ObservedStop {
                    source: Some(event.source),
                    seq: Some(event.seq),
                    event_unix_ns: Some(event.unix_ns),
                    received_unix_ns: Some(received),
                };
            }
            *cancel_time
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(now);
            cancel.cancel();
        }
        Err(_) => {
            // Fail closed: losing the stop subscription cancels in-flight input.
            let now = Instant::now();
            *cancel_time
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(now);
            cancel.cancel();
        }
    });
}

fn run_direct(options: Options) -> Result<Value, RunFailure> {
    let started = Instant::now();
    let observation = raw_observation(&options)
        .and_then(|raw| parse_observation_raw(&raw))
        .map_err(|message| RunFailure::early(started, InputError::InvalidAction(message)))?;
    let action = parse_action(&options)
        .map_err(|message| RunFailure::early(started, InputError::InvalidAction(message)))?;
    let action_name = options.action.clone().unwrap_or_default();
    let context = HyprlandContext::from_env()
        .map_err(|error| RunFailure::early(started, InputError::Context(error.to_string())))?;
    let state = context
        .query_state()
        .map_err(|error| RunFailure::early(started, InputError::Context(error.to_string())))?;
    let current = CurrentTarget::from_state(&state, &observation)
        .map_err(|error| RunFailure::early(started, error.into()))?;
    let keymap = Keymap::named(&options.layout, &options.variant)
        .map_err(|error| RunFailure::early(started, error))?;

    let cancel = CancellationToken::new();
    let cancel_time: Arc<Mutex<Option<Instant>>> = Arc::new(Mutex::new(None));
    let observed_stop: Arc<Mutex<ObservedStop>> = Arc::new(Mutex::new(ObservedStop::default()));
    let _cancel_thread = options.cancel_after_ms.map(|after_ms| {
        let token = cancel.clone();
        let recorded = cancel_time.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(after_ms));
            *recorded.lock().expect("cancel time lock") = Some(Instant::now());
            token.cancel();
        })
    });
    if let Some(path) = options.stop_socket.as_deref() {
        let subscription = StopSubscription::connect(Path::new(path)).map_err(|error| {
            RunFailure::early(
                started,
                InputError::Io(format!("stop subscription {path}: {error}")),
            )
        })?;
        spawn_one_shot_stop_watcher(
            subscription,
            cancel.clone(),
            cancel_time.clone(),
            observed_stop.clone(),
        );
    }

    let mut input = NativeInput::connect_with_keymap(context, keymap)
        .map_err(|error| RunFailure::early(started, error))?;
    if let Some(path) = options.ready_file.as_deref() {
        write_ready_file(
            path,
            json!({
                "ready": true,
                "pid": std::process::id(),
                "mode": "direct",
                "action": action_name,
                "stop_subscribed": options.stop_socket.is_some(),
            }),
        )
        .map_err(|error| RunFailure::early(started, error))?;
    }
    let result = input.execute(action, &current, &cancel);
    let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
    let recorded = *cancel_time.lock().expect("cancel time lock");
    let cancel_latency_ms = recorded.map(|instant| instant.elapsed().as_secs_f64() * 1000.0);
    let last_event_unix_ns = input.last_event_unix_ns();
    let released = input.last_released().to_vec();
    let stop_value = {
        let stop = observed_stop.lock().expect("stop info lock").clone();
        if stop.is_present() { Some(stop) } else { None }
    };
    let receipt = result.map_err(|error| RunFailure {
        error: Box::new(error),
        elapsed_ms,
        cancel_latency_ms,
        last_event_unix_ns,
        released,
        stop: stop_value.clone().map(Box::new),
    })?;
    Ok(report_ok(
        &action_name,
        &options.layout,
        &receipt,
        elapsed_ms,
        cancel_latency_ms,
        last_event_unix_ns,
        stop_value.as_ref(),
    ))
}

#[derive(Debug, serde::Serialize, serde::Deserialize)]
struct SupervisorRequest {
    observation: String,
    action: NativeAction,
    #[serde(default)]
    layout: Option<String>,
    #[serde(default)]
    variant: Option<String>,
    #[serde(default)]
    ready_file: Option<String>,
    #[serde(default)]
    cancel_after_ms: Option<u64>,
}

fn run_worker(options: Options) -> Result<Value, RunFailure> {
    let started = Instant::now();
    let Some(socket_path) = options.supervisor_socket.as_deref() else {
        return Err(RunFailure::early(
            started,
            InputError::InvalidAction("--supervisor-socket is required".to_owned()),
        ));
    };
    let observation = raw_observation(&options)
        .map_err(|message| RunFailure::early(started, InputError::InvalidAction(message)))?;
    let action = parse_action(&options)
        .map_err(|message| RunFailure::early(started, InputError::InvalidAction(message)))?;
    let request = SupervisorRequest {
        observation,
        action,
        layout: Some(options.layout.clone()),
        variant: Some(options.variant.clone()),
        ready_file: options.ready_file.clone(),
        cancel_after_ms: options.cancel_after_ms,
    };
    let mut stream = UnixStream::connect(socket_path).map_err(|error| {
        RunFailure::early(
            started,
            InputError::Io(format!("supervisor socket {socket_path}: {error}")),
        )
    })?;
    stream
        .set_read_timeout(Some(Duration::from_secs(60)))
        .map_err(|error| RunFailure::early(started, InputError::Io(error.to_string())))?;
    let line = serde_json::to_vec(&request)
        .map_err(|error| RunFailure::early(started, InputError::Io(error.to_string())))?;
    stream
        .write_all(&line)
        .and_then(|_| stream.write_all(b"\n"))
        .and_then(|_| stream.flush())
        .map_err(|error| RunFailure::early(started, InputError::Io(error.to_string())))?;
    let mut reader = BufReader::new(stream);
    let mut response = String::new();
    let read = reader
        .read_line(&mut response)
        .map_err(|error| RunFailure::early(started, InputError::Io(error.to_string())))?;
    if read == 0 {
        return Err(RunFailure::early(
            started,
            InputError::Io("supervisor closed without a response".to_owned()),
        ));
    }
    serde_json::from_str(response.trim()).map_err(|error| {
        RunFailure::early(
            started,
            InputError::Io(format!("invalid supervisor response: {error}")),
        )
    })
}

#[derive(Clone)]
struct ActiveAction {
    token: CancellationToken,
    cancel_time: Arc<Mutex<Option<Instant>>>,
    observed_stop: Arc<Mutex<ObservedStop>>,
}

fn bind_supervisor_listener(path: &Path) -> Result<UnixListener, InputError> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        fs::create_dir_all(parent).map_err(|error| InputError::Io(error.to_string()))?;
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))
            .map_err(|error| InputError::Io(error.to_string()))?;
    }
    if let Ok(metadata) = fs::symlink_metadata(path) {
        if !metadata.file_type().is_socket() {
            return Err(InputError::Io(format!(
                "supervisor socket path {} exists and is not a socket",
                path.display()
            )));
        }
        match UnixStream::connect(path) {
            Ok(_) => {
                return Err(InputError::Io(format!(
                    "supervisor socket {} is already served",
                    path.display()
                )));
            }
            Err(_) => {
                fs::remove_file(path).map_err(|error| InputError::Io(error.to_string()))?;
            }
        }
    }
    let listener = UnixListener::bind(path).map_err(|error| InputError::Io(error.to_string()))?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))
        .map_err(|error| InputError::Io(error.to_string()))?;
    Ok(listener)
}

fn append_event_log(path: &Option<String>, value: &Value) {
    let Some(path) = path else {
        return;
    };
    let Ok(line) = serde_json::to_vec(value) else {
        return;
    };
    if let Ok(mut file) = fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = file.write_all(&line);
        let _ = file.write_all(b"\n");
        let _ = file.flush();
    }
}

fn run_supervisor(options: Options) -> Result<Value, RunFailure> {
    let started = Instant::now();
    let Some(socket_path) = options.supervise.clone() else {
        return Err(RunFailure::early(
            started,
            InputError::InvalidAction("--supervise requires a path".to_owned()),
        ));
    };
    let context = HyprlandContext::from_env()
        .map_err(|error| RunFailure::early(started, InputError::Context(error.to_string())))?;
    let keymap = Keymap::named(&options.layout, &options.variant)
        .map_err(|error| RunFailure::early(started, error))?;
    let mut input = NativeInput::connect_with_keymap(context.clone(), keymap)
        .map_err(|error| RunFailure::early(started, error))?;
    let active: Arc<Mutex<Option<ActiveAction>>> = Arc::new(Mutex::new(None));
    if let Some(stop_path) = options.stop_socket.as_deref() {
        let mut subscription =
            StopSubscription::connect(Path::new(stop_path)).map_err(|error| {
                RunFailure::early(
                    started,
                    InputError::Io(format!("stop subscription {stop_path}: {error}")),
                )
            })?;
        let active_shared = active.clone();
        std::thread::spawn(move || {
            loop {
                match subscription.next_event() {
                    Ok(event) => {
                        let action = active_shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner())
                            .clone();
                        if let Some(action) = action {
                            let now = Instant::now();
                            let received = unix_now_ns();
                            {
                                let mut info = action
                                    .observed_stop
                                    .lock()
                                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                                *info = ObservedStop {
                                    source: Some(event.source),
                                    seq: Some(event.seq),
                                    event_unix_ns: Some(event.unix_ns),
                                    received_unix_ns: Some(received),
                                };
                            }
                            let mut cancel_time = action
                                .cancel_time
                                .lock()
                                .unwrap_or_else(|poisoned| poisoned.into_inner());
                            if cancel_time.is_none() {
                                *cancel_time = Some(now);
                            }
                            drop(cancel_time);
                            action.token.cancel();
                        }
                    }
                    Err(_) => {
                        // Fail closed on stop-subscription loss.
                        let action = active_shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner())
                            .clone();
                        if let Some(action) = action {
                            let now = Instant::now();
                            *action
                                .cancel_time
                                .lock()
                                .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(now);
                            action.token.cancel();
                        }
                        break;
                    }
                }
            }
        });
    }

    let listener = bind_supervisor_listener(Path::new(&socket_path))
        .map_err(|error| RunFailure::early(started, error))?;
    if let Some(path) = options.ready_file.as_deref() {
        write_ready_file(
            path,
            json!({
                "ready": true,
                "pid": std::process::id(),
                "mode": "supervisor",
                "socket": socket_path,
                "layout": options.layout,
                "stop_subscribed": options.stop_socket.is_some(),
            }),
        )
        .map_err(|error| RunFailure::early(started, error))?;
    }

    let mut sequence = 0_u64;
    loop {
        let (mut stream, _address) = listener
            .accept()
            .map_err(|error| RunFailure::early(started, InputError::Io(error.to_string())))?;
        let mut reader = match stream.try_clone() {
            Ok(clone) => BufReader::new(clone),
            Err(error) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({"ok": false, "code": "io_error", "error": error.to_string()}),
                );
                continue;
            }
        };
        let mut line = String::new();
        let read = match reader.read_line(&mut line) {
            Ok(read) => read,
            Err(error) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({"ok": false, "code": "io_error", "error": error.to_string()}),
                );
                continue;
            }
        };
        drop(reader);
        if read == 0 {
            continue;
        }
        sequence += 1;
        let request_started = Instant::now();
        let request: SupervisorRequest = match serde_json::from_str(line.trim()) {
            Ok(request) => request,
            Err(error) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({
                        "ok": false,
                        "code": "invalid_action",
                        "error": format!("invalid supervisor request: {error}"),
                    }),
                );
                continue;
            }
        };
        if request.layout.as_deref().unwrap_or("") != options.layout
            || request.variant.as_deref().unwrap_or("") != options.variant
        {
            let _ = write_supervisor_line(
                &mut stream,
                &json!({
                    "ok": false,
                    "code": "invalid_action",
                    "error": "supervisor keymap layout/variant mismatch",
                }),
            );
            continue;
        }
        let observation = match parse_observation_raw(&request.observation) {
            Ok(observation) => observation,
            Err(message) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({"ok": false, "code": "invalid_action", "error": message}),
                );
                continue;
            }
        };
        let state = match context.query_state() {
            Ok(state) => state,
            Err(error) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({"ok": false, "code": "context_error", "error": error.to_string()}),
                );
                continue;
            }
        };
        let current = match CurrentTarget::from_state(&state, &observation) {
            Ok(current) => current,
            Err(error) => {
                let _ = write_supervisor_line(
                    &mut stream,
                    &json!({"ok": false, "code": "stale_target", "error": error.to_string()}),
                );
                continue;
            }
        };
        let action_name = match &request.action {
            NativeAction::Move { .. } => "move",
            NativeAction::Click { .. } => "click",
            NativeAction::Scroll { .. } => "scroll",
            NativeAction::Drag { .. } => "drag",
            NativeAction::Type { .. } => "type",
            NativeAction::Key { .. } => "key",
            NativeAction::Hold { .. } => "hold",
        };
        let active_action = ActiveAction {
            token: CancellationToken::new(),
            cancel_time: Arc::new(Mutex::new(None)),
            observed_stop: Arc::new(Mutex::new(ObservedStop::default())),
        };
        *active
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(active_action.clone());
        let _cancel_thread = request.cancel_after_ms.map(|after_ms| {
            let token = active_action.token.clone();
            let recorded = active_action.cancel_time.clone();
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(after_ms));
                let mut slot = recorded
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                if slot.is_none() {
                    *slot = Some(Instant::now());
                }
                drop(slot);
                token.cancel();
            })
        });

        let finished = Arc::new(AtomicBool::new(false));
        let worker_disconnected = Arc::new(AtomicBool::new(false));
        if let Ok(mut eof_stream) = stream.try_clone() {
            let token = active_action.token.clone();
            let cancel_time = active_action.cancel_time.clone();
            let finished_flag = finished.clone();
            let disconnected_flag = worker_disconnected.clone();
            std::thread::spawn(move || {
                let mut buffer = [0_u8; 64];
                loop {
                    match eof_stream.read(&mut buffer) {
                        Ok(0) => break,
                        Ok(_) => continue,
                        Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {
                            continue;
                        }
                        Err(_) => break,
                    }
                }
                if !finished_flag.load(Ordering::SeqCst) {
                    disconnected_flag.store(true, Ordering::SeqCst);
                    let mut cancel_time = cancel_time
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    if cancel_time.is_none() {
                        *cancel_time = Some(Instant::now());
                    }
                    drop(cancel_time);
                    token.cancel();
                }
            });
        }

        if let Some(ready_path) = request.ready_file.as_deref()
            && let Err(error) = write_ready_file(
                ready_path,
                json!({
                    "ready": true,
                    "pid": std::process::id(),
                    "mode": "supervisor-request",
                    "supervisor_seq": sequence,
                    "action": action_name,
                }),
            )
        {
            finished.store(true, Ordering::SeqCst);
            *active
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;
            let _ = write_supervisor_line(
                &mut stream,
                &json!({
                    "ok": false,
                    "code": error.code(),
                    "error": error.to_string(),
                }),
            );
            continue;
        }
        append_event_log(
            &options.event_log,
            &json!({
                "event": "started",
                "seq": sequence,
                "action": action_name,
                "ready_file": request.ready_file,
            }),
        );

        let result = input.execute(request.action, &current, &active_action.token);
        finished.store(true, Ordering::SeqCst);
        let elapsed_ms = request_started.elapsed().as_secs_f64() * 1000.0;
        let cancel_latency_ms = active_action
            .cancel_time
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .map(|instant| instant.elapsed().as_secs_f64() * 1000.0);
        let last_event_unix_ns = input.last_event_unix_ns();
        let released = input.last_released().to_vec();
        let stop_value = {
            let stop = active_action
                .observed_stop
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .clone();
            if stop.is_present() { Some(stop) } else { None }
        };
        let disconnected = worker_disconnected.load(Ordering::SeqCst);
        *active
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = None;

        let report = match result {
            Ok(receipt) => {
                let mut report = report_ok(
                    action_name,
                    &options.layout,
                    &receipt,
                    elapsed_ms,
                    cancel_latency_ms,
                    last_event_unix_ns,
                    stop_value.as_ref(),
                );
                if let Some(object) = report.as_object_mut() {
                    object.insert("supervisor_seq".to_owned(), Value::from(sequence));
                    object.insert("worker_disconnected".to_owned(), Value::Bool(disconnected));
                }
                report
            }
            Err(error) => failure_json(
                &RunFailure {
                    error: Box::new(error),
                    elapsed_ms,
                    cancel_latency_ms,
                    last_event_unix_ns,
                    released,
                    stop: stop_value.map(Box::new),
                },
                Some(json!({
                    "supervisor_seq": sequence,
                    "worker_disconnected": disconnected,
                })),
            ),
        };
        let _ = write_supervisor_line(&mut stream, &report);
        let mut finished_event = report.clone();
        if let Some(object) = finished_event.as_object_mut() {
            object.insert("event".to_owned(), Value::String("finished".to_owned()));
            object.insert("seq".to_owned(), Value::from(sequence));
            object
                .entry("worker_disconnected".to_owned())
                .or_insert(Value::Bool(disconnected));
        }
        append_event_log(&options.event_log, &finished_event);
        drop(stream);
    }
}

fn write_supervisor_line(stream: &mut UnixStream, value: &Value) -> std::io::Result<()> {
    let mut bytes = serde_json::to_vec(value).map_err(std::io::Error::other)?;
    bytes.push(b'\n');
    stream.write_all(&bytes)?;
    stream.flush()
}

fn run(options: Options) -> Result<Value, RunFailure> {
    if options.supervise.is_some() {
        run_supervisor(options)
    } else if options.supervisor_socket.is_some() {
        run_worker(options)
    } else {
        run_direct(options)
    }
}

fn main() -> ExitCode {
    let options = match parse_options() {
        Ok(options) => options,
        Err(message) => return usage(message),
    };
    match run(options) {
        Ok(report) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&report).expect("report is valid JSON")
            );
            if report.get("ok").and_then(Value::as_bool) == Some(false) {
                ExitCode::from(1)
            } else {
                ExitCode::SUCCESS
            }
        }
        Err(failure) => {
            println!("{}", failure_json(&failure, None));
            ExitCode::from(1)
        }
    }
}
