//! Protocol code generation from repository-vendored XML.
//!
//! All `wayland-scanner` invocation for this crate lives in this module. The
//! vendored `hyprland-toplevel-export-v1.xml` is expanded at compile time via
//! `wayland-scanner` proc macros (instead of a `build.rs`): the crate has no
//! build-script boundary and the macros keep generation inside this source
//! boundary. The protocol path is resolved relative to `CARGO_MANIFEST_DIR`
//! (`crates/skynetd`), hence the two-level relative path.

pub mod hyprland_toplevel_export {
    //! Hyprland focused-window export protocol client bindings.
    #![allow(
        dead_code,
        non_camel_case_types,
        non_upper_case_globals,
        non_snake_case,
        unused_imports,
        unused_unsafe,
        unused_variables,
        clippy::all
    )]

    use wayland_client;
    use wayland_client::protocol::*;
    use wayland_protocols_wlr::foreign_toplevel::v1::client::zwlr_foreign_toplevel_handle_v1;

    pub mod __interfaces {
        use wayland_client::protocol::__interfaces::*;
        use wayland_protocols_wlr::foreign_toplevel::v1::client::__interfaces::*;

        wayland_scanner::generate_interfaces!("../../proto/xml/hyprland-toplevel-export-v1.xml");
    }

    use self::__interfaces::*;

    wayland_scanner::generate_client_code!("../../proto/xml/hyprland-toplevel-export-v1.xml");
}

/// Virtual keyboard protocol bindings from `wayland-protocols-misc`.
///
/// Native input (Task 5) will bind `zwp_virtual_keyboard_manager_v1` through
/// this single protocol module.
pub mod virtual_keyboard {
    pub use wayland_protocols_misc::zwp_virtual_keyboard_v1::client::*;
}
/// Hyprland global shortcut protocol client bindings.
///
/// Stop registration binds `hyprland_global_shortcuts_manager_v1` and listens
/// for `hyprland_global_shortcut_v1` pressed/released events.
pub mod hyprland_global_shortcuts {
    #![allow(
        dead_code,
        non_camel_case_types,
        non_upper_case_globals,
        non_snake_case,
        unused_imports,
        unused_unsafe,
        unused_variables,
        clippy::all
    )]

    use wayland_client;
    use wayland_client::protocol::*;

    pub mod __interfaces {
        use wayland_client::protocol::__interfaces::*;

        wayland_scanner::generate_interfaces!("../../proto/xml/hyprland-global-shortcuts-v1.xml");
    }

    use self::__interfaces::*;

    wayland_scanner::generate_client_code!("../../proto/xml/hyprland-global-shortcuts-v1.xml");
}
