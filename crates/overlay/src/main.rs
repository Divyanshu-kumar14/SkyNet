//! SkyNet click-through annotation overlay process.
//!
//! GTK4 + `gtk4-layer-shell`: layer-shell is initialized before realization,
//! the surface is on the overlay layer with empty input region, keyboard mode
//! none, no exclusive zone, and full-output anchors. Annotations are drawn
//! through Cairo and driven by a newline-delimited JSON control socket. A stop
//! subscription clears annotations when a stop event arrives.

use std::cell::{Cell, RefCell};
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::fd::RawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::rc::Rc;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gtk::prelude::*;
use gtk4 as gtk;
use gtk4_layer_shell::{Edge, KeyboardMode, Layer, LayerShell};
use serde_json::{Value, json};
use skynet_overlay::confirm::{
    ConfirmationDecision, ConfirmationSurfaceError, PreconnectedSurface,
};
use skynet_overlay::{
    Annotation, ConfirmationSurface, DEFAULT_POINT_RADIUS, KeyboardModeSpec, OVERLAY_NAMESPACE,
    OverlayCommand, OverlayState, SurfaceLayer, SurfaceSpec,
};

mod assistant;

const DEFAULT_SOCKET_FILE: &str = "skynet-overlay.sock";
const DEFAULT_STOP_SOCKET_FILE: &str = "skynet-stop.sock";

#[derive(Debug, Clone)]
struct Options {
    socket: Option<PathBuf>,
    stop_socket: Option<PathBuf>,
    ready_file: Option<PathBuf>,
    confirm_fd: Option<RawFd>,
}

fn usage(message: impl Into<String>) -> ExitCode {
    let message = message.into();
    eprintln!("skynet-overlay: {message}");
    eprintln!(
        "usage: skynet-overlay [--socket PATH] [--stop-socket PATH] [--ready-file PATH] \
         [--confirm-fd FD]\n       skynet-overlay --assistant"
    );
    ExitCode::from(2)
}

fn default_socket() -> Result<PathBuf, String> {
    if let Some(value) = std::env::var_os("SKYNET_OVERLAY_SOCKET")
        && !value.is_empty()
    {
        return Ok(PathBuf::from(value));
    }
    let runtime = std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "XDG_RUNTIME_DIR is not set".to_owned())?;
    Ok(PathBuf::from(runtime).join(DEFAULT_SOCKET_FILE))
}

fn default_stop_socket() -> Option<PathBuf> {
    if let Some(value) = std::env::var_os("SKYNET_STOP_SOCKET")
        && !value.is_empty()
    {
        return Some(PathBuf::from(value));
    }
    std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .map(|runtime| PathBuf::from(runtime).join(DEFAULT_STOP_SOCKET_FILE))
}

fn parse_options() -> Result<Options, String> {
    let mut options = Options {
        socket: None,
        stop_socket: None,
        ready_file: None,
        confirm_fd: None,
    };
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        let mut value = |name: &str| {
            args.next()
                .ok_or_else(|| format!("{name} requires a value"))
        };
        match arg.as_str() {
            "--socket" => options.socket = Some(PathBuf::from(value("--socket")?)),
            "--stop-socket" => options.stop_socket = Some(PathBuf::from(value("--stop-socket")?)),
            "--ready-file" => options.ready_file = Some(PathBuf::from(value("--ready-file")?)),
            "--confirm-fd" => {
                let raw = value("--confirm-fd")?;
                options.confirm_fd = Some(
                    raw.parse::<RawFd>()
                        .map_err(|_| format!("--confirm-fd requires an integer, got {raw:?}"))?,
                );
            }
            "-h" | "--help" => return Err(String::new()),
            other => return Err(format!("unknown argument {other:?}")),
        }
    }
    if options.socket.is_none() && options.confirm_fd.is_none() {
        options.socket = Some(default_socket()?);
    }
    if options.stop_socket.is_none() && options.confirm_fd.is_none() {
        options.stop_socket = default_stop_socket();
    }
    Ok(options)
}

#[derive(Debug, Clone, Default)]
struct StopWatchShared {
    connected: bool,
    last_error: Option<String>,
    generation: u64,
}

#[derive(Default)]
struct UiState {
    overlay: OverlayState,
    layout_coordinates: bool,
    draw_calls: u64,
    last_draw_primitives: usize,
    stop_events: u64,
    stop_clears: u64,
    last_stop_source: Option<String>,
    last_stop_seq: Option<u64>,
}

