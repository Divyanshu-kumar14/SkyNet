//! Native input contract tests: keymaps, owned-input release, cancellation,
//! drag slicing, and stale-target rejection.
//!
//! The Wayland protocol wiring is covered by `scripts/test-input` inside the
//! disposable compositor session. These tests exercise the same execution
//! engine through the event-sink boundary so cancellation and release behavior
//! are deterministic and run in the fast lane.

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use skynet_protocol::{Button, Target, TargetKind};
use skynetd::capture::Observation;
use skynetd::context::{LogicalGeometry, PixelGeometry, Transform};
use skynetd::coordinates::{CurrentTarget, LayoutBounds};
use skynetd::input::{
    AbsolutePointer, CancellationToken, InputError, InputGuard, InputSink, Keymap, NativeAction,
    ReleasedInput, ScrollAxis, execute_with_sink, execute_with_sink_tracked,
};

#[derive(Debug, Clone, PartialEq)]
enum Event {
    Motion(AbsolutePointer),
    Button {
        button: u32,
        pressed: bool,
    },
    Axis {
        axis: ScrollAxis,
        value: f64,
    },
    Key {
        keycode: u32,
        pressed: bool,
    },
    Modifiers {
        depressed: u32,
        latched: u32,
        locked: u32,
        group: u32,
    },
    Flush,
}

#[derive(Debug, Default)]
struct RecordingSink {
    events: Vec<Event>,
    pressed_keys: BTreeSet<u32>,
    pressed_buttons: BTreeSet<u32>,
    cancel_after_events: Option<(usize, CancellationToken)>,
    cancelled_at: Option<Instant>,
}

impl RecordingSink {
    fn with_cancel_after(events: usize, token: CancellationToken) -> Self {
        Self {
            cancel_after_events: Some((events, token)),
            ..Self::default()
        }
    }

    fn tick_cancel(&mut self) {
        if let Some((threshold, token)) = &self.cancel_after_events
            && self.events.len() >= *threshold
        {
            if self.cancelled_at.is_none() {
                self.cancelled_at = Some(Instant::now());
            }
            token.cancel();
        }
    }

    fn key_events(&self) -> Vec<(u32, bool)> {
        self.events
            .iter()
            .filter_map(|event| match event {
                Event::Key { keycode, pressed } => Some((*keycode, *pressed)),
                _ => None,
            })
            .collect()
    }

    fn motion_events(&self) -> Vec<AbsolutePointer> {
        self.events
            .iter()
            .filter_map(|event| match event {
                Event::Motion(pointer) => Some(*pointer),
                _ => None,
            })
            .collect()
    }
}

impl InputSink for RecordingSink {
    fn motion_absolute(&mut self, position: AbsolutePointer) -> Result<(), InputError> {
        self.events.push(Event::Motion(position));
        self.tick_cancel();
        Ok(())
    }

    fn button(&mut self, button: u32, pressed: bool) -> Result<(), InputError> {
        if pressed {
            self.pressed_buttons.insert(button);
        } else {
            self.pressed_buttons.remove(&button);
        }
        self.events.push(Event::Button { button, pressed });
        self.tick_cancel();
        Ok(())
    }

    fn axis(&mut self, axis: ScrollAxis, value: f64) -> Result<(), InputError> {
        self.events.push(Event::Axis { axis, value });
        self.tick_cancel();
        Ok(())
    }

    fn key(&mut self, keycode: u32, pressed: bool) -> Result<(), InputError> {
        if pressed {
            self.pressed_keys.insert(keycode);
        } else {
            self.pressed_keys.remove(&keycode);
        }
        self.events.push(Event::Key { keycode, pressed });
        self.tick_cancel();
        Ok(())
    }

    fn modifiers(
        &mut self,
        depressed: u32,
        latched: u32,
        locked: u32,
        group: u32,
    ) -> Result<(), InputError> {
        self.events.push(Event::Modifiers {
            depressed,
            latched,
            locked,
            group,
        });
        Ok(())
    }

    fn flush(&mut self) -> Result<(), InputError> {
        self.events.push(Event::Flush);
        Ok(())
    }
}

