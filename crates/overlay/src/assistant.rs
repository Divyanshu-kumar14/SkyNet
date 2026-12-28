mod audio;
mod ipc;

use std::cell::{Cell, RefCell};
use std::net::Shutdown;
use std::os::unix::net::UnixStream;
use std::process::{Child, ExitCode};
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use gtk::prelude::*;
use gtk4 as gtk;
use gtk4_layer_shell::{Edge, KeyboardMode, Layer, LayerShell};
use serde_json::{Value, json};

use audio::{Microphone, Transcript};
use ipc::{Latest, agent_frame, open, result};

type Watch = Result<(u64, u64, Value), String>;
const CALL_TIMEOUT: Duration = Duration::from_secs(5);

pub fn run() -> ExitCode {
    let app = gtk::Application::builder()
        .application_id("dev.skynet.Assistant")
        .build();
    app.connect_activate(|app| {
        if let Some(window) = app
            .windows()
            .into_iter()
            .find(|window| window.title().as_deref() == Some("SkyNet Assistant"))
        {
            window.present();
        } else {
            Panel::build(app);
        }
    });
    ExitCode::from(app.run_with_args(&["skynet-overlay"]).get())
}

fn label(text: &str) -> gtk::Label {
    let label = gtk::Label::new(Some(text));
    label.set_xalign(0.0);
    label.set_wrap(true);
    label
}

fn heading(text: &str) -> gtk::Label {
    let label = label(text);
    label.add_css_class("heading");
    label
}

fn entry(placeholder: &str, limit: i32) -> gtk::Entry {
    let entry = gtk::Entry::new();
    entry.set_placeholder_text(Some(placeholder));
    entry.set_max_length(limit);
    entry.set_hexpand(true);
    entry
}

fn button(text: &str, row: &gtk::Box) -> gtk::Button {
    let button = gtk::Button::with_label(text);
    row.append(&button);
    button
}

fn scroller(child: &impl IsA<gtk::Widget>, height: i32) -> gtk::ScrolledWindow {
    gtk::ScrolledWindow::builder()
        .child(child)
        .hscrollbar_policy(gtk::PolicyType::Never)
        .min_content_height(height)
        .build()
}

struct TaskRow {
    id: String,
    revision: u64,
    widget: gtk::Box,
    state: gtk::Label,
    cancel: gtk::Button,
    revise: gtk::Button,
    pause: gtk::Button,
    pause_op: Option<&'static str>,
    plan_revision: Option<u64>,
}

struct ListeningBar {
    window: gtk::ApplicationWindow,
    mute: gtk::Button,
    progress: gtk::Label,
}

#[derive(Default)]
struct Turn {
    socket: Option<UnixStream>,
    prompt: String,
    text: String,
    route: String,
    prepared_instruction: Option<String>,
    queued_msg: Option<String>,
    needs_unmap: bool,
    dirty: bool,
    done: bool,
    cancelled: bool,
    error: Option<String>,
    voice: bool,
    voice_sequence: u64,
}

impl Turn {
    fn cancel(&mut self) {
        self.cancelled = true;
        if let Some(socket) = self.socket.take() {
            let _ = socket.shutdown(Shutdown::Both);
        }
    }
}

struct Preferences {
    memory: gtk::CheckButton,
    retention: gtk::SpinButton,
    background: gtk::SpinButton,
    model: gtk::Entry,
    proactive: gtk::CheckButton,
    notifications: gtk::CheckButton,
}

impl Preferences {
    fn update(&self, settings: &Value) {
        self.memory
            .set_active(settings["memory"]["enabled"] == true);
        self.retention.set_value(
            settings["memory"]["retention_days"]
                .as_f64()
                .unwrap_or(30.0),
        );
        self.background
            .set_value(settings["background_queue_limit"].as_f64().unwrap_or(16.0));
        self.model
            .set_text(settings["model_id"].as_str().unwrap_or_default());
        self.proactive.set_active(settings["proactive"] == true);
        self.notifications
            .set_active(settings["notifications"] == true);
    }
}

struct Panel {
    window: gtk::ApplicationWindow,
    status: gtk::Label,
    resources: gtk::Label,
    notice: gtk::Label,
    input: gtk::Entry,
    ask: gtk::Button,
    execute: gtk::Button,
    observation: gtk::Button,
    resume: gtk::Button,
    reset_session: gtk::Button,
    orphan_session_id: RefCell<Option<String>>,
    history: RefCell<Vec<(String, String)>>,
    mic: gtk::Button,
    voice_tts: gtk::CheckButton,
    voice_state: gtk::Label,
    transcript: gtk::Label,
    use_transcript: gtk::Button,
    device: gtk::Entry,
    response: gtk::Label,
    speak: gtk::Button,
    end_response: gtk::Button,
    tasks: gtk::Box,
    rows: RefCell<Vec<TaskRow>>,
    watch: Latest<Watch>,
    cursor: Cell<(u64, u64)>,
    connected: Cell<bool>,
    daemon_available: Cell<bool>,
    model_available: Cell<bool>,
    stopped: Cell<bool>,
    observation_enabled: Cell<bool>,
    control: Latest<(String, Result<Value, String>)>,
    control_busy: Cell<bool>,
    stop_result: Latest<Result<(), String>>,
    stop_pending: Cell<bool>,
    stop_signal: Arc<AtomicBool>,
    stop_latched: Cell<bool>,
    turn: RefCell<Arc<Mutex<Turn>>>,
    voice: RefCell<Option<Microphone>>,
    listening_bar: RefCell<Option<ListeningBar>>,
    task_progress: RefCell<String>,
    voice_events: RefCell<Latest<Transcript>>,
    final_text: RefCell<String>,
    voice_final_sequence: Cell<u64>,
    playback: RefCell<Option<Child>>,
    settings: Preferences,
    settings_panel: gtk::Revealer,
    settings_body: gtk::Box,
}

