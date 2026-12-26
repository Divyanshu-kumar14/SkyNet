//! Native input: absolute pointer, virtual keyboard, keymaps, cancellation,
//! and owned-input release.
//!
//! The execution engine below is transport-independent and is shared by the
//! Wayland backend and deterministic tests. It validates the target and action
//! before creating the guard, checks the cancellation token between every
//! individual input event and every bounded drag slice (<= 10 ms), and releases
//! exactly the keys and buttons it pressed on normal exit, cancellation,
//! error, or drop.

pub mod keyboard;
pub mod keymap;
pub mod pointer;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use skynet_protocol::{Button, Target};
use wayland_client::globals::{GlobalListContents, registry_queue_init};
use wayland_client::protocol::{wl_callback, wl_output, wl_pointer, wl_registry, wl_seat};
use wayland_client::{Connection, Dispatch, EventQueue, Proxy, QueueHandle};
use wayland_protocols_misc::zwp_virtual_keyboard_v1::client::zwp_virtual_keyboard_manager_v1;
use wayland_protocols_wlr::virtual_pointer::v1::client::{
    zwlr_virtual_pointer_manager_v1, zwlr_virtual_pointer_v1,
};

use crate::context::HyprlandContext;
use crate::coordinates::{CoordinateError, CurrentTarget, LayoutBounds, map_normalized};
use crate::wayland::registry::{VIRTUAL_KEYBOARD_GLOBAL, VIRTUAL_POINTER_GLOBAL};
use crate::wayland::{self, Outputs, SyncDone};

use self::keyboard::VirtualKeyboard;
pub use keymap::{KeyStroke, Keymap};
pub use pointer::{AbsolutePointer, ScrollAxis};

const MAX_DRAG_SLICE_MS: f64 = 10.0;

/// Cancellation token shared with a stop source.
#[derive(Clone)]
pub struct CancellationToken {
    actionable: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    flag: Arc<AtomicBool>,
    signal: Arc<(Mutex<()>, Condvar)>,
}

impl std::fmt::Debug for CancellationToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CancellationToken")
            .field("flag", &self.flag)
            .finish_non_exhaustive()
    }
}

impl Default for CancellationToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancellationToken {
    pub fn new() -> Self {
        Self {
            actionable: None,
            flag: Arc::new(AtomicBool::new(false)),
            signal: Arc::new((Mutex::new(()), Condvar::new())),
        }
    }

    pub(crate) fn guarded(check: impl Fn() -> bool + Send + Sync + 'static) -> Self {
        Self {
            actionable: Some(Arc::new(check)),
            ..Self::new()
        }
    }

    pub fn cancel(&self) {
        self.flag.store(true, Ordering::SeqCst);
        let (lock, condition) = &*self.signal;
        let _guard = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        condition.notify_all();
    }

    pub fn is_cancelled(&self) -> bool {
        if !self.flag.load(Ordering::SeqCst)
            && self.actionable.as_ref().is_some_and(|check| !check())
        {
            self.cancel();
        }
        self.flag.load(Ordering::SeqCst)
    }

    pub fn check(&self) -> Result<(), InputError> {
        if self.is_cancelled() {
            Err(InputError::Cancelled)
        } else {
            Ok(())
        }
    }

    /// Wait until cancelled or `timeout` elapses. Returns true when cancelled.
    pub fn wait_timeout(&self, timeout: Duration) -> bool {
        if self.is_cancelled() {
            return true;
        }
        let (lock, condition) = &*self.signal;
        let guard = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let (guard, _) = condition
            .wait_timeout_while(guard, timeout, |_| !self.flag.load(Ordering::SeqCst))
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        drop(guard);
        self.is_cancelled()
    }
}

/// A native input action with normalized target coordinates where applicable.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub enum NativeAction {
    Move {
        x: f64,
        y: f64,
    },
    Click {
        x: f64,
        y: f64,
        button: Button,
        count: u8,
    },
    Scroll {
        x: f64,
        y: f64,
        dx: f64,
        dy: f64,
    },
    Drag {
        from_x: f64,
        from_y: f64,
        to_x: f64,
        to_y: f64,
        duration_ms: u64,
    },
    Type {
        text: String,
    },
    Key {
        keys: Vec<String>,
    },
    Hold {
        keys: Vec<String>,
        duration_ms: u64,
    },
}

