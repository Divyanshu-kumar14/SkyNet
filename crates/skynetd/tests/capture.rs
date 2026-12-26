//! Capture and compositor-context behavior tests.
//!
//! These fast tests cover buffer normalization, bounded freshness policy,
//! Hyprland context parsing, event parsing and target invalidation. Native
//! capture checks run through `scripts/test-session -- ./scripts/test-capture`.

use std::io::Write;
use std::os::unix::net::UnixStream;
use std::time::{Duration, Instant};

use rustix::fs::{MemfdFlags, fcntl_get_seals, ftruncate, memfd_create};
use rustix::io::pwrite;
use std::os::fd::AsFd;

use skynet_protocol::{Target, TargetKind};
use skynetd::capture::{
    CaptureError, CaptureRequest, MAX_FRESH_WAIT, SamplingGate, ShmFormat, downscale_bgra,
    fit_dimensions, normalize_bgra, plan_fresh_capture, window_handle,
};
use skynetd::context::{
    CompositorState, ContextError, EventStream, HyprlandContext, HyprlandEvent, Transform,
};
use skynetd::frames::{FrameError, FrameRegistry, MANDATORY_SEALS};

const CLIENTS_JSON: &str = r#"[
  {
    "address": "0x0a1b2c3d",
    "mapped": true,
    "hidden": false,
    "at": [10, 20],
    "size": [400, 300],
    "workspace": {"id": 2, "name": "2"},
    "floating": false,
    "monitor": 0,
    "class": "dev.skynet.fixture",
    "title": "SkyNet Fixture — basic",
    "fullscreen": 0,
    "focusHistoryID": 0
  },
  {
    "address": "0x0hidden0",
    "mapped": true,
    "hidden": true,
    "at": [0, 0],
    "size": [100, 100],
    "workspace": {"id": 1, "name": "1"},
    "floating": true,
    "monitor": 0,
    "class": "hidden.app",
    "title": "Hidden",
    "fullscreen": 0,
    "focusHistoryID": 1
  }
]"#;

const MONITORS_JSON: &str = r#"[
  {
    "id": 0,
    "name": "WAYLAND-1",
    "width": 1841,
    "height": 1038,
    "x": 0,
    "y": 0,
    "scale": 2.0,
    "transform": 0,
    "focused": true,
    "disabled": false,
    "activeWorkspace": {"id": 2, "name": "2"}
  }
]"#;

const LAYERS_JSON: &str = r#"{
  "WAYLAND-1": {
    "levels": {
      "0": [],
      "1": [
        {
          "address": "0xoverlay",
          "x": 100,
          "y": 50,
          "w": 200,
          "h": 100,
          "alpha": 1,
          "namespace": "skynet-test-overlay",
          "pid": 123
        }
      ]
    }
  }
}"#;

fn window_target(address: &str) -> Target {
    Target {
        kind: TargetKind::Window,
        address: Some(address.to_owned()),
        connector: None,
        observation_seq: 9,
    }
}

fn monitor_target(connector: &str) -> Target {
    Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some(connector.to_owned()),
        observation_seq: 4,
    }
}

fn state() -> CompositorState {
    CompositorState::from_hyprctl(CLIENTS_JSON, MONITORS_JSON, Some(LAYERS_JSON))
        .expect("fixture context parses")
}

#[test]
fn capture_fit_dimensions_downscales_wide_frames_to_max_width() {
    assert_eq!(
        fit_dimensions(1920, 1080, Some(1280)).expect("fit"),
        (1280, 720)
    );
    assert_eq!(
        fit_dimensions(1024, 768, Some(1280)).expect("no upscale"),
        (1024, 768)
    );
    assert_eq!(fit_dimensions(800, 600, None).expect("native"), (800, 600));
    assert_eq!(
        fit_dimensions(4000, 1, Some(1280)).expect("clamped height"),
        (1280, 1)
    );
    assert!(fit_dimensions(0, 100, Some(1280)).is_err());
    assert!(fit_dimensions(100, 0, Some(1280)).is_err());
    assert!(fit_dimensions(100, 100, Some(0)).is_err());
}