impl Panel {
    fn build(app: &gtk::Application) {
        let window = gtk::ApplicationWindow::builder()
            .application(app)
            .title("SkyNet Assistant")
            .default_width(440)
            .default_height(510)
            .build();
        if gtk4_layer_shell::is_supported() {
            window.init_layer_shell();
            window.set_namespace(Some("skynet-assistant"));
            window.set_layer(Layer::Overlay);
            window.set_anchor(Edge::Top, true);
            window.set_anchor(Edge::Right, true);
            window.set_margin(Edge::Top, 18);
            window.set_margin(Edge::Right, 18);
            // Use OnDemand rather than Exclusive so the overlay never locks keyboard
            // input away from the rest of the desktop or stalls focus recovery.
            window.set_keyboard_mode(KeyboardMode::OnDemand);
            window.set_exclusive_zone(0);
            window.add_css_class("background");
        }

        let body = gtk::Box::new(gtk::Orientation::Vertical, 9);
        body.set_margin_top(14);
        body.set_margin_bottom(14);
        body.set_margin_start(16);
        body.set_margin_end(16);
        let top = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        let title = heading("SkyNet");
        title.add_css_class("title-2");
        title.set_hexpand(true);
        top.append(&title);
        let settings_button = button("Settings", &top);
        let close = button("Close", &top);
        body.append(&top);

        let status = label("Connecting to the runtime");
        status.add_css_class("heading");
        let resources = label("");
        resources.add_css_class("dim-label");
        let notice = label("");
        notice.set_visible(false);
        body.append(&status);
        body.append(&resources);
        body.append(&notice);

        let controls = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        let mic = button("Start voice chat", &controls);
        mic.set_tooltip_text(Some(
            "Stream spoken questions as read-only chat. Use Run task to act.",
        ));
        let observation = button("Observation off", &controls);
        let stop = button("Emergency stop", &controls);
        stop.add_css_class("destructive-action");
        body.append(&controls);
        let resume = gtk::Button::with_label("Resume runtime");
        resume.set_halign(gtk::Align::Start);
        resume.set_visible(false);
        body.append(&resume);
        let reset_session = gtk::Button::with_label("Reset orphaned session");
        reset_session.set_halign(gtk::Align::Start);
        reset_session.set_visible(false);
        body.append(&reset_session);

        let voice_state = label("Microphone off");
        let voice_tts = gtk::CheckButton::with_label("Spoken replies (experimental)");
        body.append(&voice_tts);
        let transcript = label("");
        transcript.set_selectable(true);
        transcript.set_lines(3);
        transcript.set_ellipsize(gtk::pango::EllipsizeMode::End);
        transcript.set_visible(false);
        body.append(&voice_state);
        body.append(&transcript);
        let use_transcript = gtk::Button::with_label("Use transcript");
        use_transcript.set_halign(gtk::Align::Start);
        use_transcript.set_visible(false);
        body.append(&use_transcript);

        let (settings_panel, settings_body, settings, device, apply) = Self::build_settings();
        body.append(&settings_panel);

        let input = entry("Ask anything, or /do /bg…", 2000);
        let prompt = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        prompt.append(&input);
        let ask = button("Send", &prompt);
        ask.add_css_class("suggested-action");
        let execute = button("Run task", &prompt);
        execute.set_tooltip_text(Some("Force desktop task execution (/do)"));
        body.append(&prompt);

        let response = label("");
        response.set_selectable(true);
        response.set_valign(gtk::Align::Start);
        let response_scroll = scroller(&response, 64);
        response_scroll.set_max_content_height(132);
        response_scroll.set_propagate_natural_height(true);
        body.append(&response_scroll);
        let reply_actions = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        let end_response = button("Stop response", &reply_actions);
        let speak = button("Read aloud", &reply_actions);
        end_response.set_sensitive(false);
        body.append(&reply_actions);

        body.append(&heading("Tasks"));
        let tasks = gtk::Box::new(gtk::Orientation::Vertical, 4);
        let task_scroll = scroller(&tasks, 74);
        task_scroll.set_max_content_height(170);
        task_scroll.set_propagate_natural_height(true);
        body.append(&task_scroll);

        window.set_child(Some(&scroller(&body, 1)));

        let state = Rc::new(Self {
            window,
            status,
            resources,
            notice,
            input,
            ask,
            execute,
            observation,
            resume,
            reset_session,
            orphan_session_id: RefCell::new(None),
            history: RefCell::new(Vec::new()),
            mic,
            voice_tts,
            voice_state,
            transcript,
            use_transcript,
            device,
            response,
            speak,
            end_response,
            tasks,
            rows: RefCell::new(Vec::new()),
            watch: Latest::default(),
            cursor: Cell::new((0, 0)),
            connected: Cell::new(false),
            daemon_available: Cell::new(false),
            model_available: Cell::new(false),
            stopped: Cell::new(false),
            observation_enabled: Cell::new(false),
            control: Latest::default(),
            control_busy: Cell::new(false),
            stop_result: Latest::default(),
            stop_pending: Cell::new(false),
            stop_signal: Arc::default(),
            stop_latched: Cell::new(false),
            turn: RefCell::default(),
            voice: RefCell::default(),
            listening_bar: RefCell::default(),
            task_progress: RefCell::default(),
            voice_events: RefCell::default(),
            final_text: RefCell::default(),
            voice_final_sequence: Cell::new(0),
            playback: RefCell::default(),
            settings,
            settings_panel,
            settings_body,
        });
        state.bind(close, settings_button, stop, apply);
        state.sensitivity();
        ipc::watch(state.watch.clone());
        ipc::watch_stop(state.stop_signal.clone());
        state.window.present();
        state.input.grab_focus();
        trace_frame(&state.window, "mapped");
        state.poll(50);
    }

    fn poll(self: Rc<Self>, delay_ms: u64) {
        gtk::glib::timeout_add_local_once(Duration::from_millis(delay_ms), move || {
            if self.window.application().is_some() {
                self.update();
                let active = self.end_response.is_sensitive()
                    || self.voice.borrow().is_some()
                    || self.playback.borrow().is_some()
                    || self.stop_pending.get()
                    || self.control_busy.get();
                self.poll(if active { 50 } else { 125 });
            }
        });
    }

    fn build_settings() -> (
        gtk::Revealer,
        gtk::Box,
        Preferences,
        gtk::Entry,
        [gtk::Button; 4],
    ) {
        let content = gtk::Box::new(gtk::Orientation::Vertical, 6);
        let reveal = gtk::Revealer::builder()
            .child(&content)
            .transition_duration(140)
            .build();
        content.append(&heading("Settings"));
        let device = entry("PipeWire node name or ID (optional)", 256);
        content.append(&label("Microphone input · leave blank for system default"));
        content.append(&device);
        content.append(&label("Observation controls background screen monitoring. Running a task may inspect its target window."));
        let fields = gtk::Box::new(gtk::Orientation::Vertical, 6);
        content.append(&fields);
        fields.append(&label("Operation mode · Local"));
        let cloud = gtk::CheckButton::with_label("Authorized cloud");
        cloud.set_sensitive(false);
        fields.append(&cloud);
        fields.append(&label(
            "Cloud requires a separate broker and reviewed session consent.",
        ));
        let memory = gtk::CheckButton::with_label("Enable contextual memory");
        fields.append(&memory);
        let retention = gtk::SpinButton::with_range(1.0, 365.0, 1.0);
        let background = gtk::SpinButton::with_range(1.0, 16.0, 1.0);
        let model = entry("Pinned model ID", 128);
        let mut apply = Vec::new();
        for (description, field, action) in [
            (
                "Retention days",
                retention.upcast_ref::<gtk::Widget>(),
                "Apply memory",
            ),
            (
                "Background queue limit",
                background.upcast_ref(),
                "Apply limit",
            ),
            (
                "Local model ID (match the model server)",
                model.upcast_ref(),
                "Apply model",
            ),
        ] {
            let caption = label(description);
            caption.set_mnemonic_widget(Some(field));
            fields.append(&caption);
            let row = gtk::Box::new(gtk::Orientation::Horizontal, 6);
            row.append(field);
            apply.push(button(action, &row));
            fields.append(&row);
        }
        let proactive = gtk::CheckButton::with_label("Enable configured proactive assistance");
        let notifications =
            gtk::CheckButton::with_label("Show desktop notifications for proactive notices");
        fields.append(&proactive);
        fields.append(&notifications);
        let apply_proactive = gtk::Button::with_label("Apply proactive settings");
        fields.append(&apply_proactive);
        apply.push(apply_proactive);
        fields.set_sensitive(false);
        (
            reveal,
            fields,
            Preferences {
                memory,
                retention,
                background,
                model,
                proactive,
                notifications,
            },
            device,
            apply.try_into().unwrap(),
        )
    }