struct WindowEntry {
    window: gtk::Window,
    area: gtk::DrawingArea,
    connector: String,
    input_region_empty: Rc<Cell<bool>>,
}

enum UiEvent {
    Control {
        parsed: Result<OverlayCommand, String>,
        reply: Sender<Value>,
    },
    Stop {
        source: String,
        seq: u64,
    },
    StopWatchLost {
        generation: u64,
    },
}

fn bind_control_listener(path: &Path) -> Result<UnixListener, String> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        fs::create_dir_all(parent).map_err(|error| format!("create socket dir: {error}"))?;
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))
            .map_err(|error| format!("socket dir permissions: {error}"))?;
    }
    if let Ok(metadata) = fs::symlink_metadata(path) {
        if !metadata.file_type().is_socket() {
            return Err(format!(
                "control socket path {} exists and is not a socket",
                path.display()
            ));
        }
        if metadata.uid() != effective_uid() {
            return Err(format!(
                "control socket {} is owned by another uid",
                path.display()
            ));
        }
        match UnixStream::connect(path) {
            Ok(_) => {
                return Err(format!(
                    "control socket {} is already served",
                    path.display()
                ));
            }
            Err(_) => {
                fs::remove_file(path).map_err(|error| format!("remove stale socket: {error}"))?;
            }
        }
    }
    let listener =
        UnixListener::bind(path).map_err(|error| format!("bind {}: {error}", path.display()))?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))
        .map_err(|error| format!("socket permissions: {error}"))?;
    Ok(listener)
}

fn effective_uid() -> u32 {
    // Avoid a libc dependency: `/proc/self` metadata exposes our uid.
    fs::metadata("/proc/self")
        .map(|meta| meta.uid())
        .unwrap_or(u32::MAX)
}

fn spawn_control_thread(listener: UnixListener, sender: Sender<UiEvent>) {
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else {
                continue;
            };
            let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
            let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
            let mut reader = match stream.try_clone() {
                Ok(clone) => BufReader::new(clone),
                Err(_) => continue,
            };
            let mut line = String::new();
            let read = reader.read_line(&mut line).unwrap_or(0);
            if read == 0 {
                continue;
            }
            let parsed = serde_json::from_str::<OverlayCommand>(line.trim())
                .map_err(|error| format!("invalid JSON command: {error}"));
            let quit = matches!(parsed, Ok(OverlayCommand::Quit));
            let (reply_tx, reply_rx) = mpsc::channel();
            if sender
                .send(UiEvent::Control {
                    parsed,
                    reply: reply_tx,
                })
                .is_err()
            {
                break;
            }
            let response = reply_rx
                .recv_timeout(Duration::from_secs(5))
                .unwrap_or_else(|_| json!({"ok": false, "error": "overlay did not respond"}));
            if let Ok(bytes) = serde_json::to_vec(&response) {
                let _ = stream.write_all(&bytes);
                let _ = stream.write_all(b"\n");
                let _ = stream.flush();
            }
            if quit {
                break;
            }
        }
    });
}

fn connect_stop_subscription(path: &Path) -> Result<BufReader<UnixStream>, String> {
    let mut stream = UnixStream::connect(path)
        .map_err(|error| format!("connect {}: {error}", path.display()))?;
    stream
        .set_write_timeout(Some(Duration::from_secs(2)))
        .map_err(|error| format!("write timeout: {error}"))?;
    stream
        .write_all(b"{\"command\":\"subscribe\"}\n")
        .and_then(|_| stream.flush())
        .map_err(|error| format!("subscribe: {error}"))?;
    let mut reader = BufReader::new(stream);
    let mut ack = String::new();
    let read = reader
        .read_line(&mut ack)
        .map_err(|error| format!("subscribe ack: {error}"))?;
    if read == 0 {
        return Err("stop service closed before acknowledging subscribe".to_owned());
    }
    let value: Value =
        serde_json::from_str(ack.trim()).map_err(|error| format!("subscribe ack JSON: {error}"))?;
    if value.get("ok").and_then(Value::as_bool) != Some(true)
        || value.get("subscribed").and_then(Value::as_bool) != Some(true)
    {
        return Err(format!("stop subscription rejected: {value}"));
    }
    Ok(reader)
}

