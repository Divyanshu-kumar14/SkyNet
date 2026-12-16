//! Read-only Wayland capability probe.
//!
//! The probe inspects the advertised registry globals and their versions. It
//! never binds an input protocol and never injects an event.

use wayland_client::globals::{
    Global, GlobalError, GlobalList, GlobalListContents, registry_queue_init,
};
use wayland_client::protocol::wl_registry;
use wayland_client::{Connection, Dispatch, QueueHandle};

/// wlr-screencopy, used as the monitor capture fallback.
pub const SCREENCOPY_GLOBAL: &str = "zwlr_screencopy_manager_v1";
/// Absolute pointer injection.
pub const VIRTUAL_POINTER_GLOBAL: &str = "zwlr_virtual_pointer_manager_v1";
/// Keyboard injection.
pub const VIRTUAL_KEYBOARD_GLOBAL: &str = "zwp_virtual_keyboard_manager_v1";
/// Hyprland focused-window export.
pub const TOPLEVEL_EXPORT_GLOBAL: &str = "hyprland_toplevel_export_manager_v1";
/// Global stop shortcut registration.
pub const GLOBAL_SHORTCUTS_GLOBAL: &str = "hyprland_global_shortcuts_manager_v1";

/// Advertised protocol versions. `None` means the global is unavailable.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Capabilities {
    pub screencopy: Option<u32>,
    pub virtual_pointer: Option<u32>,
    pub virtual_keyboard: Option<u32>,
    pub toplevel_export: Option<u32>,
    pub global_shortcuts: Option<u32>,
}

impl Capabilities {
    /// Read capabilities from a live registry snapshot.
    pub fn from_globals(globals: &GlobalList) -> Self {
        globals.contents().with_list(Self::from_global_list)
    }

    /// Read capabilities from a registry snapshot.
    pub fn from_global_list(globals: &[Global]) -> Self {
        let mut capabilities = Self::default();
        for global in globals {
            let version = Some(global.version);
            match global.interface.as_str() {
                SCREENCOPY_GLOBAL => {
                    capabilities.screencopy = max_version(capabilities.screencopy, version)
                }
                VIRTUAL_POINTER_GLOBAL => {
                    capabilities.virtual_pointer =
                        max_version(capabilities.virtual_pointer, version)
                }
                VIRTUAL_KEYBOARD_GLOBAL => {
                    capabilities.virtual_keyboard =
                        max_version(capabilities.virtual_keyboard, version)
                }
                TOPLEVEL_EXPORT_GLOBAL => {
                    capabilities.toplevel_export =
                        max_version(capabilities.toplevel_export, version)
                }
                GLOBAL_SHORTCUTS_GLOBAL => {
                    capabilities.global_shortcuts =
                        max_version(capabilities.global_shortcuts, version)
                }
                _ => {}
            }
        }
        capabilities
    }

    /// Native input is mandatory; a session without it must refuse to start.
    pub fn missing_native_input(&self) -> Vec<&'static str> {
        let mut missing = Vec::new();
        if self.virtual_pointer.is_none() {
            missing.push(VIRTUAL_POINTER_GLOBAL);
        }
        if self.virtual_keyboard.is_none() {
            missing.push(VIRTUAL_KEYBOARD_GLOBAL);
        }
        missing
    }

    /// Startup gate for the daemon and the probe binary.
    pub fn require_native_input(&self) -> Result<(), ProbeError> {
        let missing = self.missing_native_input();
        if missing.is_empty() {
            Ok(())
        } else {
            Err(ProbeError::MissingNativeInput(missing))
        }
    }
}

fn max_version(current: Option<u32>, candidate: Option<u32>) -> Option<u32> {
    match (current, candidate) {
        (Some(current), Some(candidate)) => Some(current.max(candidate)),
        (None, candidate) => candidate,
        (current, None) => current,
    }
}

struct ProbeState;

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for ProbeState {
    fn event(
        _state: &mut Self,
        _proxy: &wl_registry::WlRegistry,
        _event: wl_registry::Event,
        _data: &GlobalListContents,
        _connection: &Connection,
        _queue: &QueueHandle<Self>,
    ) {
        // The globals helper maintains the list; the probe only reads it.
    }
}

