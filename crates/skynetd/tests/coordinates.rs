//! Coordinate-mapping contract tests for native pointer injection.
//!
//! Every action target carries the observation sequence and geometry it was
//! derived from. Mapping revalidates that identity and the live logical
//! geometry immediately before injection so stale or moved targets are never
//! retargeted to a different window or monitor.

use skynet_protocol::{Target, TargetKind};
use skynetd::capture::Observation;
use skynetd::context::{CompositorState, LogicalGeometry, PixelGeometry, Transform};
use skynetd::coordinates::{CompositorPoint, CurrentTarget, LayoutBounds, map_normalized};

const EPSILON: f64 = 1e-6;

fn window_target(address: &str, seq: u64) -> Target {
    Target {
        kind: TargetKind::Window,
        address: Some(address.to_owned()),
        connector: None,
        observation_seq: seq,
    }
}

fn monitor_target(connector: &str, seq: u64) -> Target {
    Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some(connector.to_owned()),
        observation_seq: seq,
    }
}

fn observation(
    target: Target,
    seq: u64,
    logical: LogicalGeometry,
    pixel: PixelGeometry,
    transform: Transform,
) -> Observation {
    let mut target = target;
    target.observation_seq = seq;
    Observation {
        active_window: None,
        seq,
        target,
        captured_at: 1_766_000_000.0,
        logical_geometry: logical,
        pixel_geometry: pixel,
        transform,
        cursor_present: false,
        overlays_present: false,
    }
}

fn current(
    obs: &Observation,
    logical: LogicalGeometry,
    transform: Transform,
    monitor: &str,
    layout: LayoutBounds,
) -> CurrentTarget {
    CurrentTarget::new(obs.clone(), logical, transform, monitor.to_owned(), layout)
}

fn assert_point(actual: CompositorPoint, x: f64, y: f64) {
    assert!(
        (actual.x - x).abs() <= EPSILON && (actual.y - y).abs() <= EPSILON,
        "expected ({x}, {y}), got ({}, {})",
        actual.x,
        actual.y
    );
}

fn monitor_json(
    name: &str,
    x: i32,
    y: i32,
    width: u32,
    height: u32,
    scale: f64,
    transform: u32,
) -> String {
    format!(
        r#"{{
            "id": 0,
            "name": "{name}",
            "width": {width},
            "height": {height},
            "x": {x},
            "y": {y},
            "scale": {scale},
            "transform": {transform},
            "focused": true,
            "disabled": false,
            "activeWorkspace": {{"id": 1, "name": "1"}}
        }}"#
    )
}

#[test]
fn window_corners_and_center_map_to_logical_rectangle() {
    let target = window_target("0xabc", 12);
    let logical = LogicalGeometry::new(100.0, 50.0, 400.0, 300.0, 1.25);
    let obs = observation(
        target,
        12,
        logical,
        PixelGeometry {
            width: 500,
            height: 375,
        },
        Transform::Normal,
    );
    let live = current(
        &obs,
        logical,
        Transform::Normal,
        "HEADLESS-1",
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    );

    assert_point(
        map_normalized(&obs, 0.0, 0.0, &live).expect("top-left maps"),
        100.0,
        50.0,
    );
    assert_point(
        map_normalized(&obs, 1.0, 0.0, &live).expect("top-right maps"),
        500.0,
        50.0,
    );
    assert_point(
        map_normalized(&obs, 0.0, 1.0, &live).expect("bottom-left maps"),
        100.0,
        350.0,
    );
    assert_point(
        map_normalized(&obs, 1.0, 1.0, &live).expect("bottom-right maps"),
        500.0,
        350.0,
    );
    assert_point(
        map_normalized(&obs, 0.5, 0.5, &live).expect("center maps"),
        300.0,
        200.0,
    );
    assert_point(
        map_normalized(&obs, 0.25, 0.75, &live).expect("off-center maps"),
        200.0,
        275.0,
    );
}

#[test]
fn monitor_target_handles_negative_origin_rotation_and_fractional_scale() {
    // 1600x900 mode rotated 90 degrees at scale 1.25 is 720x1280 logical,
    // placed to the left of the primary output at a negative layout origin.
    let target = monitor_target("HEADLESS-2", 4);
    let logical = LogicalGeometry::new(-720.0, 0.0, 720.0, 1280.0, 1.25);
    let obs = observation(
        target,
        4,
        logical,
        PixelGeometry {
            width: 900,
            height: 1600,
        },
        Transform::Rotate90,
    );
    let live = current(
        &obs,
        logical,
        Transform::Rotate90,
        "HEADLESS-2",
        LayoutBounds::new(-720.0, 0.0, 2256.0, 1280.0),
    );

    assert_point(
        map_normalized(&obs, 0.0, 0.0, &live).expect("top-left maps"),
        -720.0,
        0.0,
    );
    assert_point(
        map_normalized(&obs, 1.0, 1.0, &live).expect("bottom-right maps"),
        0.0,
        1280.0,
    );
    assert_point(
        map_normalized(&obs, 0.5, 0.5, &live).expect("center maps"),
        -360.0,
        640.0,
    );
}