fn spawn_stop_watcher(
    stop_socket: PathBuf,
    sender: Sender<UiEvent>,
    shared: Arc<Mutex<StopWatchShared>>,
) {
    std::thread::spawn(move || {
        loop {
            match connect_stop_subscription(&stop_socket) {
                Ok(mut reader) => {
                    {
                        let mut state = shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        state.connected = true;
                        state.last_error = None;
                        state.generation = state.generation.wrapping_add(1);
                    }
                    loop {
                        let mut line = String::new();
                        match reader.read_line(&mut line) {
                            Ok(0) => break,
                            Ok(_) => {
                                let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
                                    continue;
                                };
                                if value.get("event").and_then(Value::as_str) != Some("stop") {
                                    continue;
                                }
                                let source = value
                                    .get("source")
                                    .and_then(Value::as_str)
                                    .unwrap_or("unknown")
                                    .to_owned();
                                let seq = value.get("seq").and_then(Value::as_u64).unwrap_or(0);
                                if sender.send(UiEvent::Stop { source, seq }).is_err() {
                                    return;
                                }
                            }
                            Err(error) => {
                                let mut state = shared
                                    .lock()
                                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                                state.last_error = Some(format!("stop read: {error}"));
                                break;
                            }
                        }
                    }
                    let generation = {
                        let mut state = shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        state.connected = false;
                        state.generation = state.generation.wrapping_add(1);
                        if state.last_error.is_none() {
                            state.last_error = Some("stop service disconnected".to_owned());
                        }
                        state.generation
                    };
                    if sender.send(UiEvent::StopWatchLost { generation }).is_err() {
                        return;
                    }
                }
                Err(error) => {
                    let mut state = shared
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    state.connected = false;
                    state.last_error = Some(error);
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    });
}

fn monitor_identity(monitor: &gtk::gdk::Monitor, index: u32) -> String {
    monitor
        .connector()
        .map(|value| value.to_string())
        .or_else(|| monitor.model().map(|value| value.to_string()))
        .unwrap_or_else(|| format!("monitor-{index}"))
}

fn draw_annotation(cr: &gtk::cairo::Context, annotation: &Annotation) {
    match annotation {
        Annotation::Point { x, y } => {
            cr.set_source_rgba(0.95, 0.62, 0.15, 0.95);
            cr.arc(*x, *y, DEFAULT_POINT_RADIUS, 0.0, std::f64::consts::TAU);
            let _ = cr.fill();
        }
        Annotation::Circle { x, y, radius } => {
            cr.set_source_rgba(0.20, 0.75, 0.95, 0.95);
            cr.set_line_width(3.0);
            cr.arc(*x, *y, *radius, 0.0, std::f64::consts::TAU);
            let _ = cr.stroke();
        }
        Annotation::Text { x, y, text, size } => {
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.95);
            cr.set_font_size(*size);
            cr.move_to(*x, *y);
            let _ = cr.show_text(text);
        }
        Annotation::Clear => {}
    }
}

fn redraw_all(windows: &Rc<RefCell<Vec<WindowEntry>>>) {
    for entry in windows.borrow().iter() {
        entry.area.queue_draw();
    }
}

fn install_transparent_css(display: &gtk::gdk::Display) {
    let provider = gtk::CssProvider::new();
    provider.load_from_data(
        "window.skynet-overlay { background: transparent; } \
         drawingarea { background: transparent; }",
    );
    gtk::style_context_add_provider_for_display(
        display,
        &provider,
        gtk::STYLE_PROVIDER_PRIORITY_APPLICATION,
    );
}

fn build_window(
    app: &gtk::Application,
    monitor: &gtk::gdk::Monitor,
    connector: String,
    ui: &Rc<RefCell<UiState>>,
) -> WindowEntry {
    let spec = SurfaceSpec::click_through_overlay();
    let window = gtk::Window::new();
    // Layer-shell MUST be initialized before realization.
    window.init_layer_shell();
    window.set_application(Some(app));
    window.set_decorated(false);
    window.set_resizable(false);
    window.set_title(Some(spec.namespace));
    window.add_css_class("skynet-overlay");
    window.set_layer(Layer::Overlay);
    window.set_namespace(Some(spec.namespace));
    window.set_keyboard_mode(KeyboardMode::None);
    window.set_exclusive_zone(spec.exclusive_zone);
    window.set_monitor(Some(monitor));
    for edge in [Edge::Top, Edge::Bottom, Edge::Left, Edge::Right] {
        window.set_anchor(edge, true);
    }
    window.set_margin(Edge::Top, 0);
    window.set_margin(Edge::Bottom, 0);
    window.set_margin(Edge::Left, 0);
    window.set_margin(Edge::Right, 0);
    window.set_focusable(false);

    let area = gtk::DrawingArea::new();
    area.set_hexpand(true);
    area.set_vexpand(true);
    area.set_can_target(false);
    area.set_can_focus(false);
    area.set_focusable(false);
    let ui_for_draw = ui.clone();
    let monitor_for_draw = monitor.clone();
    area.set_draw_func(move |_area, cr, _width, _height| {
        let (annotations, layout_coordinates) = {
            let mut state = ui_for_draw.borrow_mut();
            state.draw_calls = state.draw_calls.saturating_add(1);
            state.last_draw_primitives = state.overlay.annotations().len();
            (
                state.overlay.annotations().to_vec(),
                state.layout_coordinates,
            )
        };
        let _ = cr.save();
        if layout_coordinates {
            let rect = monitor_for_draw.geometry();
            cr.translate(-f64::from(rect.x()), -f64::from(rect.y()));
        }
        for annotation in annotations {
            draw_annotation(cr, &annotation);
        }
        let _ = cr.restore();
    });
    window.set_child(Some(&area));

    let input_region_empty = Rc::new(Cell::new(false));
    let window_for_realize = window.clone();
    let realized_empty = input_region_empty.clone();
    window.connect_realize(move |_widget| {
        if let Some(surface) = window_for_realize.surface() {
            let empty = gtk::cairo::Region::create();
            surface.set_input_region(Some(&empty));
            surface.set_opaque_region(Some(&empty));
            realized_empty.set(true);
        }
    });
    let window_for_map = window.clone();
    let mapped_empty = input_region_empty.clone();
    window.connect_map(move |_widget| {
        if let Some(surface) = window_for_map.surface() {
            let empty = gtk::cairo::Region::create();
            surface.set_input_region(Some(&empty));
            surface.set_opaque_region(Some(&empty));
            mapped_empty.set(true);
        }
    });
    window.present();
    WindowEntry {
        window,
        area,
        connector,
        input_region_empty,
    }
}

fn rebuild_windows(
    app: &gtk::Application,
    windows: &Rc<RefCell<Vec<WindowEntry>>>,
    ui: &Rc<RefCell<UiState>>,
) {
    let Some(display) = gtk::gdk::Display::default() else {
        return;
    };
    let model = display.monitors();
    let mut monitors = Vec::new();
    for index in 0..model.n_items() {
        let Some(item) = model.item(index) else {
            continue;
        };
        let Some(monitor) = item.downcast::<gtk::gdk::Monitor>().ok() else {
            continue;
        };
        let connector = monitor_identity(&monitor, index);
        monitors.push((connector, monitor));
    }
    if monitors.is_empty() {
        return;
    }
    let desired: Vec<String> = monitors
        .iter()
        .map(|(connector, _)| connector.clone())
        .collect();
    {
        let existing = windows.borrow();
        let current: Vec<String> = existing
            .iter()
            .map(|entry| entry.connector.clone())
            .collect();
        if existing.len() == monitors.len() && current == desired {
            return;
        }
    }
    let mut new_entries = Vec::with_capacity(monitors.len());
    for (connector, monitor) in &monitors {
        new_entries.push(build_window(app, monitor, connector.clone(), ui));
    }
    let old_entries = std::mem::replace(&mut *windows.borrow_mut(), new_entries);
    for entry in old_entries {
        entry.window.close();
    }
}

fn stop_watch_json(shared: &Arc<Mutex<StopWatchShared>>) -> Value {
    let state = shared
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    json!({
        "connected": state.connected,
        "last_error": state.last_error,
    })
}

fn build_status(
    ui: &UiState,
    windows: &Rc<RefCell<Vec<WindowEntry>>>,
    stop_watch: &Arc<Mutex<StopWatchShared>>,
) -> Value {
    let entries = windows.borrow();
    let monitors: Vec<String> = entries
        .iter()
        .map(|entry| entry.connector.clone())
        .collect();
    let watch = stop_watch_json(stop_watch);
    let first = entries.first();
    let layer = first
        .map(|entry| match entry.window.layer() {
            Layer::Background => "background",
            Layer::Bottom => "bottom",
            Layer::Top => "top",
            Layer::Overlay => "overlay",
            _ => "unknown",
        })
        .unwrap_or("uninitialized");
    let keyboard_mode = first
        .map(|entry| match entry.window.keyboard_mode() {
            KeyboardMode::None => "none",
            KeyboardMode::Exclusive => "exclusive",
            KeyboardMode::OnDemand => "on_demand",
            _ => "unknown",
        })
        .unwrap_or("uninitialized");
    let exclusive_zone = first
        .map(|entry| entry.window.exclusive_zone())
        .unwrap_or(-1);
    let namespace = first
        .and_then(|entry| entry.window.namespace())
        .map(|value| value.to_string())
        .unwrap_or_default();
    let layer_shell =
        !entries.is_empty() && entries.iter().all(|entry| entry.window.is_layer_window());
    let input_region_empty =
        !entries.is_empty() && entries.iter().all(|entry| entry.input_region_empty.get());
    json!({
        "ok": true,
        "role": "click_through_overlay",
        "namespace": namespace,
        "layer_shell": layer_shell,
        "layer": layer,
        "keyboard_mode": keyboard_mode,
        "input_region": if input_region_empty { "empty" } else { "not-empty" },
        "exclusive_zone": exclusive_zone,
        "interactive_widgets": false,
        "monitors": monitors,
        "windows": entries.len(),
        "annotations_count": ui.overlay.annotations().len(),
        "point_count": ui.overlay.point_count(),
        "circle_count": ui.overlay.circle_count(),
        "text_count": ui.overlay.text_count(),
        "revision": ui.overlay.revision(),
        "clear_count": ui.overlay.clear_count(),
        "stop_events": ui.stop_events,
        "stop_clear_count": ui.stop_clears,
        "last_stop_source": ui.last_stop_source,
        "last_stop_seq": ui.last_stop_seq,
        "draw_calls": ui.draw_calls,
        "last_draw_primitives": ui.last_draw_primitives,
        "stop_watch_connected": watch["connected"],
        "stop_watch": watch,
        "pid": std::process::id(),
    })
}

fn write_ready_file(path: &Path, socket: &Path, windows: &Rc<RefCell<Vec<WindowEntry>>>) {
    let entries = windows.borrow();
    let monitors: Vec<String> = entries
        .iter()
        .map(|entry| entry.connector.clone())
        .collect();
    let payload = json!({
        "ready": true,
        "pid": std::process::id(),
        "socket": socket,
        "namespace": OVERLAY_NAMESPACE,
        "windows": entries.len(),
        "monitors": monitors,
    });
    drop(entries);
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(mut bytes) = serde_json::to_vec(&payload) {
        bytes.push(b'\n');
        let _ = fs::write(path, bytes);
    }
}

fn unix_now_seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0)
}

