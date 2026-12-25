//! Overlay API and surface-contract tests.
//!
//! The live GTK4/layer-shell click-through checks run inside the disposable
//! nested Hyprland session through `scripts/test-stop`; these fast tests lock
//! down the annotation model, validation, control-command parsing, and the
//! separation between the click-through overlay and confirmation surface.

use skynet_overlay::{
    Annotation, ConfirmationSurface, KeyboardModeSpec, OverlayCommand, OverlayState, SurfaceLayer,
    SurfaceRole, SurfaceSpec,
};

#[test]
fn annotation_json_matches_control_protocol() {
    let point: Annotation = serde_json::from_str(r#"{"type":"point","x":12.5,"y":20.0}"#).unwrap();
    assert_eq!(point, Annotation::Point { x: 12.5, y: 20.0 });

    let circle: Annotation =
        serde_json::from_str(r#"{"type":"circle","x":30,"y":40,"radius":8}"#).unwrap();
    assert_eq!(
        circle,
        Annotation::Circle {
            x: 30.0,
            y: 40.0,
            radius: 8.0
        }
    );

    let text: Annotation =
        serde_json::from_str(r#"{"type":"text","x":4,"y":5,"text":"hello"}"#).unwrap();
    assert_eq!(
        text,
        Annotation::Text {
            x: 4.0,
            y: 5.0,
            text: "hello".to_owned(),
            size: skynet_overlay::DEFAULT_TEXT_SIZE,
        }
    );

    let clear: Annotation = serde_json::from_str(r#"{"type":"clear"}"#).unwrap();
    assert_eq!(clear, Annotation::Clear);

    let encoded = serde_json::to_string(&Annotation::Point { x: 1.0, y: 2.0 }).unwrap();
    let decoded: Annotation = serde_json::from_str(&encoded).unwrap();
    assert_eq!(decoded, Annotation::Point { x: 1.0, y: 2.0 });
}

#[test]
fn overlay_state_applies_and_clears_primitives() {
    let mut state = OverlayState::new();
    state
        .apply(Annotation::Point { x: 1.0, y: 2.0 })
        .expect("point is valid");
    state
        .apply(Annotation::Circle {
            x: 5.0,
            y: 6.0,
            radius: 4.0,
        })
        .expect("circle is valid");
    state
        .apply(Annotation::Text {
            x: 7.0,
            y: 8.0,
            text: "SkyNet".to_owned(),
            size: 18.0,
        })
        .expect("text is valid");

    assert_eq!(state.annotations().len(), 3);
    assert_eq!(state.point_count(), 1);
    assert_eq!(state.circle_count(), 1);
    assert_eq!(state.text_count(), 1);
    assert_eq!(state.clear_count(), 0);

    let revision = state.revision();
    state.apply(Annotation::Clear).expect("clear is valid");
    assert!(state.annotations().is_empty());
    assert_eq!(state.clear_count(), 1);
    assert!(state.revision() > revision);
}

#[test]
fn invalid_annotations_are_rejected_without_mutating_state() {
    let mut state = OverlayState::new();
    state
        .apply(Annotation::Point { x: 1.0, y: 2.0 })
        .expect("baseline point");
    let revision = state.revision();

    for invalid in [
        Annotation::Point {
            x: f64::NAN,
            y: 2.0,
        },
        Annotation::Point {
            x: 1.0,
            y: f64::INFINITY,
        },
        Annotation::Circle {
            x: 1.0,
            y: 2.0,
            radius: 0.0,
        },
        Annotation::Circle {
            x: 1.0,
            y: 2.0,
            radius: -3.0,
        },
        Annotation::Text {
            x: 1.0,
            y: 2.0,
            text: String::new(),
            size: 16.0,
        },
        Annotation::Text {
            x: 1.0,
            y: 2.0,
            text: "hello".to_owned(),
            size: 0.0,
        },
    ] {
        assert!(
            state.apply(invalid).is_err(),
            "invalid annotation must be rejected"
        );
    }
    assert_eq!(state.annotations().len(), 1);
    assert_eq!(state.revision(), revision);
}

#[test]
fn control_commands_are_typed_json_lines() {
    let annotate: OverlayCommand = serde_json::from_str(
        r#"{"command":"annotate","annotation":{"type":"circle","x":3,"y":4,"radius":5}}"#,
    )
    .unwrap();
    assert!(matches!(
        annotate,
        OverlayCommand::Annotate {
            annotation: Annotation::Circle { .. },
            layout_coordinates: false
        }
    ));

    let clear: OverlayCommand = serde_json::from_str(r#"{"command":"clear"}"#).unwrap();
    assert_eq!(clear, OverlayCommand::Clear);
    let status: OverlayCommand = serde_json::from_str(r#"{"command":"status"}"#).unwrap();
    assert_eq!(status, OverlayCommand::Status);
    let quit: OverlayCommand = serde_json::from_str(r#"{"command":"quit"}"#).unwrap();
    assert_eq!(quit, OverlayCommand::Quit);
}

#[test]
fn click_through_overlay_surface_contract() {
    let spec = SurfaceSpec::click_through_overlay();
    assert_eq!(spec.role, SurfaceRole::ClickThroughOverlay);
    assert_eq!(spec.namespace, "skynet-overlay");
    assert_eq!(spec.layer, SurfaceLayer::Overlay);
    assert_eq!(spec.keyboard_mode, KeyboardModeSpec::None);
    assert_eq!(spec.exclusive_zone, 0);
    assert!(spec.empty_input_region);
    assert!(spec.full_output_anchors);
    assert!(!spec.interactive_widgets);
}

#[test]
fn confirmation_surface_is_separate_from_click_through_overlay() {
    let overlay = SurfaceSpec::click_through_overlay();
    let confirmation = ConfirmationSurface::surface_spec();
    assert_eq!(confirmation.role, SurfaceRole::Confirmation);
    assert_ne!(confirmation.namespace, overlay.namespace);
    assert_ne!(confirmation.keyboard_mode, KeyboardModeSpec::None);
    assert!(!confirmation.empty_input_region);
    assert!(confirmation.interactive_widgets);
    assert_ne!(confirmation.role, SurfaceRole::ClickThroughOverlay);
}
