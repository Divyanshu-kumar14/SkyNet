//! Native capture diagnostic and benchmark binary.
//!
//! Single capture:
//!   skynet-capture --window 0xabc [--fresh-after N] [--max-width 1280]
//!                  [--deadline-ms 200] [--checksum]
//!   skynet-capture --monitor WAYLAND-1 ...
//!
//! Continuous paced sample run:
//!   skynet-capture --window 0xabc --sample-seconds 60 [--fps 12] [--max-width 1280]
//!
//! Output is one JSON document on stdout. Exit 0 on success, 1 on typed capture
//! failure, 2 on usage errors. No routine image files are written.

use std::collections::HashSet;
use std::process::ExitCode;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use skynet_protocol::{Target, TargetKind};
use skynetd::capture::{
    CaptureBackend, CaptureError, CaptureRequest, Observation, PixelGeometry, SamplingGate,
    WaylandCapture,
};
use skynetd::context::{HyprlandContext, LogicalGeometry, Transform};
use skynetd::frames::{FrameLease, PixelFormat, with_read_only_mapping};

struct Options {
    target: Option<Target>,
    fresh_after: Option<u64>,
    max_width: Option<u32>,
    deadline_ms: Option<u64>,
    sample_seconds: Option<f64>,
    fps: u32,
    checksum: bool,
    fresh_check: bool,
}

fn usage(message: impl Into<String>) -> ExitCode {
    let message = message.into();
    println!(
        "{}",
        json!({"ok": false, "code": "invalid_request", "error": message})
    );
    ExitCode::from(2)
}

fn parse_u64(value: &str, name: &str) -> Result<u64, String> {
    value
        .parse::<u64>()
        .map_err(|_| format!("{name} expects a non-negative integer, got {value:?}"))
}

fn parse_options() -> Result<Options, String> {
    let mut options = Options {
        target: None,
        fresh_after: None,
        max_width: None,
        deadline_ms: None,
        sample_seconds: None,
        fps: 12,
        checksum: false,
        fresh_check: false,
    };
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        let mut value = |name: &str| {
            args.next()
                .ok_or_else(|| format!("{name} requires a value"))
        };
        match arg.as_str() {
            "--window" => {
                let address = value("--window")?;
                if address.is_empty() {
                    return Err("--window requires a non-empty address".to_owned());
                }
                options.target = Some(Target {
                    kind: TargetKind::Window,
                    address: Some(address),
                    connector: None,
                    observation_seq: 0,
                });
            }
            "--monitor" => {
                let connector = value("--monitor")?;
                if connector.is_empty() {
                    return Err("--monitor requires a non-empty connector".to_owned());
                }
                options.target = Some(Target {
                    kind: TargetKind::Monitor,
                    address: None,
                    connector: Some(connector),
                    observation_seq: 0,
                });
            }
            "--fresh-after" => {
                options.fresh_after = Some(parse_u64(&value("--fresh-after")?, "--fresh-after")?);
            }
            "--max-width" => {
                let width = parse_u64(&value("--max-width")?, "--max-width")?;
                options.max_width = Some(
                    u32::try_from(width)
                        .map_err(|_| "--max-width does not fit in u32".to_owned())?,
                );
            }
            "--deadline-ms" => {
                options.deadline_ms = Some(parse_u64(&value("--deadline-ms")?, "--deadline-ms")?);
            }
            "--sample-seconds" => {
                let raw = value("--sample-seconds")?;
                let seconds = raw
                    .parse::<f64>()
                    .map_err(|_| format!("--sample-seconds expects a number, got {raw:?}"))?;
                if !seconds.is_finite() || seconds <= 0.0 {
                    return Err("--sample-seconds must be finite and positive".to_owned());
                }
                options.sample_seconds = Some(seconds);
            }
            "--fps" => {
                let fps = parse_u64(&value("--fps")?, "--fps")?;
                options.fps =
                    u32::try_from(fps).map_err(|_| "--fps does not fit in u32".to_owned())?;
            }
            "--checksum" => options.checksum = true,
            "--fresh-check" => options.fresh_check = true,
            "-h" | "--help" => {
                return Err("usage: skynet-capture (--window ADDRESS | --monitor NAME) \
                     [--fresh-after N] [--fresh-check] [--max-width W] [--deadline-ms MS] \
                     [--sample-seconds S] [--fps N] [--checksum]"
                    .to_owned());
            }
            other => return Err(format!("unknown argument {other:?}")),
        }
    }
    if options.target.is_none() {
        return Err("either --window ADDRESS or --monitor NAME is required".to_owned());
    }
    Ok(options)
}

