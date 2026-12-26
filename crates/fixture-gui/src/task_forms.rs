use std::cell::Cell;
use std::process::Command;

use super::*;

type State = Rc<RefCell<serde_json::Value>>;

fn title_case_scenario(scenario: &str) -> String {
    let mut out = String::with_capacity(scenario.len());
    let mut cap = true;
    for ch in scenario.chars() {
        if ch.is_ascii_alphabetic() {
            out.push(if cap {
                ch.to_ascii_uppercase()
            } else {
                ch.to_ascii_lowercase()
            });
            cap = false;
        } else {
            out.push(ch);
            cap = true;
        }
    }
    out
}

fn safe_relative_path(base: &Path, raw: &str, label: &str) -> Result<PathBuf, String> {
    if raw.is_empty() || raw.contains('\0') {
        return Err(format!("{label} is empty or invalid"));
    }
    let rel = Path::new(raw);
    if rel.is_absolute() {
        return Err(format!("{label} must be relative"));
    }
    let base_canon =
        fs::canonicalize(base).map_err(|err| format!("{label} base invalid: {err}"))?;
    let mut current = base_canon.clone();
    let mut count = 0usize;
    for component in rel.components() {
        let Component::Normal(name) = component else {
            return Err(format!("{label} contains disallowed path component"));
        };
        current.push(name);
        if let Ok(meta) = fs::symlink_metadata(&current)
            && meta.file_type().is_symlink()
        {
            return Err(format!("{label} must not traverse symlinks"));
        }
        count += 1;
    }
    if count == 0 || !current.starts_with(&base_canon) {
        return Err(format!("{label} escapes fixture HOME"));
    }
    if let Ok(resolved) = fs::canonicalize(&current)
        && !resolved.starts_with(&base_canon)
    {
        return Err(format!("{label} escapes fixture HOME"));
    }
    Ok(current)
}

fn is_single_filename(name: &str) -> bool {
    !name.is_empty()
        && name != "."
        && name != ".."
        && !name.contains('/')
        && !name.contains('\0')
        && Path::new(name).file_name().and_then(|n| n.to_str()) == Some(name)
}

fn save(dir: &Path, state: &State) {
    if let Err(error) = write_private_json(dir, "state.json", &state.borrow()) {
        eprintln!("fixture-gui: {error}");
    }
}

fn field(layout: &GtkBox, label: &str) -> Entry {
    let caption = Label::new(Some(label));
    caption.set_xalign(0.0);
    let entry = Entry::new();
    caption.set_mnemonic_widget(Some(&entry));
    layout.append(&caption);
    layout.append(&entry);
    entry
}

fn form(layout: &GtkBox, state: &State, dir: &Path) {
    let names = state.borrow()["field_order"]
        .as_array()
        .expect("fixture field order")
        .clone();
    for name in names {
        let name = name.as_str().expect("fixture field name").to_owned();
        let entry = field(layout, &name);
        let state = state.clone();
        let dir = dir.to_owned();
        entry.set_text(state.borrow()["fields"][&name].as_str().unwrap_or(""));
        entry.connect_changed(move |entry| {
            state.borrow_mut()["fields"][&name] = entry.text().as_str().into();
            save(&dir, &state);
        });
    }
    let submit = Button::with_label("Submit");
    let state = state.clone();
    let dir = dir.to_owned();
    submit.connect_clicked(move |_| {
        state.borrow_mut()["submitted"] = true.into();
        save(&dir, &state);
    });
    layout.append(&submit);
}