fn window_observation() -> Observation {
    let target = Target {
        kind: TargetKind::Window,
        address: Some("0xabc".to_owned()),
        connector: None,
        observation_seq: 3,
    };
    Observation {
        active_window: None,
        seq: 3,
        target,
        captured_at: 1_766_000_000.0,
        logical_geometry: LogicalGeometry::new(100.0, 50.0, 400.0, 300.0, 1.25),
        pixel_geometry: PixelGeometry {
            width: 500,
            height: 375,
        },
        transform: Transform::Normal,
        cursor_present: false,
        overlays_present: false,
    }
}

fn target_for(obs: &Observation) -> CurrentTarget {
    CurrentTarget::new(
        obs.clone(),
        obs.logical_geometry,
        obs.transform,
        "HEADLESS-1".to_owned(),
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    )
}

fn us_keymap() -> Keymap {
    Keymap::us().expect("us keymap compiles")
}

#[test]
fn us_keymap_resolves_ascii_with_shift_and_rejects_unsupported_unicode() {
    let keymap = us_keymap();
    let strokes = keymap
        .resolve_text("Hello, SkyNet! 123")
        .expect("ASCII text resolves");
    assert_eq!(strokes.len(), "Hello, SkyNet! 123".chars().count());
    let upper_h = &strokes[0];
    assert!(
        !upper_h.modifiers.is_empty(),
        "uppercase H needs a shift modifier"
    );
    let lower_e = &strokes[1];
    assert!(
        lower_e.modifiers.is_empty(),
        "lowercase e should not need modifiers"
    );

    let error = keymap
        .resolve_text("Café")
        .expect_err("plain us layout cannot synthesize é");
    match error {
        InputError::UnsupportedCharacter { character, layout } => {
            assert_eq!(character, 'é');
            assert_eq!(layout, "us");
        }
        other => panic!("expected an explicit unsupported-character error, got {other:?}"),
    }
}

#[test]
fn non_latin_layout_resolves_selected_non_ascii_sample() {
    let keymap = Keymap::named("ru", "").expect("ru keymap compiles");
    let text = "Привет";
    let strokes = keymap
        .resolve_text(text)
        .expect("Russian text resolves under ru");
    assert_eq!(strokes.len(), text.chars().count());
    assert_eq!(keymap.layout(), "ru");
}

#[test]
fn execute_ascii_text_types_events_and_releases_all_owned_keys() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let receipt = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Type {
            text: "Hi!".to_owned(),
        },
        &target,
        &cancel,
    )
    .expect("ASCII typing succeeds");

    assert!(receipt.event_count > 0);
    assert!(sink.pressed_keys.is_empty(), "no key may remain held");
    let keys = sink.key_events();
    assert!(!keys.is_empty());
    // Every press has a matching release after all finally-block releases.
    let mut down = 0_i64;
    for (_, pressed) in &keys {
        if *pressed {
            down += 1;
        } else {
            down -= 1;
        }
    }
    assert_eq!(down, 0, "key press/release pairs must balance");
    assert!(
        sink.events
            .iter()
            .any(|event| matches!(event, Event::Flush))
    );
}

#[test]
fn execute_non_latin_text_injects_keycodes_without_holding_keys() {
    let keymap = Keymap::named("ru", "").expect("ru keymap compiles");
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let receipt = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Type {
            text: "Привет".to_owned(),
        },
        &target,
        &cancel,
    )
    .expect("Russian text types under ru");
    assert!(
        sink.key_events()
            .iter()
            .filter(|(_, pressed)| *pressed)
            .count()
            >= 6
    );
    assert!(receipt.event_count > 0);
    assert!(sink.pressed_keys.is_empty());
}

#[test]
fn ctrl_key_chord_presses_modifier_key_then_releases_in_reverse() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Key {
            keys: vec!["CTRL".to_owned(), "S".to_owned()],
        },
        &target,
        &cancel,
    )
    .expect("Ctrl+S executes");

    let keys = sink.key_events();
    assert_eq!(
        keys.len(),
        4,
        "modifier down, key down, key up, modifier up"
    );
    assert!(keys[0].1 && keys[1].1 && !keys[2].1 && !keys[3].1);
    assert_ne!(
        keys[0].0, keys[1].0,
        "modifier and key are distinct keycodes"
    );
    assert_eq!(
        keys[0].0, keys[3].0,
        "the same modifier keycode is released"
    );
    assert_eq!(keys[1].0, keys[2].0, "the same key keycode is released");
    assert!(sink.pressed_keys.is_empty());
}

