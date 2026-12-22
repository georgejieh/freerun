//! The parts of a Windows recording the person at the computer sees and controls: the
//! indicator, the input thread with its hotkeys, and the apps blacked out, with the `status`
//! fields they report.

use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::sync::mpsc::Receiver;

use serde_json::{Map, Value, json};

use super::capture::{CaptureCounters, RESCAN_INTERVAL};
use super::indicator::{Indicator, Place};
use super::input::InputWatch;
use crate::clock::RecordingClock;
use crate::exclusion::ExcludedApps;
use crate::live::controls::{Controls, UserCommand};
use crate::timeline::Timeline;

/// The indicator, the input thread and the excluded apps of one recording. A part that could
/// not start is reported in `status` and does not stop the recording.
pub struct UserControls {
    indicator: Result<Indicator, String>,
    input: Result<InputWatch, String>,
    commands: Option<Receiver<UserCommand>>,
    excluded_apps: Arc<ExcludedApps>,
    /// Whether the recording is of a monitor, where excluded apps are blacked out.
    is_monitor: bool,
}

impl UserControls {
    /// Shows the indicator near `place` and starts watching input as `controls` asks.
    pub fn start(
        controls: &Controls,
        place: Place,
        clock: RecordingClock,
        timeline: Arc<Timeline>,
        excluded_apps: Arc<ExcludedApps>,
    ) -> Self {
        let indicator = Indicator::show(place, timeline);
        let (input, commands) = match InputWatch::start(controls, clock) {
            Ok((input, commands)) => (Ok(input), Some(commands)),
            Err(error) => (Err(error), None),
        };
        Self {
            indicator,
            input,
            commands,
            excluded_apps,
            is_monitor: matches!(place, Place::Monitor(_)),
        }
    }

    /// The commands the input thread sends, once.
    pub fn take_commands(&mut self) -> Option<Receiver<UserCommand>> {
        self.commands.take()
    }

    /// The `status` fields: `indicator`, `hotkeys`, `stop_on_double_esc`, `user_idle_ms` and
    /// `exclusions`, given the capture's counters. `exclusions` lists the first excluded apps
    /// within a byte budget and counts them all, so `status` stays one control message.
    pub fn status(&self, counters: &CaptureCounters) -> Map<String, Value> {
        let mut fields = Map::new();
        let indicator = match &self.indicator {
            Ok(indicator) => indicator.status(),
            Err(error) => json!({"shown": false, "error": error}),
        };
        fields.insert("indicator".into(), indicator);
        match &self.input {
            Ok(input) => fields.extend(input.status()),
            Err(error) => {
                fields.insert("user_idle_ms".into(), Value::Null);
                fields.insert("input_error".into(), json!(error));
            }
        }
        fields.insert(
            "exclusions".into(),
            exclusions_json(&self.excluded_apps, self.is_monitor, counters),
        );
        fields
    }

    /// Removes the indicator first, so it is gone at once, then stops watching input.
    pub fn stop(self) {
        if let Ok(indicator) = self.indicator {
            indicator.hide();
        }
        if let Ok(input) = self.input {
            input.stop();
        }
    }
}

/// The `exclusions` field of `status`: the first excluded apps within a byte budget, how many
/// there are, whether they are blacked out (on a monitor) and the capture's counts of it.
fn exclusions_json(apps: &ExcludedApps, is_monitor: bool, counters: &CaptureCounters) -> Value {
    json!({
        "apps": apps.listed(),
        "app_count": apps.names().len(),
        "applies": is_monitor,
        "windows": counters.blacked_out_windows.load(Ordering::Relaxed),
        "frames": counters.blacked_out.load(Ordering::Relaxed),
        "rescan_ms": RESCAN_INTERVAL.as_millis() as u64,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::exclusion::{MAX_APP_NAME_CHARS, MAX_EXCLUDED_APPS, MAX_LISTED_BYTES};

    #[test]
    fn exclusions_list_apps_within_the_budget_and_count_them_all() {
        let wide: Vec<String> = (0..MAX_EXCLUDED_APPS)
            .map(|n| format!("{n:02}{}", "\u{1D11E}".repeat(MAX_APP_NAME_CHARS - 2)))
            .collect();
        let apps = ExcludedApps::parse(wide.iter().map(String::as_str)).unwrap();
        let exclusions = exclusions_json(&apps, true, &CaptureCounters::default());
        let listed = exclusions["apps"].as_array().unwrap();
        assert!(!listed.is_empty() && listed.len() < MAX_EXCLUDED_APPS);
        assert_eq!(exclusions["app_count"], MAX_EXCLUDED_APPS);
        assert!(exclusions.to_string().len() < MAX_LISTED_BYTES + 512);
    }
}