    fn bind(
        self: &Rc<Self>,
        close: gtk::Button,
        settings: gtk::Button,
        stop: gtk::Button,
        [memory, background, model, proactive]: [gtk::Button; 4],
    ) {
        let connect = |button: &gtk::Button, handler: fn(&Panel)| {
            let weak = Rc::downgrade(self);
            button.connect_clicked(move |_| {
                if let Some(panel) = weak.upgrade() {
                    handler(&panel);
                }
            });
        };
        connect(&close, |panel| panel.window.close());
        connect(&stop, Self::emergency_stop);
        connect(&self.resume, |panel| {
            panel.request("agent.resume", json!({}), true)
        });
        connect(&self.reset_session, Self::reset_orphaned_session);
        connect(&self.observation, |panel| {
            let mode = if panel.observation_enabled.get() {
                "disable"
            } else {
                "enable"
            };
            panel.request("agent.perception", json!({"mode": mode}), true);
        });
        connect(&self.ask, Self::ask);
        connect(&self.execute, Self::execute);
        connect(&self.end_response, |panel| {
            panel.turn.borrow().lock().unwrap().cancel();
            panel.stop_audio();
            panel.sensitivity();
        });
        connect(&self.mic, Self::toggle_microphone);
        connect(&self.use_transcript, |panel| {
            panel.input.set_text(&panel.final_text.borrow());
            panel.input.grab_focus();
        });
        connect(&self.speak, Self::speak);
        connect(&settings, |panel| {
            let show = !panel.settings_panel.reveals_child();
            panel.settings_panel.set_reveal_child(show);
            if show {
                panel.settings_body.set_sensitive(false);
                panel.request("agent.desktop_settings", json!({}), true);
            }
        });
        connect(&memory, |panel| {
            panel.request(
                "agent.desktop_settings",
                json!({
                    "memory": panel.settings.memory.is_active(),
                    "retention_days": panel.settings.retention.value_as_int(),
                }),
                true,
            )
        });
        connect(&background, |panel| {
            panel.request(
                "agent.desktop_settings",
                json!({
                    "background_queue_limit": panel.settings.background.value_as_int(),
                }),
                true,
            )
        });
        connect(&model, |panel| {
            panel.request(
                "agent.desktop_settings",
                json!({
                    "model_id": panel.settings.model.text().as_str().trim(),
                }),
                true,
            )
        });
        connect(&proactive, |panel| {
            panel.request(
                "agent.desktop_settings",
                json!({
                    "enabled": panel.settings.proactive.is_active(),
                    "desktop": panel.settings.notifications.is_active(),
                }),
                true,
            )
        });

        let keys = gtk::EventControllerKey::new();
        keys.set_propagation_phase(gtk::PropagationPhase::Capture);
        let window = self.window.downgrade();
        keys.connect_key_pressed(move |_, key, _, _| {
            if key == gtk::gdk::Key::Escape
                && let Some(window) = window.upgrade()
            {
                window.close();
                return gtk::glib::Propagation::Stop;
            }
            gtk::glib::Propagation::Proceed
        });
        self.window.add_controller(keys);
        let weak = Rc::downgrade(self);
        self.input.connect_activate(move |_| {
            if let Some(panel) = weak.upgrade()
                && panel.ask.is_sensitive()
            {
                panel.ask();
            }
        });
        let weak = Rc::downgrade(self);
        self.window.connect_hide(move |_| {
            if let Some(panel) = weak.upgrade() {
                let compact = panel
                    .voice
                    .borrow()
                    .as_ref()
                    .is_some_and(Microphone::enabled)
                    && panel.window.is_layer_window();
                let current = panel.turn.borrow();
                let mut turn = current.lock().unwrap();
                if !compact || !turn.voice {
                    turn.cancel();
                }
                drop(turn);
                drop(current);
                if compact {
                    panel.show_listening_bar();
                } else {
                    panel.stop_audio();
                }
            }
        });
        let weak = Rc::downgrade(self);
        self.window.connect_show(move |_| {
            if let Some(panel) = weak.upgrade() {
                if let Some(bar) = panel.listening_bar.borrow().as_ref() {
                    bar.window.hide();
                }
                trace_button(&panel.window, &panel.mic, "microphone-center");
            }
        });
    }

    fn show_listening_bar(self: &Rc<Self>) {
        if let Some(bar) = self.listening_bar.borrow().as_ref() {
            bar.window.present();
            trace_button(&bar.window, &bar.mute, "listening-mute-center");
            return;
        }
        let Some(app) = self.window.application() else {
            self.mute();
            return;
        };
        let window = gtk::ApplicationWindow::builder()
            .application(&app)
            .title("SkyNet Listening")
            .build();
        window.init_layer_shell();
        window.set_namespace(Some("skynet-listening"));
        window.set_layer(Layer::Overlay);
        window.set_anchor(Edge::Top, true);
        window.set_anchor(Edge::Right, true);
        window.set_margin(Edge::Top, 18);
        window.set_margin(Edge::Right, 18);
        window.set_keyboard_mode(KeyboardMode::None);
        window.set_exclusive_zone(0);
        let body = gtk::Box::new(gtk::Orientation::Vertical, 4);
        body.set_margin_top(8);
        body.set_margin_bottom(8);
        body.set_margin_start(10);
        body.set_margin_end(10);
        let actions = gtk::Box::new(gtk::Orientation::Horizontal, 6);
        let state = label("");
        self.voice_state
            .bind_property("label", &state, "label")
            .sync_create()
            .build();
        body.append(&state);
        let transcript = label("");
        transcript.add_css_class("dim-label");
        transcript.set_max_width_chars(48);
        transcript.set_lines(3);
        transcript.set_ellipsize(gtk::pango::EllipsizeMode::End);
        self.transcript
            .bind_property("label", &transcript, "label")
            .sync_create()
            .build();
        self.transcript
            .bind_property("visible", &transcript, "visible")
            .sync_create()
            .build();
        body.append(&transcript);
        let response = label("");
        response.set_max_width_chars(48);
        response.set_selectable(true);
        self.response
            .bind_property("label", &response, "label")
            .sync_create()
            .build();
        let response_scroll = scroller(&response, 0);
        response_scroll.set_max_content_height(160);
        response_scroll.set_propagate_natural_height(true);
        body.append(&response_scroll);
        let progress = label(&self.task_progress.borrow());
        progress.set_max_width_chars(42);
        progress.set_visible(!progress.text().is_empty());
        body.append(&progress);
        let open = button("Open SkyNet", &actions);
        let mute = button("Mute", &actions);
        let stop = button("Emergency stop", &actions);
        stop.add_css_class("destructive-action");
        body.append(&actions);
        window.set_child(Some(&body));
        let weak = Rc::downgrade(self);
        open.connect_clicked(move |_| {
            if let Some(panel) = weak.upgrade() {
                panel.window.present();
            }
        });
        let weak = Rc::downgrade(self);
        mute.connect_clicked(move |_| {
            if let Some(panel) = weak.upgrade() {
                panel.mute();
            }
        });
        let weak = Rc::downgrade(self);
        stop.connect_clicked(move |_| {
            if let Some(panel) = weak.upgrade() {
                panel.emergency_stop();
            }
        });
        let weak = Rc::downgrade(self);
        window.connect_close_request(move |_| {
            if let Some(panel) = weak.upgrade() {
                panel.mute();
            }
            gtk::glib::Propagation::Stop
        });
        *self.listening_bar.borrow_mut() = Some(ListeningBar {
            window: window.clone(),
            mute,
            progress,
        });
        self.sensitivity();
        window.present();
        if let Some(bar) = self.listening_bar.borrow().as_ref() {
            trace_button(&window, &bar.mute, "listening-mute-center");
        }
    }