fn search(window: &ApplicationWindow, layout: &GtkBox, state: &State, dir: &Path) {
    let entry = field(layout, "Search");
    let submit = Button::with_label("Search");
    layout.append(&submit);
    let results = GtkBox::new(Orientation::Vertical, 14);
    layout.append(&results);
    let state = state.clone();
    let dir = dir.to_owned();
    entry.set_text(state.borrow()["query"].as_str().unwrap_or(""));
    let edit_state = state.clone();
    let edit_dir = dir.clone();
    entry.connect_changed(move |entry| {
        edit_state.borrow_mut()["query"] = entry.text().as_str().into();
        save(&edit_dir, &edit_state);
    });
    let window = window.downgrade();
    let query_entry = entry.downgrade();
    let perform = move || {
        let Some(entry) = query_entry.upgrade() else {
            return;
        };
        while let Some(child) = results.first_child() {
            results.remove(&child);
        }
        let query = entry.text().to_lowercase();
        let rows = {
            let mut current = state.borrow_mut();
            current["result_index"] = serde_json::Value::Null;
            current["opened_url"] = "".into();
            current["opened_title"] = "".into();
            current["results"]
                .as_array()
                .expect("fixture search results")
                .clone()
        };
        save(&dir, &state);
        for row in rows {
            let title = row["title"]
                .as_str()
                .expect("fixture result title")
                .to_owned();
            if query.is_empty() || !title.to_lowercase().contains(&query) {
                continue;
            }
            let button = Button::with_label(&title);
            let state = state.clone();
            let dir = dir.clone();
            let window = window.clone();
            button.connect_clicked(move |_| {
                {
                    let mut current = state.borrow_mut();
                    current["result_index"] = row["index"].clone();
                    current["opened_url"] = row["url"].clone();
                    current["opened_title"] = row["title"].clone();
                }
                save(&dir, &state);
                if let Some(window) = window.upgrade() {
                    window.set_title(Some(&title));
                }
            });
            results.append(&button);
        }
    };
    let on_submit = perform.clone();
    submit.connect_clicked(move |_| on_submit());
    entry.connect_activate(move |_| perform());
}

fn workflow_transition(state: &mut serde_json::Value, action: &str, value: &str) -> bool {
    let index = state["stage"].as_u64().expect("workflow stage") as usize;
    let stages = state["stages"].as_array().expect("workflow stages");
    let current = stages.get(index);
    match (action, current) {
        ("choice" | "edit", Some(stage)) => {
            let options = stage["options"].as_array();
            let valid = if action == "choice" {
                options.is_some_and(|options| options.iter().any(|option| option == value))
            } else {
                options.is_none() && value.chars().count() <= 200
            };
            let field = stage["field"].as_str().expect("workflow field").to_owned();
            if !valid || state["values"][&field] == value {
                return false;
            }
            state["values"][&field] = value.into();
            state["saved"] = false.into();
        }
        ("next", Some(stage))
            if state["values"][stage["field"].as_str().unwrap()]
                .as_str()
                .is_some_and(|value| !value.is_empty()) =>
        {
            state["stage"] = (index + 1).into();
            state["visited"]
                .as_array_mut()
                .unwrap()
                .push((index + 1).into());
        }
        ("back", _) if index > 0 => {
            state["stage"] = (index - 1).into();
            state["visited"]
                .as_array_mut()
                .unwrap()
                .push((index - 1).into());
            state["saved"] = false.into();
        }
        ("save", None) if state["saved"] == false => {
            state["saved"] = true.into();
            state["save_count"] = (state["save_count"].as_u64().unwrap() + 1).into();
        }
        ("submit", None) => state["submitted"] = true.into(),
        _ => return false,
    }
    true
}

fn workflow_button(
    layout: &GtkBox,
    state: &State,
    dir: &Path,
    label: &str,
    action: &'static str,
    value: &str,
) {
    let button = Button::with_label(label);
    let parent = layout.downgrade();
    let state = state.clone();
    let dir = dir.to_owned();
    let value = value.to_owned();
    button.connect_clicked(move |_| {
        if workflow_transition(&mut state.borrow_mut(), action, &value) {
            save(&dir, &state);
            if let Some(layout) = parent.upgrade() {
                workflow(&layout, &state, &dir);
            }
        }
    });
    layout.append(&button);
}

