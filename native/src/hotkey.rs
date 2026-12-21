//! Global hotkeys as the settings write them, such as `ctrl+alt+m`: modifier flags and a
//! virtual-key code, as `RegisterHotKey` takes them, and the canonical text of each.
//!
//! A hotkey is `ctrl`, `alt` and `shift` in any combination that holds `ctrl` or `alt`, then one
//! key: a letter, a digit, F1 to F24 without F12, or one of the named keys below. Parts are
//! joined by `+`, case and spaces around parts are ignored. A hotkey without `ctrl` or `alt`
//! would take a key other programs need typed, so it is refused. Windows keeps F12 for
//! debuggers, so it is refused too.

use std::fmt;

use thiserror::Error;

/// The Alt modifier flag (`MOD_ALT`).
pub const MOD_ALT: u32 = 0x1;
/// The Ctrl modifier flag (`MOD_CONTROL`).
pub const MOD_CONTROL: u32 = 0x2;
/// The Shift modifier flag (`MOD_SHIFT`).
pub const MOD_SHIFT: u32 = 0x4;

const VK_F1: u16 = 0x70;
const VK_F12: u16 = 0x7B;
const VK_F24: u16 = 0x87;

/// Named keys and their virtual-key codes.
const NAMED_KEYS: [(&str, u16); 15] = [
    ("space", 0x20),
    ("enter", 0x0D),
    ("tab", 0x09),
    ("backspace", 0x08),
    ("esc", 0x1B),
    ("insert", 0x2D),
    ("delete", 0x2E),
    ("home", 0x24),
    ("end", 0x23),
    ("pageup", 0x21),
    ("pagedown", 0x22),
    ("left", 0x25),
    ("up", 0x26),
    ("right", 0x27),
    ("down", 0x28),
];

/// The modifiers in the order the canonical text names them.
const MODIFIERS: [(&str, u32); 3] = [
    ("ctrl", MOD_CONTROL),
    ("alt", MOD_ALT),
    ("shift", MOD_SHIFT),
];

/// Why a hotkey's text was refused.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum HotkeyError {
    /// A part is neither a modifier nor a key.
    #[error(
        "`{0}` is not a modifier or a key; write ctrl, alt or shift and one letter, digit, \
         F-key or named key, such as ctrl+alt+m"
    )]
    Unknown(String),
    /// A part is named twice.
    #[error("`{0}` is named twice")]
    Repeated(String),
    /// No key, or more than one, besides the modifiers.
    #[error("a hotkey names exactly one key besides its modifiers, such as ctrl+alt+m")]
    KeyCount,
    /// Neither Ctrl nor Alt is held.
    #[error("a hotkey needs ctrl or alt, so it never takes a key other programs need typed")]
    NoModifier,
    /// F12, which Windows keeps for debuggers.
    #[error("F12 cannot be a hotkey: Windows keeps it for debuggers")]
    ReservedF12,
}

/// A global hotkey.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Hotkey {
    /// `MOD_ALT`, `MOD_CONTROL` and `MOD_SHIFT` flags.
    pub modifiers: u32,
    /// The key's virtual-key code.
    pub key: u16,
}

impl Hotkey {
    /// Parses text such as `ctrl+alt+m`.
    pub fn parse(text: &str) -> Result<Self, HotkeyError> {
        let mut modifiers = 0;
        let mut key = None;
        for part in text.split('+') {
            let part = part.trim().to_ascii_lowercase();
            if let Some((_, flag)) = MODIFIERS.iter().find(|(name, _)| *name == part) {
                if modifiers & flag != 0 {
                    return Err(HotkeyError::Repeated(part));
                }
                modifiers |= flag;
                continue;
            }
            let code = key_code(&part)?;
            if key.replace(code).is_some() {
                return Err(HotkeyError::KeyCount);
            }
        }
        let key = key.ok_or(HotkeyError::KeyCount)?;
        if modifiers & (MOD_CONTROL | MOD_ALT) == 0 {
            return Err(HotkeyError::NoModifier);
        }
        Ok(Self { modifiers, key })
    }
}

impl fmt::Display for Hotkey {
    /// The canonical text: modifiers in the order ctrl, alt, shift, then the key, in lower case.
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        for (name, flag) in MODIFIERS {
            if self.modifiers & flag != 0 {
                write!(formatter, "{name}+")?;
            }
        }
        match self.key {
            0x30..=0x39 | 0x41..=0x5A => {
                write!(
                    formatter,
                    "{}",
                    char::from(self.key as u8).to_ascii_lowercase()
                )
            }
            VK_F1..=VK_F24 => write!(formatter, "f{}", self.key - VK_F1 + 1),
            code => {
                let name = NAMED_KEYS
                    .iter()
                    .find(|(_, held)| *held == code)
                    .map_or("?", |(name, _)| name);
                write!(formatter, "{name}")
            }
        }
    }
}

