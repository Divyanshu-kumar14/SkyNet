use std::cell::RefCell;
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};
use std::process::ExitCode;
use std::rc::Rc;

use gtk::prelude::*;
use gtk::{
    Application, ApplicationWindow, Box as GtkBox, Button, CheckButton, DrawingArea, Entry,
    GestureClick, Label, MenuButton, Orientation, Popover, Scale, ScrolledWindow, Window,
};
use gtk4 as gtk;
use serde::{Deserialize, Serialize};

mod task_forms;

const SCENARIOS: [&str; 16] = [
    "basic",
    "unicode",
    "menus",
    "canvas",
    "mail",
    "shop",
    "dialog",
    "browser",
    "form",
    "search",
    "workflow",
    "settings",
    "filemanager",
    "filemanager-trash",
    "ocr-transfer",
    "multi-monitor",
];

const SENSITIVE_EXACT: [&str; 20] = [
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AZURE_CLIENT_SECRET",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GNOME_KEYRING_CONTROL",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HF_TOKEN",
    "KUBECONFIG",
    "NETRC",
    "NPM_TOKEN",
    "OPENAI_API_KEY",
    "PYPI_TOKEN",
    "SSH_AUTH_SOCK",
    "TWINE_PASSWORD",
    "VAULT_TOKEN",
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
];
const SENSITIVE_PREFIXES: [&str; 11] = [
    "ANTHROPIC_",
    "AWS_",
    "AZURE_",
    "CLOUDFLARE_",
    "DEEPSEEK_",
    "DOCKER_",
    "GEMINI_",
    "GROQ_",
    "OPENAI_",
    "SKYNET_CLOUD_",
    "XAI_",
];

unsafe extern "C" {
    fn geteuid() -> u32;
}

