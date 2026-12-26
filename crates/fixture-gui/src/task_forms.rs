use super::*;

type State = Rc<RefCell<serde_json::Value>>;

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

pub(super) fn run(scenario: &str, dir: &Path) -> Result<(), String> {
    let data = fs::read(dir.join("state.json")).map_err(|error| error.to_string())?;
    let data: serde_json::Value =
        serde_json::from_slice(&data).map_err(|error| error.to_string())?;
    if data["scenario"] != scenario {
        return Err("fixture scenario does not match initialized state".into());
    }
    let state = Rc::new(RefCell::new(data));
    let dir = dir.to_owned();
    let scenario = scenario.to_owned();
    let app = Application::builder()
        .application_id("dev.skynet.fixture")
        .build();
    app.connect_activate(move |app| {
        let title = match scenario.as_str() {
            "form" => "Form".to_owned(),
            "search" => "Search".to_owned(),
            _ => state.borrow()["window_title"]
                .as_str()
                .unwrap_or("Workflow")
                .to_owned(),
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
        match scenario.as_str() {
            "form" => form(&layout, &state, &dir),
            "search" => search(&window, &layout, &state, &dir),
            _ => workflow(&layout, &state, &dir),
        }
        window.set_child(Some(&layout));
        window.present();
        if let Err(error) = fs::write(dir.join("gui.ready"), []) {
            eprintln!("fixture-gui: {error}");
        }
    });
    app.run_with_args(&["fixture-gui"]);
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
}