    fn message(&self, message: &str) {
        self.notice.set_label(message);
        self.notice.set_visible(!message.is_empty());
    }

    fn request(&self, op: &'static str, payload: Value, control: bool) {
        if self.control_busy.replace(true) {
            self.message("A runtime request is already in progress.");
            return;
        }
        self.sensitivity();
        let latest = self.control.clone();
        thread::spawn(move || {
            // Unmap the panel before asking the daemon to inspect the focused window.
            if matches!(op, "agent.submit" | "agent.modify" | "agent.resume_task") {
                thread::sleep(Duration::from_millis(180));
            }
            let reply = open(op, payload, control, CALL_TIMEOUT)
                .and_then(|mut conn| agent_frame(&mut conn))
                .map_err(|error| error.to_string())
                .and_then(result);
            *latest.lock().unwrap() = Some((op.to_owned(), reply));
        });
    }

    fn reset_orphaned_session(&self) {
        let Some(session_id) = self.orphan_session_id.borrow().clone() else {
            return;
        };
        if self.control_busy.replace(true) {
            self.message("A runtime request is already in progress.");
            return;
        }
        self.message("Resetting orphaned daemon session…");
        self.sensitivity();
        let latest = self.control.clone();
        thread::spawn(move || {
            let run = || -> Result<Value, String> {
                let path = crate::default_socket()
                    .map_err(|error| error.to_string())?
                    .with_file_name("control.sock");
                let mut conn = ipc::connect(&path, CALL_TIMEOUT).map_err(|e| e.to_string())?;
                use std::io::Write;
                writeln!(conn.get_mut(), "end-session {session_id}").map_err(|e| e.to_string())?;
                let ended = ipc::frame(&mut conn).map_err(|e| e.to_string())?;
                if ended["ok"] != true {
                    return Err(ended["error"]
                        .as_str()
                        .unwrap_or("end-session failed")
                        .to_owned());
                }
                let mut auth_conn = ipc::connect(&path, CALL_TIMEOUT).map_err(|e| e.to_string())?;
                writeln!(auth_conn.get_mut(), "authorize-start").map_err(|e| e.to_string())?;
                let authed = ipc::frame(&mut auth_conn).map_err(|e| e.to_string())?;
                if authed["ok"] != true {
                    return Err(authed["error"]
                        .as_str()
                        .unwrap_or("authorize-start failed")
                        .to_owned());
                }
                Ok(authed)
            };
            *latest.lock().unwrap() = Some(("reset_session".to_owned(), run()));
        });
    }

    fn execute(&self) {
        let instruction = self.input.text().trim().to_owned();
        if instruction.is_empty() || self.control_busy.get() {
            return;
        }
        self.window.hide();
        self.request("agent.submit", json!({"instruction": instruction}), false);
    }

    fn revise_task(&self, task_id: &str) {
        let instruction = self.input.text().trim().to_owned();
        if instruction.is_empty() {
            self.message("Enter replacement instructions for this task's remaining steps.");
            self.input.grab_focus();
            return;
        }
        let revision = self.rows.borrow().iter().find_map(|row| {
            (row.id == task_id && row.revise.is_sensitive())
                .then_some(row.plan_revision)
                .flatten()
        });
        let Some(revision) = revision else { return };
        self.window.hide();
        self.request(
            "agent.modify",
            json!({"task_id": task_id, "expected_revision": revision,
                   "operation": "replace_remaining", "value": [instruction]}),
            true,
        );
    }

    fn ask(&self) {
        let text = self.input.text().trim().to_owned();
        if text.is_empty() {
            return;
        }
        self.input.set_text("");
        self.start_turn(text, false);
    }

    fn start_turn(&self, text: String, voice: bool) {
        let history: Vec<Value> = self
            .history
            .borrow()
            .iter()
            .rev()
            .take(2)
            .rev()
            .map(|(u, a)| json!({"user": u, "assistant": a}))
            .collect();
        let state = Arc::new(Mutex::new(Turn {
            prompt: sanitize_turn(&text),
            dirty: true,
            voice,
            voice_sequence: if voice {
                self.voice_final_sequence.get()
            } else {
                0
            },
            ..Turn::default()
        }));
        self.turn.replace(state.clone()).lock().unwrap().cancel();
        self.response.set_label("Thinking…");
        self.end_response.set_sensitive(true);
        self.sensitivity();
        thread::spawn(move || {
            let read = || -> Result<(), String> {
                let mut conn = open(
                    "agent.send",
                    json!({
                        "text": text, "conversation": history,
                        "prepare_action": !voice, "read_only": voice,
                    }),
                    false,
                    Duration::from_secs(50),
                )
                .map_err(|error| error.to_string())?;
                {
                    let mut turn = state.lock().unwrap();
                    if turn.cancelled {
                        return Ok(());
                    }
                    turn.socket = Some(
                        conn.get_ref()
                            .try_clone()
                            .map_err(|error| error.to_string())?,
                    );
                }
                loop {
                    let reply = agent_frame(&mut conn).map_err(|error| error.to_string())?;
                    if reply.get("ok").is_some() {
                        let val = result(reply)?;
                        if let Some(instruction) = val["prepared_instruction"].as_str() {
                            let mut turn = state.lock().unwrap();
                            turn.prepared_instruction = Some(instruction.to_owned());
                            turn.dirty = true;
                        }
                        if let Some(task_id) = val["task_id"].as_str() {
                            let route = val["route"].as_str().unwrap_or("task");
                            let mut turn = state.lock().unwrap();
                            turn.route = route.to_owned();
                            turn.needs_unmap = val["needs_unmap"] == true;
                            turn.queued_msg =
                                Some(format!("Queued {route} · {}", short_id(task_id)));
                            turn.dirty = true;
                        }
                        return Ok(());
                    }
                    if let Some(delta) = reply["text"].as_str() {
                        let mut turn = state.lock().unwrap();
                        if let Some(route) = reply["route"].as_str() {
                            turn.route = route.to_owned();
                        }
                        if turn.text.len() + delta.len() <= 32 * 1024 {
                            turn.text.push_str(delta);
                            turn.dirty = true;
                        }
                    }
                }
            };
            let error = read().err();
            let mut turn = state.lock().unwrap();
            turn.socket = None;
            turn.error = error;
            turn.done = true;
            turn.dirty = true;
        });
    }