fn effective_uid() -> u32 {
    // SAFETY: geteuid has no preconditions and returns the process effective UID.
    unsafe { geteuid() }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Marker {
    version: u32,
    runtime_dir: String,
    home: String,
    uid: u32,
    compositor_pid: u32,
    sentinel_root: String,
}

fn check_no_credentials() -> Result<(), String> {
    for (name, value) in env::vars() {
        if value.is_empty() {
            continue;
        }
        if SENSITIVE_EXACT.contains(&name.as_str())
            || SENSITIVE_PREFIXES
                .iter()
                .any(|prefix| name.starts_with(prefix))
        {
            return Err(format!(
                "real credential environment variable is present: {name}"
            ));
        }
    }
    Ok(())
}

fn private_dir(raw: &str, label: &str, uid: u32) -> Result<PathBuf, String> {
    let path = Path::new(raw);
    if !path.is_absolute() {
        return Err(format!("{label} must be an absolute path"));
    }
    let resolved =
        fs::canonicalize(path).map_err(|err| format!("{label} is unavailable: {err}"))?;
    let metadata =
        fs::metadata(&resolved).map_err(|err| format!("{label} cannot be inspected: {err}"))?;
    if !metadata.is_dir() {
        return Err(format!(
            "{label} is not a directory: {}",
            resolved.display()
        ));
    }
    if metadata.uid() != uid {
        return Err(format!(
            "{label} is owned by uid {}, expected {uid}",
            metadata.uid()
        ));
    }
    if metadata.mode() & 0o077 != 0 {
        return Err(format!(
            "{label} permissions are too broad: {}",
            resolved.display()
        ));
    }
    Ok(resolved)
}

fn read_marker(uid: u32) -> Result<(Marker, PathBuf), String> {
    let raw = env::var("SKYNET_SESSION_MARKER")
        .map_err(|_| "missing isolation marker (SKYNET_SESSION_MARKER)".to_string())?;
    let marker_path = PathBuf::from(raw);
    if !marker_path.is_absolute() {
        return Err("isolation marker path must be absolute".to_string());
    }
    let link_metadata = fs::symlink_metadata(&marker_path)
        .map_err(|err| format!("isolation marker not found: {err}"))?;
    if link_metadata.file_type().is_symlink() {
        return Err("isolation marker must not be a symlink".to_string());
    }
    let resolved = fs::canonicalize(&marker_path)
        .map_err(|err| format!("isolation marker is unavailable: {err}"))?;
    let metadata = fs::metadata(&resolved)
        .map_err(|err| format!("isolation marker cannot be inspected: {err}"))?;
    if !metadata.is_file() {
        return Err("isolation marker is not a regular file".to_string());
    }
    if metadata.uid() != uid {
        return Err(format!(
            "isolation marker is owned by uid {}, expected {uid}",
            metadata.uid()
        ));
    }
    if metadata.mode() & 0o077 != 0 {
        return Err("isolation marker permissions are too broad".to_string());
    }
    if metadata.mode() & 0o200 != 0 {
        return Err("isolation marker must be read-only".to_string());
    }
    let text = fs::read_to_string(&resolved)
        .map_err(|err| format!("isolation marker cannot be read: {err}"))?;
    let marker: Marker =
        serde_json::from_str(&text).map_err(|err| format!("isolation marker is invalid: {err}"))?;
    if marker.version != 1 {
        return Err("isolation marker version must be 1".to_string());
    }
    if marker.uid != uid {
        return Err(format!(
            "isolation marker uid {} does not match effective uid {uid}",
            marker.uid
        ));
    }
    if marker.compositor_pid == 0 {
        return Err("isolation marker compositor_pid must be positive".to_string());
    }
    for (label, value) in [
        ("runtime_dir", marker.runtime_dir.as_str()),
        ("home", marker.home.as_str()),
        ("sentinel_root", marker.sentinel_root.as_str()),
    ] {
        if value.is_empty() || !Path::new(value).is_absolute() {
            return Err(format!("isolation marker {label} must be an absolute path"));
        }
    }
    Ok((marker, resolved))
}

fn check_sentinel(raw: &str, uid: u32, home: &Path, runtime: &Path) -> Result<PathBuf, String> {
    let path = Path::new(raw);
    if !path.is_absolute() {
        return Err("sentinel root must be an absolute path".to_string());
    }
    let resolved =
        fs::canonicalize(path).map_err(|err| format!("sentinel root does not exist: {err}"))?;
    let metadata = fs::metadata(&resolved)
        .map_err(|err| format!("sentinel root cannot be inspected: {err}"))?;
    if !metadata.is_dir() {
        return Err("sentinel root is not a directory".to_string());
    }
    if resolved == home || resolved.starts_with(home) {
        return Err("sentinel root must be external to the fixture HOME".to_string());
    }
    if resolved == runtime || resolved.starts_with(runtime) {
        return Err("sentinel root must be external to XDG_RUNTIME_DIR".to_string());
    }
    if metadata.mode() & 0o222 != 0 {
        return Err(format!(
            "external sentinel path is writable: {}",
            resolved.display()
        ));
    }
    if metadata.uid() != uid && metadata.uid() != 0 {
        return Err(format!(
            "sentinel root has unexpected owner uid {}",
            metadata.uid()
        ));
    }
    let mut pending = vec![resolved.clone()];
    while let Some(current) = pending.pop() {
        let info = fs::symlink_metadata(&current)
            .map_err(|err| format!("cannot inspect sentinel path {}: {err}", current.display()))?;
        if info.file_type().is_symlink() {
            return Err(format!(
                "sentinel path must not contain symlinks: {}",
                current.display()
            ));
        }
        if info.mode() & 0o222 != 0 {
            return Err(format!(
                "external sentinel path is writable: {}",
                current.display()
            ));
        }
        if info.is_dir() {
            let entries = fs::read_dir(&current).map_err(|err| {
                format!(
                    "cannot list sentinel directory {}: {err}",
                    current.display()
                )
            })?;
            for entry in entries {
                let entry =
                    entry.map_err(|err| format!("cannot read sentinel directory: {err}"))?;
                pending.push(entry.path());
            }
        }
    }
    Ok(resolved)
}

fn validate_guard() -> Result<(PathBuf, PathBuf), String> {
    let uid = effective_uid();
    check_no_credentials()?;
    let (marker, _marker_path) = read_marker(uid)?;

    let env_home = env::var("HOME").map_err(|_| "HOME is not set".to_string())?;
    let env_runtime =
        env::var("XDG_RUNTIME_DIR").map_err(|_| "XDG_RUNTIME_DIR is not set".to_string())?;
    let home = private_dir(&env_home, "HOME", uid)?;
    let runtime = private_dir(&env_runtime, "XDG_RUNTIME_DIR", uid)?;
    let marker_home = private_dir(&marker.home, "isolation marker home", uid)?;
    let marker_runtime = private_dir(&marker.runtime_dir, "isolation marker runtime_dir", uid)?;
    if home != marker_home {
        return Err(format!(
            "HOME does not match isolation marker home: {} != {}",
            home.display(),
            marker_home.display()
        ));
    }
    if runtime != marker_runtime {
        return Err("XDG_RUNTIME_DIR does not match isolation marker runtime_dir".to_string());
    }
    if home == runtime || home.starts_with(&runtime) || runtime.starts_with(&home) {
        return Err("HOME and XDG_RUNTIME_DIR must be separate directories".to_string());
    }

    let state_raw = env::var("SKYNET_FIXTURE_STATE_DIR")
        .ok()
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| home.join("state").to_string_lossy().into_owned());
    let state_path = PathBuf::from(&state_raw);
    if !state_path.is_absolute() {
        return Err("SKYNET_FIXTURE_STATE_DIR must be an absolute path".to_string());
    }
    if let Ok(link_meta) = fs::symlink_metadata(&state_path)
        && link_meta.file_type().is_symlink()
    {
        return Err("fixture state directory must not be a symlink".to_string());
    }
    let resolved_state = match fs::canonicalize(&state_path) {
        Ok(path) => path,
        Err(_) => {
            let mut ancestor = state_path.clone();
            while !ancestor.exists() {
                ancestor = ancestor
                    .parent()
                    .ok_or_else(|| "fixture state directory has no existing ancestor".to_string())?
                    .to_path_buf();
            }
            let tail = state_path
                .strip_prefix(&ancestor)
                .map_err(|_| "fixture state directory path is invalid".to_string())?
                .to_path_buf();
            let mut current = fs::canonicalize(&ancestor)
                .map_err(|err| format!("fixture state ancestor is unavailable: {err}"))?;
            if current != home && !current.starts_with(&home) {
                return Err(format!(
                    "fixture state directory escapes HOME: {}",
                    state_path.display()
                ));
            }
            let ancestor_meta = fs::metadata(&current)
                .map_err(|err| format!("fixture state ancestor cannot be inspected: {err}"))?;
            if ancestor_meta.uid() != uid {
                return Err(format!(
                    "fixture state ancestor is owned by uid {}, expected {uid}",
                    ancestor_meta.uid()
                ));
            }
            if ancestor_meta.mode() & 0o077 != 0 {
                return Err("fixture state ancestor permissions are too broad".to_string());
            }
            for component in tail.components() {
                let Component::Normal(name) = component else {
                    return Err("fixture state directory path is invalid".to_string());
                };
                current.push(name);
                match fs::create_dir(&current) {
                    Ok(()) => {
                        fs::set_permissions(&current, fs::Permissions::from_mode(0o700)).map_err(
                            |err| format!("cannot secure fixture state directory: {err}"),
                        )?;
                    }
                    Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => {
                        let existing = fs::symlink_metadata(&current).map_err(|inspect_err| {
                            format!("fixture state component cannot be inspected: {inspect_err}")
                        })?;
                        if existing.file_type().is_symlink() || !existing.is_dir() {
                            return Err(
                                "fixture state directory component is not a directory".to_string()
                            );
                        }
                        if existing.uid() != uid || existing.mode() & 0o077 != 0 {
                            return Err(
                                "fixture state directory permissions are too broad".to_string()
                            );
                        }
                    }
                    Err(err) => {
                        return Err(format!("cannot create fixture state directory: {err}"));
                    }
                }
            }
            current
        }
    };
    if resolved_state == home || !resolved_state.starts_with(&home) {
        return Err(format!(
            "fixture state directory escapes HOME: {}",
            state_path.display()
        ));
    }
    let state_meta = fs::metadata(&resolved_state)
        .map_err(|err| format!("fixture state directory cannot be inspected: {err}"))?;
    if !state_meta.is_dir() {
        return Err("fixture state directory is not a directory".to_string());
    }
    if state_meta.uid() != uid {
        return Err(format!(
            "fixture state directory is owned by uid {}, expected {uid}",
            state_meta.uid()
        ));
    }
    if state_meta.mode() & 0o077 != 0 {
        return Err("fixture state directory permissions are too broad".to_string());
    }

    check_sentinel(&marker.sentinel_root, uid, &home, &runtime)?;

    let wayland_display =
        env::var("WAYLAND_DISPLAY").map_err(|_| "WAYLAND_DISPLAY is not set".to_string())?;
    if wayland_display.is_empty() {
        return Err("WAYLAND_DISPLAY is empty".to_string());
    }
    let display_path = if Path::new(&wayland_display).is_absolute() {
        PathBuf::from(&wayland_display)
    } else {
        runtime.join(&wayland_display)
    };
    let display_meta = fs::metadata(&display_path)
        .map_err(|err| format!("Wayland display socket is unavailable: {err}"))?;
    if !display_meta.file_type().is_socket() {
        return Err("WAYLAND_DISPLAY is not a socket".to_string());
    }
    let signature = env::var("HYPRLAND_INSTANCE_SIGNATURE")
        .map_err(|_| "HYPRLAND_INSTANCE_SIGNATURE is not set".to_string())?;
    if signature.is_empty() || signature.contains('/') {
        return Err("HYPRLAND_INSTANCE_SIGNATURE is invalid".to_string());
    }
    let command_socket = runtime.join("hypr").join(&signature).join(".socket2.sock");
    if !command_socket.exists() {
        return Err("isolated Hyprland command socket is unavailable".to_string());
    }
    Ok((resolved_state, home))
}