#[test]
fn capture_normalize_bgra_honors_stride_y_invert_and_format() {
    let src = vec![
        1, 2, 3, 4, 5, 6, 7, 8, 9, 9, 9, 9, // row 0 with 4 padding bytes
        11, 12, 13, 14, 15, 16, 17, 18, 19, 19, 19, 19, // row 1
    ];
    let upright = normalize_bgra(&src, 2, 2, 12, ShmFormat::Argb8888, false).expect("normalize");
    assert_eq!(
        upright,
        vec![1, 2, 3, 4, 5, 6, 7, 8, 11, 12, 13, 14, 15, 16, 17, 18],
        "padding must be dropped and row order kept"
    );

    let flipped = normalize_bgra(&src, 2, 2, 12, ShmFormat::Argb8888, true).expect("normalize");
    assert_eq!(
        flipped,
        vec![11, 12, 13, 14, 15, 16, 17, 18, 1, 2, 3, 4, 5, 6, 7, 8],
        "y_invert must flip rows"
    );

    let xrgb = normalize_bgra(&src, 2, 2, 12, ShmFormat::Xrgb8888, false).expect("normalize");
    assert_eq!(
        xrgb,
        vec![1, 2, 3, 255, 5, 6, 7, 255, 11, 12, 13, 255, 15, 16, 17, 255],
        "XRGB alpha bytes must be normalized to opaque"
    );

    let bad_stride = normalize_bgra(&src, 2, 2, 4, ShmFormat::Argb8888, false);
    assert!(
        matches!(bad_stride, Err(CaptureError::InvalidBuffer(_))),
        "a stride smaller than width*4 must be rejected: {bad_stride:?}"
    );
    let short = normalize_bgra(&src[..20], 2, 2, 12, ShmFormat::Argb8888, false);
    assert!(
        matches!(short, Err(CaptureError::InvalidBuffer(_))),
        "truncated shm buffers must be rejected: {short:?}"
    );
}

#[test]
fn capture_downscale_bgra_preserves_solid_color_and_size() {
    let solid = [10, 20, 30, 255].repeat(16);
    let scaled = downscale_bgra(&solid, 4, 4, 2, 2).expect("downscale");
    assert_eq!(scaled.len(), 2 * 2 * 4);
    for pixel in scaled.as_chunks::<4>().0 {
        assert_eq!(pixel, &[10, 20, 30, 255]);
    }
    assert!(downscale_bgra(&solid, 4, 4, 0, 2).is_err());
    assert!(downscale_bgra(&solid[..8], 4, 4, 2, 2).is_err());
}

#[test]
fn capture_parses_activewindow_context() {
    let active = r#"{
      "address": "0x0a1b2c3d",
      "class": "dev.skynet.fixture",
      "title": "SkyNet Fixture — basic",
      "workspace": {"id": 2, "name": "2"}
    }"#;
    let state = CompositorState::from_hyprctl_with_active(
        CLIENTS_JSON,
        MONITORS_JSON,
        Some(LAYERS_JSON),
        Some(active),
    )
    .expect("active window parses");
    let window = state.active_window.expect("active window present");
    assert_eq!(window.address, "0x0a1b2c3d");
    assert_eq!(window.class, "dev.skynet.fixture");
    assert_eq!(window.workspace_id, 2);
    assert_eq!(window.workspace_name, "2");

    let none = CompositorState::from_hyprctl_with_active(
        CLIENTS_JSON,
        MONITORS_JSON,
        Some(LAYERS_JSON),
        Some("{}"),
    )
    .expect("empty active window parses");
    assert!(none.active_window.is_none());
}

