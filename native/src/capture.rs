//! What capture reports and decides on every platform: the events a recording's capture puts on
//! the timeline, when it pauses or ends, and which capture methods a target is opened with.
//!
//! The platform modules capture pictures; this module holds the rules they follow, so the rules
//! are tested without a desktop.

mod tracker;

pub use tracker::{
    CaptureEvent, CaptureEventKind, CaptureTracker, EndReason, Observation, PauseReason,
    RESIZE_SETTLE_US, Verdict,
};

/// What a recording captures.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetKind {
    /// One monitor.
    Monitor,
    /// One window.
    Window,
}

/// A way to capture pictures on Windows.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SourceMethod {
    /// Windows Graphics Capture.
    Wgc,
    /// DXGI Desktop Duplication.
    Dxgi,
}

impl SourceMethod {
    /// The method's name as status and logs show it.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Wgc => "wgc",
            Self::Dxgi => "dxgi",
        }
    }
}

/// The methods to try for a target, in order.
///
/// A window is captured with Windows Graphics Capture alone: it captures the window's own
/// picture, so windows over it never reach the frame, and duplication can only capture a whole
/// monitor. A monitor is captured with Windows Graphics Capture first and duplication second
/// where Windows has the setting that turns off the capture border, and with duplication alone
/// where it does not, so no border is drawn around a whole screen. A rotated monitor uses Windows Graphics Capture
/// alone, because duplication delivers its picture unrotated.
pub fn source_methods(
    kind: TargetKind,
    has_border_setting: bool,
    is_rotated: bool,
) -> &'static [SourceMethod] {
    match kind {
        TargetKind::Window => &[SourceMethod::Wgc],
        TargetKind::Monitor if is_rotated => &[SourceMethod::Wgc],
        TargetKind::Monitor if has_border_setting => &[SourceMethod::Wgc, SourceMethod::Dxgi],
        TargetKind::Monitor => &[SourceMethod::Dxgi],
    }
}

/// A source opened by `open_first`, with the methods that failed before it.
#[derive(Debug)]
pub struct Opened<S, E> {
    /// The source.
    pub source: S,
    /// The method that opened it.
    pub method: SourceMethod,
    /// The methods tried before it and why each failed, in order.
    pub failures: Vec<(SourceMethod, E)>,
}

/// Opens the target with each method in turn and returns the first that works, or every
/// failure when none does. All methods capture the same target, so a fallback never widens it.
pub fn open_first<S, E>(
    methods: &[SourceMethod],
    mut open: impl FnMut(SourceMethod) -> Result<S, E>,
) -> Result<Opened<S, E>, Vec<(SourceMethod, E)>> {
    let mut failures = Vec::new();
    for &method in methods {
        match open(method) {
            Ok(source) => {
                return Ok(Opened {
                    source,
                    method,
                    failures,
                });
            }
            Err(error) => failures.push((method, error)),
        }
    }
    Err(failures)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn windows_use_graphics_capture_only() {
        for has_border_setting in [false, true] {
            assert_eq!(
                source_methods(TargetKind::Window, has_border_setting, false),
                &[SourceMethod::Wgc]
            );
        }
    }

    #[test]
    fn monitors_use_duplication_where_the_border_stays() {
        assert_eq!(
            source_methods(TargetKind::Monitor, false, false),
            &[SourceMethod::Dxgi]
        );
        assert_eq!(
            source_methods(TargetKind::Monitor, true, false),
            &[SourceMethod::Wgc, SourceMethod::Dxgi]
        );
    }

    #[test]
    fn rotated_monitors_use_graphics_capture_only() {
        for has_border_setting in [false, true] {
            assert_eq!(
                source_methods(TargetKind::Monitor, has_border_setting, true),
                &[SourceMethod::Wgc]
            );
        }
    }

    #[test]
    fn a_monitor_whose_graphics_capture_fails_falls_back_to_duplication() {
        let mut tried = Vec::new();
        let opened = open_first(source_methods(TargetKind::Monitor, true, false), |method| {
            tried.push(method);
            match method {
                SourceMethod::Wgc => Err("refused"),
                SourceMethod::Dxgi => Ok("monitor 1 by duplication"),
            }
        })
        .unwrap();
        assert_eq!(opened.method, SourceMethod::Dxgi);
        assert_eq!(opened.source, "monitor 1 by duplication");
        assert_eq!(opened.failures, vec![(SourceMethod::Wgc, "refused")]);
        assert_eq!(tried, vec![SourceMethod::Wgc, SourceMethod::Dxgi]);
    }

    #[test]
    fn a_window_whose_graphics_capture_fails_does_not_widen() {
        let result = open_first(source_methods(TargetKind::Window, true, false), |method| {
            Err::<(), _>(method)
        });
        assert_eq!(
            result.unwrap_err(),
            vec![(SourceMethod::Wgc, SourceMethod::Wgc)]
        );
    }

    #[test]
    fn the_first_method_that_works_is_used() {
        let opened = open_first(&[SourceMethod::Wgc, SourceMethod::Dxgi], Ok::<_, ()>).unwrap();
        assert_eq!(opened.method, SourceMethod::Wgc);
        assert!(opened.failures.is_empty());
    }
}
