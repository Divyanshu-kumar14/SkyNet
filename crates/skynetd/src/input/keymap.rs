//! Explicit xkbcommon keymaps and inverse character/keysym resolution.
//!
//! Synthetic keys are layout-dependent: a keycode has no portable character
//! meaning without the keymap. SkyNet compiles an explicit keymap (default
//! `us`, optionally another single layout such as `ru`), sends that exact
//! keymap to the compositor through `zwp_virtual_keyboard_v1.keymap`, and
//! resolves requested characters through the same keymap. Characters that are
//! not reachable in the configured layout are rejected explicitly; there is no
//! clipboard, IME, or arbitrary-Unicode fallback.

use std::collections::BTreeMap;

use skynet_protocol::MAX_TEXT_CHARS;
use xkbcommon::xkb::{self, KeyDirection, Keycode, Keymap as XkbKeymap, State};

use crate::input::InputError;

/// Offset added to an evdev keycode to obtain an xkbcommon keycode.
const XKB_KEYCODE_OFFSET: u32 = 8;

/// One key press with the modifier keycodes that must be held around it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeyStroke {
    /// Linux evdev keycode sent on the Wayland virtual-keyboard key event.
    pub keycode: u32,
    /// Linux evdev keycodes for modifiers held while the key is pressed.
    pub modifiers: Vec<u32>,
}

/// An explicit xkbcommon keymap used for synthetic keyboard input.
#[derive(Clone)]
pub struct Keymap {
    layout: String,
    variant: String,
    keymap: XkbKeymap,
    keymap_text: String,
    chars: BTreeMap<char, KeyStroke>,
    keysym_strokes: BTreeMap<u32, KeyStroke>,
    modifier_tokens: BTreeMap<&'static str, u32>,
}

impl Keymap {
    /// Compile the explicit `us` layout.
    pub fn us() -> Result<Self, InputError> {
        Self::named("us", "")
    }

    /// Compile a single explicit layout/variant and build its inverse maps.
    pub fn named(layout: &str, variant: &str) -> Result<Self, InputError> {
        if layout.trim().is_empty() {
            return Err(InputError::Keymap(
                "keyboard layout must not be empty".to_owned(),
            ));
        }
        let context = xkb::Context::new(xkb::CONTEXT_NO_FLAGS);
        let keymap = XkbKeymap::new_from_names(
            &context,
            &"evdev",
            &"pc105",
            &layout,
            &variant,
            Some(String::new()),
            xkb::KEYMAP_COMPILE_NO_FLAGS,
        )
        .ok_or_else(|| {
            InputError::Keymap(format!(
                "cannot compile xkb keymap for layout {layout:?} variant {variant:?}"
            ))
        })?;
        let keymap_text = keymap.get_as_string(xkb::KEYMAP_FORMAT_TEXT_V1);
        Self::from_keymap(layout.to_owned(), variant.to_owned(), keymap, keymap_text)
    }

    /// Create a fresh xkbcommon state bound to this keymap.
    pub(crate) fn new_state(&self) -> State {
        State::new(&self.keymap)
    }