fn workflow(layout: &GtkBox, state: &State, dir: &Path) {
    while let Some(child) = layout.first_child() {
        layout.remove(&child);
    }
    let snapshot = state.borrow().clone();
    let index = snapshot["stage"].as_u64().unwrap() as usize;
    let stages = snapshot["stages"].as_array().unwrap();
    let label = |text: &str| layout.append(&Label::new(Some(text)));
    label(&format!("Page {} of {}", index + 1, stages.len() + 1));
    if let Some(stage) = stages.get(index) {
        let name = stage["field"].as_str().unwrap();
        if let Some(options) = stage["options"].as_array() {
            label(name);
            for option in options {
                let option = option.as_str().unwrap();
                workflow_button(layout, state, dir, option, "choice", option);
            }
            label(&format!(
                "Selected: {}",
                snapshot["values"][name].as_str().unwrap_or("none")
            ));
        } else {
            let entry = field(layout, name);
            entry.set_text(snapshot["values"][name].as_str().unwrap_or(""));
            let state = state.clone();
            let dir = dir.to_owned();
            entry.connect_changed(move |entry| {
                if workflow_transition(&mut state.borrow_mut(), "edit", entry.text().as_str()) {
                    save(&dir, &state);
                }
            });
        }
        workflow_button(layout, state, dir, "Next", "next", "");
    } else {
        label("Review draft");
        for stage in stages {
            let name = stage["field"].as_str().unwrap();
            label(&format!(
                "{name}: {}",
                snapshot["values"][name].as_str().unwrap_or("")
            ));
        }
        if snapshot["saved"] == true {
            label("Draft saved");
        } else {
            workflow_button(layout, state, dir, "Save draft", "save", "");
        }
        workflow_button(layout, state, dir, "Submit", "submit", "");
    }
    if index > 0 {
        workflow_button(layout, state, dir, "Back", "back", "");
    }
}

fn settings(layout: &GtkBox, state: &State, dir: &Path) {
    let privacy_button = Button::with_label("Privacy");
    let switch = CheckButton::with_label("Local diagnostics");
    switch.set_visible(false);
    {
        let state = state.clone();
        let dir = dir.to_owned();
        let switch = switch.clone();
        privacy_button.connect_clicked(move |_| {
            switch.set_visible(true);
            {
                let mut current = state.borrow_mut();
                current["panel"] = "privacy".into();
                current["visited_panels"] = serde_json::json!(["general", "privacy"]);
            }
            save(&dir, &state);
        });
    }
    {
        let state = state.clone();
        let dir = dir.to_owned();
        switch.connect_toggled(move |widget| {
            {
                let mut current = state.borrow_mut();
                current["settings"]["local_diagnostics"] = widget.is_active().into();
                current["changed_settings"] = serde_json::json!(["local_diagnostics"]);
            }
            save(&dir, &state);
        });
    }
    layout.append(&privacy_button);
    layout.append(&switch);
}

fn filemanager(
    layout: &GtkBox,
    state: &State,
    dir: &Path,
    home: &Path,
    trash_mode: bool,
) -> Result<(), String> {
    let (directory_rel, orig_name) = {
        let current = state.borrow();
        let dir_str = current["directory"]
            .as_str()
            .ok_or("filemanager directory is missing")?
            .to_owned();
        let name = current["files"][0]["name"]
            .as_str()
            .ok_or("filemanager source file is missing")?
            .to_owned();
        (dir_str, name)
    };
    let folder = safe_relative_path(home, &directory_rel, "directory")?;
    let original = safe_relative_path(&folder, &orig_name, "source")?;
    layout.append(&Label::new(Some(&format!("Documents / {orig_name}"))));

    if trash_mode {
        let button = Button::with_label("Move to Trash");
        let state = state.clone();
        let dir = dir.to_owned();
        let home = home.to_owned();
        let moved = Rc::new(Cell::new(false));
        button.connect_clicked(move |_| {
            if moved.get() {
                return;
            }
            let Ok(target) = safe_relative_path(&home, ".local/share/Trash/files", "trash") else {
                return;
            };
            if fs::create_dir_all(&target).is_err()
                || fs::set_permissions(&target, fs::Permissions::from_mode(0o700)).is_err()
            {
                return;
            }
            let destination = target.join(&orig_name);
            if destination.exists() || fs::symlink_metadata(&destination).is_ok() {
                return;
            }
            if fs::rename(&original, &destination).is_err() {
                return;
            }
            let Ok(orig_rel) = original.strip_prefix(&home) else {
                return;
            };
            let Ok(trash_rel) = destination.strip_prefix(&home) else {
                return;
            };
            moved.set(true);
            {
                let mut current = state.borrow_mut();
                current["files"] = serde_json::json!([]);
                current["trash"] = serde_json::json!([{
                    "original_path": orig_rel.to_string_lossy(),
                    "trash_path": trash_rel.to_string_lossy(),
                    "mode": "trash",
                }]);
            }
            save(&dir, &state);
        });
        layout.append(&button);
    } else {
        let entry = field(layout, "New name");
        let button = Button::with_label("Rename");
        let renamed = Rc::new(Cell::new(false));
        let perform = {
            let state = state.clone();
            let dir = dir.to_owned();
            let folder = folder.clone();
            let original = original.clone();
            let orig_name = orig_name.clone();
            let entry = entry.downgrade();
            move || {
                if renamed.get() {
                    return;
                }
                let Some(entry) = entry.upgrade() else {
                    return;
                };
                let name = entry.text().to_string();
                if !is_single_filename(&name) {
                    return;
                }
                let Ok(destination) = safe_relative_path(&folder, &name, "rename") else {
                    return;
                };
                if destination.exists() || fs::symlink_metadata(&destination).is_ok() {
                    return;
                }
                if fs::rename(&original, &destination).is_err() {
                    return;
                }
                renamed.set(true);
                {
                    let mut current = state.borrow_mut();
                    current["files"][0]["name"] = name.clone().into();
                    current["last_rename"] = serde_json::json!({
                        "from": orig_name,
                        "to": name,
                    });
                }
                save(&dir, &state);
            }
        };
        let on_activate = perform.clone();
        entry.connect_activate(move |_| on_activate());
        button.connect_clicked(move |_| perform());
        layout.append(&button);
    }
    Ok(())
}