    fn emergency_stop(&self) {
        if self.stop_pending.replace(true) {
            return;
        }
        self.stop_latched.set(true);
        self.turn.borrow().lock().unwrap().cancel();
        self.stop_audio();
        self.message("Emergency stop requested. Waiting for acknowledgement.");
        self.sensitivity();
        let latest = self.stop_result.clone();
        thread::spawn(move || {
            let agent = open(
                "agent.stop",
                json!({"source": "cli"}),
                true,
                Duration::from_millis(350),
            )
            .and_then(|mut conn| agent_frame(&mut conn))
            .map_err(|error| error.to_string())
            .and_then(result);
            let outcome = match agent {
                Ok(result) if result["stopped"] == true => Ok(()),
                _ => {
                    let independent = || -> std::io::Result<Value> {
                        let path = crate::default_stop_socket()
                            .ok_or_else(|| std::io::Error::other("stop socket path unavailable"))?;
                        let mut conn = ipc::connect(&path, Duration::from_secs(2))?;
                        use std::io::Write;
                        conn.get_mut().write_all(b"{\"command\":\"stop\"}\n")?;
                        ipc::frame(&mut conn)
                    };
                    match independent() {
                        Ok(reply) if reply["ok"] == true && reply["command"] == "stop" => {
                            Err("Stop broadcast acknowledged. Runtime stop is unconfirmed."
                                .to_owned())
                        }
                        _ => Err(
                            "Emergency stop unconfirmed. Use the compositor stop shortcut."
                                .to_owned(),
                        ),
                    }
                }
            };
            *latest.lock().unwrap() = Some(outcome);
        });
    }

    fn toggle_microphone(&self) {
        if self.playback.borrow().is_some() {
            self.stop_audio();
            self.voice_state.set_label("Microphone off");
            return;
        }
        if self
            .voice
            .borrow()
            .as_ref()
            .is_some_and(Microphone::enabled)
        {
            self.mute();
            return;
        }
        if self.voice.borrow().is_some() || self.stopped.get() || !self.connected.get() {
            return;
        }
        self.stop_audio();
        self.final_text.borrow_mut().clear();
        self.transcript.set_visible(false);
        self.use_transcript.set_visible(false);
        self.start_microphone();
    }

    fn start_microphone(&self) {
        let latest = Latest::default();
        match Microphone::start(
            self.device.text().trim(),
            self.voice_tts.is_active(),
            latest.clone(),
        ) {
            Ok(mic) => {
                self.voice_final_sequence.set(0);
                *self.voice_events.borrow_mut() = latest;
                *self.voice.borrow_mut() = Some(mic);
                self.window.set_hide_on_close(self.window.is_layer_window());
                self.voice_state.set_label("Starting microphone");
                self.sensitivity();
            }
            Err(error) => self
                .voice_state
                .set_label(&format!("Microphone unavailable · {error}")),
        }
    }

    fn mute(&self) {
        if let Some(mic) = self.voice.borrow_mut().as_mut() {
            mic.mute();
            self.voice_state.set_label("Microphone stopping");
        }
        self.sensitivity();
    }

    fn stop_audio(&self) {
        if let Some(mut child) = self.playback.borrow_mut().take() {
            let _ = child.kill();
            self.voice_state.set_label("Microphone off");
            thread::spawn(move || {
                let _ = child.wait();
            });
        }
        self.speak.set_label("Read aloud");
        self.mute();
    }

    fn reveal_voice_failure(&self) {
        if self
            .listening_bar
            .borrow()
            .as_ref()
            .is_some_and(|bar| bar.window.is_visible())
        {
            self.window.present();
        }
    }

    fn speak(&self) {
        if self.playback.borrow().is_some() {
            self.stop_audio();
            return;
        }
        if self.voice.borrow().is_some() {
            self.message("Turn off the microphone before reading the response aloud.");
            return;
        }
        let text = self.turn.borrow().lock().unwrap().text.clone();
        if text.is_empty() {
            return;
        }
        match audio::speak(text) {
            Ok(child) => {
                *self.playback.borrow_mut() = Some(child);
                self.voice_state.set_label("Speaking");
                self.speak.set_label("Stop speaking");
                self.sensitivity();
            }
            Err(error) => self.message(&format!("Speech output unavailable · {error}")),
        }
    }

    fn sensitivity(&self) {
        let stopped = self.stopped.get() || self.stop_latched.get();
        let usable = self.connected.get() && !stopped && !self.stop_pending.get();
        let current = self.turn.borrow();
        let turn = current.lock().unwrap();
        let responding = !turn.done && !turn.prompt.is_empty();
        let speaking = self.playback.borrow().is_some();
        self.ask.set_sensitive(
            usable
                && (self.model_available.get() || self.daemon_available.get())
                && !self.control_busy.get()
                && !responding
                && !speaking,
        );
        self.execute.set_sensitive(
            usable
                && self.daemon_available.get()
                && !self.control_busy.get()
                && !responding
                && !speaking,
        );
        self.observation.set_sensitive(
            self.connected.get()
                && !self.control_busy.get()
                && (usable || self.observation_enabled.get()),
        );
        self.resume.set_visible(stopped);
        self.resume.set_sensitive(
            self.connected.get() && !self.control_busy.get() && !self.stop_pending.get(),
        );
        let has_orphan = self.orphan_session_id.borrow().is_some();
        self.reset_session.set_visible(has_orphan && !stopped);
        self.reset_session.set_sensitive(
            has_orphan
                && self.connected.get()
                && !self.control_busy.get()
                && !self.stop_pending.get(),
        );
        let voice = self.voice.borrow();
        self.voice_tts.set_sensitive(voice.is_none());
        self.end_response.set_sensitive(
            responding || speaking || voice.as_ref().is_some_and(Microphone::spoken_replies),
        );
        self.speak.set_sensitive(
            speaking
                || (usable
                    && voice.is_none()
                    && turn.done
                    && !turn.cancelled
                    && !turn.text.is_empty()),
        );
        let listening = voice.as_ref().is_some_and(Microphone::enabled);
        self.mic.set_label(if speaking {
            "Stop speaking"
        } else if listening {
            "Mute microphone"
        } else {
            "Start voice chat"
        });
        self.mic
            .set_sensitive(speaking || listening || (usable && voice.is_none()));
        for row in self.rows.borrow().iter() {
            row.revise
                .set_sensitive(usable && !self.control_busy.get() && row.plan_revision.is_some());
            row.pause
                .set_sensitive(usable && !self.control_busy.get() && row.pause_op.is_some());
        }
        if let Some(bar) = self.listening_bar.borrow().as_ref() {
            bar.mute.set_sensitive(listening);
        }
        trace_button(&self.window, &self.speak, "speak-center");
        trace_button(&self.window, &self.end_response, "stop-response-center");
    }

