//! What the person at the computer controls during a recording: the hotkeys and the double Esc
//! stop asked for at `start`, the apps left out of the picture, and the thread that turns their
//! input into marks, timeline events and stops.
//!
//! The platform watches the keyboard and mouse and sends `UserCommand`s; the thread here does
//! the work that takes locks, so the platform's input thread never waits on the timeline.

use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex, PoisonError, Weak};

use serde_json::{Map, Value};

use super::recording::Recording;
use crate::exclusion::ExcludedApps;
use crate::hotkey::Hotkey;
use crate::server::response::{ErrorCode, Failure};
use crate::timeline::{Entry, HotkeyAction, StopTrigger, UserEvent};

/// The label of a mark set with the mark hotkey.
pub const HOTKEY_MARK_LABEL: &str = "hotkey";

/// What `start` asked for besides the target: hotkeys, the double Esc stop and excluded apps.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Controls {
    /// The hotkey that sets a mark, if any (`hotkey_mark`).
    pub mark: Option<Hotkey>,
    /// The hotkey that stops the recording, if any (`hotkey_stop`).
    pub stop: Option<Hotkey>,
    /// Whether two Esc presses within 400 ms stop the recording (`stop_on_double_esc`).
    pub stop_on_double_esc: bool,
    /// The apps whose windows are blacked out (`excluded_apps`).
    pub excluded_apps: ExcludedApps,
}

impl Controls {
    /// The hotkeys asked for, with what each does.
    pub fn hotkeys(&self) -> impl Iterator<Item = (HotkeyAction, Hotkey)> + '_ {
        [
            (HotkeyAction::Mark, self.mark),
            (HotkeyAction::Stop, self.stop),
        ]
        .into_iter()
        .filter_map(|(action, hotkey)| Some((action, hotkey?)))
    }
}

/// What the platform's input thread saw, sent to the controls thread.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UserCommand {
    /// The mark hotkey was pressed at `t_us`.
    Mark {
        /// When, on the recording clock.
        t_us: u64,
    },
    /// The user asked to stop at `t_us`.
    Stop {
        /// How they asked.
        trigger: StopTrigger,
        /// When, on the recording clock.
        t_us: u64,
    },
    /// Real input started a burst at `t_us`.
    Active {
        /// When, on the recording clock.
        t_us: u64,
    },
    /// A hotkey could not be registered at `t_us`.
    HotkeyFailed {
        /// What it would have done.
        action: HotkeyAction,
        /// The hotkey, as `ctrl+alt+m`.
        keys: String,
        /// When, on the recording clock.
        t_us: u64,
    },
}

/// The recording a user stopped, kept for `status` after the recording is gone.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UserStop {
    /// The recording's id.
    pub recording_id: String,
    /// How the user stopped it.
    pub trigger: StopTrigger,
}

fn bad(message: impl Into<String>) -> Failure {
    Failure::new(ErrorCode::BadRequest, message)
}

fn hotkey(fields: &Map<String, Value>, name: &str) -> Result<Option<Hotkey>, Failure> {
    match fields.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) if text.trim().is_empty() => Ok(None),
        Some(Value::String(text)) => Hotkey::parse(text)
            .map(Some)
            .map_err(|error| bad(format!("`{name}`: {error}"))),
        Some(_) => Err(bad(format!("`{name}` must be text such as ctrl+alt+m"))),
    }
}

/// Parses the controls of a `start` request. Absent fields ask for nothing: no hotkey, no
/// double Esc stop and no excluded app. A null `excluded_apps` is refused, so a list lost on
/// the way never shows the apps it named.
pub fn parse_controls(fields: &Map<String, Value>) -> Result<Controls, Failure> {
    let mark = hotkey(fields, "hotkey_mark")?;
    let stop = hotkey(fields, "hotkey_stop")?;
    if mark.is_some() && mark == stop {
        return Err(bad("`hotkey_mark` and `hotkey_stop` must differ"));
    }
    let stop_on_double_esc = match fields.get("stop_on_double_esc") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(value)) => *value,
        Some(_) => return Err(bad("`stop_on_double_esc` must be true or false")),
    };
    let excluded_apps = match fields.get("excluded_apps") {
        None => ExcludedApps::default(),
        Some(Value::Array(names)) => {
            let names: Option<Vec<&str>> = names.iter().map(Value::as_str).collect();
            let names = names.ok_or_else(|| bad("`excluded_apps` must be a list of file names"))?;
            ExcludedApps::parse(names).map_err(|error| bad(error.to_string()))?
        }
        Some(_) => return Err(bad("`excluded_apps` must be a list of file names")),
    };
    Ok(Controls {
        mark,
        stop,
        stop_on_double_esc,
        excluded_apps,
    })
}

/// Where the controls thread stops a recording: the slot that holds the running recording and
/// the record of the last user stop.
#[derive(Debug, Clone)]
pub struct StopSlot {
    /// The running recording, shared with `Live`.
    pub recording: Arc<Mutex<Option<Arc<Recording>>>>,
    /// The last recording a user stopped.
    pub last_user_stop: Arc<Mutex<Option<UserStop>>>,
}

