//! The target of a capture: opening it with the right method, checking it, and opening it
//! again after its source was lost.

use std::ffi::c_void;

use windows::Win32::Foundation::{HWND, RECT};

use super::dxgi::DxgiSource;
use super::probe::{self, Monitor, WindowProbe};
use super::wgc::WgcSource;
use super::{CaptureError, CaptureTarget, FrameSource};
use crate::capture::{SourceMethod, TargetKind, open_first, source_methods};
use crate::platform::windows::gpu::Gpu;

/// The target as the capture loop checks it.
pub(super) enum Target {
    Window(WindowProbe),
    Monitor {
        device_name: String,
        rect: RECT,
        has_border_setting: bool,
    },
}

/// The result of trying to open a target's source again.
pub(super) enum Reopen {
    Opened(Box<dyn FrameSource>),
    Gone,
    Failed,
}

impl Target {
    /// Finds `target`, makes the device to capture it on, and opens its source with `only`, or
    /// with the target's methods in order.
    pub(super) fn open(
        target: CaptureTarget,
        only: Option<SourceMethod>,
    ) -> Result<(Self, Gpu, Box<dyn FrameSource>, SourceMethod), CaptureError> {
        match target {
            CaptureTarget::Window(raw) => {
                if let Some(method @ SourceMethod::Dxgi) = only {
                    return Err(CaptureError::MethodNotForWindows(method.as_str()));
                }
                let probe = WindowProbe::new(HWND(raw as *mut c_void))
                    .ok_or(CaptureError::NoWindow(raw))?;
                let gpu = Gpu::new(None)?;
                let source: Box<dyn FrameSource> =
                    Box::new(WgcSource::for_window(&gpu, probe.window())?);
                Ok((Self::Window(probe), gpu, source, SourceMethod::Wgc))
            }
            CaptureTarget::Monitor(index) => {
                let monitor = probe::monitors()?
                    .into_iter()
                    .nth(index)
                    .ok_or(CaptureError::NoMonitor(index))?;
                let gpu = Gpu::new(Some(&monitor.adapter))?;
                let has_border_setting = WgcSource::has_border_setting();
                let (source, method) = open_monitor(&gpu, &monitor, has_border_setting, only)?;
                let target = Self::Monitor {
                    device_name: monitor.device_name,
                    rect: monitor.rect,
                    has_border_setting,
                };
                Ok((target, gpu, source, method))
            }
        }
    }

    /// Opens the target's source again on `gpu`. A monitor is found again by its device name,
    /// and its rectangle is updated, since a display change can move it.
    pub(super) fn reopen(&mut self, gpu: &Gpu, only: Option<SourceMethod>) -> Reopen {
        match self {
            Self::Window(window) => {
                if window.is_gone() {
                    return Reopen::Gone;
                }
                match WgcSource::for_window(gpu, window.window()) {
                    Ok(source) => Reopen::Opened(Box::new(source)),
                    Err(_) => Reopen::Failed,
                }
            }
            Self::Monitor {
                device_name,
                rect,
                has_border_setting,
            } => {
                let Ok(monitors) = probe::monitors() else {
                    return Reopen::Failed;
                };
                let Some(monitor) = monitors
                    .into_iter()
                    .find(|monitor| monitor.device_name == *device_name)
                else {
                    return Reopen::Gone;
                };
                *rect = monitor.rect;
                match open_monitor(gpu, &monitor, *has_border_setting, only) {
                    Ok((source, _)) => Reopen::Opened(source),
                    Err(_) => Reopen::Failed,
                }
            }
        }
    }
}

/// Opens `monitor` with the first method that works, from `only` or the monitor's own order.
fn open_monitor(
    gpu: &Gpu,
    monitor: &Monitor,
    has_border_setting: bool,
    only: Option<SourceMethod>,
) -> Result<(Box<dyn FrameSource>, SourceMethod), CaptureError> {
    let forced;
    let methods = match only {
        Some(method) => {
            forced = [method];
            &forced[..]
        }
        None => source_methods(TargetKind::Monitor, has_border_setting, monitor.is_rotated),
    };
    open_first(
        methods,
        |method| -> windows::core::Result<Box<dyn FrameSource>> {
            Ok(match method {
                SourceMethod::Wgc => Box::new(WgcSource::for_monitor(gpu, monitor.handle)?),
                SourceMethod::Dxgi => Box::new(DxgiSource::open(gpu, &monitor.output)?),
            })
        },
    )
    .map(|opened| (opened.source, opened.method))
    .map_err(|failures| {
        let reasons: Vec<String> = failures
            .iter()
            .map(|(method, error)| format!("{}: {error}", method.as_str()))
            .collect();
        CaptureError::Unavailable(reasons.join("; "))
    })
}