/// Low-level event sink implemented by the Wayland backend and by tests.
pub trait InputSink {
    fn motion_absolute(&mut self, position: AbsolutePointer) -> Result<(), InputError>;
    fn button(&mut self, button: u32, pressed: bool) -> Result<(), InputError>;
    fn axis(&mut self, axis: ScrollAxis, value: f64) -> Result<(), InputError>;
    fn key(&mut self, keycode: u32, pressed: bool) -> Result<(), InputError>;
    fn modifiers(
        &mut self,
        depressed: u32,
        latched: u32,
        locked: u32,
        group: u32,
    ) -> Result<(), InputError>;
    fn flush(&mut self) -> Result<(), InputError>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReleasedInput {
    Key(u32),
    Button(u32),
}

/// Receipt for a completed native input action.
#[derive(Debug, Clone, PartialEq)]
pub struct InputReceipt {
    pub action: String,
    pub target: Target,
    pub event_count: usize,
    pub pointer: Option<AbsolutePointer>,
    pub released: Vec<ReleasedInput>,
}

/// Typed native-input errors.
#[derive(Debug, Clone, PartialEq)]
pub enum InputError {
    Cancelled,
    StaleTarget(String),
    Coordinate(CoordinateError),
    InvalidAction(String),
    UnsupportedKey(String),
    UnsupportedCharacter { character: char, layout: String },
    TextTooLong { length: usize, max: usize },
    MissingProtocol(&'static str),
    Keymap(String),
    Wayland(String),
    Context(String),
    Pointer(String),
    Io(String),
}

impl InputError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::Cancelled => "cancelled",
            Self::StaleTarget(_) => "stale_target",
            Self::Coordinate(error) => error.code(),
            Self::InvalidAction(_) => "invalid_action",
            Self::UnsupportedKey(_) => "unsupported_key",
            Self::UnsupportedCharacter { .. } => "unsupported_character",
            Self::TextTooLong { .. } => "text_too_long",
            Self::MissingProtocol(_) => "missing_protocol",
            Self::Keymap(_) => "keymap_error",
            Self::Wayland(_) => "wayland_error",
            Self::Context(_) => "context_error",
            Self::Pointer(_) => "pointer_error",
            Self::Io(_) => "io_error",
        }
    }
}

impl std::fmt::Display for InputError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Cancelled => write!(f, "input action cancelled"),
            Self::StaleTarget(reason) => write!(f, "stale target: {reason}"),
            Self::Coordinate(error) => write!(f, "coordinate error: {error}"),
            Self::InvalidAction(reason) => write!(f, "invalid input action: {reason}"),
            Self::UnsupportedKey(reason) => write!(f, "unsupported key: {reason}"),
            Self::UnsupportedCharacter { character, layout } => write!(
                f,
                "character U+{:04X} is not reachable in layout {layout:?}",
                u32::from(*character)
            ),
            Self::TextTooLong { length, max } => {
                write!(f, "text has {length} characters, limit is {max}")
            }
            Self::MissingProtocol(name) => write!(f, "missing required protocol {name}"),
            Self::Keymap(reason) => write!(f, "keymap error: {reason}"),
            Self::Wayland(reason) => write!(f, "Wayland input error: {reason}"),
            Self::Context(reason) => write!(f, "context error: {reason}"),
            Self::Pointer(reason) => write!(f, "pointer error: {reason}"),
            Self::Io(reason) => write!(f, "input io error: {reason}"),
        }
    }
}

impl std::error::Error for InputError {}

impl From<CoordinateError> for InputError {
    fn from(error: CoordinateError) -> Self {
        match error {
            CoordinateError::StaleTarget(reason) => Self::StaleTarget(reason),
            other => Self::Coordinate(other),
        }
    }
}

/// Native input backend contract.
pub trait InputBackend {
    fn execute(
        &mut self,
        action: NativeAction,
        target: &CurrentTarget,
        cancel: &CancellationToken,
    ) -> Result<InputReceipt, InputError>;
}

/// Tracks exactly the keys and buttons pressed by the injector and releases
/// them on normal completion, cancellation, error, or drop.
pub struct InputGuard<'a, S: InputSink> {
    sink: &'a mut S,
    pressed_keys: Vec<u32>,
    pressed_buttons: Vec<u32>,
    event_count: usize,
    released: Vec<ReleasedInput>,
}

impl<'a, S: InputSink> InputGuard<'a, S> {
    pub fn new(sink: &'a mut S) -> Self {
        Self {
            sink,
            pressed_keys: Vec::new(),
            pressed_buttons: Vec::new(),
            event_count: 0,
            released: Vec::new(),
        }
    }

    pub fn event_count(&self) -> usize {
        self.event_count
    }

    pub fn released(&self) -> &[ReleasedInput] {
        &self.released
    }

    pub fn motion_absolute(&mut self, position: AbsolutePointer) -> Result<(), InputError> {
        self.sink.motion_absolute(position)?;
        self.event_count += 1;
        Ok(())
    }

    pub fn pointer_axis(&mut self, axis: ScrollAxis, value: f64) -> Result<(), InputError> {
        self.sink.axis(axis, value)?;
        self.event_count += 1;
        Ok(())
    }

    pub fn button_down(&mut self, button: u32) -> Result<(), InputError> {
        if self.pressed_buttons.contains(&button) {
            return Ok(());
        }
        self.sink.button(button, true)?;
        self.event_count += 1;
        self.pressed_buttons.push(button);
        Ok(())
    }

    pub fn button_up(&mut self, button: u32) -> Result<(), InputError> {
        let Some(position) = self
            .pressed_buttons
            .iter()
            .rposition(|pressed| *pressed == button)
        else {
            return Ok(());
        };
        self.pressed_buttons.remove(position);
        self.sink.button(button, false)?;
        self.event_count += 1;
        self.released.push(ReleasedInput::Button(button));
        Ok(())
    }