#[test]
fn unknown_key_token_is_rejected_before_injection() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Key {
            keys: vec!["SUPERCALIFRAGILISTIC".to_owned()],
        },
        &target,
        &cancel,
    )
    .expect_err("unknown key token rejected");
    assert_eq!(error.code(), "unsupported_key");
    assert!(
        sink.events.is_empty(),
        "no event may be injected for invalid input"
    );
}

#[test]
fn oversize_text_is_rejected_before_any_event() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();
    let text = "a".repeat(4001);

    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Type { text },
        &target,
        &cancel,
    )
    .expect_err("text over 4000 chars is rejected");
    assert_eq!(error.code(), "text_too_long");
    assert!(sink.events.is_empty());
}

#[test]
fn cancellation_during_max_length_typing_stops_fast_and_releases_held_keys() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    // Cancel just after the first key press, while a modifier is held.
    let mut sink = RecordingSink::with_cancel_after(2, cancel.clone());
    let text = "A".repeat(4000);

    let started = Instant::now();
    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Type { text },
        &target,
        &cancel,
    )
    .expect_err("cancellation stops typing");
    let elapsed = started.elapsed();

    assert_eq!(error.code(), "cancelled");
    assert!(cancel.is_cancelled());
    assert!(
        elapsed < Duration::from_millis(100),
        "cancellation took too long: {elapsed:?}"
    );
    assert!(
        sink.events.len() < 100,
        "cancellation must stop between individual events, got {} events",
        sink.events.len()
    );
    assert!(
        sink.pressed_keys.is_empty(),
        "held modifier/key must be released on cancellation"
    );
}

#[test]
fn cancellation_during_modifier_hold_releases_every_owned_key() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::with_cancel_after(1, cancel.clone());

    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Key {
            keys: vec!["CTRL".to_owned(), "SHIFT".to_owned(), "S".to_owned()],
        },
        &target,
        &cancel,
    )
    .expect_err("cancellation stops chord");
    assert_eq!(error.code(), "cancelled");
    assert!(sink.pressed_keys.is_empty());
    let releases: Vec<u32> = sink
        .key_events()
        .into_iter()
        .filter_map(|(code, pressed)| (!pressed).then_some(code))
        .collect();
    assert!(!releases.is_empty());
    let presses: Vec<u32> = sink
        .key_events()
        .into_iter()
        .filter_map(|(code, pressed)| pressed.then_some(code))
        .collect();
    let mut expected = presses.clone();
    expected.sort_unstable();
    let mut released = releases.clone();
    released.sort_unstable();
    assert_eq!(released, expected, "exactly the held keys are released");
}

#[test]
fn hold_action_presses_modifier_and_releases_it() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let receipt = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Hold {
            keys: vec!["SHIFT".to_owned()],
            duration_ms: 15,
        },
        &target,
        &cancel,
    )
    .expect("hold completes");
    assert_eq!(receipt.action, "hold");
    assert!(
        sink.pressed_keys.is_empty(),
        "held modifier must be released"
    );
    let events = sink.key_events();
    assert_eq!(events.len(), 2, "one modifier press and one release");
    assert!(events[0].1 && !events[1].1);
    assert_eq!(events[0].0, events[1].0);
    assert!(
        receipt.released.contains(&ReleasedInput::Key(events[0].0)),
        "receipt must report the released modifier"
    );
}

#[test]
fn hold_cancellation_reports_released_inputs() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::with_cancel_after(1, cancel.clone());

    let (result, released) = execute_with_sink_tracked(
        &mut sink,
        &keymap,
        NativeAction::Hold {
            keys: vec!["SHIFT".to_owned()],
            duration_ms: 5000,
        },
        &target,
        &cancel,
    );
    let error = result.expect_err("hold cancellation stops the action");
    assert_eq!(error.code(), "cancelled");
    assert!(sink.pressed_keys.is_empty());
    assert!(
        released
            .iter()
            .any(|item| matches!(item, ReleasedInput::Key(_))),
        "cancelled hold must report released key input: {released:?}"
    );
}

