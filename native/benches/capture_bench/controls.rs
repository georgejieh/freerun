//! Recording cases for what runs beside capture while recording: the indicator and excluded apps.
//!
//! Each records the primary monitor by duplication with the hardware encoder, while a 1280x720
//! `ffplay` window plays full-motion video, so the cases differ only in what they add.

use std::sync::Arc;
use std::time::Duration;

use freerund::capture::SourceMethod;
use freerund::exclusion::ExcludedApps;
use freerund::platform::windows::capture::CaptureTarget;

use super::ffplay;
use super::record::{Extras, case_with};

/// The file name of the player, whose window the last case blacks out.
const PLAYER_IMAGE: &str = "ffplay.exe";
/// An app with no windows, so the case pays for the window scans and draws nothing.
const ABSENT_IMAGE: &str = "freerun-bench-absent.exe";

/// Runs the cases and prints what each cost.
pub(super) fn cases(measure: Duration, cycles_per_second: Option<f64>) -> Result<(), ()> {
    let player = ffplay::Player::windowed().map_err(|error| println!("no player: {error}"))?;
    let setup = (CaptureTarget::Monitor(0), Some(SourceMethod::Dxgi), false);
    let excluded = |name: &str| {
        ExcludedApps::parse([name])
            .map(Arc::new)
            .map_err(|error| println!("{error}"))
    };
    let runs = [
        (
            "monitor with a video window, nothing added",
            Extras::default(),
        ),
        (
            "monitor with a video window, indicator shown",
            Extras {
                indicator: true,
                ..Extras::default()
            },
        ),
        (
            "monitor with a video window, an excluded app with no windows",
            Extras {
                excluded_apps: excluded(ABSENT_IMAGE)?,
                ..Extras::default()
            },
        ),
        (
            "monitor with a video window, the video's app excluded",
            Extras {
                excluded_apps: excluded(PLAYER_IMAGE)?,
                ..Extras::default()
            },
        ),
    ];
    let mut failed = false;
    for (name, extras) in &runs {
        failed |= case_with(name, setup, extras, measure, cycles_per_second).is_err();
    }
    drop(player);
    if failed { Err(()) } else { Ok(()) }
}