/// Connect to the compositor and read the advertised registry globals.
pub fn probe() -> Result<Capabilities, ProbeError> {
    let connection = Connection::connect_to_env().map_err(ProbeError::Connect)?;
    let (globals, _queue) =
        registry_queue_init::<ProbeState>(&connection).map_err(ProbeError::Globals)?;
    Ok(Capabilities::from_globals(&globals))
}

/// Failure to probe or to satisfy the native-input gate.
#[derive(Debug)]
pub enum ProbeError {
    Connect(wayland_client::ConnectError),
    Globals(GlobalError),
    MissingNativeInput(Vec<&'static str>),
}

impl std::fmt::Display for ProbeError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Connect(error) => write!(
                formatter,
                "cannot connect to the Wayland compositor: {error}"
            ),
            Self::Globals(error) => {
                write!(formatter, "cannot read Wayland registry globals: {error}")
            }
            Self::MissingNativeInput(missing) => {
                write!(
                    formatter,
                    "missing native input protocols: {}",
                    missing.join(", ")
                )
            }
        }
    }
}

impl std::error::Error for ProbeError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Connect(error) => Some(error),
            Self::Globals(error) => Some(error),
            Self::MissingNativeInput(_) => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn global(interface: &str, version: u32) -> Global {
        Global {
            name: 1,
            interface: interface.to_owned(),
            version,
        }
    }

    #[test]
    fn capabilities_report_actual_advertised_versions() {
        let globals = [
            global(SCREENCOPY_GLOBAL, 3),
            global(VIRTUAL_POINTER_GLOBAL, 2),
            global(VIRTUAL_KEYBOARD_GLOBAL, 1),
            global(TOPLEVEL_EXPORT_GLOBAL, 2),
            global(GLOBAL_SHORTCUTS_GLOBAL, 1),
            global("wl_compositor", 6),
        ];
        let capabilities = Capabilities::from_global_list(&globals);
        assert_eq!(capabilities.screencopy, Some(3));
        assert_eq!(capabilities.virtual_pointer, Some(2));
        assert_eq!(capabilities.virtual_keyboard, Some(1));
        assert_eq!(capabilities.toplevel_export, Some(2));
        assert_eq!(capabilities.global_shortcuts, Some(1));
        assert!(capabilities.require_native_input().is_ok());
    }

    #[test]
    fn missing_native_input_is_refused_by_name() {
        let capabilities = Capabilities::from_global_list(&[global(SCREENCOPY_GLOBAL, 3)]);
        assert_eq!(
            capabilities.missing_native_input(),
            vec![VIRTUAL_POINTER_GLOBAL, VIRTUAL_KEYBOARD_GLOBAL]
        );
        match capabilities.require_native_input() {
            Err(ProbeError::MissingNativeInput(missing)) => assert_eq!(
                missing,
                vec![VIRTUAL_POINTER_GLOBAL, VIRTUAL_KEYBOARD_GLOBAL]
            ),
            other => panic!("expected a native-input refusal, got {other:?}"),
        }

        let pointer = Capabilities {
            virtual_pointer: Some(2),
            ..Capabilities::default()
        };
        assert_eq!(
            pointer.missing_native_input(),
            vec![VIRTUAL_KEYBOARD_GLOBAL]
        );
        assert!(pointer.require_native_input().is_err());

        let keyboard = Capabilities {
            virtual_keyboard: Some(1),
            ..Capabilities::default()
        };
        assert_eq!(
            keyboard.missing_native_input(),
            vec![VIRTUAL_POINTER_GLOBAL]
        );
        assert!(keyboard.require_native_input().is_err());
    }

    #[test]
    fn duplicate_globals_keep_the_highest_version() {
        let globals = [
            global(VIRTUAL_POINTER_GLOBAL, 1),
            global(VIRTUAL_POINTER_GLOBAL, 2),
        ];
        let capabilities = Capabilities::from_global_list(&globals);
        assert_eq!(capabilities.virtual_pointer, Some(2));
    }
}
