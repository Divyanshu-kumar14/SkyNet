//! Native input diagnostic and integration binary.
//!
//! Reads an observation JSON document (for example the output of
//! `skynet-capture`), revalidates it against live compositor context, then
//! executes one native input action through `zwlr_virtual_pointer_v1` and
//! `zwp_virtual_keyboard_v1`.
//!
//! Exit codes: 0 success, 1 typed input failure, 2 usage error.

use std::process::ExitCode;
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
            "-h" | "--help" => {
                return Err(
                    "usage: skynet-input (--observation-json JSON | --observation-file PATH) \
                     --action move|click|scroll|drag|type|key [action fields] \
                     [--layout us|ru] [--cancel-after-ms N]"
                        .to_owned(),
                );
            }
            other => return Err(format!("unknown argument {other:?}")),
        }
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

fn parse_observation(options: &Options) -> Result<Observation, String> {
    let raw = if let Some(json) = &options.observation_json {
        json.clone()
    } else {
        let path = options
            .observation_file
            .as_deref()
            .expect("observation source checked");
        std::fs::read_to_string(path)
            .map_err(|error| format!("cannot read observation file {path}: {error}"))?
    };
    let parsed: ObservationJson =
        serde_json::from_str(&raw).map_err(|error| format!("invalid observation JSON: {error}"))?;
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

fn report_ok(
    action: &str,
    layout: &str,
    receipt: &skynetd::input::InputReceipt,
    elapsed_ms: f64,
    cancel_latency_ms: Option<f64>,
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
    })
}

struct RunFailure {
    error: InputError,
    elapsed_ms: f64,
    cancel_latency_ms: Option<f64>,
}

fn run(options: Options) -> Result<Value, RunFailure> {
    let started = Instant::now();
    let observation = parse_observation(&options).map_err(|message| RunFailure {
        error: InputError::InvalidAction(message),
        elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        cancel_latency_ms: None,
    })?;
    let action = parse_action(&options).map_err(|message| RunFailure {
        error: InputError::InvalidAction(message),
        elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        cancel_latency_ms: None,
    })?;
    let action_name = options.action.clone().unwrap_or_default();
    let early_failure = |error: InputError| RunFailure {
        error,
        elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        cancel_latency_ms: None,
    };
    let context = HyprlandContext::from_env()
        .map_err(|error| early_failure(InputError::Context(error.to_string())))?;
    let state = context
        .query_state()
        .map_err(|error| early_failure(InputError::Context(error.to_string())))?;
    let current = CurrentTarget::from_state(&state, &observation)
        .map_err(|error| early_failure(error.into()))?;
    let keymap = Keymap::named(&options.layout, &options.variant).map_err(&early_failure)?;
    let cancel = CancellationToken::new();
    let cancel_time: Arc<Mutex<Option<Instant>>> = Arc::new(Mutex::new(None));
    let _cancel_thread = options.cancel_after_ms.map(|after_ms| {
        let token = cancel.clone();
        let recorded = cancel_time.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(after_ms));
            *recorded.lock().expect("cancel time lock") = Some(Instant::now());
            token.cancel();
        })
    });
    let mut input = NativeInput::connect_with_keymap(context, keymap).map_err(&early_failure)?;
    let result = input.execute(action, &current, &cancel);
    let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
    let recorded = *cancel_time.lock().expect("cancel time lock");
    let cancel_latency_ms = recorded.map(|instant| instant.elapsed().as_secs_f64() * 1000.0);
    let receipt = result.map_err(|error| RunFailure {
        error,
        elapsed_ms,
        cancel_latency_ms,
    })?;
    Ok(report_ok(
        &action_name,
        &options.layout,
        &receipt,
        elapsed_ms,
        cancel_latency_ms,
    ))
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
            ExitCode::SUCCESS
        }
        Err(failure) => {
            println!(
                "{}",
                json!({
                    "ok": false,
                    "code": failure.error.code(),
                    "error": failure.error.to_string(),
                    "elapsed_ms": failure.elapsed_ms,
                    "cancel_latency_ms": failure.cancel_latency_ms,
                })
            );
            ExitCode::from(1)
        }
    }
}