    fn from_keymap(
        layout: String,
        variant: String,
        keymap: XkbKeymap,
        keymap_text: String,
    ) -> Result<Self, InputError> {
        let keycodes = collect_keycodes(&keymap);
        if keycodes.is_empty() {
            return Err(InputError::Keymap("compiled keymap has no keys".to_owned()));
        }

        let mut modifier_keys = BTreeMap::new();
        for name in [
            "Shift_L",
            "Shift_R",
            "Control_L",
            "Control_R",
            "Alt_L",
            "Alt_R",
            "Super_L",
            "Super_R",
            "ISO_Level3_Shift",
            "ISO_Level5_Shift",
        ] {
            let Some(xkb_keycode) = find_keycode_for_keysym_name(&keymap, &keycodes, name) else {
                continue;
            };
            let mut state = State::new(&keymap);
            state.update_key(Keycode::new(xkb_keycode), KeyDirection::Down);
            let depressed = state.serialize_mods(xkb::STATE_MODS_DEPRESSED);
            if depressed == 0 {
                continue;
            }
            let evdev = xkb_keycode
                .checked_sub(XKB_KEYCODE_OFFSET)
                .ok_or_else(|| InputError::Keymap("invalid modifier keycode".to_owned()))?;
            for index in 0..keymap.num_mods() {
                let bit = 1_u32 << index;
                if depressed & bit != 0 {
                    modifier_keys.entry(bit).or_insert(evdev);
                }
            }
        }

        let modifier_for = |name: &str| -> Result<u32, InputError> {
            let xkb_keycode =
                find_keycode_for_keysym_name(&keymap, &keycodes, name).ok_or_else(|| {
                    InputError::Keymap(format!("layout {layout:?} has no {name} modifier key"))
                })?;
            Ok(xkb_keycode - XKB_KEYCODE_OFFSET)
        };
        let mut modifier_tokens = BTreeMap::new();
        modifier_tokens.insert("CTRL", modifier_for("Control_L")?);
        modifier_tokens.insert("SHIFT", modifier_for("Shift_L")?);
        modifier_tokens.insert("ALT", modifier_for("Alt_L")?);
        modifier_tokens.insert("SUPER", modifier_for("Super_L")?);
        if let Ok(altgr) = modifier_for("ISO_Level3_Shift") {
            modifier_tokens.insert("ALTGR", altgr);
        }

        let mut keysym_strokes: BTreeMap<u32, KeyStroke> = BTreeMap::new();
        let mut chars: BTreeMap<char, KeyStroke> = BTreeMap::new();

        for xkb_keycode in &keycodes {
            let key = Keycode::new(*xkb_keycode);
            let evdev = xkb_keycode
                .checked_sub(XKB_KEYCODE_OFFSET)
                .ok_or_else(|| InputError::Keymap("invalid keycode in keymap".to_owned()))?;
            let levels = keymap.num_levels_for_key(key, 0);
            for level in 0..levels {
                let mut masks = [0_u32; 64];
                let count = keymap.key_get_mods_for_level(key, 0, level, &mut masks);
                let mut best_modifiers: Option<Vec<u32>> = None;
                for mask in &masks[..count] {
                    let Some(modifiers) = modifiers_from_mask(*mask, &modifier_keys) else {
                        continue;
                    };
                    let replace = best_modifiers.as_ref().is_none_or(|current| {
                        modifiers.len() < current.len()
                            || (modifiers.len() == current.len() && modifiers < *current)
                    });
                    if replace {
                        best_modifiers = Some(modifiers);
                    }
                }
                let Some(modifiers) = best_modifiers else {
                    continue;
                };
                for sym in keymap.key_get_syms_by_level(key, 0, level) {
                    if sym.raw() == 0 {
                        continue;
                    }
                    let stroke = KeyStroke {
                        keycode: evdev,
                        modifiers: modifiers.clone(),
                    };
                    keysym_strokes
                        .entry(sym.raw())
                        .and_modify(|existing| {
                            if stroke.modifiers.len() < existing.modifiers.len()
                                || (stroke.modifiers.len() == existing.modifiers.len()
                                    && stroke.keycode < existing.keycode)
                            {
                                *existing = stroke.clone();
                            }
                        })
                        .or_insert_with(|| stroke.clone());

                    let rendered = xkb::keysym_to_utf8(*sym);
                    let mut rendered_chars = rendered.chars();
                    if let (Some(character), None) = (rendered_chars.next(), rendered_chars.next())
                        && !character.is_control()
                    {
                        chars
                            .entry(character)
                            .and_modify(|existing| {
                                if stroke.modifiers.len() < existing.modifiers.len()
                                    || (stroke.modifiers.len() == existing.modifiers.len()
                                        && stroke.keycode < existing.keycode)
                                {
                                    *existing = stroke.clone();
                                }
                            })
                            .or_insert_with(|| stroke.clone());
                    }
                }
            }
        }

        if !chars.contains_key(&' ') {
            return Err(InputError::Keymap(format!(
                "layout {layout:?} did not map the space key"
            )));
        }

        Ok(Self {
            layout,
            variant,
            keymap,
            keymap_text,
            chars,
            keysym_strokes,
            modifier_tokens,
        })
    }

    pub fn layout(&self) -> &str {
        &self.layout
    }

    pub fn variant(&self) -> &str {
        &self.variant
    }

    /// The xkb keymap text sent to the compositor (without the trailing NUL).
    pub fn keymap_text(&self) -> &str {
        &self.keymap_text
    }

