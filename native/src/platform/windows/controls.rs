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
            json!({
                "apps": self.excluded_apps.listed(),
                "app_count": self.excluded_apps.names().len(),
                "applies": self.is_monitor,
                "windows": counters.blacked_out_windows.load(Ordering::Relaxed),
                "frames": counters.blacked_out.load(Ordering::Relaxed),
                "rescan_ms": RESCAN_INTERVAL.as_millis() as u64,
            }),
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