    pub fn key_down(&mut self, keycode: u32) -> Result<(), InputError> {
        if self.pressed_keys.contains(&keycode) {
            return Ok(());
        }
        self.sink.key(keycode, true)?;
        self.event_count += 1;
        self.pressed_keys.push(keycode);
        Ok(())
    }

    pub fn key_up(&mut self, keycode: u32) -> Result<(), InputError> {
        let Some(position) = self
            .pressed_keys
            .iter()
            .rposition(|pressed| *pressed == keycode)
        else {
            return Ok(());
        };
        self.pressed_keys.remove(position);
        self.sink.key(keycode, false)?;
        self.event_count += 1;
        self.released.push(ReleasedInput::Key(keycode));
        Ok(())
    }

    pub fn flush(&mut self) -> Result<(), InputError> {
        self.sink.flush()
    }

    /// Release everything still held, in reverse press order (buttons then
    /// keys), without touching any input the guard does not own. Flushes when
    /// anything was released.
    pub fn release_all(&mut self) -> Result<(), InputError> {
        if self.pressed_buttons.is_empty() && self.pressed_keys.is_empty() {
            return Ok(());
        }
        let mut first_error: Option<InputError> = None;
        while let Some(button) = self.pressed_buttons.pop() {
            match self.sink.button(button, false) {
                Ok(()) => {
                    self.event_count += 1;
                    self.released.push(ReleasedInput::Button(button));
                }
                Err(error) => {
                    if first_error.is_none() {
                        first_error = Some(error);
                    }
                }
            }
        }
        while let Some(keycode) = self.pressed_keys.pop() {
            match self.sink.key(keycode, false) {
                Ok(()) => {
                    self.event_count += 1;
                    self.released.push(ReleasedInput::Key(keycode));
                }
                Err(error) => {
                    if first_error.is_none() {
                        first_error = Some(error);
                    }
                }
            }
        }
        match self.sink.flush() {
            Ok(()) => {}
            Err(error) => {
                if first_error.is_none() {
                    first_error = Some(error);
                }
            }
        }
        match first_error {
            Some(error) => Err(error),
            None => Ok(()),
        }
    }
}

impl<S: InputSink> Drop for InputGuard<'_, S> {
    fn drop(&mut self) {
        let _ = self.release_all();
    }
}

enum PreparedAction {
    Move {
        pointer: AbsolutePointer,
    },
    Click {
        pointer: AbsolutePointer,
        button: u32,
        count: u8,
    },
    Scroll {
        pointer: AbsolutePointer,
        dx: f64,
        dy: f64,
    },
    Drag {
        start: AbsolutePointer,
        end: AbsolutePointer,
        duration_ms: u64,
    },
    Type {
        strokes: Vec<KeyStroke>,
    },
    Key {
        stroke: KeyStroke,
    },
    Hold {
        keycodes: Vec<u32>,
        duration_ms: u64,
    },
}

impl PreparedAction {
    fn name(&self) -> &'static str {
        match self {
            Self::Move { .. } => "move",
            Self::Click { .. } => "click",
            Self::Scroll { .. } => "scroll",
            Self::Drag { .. } => "drag",
            Self::Type { .. } => "type",
            Self::Key { .. } => "key",
            Self::Hold { .. } => "hold",
        }
    }

    fn pointer(&self) -> Option<AbsolutePointer> {
        match self {
            Self::Move { pointer } | Self::Click { pointer, .. } | Self::Scroll { pointer, .. } => {
                Some(*pointer)
            }
            Self::Drag { end, .. } => Some(*end),
            Self::Type { .. } | Self::Key { .. } | Self::Hold { .. } => None,
        }
    }
}

/// Execute an action through a low-level input sink.
pub fn execute_with_sink<S: InputSink>(
    sink: &mut S,
    keymap: &Keymap,
    action: NativeAction,
    target: &CurrentTarget,
    cancel: &CancellationToken,
) -> Result<InputReceipt, InputError> {
    execute_with_sink_tracked(sink, keymap, action, target, cancel).0
}

/// Execute an action and also return the inputs released by the guard even on
/// cancellation or error, so callers can prove held keys/buttons were released.
pub fn execute_with_sink_tracked<S: InputSink>(
    sink: &mut S,
    keymap: &Keymap,
    action: NativeAction,
    target: &CurrentTarget,
    cancel: &CancellationToken,
) -> (Result<InputReceipt, InputError>, Vec<ReleasedInput>) {
    if let Err(error) = cancel.check() {
        return (Err(error), Vec::new());
    }
    let prepared = match prepare_action(keymap, action, target) {
        Ok(prepared) => prepared,
        Err(error) => return (Err(error), Vec::new()),
    };
    let action_name = prepared.name().to_owned();
    let pointer = prepared.pointer();
    let target_identity = target.observation.target.clone();

    let mut guard = InputGuard::new(sink);
    let outcome = run_prepared(&mut guard, prepared, cancel);
    let event_count = guard.event_count();
    let release_result = guard.release_all();
    let released = guard.released().to_vec();
    drop(guard);

    match outcome {
        Ok(()) => {
            if let Err(error) = release_result {
                return (Err(error), released);
            }
            (
                Ok(InputReceipt {
                    action: action_name,
                    target: target_identity,
                    event_count,
                    pointer,
                    released: released.clone(),
                }),
                released,
            )
        }
        Err(error) => {
            let _ = release_result;
            (Err(error), released)
        }
    }
}