    /// Resolve text to individual key strokes, rejecting any character that is
    /// not reachable in this keymap. Resolution completes before any event is
    /// injected so an unsupported character cannot leave partial input.
    pub fn resolve_text(&self, text: &str) -> Result<Vec<KeyStroke>, InputError> {
        let length = text.chars().count();
        if length == 0 {
            return Err(InputError::InvalidAction(
                "text must not be empty".to_owned(),
            ));
        }
        if length > MAX_TEXT_CHARS {
            return Err(InputError::TextTooLong {
                length,
                max: MAX_TEXT_CHARS,
            });
        }
        let mut strokes = Vec::with_capacity(length);
        for character in text.chars() {
            let stroke = match character {
                '\n' | '\r' => self.stroke_for_keysym_name("Return"),
                '\t' => self.stroke_for_keysym_name("Tab"),
                other => self.chars.get(&other).cloned(),
            };
            let Some(stroke) = stroke else {
                return Err(InputError::UnsupportedCharacter {
                    character,
                    layout: self.layout.clone(),
                });
            };
            strokes.push(stroke);
        }
        Ok(strokes)
    }

    /// Resolve one or more modifier tokens (for example `["SHIFT"]`) to their
    /// Linux evdev keycodes for a held-modifier action.
    pub fn resolve_modifier_keys(&self, keys: &[String]) -> Result<Vec<u32>, InputError> {
        if keys.is_empty() {
            return Err(InputError::InvalidAction(
                "hold keys must not be empty".to_owned(),
            ));
        }
        let mut keycodes = Vec::new();
        for raw in keys {
            let token = raw.trim();
            if token.is_empty() {
                return Err(InputError::UnsupportedKey("empty key token".to_owned()));
            }
            let upper = token.to_ascii_uppercase();
            let Some(modifier) = self.modifier_tokens.get(upper.as_str()) else {
                return Err(InputError::UnsupportedKey(format!(
                    "hold key {raw:?} is not a modifier"
                )));
            };
            if !keycodes.contains(modifier) {
                keycodes.push(*modifier);
            }
        }
        Ok(keycodes)
    }

    /// Resolve a fixed key chord such as `["CTRL", "S"]`.
    pub fn resolve_key_chord(&self, keys: &[String]) -> Result<KeyStroke, InputError> {
        if keys.is_empty() {
            return Err(InputError::InvalidAction(
                "keys must not be empty".to_owned(),
            ));
        }
        let mut modifiers = Vec::new();
        let mut final_stroke: Option<KeyStroke> = None;
        for raw in keys {
            let token = raw.trim();
            if token.is_empty() {
                return Err(InputError::UnsupportedKey("empty key token".to_owned()));
            }
            let upper = token.to_ascii_uppercase();
            if let Some(modifier) = self.modifier_tokens.get(upper.as_str()) {
                if final_stroke.is_some() {
                    return Err(InputError::InvalidAction(
                        "modifier tokens must precede the key".to_owned(),
                    ));
                }
                if !modifiers.contains(modifier) {
                    modifiers.push(*modifier);
                }
                continue;
            }
            if final_stroke.is_some() {
                return Err(InputError::InvalidAction(
                    "a key chord accepts exactly one non-modifier key".to_owned(),
                ));
            }
            let keysym_name = token_to_keysym_name(&upper)
                .ok_or_else(|| InputError::UnsupportedKey(format!("unknown key token {raw:?}")))?;
            let keysym = xkb::keysym_from_name(keysym_name, xkb::KEYSYM_NO_FLAGS);
            if keysym.raw() == 0 {
                return Err(InputError::UnsupportedKey(format!(
                    "unknown key token {raw:?}"
                )));
            }
            final_stroke = self.stroke_for_keysym(keysym);
            if final_stroke.is_none() {
                return Err(InputError::UnsupportedKey(format!(
                    "key {raw:?} is not available in layout {:?}",
                    self.layout
                )));
            }
        }
        let Some(mut stroke) = final_stroke else {
            return Err(InputError::InvalidAction(
                "key chord has no non-modifier key".to_owned(),
            ));
        };
        for modifier in modifiers {
            if !stroke.modifiers.contains(&modifier) {
                stroke.modifiers.push(modifier);
            }
        }
        Ok(stroke)
    }