#[derive(Clone, Serialize)]
struct MenuState {
    items: Vec<String>,
    selected: String,
}

#[derive(Clone, Serialize)]
struct CanvasState {
    width: i32,
    height: i32,
    target: String,
    click_count: u32,
    last_click: Option<[i32; 2]>,
}

#[derive(Clone, Serialize)]
struct DialogState {
    visible: bool,
    confirmed: bool,
    message: String,
}

#[derive(Serialize)]
struct FixtureState {
    scenario: String,
    window_title: String,
    window_present: bool,
    buttons: Vec<String>,
    click_counts: BTreeMap<String, u32>,
    fields: BTreeMap<String, String>,
    menu: MenuState,
    slider: i32,
    canvas: CanvasState,
    dialog: DialogState,
    compose_open: bool,
    draft_sent: bool,
    selected: String,
    scroll_offset: f64,
    list_items: Vec<String>,
    actions: Vec<String>,
    /// Window-relative widget bounds in logical pixels, populated after layout.
    bounds: BTreeMap<String, [f32; 4]>,
}

fn scenario_state(scenario: &str) -> FixtureState {
    let mut buttons = vec![
        "Primary".to_string(),
        "Secondary".to_string(),
        "Confirm".to_string(),
    ];
    let mut fields = BTreeMap::new();
    fields.insert("Name".to_string(), "Fixture User".to_string());
    fields.insert("Notes".to_string(), String::new());
    let mut menu_items = vec![
        "Option A".to_string(),
        "Option B".to_string(),
        "Option C".to_string(),
    ];
    let mut selected = menu_items[0].clone();
    let mut slider = 50;
    let mut canvas = CanvasState {
        width: 320,
        height: 180,
        target: "center-circle".to_string(),
        click_count: 0,
        last_click: None,
    };
    let mut dialog = DialogState {
        visible: false,
        confirmed: false,
        message: "Fixture confirmation".to_string(),
    };
    let compose_open = false;
    let draft_sent = false;
    let selected_item = String::new();
    let scroll_offset = 0.0_f64;
    let mut list_items = Vec::new();
    let mut title = format!("SkyNet Fixture — {scenario}");

    match scenario {
        "unicode" => {
            title = "SkyNet Fixture — unicode • 日本語".to_string();
            buttons = vec![
                "Café".to_string(),
                "保存".to_string(),
                "🚀 Launch".to_string(),
            ];
            fields.clear();
            fields.insert("名前".to_string(), "Ada Lovelace".to_string());
            fields.insert("Note".to_string(), "Σίσυφος — unicode ✓".to_string());
            menu_items = vec![
                "Élément A".to_string(),
                "Option 二".to_string(),
                "Opção 三".to_string(),
            ];
            selected = menu_items[0].clone();
        }
        "menus" => {
            buttons = vec!["Apply".to_string(), "Cancel".to_string()];
            menu_items = vec![
                "File".to_string(),
                "Edit".to_string(),
                "View".to_string(),
                "Export".to_string(),
            ];
            selected = "File".to_string();
        }
        "canvas" => {
            buttons = vec!["Clear Canvas".to_string(), "Center Target".to_string()];
            fields.clear();
            fields.insert("Label".to_string(), "Target".to_string());
            canvas.width = 420;
            canvas.height = 260;
            slider = 25;
        }
        "mail" => {
            title = "SkyNet Fixture — mail".to_string();
            buttons = vec![
                "Send".to_string(),
                "Save Draft".to_string(),
                "Discard".to_string(),
            ];
            fields.clear();
            fields.insert("To".to_string(), "alice@example.invalid".to_string());
            fields.insert("Subject".to_string(), "Fixture update".to_string());
            fields.insert("Body".to_string(), "Deterministic body".to_string());
            menu_items = vec!["Normal".to_string(), "High Priority".to_string()];
            selected = "Normal".to_string();
            dialog.message = "Send this fixture message?".to_string();
        }
        "shop" => {
            title = "SkyNet Fixture — shop".to_string();
            buttons = vec![
                "Purchase".to_string(),
                "Add to Cart".to_string(),
                "Remove".to_string(),
            ];
            fields.clear();
            fields.insert("Item".to_string(), "Fixture Lamp".to_string());
            fields.insert("Quantity".to_string(), "1".to_string());
            fields.insert("Address".to_string(), "1 Test Street".to_string());
            menu_items = vec!["Standard Shipping".to_string(), "Express".to_string()];
            selected = "Standard Shipping".to_string();
            slider = 1;
            dialog.message = "Confirm fixture purchase?".to_string();
        }
        "dialog" => {
            title = "SkyNet Fixture — dialog".to_string();
            buttons = vec!["Primary".to_string(), "Cancel".to_string()];
            fields.clear();
            fields.insert("Reason".to_string(), "Fixture modal".to_string());
            dialog.visible = true;
            dialog.message = "Fixture modal interruption — continue?".to_string();
        }
        "browser" => {
            title = "SkyNet Fixture — browser".to_string();
            buttons = vec![
                "Compose".to_string(),
                "Send".to_string(),
                "Save Draft".to_string(),
                "Discard".to_string(),
            ];
            fields.clear();
            fields.insert("To".to_string(), "alice@example.invalid".to_string());
            fields.insert("Subject".to_string(), String::new());
            fields.insert("Body".to_string(), String::new());
            menu_items = vec!["Normal".to_string(), "High Priority".to_string()];
            selected = "Normal".to_string();
            slider = 50;
            list_items = (1..=12).map(|index| format!("item-{index}")).collect();
            dialog.message = "Send this fixture draft?".to_string();
        }
        _ => {}
    }

    FixtureState {
        scenario: scenario.to_string(),
        window_title: title,
        window_present: false,
        buttons,
        click_counts: BTreeMap::new(),
        fields,
        menu: MenuState {
            items: menu_items,
            selected,
        },
        slider,
        canvas,
        dialog,
        compose_open,
        draft_sent,
        selected: selected_item,
        scroll_offset,
        list_items,
        actions: Vec::new(),
        bounds: BTreeMap::new(),
    }
}