fn prepare_action(
    keymap: &Keymap,
    action: NativeAction,
    target: &CurrentTarget,
) -> Result<PreparedAction, InputError> {
    Ok(match action {
        NativeAction::Move { x, y } => PreparedAction::Move {
            pointer: map_pointer(target, x, y)?,
        },
        NativeAction::Click {
            x,
            y,
            button,
            count,
        } => {
            if !(1..=2).contains(&count) {
                return Err(InputError::InvalidAction(format!(
                    "click count must be 1 or 2, got {count}"
                )));
            }
            PreparedAction::Click {
                pointer: map_pointer(target, x, y)?,
                button: pointer::button_code(button),
                count,
            }
        }
        NativeAction::Scroll { x, y, dx, dy } => {
            if !dx.is_finite() || !dy.is_finite() {
                return Err(InputError::InvalidAction(
                    "scroll delta must be finite".to_owned(),
                ));
            }
            if !(-skynet_protocol::MAX_SCROLL_DELTA..=skynet_protocol::MAX_SCROLL_DELTA)
                .contains(&dx)
                || !(-skynet_protocol::MAX_SCROLL_DELTA..=skynet_protocol::MAX_SCROLL_DELTA)
                    .contains(&dy)
            {
                return Err(InputError::InvalidAction(format!(
                    "scroll delta must be within -{}..={}",
                    skynet_protocol::MAX_SCROLL_DELTA,
                    skynet_protocol::MAX_SCROLL_DELTA
                )));
            }
            if dx == 0.0 && dy == 0.0 {
                return Err(InputError::InvalidAction(
                    "scroll delta must not be zero".to_owned(),
                ));
            }
            PreparedAction::Scroll {
                pointer: map_pointer(target, x, y)?,
                dx,
                dy,
            }
        }
        NativeAction::Drag {
            from_x,
            from_y,
            to_x,
            to_y,
            duration_ms,
        } => {
            if duration_ms == 0 {
                return Err(InputError::InvalidAction(
                    "drag duration_ms must be positive".to_owned(),
                ));
            }
            PreparedAction::Drag {
                start: map_pointer(target, from_x, from_y)?,
                end: map_pointer(target, to_x, to_y)?,
                duration_ms,
            }
        }
        NativeAction::Type { text } => {
            validate_target(target)?;
            let strokes = keymap.resolve_text(&text)?;
            PreparedAction::Type { strokes }
        }
        NativeAction::Key { keys } => {
            validate_target(target)?;
            let stroke = keymap.resolve_key_chord(&keys)?;
            PreparedAction::Key { stroke }
        }
        NativeAction::Hold { keys, duration_ms } => {
            validate_target(target)?;
            if duration_ms == 0 {
                return Err(InputError::InvalidAction(
                    "hold duration_ms must be positive".to_owned(),
                ));
            }
            let keycodes = keymap.resolve_modifier_keys(&keys)?;
            PreparedAction::Hold {
                keycodes,
                duration_ms,
            }
        }
    })
}

fn validate_target(target: &CurrentTarget) -> Result<(), InputError> {
    let _ = map_normalized(&target.observation, 0.0, 0.0, target)?;
    Ok(())
}

fn map_pointer(target: &CurrentTarget, x: f64, y: f64) -> Result<AbsolutePointer, InputError> {
    let point = map_normalized(&target.observation, x, y, target)?;
    pointer::to_absolute(point, &target.layout)
}