fn target_fact_label(target: &skynet_overlay::confirm::ConfirmationTarget) -> String {
    match target.kind.as_str() {
        "window" => format!(
            "window {}",
            target.address.as_deref().unwrap_or("<unknown>")
        ),
        "monitor" => format!(
            "monitor {}",
            target.connector.as_deref().unwrap_or("<unknown>")
        ),
        other => other.to_owned(),
    }
}

fn surface_layer(layer: SurfaceLayer) -> Layer {
    match layer {
        SurfaceLayer::Overlay => Layer::Overlay,
        SurfaceLayer::Top => Layer::Top,
    }
}

fn surface_keyboard_mode(mode: KeyboardModeSpec) -> KeyboardMode {
    match mode {
        KeyboardModeSpec::None => KeyboardMode::None,
        KeyboardModeSpec::OnDemand => KeyboardMode::OnDemand,
        KeyboardModeSpec::Exclusive => KeyboardMode::Exclusive,
    }
}

fn confirmation_facts_label(card: &skynet_overlay::confirm::ConfirmationCard) -> String {
    format!(
        "Target: {}\naction: {}\nhash: {}\nobservation: {}\nexpires: {}",
        target_fact_label(&card.target),
        card.action_id,
        card.action_hash,
        card.observation_seq,
        card.expires_at,
    )
}