#[test]
fn mixed_scale_side_by_side_monitors_map_independently() {
    let left_logical = LogicalGeometry::new(0.0, 0.0, 1920.0, 1080.0, 1.0);
    let left_obs = observation(
        monitor_target("DP-1", 3),
        3,
        left_logical,
        PixelGeometry {
            width: 1920,
            height: 1080,
        },
        Transform::Normal,
    );
    let right_logical = LogicalGeometry::new(1920.0, 0.0, 1280.0, 720.0, 1.25);
    let right_obs = observation(
        monitor_target("DP-2", 5),
        5,
        right_logical,
        PixelGeometry {
            width: 1600,
            height: 900,
        },
        Transform::Normal,
    );
    let layout = LayoutBounds::new(0.0, 0.0, 3200.0, 1080.0);
    let left = current(&left_obs, left_logical, Transform::Normal, "DP-1", layout);
    let right = current(&right_obs, right_logical, Transform::Normal, "DP-2", layout);

    assert_point(
        map_normalized(&left_obs, 1.0, 0.0, &left).expect("left right edge"),
        1920.0,
        0.0,
    );
    assert_point(
        map_normalized(&right_obs, 0.0, 0.0, &right).expect("right left edge"),
        1920.0,
        0.0,
    );
    assert_point(
        map_normalized(&right_obs, 0.5, 0.5, &right).expect("right center"),
        2560.0,
        360.0,
    );
}

#[test]
fn state_resolution_derives_rotated_monitor_geometry_and_layout_bounds() {
    let monitors = format!(
        "[{},{}]",
        monitor_json("HEADLESS-1", 0, 0, 1920, 1080, 1.25, 0),
        monitor_json("HEADLESS-2", -720, 0, 1600, 900, 1.25, 1),
    );
    let state =
        CompositorState::from_hyprctl("[]", &monitors, None).expect("monitor snapshot parses");

    let rotated = state
        .resolve_target(&monitor_target("HEADLESS-2", 1))
        .expect("resolve");
    assert!((rotated.logical.width - 720.0).abs() <= EPSILON);
    assert!((rotated.logical.height - 1280.0).abs() <= EPSILON);
    assert_eq!(rotated.transform, Transform::Rotate90);

    let layout = state.layout_bounds().expect("layout bounds");
    assert_eq!(
        (layout.x, layout.y, layout.width, layout.height),
        (-720.0, 0.0, 2256.0, 1280.0)
    );
}