fn run_prepared<S: InputSink>(
    guard: &mut InputGuard<'_, S>,
    prepared: PreparedAction,
    cancel: &CancellationToken,
) -> Result<(), InputError> {
    match prepared {
        PreparedAction::Move { pointer } => {
            cancel.check()?;
            guard.motion_absolute(pointer)?;
            guard.flush()
        }
        PreparedAction::Click {
            pointer,
            button,
            count,
        } => {
            cancel.check()?;
            guard.motion_absolute(pointer)?;
            guard.flush()?;
            for _ in 0..count {
                cancel.check()?;
                guard.button_down(button)?;
                guard.flush()?;
                cancel.check()?;
                guard.button_up(button)?;
                guard.flush()?;
            }
            Ok(())
        }
        PreparedAction::Scroll { pointer, dx, dy } => {
            cancel.check()?;
            guard.motion_absolute(pointer)?;
            guard.flush()?;
            if dx != 0.0 {
                cancel.check()?;
                guard.pointer_axis(ScrollAxis::Horizontal, dx * pointer::AXIS_UNITS_PER_NOTCH)?;
                guard.flush()?;
            }
            if dy != 0.0 {
                cancel.check()?;
                guard.pointer_axis(ScrollAxis::Vertical, dy * pointer::AXIS_UNITS_PER_NOTCH)?;
                guard.flush()?;
            }
            Ok(())
        }
        PreparedAction::Drag {
            start,
            end,
            duration_ms,
        } => {
            cancel.check()?;
            guard.motion_absolute(start)?;
            guard.flush()?;
            cancel.check()?;
            guard.button_down(pointer::BTN_LEFT)?;
            guard.flush()?;
            let started = Instant::now();
            let total_ms = duration_ms as f64;
            loop {
                cancel.check()?;
                let elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
                if elapsed_ms >= total_ms {
                    break;
                }
                let remaining = total_ms - elapsed_ms;
                let slice_ms = remaining.min(MAX_DRAG_SLICE_MS);
                let next_ms = (elapsed_ms + slice_ms).min(total_ms);
                let pointer = pointer::interpolate_absolute(start, end, next_ms / total_ms);
                cancel.check()?;
                guard.motion_absolute(pointer)?;
                guard.flush()?;
                let wait = Duration::from_secs_f64((next_ms - elapsed_ms) / 1000.0);
                if cancel.wait_timeout(wait) {
                    return Err(InputError::Cancelled);
                }
            }
            cancel.check()?;
            guard.motion_absolute(end)?;
            guard.flush()?;
            cancel.check()?;
            guard.button_up(pointer::BTN_LEFT)?;
            guard.flush()?;
            Ok(())
        }
        PreparedAction::Type { strokes } => {
            // Bound bursts so long text cannot fill the Wayland socket and
            // starve shortcut processing or the guard's key releases.
            for (index, stroke) in strokes.into_iter().enumerate() {
                if index > 0 && index % 8 == 0 && cancel.wait_timeout(Duration::from_millis(1)) {
                    return Err(InputError::Cancelled);
                }
                run_stroke(guard, stroke, cancel)?;
            }
            Ok(())
        }
        PreparedAction::Key { stroke } => run_stroke(guard, stroke, cancel),
        PreparedAction::Hold {
            keycodes,
            duration_ms,
        } => {
            for &keycode in &keycodes {
                cancel.check()?;
                guard.key_down(keycode)?;
                guard.flush()?;
            }
            if cancel.wait_timeout(Duration::from_millis(duration_ms)) {
                return Err(InputError::Cancelled);
            }
            cancel.check()?;
            for &keycode in keycodes.iter().rev() {
                cancel.check()?;
                guard.key_up(keycode)?;
                guard.flush()?;
            }
            Ok(())
        }
    }
}

fn run_stroke<S: InputSink>(
    guard: &mut InputGuard<'_, S>,
    stroke: KeyStroke,
    cancel: &CancellationToken,
) -> Result<(), InputError> {
    cancel.check()?;
    for &modifier in &stroke.modifiers {
        cancel.check()?;
        guard.key_down(modifier)?;
        guard.flush()?;
    }
    cancel.check()?;
    guard.key_down(stroke.keycode)?;
    guard.flush()?;
    cancel.check()?;
    guard.key_up(stroke.keycode)?;
    guard.flush()?;
    for &modifier in stroke.modifiers.iter().rev() {
        cancel.check()?;
        guard.key_up(modifier)?;
        guard.flush()?;
    }
    Ok(())
}

/// Wayland dispatch state for the native input connection.
struct InputWaylandState {
    outputs: Outputs,
}

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for InputWaylandState {
    fn event(
        state: &mut Self,
        proxy: &wl_registry::WlRegistry,
        event: wl_registry::Event,
        _data: &GlobalListContents,
        _connection: &Connection,
        queue: &QueueHandle<Self>,
    ) {
        state.outputs.registry_event(proxy, queue, event);
    }
}

impl Dispatch<wl_output::WlOutput, u32> for InputWaylandState {
    fn event(
        state: &mut Self,
        _proxy: &wl_output::WlOutput,
        event: wl_output::Event,
        data: &u32,
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        state.outputs.output_event(*data, event);
    }
}

impl Dispatch<wl_callback::WlCallback, SyncDone> for InputWaylandState {
    fn event(
        _: &mut Self,
        _: &wl_callback::WlCallback,
        event: wl_callback::Event,
        done: &SyncDone,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        wayland::sync_done(event, done);
    }
}

wayland_client::delegate_noop!(InputWaylandState: ignore wl_seat::WlSeat);
wayland_client::delegate_noop!(
    InputWaylandState: ignore
    zwlr_virtual_pointer_manager_v1::ZwlrVirtualPointerManagerV1
);
wayland_client::delegate_noop!(
    InputWaylandState: ignore
    zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1
);
wayland_client::delegate_noop!(
    InputWaylandState: ignore
    zwp_virtual_keyboard_manager_v1::ZwpVirtualKeyboardManagerV1
);
wayland_client::delegate_noop!(
    InputWaylandState: ignore
    wayland_protocols_misc::zwp_virtual_keyboard_v1::client::zwp_virtual_keyboard_v1::ZwpVirtualKeyboardV1
);

/// Native Wayland input backend using virtual-pointer and virtual-keyboard.
pub struct NativeInput {
    context: HyprlandContext,
    // Declared before `keymap` so the xkb state is dropped before its keymap.
    keyboard: VirtualKeyboard,
    keymap: Keymap,
    connection: Connection,
    queue: EventQueue<InputWaylandState>,
    qh: QueueHandle<InputWaylandState>,
    state: InputWaylandState,
    pointer_manager: zwlr_virtual_pointer_manager_v1::ZwlrVirtualPointerManagerV1,
    pointer_manager_version: u32,
    global_pointer: Option<zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1>,
    output_pointer: Option<(
        wl_output::WlOutput,
        zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1,
    )>,
    current_pointer: Option<zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1>,
    active_layout: Option<LayoutBounds>,
    active_output_bounds: Option<LayoutBounds>,
    pointer_primed: bool,
    started: Instant,
    last_event_unix_ns: Option<u64>,
    last_released: Vec<ReleasedInput>,
}