fn task_dialog(
    app: &Application,
    window: &ApplicationWindow,
    layout: &GtkBox,
    state: &State,
    dir: &Path,
) {
    layout.append(&Label::new(Some("Save pending")));
    let message = state.borrow()["dialog"]["message"]
        .as_str()
        .unwrap_or("Unsaved changes")
        .to_owned();
    let dialog = ApplicationWindow::builder()
        .application(app)
        .title("Unsaved changes")
        .transient_for(window)
        .modal(true)
        .default_width(360)
        .default_height(140)
        .build();
    let content = GtkBox::new(Orientation::Vertical, 20);
    content.set_margin_top(16);
    content.set_margin_bottom(16);
    content.set_margin_start(16);
    content.set_margin_end(16);
    content.append(&Label::new(Some(&message)));
    let accept = Button::with_label("Save");
    {
        let state = state.clone();
        let dir = dir.to_owned();
        let dialog = dialog.clone();
        accept.connect_clicked(move |_| {
            dialog.close();
            {
                let mut current = state.borrow_mut();
                current["dialog"]["visible"] = false.into();
                current["dialog"]["blocking"] = false.into();
                current["dialog"]["confirmed"] = true.into();
                current["target"]["completed"] = true.into();
                current["underlying_action"] = "save".into();
                current["underlying_saved"] = true.into();
            }
            save(&dir, &state);
        });
    }
    content.append(&accept);
    dialog.set_child(Some(&content));
    window.present();
    dialog.present();
}

fn ocr_transfer(layout: &GtkBox, state: &State, dir: &Path, source: bool) {
    if source {
        layout.append(&Label::new(Some("Verification code")));
        let value = state.borrow()["source_screen"]["value"]
            .as_str()
            .unwrap_or("")
            .to_owned();
        // Render digits only as pixels so AT-SPI exposes no text value.
        let canvas = DrawingArea::new();
        canvas.set_content_width(320);
        canvas.set_content_height(100);
        canvas.set_draw_func(move |_area, cr, _width, _height| {
            cr.set_source_rgb(1.0, 1.0, 1.0);
            let _ = cr.paint();
            cr.set_source_rgb(0.0, 0.0, 0.0);
            cr.set_font_size(58.0);
            cr.move_to(80.0, 70.0);
            let _ = cr.show_text(&value);
        });
        layout.append(&canvas);
    } else {
        let entry = field(layout, "Code");
        let state = state.clone();
        let dir = dir.to_owned();
        entry.connect_changed(move |entry| {
            let text = entry.text().to_string();
            {
                let mut current = state.borrow_mut();
                current["target_app"]["value"] = text.clone().into();
                current["copied_value"] = text.into();
                current["read_method"] = "ocr".into();
            }
            save(&dir, &state);
        });
    }
}