#[test]
fn visible_window_without_focus_is_stale_even_if_geometry_matches() {
    let monitors = format!(
        "[{}]",
        monitor_json("HEADLESS-1", 0, 0, 1920, 1080, 1.25, 0)
    );
    let clients = r#"[{"address":"0xabc","mapped":true,"at":[100,50],"size":[400,300]}]"#;
    let obs = observation(
        window_target("0xabc", 12),
        12,
        LogicalGeometry::new(100.0, 50.0, 400.0, 300.0, 1.25),
        PixelGeometry {
            width: 500,
            height: 375,
        },
        Transform::Normal,
    );
    let resolve = |active| {
        let state = CompositorState::from_hyprctl_with_active(clients, &monitors, None, active)
            .expect("parse snapshot");
        CurrentTarget::from_state(&state, &obs)
    };
    resolve(Some(r#"{"address":"0xabc"}"#)).expect("focused target");
    for active in [None, Some(r#"{"address":"0xdef"}"#)] {
        assert_eq!(resolve(active).unwrap_err().code(), "stale_target");
    }
}

#[test]
fn current_target_from_state_accepts_matching_observation_and_rejects_stale() {
    let monitors = format!(
        "[{},{}]",
        monitor_json("HEADLESS-1", 0, 0, 1920, 1080, 1.25, 0),
        monitor_json("HEADLESS-2", -720, 0, 1600, 900, 1.25, 1),
    );
    let state = CompositorState::from_hyprctl("[]", &monitors, None).expect("snapshot parses");
    let logical = LogicalGeometry::new(-720.0, 0.0, 720.0, 1280.0, 1.25);
    let fresh = observation(
        monitor_target("HEADLESS-2", 9),
        9,
        logical,
        PixelGeometry {
            width: 900,
            height: 1600,
        },
        Transform::Rotate90,
    );
    let resolved = CurrentTarget::from_state(&state, &fresh).expect("fresh observation resolves");
    assert_eq!(resolved.monitor, "HEADLESS-2");
    assert_eq!(resolved.logical_geometry, logical);
    assert_eq!(resolved.layout.width, 2256.0);

    let moved = observation(
        monitor_target("HEADLESS-2", 10),
        10,
        LogicalGeometry::new(-700.0, 0.0, 720.0, 1280.0, 1.25),
        PixelGeometry {
            width: 900,
            height: 1600,
        },
        Transform::Rotate90,
    );
    let error = CurrentTarget::from_state(&state, &moved).expect_err("moved target is stale");
    assert_eq!(error.code(), "stale_target");
}

#[test]
fn moved_resized_rescaled_and_retargeted_observations_are_rejected() {
    let target = window_target("0xabc", 7);
    let logical = LogicalGeometry::new(100.0, 50.0, 400.0, 300.0, 1.25);
    let obs = observation(
        target.clone(),
        7,
        logical,
        PixelGeometry {
            width: 500,
            height: 375,
        },
        Transform::Normal,
    );
    let layout = LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0);

    let moved = current(
        &obs,
        LogicalGeometry::new(101.0, 50.0, 400.0, 300.0, 1.25),
        Transform::Normal,
        "HEADLESS-1",
        layout,
    );
    let error = map_normalized(&obs, 0.5, 0.5, &moved).expect_err("moved target rejects mapping");
    assert_eq!(error.code(), "stale_target");

    let resized = current(
        &obs,
        LogicalGeometry::new(100.0, 50.0, 401.0, 300.0, 1.25),
        Transform::Normal,
        "HEADLESS-1",
        layout,
    );
    let error =
        map_normalized(&obs, 0.5, 0.5, &resized).expect_err("resized target rejects mapping");
    assert_eq!(error.code(), "stale_target");

    let rescaled = current(
        &obs,
        LogicalGeometry::new(100.0, 50.0, 400.0, 300.0, 1.5),
        Transform::Normal,
        "HEADLESS-1",
        layout,
    );
    let error =
        map_normalized(&obs, 0.5, 0.5, &rescaled).expect_err("rescaled target rejects mapping");
    assert_eq!(error.code(), "stale_target");

    let mut retargeted_obs = obs.clone();
    retargeted_obs.target = window_target("0xdef", 7);
    let original_live = current(&obs, logical, Transform::Normal, "HEADLESS-1", layout);
    let error = map_normalized(&retargeted_obs, 0.5, 0.5, &original_live)
        .expect_err("observation retargeted to another window is stale");
    assert_eq!(error.code(), "stale_target");

    let retargeted_live = current(
        &retargeted_obs,
        logical,
        Transform::Normal,
        "HEADLESS-1",
        layout,
    );
    let error = map_normalized(&obs, 0.5, 0.5, &retargeted_live)
        .expect_err("mismatched target identity is stale");
    assert_eq!(error.code(), "stale_target");
}

#[test]
fn sequence_mismatch_and_transform_change_are_rejected() {
    let logical = LogicalGeometry::new(0.0, 0.0, 720.0, 1280.0, 1.25);
    let obs = observation(
        monitor_target("HEADLESS-2", 8),
        8,
        logical,
        PixelGeometry {
            width: 900,
            height: 1600,
        },
        Transform::Rotate90,
    );
    let layout = LayoutBounds::new(-720.0, 0.0, 2256.0, 1280.0);

    let mut bad_seq = obs.clone();
    bad_seq.seq = 9;
    let current_seq = current(&obs, logical, Transform::Rotate90, "HEADLESS-2", layout);
    let error = map_normalized(&bad_seq, 0.5, 0.5, &current_seq)
        .expect_err("observation sequence mismatch rejects mapping");
    assert_eq!(error.code(), "stale_target");

    let wrong_target_seq = observation(
        monitor_target("HEADLESS-2", 7),
        7,
        logical,
        PixelGeometry {
            width: 900,
            height: 1600,
        },
        Transform::Rotate90,
    );
    let error = map_normalized(&wrong_target_seq, 0.5, 0.5, &current_seq)
        .expect_err("target sequence mismatch rejects mapping");
    assert_eq!(error.code(), "stale_target");

    let rotated = current(&obs, logical, Transform::Normal, "HEADLESS-2", layout);
    let error =
        map_normalized(&obs, 0.5, 0.5, &rotated).expect_err("transform change rejects mapping");
    assert_eq!(error.code(), "stale_target");
}

#[test]
fn non_finite_and_out_of_range_coordinates_are_rejected() {
    let logical = LogicalGeometry::new(0.0, 0.0, 400.0, 300.0, 1.0);
    let obs = observation(
        window_target("0xabc", 1),
        1,
        logical,
        PixelGeometry {
            width: 400,
            height: 300,
        },
        Transform::Normal,
    );
    let live = current(
        &obs,
        logical,
        Transform::Normal,
        "HEADLESS-1",
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    );

    for (x, y) in [
        (f64::NAN, 0.5),
        (0.5, f64::NAN),
        (f64::INFINITY, 0.5),
        (0.5, f64::NEG_INFINITY),
    ] {
        let error = map_normalized(&obs, x, y, &live).expect_err("non-finite is rejected");
        assert_eq!(error.code(), "non_finite_coordinate");
    }
    for (x, y) in [(-0.001, 0.5), (1.001, 0.5), (0.5, -0.01), (0.5, 1.01)] {
        let error = map_normalized(&obs, x, y, &live).expect_err("out-of-range is rejected");
        assert_eq!(error.code(), "coordinate_out_of_range");
    }
    // The inclusive endpoints are valid.
    map_normalized(&obs, 0.0, 0.0, &live).expect("0..=1 endpoints accepted");
    map_normalized(&obs, 1.0, 1.0, &live).expect("1 endpoints accepted");
}

#[test]
fn degenerate_geometry_is_rejected() {
    let logical = LogicalGeometry::new(0.0, 0.0, 0.0, 300.0, 1.0);
    let obs = observation(
        window_target("0xabc", 1),
        1,
        logical,
        PixelGeometry {
            width: 0,
            height: 300,
        },
        Transform::Normal,
    );
    let live = current(
        &obs,
        logical,
        Transform::Normal,
        "HEADLESS-1",
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    );
    let error = map_normalized(&obs, 0.5, 0.5, &live).expect_err("degenerate geometry rejected");
    assert_eq!(error.code(), "invalid_observation");
}

#[test]
fn monitor_for_client_fails_closed_when_monitor_id_is_missing() {
    let monitors = r#"[{
            "id": 2,
            "name": "DP-1",
            "width": 1920,
            "height": 1080,
            "x": 0,
            "y": 0,
            "scale": 1.0,
            "transform": 0,
            "focused": true,
            "disabled": false,
            "activeWorkspace": {"id": 1, "name": "1"}
        }]"#
    .to_string();
    let clients = r#"[{
        "address": "0xabc",
        "class": "app",
        "title": "App",
        "pid": 100,
        "at": [0, 0],
        "size": [400, 300],
        "workspace": {"id": 1, "name": "1"},
        "monitor": 0,
        "mapped": true,
        "hidden": false,
        "floating": false
    }]"#;
    let state = CompositorState::from_hyprctl(clients, &monitors, None).expect("parse state");
    let client = state.client("0xabc").expect("client exists");
    assert!(
        state.monitor_for_client(client).is_none(),
        "missing monitor id 0 must not fall back to slice index 0 (id 2)"
    );
}