    fn update(self: &Rc<Self>) {
        if self
            .voice
            .borrow()
            .as_ref()
            .is_some_and(Microphone::take_stop_request)
        {
            self.emergency_stop();
        }
        if self.stop_signal.swap(false, Ordering::AcqRel) {
            // The native chord stops injection independently. Also latch agent
            // admission, even when no desktop session is currently bound.
            if !self.stop_latched.get() && !self.stopped.get() {
                self.emergency_stop();
            }
            trace_frame(&self.window, "stop-signal");
        }
        if let Some(snapshot) = self.watch.lock().unwrap().take() {
            match snapshot {
                Ok((epoch, revision, value)) if (epoch, revision) > self.cursor.get() => {
                    let reconnected = epoch != self.cursor.get().0;
                    if reconnected {
                        for row in self.rows.borrow_mut().drain(..) {
                            self.tasks.remove(&row.widget);
                        }
                    }
                    self.connected.set(true);
                    self.cursor.set((epoch, revision));
                    self.reconcile(&value);
                    if reconnected
                        && self.settings_panel.reveals_child()
                        && !self.control_busy.get()
                    {
                        self.request("agent.desktop_settings", json!({}), true);
                    }
                    trace_frame(&self.window, "snapshot");
                }
                Ok(_) => {}
                Err(error) => {
                    self.connected.set(false);
                    self.turn.borrow().lock().unwrap().cancel();
                    self.reveal_voice_failure();
                    self.stop_audio();
                    self.status.set_label("Runtime disconnected · reconnecting");
                    trace_frame(&self.window, "runtime-disconnected");
                    self.resources.set_label(&error);
                    self.settings_body.set_sensitive(false);
                    for row in self.rows.borrow().iter() {
                        row.cancel.set_sensitive(false);
                    }
                }
            }
            self.sensitivity();
        }
        if let Some((op, result)) = self.control.lock().unwrap().take() {
            self.control_busy.set(false);
            match result {
                Ok(value) if op == "agent.desktop_settings" => {
                    self.settings.update(&value);
                    self.settings_body.set_sensitive(self.connected.get());
                    self.message("");
                }
                Ok(value) if op == "agent.submit" => {
                    self.input.set_text("");
                    self.message(&format!(
                        "Task queued · {}",
                        short_id(value["task_id"].as_str().unwrap_or_default())
                    ));
                }
                Ok(value) if op == "agent.cancel" && value["state"] == "cancelling" => {
                    self.message("Cancellation requested. Waiting for execution to stop.");
                }
                Ok(value) if op == "agent.modify" => {
                    self.input.set_text("");
                    self.message(if value["replanning"] == true {
                        "Revision accepted. Waiting for the old execution to stop."
                    } else {
                        "Task revision applied."
                    });
                }
                Ok(value) if op == "agent.pause_task" => {
                    self.message(if value["state"] == "pausing" {
                        "Pause requested. The current step will finish first."
                    } else {
                        "Task paused."
                    });
                }
                Ok(_) if op == "agent.resume" => {
                    self.stop_latched.set(false);
                    self.message("");
                }
                Ok(_) if op == "reset_session" => {
                    *self.orphan_session_id.borrow_mut() = None;
                    self.message("Session reset and authorized.");
                }
                Ok(_) => self.message(""),
                Err(error) => {
                    self.message(&error);
                    if matches!(op.as_str(), "agent.modify" | "agent.resume_task") {
                        self.window.present();
                    }
                }
            }
            self.sensitivity();
        }
        if let Some(result) = self.stop_result.lock().unwrap().take() {
            self.stop_pending.set(false);
            if let Err(error) = result {
                self.message(&error);
            } else {
                self.stopped.set(true);
                self.stop_latched.set(true);
                self.message("Emergency stop acknowledged.");
            }
            self.sensitivity();
        }

        let current = self.turn.borrow().clone();
        let mut turn = current.lock().unwrap();
        if turn.dirty {
            if turn.done {
                self.end_response.set_sensitive(false);
            }
            if turn.done
                && let Some(instruction) = turn.prepared_instruction.take()
            {
                let ready = !turn.cancelled
                    && turn.error.is_none()
                    && !self.stop_latched.get()
                    && !self.stopped.get()
                    && !self.control_busy.get();
                turn.dirty = false;
                drop(turn);
                if ready {
                    self.response.set_label("Submitting task…");
                    self.window.hide();
                    self.request("agent.submit", json!({"instruction": instruction}), false);
                } else {
                    self.response.set_label("Task submission cancelled.");
                }
                self.sensitivity();
                return;
            }
            let queued_msg = turn.queued_msg.take();
            let needs_unmap = turn.needs_unmap;
            turn.needs_unmap = false;
            if let Some(msg) = queued_msg {
                self.response.set_label(&msg);
                self.message(&msg);
                turn.dirty = false;
                drop(turn);
                self.sensitivity();
                if needs_unmap {
                    self.window.hide();
                }
                return;
            }
            let completed_turn = if turn.done
                && !turn.cancelled
                && turn.error.is_none()
                && !turn.text.is_empty()
                && !turn.prompt.is_empty()
                && matches!(turn.route.as_str(), "chat" | "perception_qa" | "")
            {
                Some((turn.prompt.clone(), sanitize_turn(&turn.text)))
            } else {
                None
            };
            if completed_turn.is_some()
                && turn.voice
                && let Some(mic) = self.voice.borrow_mut().as_mut()
                && let Err(error) = mic.speak(turn.voice_sequence, &turn.text)
            {
                self.message(&format!("Speech output unavailable · {error}"));
            }
            let text = if turn.cancelled && turn.done {
                format!("{}\n\nResponse stopped.", turn.text)
            } else if let Some(error) = &turn.error {
                format!("{}\n\n{error}", turn.text)
            } else if turn.text.is_empty() {
                if turn.done {
                    "No response received.".to_owned()
                } else {
                    "Thinking…".to_owned()
                }
            } else {
                turn.text.clone()
            };
            self.response.set_label(&text);
            let event = if completed_turn.is_some() {
                "response-complete"
            } else if !turn.done && !turn.text.is_empty() {
                "response-delta"
            } else {
                "response"
            };
            turn.dirty = false;
            drop(turn);
            if let Some((u, a)) = completed_turn
                && !u.is_empty()
                && !a.is_empty()
            {
                let mut hist = self.history.borrow_mut();
                hist.push((u, a));
                if hist.len() > 2 {
                    hist.remove(0);
                }
            }
            self.sensitivity();
            trace_frame(&self.window, event);
            if let Some(bar) = self.listening_bar.borrow().as_ref() {
                trace_frame(&bar.window, event);
            }
        } else {
            drop(turn);
        }

        if let Some(event) = self.voice_events.borrow().lock().unwrap().take()
            && self
                .voice
                .borrow()
                .as_ref()
                .is_some_and(Microphone::enabled)
        {
            self.voice_state.set_label(if event.mic == "Listening" {
                "Listening · use the stop button or global shortcut"
            } else {
                &event.mic
            });
            let new_final =
                self.voice_final_sequence.replace(event.final_sequence) != event.final_sequence;
            if new_final && !event.final_text.is_empty() {
                *self.final_text.borrow_mut() = event.final_text.clone();
                self.use_transcript.set_visible(true);
                let can_reply = event.auto_send
                    && (self.window.is_visible()
                        || self
                            .listening_bar
                            .borrow()
                            .as_ref()
                            .is_some_and(|bar| bar.window.is_visible()))
                    && self.connected.get()
                    && self.model_available.get()
                    && !self.stopped.get()
                    && !self.stop_latched.get()
                    && !self.stop_pending.get()
                    && !self.control_busy.get()
                    && {
                        let turn = current.lock().unwrap();
                        turn.done || turn.prompt.is_empty() || turn.voice
                    };
                if can_reply {
                    self.start_turn(event.final_text, true);
                }
            }
            let final_text = self.final_text.borrow();
            let text = if event.partial.is_empty() {
                &*final_text
            } else {
                &event.partial
            };
            self.transcript.set_label(text);
            self.transcript.set_visible(!text.is_empty());
        }
        let voice_ended = self
            .voice
            .borrow_mut()
            .as_mut()
            .is_some_and(|mic| !mic.running());
        if voice_ended {
            let was_enabled = self
                .voice
                .borrow_mut()
                .take()
                .is_some_and(|mic| mic.enabled());
            if was_enabled {
                let current = self.turn.borrow();
                let mut turn = current.lock().unwrap();
                if turn.voice && !turn.done {
                    turn.cancel();
                }
            }
            if !was_enabled {
                self.voice_state.set_label("Microphone off");
            } else if !self
                .voice_state
                .text()
                .starts_with("Microphone unavailable")
            {
                self.voice_state
                    .set_label("Microphone stopped. Check the device and local voice model.");
            }
            self.sensitivity();
            if was_enabled {
                self.reveal_voice_failure();
                trace_frame(&self.window, "voice-failed");
            }
            trace_frame(&self.window, "voice-ended");
            self.window.set_hide_on_close(false);
            if let Some(bar) = self.listening_bar.borrow_mut().take() {
                bar.window.hide();
                bar.window.destroy();
            }
        }
        let mut playback = self.playback.borrow_mut();
        if let Some(child) = playback.as_mut()
            && let Ok(Some(status)) = child.try_wait()
        {
            if !status.success() {
                self.message("Speech output failed.");
            }
            *playback = None;
        }
        let playback_idle = playback.is_none();
        drop(playback);
        if playback_idle && self.speak.label().as_deref() == Some("Stop speaking") {
            if self.voice_state.text() == "Speaking" {
                self.voice_state.set_label("Microphone off");
            }
            self.speak.set_label("Read aloud");
            self.sensitivity();
        }
    }