fn run_confirmation_surface(fd: RawFd) -> ExitCode {
    let mut surface = match PreconnectedSurface::from_raw_fd(fd) {
        Ok(surface) => surface,
        Err(error) => {
            eprintln!("skynet-overlay: confirmation descriptor: {error}");
            return ExitCode::from(1);
        }
    };
    let card = match surface.accept_open() {
        Ok(card) => card,
        Err(error) => {
            eprintln!("skynet-overlay: confirmation handshake: {error}");
            return ExitCode::from(1);
        }
    };
    let surface = Rc::new(RefCell::new(surface));
    let app = gtk::Application::builder()
        .application_id("dev.skynet.Confirmation")
        .flags(gtk::gio::ApplicationFlags::NON_UNIQUE)
        .build();
    let card_for_activate = card.clone();
    let surface_for_activate = surface.clone();
    app.connect_activate(move |app| {
        let spec = ConfirmationSurface::surface_spec();
        let window = gtk::Window::new();
        // Layer-shell MUST be initialized before realization.
        window.init_layer_shell();
        window.set_title(Some("SkyNet confirmation"));
        window.set_layer(surface_layer(spec.layer));
        window.set_namespace(Some(spec.namespace));
        window.set_keyboard_mode(surface_keyboard_mode(spec.keyboard_mode));
        window.set_exclusive_zone(spec.exclusive_zone);
        window.set_default_size(460, 220);
        let content = gtk::Box::new(gtk::Orientation::Vertical, 10);
        content.set_margin_top(16);
        content.set_margin_bottom(16);
        content.set_margin_start(16);
        content.set_margin_end(16);

        let summary = gtk::Label::new(Some(&card_for_activate.summary));
        summary.set_wrap(true);
        summary.set_wrap_mode(gtk::pango::WrapMode::WordChar);
        summary.set_xalign(0.0);
        let request = gtk::ScrolledWindow::builder()
            .hscrollbar_policy(gtk::PolicyType::Never)
            .max_content_height(180)
            .propagate_natural_height(true)
            .child(&summary)
            .build();
        content.append(&request);

        let facts = gtk::Label::new(Some(&confirmation_facts_label(&card_for_activate)));
        facts.set_wrap(true);
        facts.set_xalign(0.0);
        facts.set_selectable(false);
        let details = gtk::Expander::new(Some("Technical details"));
        details.set_child(Some(&facts));
        content.append(&details);

        let keyboard = gtk::Label::new(Some(
            "Tab moves between controls. Esc denies. This request expires automatically.",
        ));
        keyboard.set_wrap(true);
        keyboard.set_xalign(0.0);
        content.append(&keyboard);

        let spacer = gtk::Box::new(gtk::Orientation::Vertical, 0);
        spacer.set_vexpand(true);
        content.append(&spacer);

        let buttons = gtk::Box::new(gtk::Orientation::Horizontal, 8);
        buttons.set_halign(gtk::Align::End);
        let deny = gtk::Button::with_label("Deny");
        let approve = gtk::Button::with_label("Approve");
        // Fixed minimum geometry keeps pointer targets deterministic for the
        // real-surface end-to-end test and matches the touch/accessibility
        // target size. Neither button is a default action.
        deny.set_size_request(96, 40);
        approve.set_size_request(96, 40);
        deny.set_focusable(true);
        approve.set_focusable(true);
        buttons.append(&deny);
        buttons.append(&approve);
        content.append(&buttons);
        window.set_child(Some(&content));

        // Initial keyboard focus is safely on Deny: plain Enter denies; Tab
        // moves to Approve for an explicit keyboard approval.
        let deny_for_map = deny.clone();
        window.connect_map(move |_| {
            deny_for_map.grab_focus();
        });

        let surface_for_deny = surface_for_activate.clone();
        let window_for_deny = window.clone();
        let app_for_deny = app.clone();
        deny.connect_clicked(move |_| {
            send_confirmation_decision(
                &surface_for_deny,
                ConfirmationDecision::Deny,
                "deny",
                false,
            );
            window_for_deny.close();
            app_for_deny.quit();
        });
        let surface_for_approve = surface_for_activate.clone();
        let window_for_approve = window.clone();
        let app_for_approve = app.clone();
        approve.connect_clicked(move |_| {
            send_confirmation_decision(
                &surface_for_approve,
                ConfirmationDecision::Approve,
                "approve",
                false,
            );
            window_for_approve.close();
            app_for_approve.quit();
        });

        let surface_for_close = surface_for_activate.clone();
        let app_for_close = app.clone();
        window.connect_close_request(move |_| {
            send_confirmation_decision(
                &surface_for_close,
                ConfirmationDecision::Deny,
                "close",
                true,
            );
            app_for_close.quit();
            gtk::glib::Propagation::Proceed
        });

        let surface_for_escape = surface_for_activate.clone();
        let window_for_escape = window.clone();
        let app_for_escape = app.clone();
        let key_controller = gtk::EventControllerKey::new();
        key_controller.connect_key_pressed(move |_controller, keyval, _keycode, _state| {
            if keyval == gtk::gdk::Key::Escape {
                send_confirmation_decision(
                    &surface_for_escape,
                    ConfirmationDecision::Deny,
                    "escape",
                    true,
                );
                window_for_escape.close();
                app_for_escape.quit();
                gtk::glib::Propagation::Stop
            } else {
                gtk::glib::Propagation::Proceed
            }
        });
        window.add_controller(key_controller);

        let remaining = card_for_activate
            .expires_at
            .saturating_sub(unix_now_seconds());
        let timeout_seconds = u32::try_from(remaining.max(1)).unwrap_or(u32::MAX);
        let surface_for_timeout = surface_for_activate.clone();
        let window_for_timeout = window.clone();
        let app_for_timeout = app.clone();
        gtk::glib::timeout_add_seconds_local_once(timeout_seconds, move || {
            send_confirmation_decision(
                &surface_for_timeout,
                ConfirmationDecision::Deny,
                "timeout",
                true,
            );
            window_for_timeout.close();
            app_for_timeout.quit();
        });

        window.set_application(Some(app));
        window.present();
    });
    app.run_with_args(&["skynet-overlay-confirm"]);
    ExitCode::SUCCESS
}