    fn stroke_for_keysym_name(&self, name: &str) -> Option<KeyStroke> {
        let keysym = xkb::keysym_from_name(name, xkb::KEYSYM_NO_FLAGS);
        self.stroke_for_keysym(keysym)
    }

    fn stroke_for_keysym(&self, keysym: xkb::Keysym) -> Option<KeyStroke> {
        self.keysym_strokes.get(&keysym.raw()).cloned()
    }
}

fn collect_keycodes(keymap: &XkbKeymap) -> Vec<u32> {
    let mut keycodes = Vec::new();
    keymap.key_for_each(|_, key| keycodes.push(key.raw()));
    keycodes.sort_unstable();
    keycodes.dedup();
    keycodes
}

fn find_keycode_for_keysym_name(keymap: &XkbKeymap, keycodes: &[u32], name: &str) -> Option<u32> {
    let keysym = xkb::keysym_from_name(name, xkb::KEYSYM_NO_FLAGS);
    if keysym.raw() == 0 {
        return None;
    }
    for xkb_keycode in keycodes {
        let key = Keycode::new(*xkb_keycode);
        let levels = keymap.num_levels_for_key(key, 0);
        for level in 0..levels {
            if keymap
                .key_get_syms_by_level(key, 0, level)
                .iter()
                .any(|sym| sym.raw() == keysym.raw())
            {
                return Some(*xkb_keycode);
            }
        }
    }
    None
}

fn modifiers_from_mask(mask: u32, modifier_keys: &BTreeMap<u32, u32>) -> Option<Vec<u32>> {
    let mut modifiers = Vec::new();
    for index in 0..32 {
        let bit = 1_u32 << index;
        if mask & bit != 0 {
            let keycode = modifier_keys.get(&bit)?;
            modifiers.push(*keycode);
        }
    }
    Some(modifiers)
}

fn token_to_keysym_name(upper: &str) -> Option<&'static str> {
    if upper.chars().count() == 1 {
        let ch = upper.chars().next()?;
        if ch.is_ascii_alphanumeric() {
            return Some(match ch.to_ascii_lowercase() {
                'a' => "a",
                'b' => "b",
                'c' => "c",
                'd' => "d",
                'e' => "e",
                'f' => "f",
                'g' => "g",
                'h' => "h",
                'i' => "i",
                'j' => "j",
                'k' => "k",
                'l' => "l",
                'm' => "m",
                'n' => "n",
                'o' => "o",
                'p' => "p",
                'q' => "q",
                'r' => "r",
                's' => "s",
                't' => "t",
                'u' => "u",
                'v' => "v",
                'w' => "w",
                'x' => "x",
                'y' => "y",
                'z' => "z",
                '0' => "0",
                '1' => "1",
                '2' => "2",
                '3' => "3",
                '4' => "4",
                '5' => "5",
                '6' => "6",
                '7' => "7",
                '8' => "8",
                '9' => "9",
                _ => return None,
            });
        }
    }
    Some(match upper {
        "ENTER" | "RETURN" => "Return",
        "TAB" => "Tab",
        "ESC" | "ESCAPE" => "Escape",
        "SPACE" => "space",
        "BACKSPACE" => "BackSpace",
        "DELETE" | "DEL" => "Delete",
        "INSERT" | "INS" => "Insert",
        "HOME" => "Home",
        "END" => "End",
        "PAGEUP" | "PRIOR" => "Prior",
        "PAGEDOWN" | "NEXT" => "Next",
        "LEFT" => "Left",
        "RIGHT" => "Right",
        "UP" => "Up",
        "DOWN" => "Down",
        "F1" => "F1",
        "F2" => "F2",
        "F3" => "F3",
        "F4" => "F4",
        "F5" => "F5",
        "F6" => "F6",
        "F7" => "F7",
        "F8" => "F8",
        "F9" => "F9",
        "F10" => "F10",
        "F11" => "F11",
        "F12" => "F12",
        "MINUS" => "minus",
        "EQUAL" => "equal",
        "SLASH" => "slash",
        "DOT" | "PERIOD" => "period",
        "COMMA" => "comma",
        "SEMICOLON" => "semicolon",
        "APOSTROPHE" => "apostrophe",
        "GRAVE" => "grave",
        "BRACKETLEFT" => "bracketleft",
        "BRACKETRIGHT" => "bracketright",
        "BACKSLASH" => "backslash",
        _ => return None,
    })
}