    fn reconcile(self: &Rc<Self>, snapshot: &Value) {
        let daemon = snapshot["daemon_available"] == true;
        let model = snapshot["model_socket_present"] == true;
        let daemon_lost = self.daemon_available.replace(daemon) && !daemon;
        let model_lost = self.model_available.replace(model) && !model;
        if daemon_lost || model_lost {
            let current = self.turn.borrow();
            let mut turn = current.lock().unwrap();
            if !turn.done && (daemon_lost || turn.voice) {
                turn.cancel();
            }
            drop(turn);
            self.reveal_voice_failure();
            self.stop_audio();
        }
        let orphan = if snapshot["daemon_available"] == true
            && snapshot["bound"] == false
            && snapshot["in_doubt_count"].as_u64().unwrap_or(0) == 0
        {
            snapshot["active_session_id"]
                .as_str()
                .filter(|id| !id.is_empty())
                .map(str::to_owned)
        } else {
            None
        };
        *self.orphan_session_id.borrow_mut() = orphan.clone();
        let stopped = snapshot["stopped"] == true;
        if stopped && !self.stopped.replace(true) {
            self.stop_audio();
            self.turn.borrow().lock().unwrap().cancel();
        }
        self.stopped.set(stopped);
        let observation = snapshot["observation"].as_str().unwrap_or("disabled");
        self.observation_enabled.set(observation != "disabled");
        self.observation.set_label(match observation {
            "enabled" => "Observation on",
            "paused" => "Observation paused",
            _ => "Observation off",
        });
        let tasks = snapshot["tasks"]
            .as_array()
            .map(Vec::as_slice)
            .unwrap_or_default();
        let confirming = tasks
            .iter()
            .any(|t| t["state"] == "running" && t["phase"] == "confirming");
        let progress = tasks
            .iter()
            .find(|task| task["state"] == "running" && task["phase"] == "confirming")
            .or_else(|| tasks.iter().find(|task| task["state"] == "running"))
            .or_else(|| tasks.iter().find(|task| task["state"] == "cancelling"))
            .map(|task| task_label(task, task["task_id"].as_str().unwrap_or_default()))
            .unwrap_or_default();
        if let Some(bar) = self.listening_bar.borrow().as_ref() {
            bar.progress.set_label(&progress);
            bar.progress.set_visible(!progress.is_empty());
        }
        *self.task_progress.borrow_mut() = progress;
        if confirming && self.window.is_layer_window() {
            self.window.set_keyboard_mode(KeyboardMode::OnDemand);
        }
        let unresolved = snapshot["unresolved_workers"]
            .as_array()
            .is_some_and(|workers| !workers.is_empty());
        let status = if stopped && unresolved {
            "Emergency stop · execution still unresolved"
        } else if stopped {
            "Emergency stop active"
        } else if snapshot["in_doubt"] == true {
            "Action outcome unresolved · review required"
        } else if snapshot["runtime_failed"] == true {
            "Runtime failed"
        } else if snapshot["daemon_available"] != true {
            "Desktop daemon disconnected"
        } else if orphan.is_some() {
            "Orphaned daemon session · click Reset to recover"
        } else if !snapshot["daemon_paused"].is_null() && snapshot["active_session_id"].is_string()
        {
            "Desktop actions paused · review session"
        } else if confirming {
            "Confirmation pending · review the approval dialog"
        } else if snapshot["model_socket_present"] != true {
            "Local model unavailable"
        } else {
            "Runtime connected"
        };
        if self.status.text() != status {
            self.status.set_label(status);
            if std::env::var_os("SKYNET_DESKTOP_TRACE").is_some() {
                eprintln!("skynet-desktop status {status}");
            }
        }
        let lane = &snapshot["lanes"]["background_read_only"];
        let model = &snapshot["model"];
        let number = |value: &Value| value.as_u64().unwrap_or_default();
        let full = number(&lane["queued"]) + number(&lane["paused"])
            >= number(&lane["queue_limit"])
            || number(&model["queued"]) >= number(&model["capacity"]);
        let resources = format!(
            "Background {}/{} active · {}/{} queued\nModel {} active · {} queued{}",
            number(&lane["active"]),
            number(&lane["limit"]),
            number(&lane["queued"]),
            number(&lane["queue_limit"]),
            number(&model["active"]),
            number(&model["queued"]),
            if full {
                " · Queue capacity reached"
            } else {
                ""
            },
        );
        self.resources.set_label(&resources);
        trace_button(&self.window, &self.mic, "microphone-center");

        let mut rows = self.rows.borrow_mut();
        rows.retain(|row| {
            let keep = tasks
                .iter()
                .any(|task| task["task_id"].as_str() == Some(row.id.as_str()));
            if !keep {
                self.tasks.remove(&row.widget);
            }
            keep
        });
        for task in tasks.iter().rev() {
            let (Some(id), Some(revision)) = (task["task_id"].as_str(), task["revision"].as_u64())
            else {
                continue;
            };
            let row = match rows.iter_mut().find(|row| row.id == id) {
                Some(row) => row,
                None => {
                    let widget = gtk::Box::new(gtk::Orientation::Horizontal, 6);
                    let state = label("");
                    state.set_hexpand(true);
                    widget.append(&state);
                    let cancel = button(&format!("Cancel {}", short_id(id)), &widget);
                    let revise = button("Revise", &widget);
                    let pause = button("Pause", &widget);
                    revise.set_tooltip_text(Some(
                        "Replace this task's remaining steps using the instruction field",
                    ));
                    let weak = Rc::downgrade(self);
                    let task_id = id.to_owned();
                    cancel.connect_clicked(move |_| {
                        if let Some(panel) = weak.upgrade() {
                            panel.request("agent.cancel", json!({"task_id": task_id}), true);
                        }
                    });
                    let weak = Rc::downgrade(self);
                    let task_id = id.to_owned();
                    revise.connect_clicked(move |_| {
                        if let Some(panel) = weak.upgrade() {
                            panel.revise_task(&task_id);
                        }
                    });
                    let weak = Rc::downgrade(self);
                    let task_id = id.to_owned();
                    pause.connect_clicked(move |_| {
                        if let Some(panel) = weak.upgrade() {
                            let op = panel.rows.borrow().iter().find_map(|row| {
                                (row.id == task_id && row.pause.is_sensitive())
                                    .then_some(row.pause_op)
                                    .flatten()
                            });
                            if let Some(op) = op {
                                if op == "agent.resume_task" {
                                    panel.window.hide();
                                }
                                panel.request(op, json!({"task_id": task_id}), true);
                            }
                        }
                    });
                    self.tasks.prepend(&widget);
                    rows.push(TaskRow {
                        id: id.to_owned(),
                        revision: 0,
                        widget,
                        state,
                        cancel,
                        revise,
                        pause,
                        pause_op: None,
                        plan_revision: None,
                    });
                    rows.last_mut().unwrap()
                }
            };
            if revision > row.revision {
                row.revision = revision;
                row.state.set_label(&task_label(task, id));
            }
            let state = task["state"].as_str().unwrap_or_default();
            let cancellable = matches!(state, "created" | "queued" | "running" | "paused");
            row.plan_revision = if matches!(state, "queued" | "running" | "paused") {
                task["plan_revision"].as_u64()
            } else {
                None
            };
            row.revise.set_visible(row.plan_revision.is_some());
            if row.plan_revision.is_some() {
                trace_button(&self.window, &row.revise, "revise-center");
            }
            row.pause_op = match (state, row.plan_revision) {
                ("paused", Some(_)) => Some("agent.resume_task"),
                ("queued" | "running", Some(_)) => Some("agent.pause_task"),
                _ => None,
            };
            row.pause.set_visible(row.pause_op.is_some());
            if let Some(op) = row.pause_op {
                let (caption, tooltip, marker) = if op == "agent.resume_task" {
                    (
                        "Resume",
                        "Continue from the next step",
                        "resume-task-center",
                    )
                } else {
                    ("Pause", "Pause after the current step", "pause-task-center")
                };
                row.pause.set_label(caption);
                row.pause.set_tooltip_text(Some(tooltip));
                trace_button(&self.window, &row.pause, marker);
            }
            row.cancel.set_visible(cancellable);
            row.cancel
                .set_sensitive(cancellable && self.connected.get());
        }
    }
}