/// The virtual-key code of one key name in lower case.
fn key_code(name: &str) -> Result<u16, HotkeyError> {
    let unknown = || HotkeyError::Unknown(name.to_string());
    if let [byte] = name.as_bytes() {
        return match byte {
            b'a'..=b'z' => Ok(u16::from(byte.to_ascii_uppercase())),
            b'0'..=b'9' => Ok(u16::from(*byte)),
            _ => Err(unknown()),
        };
    }
    if let Some(number) = name.strip_prefix('f')
        && let Ok(number) = number.parse::<u16>()
        && (1..=24).contains(&number)
    {
        let code = VK_F1 + number - 1;
        return if code == VK_F12 {
            Err(HotkeyError::ReservedF12)
        } else {
            Ok(code)
        };
    }
    NAMED_KEYS
        .iter()
        .find(|(held, _)| *held == name)
        .map(|(_, code)| *code)
        .ok_or_else(unknown)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn modifiers_and_a_letter_parse_to_flags_and_a_virtual_key() {
        assert_eq!(
            Hotkey::parse("ctrl+alt+m"),
            Ok(Hotkey {
                modifiers: MOD_CONTROL | MOD_ALT,
                key: 0x4D
            })
        );
        assert_eq!(
            Hotkey::parse("Ctrl + Alt + Shift + X").map(|hotkey| hotkey.modifiers),
            Ok(MOD_CONTROL | MOD_ALT | MOD_SHIFT)
        );
    }

    #[test]
    fn digits_function_keys_and_named_keys_parse() {
        assert_eq!(Hotkey::parse("alt+7").map(|hotkey| hotkey.key), Ok(0x37));
        assert_eq!(Hotkey::parse("ctrl+f1").map(|hotkey| hotkey.key), Ok(0x70));
        assert_eq!(Hotkey::parse("ctrl+f24").map(|hotkey| hotkey.key), Ok(0x87));
        assert_eq!(
            Hotkey::parse("ctrl+pageup").map(|hotkey| hotkey.key),
            Ok(0x21)
        );
        assert_eq!(Hotkey::parse("alt+esc").map(|hotkey| hotkey.key), Ok(0x1B));
    }

    #[test]
    fn the_canonical_text_orders_modifiers_and_lowers_the_key() {
        let hotkey = Hotkey::parse("shift+X+alt+ctrl").unwrap();
        assert_eq!(hotkey.to_string(), "ctrl+alt+shift+x");
        assert_eq!(Hotkey::parse("ALT+F11").unwrap().to_string(), "alt+f11");
        assert_eq!(
            Hotkey::parse("ctrl+Delete").unwrap().to_string(),
            "ctrl+delete"
        );
    }

    #[test]
    fn f12_is_refused_because_windows_keeps_it_for_debuggers() {
        assert_eq!(Hotkey::parse("ctrl+f12"), Err(HotkeyError::ReservedF12));
        assert!(HotkeyError::ReservedF12.to_string().contains("debuggers"));
    }

    #[test]
    fn a_hotkey_needs_ctrl_or_alt() {
        assert_eq!(Hotkey::parse("m"), Err(HotkeyError::NoModifier));
        assert_eq!(Hotkey::parse("shift+m"), Err(HotkeyError::NoModifier));
    }

    #[test]
    fn exactly_one_key_is_named() {
        assert_eq!(Hotkey::parse("ctrl+alt"), Err(HotkeyError::KeyCount));
        assert_eq!(Hotkey::parse("ctrl+m+n"), Err(HotkeyError::KeyCount));
        assert_eq!(Hotkey::parse(""), Err(HotkeyError::Unknown(String::new())));
    }

    #[test]
    fn unknown_and_repeated_parts_are_refused() {
        assert_eq!(
            Hotkey::parse("ctrl+win+m"),
            Err(HotkeyError::Unknown("win".into()))
        );
        assert_eq!(
            Hotkey::parse("ctrl+f25"),
            Err(HotkeyError::Unknown("f25".into()))
        );
        assert_eq!(
            Hotkey::parse("ctrl+ctrl+m"),
            Err(HotkeyError::Repeated("ctrl".into()))
        );
    }
}