fn transform_name(transform: Transform) -> &'static str {
    match transform {
        Transform::Normal => "normal",
        Transform::Rotate90 => "rotate90",
        Transform::Rotate180 => "rotate180",
        Transform::Rotate270 => "rotate270",
        Transform::Flipped => "flipped",
        Transform::Flipped90 => "flipped90",
        Transform::Flipped180 => "flipped180",
        Transform::Flipped270 => "flipped270",
    }
}

struct FrameStats {
    bytes: usize,
    nonblank: bool,
    distinct_colors: usize,
    checksum: Option<u64>,
    checksum_time: Duration,
}

fn inspect_frame(lease: &FrameLease, checksum: bool) -> Result<FrameStats, String> {
    let frame = lease.frame();
    if frame.format != PixelFormat::Bgra {
        return Err(format!("unexpected frame format {:?}", frame.format));
    }
    if frame.width == 0 || frame.height == 0 {
        return Err("frame has zero dimensions".to_owned());
    }
    if frame.stride != frame.width * 4 {
        return Err(format!(
            "frame stride {} is not width {} * 4",
            frame.stride, frame.width
        ));
    }
    let expected = usize::try_from(
        u64::from(frame.stride)
            .checked_mul(u64::from(frame.height))
            .ok_or_else(|| "frame size overflows".to_owned())?,
    )
    .map_err(|_| "frame size overflows".to_owned())?;
    with_read_only_mapping(&frame.fd, expected, |bytes| {
        let pixels = expected / 4;
        let step = (pixels / 512).max(1);
        let mut colors = HashSet::new();
        let mut any_nonzero = false;
        for index in (0..pixels).step_by(step) {
            let offset = index * 4;
            let pixel = [
                bytes[offset],
                bytes[offset + 1],
                bytes[offset + 2],
                bytes[offset + 3],
            ];
            any_nonzero |= pixel[0] != 0 || pixel[1] != 0 || pixel[2] != 0;
            if colors.len() < 513 {
                colors.insert(u32::from_le_bytes(pixel));
            }
        }
        let distinct_colors = colors.len();
        let checksum_started = Instant::now();
        let checksum = checksum.then(|| {
            let mut hash = 0xcbf2_9ce4_8422_2325_u64;
            for byte in bytes {
                hash ^= u64::from(*byte);
                hash = hash.wrapping_mul(0x1000_0000_01b3);
            }
            hash
        });
        FrameStats {
            bytes: expected,
            nonblank: any_nonzero && distinct_colors > 1,
            distinct_colors,
            checksum,
            checksum_time: checksum.map_or(Duration::ZERO, |_| checksum_started.elapsed()),
        }
    })
    .map_err(|error| format!("map frame bytes: {error}"))
}