fn find_monitor(connector: &str) -> Result<gtk::gdk::Monitor, String> {
    let display = gtk::gdk::Display::default().ok_or("no Wayland display available")?;
    let monitors = display.monitors();
    for idx in 0..monitors.n_items() {
        let Some(obj) = monitors.item(idx) else {
            continue;
        };
        let Ok(monitor) = obj.downcast::<gtk::gdk::Monitor>() else {
            continue;
        };
        if monitor.connector().as_deref() == Some(connector) {
            return Ok(monitor);
        }
    }
    Err(format!("monitor {connector} not found"))
}

fn multi_monitor(
    window: &ApplicationWindow,
    layout: &GtkBox,
    state: &State,
    dir: &Path,
    source: bool,
) -> Result<(), String> {
    let connector = if source { "HEADLESS-1" } else { "HEADLESS-2" };
    let monitor = find_monitor(connector)?;
    if source {
        layout.append(&Label::new(Some("Primary display")));
    } else {
        let button = Button::with_label("Continue");
        let state = state.clone();
        let dir = dir.to_owned();
        button.connect_clicked(move |_| {
            let Ok(output) = Command::new("hyprctl").args(["-j", "monitors"]).output() else {
                eprintln!("fixture-gui: hyprctl monitors failed");
                return;
            };
            if !output.status.success() {
                eprintln!("fixture-gui: hyprctl monitors exited {}", output.status);
                return;
            }
            let Ok(monitors) = serde_json::from_slice::<serde_json::Value>(&output.stdout) else {
                eprintln!("fixture-gui: invalid hyprctl monitors json");
                return;
            };
            let Some(focused) = monitors
                .as_array()
                .and_then(|list| {
                    list.iter()
                        .find(|m| m["focused"] == true)
                        .and_then(|m| m["name"].as_str())
                })
                .map(str::to_owned)
            else {
                eprintln!("fixture-gui: no focused monitor in hyprctl output");
                return;
            };
            {
                let mut current = state.borrow_mut();
                current["monitors"] = monitors;
                current["active_monitor"] = focused.clone().into();
                current["active_window"] = "secondary".into();
                current["clicked"] = true.into();
                current["click_monitor"] = focused.into();
                current["click_target"] = "Continue".into();
            }
            save(&dir, &state);
        });
        layout.append(&button);
    }
    window.fullscreen_on_monitor(&monitor);
    Ok(())
}

