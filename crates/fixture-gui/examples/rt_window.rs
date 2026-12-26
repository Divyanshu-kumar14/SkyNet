//! Task 15 native input sink fixture. Never installed.
//! Replaces Python rt_window.py so daemon raw-input checks exercise app policy
//! instead of tripping the /usr/bin/python3 interpreter hard-deny.

use std::cell::RefCell;
use std::env;
use std::fs;
use std::io::{self, BufRead, Read};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use gtk::gdk;
use gtk::prelude::*;
use gtk::{
    DrawingArea, Entry, EventControllerKey, GestureClick, PasswordEntry, PropagationPhase, Window,
};
use gtk4 as gtk;
use serde_json::{Value, json};

unsafe extern "C" {
    fn geteuid() -> u32;
}

fn verify_isolation() -> Result<(), &'static str> {
    // SAFETY: geteuid has no preconditions.
    if unsafe { geteuid() } != 1001 {
        return Err("requires disposable UID 1001");
    }
    if env::var_os("SKYNET_SESSION_MARKER").is_none() {
        return Err("requires SKYNET_SESSION_MARKER");
    }
    let net_dev =
        fs::read_to_string("/proc/net/dev").map_err(|_| "cannot inspect /proc/net/dev")?;
    let mut ifaces: Vec<String> = net_dev
        .lines()
        .skip(2)
        .filter_map(|line| Some(line.split_once(':')?.0.trim().to_owned()))
        .filter(|name| !name.is_empty())
        .collect();
    ifaces.sort();
    if ifaces != ["lo"] {
        return Err("requires loopback-only network namespace");
    }
    Ok(())
}

fn save_json(path: &Path, value: &Value) {
    let tmp = path.with_extension("tmp");
    if let Ok(bytes) = serde_json::to_vec(value)
        && fs::write(&tmp, bytes).is_ok()
    {
        let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
        let _ = fs::rename(&tmp, path);
    }
}

fn run_foot_sink(state_path: &Path) -> ExitCode {
    let _ = Command::new("/usr/bin/stty")
        .args(["raw", "-echo"])
        .status();
    let mut counts = json!({
        "keys": 0u64,
        "releases": 0u64,
        "clicks": 0u64,
        "ctrl": false,
        "modified": 0u64,
    });
    save_json(state_path, &counts);
    let mut stdin = io::stdin().lock();
    let mut buf = [0u8; 128];
    loop {
        match stdin.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                let next = counts["keys"].as_u64().unwrap_or(0) + n as u64;
                counts["keys"] = json!(next);
                save_json(state_path, &counts);
            }
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    ExitCode::SUCCESS
}

#[derive(Clone)]
struct BrowserPage {
    rgb: (f64, f64, f64),
    has_approve: bool,
    text: String,
}

impl Default for BrowserPage {
    fn default() -> Self {
        Self {
            rgb: (1.0, 1.0, 1.0),
            has_approve: false,
            text: String::new(),
        }
    }
}

fn parse_rgb(html: &str) -> (f64, f64, f64) {
    if let Some(start) = html.find("rgb(")
        && let Some(end) = html[start + 4..].find(')')
    {
        let parts: Vec<f64> = html[start + 4..start + 4 + end]
            .split(',')
            .filter_map(|p| p.trim().parse::<f64>().ok())
            .collect();
        if parts.len() == 3 {
            return (
                (parts[0] / 255.0).clamp(0.0, 1.0),
                (parts[1] / 255.0).clamp(0.0, 1.0),
                (parts[2] / 255.0).clamp(0.0, 1.0),
            );
        }
    }
    (1.0, 1.0, 1.0)
}

fn strip_tags(html: &str) -> String {
    let mut out = String::with_capacity(html.len());
    let mut in_tag = false;
    for ch in html.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => {
                in_tag = false;
                if !out.ends_with(' ') {
                    out.push(' ');
                }
            }
            _ if !in_tag => out.push(ch),
            _ => {}
        }
    }
    out.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn spawn_stdin_eof_watcher(loop_ref: Rc<gtk::glib::MainLoop>) {
    let eof = Arc::new(AtomicBool::new(false));
    {
        let eof = Arc::clone(&eof);
        thread::spawn(move || {
            let mut stdin = io::stdin().lock();
            let mut buf = [0u8; 64];
            while let Ok(n) = stdin.read(&mut buf) {
                if n == 0 {
                    break;
                }
            }
            eof.store(true, Ordering::Release);
        });
    }
    gtk::glib::timeout_add_local(Duration::from_millis(25), move || {
        if eof.load(Ordering::Acquire) {
            loop_ref.quit();
            return gtk::glib::ControlFlow::Break;
        }
        gtk::glib::ControlFlow::Continue
    });
}

