//! Native virtual-keyboard support.
//!
//! The keyboard advertises an explicit xkbcommon keymap through
//! `zwp_virtual_keyboard_v1.keymap` in a sealed-lifetime memfd (kept open
//! through the flush), sends evdev keycodes, and keeps an xkbcommon state to
//! serialize modifier updates after every key event.

use std::os::fd::AsFd;
use std::time::Instant;

use rustix::fs::{MemfdFlags, ftruncate, memfd_create};
use rustix::io::pwrite;
use wayland_client::protocol::{wl_keyboard, wl_seat};
use wayland_client::{Connection, Dispatch, QueueHandle};
use wayland_protocols_misc::zwp_virtual_keyboard_v1::client::{
    zwp_virtual_keyboard_manager_v1::ZwpVirtualKeyboardManagerV1,
    zwp_virtual_keyboard_v1::ZwpVirtualKeyboardV1,
};
use xkbcommon::xkb::{self, KeyDirection, Keycode, State};

use crate::input::InputError;
use crate::input::keymap::Keymap;

/// A connected virtual keyboard bound to one keymap.
pub(crate) struct VirtualKeyboard {
    keyboard: ZwpVirtualKeyboardV1,
    state: State,
    started: Instant,
}

impl VirtualKeyboard {
    /// Create the keyboard and advertise `keymap` before any key event.
    pub(crate) fn create<D>(
        manager: &ZwpVirtualKeyboardManagerV1,
        seat: &wl_seat::WlSeat,
        qh: &QueueHandle<D>,
        connection: &Connection,
        keymap: &Keymap,
        started: Instant,
    ) -> Result<Self, InputError>
    where
        D: Dispatch<ZwpVirtualKeyboardV1, ()> + 'static,
    {
        let mut bytes = keymap.keymap_text().as_bytes().to_vec();
        bytes.push(0);
        let size = u32::try_from(bytes.len())
            .map_err(|_| InputError::Keymap("keymap is too large".to_owned()))?;
        let fd = memfd_create("skynet-keymap", MemfdFlags::CLOEXEC)
            .map_err(|error| InputError::Io(format!("keymap memfd: {error}")))?;
        ftruncate(&fd, bytes.len() as u64)
            .map_err(|error| InputError::Io(format!("keymap ftruncate: {error}")))?;
        let written = pwrite(&fd, &bytes, 0)
            .map_err(|error| InputError::Io(format!("keymap write: {error}")))?;
        if written != bytes.len() {
            return Err(InputError::Io(format!(
                "short keymap write: {written} of {}",
                bytes.len()
            )));
        }

        let keyboard = manager.create_virtual_keyboard(seat, qh, ());
        keyboard.keymap(wl_keyboard::KeymapFormat::XkbV1.into(), fd.as_fd(), size);
        keyboard.modifiers(0, 0, 0, 0);
        // Keep the memfd alive until the Wayland request carrying it is
        // flushed to the compositor.
        connection
            .flush()
            .map_err(|error| InputError::Wayland(format!("flush keymap: {error}")))?;
        drop(fd);

        let state = keymap.new_state();
        Ok(Self {
            keyboard,
            state,
            started,
        })
    }

    pub(crate) fn key(&mut self, keycode: u32, pressed: bool) -> Result<(), InputError> {
        let time = self.time_ms();
        self.keyboard.key(
            time,
            keycode,
            if pressed {
                wl_keyboard::KeyState::Pressed.into()
            } else {
                wl_keyboard::KeyState::Released.into()
            },
        );
        let xkb_keycode = keycode
            .checked_add(8)
            .ok_or_else(|| InputError::InvalidAction("keycode overflow".to_owned()))?;
        let direction = if pressed {
            KeyDirection::Down
        } else {
            KeyDirection::Up
        };
        self.state.update_key(Keycode::new(xkb_keycode), direction);
        self.send_modifiers();
        Ok(())
    }

    pub(crate) fn set_modifiers(&mut self, depressed: u32, latched: u32, locked: u32, group: u32) {
        self.keyboard.modifiers(depressed, latched, locked, group);
    }

    fn send_modifiers(&mut self) {
        let depressed = self.state.serialize_mods(xkb::STATE_MODS_DEPRESSED);
        let latched = self.state.serialize_mods(xkb::STATE_MODS_LATCHED);
        let locked = self.state.serialize_mods(xkb::STATE_MODS_LOCKED);
        let group = self.state.serialize_layout(xkb::STATE_LAYOUT_EFFECTIVE);
        self.keyboard.modifiers(depressed, latched, locked, group);
    }

    fn time_ms(&self) -> u32 {
        self.started.elapsed().as_millis() as u32
    }
}

impl Drop for VirtualKeyboard {
    fn drop(&mut self) {
        self.keyboard.destroy();
    }
}