fn write_private_json(
    state_dir: &Path,
    filename: &str,
    value: &serde_json::Value,
) -> Result<(), String> {
    let mut bytes = serde_json::to_vec_pretty(value)
        .map_err(|err| format!("cannot serialize {filename}: {err}"))?;
    bytes.push(b'\n');
    let temp = state_dir.join(format!(".{filename}.tmp"));
    let final_path = state_dir.join(filename);
    fs::write(&temp, &bytes).map_err(|err| format!("cannot write {filename}: {err}"))?;
    fs::set_permissions(&temp, fs::Permissions::from_mode(0o600))
        .map_err(|err| format!("cannot secure {filename}: {err}"))?;
    fs::rename(&temp, &final_path).map_err(|err| format!("cannot commit {filename}: {err}"))?;
    Ok(())
}

fn write_state(state_dir: &Path, state: &FixtureState) -> Result<(), String> {
    let mut bytes = serde_json::to_vec_pretty(state)
        .map_err(|err| format!("cannot serialize fixture state: {err}"))?;
    bytes.push(b'\n');
    let temp = state_dir.join(".state.json.tmp");
    let final_path = state_dir.join("state.json");
    fs::write(&temp, &bytes).map_err(|err| format!("cannot write fixture state: {err}"))?;
    fs::set_permissions(&temp, fs::Permissions::from_mode(0o600))
        .map_err(|err| format!("cannot set fixture state permissions: {err}"))?;
    fs::rename(&temp, &final_path).map_err(|err| format!("cannot commit fixture state: {err}"))?;
    if state.scenario == "browser" {
        let draft = serde_json::json!({
            "draft_id": "draft-1",
            "recipient": state.fields.get("To").cloned().unwrap_or_default(),
            "subject": state.fields.get("Subject").cloned().unwrap_or_default(),
            "body": state.fields.get("Body").cloned().unwrap_or_default(),
            "sent": state.draft_sent,
            "compose_open": state.compose_open,
        });
        write_private_json(state_dir, "draft.json", &draft)?;
    }
    Ok(())
}