#[test]
fn capture_parses_hyprctl_clients_monitors_and_layers() {
    let state = state();
    assert_eq!(state.clients.len(), 2);
    let client = state.client("0x0a1b2c3d").expect("client");
    assert_eq!(client.class, "dev.skynet.fixture");
    assert_eq!(client.title, "SkyNet Fixture — basic");
    assert_eq!(
        (client.x, client.y, client.width, client.height),
        (10, 20, 400, 300)
    );
    assert_eq!(client.workspace_id, 2);
    assert_eq!(client.monitor, 0);

    let monitor = state.monitor("WAYLAND-1").expect("monitor");
    assert_eq!((monitor.width, monitor.height), (1841, 1038));
    assert_eq!(monitor.scale, 2.0);
    assert_eq!(monitor.transform, Transform::Normal);
    let logical = monitor.logical_geometry();
    assert_eq!(logical.width, 920.5);
    assert_eq!(logical.height, 519.0);

    assert_eq!(state.layers.len(), 1);
    assert_eq!(state.layers[0].namespace, "skynet-test-overlay");

    let resolved = state
        .resolve_target(&window_target("0x0a1b2c3d"))
        .expect("window resolves");
    assert_eq!(resolved.monitor, "WAYLAND-1");
    assert_eq!((resolved.logical.x, resolved.logical.y), (10.0, 20.0));
    assert_eq!(
        (resolved.logical.width, resolved.logical.height),
        (400.0, 300.0)
    );
    assert_eq!(resolved.logical.scale, 2.0);
    assert_eq!(resolved.transform, Transform::Normal);
    assert!(
        resolved.overlays_present,
        "the layer surface intersects the window rectangle"
    );
    assert_eq!(resolved.target.observation_seq, 9);

    let resolved_monitor = state
        .resolve_target(&monitor_target("WAYLAND-1"))
        .expect("monitor resolves");
    assert_eq!(resolved_monitor.monitor, "WAYLAND-1");
    assert_eq!(resolved_monitor.logical.width, 920.5);
    assert_eq!(resolved_monitor.logical.scale, 2.0);
    assert!(resolved_monitor.overlays_present);

    let closed = state.resolve_target(&window_target("0xdeadbeef"));
    assert!(
        matches!(closed, Err(ContextError::UnknownWindow { ref address }) if address == "0xdeadbeef"),
        "unknown window must be typed: {closed:?}"
    );
    assert_eq!(
        CaptureError::from(closed.expect_err("closed")).code(),
        "window_closed"
    );

    let hidden = state.resolve_target(&window_target("0x0hidden0"));
    assert!(
        matches!(hidden, Err(ContextError::StaleTarget(_))),
        "hidden windows must be stale: {hidden:?}"
    );

    let unknown_monitor = state.resolve_target(&monitor_target("DP-9"));
    assert!(
        matches!(unknown_monitor, Err(ContextError::UnknownMonitor { ref name }) if name == "DP-9"),
        "unknown monitor must be typed: {unknown_monitor:?}"
    );
}

#[test]
fn capture_transform_mapping_covers_all_wl_output_transforms() {
    let values = [
        Transform::Normal,
        Transform::Rotate90,
        Transform::Rotate180,
        Transform::Rotate270,
        Transform::Flipped,
        Transform::Flipped90,
        Transform::Flipped180,
        Transform::Flipped270,
    ];
    for (index, transform) in values.iter().enumerate() {
        assert_eq!(Transform::from_hyprland(index as u32), Some(*transform));
        assert_eq!(transform.as_hyprland(), index as u32);
    }
    assert_eq!(Transform::from_hyprland(8), None);
}