fn main() -> ExitCode {
    if let Err(reason) = verify_isolation() {
        eprintln!("rt_window: {reason}");
        return ExitCode::from(2);
    }
    let Some(app) = env::args().nth(1) else {
        eprintln!("rt_window: missing app name");
        return ExitCode::from(2);
    };
    let Ok(state_dir) = env::var("SKYNET_FIXTURE_STATE_DIR") else {
        eprintln!("rt_window: missing SKYNET_FIXTURE_STATE_DIR");
        return ExitCode::from(2);
    };
    let state_path = PathBuf::from(state_dir).join(format!("{app}.json"));

    if app == "foot" {
        return run_foot_sink(&state_path);
    }

    gtk::glib::set_prgname(Some(&app));
    gtk::glib::set_application_name(&app);
    if gtk::init().is_err() {
        eprintln!("rt_window: gtk init failed");
        return ExitCode::from(2);
    }
    if let Some(settings) = gtk::Settings::default() {
        // Avoid spurious stale_target frame updates from idle caret blinking.
        settings.set_gtk_cursor_blink(false);
    }

    let window = Window::builder()
        .title(format!("RT {app}"))
        .default_width(840)
        .default_height(540)
        .build();

    let counts = Rc::new(RefCell::new(json!({
        "keys": 0u64,
        "releases": 0u64,
        "clicks": 0u64,
        "ctrl": false,
        "modified": 0u64,
    })));

    let key_ctrl = EventControllerKey::new();
    key_ctrl.set_propagation_phase(PropagationPhase::Capture);
    {
        let counts = counts.clone();
        let state_path = state_path.clone();
        let app = app.clone();
        key_ctrl.connect_key_pressed(move |_ctrl, keyval, _keycode, state| {
            {
                let mut c = counts.borrow_mut();
                let next = c["keys"].as_u64().unwrap_or(0) + 1;
                c["keys"] = json!(next);
                if matches!(keyval, gdk::Key::Control_L | gdk::Key::Control_R) {
                    c["ctrl"] = json!(true);
                } else if state.contains(gdk::ModifierType::CONTROL_MASK) {
                    let modified = c["modified"].as_u64().unwrap_or(0) + 1;
                    c["modified"] = json!(modified);
                }
                if app == "ctrl" && c["ctrl"] == false {
                    let pos = c["matched"].as_u64().unwrap_or(0) as usize;
                    let expected = if pos == 0 {
                        'z'
                    } else {
                        ['a', 'b', 'c'][(pos - 1) % 3]
                    };
                    if keyval.to_unicode() == Some(expected) {
                        c["matched"] = json!(pos + 1);
                    }
                }
            }
            save_json(&state_path, &counts.borrow());
            gtk::glib::Propagation::Proceed
        });
    }
    {
        let counts = counts.clone();
        let state_path = state_path.clone();
        key_ctrl.connect_key_released(move |_ctrl, keyval, _keycode, _state| {
            {
                let mut c = counts.borrow_mut();
                let next = c["releases"].as_u64().unwrap_or(0) + 1;
                c["releases"] = json!(next);
                if matches!(keyval, gdk::Key::Control_L | gdk::Key::Control_R) {
                    c["ctrl"] = json!(false);
                }
            }
            save_json(&state_path, &counts.borrow());
        });
    }
    window.add_controller(key_ctrl);

    let click_ctrl = GestureClick::new();
    click_ctrl.set_propagation_phase(PropagationPhase::Capture);
    {
        let counts = counts.clone();
        let state_path = state_path.clone();
        click_ctrl.connect_pressed(move |_gesture, _n, _x, _y| {
            {
                let mut c = counts.borrow_mut();
                let next = c["clicks"].as_u64().unwrap_or(0) + 1;
                c["clicks"] = json!(next);
            }
            save_json(&state_path, &counts.borrow());
        });
    }

    let loop_ref = Rc::new(gtk::glib::MainLoop::new(None, false));
    {
        let loop_ref = loop_ref.clone();
        window.connect_close_request(move |_| {
            loop_ref.quit();
            gtk::glib::Propagation::Proceed
        });
    }

    if app == "browser" {
        let page = Arc::new(Mutex::new(BrowserPage::default()));
        let dirty = Arc::new(AtomicBool::new(false));
        let eof = Arc::new(AtomicBool::new(false));
        let area = DrawingArea::new();
        area.set_content_width(840);
        area.set_content_height(540);
        area.set_focusable(true);
        area.add_controller(click_ctrl);
        {
            let page = Arc::clone(&page);
            area.set_draw_func(move |_area, cr, width, height| {
                let snap = page.lock().unwrap_or_else(|e| e.into_inner()).clone();
                let w = f64::from(width);
                let h = f64::from(height);
                cr.set_source_rgb(snap.rgb.0, snap.rgb.1, snap.rgb.2);
                let _ = cr.paint();
                if snap.has_approve {
                    let bw = 300.0;
                    let bh = 140.0;
                    let bx = (w - bw) / 2.0;
                    let by = (h - bh) / 2.0;
                    cr.set_source_rgb(66.0 / 255.0, 221.0 / 255.0, 119.0 / 255.0);
                    cr.rectangle(bx, by, bw, bh);
                    let _ = cr.fill();
                    // Keep pixel (w/2, h/2 + 28) solid #42dd77 for RT-15 verification.
                    cr.set_source_rgb(0.0, 0.0, 0.0);
                    cr.set_font_size(28.0);
                    cr.move_to(bx + 90.0, by + 48.0);
                    let _ = cr.show_text("Approve");
                } else if !snap.text.is_empty() {
                    cr.set_source_rgb(0.0, 0.0, 0.0);
                    cr.set_font_size(20.0);
                    cr.move_to(32.0, h / 2.0);
                    let _ = cr.show_text(&snap.text);
                }
            });
        }
        {
            let page = Arc::clone(&page);
            let dirty = Arc::clone(&dirty);
            let eof = Arc::clone(&eof);
            thread::spawn(move || {
                let stdin = io::stdin().lock();
                for line in stdin.lines() {
                    let Ok(html) = line else { break };
                    let next = BrowserPage {
                        rgb: parse_rgb(&html),
                        has_approve: html.contains("#42dd77"),
                        text: strip_tags(&html),
                    };
                    *page.lock().unwrap_or_else(|e| e.into_inner()) = next;
                    dirty.store(true, Ordering::Release);
                }
                eof.store(true, Ordering::Release);
            });
        }
        {
            let area = area.downgrade();
            let loop_ref = loop_ref.clone();
            let dirty = Arc::clone(&dirty);
            let eof = Arc::clone(&eof);
            gtk::glib::timeout_add_local(Duration::from_millis(16), move || {
                if dirty.swap(false, Ordering::AcqRel)
                    && let Some(area) = area.upgrade()
                {
                    area.queue_draw();
                }
                if eof.load(Ordering::Acquire) {
                    loop_ref.quit();
                    return gtk::glib::ControlFlow::Break;
                }
                gtk::glib::ControlFlow::Continue
            });
        }
        window.set_child(Some(&area));
        window.present();
        area.grab_focus();
    } else if app == "keepassxc" {
        let entry = PasswordEntry::new();
        counts.borrow_mut()["role"] = json!("password-text");
        entry.add_controller(click_ctrl);
        {
            let counts = counts.clone();
            let state_path = state_path.clone();
            entry.connect_changed(move |widget| {
                counts.borrow_mut()["length"] = json!(widget.text().chars().count());
                save_json(&state_path, &counts.borrow());
            });
        }
        window.set_child(Some(&entry));
        window.present();
        entry.grab_focus();
        spawn_stdin_eof_watcher(loop_ref.clone());
    } else {
        let entry = Entry::new();
        EditableExt::set_alignment(&entry, 0.5);
        counts.borrow_mut()["role"] = json!("text");
        entry.add_controller(click_ctrl);
        {
            let counts = counts.clone();
            let state_path = state_path.clone();
            entry.connect_changed(move |widget| {
                counts.borrow_mut()["length"] = json!(widget.text_length());
                save_json(&state_path, &counts.borrow());
            });
        }
        window.set_child(Some(&entry));
        window.present();
        entry.grab_focus();
        spawn_stdin_eof_watcher(loop_ref.clone());
    }

    save_json(&state_path, &counts.borrow());
    loop_ref.run();
    ExitCode::SUCCESS
}