impl NativeInput {
    /// Connect to the compositor named by `WAYLAND_DISPLAY` using the default
    /// explicit `us` keymap.
    pub fn connect(context: HyprlandContext) -> Result<Self, InputError> {
        Self::connect_with_layout(context, Keymap::us()?)
    }

    /// Connect with an explicit single-layout keymap (for example `ru`).
    pub fn connect_with_layout(
        context: HyprlandContext,
        keymap: Keymap,
    ) -> Result<Self, InputError> {
        Self::connect_with_keymap(context, keymap)
    }

    pub fn connect_with_keymap(
        context: HyprlandContext,
        keymap: Keymap,
    ) -> Result<Self, InputError> {
        let started = Instant::now();
        let connection = Connection::connect_to_env()
            .map_err(|error| InputError::Wayland(format!("connect: {error}")))?;
        let (globals, mut queue) = registry_queue_init::<InputWaylandState>(&connection)
            .map_err(|error| InputError::Wayland(format!("registry: {error}")))?;
        let qh = queue.handle();
        let mut state = InputWaylandState {
            outputs: Outputs::default(),
        };

        let seat = globals
            .bind::<wl_seat::WlSeat, _, _>(&qh, 1..=1, ())
            .map_err(|error| InputError::Wayland(format!("wl_seat unavailable: {error}")))?;
        let pointer_manager = globals
            .bind::<zwlr_virtual_pointer_manager_v1::ZwlrVirtualPointerManagerV1, _, _>(
                &qh,
                1..=2,
                (),
            )
            .map_err(|_| InputError::MissingProtocol(VIRTUAL_POINTER_GLOBAL))?;
        let pointer_manager_version = globals
            .contents()
            .clone_list()
            .into_iter()
            .find(|global| global.interface == VIRTUAL_POINTER_GLOBAL)
            .map(|global| global.version.min(2))
            .unwrap_or(1);
        let keyboard_manager = globals
            .bind::<zwp_virtual_keyboard_manager_v1::ZwpVirtualKeyboardManagerV1, _, _>(
                &qh,
                1..=1,
                (),
            )
            .map_err(|_| InputError::MissingProtocol(VIRTUAL_KEYBOARD_GLOBAL))?;

        state.outputs.bind_initial(&globals, &qh);
        connection
            .flush()
            .map_err(|error| InputError::Wayland(format!("flush: {error}")))?;
        queue
            .roundtrip(&mut state)
            .map_err(|error| InputError::Wayland(format!("output roundtrip: {error}")))?;

        let keyboard =
            VirtualKeyboard::create(&keyboard_manager, &seat, &qh, &connection, &keymap, started)?;

        Ok(Self {
            context,
            keyboard,
            keymap,
            connection,
            queue,
            qh,
            state,
            pointer_manager,
            pointer_manager_version,
            global_pointer: None,
            output_pointer: None,
            current_pointer: None,
            active_layout: None,
            active_output_bounds: None,
            pointer_primed: false,
            started,
            last_event_unix_ns: None,
            last_released: Vec::new(),
        })
    }

    /// Keymap layout currently configured on the virtual keyboard.
    pub fn layout(&self) -> &str {
        self.keymap.layout()
    }

    /// Wall-clock timestamp of the last event/sync sent to the compositor.
    pub fn last_event_unix_ns(&self) -> Option<u64> {
        self.last_event_unix_ns
    }

    /// Inputs released by the guard during the most recent action.
    pub fn last_released(&self) -> &[ReleasedInput] {
        &self.last_released
    }

    fn touch_event(&mut self) {
        self.last_event_unix_ns = Some(crate::stop::unix_now_ns());
    }

    fn refresh_output(&mut self, monitor: &str) -> Result<(), InputError> {
        wayland::dispatch_ready(&mut self.queue, &mut self.state).map_err(InputError::Wayland)?;
        if self.state.outputs.get(monitor).is_none() {
            wayland::dispatch_until(
                &mut self.queue,
                &mut self.state,
                Instant::now() + Duration::from_millis(100),
                |state| state.outputs.get(monitor).is_some(),
            )
            .map_err(InputError::Wayland)?;
        }
        Ok(())
    }