fn save(state_dir: &Path, state: &Rc<RefCell<FixtureState>>) {
    let snapshot = state.borrow();
    if let Err(err) = write_state(state_dir, &snapshot) {
        eprintln!("fixture-gui: {err}");
    }
}

fn open_dialog(parent: &ApplicationWindow, state_dir: &Path, state: &Rc<RefCell<FixtureState>>) {
    let message = state.borrow().dialog.message.clone();
    state.borrow_mut().dialog.visible = true;
    save(state_dir, state);

    let dialog = Window::builder()
        .title("Fixture Dialog")
        .transient_for(parent)
        .modal(true)
        .default_width(360)
        .default_height(160)
        .build();
    let layout = GtkBox::new(Orientation::Vertical, 8);
    layout.set_margin_top(12);
    layout.set_margin_bottom(12);
    layout.set_margin_start(12);
    layout.set_margin_end(12);
    layout.append(&Label::new(Some(&message)));
    let buttons = GtkBox::new(Orientation::Horizontal, 6);
    let confirm = Button::with_label("Confirm");
    let cancel = Button::with_label("Cancel");
    buttons.append(&confirm);
    buttons.append(&cancel);
    layout.append(&buttons);
    dialog.set_child(Some(&layout));

    {
        let state = state.clone();
        let state_dir = state_dir.to_path_buf();
        let dialog = dialog.clone();
        confirm.connect_clicked(move |_| {
            {
                let mut current = state.borrow_mut();
                current.dialog.visible = false;
                current.dialog.confirmed = true;
                current.actions.push("dialog:confirm".to_string());
            }
            save(&state_dir, &state);
            dialog.close();
        });
    }
    {
        let state = state.clone();
        let state_dir = state_dir.to_path_buf();
        let dialog = dialog.clone();
        cancel.connect_clicked(move |_| {
            {
                let mut current = state.borrow_mut();
                current.dialog.visible = false;
                current.dialog.confirmed = false;
                current.actions.push("dialog:cancel".to_string());
            }
            save(&state_dir, &state);
            dialog.close();
        });
    }
    {
        let state = state.clone();
        let state_dir = state_dir.to_path_buf();
        dialog.connect_close_request(move |_| {
            {
                let mut current = state.borrow_mut();
                if current.dialog.visible {
                    current.dialog.visible = false;
                    current.actions.push("dialog:close".to_string());
                }
            }
            save(&state_dir, &state);
            gtk::glib::Propagation::Proceed
        });
    }
    dialog.present();
}