fn short_id(id: &str) -> &str {
    id.get(..8).unwrap_or(id)
}

fn task_label(task: &Value, id: &str) -> String {
    let phase = task["phase"].as_str().unwrap_or("unknown");
    let state = task["state"].as_str().unwrap_or("unknown");
    let caption = match (state, phase) {
        ("cancelling" | "cancelled", _)
            if task["action_fence_confirmed"] == false
                || (task["execution_class"] == "desktop_mutation"
                    && task["in_flight_at_cancel"] == true
                    && task["action_fence_confirmed"] != true) =>
        {
            "Cancellation unresolved · action fence unconfirmed"
        }
        ("cancelling", _) => "Cancelling · waiting for execution",
        ("running", "confirming") if task["pause_requested"] == true => {
            "Awaiting confirmation · pause requested"
        }
        ("running", _) if task["pause_requested"] == true => "Pausing after current step",
        ("running", "confirming") => "Awaiting confirmation",
        ("running", "proposing" | "deciding") => "Reasoning",
        ("running", "acting" | "executing") => "Executing",
        ("running", "observing") => "Observing",
        ("running", "verifying") => "Verifying",
        ("running", "replanning") => "Replanning",
        ("running", _) => "Running",
        ("created" | "queued", _) => "Queued",
        ("paused", _) => "Paused",
        ("completed", _) => "Completed",
        ("failed", _) => "Failed",
        ("cancelled", _) => "Cancelled",
        _ => "Unknown task state",
    };
    let lane = match task["execution_class"].as_str() {
        Some("background_read_only") => "Background",
        Some("model_inference") => "Model",
        _ => "Desktop",
    };
    let error = if state == "failed" {
        task["error_code"]
            .as_str()
            .map(|code| format!(" · {}", code.replace('_', " ")))
            .unwrap_or_default()
    } else if state == "completed" {
        task["result_summary"]
            .as_str()
            .map(|s| format!(" · {s}"))
            .unwrap_or_default()
    } else {
        String::new()
    };
    let head = task["title"]
        .as_str()
        .filter(|t| !t.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| format!("{lane} {}", short_id(id)));
    format!("{head} · {caption}{error}")
}

fn sanitize_turn(text: &str) -> String {
    text.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(512)
        .collect::<String>()
        .trim()
        .to_owned()
}

fn trace_frame(window: &gtk::ApplicationWindow, event: &'static str) {
    if std::env::var_os("SKYNET_DESKTOP_TRACE").is_none() || !window.is_visible() {
        return;
    }
    let start = std::time::Instant::now();
    window.add_tick_callback(move |_, _| {
        eprintln!(
            "skynet-desktop {event} {:.3}",
            start.elapsed().as_secs_f64() * 1000.0
        );
        gtk::glib::ControlFlow::Break
    });
}

fn trace_button(window: &gtk::ApplicationWindow, button: &gtk::Button, name: &'static str) {
    if std::env::var_os("SKYNET_DESKTOP_TRACE").is_none() || !window.is_visible() {
        return;
    }
    let button = button.clone();
    let first_frame = Cell::new(true);
    window.add_tick_callback(move |window, _| {
        if first_frame.replace(false) {
            return gtk::glib::ControlFlow::Continue;
        }
        if let Some(rect) = button.compute_bounds(window)
            && rect.width() > 8.0
            && rect.height() > 8.0
        {
            eprintln!(
                "skynet-desktop {name} {} {}",
                rect.x() + rect.width() / 2.0,
                rect.y() + rect.height() / 2.0,
            );
            return gtk::glib::ControlFlow::Break;
        }
        if window.is_visible() {
            gtk::glib::ControlFlow::Continue
        } else {
            gtk::glib::ControlFlow::Break
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tasks_show_confirmed_states_and_no_synthetic_progress() {
        let mut task = json!({"state": "cancelling", "execution_class": "background_read_only"});
        let id = "abcdefghijk";
        assert!(task_label(&task, id).contains("Cancelling"));
        assert!(!task_label(&task, id).contains('%'));
        task["state"] = json!("cancelled");
        task["action_fence_confirmed"] = json!(false);
        assert!(task_label(&task, id).contains("Cancellation unresolved"));
        task["action_fence_confirmed"] = json!(true);
        assert!(task_label(&task, id).ends_with("Cancelled"));
        task["state"] = json!("completed");
        task["title"] = json!("System resources");
        task["result_summary"] = json!("RAM 42% used");
        assert_eq!(
            task_label(&task, id),
            "System resources · Completed · RAM 42% used"
        );
        assert_eq!(sanitize_turn("line1\nline2\t!"), "line1 line2 !");
        assert_eq!(sanitize_turn(&"a".repeat(600)).chars().count(), 512);
    }
}