fn observation_json(
    observation: &Observation,
    elapsed_ms: f64,
    deadline_ms: Option<u64>,
    deadline_met: Option<bool>,
    stats: &FrameStats,
) -> Value {
    let LogicalGeometry {
        x,
        y,
        width,
        height,
        scale,
    } = observation.logical_geometry;
    let PixelGeometry {
        width: pixel_width,
        height: pixel_height,
    } = observation.pixel_geometry;
    json!({
        "ok": true,
        "mode": "single",
        "seq": observation.seq,
        "target": observation.target,
        "captured_at": observation.captured_at,
        "logical_geometry": {
            "x": x, "y": y, "width": width, "height": height, "scale": scale
        },
        "pixel_geometry": {
            "width": pixel_width, "height": pixel_height
        },
        "transform": transform_name(observation.transform),
        "cursor_present": observation.cursor_present,
        "overlays_present": observation.overlays_present,
        "elapsed_ms": elapsed_ms,
        "deadline_ms": deadline_ms,
        "deadline_met": deadline_met,
        "frame": {
            "width": pixel_width,
            "height": pixel_height,
            "stride": pixel_width * 4,
            "format": "BGRA",
            "bytes": stats.bytes,
            "nonblank": stats.nonblank,
            "distinct_colors": stats.distinct_colors,
            "checksum": stats.checksum,
        },
    })
}

fn run_single(options: &Options) -> Result<Value, CaptureError> {
    let target = options
        .target
        .clone()
        .ok_or_else(|| CaptureError::InvalidRequest("missing target".to_owned()))?;
    let context = HyprlandContext::from_env()?;
    let mut backend = WaylandCapture::connect(context)?;
    let start = Instant::now();
    let deadline = options
        .deadline_ms
        .map(|millis| start + Duration::from_millis(millis));
    let request = CaptureRequest {
        target,
        fresh_after_seq: options.fresh_after,
        max_width: options.max_width,
        deadline,
    };
    let capture_start = Instant::now();
    let observation = backend.capture(request)?;
    let finished = Instant::now();
    let elapsed_ms = duration_ms(capture_start.elapsed());
    let deadline_met = deadline.map(|deadline| finished <= deadline);
    let lease = backend.take_frame(observation.seq).ok_or_else(|| {
        CaptureError::InvalidBuffer("published frame lease was not available".to_owned())
    })?;
    let stats = inspect_frame(&lease, options.checksum).map_err(CaptureError::InvalidBuffer)?;
    backend.release_frame(lease)?;
    let timings = backend.last_timings();
    let mut payload = observation_json(
        &observation,
        elapsed_ms,
        options.deadline_ms,
        deadline_met,
        &stats,
    );
    payload["stage_ms"] = json!({
        "ipc": duration_ms(timings.ipc),
        "screencopy": duration_ms(timings.screencopy),
        "copy_seal": duration_ms(timings.copy_seal),
        "checksum": duration_ms(stats.checksum_time),
    });
    Ok(payload)
}

fn duration_ms(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1000.0
}

fn percentile(sorted: &[f64], fraction: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let index = ((sorted.len() - 1) as f64 * fraction).round() as usize;
    sorted[index.min(sorted.len() - 1)]
}