#[test]
fn hundred_fractional_coordinates_stay_on_the_selected_monitor() {
    let layout = LayoutBounds::new(0.0, 0.0, 2560.0, 720.0);
    let mut seed = 15_u32;
    let mut sample = || {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        f64::from(seed) / (f64::from(u32::MAX) + 1.0)
    };
    let mut errors = Vec::new();
    for (name, origin) in [("DP-1", 0.0), ("DP-2", 1280.0)] {
        let geometry = LogicalGeometry::new(origin, 0.0, 1280.0, 720.0, 1.25);
        let obs = observation(
            monitor_target(name, 1),
            1,
            geometry,
            PixelGeometry {
                width: 1600,
                height: 900,
            },
            Transform::Normal,
        );
        let live = current(&obs, geometry, Transform::Normal, name, layout);
        for _ in 0..50 {
            let (x, y) = (sample(), sample());
            let point = map_normalized(&obs, x, y, &live).unwrap();
            assert!((origin..origin + 1280.0).contains(&point.x));
            assert!((0.0..720.0).contains(&point.y));
            errors.push(((point.x - origin) * 1.25 - x * 1600.0).hypot(point.y * 1.25 - y * 900.0));
        }
    }
    errors.sort_by(f64::total_cmp);
    assert_eq!(errors.len(), 100);
    assert!(errors[94] <= 2.0);
}