/// Runs the controls of `recording` until its input thread ends or the user stops it. Input
/// from before the recording's end is kept even when it arrives after the end; input at or
/// after the end is dropped.
pub fn run(commands: Receiver<UserCommand>, recording: Weak<Recording>, slot: StopSlot) {
    for command in commands {
        let Some(recording) = recording.upgrade() else {
            return;
        };
        let timeline = &recording.timeline;
        match command {
            UserCommand::Mark { t_us } => {
                timeline.add_reported(t_us, Entry::Mark(HOTKEY_MARK_LABEL.into()));
            }
            UserCommand::Active { t_us } => {
                timeline.add_reported(t_us, Entry::User(UserEvent::Active));
            }
            UserCommand::HotkeyFailed { action, keys, t_us } => {
                let event = UserEvent::HotkeyFailed { action, keys };
                timeline.add_reported(t_us, Entry::User(event));
            }
            UserCommand::Stop { trigger, t_us } => {
                timeline.add_reported(t_us, Entry::User(UserEvent::Stop(trigger)));
                stop(&recording, trigger, &slot);
                return;
            }
        }
    }
}

/// Forgets `recording` if it is still the running one, then stops it. A stop that the pipe
/// already made leaves it alone.
fn stop(recording: &Arc<Recording>, trigger: StopTrigger, slot: &StopSlot) {
    let taken = {
        let mut held = slot
            .recording
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if held
            .as_ref()
            .is_some_and(|running| Arc::ptr_eq(running, recording))
        {
            held.take()
        } else {
            None
        }
    };
    let Some(taken) = taken else {
        return;
    };
    *slot
        .last_user_stop
        .lock()
        .unwrap_or_else(PoisonError::into_inner) = Some(UserStop {
        recording_id: taken.id.clone(),
        trigger,
    });
    // Nobody waits for this stop; a failure leaves the recording forgotten all the same.
    let _ = taken.stop();
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::hotkey::{MOD_ALT, MOD_CONTROL, MOD_SHIFT};

    fn fields(value: Value) -> Map<String, Value> {
        match value {
            Value::Object(fields) => fields,
            _ => Map::new(),
        }
    }

    #[test]
    fn absent_fields_ask_for_nothing() {
        assert_eq!(parse_controls(&Map::new()), Ok(Controls::default()));
    }

    #[test]
    fn hotkeys_the_double_esc_stop_and_excluded_apps_parse() {
        let controls = parse_controls(&fields(json!({
            "hotkey_mark": "ctrl+alt+m",
            "hotkey_stop": "ctrl+alt+shift+x",
            "stop_on_double_esc": true,
            "excluded_apps": ["1Password.exe", "KeePassXC.exe"],
        })))
        .unwrap();
        assert_eq!(
            controls.mark.map(|key| key.modifiers),
            Some(MOD_CONTROL | MOD_ALT)
        );
        assert_eq!(
            controls.stop.map(|key| key.modifiers),
            Some(MOD_CONTROL | MOD_ALT | MOD_SHIFT)
        );
        assert!(controls.stop_on_double_esc);
        assert_eq!(
            controls.excluded_apps.names(),
            ["1password.exe", "keepassxc.exe"]
        );
        let actions: Vec<HotkeyAction> = controls.hotkeys().map(|(action, _)| action).collect();
        assert_eq!(actions, [HotkeyAction::Mark, HotkeyAction::Stop]);
    }

    #[test]
    fn an_empty_hotkey_turns_it_off() {
        let controls =
            parse_controls(&fields(json!({"hotkey_mark": "", "hotkey_stop": null}))).unwrap();
        assert_eq!(controls.hotkeys().count(), 0);
    }

    #[test]
    fn bad_controls_are_refused_with_the_field_named() {
        for (request, words) in [
            (json!({"hotkey_mark": "ctrl+f12"}), "F12"),
            (json!({"hotkey_stop": "x"}), "hotkey_stop"),
            (json!({"hotkey_mark": 5}), "hotkey_mark"),
            (
                json!({"hotkey_mark": "ctrl+alt+m", "hotkey_stop": "alt+ctrl+M"}),
                "must differ",
            ),
            (json!({"stop_on_double_esc": "yes"}), "stop_on_double_esc"),
            (json!({"excluded_apps": null}), "excluded_apps"),
            (json!({"excluded_apps": "a.exe"}), "excluded_apps"),
            (json!({"excluded_apps": [3]}), "excluded_apps"),
            (json!({"excluded_apps": [r"C:\a.exe"]}), "file name"),
        ] {
            let failure = parse_controls(&fields(request)).unwrap_err();
            assert_eq!(failure.code, ErrorCode::BadRequest);
            assert!(failure.message.contains(words), "{}", failure.message);
        }
    }
}