    fn select_pointer(
        &mut self,
        monitor: &str,
        output_bounds: Option<LayoutBounds>,
    ) -> Result<(), InputError> {
        if self.pointer_manager_version >= 2 && output_bounds.is_some() {
            wayland::dispatch_ready(&mut self.queue, &mut self.state)
                .map_err(InputError::Wayland)?;
            if self
                .output_pointer
                .as_ref()
                .is_some_and(|(output, _)| !output.is_alive())
                && let Some((_, pointer)) = self.output_pointer.take()
            {
                self.current_pointer = None;
                pointer.destroy();
            }
            let output = self.state.outputs.get(monitor).cloned().ok_or_else(|| {
                InputError::StaleTarget(format!("Wayland output {monitor} is unavailable"))
            })?;
            let pointer = if let Some((current, pointer)) = &self.output_pointer
                && *current == output
            {
                pointer.clone()
            } else {
                if let Some((_, pointer)) = self.output_pointer.take() {
                    pointer.destroy();
                }
                let pointer = self.pointer_manager.create_virtual_pointer_with_output(
                    None,
                    Some(&output),
                    &self.qh,
                    (),
                );
                self.output_pointer = Some((output, pointer.clone()));
                self.pointer_primed = false;
                pointer
            };
            self.current_pointer = Some(pointer);
            self.active_output_bounds = output_bounds;
            return Ok(());
        }
        let pointer = if let Some(pointer) = &self.global_pointer {
            pointer.clone()
        } else {
            let pointer = self
                .pointer_manager
                .create_virtual_pointer(None, &self.qh, ());
            self.global_pointer = Some(pointer.clone());
            self.pointer_primed = false;
            pointer
        };
        self.current_pointer = Some(pointer);
        self.active_output_bounds = None;
        Ok(())
    }

    fn current_pointer(&self) -> Result<zwlr_virtual_pointer_v1::ZwlrVirtualPointerV1, InputError> {
        self.current_pointer
            .clone()
            .ok_or_else(|| InputError::Pointer("no virtual pointer selected".to_owned()))
    }

    fn time_ms(&self) -> u32 {
        self.started.elapsed().as_millis() as u32
    }
}

fn prime_nudge_coord(coord: u32, extent: u32) -> u32 {
    if coord > 0 {
        coord - 1
    } else if extent > 0 {
        1
    } else {
        0
    }
}

impl InputSink for NativeInput {
    fn motion_absolute(&mut self, position: AbsolutePointer) -> Result<(), InputError> {
        let pointer = self.current_pointer()?;
        let (x, y, x_extent, y_extent) =
            if let (Some(layout), Some(output)) = (self.active_layout, self.active_output_bounds) {
                // Output-specific pointers in Hyprland interpret motion_absolute
                // relative to the selected output's logical box, while the
                // engine works in global layout-extent coordinates. Convert
                // back to global coordinates and then into the output's box.
                if position.x_extent == 0 || position.y_extent == 0 {
                    return Err(InputError::Pointer("zero pointer extent".to_owned()));
                }
                let global_x = layout.x
                    + (f64::from(position.x) / f64::from(position.x_extent)) * layout.width;
                let global_y = layout.y
                    + (f64::from(position.y) / f64::from(position.y_extent)) * layout.height;
                let out_extent_x = output.width.ceil().max(1.0) as u32;
                let out_extent_y = output.height.ceil().max(1.0) as u32;
                let u = ((global_x - output.x) / output.width).clamp(0.0, 1.0);
                let v = ((global_y - output.y) / output.height).clamp(0.0, 1.0);
                let x = (u * f64::from(out_extent_x))
                    .round()
                    .clamp(0.0, f64::from(out_extent_x)) as u32;
                let y = (v * f64::from(out_extent_y))
                    .round()
                    .clamp(0.0, f64::from(out_extent_y)) as u32;
                (x, y, out_extent_x, out_extent_y)
            } else {
                (position.x, position.y, position.x_extent, position.y_extent)
            };
        if !self.pointer_primed {
            // Hyprland drops an initial motion_absolute that matches the resting
            // cursor position (e.g. monitor center), leaving a newly mapped window
            // without wl_pointer.enter before the first click.
            let nx = prime_nudge_coord(x, x_extent);
            if nx != x {
                pointer.motion_absolute(self.time_ms(), nx, y, x_extent, y_extent);
                pointer.frame();
            }
            self.pointer_primed = true;
        }
        pointer.motion_absolute(self.time_ms(), x, y, x_extent, y_extent);
        pointer.frame();
        self.touch_event();
        Ok(())
    }

    fn button(&mut self, button: u32, pressed: bool) -> Result<(), InputError> {
        let pointer = self.current_pointer()?;
        pointer.button(
            self.time_ms(),
            button,
            if pressed {
                wl_pointer::ButtonState::Pressed
            } else {
                wl_pointer::ButtonState::Released
            },
        );
        pointer.frame();
        self.touch_event();
        Ok(())
    }

    fn axis(&mut self, axis: ScrollAxis, value: f64) -> Result<(), InputError> {
        let pointer = self.current_pointer()?;
        let wayland_axis = match axis {
            ScrollAxis::Vertical => wl_pointer::Axis::VerticalScroll,
            ScrollAxis::Horizontal => wl_pointer::Axis::HorizontalScroll,
        };
        pointer.axis(self.time_ms(), wayland_axis, value);
        pointer.frame();
        self.touch_event();
        Ok(())
    }

    fn key(&mut self, keycode: u32, pressed: bool) -> Result<(), InputError> {
        self.keyboard.key(keycode, pressed)?;
        self.touch_event();
        Ok(())
    }