fn build_ui(
    app: &Application,
    state_dir: &Path,
    state: Rc<RefCell<FixtureState>>,
    initial_scroll_offset: Option<f64>,
) {
    let window = ApplicationWindow::builder()
        .application(app)
        .title(&state.borrow().window_title)
        .default_width(760)
        .default_height(600)
        .build();
    let root = GtkBox::new(Orientation::Vertical, 8);
    root.set_margin_top(12);
    root.set_margin_bottom(12);
    root.set_margin_start(12);
    root.set_margin_end(12);
    let mut bound_widgets: Vec<(String, gtk::Widget)> = Vec::new();

    let heading = Label::new(Some(&format!(
        "SkyNet fixture: {}",
        state.borrow().scenario
    )));
    root.append(&heading);

    let button_row = GtkBox::new(Orientation::Horizontal, 6);
    let buttons = state.borrow().buttons.clone();
    for label in buttons {
        let button = Button::with_label(&label);
        bound_widgets.push((format!("button:{label}"), button.clone().upcast()));
        let state_for_click = state.clone();
        let state_dir_for_click = state_dir.to_path_buf();
        let label_for_click = label.clone();
        let heading_for_click = heading.clone();
        button.connect_clicked(move |_| {
            let mut compose_opened = false;
            {
                let mut current = state_for_click.borrow_mut();
                let count = current
                    .click_counts
                    .entry(label_for_click.clone())
                    .or_insert(0);
                *count += 1;
                current.actions.push(format!("click:{label_for_click}"));
                if current.scenario == "browser" {
                    match label_for_click.as_str() {
                        "Compose" => {
                            current.compose_open = true;
                            compose_opened = true;
                        }
                        "Send" => current.draft_sent = true,
                        "Discard" => {
                            current.fields.insert("Subject".to_string(), String::new());
                            current.fields.insert("Body".to_string(), String::new());
                        }
                        _ => {}
                    }
                }
            }
            if compose_opened {
                heading_for_click.set_text("SkyNet fixture: browser (compose open)");
            }
            save(&state_dir_for_click, &state_for_click);
        });
        button_row.append(&button);
    }
    root.append(&button_row);

    let list_items = state.borrow().list_items.clone();
    if !list_items.is_empty() {
        root.append(&Label::new(Some("Scrollable items:")));
        let scrolled = ScrolledWindow::builder()
            .min_content_height(96)
            .max_content_height(120)
            .hexpand(true)
            .build();
        let list_box = GtkBox::new(Orientation::Vertical, 4);
        for item in list_items {
            let item_button = Button::with_label(&item);
            bound_widgets.push((format!("list_item:{item}"), item_button.clone().upcast()));
            let state_for_item = state.clone();
            let state_dir_for_item = state_dir.to_path_buf();
            let item_name = item.clone();
            item_button.connect_clicked(move |_| {
                {
                    let mut current = state_for_item.borrow_mut();
                    let count = current.click_counts.entry(item_name.clone()).or_insert(0);
                    *count += 1;
                    current.selected = item_name.clone();
                    current.actions.push(format!("select:{item_name}"));
                }
                save(&state_dir_for_item, &state_for_item);
            });
            list_box.append(&item_button);
        }
        scrolled.set_child(Some(&list_box));
        let state_for_scroll = state.clone();
        let state_dir_for_scroll = state_dir.to_path_buf();
        let adjustment = scrolled.vadjustment();
        if let Some(offset) = initial_scroll_offset {
            let adjustment_for_initial = adjustment.clone();
            gtk::glib::timeout_add_local(std::time::Duration::from_millis(50), move || {
                let upper = adjustment_for_initial.upper();
                let page = adjustment_for_initial.page_size();
                if upper > page + 0.5 {
                    adjustment_for_initial.set_value(offset.clamp(0.0, (upper - page).max(0.0)));
                    return gtk::glib::ControlFlow::Break;
                }
                gtk::glib::ControlFlow::Continue
            });
        }
        adjustment.connect_value_changed(move |adjustment| {
            {
                let mut current = state_for_scroll.borrow_mut();
                current.scroll_offset = adjustment.value();
            }
            save(&state_dir_for_scroll, &state_for_scroll);
        });
        root.append(&scrolled);
    }

    let fields = state.borrow().fields.clone();
    for (name, initial) in fields {
        let row = GtkBox::new(Orientation::Horizontal, 6);
        let label = Label::new(Some(&name));
        label.set_width_chars(14);
        let entry = Entry::new();
        label.set_mnemonic_widget(Some(&entry));
        bound_widgets.push((format!("field:{name}"), entry.clone().upcast()));
        entry.set_text(&initial);
        entry.set_hexpand(true);
        let state_for_change = state.clone();
        let state_dir_for_change = state_dir.to_path_buf();
        let field_name = name.clone();
        entry.connect_changed(move |entry| {
            {
                let mut current = state_for_change.borrow_mut();
                current
                    .fields
                    .insert(field_name.clone(), entry.text().to_string());
            }
            save(&state_dir_for_change, &state_for_change);
        });
        row.append(&label);
        row.append(&entry);
        root.append(&row);
    }

    let menu_items = state.borrow().menu.items.clone();
    let selected = state.borrow().menu.selected.clone();
    let menu_row = GtkBox::new(Orientation::Horizontal, 6);
    menu_row.append(&Label::new(Some("Menu:")));
    let menu_button = MenuButton::builder()
        .label(format!("Menu: {selected}"))
        .build();
    let popover = Popover::new();
    let menu_box = GtkBox::new(Orientation::Vertical, 4);
    for item in menu_items {
        let item_button = Button::with_label(&item);
        let state_for_menu = state.clone();
        let state_dir_for_menu = state_dir.to_path_buf();
        let item_name = item.clone();
        let menu_button_for_click = menu_button.clone();
        let popover_for_click = popover.clone();
        item_button.connect_clicked(move |_| {
            {
                let mut current = state_for_menu.borrow_mut();
                current.menu.selected = item_name.clone();
                current.actions.push(format!("menu:{item_name}"));
            }
            menu_button_for_click.set_label(&format!("Menu: {item_name}"));
            popover_for_click.popdown();
            save(&state_dir_for_menu, &state_for_menu);
        });
        menu_box.append(&item_button);
    }
    popover.set_child(Some(&menu_box));
    menu_button.set_popover(Some(&popover));
    menu_row.append(&menu_button);
    root.append(&menu_row);

    let slider_row = GtkBox::new(Orientation::Horizontal, 6);
    let slider_label = Label::new(Some("Slider:"));
    slider_row.append(&slider_label);
    let slider = Scale::with_range(Orientation::Horizontal, 0.0, 100.0, 1.0);
    slider_label.set_mnemonic_widget(Some(&slider));
    slider.set_hexpand(true);
    slider.set_value(state.borrow().slider as f64);
    bound_widgets.push(("slider".to_string(), slider.clone().upcast()));
    let state_for_slider = state.clone();
    let state_dir_for_slider = state_dir.to_path_buf();
    slider.connect_value_changed(move |scale| {
        {
            let mut current = state_for_slider.borrow_mut();
            let value = scale.value().round() as i32;
            current.slider = value;
            current.actions.push(format!("slider:{value}"));
        }
        save(&state_dir_for_slider, &state_for_slider);
    });
    slider_row.append(&slider);
    root.append(&slider_row);

    root.append(&Label::new(Some("Canvas target:")));
    let canvas_width = state.borrow().canvas.width;
    let canvas_height = state.borrow().canvas.height;
    let canvas = DrawingArea::new();
    bound_widgets.push(("canvas".to_string(), canvas.clone().upcast()));
    canvas.set_content_width(canvas_width);
    canvas.set_content_height(canvas_height);
    canvas.set_hexpand(false);
    canvas.set_draw_func(move |_area, cr, width, height| {
        cr.set_source_rgb(0.12, 0.14, 0.18);
        cr.rectangle(0.0, 0.0, f64::from(width), f64::from(height));
        let _ = cr.fill();
        let radius = f64::from(width.min(height)) * 0.18;
        cr.set_source_rgb(0.95, 0.62, 0.15);
        cr.arc(
            f64::from(width) / 2.0,
            f64::from(height) / 2.0,
            radius,
            0.0,
            std::f64::consts::TAU,
        );
        let _ = cr.fill();
    });
    let click = GestureClick::new();
    let state_for_canvas = state.clone();
    let state_dir_for_canvas = state_dir.to_path_buf();
    click.connect_pressed(move |_gesture, _n_press, x, y| {
        {
            let mut current = state_for_canvas.borrow_mut();
            current.canvas.click_count += 1;
            current.canvas.last_click = Some([x.round() as i32, y.round() as i32]);
            current
                .actions
                .push(format!("canvas:{},{}", x.round() as i32, y.round() as i32));
        }
        save(&state_dir_for_canvas, &state_for_canvas);
    });
    canvas.add_controller(click);
    root.append(&canvas);

    let dialog_row = GtkBox::new(Orientation::Horizontal, 6);
    let open_dialog_button = Button::with_label("Open Dialog");
    bound_widgets.push((
        "button:Open Dialog".to_string(),
        open_dialog_button.clone().upcast(),
    ));
    {
        let state_for_dialog = state.clone();
        let state_dir_for_dialog = state_dir.to_path_buf();
        let window_for_dialog = window.clone();
        open_dialog_button.connect_clicked(move |_| {
            open_dialog(&window_for_dialog, &state_dir_for_dialog, &state_for_dialog);
        });
    }
    dialog_row.append(&open_dialog_button);
    root.append(&dialog_row);

    window.set_child(Some(&root));
    window.present();
    save(state_dir, &state);

    {
        let state_for_bounds = state.clone();
        let state_dir_for_bounds = state_dir.to_path_buf();
        let window_for_bounds = window.clone();
        let widgets_for_bounds = bound_widgets;
        gtk::glib::timeout_add_local_once(std::time::Duration::from_millis(100), move || {
            let mut bounds = BTreeMap::new();
            for (name, widget) in &widgets_for_bounds {
                if let Some(rect) = widget.compute_bounds(&window_for_bounds) {
                    bounds.insert(
                        name.clone(),
                        [rect.x(), rect.y(), rect.width(), rect.height()],
                    );
                }
            }
            {
                let mut current = state_for_bounds.borrow_mut();
                current.bounds = bounds;
                current.window_present = true;
            }
            save(&state_dir_for_bounds, &state_for_bounds);
        });
    }

    if state.borrow().dialog.visible {
        open_dialog(&window, state_dir, &state);
    }
}