#[test]
fn drag_releases_button_normally_and_uses_bounded_slices() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let started = Instant::now();
    let receipt = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Drag {
            from_x: 0.2,
            from_y: 0.25,
            to_x: 0.8,
            to_y: 0.75,
            duration_ms: 45,
        },
        &target,
        &cancel,
    )
    .expect("drag completes");
    let elapsed = started.elapsed();

    assert!(
        sink.pressed_buttons.is_empty(),
        "drag button must be released"
    );
    let motions = sink.motion_events();
    assert!(motions.len() >= 4, "drag must be sliced into bounded steps");
    assert_eq!(
        motions.last().copied(),
        Some(AbsolutePointer {
            x: 420,
            y: 275,
            x_extent: 1920,
            y_extent: 1080,
        })
    );
    assert!(elapsed >= Duration::from_millis(35));
    assert!(receipt.event_count > 0);
}

#[test]
fn drag_cancellation_mid_action_releases_button_quickly() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    // Event 1 is the initial motion, event 2 is the button press, event 3 is
    // the first drag slice. Cancel right after that slice.
    let mut sink = RecordingSink::with_cancel_after(3, cancel.clone());

    let started = Instant::now();
    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Drag {
            from_x: 0.1,
            from_y: 0.1,
            to_x: 0.9,
            to_y: 0.9,
            duration_ms: 5000,
        },
        &target,
        &cancel,
    )
    .expect_err("mid-drag cancellation stops");
    let elapsed = started.elapsed();

    assert_eq!(error.code(), "cancelled");
    assert!(
        sink.pressed_buttons.is_empty(),
        "cancelled drag must release button"
    );
    assert!(
        elapsed < Duration::from_millis(100),
        "drag cancellation took too long: {elapsed:?}"
    );
    assert!(
        sink.motion_events().len() <= 3,
        "drag must not continue after cancellation"
    );
}

#[test]
fn stale_target_is_rejected_before_any_input_event() {
    let keymap = us_keymap();
    let obs = window_observation();
    let moved_target = CurrentTarget::new(
        obs.clone(),
        LogicalGeometry::new(155.0, 50.0, 400.0, 300.0, 1.25),
        Transform::Normal,
        "HEADLESS-1".to_owned(),
        LayoutBounds::new(0.0, 0.0, 1920.0, 1080.0),
    );
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Move { x: 0.5, y: 0.5 },
        &moved_target,
        &cancel,
    )
    .expect_err("moved target is stale");
    assert_eq!(error.code(), "stale_target");
    assert!(sink.events.is_empty(), "stale target must inject nothing");
}

#[test]
fn move_and_click_map_through_negative_monitor_origin_to_layout_extent() {
    let keymap = us_keymap();
    let target = Target {
        kind: TargetKind::Monitor,
        address: None,
        connector: Some("HEADLESS-2".to_owned()),
        observation_seq: 11,
    };
    let logical = LogicalGeometry::new(-720.0, 0.0, 720.0, 1280.0, 1.25);
    let obs = Observation {
        active_window: None,
        seq: 11,
        target,
        captured_at: 1_766_000_000.0,
        logical_geometry: logical,
        pixel_geometry: PixelGeometry {
            width: 900,
            height: 1600,
        },
        transform: Transform::Rotate90,
        cursor_present: false,
        overlays_present: false,
    };
    let current = CurrentTarget::new(
        obs.clone(),
        logical,
        Transform::Rotate90,
        "HEADLESS-2".to_owned(),
        LayoutBounds::new(-720.0, 0.0, 2256.0, 1280.0),
    );
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Move { x: 0.5, y: 0.5 },
        &current,
        &cancel,
    )
    .expect("move executes");
    assert_eq!(
        sink.motion_events(),
        vec![AbsolutePointer {
            x: 360,
            y: 640,
            x_extent: 2256,
            y_extent: 1280,
        }]
    );

    let mut sink = RecordingSink::default();
    execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Click {
            x: 0.0,
            y: 0.0,
            button: Button::Left,
            count: 1,
        },
        &current,
        &cancel,
    )
    .expect("click executes");
    assert_eq!(
        sink.motion_events()[0],
        AbsolutePointer {
            x: 0,
            y: 0,
            x_extent: 2256,
            y_extent: 1280,
        }
    );
    assert!(sink.events.iter().any(|event| matches!(
        event,
        Event::Button {
            button: 272,
            pressed: true
        }
    )));
    assert!(sink.events.iter().any(|event| matches!(
        event,
        Event::Button {
            button: 272,
            pressed: false
        }
    )));
    assert!(sink.pressed_buttons.is_empty());
}