    fn modifiers(
        &mut self,
        depressed: u32,
        latched: u32,
        locked: u32,
        group: u32,
    ) -> Result<(), InputError> {
        self.keyboard
            .set_modifiers(depressed, latched, locked, group);
        self.touch_event();
        Ok(())
    }

    fn flush(&mut self) -> Result<(), InputError> {
        let deadline = Instant::now() + Duration::from_millis(10);
        loop {
            match self.connection.flush() {
                Ok(()) => break,
                Err(wayland_client::backend::WaylandError::Io(error))
                    if error.kind() == std::io::ErrorKind::WouldBlock
                        && Instant::now() < deadline =>
                {
                    std::thread::sleep(Duration::from_millis(1));
                }
                Err(error) => return Err(InputError::Wayland(format!("flush: {error}"))),
            }
        }
        self.touch_event();
        Ok(())
    }
}

impl InputBackend for NativeInput {
    fn execute(
        &mut self,
        action: NativeAction,
        target: &CurrentTarget,
        cancel: &CancellationToken,
    ) -> Result<InputReceipt, InputError> {
        cancel.check()?;
        let pointer_action = matches!(
            action,
            NativeAction::Move { .. }
                | NativeAction::Click { .. }
                | NativeAction::Scroll { .. }
                | NativeAction::Drag { .. }
        );
        if pointer_action && self.pointer_manager_version >= 2 {
            self.refresh_output(&target.monitor)?;
        }
        // Requery live compositor state immediately before injection: a stale
        // window address, moved/resized geometry, or observation sequence is
        // rejected before any event is queued.
        let state = self
            .context
            .query_state()
            .map_err(|error| InputError::Context(error.to_string()))?;
        let live = CurrentTarget::from_state(&state, &target.observation)?;
        if !target_matches_live(target, &live) {
            return Err(InputError::StaleTarget(
                "target geometry changed immediately before injection".to_owned(),
            ));
        }
        if pointer_action {
            let output_bounds = state.monitor(&live.monitor).map(|monitor| {
                let geometry = monitor.logical_geometry();
                LayoutBounds::new(geometry.x, geometry.y, geometry.width, geometry.height)
            });
            self.active_layout = Some(live.layout);
            self.select_pointer(&live.monitor, output_bounds)?;
        }
        let keymap = self.keymap.clone();
        let (result, released) = execute_with_sink_tracked(self, &keymap, action, &live, cancel);
        self.last_released = released;
        // Ensure the compositor has processed every queued request (including
        // release events and any newly created output pointer) before the
        // caller observes the result or this one-shot client disconnects.
        let sync = wayland::sync(
            &self.connection,
            &mut self.queue,
            &mut self.state,
            Instant::now() + Duration::from_millis(500),
        )
        .map_err(InputError::Wayland)
        .and_then(|done| {
            if done {
                Ok(())
            } else {
                Err(InputError::Wayland("input sync timed out".to_owned()))
            }
        });
        match result {
            Ok(receipt) => {
                sync?;
                self.touch_event();
                Ok(receipt)
            }
            Err(error) => {
                let _ = sync;
                self.touch_event();
                Err(error)
            }
        }
    }
}

fn target_matches_live(prepared: &CurrentTarget, live: &CurrentTarget) -> bool {
    if !prepared.matches_observation(&live.observation)
        || prepared.transform != live.transform
        || prepared.monitor != live.monitor
    {
        return false;
    }
    let geometry_matches = |left: &crate::context::LogicalGeometry,
                            right: &crate::context::LogicalGeometry| {
        (left.x - right.x).abs() <= 1e-3
            && (left.y - right.y).abs() <= 1e-3
            && (left.width - right.width).abs() <= 1e-3
            && (left.height - right.height).abs() <= 1e-3
            && (left.scale - right.scale).abs() <= 1e-3
    };
    geometry_matches(&prepared.logical_geometry, &live.logical_geometry)
        && (prepared.layout.x - live.layout.x).abs() <= 1e-3
        && (prepared.layout.y - live.layout.y).abs() <= 1e-3
        && (prepared.layout.width - live.layout.width).abs() <= 1e-3
        && (prepared.layout.height - live.layout.height).abs() <= 1e-3
}

impl Drop for NativeInput {
    fn drop(&mut self) {
        // `current_pointer` is a handle clone of one of the stored pointers;
        // destroy each unique pointer object once.
        self.current_pointer = None;
        if let Some((_, pointer)) = self.output_pointer.take() {
            pointer.destroy();
        }
        if let Some(pointer) = self.global_pointer.take() {
            pointer.destroy();
        }
        self.pointer_manager.destroy();
        let _ = self.connection.flush();
        let _ = (&self.queue, &self.qh, &self.state);
    }
}

#[cfg(test)]
mod prime_tests {
    use super::prime_nudge_coord;

    #[test]
    fn prime_nudge_stays_within_bounds_and_moves_by_one_unit() {
        assert_eq!(prime_nudge_coord(768, 1536), 767);
        assert_eq!(prime_nudge_coord(0, 1536), 1);
        assert_eq!(prime_nudge_coord(1536, 1536), 1535);
        assert_eq!(prime_nudge_coord(0, 0), 0);
    }
}