fn run_sample(options: &Options) -> Result<Value, CaptureError> {
    let target = options
        .target
        .clone()
        .ok_or_else(|| CaptureError::InvalidRequest("missing target".to_owned()))?;
    let seconds = options.sample_seconds.unwrap_or(1.0);
    let context = HyprlandContext::from_env()?;
    let mut backend = WaylandCapture::connect(context)?;
    let marker = std::env::var_os("SKYNET_SESSION_MARKER").map(std::path::PathBuf::from);
    let mut gate = SamplingGate::with_max_fps(options.fps);
    let interval = Duration::from_secs_f64(1.0 / f64::from(gate.max_fps()));
    let start = Instant::now();
    let end = start + Duration::from_secs_f64(seconds);
    let mut latencies = Vec::new();
    let mut stages = [const { Vec::new() }; 4];
    let mut frames = 0_u64;
    let mut nonblank_frames = 0_u64;
    let mut frame_sizes = std::collections::BTreeSet::new();
    let mut deadline_misses = 0_u64;
    let mut errors = 0_u64;
    let mut error_codes = HashSet::new();
    let mut error_samples = Vec::new();
    let mut last_seq = 0_u64;
    let mut observed_paused = false;

    while Instant::now() < end {
        let now = Instant::now();
        let active = marker.as_ref().is_some_and(|path| path.is_file());
        if !active {
            observed_paused = true;
        }
        let request = CaptureRequest {
            target: target.clone(),
            fresh_after_seq: None,
            max_width: options.max_width,
            deadline: Some(now + interval.max(Duration::from_millis(500))),
        };
        let Some(request) = gate.offer(request, active, now) else {
            let delay = if active {
                gate.time_until_ready(Instant::now())
                    .min(Duration::from_millis(10))
            } else {
                Duration::from_millis(10)
            };
            if !delay.is_zero() {
                std::thread::sleep(delay.min(end.saturating_duration_since(Instant::now())));
            }
            continue;
        };
        let capture_start = Instant::now();
        match backend.capture(request) {
            Ok(observation) => {
                let elapsed = capture_start.elapsed();
                latencies.push(duration_ms(elapsed));
                let timings = backend.last_timings();
                for (series, time) in
                    stages
                        .iter_mut()
                        .zip([timings.ipc, timings.screencopy, timings.copy_seal])
                {
                    series.push(duration_ms(time));
                }
                if observation.seq <= last_seq {
                    errors += 1;
                    error_codes.insert("non_monotonic_seq".to_owned());
                }
                last_seq = observation.seq;
                if capture_start + interval < Instant::now() {
                    deadline_misses += 1;
                }
                if let Some(lease) = backend.take_frame(observation.seq) {
                    frame_sizes.insert((lease.frame().width, lease.frame().height));
                    match inspect_frame(&lease, options.checksum) {
                        Ok(stats) if stats.nonblank => {
                            nonblank_frames += 1;
                            stages[3].push(duration_ms(stats.checksum_time));
                        }
                        Ok(_) => {
                            errors += 1;
                            error_codes.insert("blank_frame".to_owned());
                        }
                        Err(_) => {
                            errors += 1;
                            error_codes.insert("frame_inspect_failed".to_owned());
                        }
                    }
                    if backend.release_frame(lease).is_err() {
                        errors += 1;
                        error_codes.insert("frame_release_failed".to_owned());
                    }
                } else {
                    errors += 1;
                    error_codes.insert("missing_frame_lease".to_owned());
                }
                frames += 1;
            }
            Err(error) => {
                errors += 1;
                error_codes.insert(error.code().to_owned());
                if error_samples.len() < 3 {
                    error_samples.push(format!("{}: {error}", error.code()));
                }
                if matches!(error, CaptureError::WindowClosed { .. }) {
                    break;
                }
            }
        }
    }

    let elapsed_seconds = start.elapsed().as_secs_f64();
    latencies.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let p50 = percentile(&latencies, 0.50);
    let p95 = percentile(&latencies, 0.95);
    let p99 = percentile(&latencies, 0.99);
    let max = latencies.last().copied().unwrap_or(0.0);
    let actual_fps = if elapsed_seconds > 0.0 {
        frames as f64 / elapsed_seconds
    } else {
        0.0
    };
    let ok = errors == 0;
    let mut error_codes: Vec<_> = error_codes.into_iter().collect();
    error_codes.sort();
    let stage_p95: serde_json::Map<_, _> = ["ipc", "screencopy", "copy_seal", "checksum"]
        .into_iter()
        .zip(stages.iter_mut().map(|samples| {
            samples.sort_by(f64::total_cmp);
            json!(percentile(samples, 0.95))
        }))
        .map(|(name, value)| (name.to_owned(), value))
        .collect();
    Ok(json!({
        "ok": ok,
        "mode": "sample",
        "seconds": seconds,
        "elapsed_seconds": elapsed_seconds,
        "fps_cap": gate.max_fps(),
        "actual_fps": actual_fps,
        "frames": frames,
        "unique_seqs": frames,
        "nonblank_frames": nonblank_frames,
        "frame_sizes": frame_sizes,
        "errors": errors,
        "error_codes": error_codes,
        "error_samples": error_samples,
        "paused_without_session": observed_paused,
        "deadline_misses": deadline_misses,
        "p50_ms": p50,
        "p95_ms": p95,
        "p99_ms": p99,
        "max_ms": max,
        "p95_under_20ms": p95 < 20.0,
        "stage_p95_ms": stage_p95,
        "routine_image_files": false,
    }))
}