#[test]
fn scroll_emits_axis_events_and_click_count_is_validated() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Scroll {
            x: 0.5,
            y: 0.5,
            dx: 0.0,
            dy: -1.0,
        },
        &target,
        &cancel,
    )
    .expect("scroll executes");
    assert!(sink
        .events
        .iter()
        .any(|event| matches!(event, Event::Axis { axis: ScrollAxis::Vertical, value } if (*value + 10.0).abs() < 1e-6)));
    assert!(!sink.motion_events().is_empty());

    let error = execute_with_sink(
        &mut sink,
        &keymap,
        NativeAction::Click {
            x: 0.5,
            y: 0.5,
            button: Button::Left,
            count: 3,
        },
        &target,
        &cancel,
    )
    .expect_err("three clicks are rejected by the v1 schema");
    assert_eq!(error.code(), "invalid_action");
}

#[test]
fn panic_unwind_releases_held_keys_and_buttons() {
    let mut sink = RecordingSink::default();
    let panic = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let mut guard = InputGuard::new(&mut sink);
        guard.key_down(30).unwrap();
        guard.button_down(272).unwrap();
        panic!("fixture panic during drag");
    }));
    assert!(panic.is_err());
    assert_eq!(
        sink.events,
        [
            Event::Key {
                keycode: 30,
                pressed: true
            },
            Event::Button {
                button: 272,
                pressed: true
            },
            Event::Button {
                button: 272,
                pressed: false
            },
            Event::Key {
                keycode: 30,
                pressed: false
            },
            Event::Flush,
        ]
    );
    assert!(sink.pressed_keys.is_empty());
    assert!(sink.pressed_buttons.is_empty());
}

#[test]
fn input_guard_releases_only_inputs_it_pressed() {
    let mut sink = RecordingSink::default();
    {
        let mut guard = InputGuard::new(&mut sink);
        guard.key_down(30).expect("key down");
        guard.button_down(272).expect("button down");
        // Dropping the guard must release both in reverse order.
    }
    assert!(sink.pressed_keys.is_empty());
    assert!(sink.pressed_buttons.is_empty());
    let releases: Vec<&Event> = sink
        .events
        .iter()
        .filter(|event| match event {
            Event::Key { pressed, .. } | Event::Button { pressed, .. } => !*pressed,
            _ => false,
        })
        .collect();
    assert_eq!(releases.len(), 2);
    assert!(matches!(
        releases[0],
        Event::Button {
            button: 272,
            pressed: false
        }
    ));
    assert!(matches!(
        releases[1],
        Event::Key {
            keycode: 30,
            pressed: false
        }
    ));
}

#[test]
fn scroll_rejects_out_of_range_deltas_before_multiplication() {
    let keymap = us_keymap();
    let obs = window_observation();
    let target = target_for(&obs);
    let cancel = CancellationToken::new();
    let mut sink = RecordingSink::default();

    for (dx, dy) in [(1e308, 0.0), (0.0, -1e308), (100.1, 0.0), (0.0, -100.1)] {
        let error = execute_with_sink(
            &mut sink,
            &keymap,
            NativeAction::Scroll {
                x: 0.5,
                y: 0.5,
                dx,
                dy,
            },
            &target,
            &cancel,
        )
        .expect_err("out-of-range scroll delta must be rejected");
        assert_eq!(error.code(), "invalid_action");
    }
    assert!(sink.events.is_empty());
}