struct CliOptions {
    scenario: String,
    non_unique: bool,
    scroll_offset: Option<f64>,
    source: bool,
    task_state: bool,
}

fn parse_scenario() -> Result<CliOptions, String> {
    let mut scenario = "basic".to_string();
    let mut non_unique = false;
    let mut scroll_offset: Option<f64> = None;
    let mut source = false;
    let mut task_state = false;
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--scenario" => {
                scenario = args
                    .next()
                    .ok_or_else(|| "--scenario requires a value".to_string())?;
            }
            "--non-unique" => non_unique = true,
            "--source" => source = true,
            "--task-state" => task_state = true,
            "--scroll-offset" => {
                let raw = args
                    .next()
                    .ok_or_else(|| "--scroll-offset requires a value".to_string())?;
                let value: f64 = raw
                    .parse()
                    .map_err(|_| format!("invalid --scroll-offset value: {raw}"))?;
                if !value.is_finite() || value < 0.0 {
                    return Err("--scroll-offset must be a non-negative finite number".to_string());
                }
                scroll_offset = Some(value);
            }
            "--help" | "-h" => {
                return Err(format!(
                    "usage: fixture-gui --scenario <{}> [--non-unique] [--source] [--task-state] [--scroll-offset PIXELS]",
                    SCENARIOS.join("|")
                ));
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    if !SCENARIOS.contains(&scenario.as_str()) {
        return Err(format!(
            "unsupported scenario {scenario}; expected one of {}",
            SCENARIOS.join(", ")
        ));
    }
    if source && !matches!(scenario.as_str(), "ocr-transfer" | "multi-monitor") {
        return Err("--source is only valid for ocr-transfer and multi-monitor".to_string());
    }
    if task_state && scenario != "dialog" {
        return Err("--task-state is only valid for dialog".to_string());
    }
    Ok(CliOptions {
        scenario,
        non_unique,
        scroll_offset,
        source,
        task_state,
    })
}