fn main() -> ExitCode {
    if std::env::args().nth(1).as_deref() == Some("--assistant") {
        return assistant::run();
    }
    let options = match parse_options() {
        Ok(options) => options,
        Err(message) => {
            if message.is_empty() {
                return ExitCode::from(2);
            }
            return usage(message);
        }
    };
    if let Some(fd) = options.confirm_fd {
        return run_confirmation_surface(fd);
    }
    let socket_path = options.socket.expect("socket path resolved");
    let listener = match bind_control_listener(&socket_path) {
        Ok(listener) => listener,
        Err(error) => {
            eprintln!("skynet-overlay: {error}");
            return ExitCode::from(1);
        }
    };
    let (sender, receiver): (Sender<UiEvent>, Receiver<UiEvent>) = mpsc::channel();
    spawn_control_thread(listener, sender.clone());
    let stop_watch = Arc::new(Mutex::new(StopWatchShared::default()));
    if let Some(stop_socket) = options.stop_socket.clone() {
        spawn_stop_watcher(stop_socket, sender, stop_watch.clone());
    }

    let ui = Rc::new(RefCell::new(UiState::default()));
    let windows: Rc<RefCell<Vec<WindowEntry>>> = Rc::new(RefCell::new(Vec::new()));
    let app = gtk::Application::builder()
        .application_id("dev.skynet.Overlay")
        .flags(gtk::gio::ApplicationFlags::NON_UNIQUE)
        .build();

    let ui_for_activate = ui.clone();
    let windows_for_activate = windows.clone();
    let watch_for_activate = stop_watch.clone();
    let receiver = Rc::new(RefCell::new(receiver));
    let socket_for_activate = socket_path.clone();
    let ready_for_activate = options.ready_file.clone();
    app.connect_activate(move |app| {
        let Some(display) = gtk::gdk::Display::default() else {
            eprintln!("skynet-overlay: no GDK display");
            return;
        };
        install_transparent_css(&display);
        rebuild_windows(app, &windows_for_activate, &ui_for_activate);
        let model = display.monitors();
        let app_for_monitors = app.clone();
        let windows_for_monitors = windows_for_activate.clone();
        let ui_for_monitors = ui_for_activate.clone();
        model.connect_items_changed(move |_, _, _, _| {
            rebuild_windows(&app_for_monitors, &windows_for_monitors, &ui_for_monitors);
        });
        if let Some(ready_path) = ready_for_activate.as_deref() {
            write_ready_file(ready_path, &socket_for_activate, &windows_for_activate);
        }

        let app_for_events = app.clone();
        let ui_for_events = ui_for_activate.clone();
        let windows_for_events = windows_for_activate.clone();
        let watch_for_events = watch_for_activate.clone();
        let receiver_for_events = receiver.clone();
        gtk::glib::timeout_add_local(Duration::from_millis(5), move || {
            loop {
                let event = receiver_for_events.borrow().try_recv();
                let Ok(event) = event else {
                    break;
                };
                match event {
                    UiEvent::Control { parsed, reply } => match parsed {
                        Ok(OverlayCommand::Annotate { annotation, layout_coordinates }) => {
                            let stop_connected = watch_for_events
                                .lock()
                                .unwrap_or_else(|poisoned| poisoned.into_inner())
                                .connected;
                            if !stop_connected {
                                let _ = reply.send(json!({
                                    "ok": false,
                                    "command": "annotate",
                                    "error": "stop_unavailable",
                                }));
                                continue;
                            }
                            let applied = {
                                let mut state = ui_for_events.borrow_mut();
                                if state.layout_coordinates != layout_coordinates {
                                    state.overlay.clear();
                                    state.layout_coordinates = layout_coordinates;
                                }
                                state.overlay.apply(annotation)
                            };
                            let response = match applied {
                                Ok(()) => {
                                    redraw_all(&windows_for_events);
                                    json!({
                                        "ok": true,
                                        "command": "annotate",
                                        "annotations_count": ui_for_events.borrow().overlay.annotations().len(),
                                    })
                                }
                                Err(error) => json!({
                                    "ok": false,
                                    "command": "annotate",
                                    "error": error.to_string(),
                                }),
                            };
                            let _ = reply.send(response);
                        }
                        Ok(OverlayCommand::Clear) => {
                            ui_for_events.borrow_mut().overlay.clear();
                            redraw_all(&windows_for_events);
                            let _ = reply.send(json!({
                                "ok": true,
                                "command": "clear",
                                "annotations_count": 0,
                            }));
                        }
                        Ok(OverlayCommand::Status) => {
                            let status = {
                                let state = ui_for_events.borrow();
                                build_status(&state, &windows_for_events, &watch_for_events)
                            };
                            let _ = reply.send(status);
                        }
                        Ok(OverlayCommand::Quit) => {
                            let _ = reply.send(json!({
                                "ok": true,
                                "command": "quit",
                                "pid": std::process::id(),
                            }));
                            let app_quit = app_for_events.clone();
                            gtk::glib::timeout_add_local_once(
                                Duration::from_millis(20),
                                move || app_quit.quit(),
                            );
                        }
                        Err(error) => {
                            let _ = reply.send(json!({
                                "ok": false,
                                "error": error,
                            }));
                        }
                    },
                    UiEvent::Stop { source, seq } => {
                        {
                            let mut state = ui_for_events.borrow_mut();
                            state.overlay.clear();
                            state.stop_events = state.stop_events.saturating_add(1);
                            state.stop_clears = state.stop_clears.saturating_add(1);
                            state.last_stop_source = Some(source);
                            state.last_stop_seq = Some(seq);
                        }
                        redraw_all(&windows_for_events);
                    }
                    UiEvent::StopWatchLost { generation } => {
                        let stale = {
                            let watch = watch_for_events
                                .lock()
                                .unwrap_or_else(|poisoned| poisoned.into_inner());
                            watch.connected || watch.generation != generation
                        };
                        if !stale {
                            ui_for_events.borrow_mut().overlay.clear();
                            redraw_all(&windows_for_events);
                        }
                    }
                }
            }
            gtk::glib::ControlFlow::Continue
        });
    });

    app.run_with_args(&["skynet-overlay"]);
    let _ = fs::remove_file(&socket_path);
    ExitCode::SUCCESS
}

