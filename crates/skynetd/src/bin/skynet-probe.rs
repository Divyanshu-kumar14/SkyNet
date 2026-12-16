//! Probe the compositor's advertised Wayland globals.
//!
//! Exit codes: `0` native input is available, `2` the registry could not be
//! read, `3` native input is missing and the daemon must refuse to start.

use std::process::ExitCode;

use serde_json::{Value, json};
use skynetd::wayland::{
    Capabilities, GLOBAL_SHORTCUTS_GLOBAL, ProbeError, SCREENCOPY_GLOBAL, TOPLEVEL_EXPORT_GLOBAL,
    VIRTUAL_KEYBOARD_GLOBAL, VIRTUAL_POINTER_GLOBAL,
};

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("skynet-probe: {error}");
            match error {
                ProbeError::MissingNativeInput(_) => ExitCode::from(3),
                ProbeError::Connect(_) | ProbeError::Globals(_) => ExitCode::from(2),
            }
        }
    }
}

fn run() -> Result<(), ProbeError> {
    let capabilities = skynetd::wayland::probe()?;
    println!(
        "{}",
        serde_json::to_string_pretty(&report(&capabilities)).expect("probe report is valid JSON")
    );

    // The daemon uses this same gate; a probe run must fail exactly when it would.
    capabilities.require_native_input()
}

/// Build the machine-readable report. The `globals` keys are the literal
/// Wayland interface names so the report proves what the registry advertised.
fn report(capabilities: &Capabilities) -> Value {
    json!({
        "capabilities": {
            "screencopy": capabilities.screencopy,
            "virtual_pointer": capabilities.virtual_pointer,
            "virtual_keyboard": capabilities.virtual_keyboard,
            "toplevel_export": capabilities.toplevel_export,
            "global_shortcuts": capabilities.global_shortcuts,
        },
        "globals": {
            SCREENCOPY_GLOBAL: capabilities.screencopy,
            VIRTUAL_POINTER_GLOBAL: capabilities.virtual_pointer,
            VIRTUAL_KEYBOARD_GLOBAL: capabilities.virtual_keyboard,
            TOPLEVEL_EXPORT_GLOBAL: capabilities.toplevel_export,
            GLOBAL_SHORTCUTS_GLOBAL: capabilities.global_shortcuts,
        },
        "missing_native_input": capabilities.missing_native_input(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_uses_literal_wayland_interface_names() {
        let capabilities = Capabilities {
            screencopy: Some(3),
            virtual_pointer: Some(2),
            virtual_keyboard: Some(1),
            toplevel_export: Some(2),
            global_shortcuts: Some(1),
        };
        let report = report(&capabilities);

        for (interface, version) in [
            (SCREENCOPY_GLOBAL, 3),
            (VIRTUAL_POINTER_GLOBAL, 2),
            (VIRTUAL_KEYBOARD_GLOBAL, 1),
            (TOPLEVEL_EXPORT_GLOBAL, 2),
            (GLOBAL_SHORTCUTS_GLOBAL, 1),
        ] {
            assert_eq!(
                report["globals"][interface], version,
                "missing actual interface name {interface}"
            );
        }
        assert!(
            report["globals"].get("SCREENCOPY_GLOBAL").is_none(),
            "the report must not serialize Rust constant identifiers"
        );
        assert_eq!(report["missing_native_input"], json!([]));
    }

    #[test]
    fn report_names_missing_native_input() {
        let capabilities = Capabilities {
            screencopy: Some(3),
            ..Capabilities::default()
        };
        let report = report(&capabilities);
        assert_eq!(
            report["missing_native_input"],
            json!([VIRTUAL_POINTER_GLOBAL, VIRTUAL_KEYBOARD_GLOBAL])
        );
    }
}