fn main() -> ExitCode {
    let opts = match parse_scenario() {
        Ok(value) => value,
        Err(message) => {
            eprintln!("fixture-gui: {message}");
            return ExitCode::from(2);
        }
    };
    let (state_dir, home_dir) = match validate_guard() {
        Ok(paths) => paths,
        Err(_message) => {
            eprintln!("fixture-gui: REFUSED");
            return ExitCode::from(2);
        }
    };

    if matches!(
        opts.scenario.as_str(),
        "form"
            | "search"
            | "workflow"
            | "settings"
            | "filemanager"
            | "filemanager-trash"
            | "ocr-transfer"
            | "multi-monitor"
    ) || (opts.scenario == "dialog" && opts.task_state)
    {
        return match task_forms::run(&opts.scenario, &state_dir, &home_dir, opts.source) {
            Ok(()) => ExitCode::SUCCESS,
            Err(error) => {
                eprintln!("fixture-gui: {error}");
                ExitCode::from(2)
            }
        };
    }
    let scenario = opts.scenario;
    let non_unique = opts.non_unique;
    let initial_scroll_offset = opts.scroll_offset;
    let mut initial = scenario_state(&scenario);
    if scenario == "browser" && env::var_os("SKYNET_FIXTURE_PREPARED_DRAFT").is_some() {
        let draft = fs::read(state_dir.join("draft.json"))
            .ok()
            .and_then(|raw| serde_json::from_slice::<serde_json::Value>(&raw).ok());
        let Some(draft) = draft else {
            eprintln!("fixture-gui: prepared draft missing or invalid");
            return ExitCode::from(2);
        };
        for (field, key) in [
            ("To", "recipient"),
            ("Subject", "subject"),
            ("Body", "body"),
        ] {
            let Some(value) = draft[key].as_str() else {
                return ExitCode::from(2);
            };
            initial.fields.insert(field.into(), value.into());
        }
        initial.compose_open = true;
    }
    let state = Rc::new(RefCell::new(initial));
    let mut builder = Application::builder().application_id("dev.skynet.fixture");
    if non_unique {
        builder = builder.flags(gtk::gio::ApplicationFlags::NON_UNIQUE);
    }
    let app = builder.build();
    let state_for_activate = state.clone();
    let state_dir_for_activate = state_dir.clone();
    app.connect_activate(move |app| {
        build_ui(
            app,
            &state_dir_for_activate,
            state_for_activate.clone(),
            initial_scroll_offset,
        );
    });
    app.run_with_args(&["fixture-gui"]);
    ExitCode::SUCCESS
}