fn send_confirmation_decision(
    surface: &Rc<RefCell<PreconnectedSurface>>,
    decision: ConfirmationDecision,
    label: &str,
    ignore_terminal: bool,
) {
    let outcome = {
        let mut guard = surface.borrow_mut();
        guard.decide(decision)
    };
    match outcome {
        Ok(()) => {}
        Err(ConfirmationSurfaceError::AlreadyResolved | ConfirmationSurfaceError::Expired)
            if ignore_terminal => {}
        Err(error) => {
            eprintln!("skynet-overlay: confirmation {label}: {error}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use skynet_overlay::confirm::{ConfirmationCard, ConfirmationTarget};

    #[test]
    fn confirmation_facts_include_action_hash_and_spec_maps_layer_shell() {
        let hash = "0123456789abcdef".repeat(4);
        let card = ConfirmationCard {
            action_id: "act-1".to_owned(),
            action_hash: hash.clone(),
            target: ConfirmationTarget {
                kind: "window".to_owned(),
                address: Some("0xabc".to_owned()),
                connector: None,
                observation_seq: 42,
            },
            observation_seq: 42,
            expires_at: 1_800_000_000,
            summary: "confirm click".to_owned(),
        };
        let label = confirmation_facts_label(&card);
        assert!(
            label.contains(&hash),
            "facts label must include action_hash"
        );
        assert!(label.contains("window 0xabc"));
        assert!(label.contains("act-1"));
        assert!(label.contains("42"));
        assert!(label.contains("1800000000"));

        let spec = ConfirmationSurface::surface_spec();
        assert_eq!(spec.namespace, "skynet-confirmation");
        assert_eq!(surface_layer(spec.layer), Layer::Top);
        assert_eq!(
            surface_keyboard_mode(spec.keyboard_mode),
            KeyboardMode::OnDemand
        );
        assert_eq!(spec.exclusive_zone, 0);
        assert!(!spec.full_output_anchors);
        assert!(!spec.empty_input_region);
    }
}