fn run_fresh_check(options: &Options) -> Result<Value, CaptureError> {
    let target = options
        .target
        .clone()
        .ok_or_else(|| CaptureError::InvalidRequest("missing target".to_owned()))?;
    let context = HyprlandContext::from_env()?;
    let mut backend = WaylandCapture::connect(context)?;
    let first = backend.capture(CaptureRequest {
        target: target.clone(),
        fresh_after_seq: None,
        max_width: options.max_width,
        deadline: None,
    })?;
    let first_lease = backend.take_frame(first.seq).ok_or_else(|| {
        CaptureError::InvalidBuffer("first published frame lease was not available".to_owned())
    })?;
    let first_stats = inspect_frame(&first_lease, true).map_err(CaptureError::InvalidBuffer)?;
    backend.release_frame(first_lease)?;
    // Give the compositor a chance to finish presenting the same unchanged frame.
    std::thread::sleep(Duration::from_millis(20));

    let deadline_ms = options.deadline_ms.unwrap_or(300);
    let start = Instant::now();
    let deadline = start + Duration::from_millis(deadline_ms);
    let second = backend.capture(CaptureRequest {
        target,
        fresh_after_seq: Some(first.seq),
        max_width: options.max_width,
        deadline: Some(deadline),
    })?;
    let finished = Instant::now();
    let elapsed_ms = duration_ms(start.elapsed());
    let second_lease = backend.take_frame(second.seq).ok_or_else(|| {
        CaptureError::InvalidBuffer("fresh published frame lease was not available".to_owned())
    })?;
    let second_stats = inspect_frame(&second_lease, true).map_err(CaptureError::InvalidBuffer)?;
    backend.release_frame(second_lease)?;
    let unchanged_checksum = match (first_stats.checksum, second_stats.checksum) {
        (Some(a), Some(b)) => a == b,
        _ => false,
    };
    Ok(json!({
        "ok": true,
        "mode": "fresh_check",
        "seq": second.seq,
        "previous_seq": first.seq,
        "seq_advanced": second.seq > first.seq,
        "deadline_ms": deadline_ms,
        "elapsed_ms": elapsed_ms,
        "deadline_met": finished <= deadline,
        "unchanged_checksum": unchanged_checksum,
        "cursor_present": second.cursor_present,
        "overlays_present": second.overlays_present,
        "pixel_geometry": {
            "width": second.pixel_geometry.width,
            "height": second.pixel_geometry.height,
        },
        "first_checksum": first_stats.checksum,
        "second_checksum": second_stats.checksum,
        "first_nonblank": first_stats.nonblank,
        "second_nonblank": second_stats.nonblank,
    }))
}

fn main() -> ExitCode {
    let options = match parse_options() {
        Ok(options) => options,
        Err(message) => return usage(message),
    };
    let result = if options.fresh_check {
        run_fresh_check(&options)
    } else if options.sample_seconds.is_some() {
        run_sample(&options)
    } else {
        run_single(&options)
    };
    match result {
        Ok(report) => {
            let ok = report.get("ok").and_then(Value::as_bool).unwrap_or(true);
            println!(
                "{}",
                serde_json::to_string(&report).unwrap_or_else(|_| "{}".to_owned())
            );
            if ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        Err(error) => {
            println!(
                "{}",
                json!({"ok": false, "code": error.code(), "error": error.to_string()})
            );
            ExitCode::from(1)
        }
    }
}