#[test]
fn capture_hyprland_event_parser_handles_titles_with_commas() {
    assert_eq!(
        HyprlandEvent::parse("activewindowv2>>0xabc"),
        Some(HyprlandEvent::ActiveWindowV2 {
            address: "0xabc".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("windowtitlev2>>0xabc,Hello, world, again"),
        Some(HyprlandEvent::WindowTitleV2 {
            address: "0xabc".to_owned(),
            title: "Hello, world, again".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("openwindow>>0xabc,2,firefox,Title, with comma"),
        Some(HyprlandEvent::OpenWindow {
            address: "0xabc".to_owned(),
            workspace: "2".to_owned(),
            class: "firefox".to_owned(),
            title: "Title, with comma".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("closewindow>>0xabc\r"),
        Some(HyprlandEvent::CloseWindow {
            address: "0xabc".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("movewindowv2>>0xabc,2,2"),
        Some(HyprlandEvent::MoveWindowV2 {
            address: "0xabc".to_owned(),
            workspace_id: "2".to_owned(),
            workspace_name: "2".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("workspacev2>>3,3"),
        Some(HyprlandEvent::WorkspaceV2 {
            id: 3,
            name: "3".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("changefloatingmode>>0xabc,1"),
        Some(HyprlandEvent::ChangeFloatingMode {
            address: "0xabc".to_owned(),
            floating: true
        })
    );
    assert_eq!(
        HyprlandEvent::parse("monitorremoved>>DP-1"),
        Some(HyprlandEvent::MonitorRemoved {
            name: "DP-1".to_owned()
        })
    );
    assert_eq!(
        HyprlandEvent::parse("configreloaded>>"),
        Some(HyprlandEvent::ConfigReloaded)
    );
    assert_eq!(
        HyprlandEvent::parse("screencast>>1,0,owner"),
        Some(HyprlandEvent::Other {
            name: "screencast".to_owned(),
            data: "1,0,owner".to_owned()
        })
    );
    assert_eq!(HyprlandEvent::parse(""), None);
    assert_eq!(HyprlandEvent::parse("no-separator"), None);
}

#[test]
fn capture_event_stream_buffers_partial_lines() {
    let (mut writer, reader) = UnixStream::pair().expect("socketpair");
    let mut stream = EventStream::from_stream(reader).expect("wrap stream");
    writer
        .write_all(b"closewindow>>0xabc\nmovewindowv2>>")
        .expect("write first chunk");
    let events = stream.read_available().expect("read first chunk");
    assert_eq!(
        events,
        vec![HyprlandEvent::CloseWindow {
            address: "0xabc".to_owned()
        }]
    );
    writer
        .write_all(b"0xabc,2,2\n")
        .expect("write second chunk");
    let events = stream.read_available().expect("read second chunk");
    assert_eq!(
        events,
        vec![HyprlandEvent::MoveWindowV2 {
            address: "0xabc".to_owned(),
            workspace_id: "2".to_owned(),
            workspace_name: "2".to_owned()
        }]
    );
    let empty = stream.read_available().expect("no more data");
    assert!(empty.is_empty());
}

#[test]
fn capture_target_invalidation_rejects_stale_after_compositor_events() {
    let state = state();
    let resolved = state
        .resolve_target(&window_target("0x0a1b2c3d"))
        .expect("window resolves");
    let mut tracker = resolved.tracker();
    assert!(tracker.is_valid());
    assert!(
        !tracker.observe(&HyprlandEvent::ActiveWindowV2 {
            address: "0xother".to_owned()
        }),
        "focus change does not close an explicitly addressed window"
    );
    assert!(tracker.observe(&HyprlandEvent::CloseWindow {
        address: "0x0a1b2c3d".to_owned()
    }));
    assert!(!tracker.is_valid());
    assert_eq!(tracker.reason(), Some("window closed"));
    assert!(!tracker.observe(&HyprlandEvent::CloseWindow {
        address: "0x0a1b2c3d".to_owned()
    }));

    // Hyprland .socket2.sock emits bare hex addresses without "0x" prefix.
    for bare_or_prefixed in ["0a1b2c3d", "0A1B2C3D", "0X0A1B2C3D"] {
        let mut tracker = resolved.tracker();
        assert!(
            tracker.observe(&HyprlandEvent::CloseWindow {
                address: bare_or_prefixed.to_owned(),
            }),
            "closewindow with {bare_or_prefixed} must invalidate 0x0a1b2c3d target"
        );
        assert!(!tracker.is_valid());
    }
    let mut tracker = resolved.tracker();
    assert!(!tracker.observe(&HyprlandEvent::CloseWindow {
        address: "0a1b2c3e".to_owned(),
    }));
    assert!(tracker.is_valid());

    for event in [
        HyprlandEvent::MoveWindowV2 {
            address: "0x0a1b2c3d".to_owned(),
            workspace_id: "3".to_owned(),
            workspace_name: "3".to_owned(),
        },
        HyprlandEvent::WindowTitleV2 {
            address: "0x0a1b2c3d".to_owned(),
            title: "changed".to_owned(),
        },
        HyprlandEvent::ChangeFloatingMode {
            address: "0x0a1b2c3d".to_owned(),
            floating: true,
        },
        HyprlandEvent::Fullscreen {
            state: "1".to_owned(),
        },
        HyprlandEvent::OpenLayer {
            address: "0xlayer".to_owned(),
        },
        HyprlandEvent::ConfigReloaded,
    ] {
        let mut tracker = resolved.tracker();
        assert!(
            tracker.observe(&event),
            "event {event:?} must invalidate the window target"
        );
        assert!(!tracker.is_valid());
    }

    let resolved_monitor = state
        .resolve_target(&monitor_target("WAYLAND-1"))
        .expect("monitor resolves");
    let mut tracker = resolved_monitor.tracker();
    assert!(tracker.observe(&HyprlandEvent::MonitorRemoved {
        name: "WAYLAND-1".to_owned()
    }));
    assert!(!tracker.is_valid());
    let mut tracker = resolved_monitor.tracker();
    assert!(!tracker.observe(&HyprlandEvent::WorkspaceV2 {
        id: 2,
        name: "2".to_owned()
    }));
    assert!(tracker.is_valid());
}

#[test]
fn capture_freshness_deadline_bounds_damage_wait() {
    let now = Instant::now();
    let deadline = now + Duration::from_millis(300);
    let plan = plan_fresh_capture(now, Some(5), 5, Some(deadline)).expect("plan");
    assert_eq!(
        plan.wait_for_damage,
        Some(Duration::from_millis(300 - 60)),
        "wait must reserve the fallback margin inside the deadline"
    );
    assert!(plan.fallback_to_immediate);

    let long_deadline = now + Duration::from_secs(10);
    let plan = plan_fresh_capture(now, Some(5), 5, Some(long_deadline)).expect("plan");
    assert_eq!(
        plan.wait_for_damage,
        Some(MAX_FRESH_WAIT),
        "fresh wait must be capped"
    );
    assert!(plan.fallback_to_immediate);

    let plan = plan_fresh_capture(now, Some(5), 5, None).expect("plan");
    assert_eq!(
        plan.wait_for_damage, None,
        "no deadline means never block for damage"
    );
    assert!(!plan.fallback_to_immediate);

    let plan = plan_fresh_capture(now, None, 5, Some(deadline)).expect("plan");
    assert_eq!(plan.wait_for_damage, None);
    assert!(!plan.fallback_to_immediate);

    let plan = plan_fresh_capture(now, Some(4), 5, Some(deadline)).expect("plan");
    assert_eq!(
        plan.wait_for_damage, None,
        "a frame newer than the requested sequence already exists"
    );

    let plan =
        plan_fresh_capture(now, Some(5), 5, Some(now + Duration::from_millis(10))).expect("plan");
    assert_eq!(
        plan.wait_for_damage, None,
        "a deadline inside the fallback reserve must go straight to immediate capture"
    );
    assert!(!plan.fallback_to_immediate);

    let plan =
        plan_fresh_capture(now, Some(5), 5, Some(now + Duration::from_millis(60))).expect("plan");
    assert_eq!(
        plan.wait_for_damage, None,
        "exactly the reserve leaves no damage wait budget"
    );

    let invalid = plan_fresh_capture(now, Some(6), 5, Some(deadline));
    assert!(
        matches!(
            invalid,
            Err(CaptureError::InvalidFreshness {
                requested: 6,
                latest: 5
            })
        ),
        "requests for future sequences must fail: {invalid:?}"
    );
}

#[test]
fn capture_error_codes_are_typed() {
    assert_eq!(
        CaptureError::WindowClosed {
            address: "0xabc".to_owned()
        }
        .code(),
        "window_closed"
    );
    assert_eq!(
        CaptureError::Timeout {
            operation: "capture"
        }
        .code(),
        "timeout"
    );
    assert_eq!(
        CaptureError::from(ContextError::UnknownWindow {
            address: "0xabc".to_owned()
        })
        .code(),
        "window_closed"
    );
    assert_eq!(
        CaptureError::from(ContextError::UnknownMonitor {
            name: "DP-1".to_owned()
        })
        .code(),
        "unknown_monitor"
    );
    assert_eq!(
        CaptureError::from(ContextError::StaleTarget("hidden".to_owned())).code(),
        "target_stale"
    );
    assert_eq!(
        CaptureError::from(ContextError::DisabledMonitor {
            name: "DP-1".to_owned()
        })
        .code(),
        "target_stale"
    );
    let request = CaptureRequest {
        target: window_target("0xabc"),
        fresh_after_seq: None,
        max_width: Some(1280),
        deadline: None,
    };
    assert_eq!(request.max_width, Some(1280));
}

#[test]
fn capture_window_handle_uses_low_32_bits() {
    assert_eq!(
        window_handle("0x55d9bdc395e0").expect("handle"),
        0xbdc3_95e0
    );
    assert_eq!(window_handle("d161e7b0").expect("handle"), 3_512_854_448);
    assert!(matches!(
        window_handle("not-hex"),
        Err(CaptureError::InvalidRequest(_))
    ));
}

#[test]
fn capture_sampling_gate_caps_fps_keeps_one_latest_request_and_pauses() {
    let mut gate = SamplingGate::new();
    assert_eq!(gate.max_fps(), 12);
    assert_eq!(SamplingGate::with_max_fps(60).max_fps(), 12);
    let t0 = Instant::now();
    let request = |address: &str| CaptureRequest {
        target: window_target(address),
        fresh_after_seq: None,
        max_width: None,
        deadline: None,
    };
    let first = gate
        .offer(request("0xa"), true, t0)
        .expect("first frame allowed");
    assert_eq!(first.target.address.as_deref(), Some("0xa"));
    assert!(
        gate.offer(request("0xb"), true, t0 + Duration::from_millis(10))
            .is_none(),
        "second frame inside one interval must be paced"
    );
    assert_eq!(gate.pending_count(), 1);
    assert!(
        gate.offer(request("0xc"), true, t0 + Duration::from_millis(20))
            .is_none(),
        "still paced"
    );
    assert_eq!(gate.pending_count(), 1);
    assert!(
        gate.try_take(t0 + Duration::from_millis(80)).is_none(),
        "12 fps interval is 83.33 ms"
    );
    let latest = gate
        .try_take(t0 + Duration::from_millis(90))
        .expect("pending request becomes due");
    assert_eq!(
        latest.target.address.as_deref(),
        Some("0xc"),
        "newer request must replace the pending one"
    );
    let accepted = gate
        .offer(request("0xd"), true, t0 + Duration::from_millis(200))
        .expect("interval elapsed");
    assert_eq!(accepted.target.address.as_deref(), Some("0xd"));
    assert!(
        gate.offer(request("0xe"), false, t0 + Duration::from_millis(210))
            .is_none(),
        "inactive session pauses capture"
    );
    assert_eq!(gate.pending_count(), 0);
    assert!(
        gate.offer(request("0xf"), true, t0 + Duration::from_millis(211))
            .is_some(),
        "pausing resets the pacing clock for a new session"
    );
    assert_eq!(
        gate.time_until_ready(t0 + Duration::from_millis(211)),
        Duration::from_secs_f64(1.0 / 12.0)
    );
}

#[test]
fn capture_frame_publication_from_shm_fd_seals_and_checks_length() {
    let pixels: Vec<u8> = (0..16).map(|value| value as u8).collect();
    let sealable = || {
        let fd = memfd_create(
            "skynet-capture-test",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )
        .expect("memfd");
        ftruncate(&fd, pixels.len() as u64).expect("truncate");
        pwrite(&fd, &pixels, 0).expect("write pixels");
        fd
    };
    let mut registry = FrameRegistry::new();
    let source = sealable();
    let lease = registry
        .publish_from_fd(
            source.as_fd(),
            &pixels,
            window_target("0xabc"),
            2,
            2,
            8,
            42.0,
        )
        .expect("publish from fd");
    assert_eq!(lease.seq(), 1);
    let frame = lease.frame();
    assert_eq!((frame.width, frame.height, frame.stride), (2, 2, 8));
    assert_eq!(fcntl_get_seals(&frame.fd).expect("seals"), MANDATORY_SEALS);

    let adopt = sealable();
    let adopted = registry
        .publish_owned_fd(
            adopt,
            pixels.len(),
            monitor_target("WAYLAND-1"),
            2,
            2,
            8,
            43.0,
        )
        .expect("publish owned fd");
    assert_eq!(adopted.seq(), 2);
    let seals = fcntl_get_seals(&adopted.frame().fd).expect("seals");
    assert!(seals.contains(MANDATORY_SEALS));

    let short = registry.publish_owned_fd(sealable(), 8, window_target("0xabc"), 2, 2, 8, 44.0);
    assert!(
        matches!(short, Err(FrameError::InvalidFrame(_))),
        "byte_len must match stride * height: {short:?}"
    );
}

#[test]
fn capture_context_reports_missing_environment_and_socket_paths() {
    let context = HyprlandContext::new("/run/user/1001", "sig123");
    assert_eq!(
        context.command_socket_path().to_str(),
        Some("/run/user/1001/hypr/sig123/.socket.sock")
    );
    assert_eq!(
        context.event_socket_path().to_str(),
        Some("/run/user/1001/hypr/sig123/.socket2.sock")
    );
}

#[test]
#[ignore = "run inside scripts/test-session with disposable Hyprland"]
fn live_capture_reuses_connection_across_output_hotplug() {
    use skynetd::capture::{CaptureBackend, WaylandCapture};
    use std::process::Command;

    let status = Command::new("python3")
        .arg(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../scripts/session-preflight.py"
        ))
        .status()
        .expect("run isolated session preflight");
    assert!(status.success());
    let context = HyprlandContext::from_env().expect("isolated Hyprland context");
    let mut capture = WaylandCapture::connect(context.clone()).expect("connect before hotplug");
    let original = context.query_state().expect("initial monitors").monitors;
    let hyprctl = |args: &[&str]| {
        let output = Command::new("hyprctl")
            .args(args)
            .output()
            .expect("run hyprctl");
        assert!(output.status.success());
        assert_eq!(String::from_utf8_lossy(&output.stdout).trim(), "ok");
    };
    let capture_monitor = |capture: &mut WaylandCapture, name: &str| {
        capture.capture(CaptureRequest {
            target: Target {
                kind: TargetKind::Monitor,
                address: None,
                connector: Some(name.to_owned()),
                observation_seq: 0,
            },
            fresh_after_seq: None,
            max_width: Some(640),
            deadline: Some(Instant::now() + Duration::from_secs(2)),
        })
    };
    hyprctl(&["output", "create", "headless"]);
    let deadline = Instant::now() + Duration::from_secs(3);
    let added = loop {
        let state = context.query_state().expect("monitors after hotplug");
        if let Some(monitor) = state.monitors.into_iter().find(|monitor| {
            !monitor.disabled && !original.iter().any(|before| before.name == monitor.name)
        }) {
            break monitor;
        }
        assert!(Instant::now() < deadline, "headless output was not added");
        std::thread::sleep(Duration::from_millis(20));
    };
    let frame = capture_monitor(&mut capture, &added.name).expect("capture hotplugged output");
    assert_eq!(frame.logical_geometry, added.logical_geometry());
    assert_eq!(frame.pixel_geometry.width, 640);
    hyprctl(&["output", "remove", &added.name]);
    let deadline = Instant::now() + Duration::from_secs(3);
    while context
        .query_state()
        .expect("monitors after unplug")
        .monitor(&added.name)
        .is_some()
    {
        assert!(Instant::now() < deadline, "headless output was not removed");
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(matches!(
        capture_monitor(&mut capture, &added.name),
        Err(CaptureError::UnknownMonitor(_))
    ));
    let remaining = original
        .iter()
        .find(|monitor| !monitor.disabled)
        .expect("original output");
    capture_monitor(&mut capture, &remaining.name).expect("capture surviving output");
}