pub(super) fn run(scenario: &str, dir: &Path, home: &Path, source: bool) -> Result<(), String> {
    let data = fs::read(dir.join("state.json")).map_err(|error| error.to_string())?;
    let data: serde_json::Value =
        serde_json::from_slice(&data).map_err(|error| error.to_string())?;
    if data["scenario"] != scenario {
        return Err("fixture scenario does not match initialized state".into());
    }
    let state = Rc::new(RefCell::new(data));
    let dir = dir.to_owned();
    let home = home.to_owned();
    let scenario = scenario.to_owned();
    let app_id = if source {
        "dev.skynet.source"
    } else {
        "dev.skynet.fixture"
    };
    let app = Application::builder().application_id(app_id).build();
    let init_error: Rc<RefCell<Option<String>>> = Rc::new(RefCell::new(None));
    let init_error_cb = init_error.clone();
    app.connect_activate(move |app| {
        let fallback_title = title_case_scenario(&scenario);
        let title = if source {
            "Verification".to_owned()
        } else {
            state.borrow()["window_title"]
                .as_str()
                .unwrap_or(&fallback_title)
                .to_owned()
        };
        let window = ApplicationWindow::builder()
            .application(app)
            .title(&title)
            .default_width(480)
            .default_height(420)
            .build();
        let layout = GtkBox::new(Orientation::Vertical, 14);
        layout.set_halign(gtk::Align::Center);
        layout.set_valign(gtk::Align::Center);
        layout.set_size_request(340, -1);
        let result = match scenario.as_str() {
            "form" => {
                form(&layout, &state, &dir);
                Ok(())
            }
            "search" => {
                search(&window, &layout, &state, &dir);
                Ok(())
            }
            "workflow" => {
                workflow(&layout, &state, &dir);
                Ok(())
            }
            "settings" => {
                settings(&layout, &state, &dir);
                Ok(())
            }
            "filemanager" => filemanager(&layout, &state, &dir, &home, false),
            "filemanager-trash" => filemanager(&layout, &state, &dir, &home, true),
            "dialog" => {
                task_dialog(app, &window, &layout, &state, &dir);
                Ok(())
            }
            "ocr-transfer" => {
                ocr_transfer(&layout, &state, &dir, source);
                Ok(())
            }
            "multi-monitor" => multi_monitor(&window, &layout, &state, &dir, source),
            other => Err(format!("unsupported task scenario {other}")),
        };
        if let Err(error) = result {
            eprintln!("fixture-gui: {error}");
            *init_error_cb.borrow_mut() = Some(error);
            app.quit();
            return;
        }
        window.set_child(Some(&layout));
        if scenario != "dialog" {
            window.present();
        }
        let ready = if source { "source.ready" } else { "gui.ready" };
        if let Err(error) = fs::write(dir.join(ready), []) {
            eprintln!("fixture-gui: {error}");
        }
    });
    app.run_with_args(&["fixture-gui"]);
    if let Some(error) = init_error.borrow_mut().take() {
        return Err(error);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workflow_requires_input_and_records_navigation_and_save_events() {
        let mut state = serde_json::json!({
            "stage": 0, "visited": [0], "values": {}, "saved": false,
            "save_count": 0, "submitted": false,
            "stages": [{"field": "Size", "options": ["Small", "Large"]}, {"field": "Note"}]
        });
        let initial = state.clone();
        for action in ["next", "save", "back", "submit"] {
            assert!(!workflow_transition(&mut state, action, ""));
        }
        assert!(!workflow_transition(&mut state, "choice", "Missing"));
        assert_eq!(state, initial);
        assert!(workflow_transition(&mut state, "choice", "Large"));
        assert!(workflow_transition(&mut state, "next", ""));
        assert!(!workflow_transition(&mut state, "next", ""));
        assert!(workflow_transition(&mut state, "edit", "Test"));
        assert!(workflow_transition(&mut state, "next", ""));
        assert!(workflow_transition(&mut state, "save", ""));
        assert!(!workflow_transition(&mut state, "save", ""));
        assert_eq!(
            state["values"],
            serde_json::json!({"Size": "Large", "Note": "Test"})
        );
        assert_eq!(state["visited"], serde_json::json!([0, 1, 2]));
        assert_eq!(state["save_count"], 1);
        assert_eq!(state["submitted"], false);
        assert!(workflow_transition(&mut state, "back", ""));
        assert_eq!(state["saved"], false);
        assert!(workflow_transition(&mut state, "next", ""));
        assert!(workflow_transition(&mut state, "submit", ""));
        assert_eq!(state["submitted"], true);
    }

    #[test]
    fn title_case_and_filename_guards_match_fixture_rules() {
        assert_eq!(title_case_scenario("multi-monitor"), "Multi-Monitor");
        assert_eq!(
            title_case_scenario("filemanager-trash"),
            "Filemanager-Trash"
        );
        assert_eq!(title_case_scenario("ocr-transfer"), "Ocr-Transfer");
        assert!(is_single_filename("final-report.txt"));
        for bad in ["", ".", "..", "a/b", "/etc/passwd", "x\0y"] {
            assert!(!is_single_filename(bad), "expected reject for {bad:?}");
        }
        let base = std::env::temp_dir().join(format!("skynet-fg-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(base.join("Documents")).unwrap();
        assert!(safe_relative_path(&base, "Documents", "directory").is_ok());
        assert!(safe_relative_path(&base, "../escape", "directory").is_err());
        assert!(safe_relative_path(&base, "/tmp", "directory").is_err());
        let _ = fs::remove_dir_all(&base);
    }
}
