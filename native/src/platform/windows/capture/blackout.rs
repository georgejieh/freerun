//! Finding the windows of excluded apps on a recorded monitor, so capture can black them out
//! before a picture reaches the encoder.
//!
//! The windows are listed again every `RESCAN_INTERVAL`; between lists, each listed window's
//! rectangle is read again for every picture, which costs one DWM call per window. A window
//! that opens is blacked out from the next list on, so for up to `RESCAN_INTERVAL` it can be
//! recorded. Windows are covered whole, wherever other windows lie over them.
//!
//! The capture loop gives the monitor's place on the desktop again whenever it reads it, so a
//! moved monitor or a new resolution is followed. A picture whose size is not the monitor's,
//! or taken while the monitor's place is not known, is blacked out whole.

use std::collections::HashMap;
use std::ffi::c_void;
use std::sync::Arc;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, RECT};
use windows::Win32::Graphics::Dwm::{DWMWA_CLOAKED, DwmGetWindowAttribute};
use windows::Win32::System::Threading::{
    OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, QueryFullProcessImageNameW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
};
use windows::core::{BOOL, PWSTR};

use super::probe;
use crate::exclusion::{DesktopRect, ExcludedApps, blackout_rects};
use crate::scale::{Rect, Size};

/// Time between lists of the excluded apps' windows.
pub const RESCAN_INTERVAL: Duration = Duration::from_millis(250);

/// The windows of excluded apps, listed at most every `RESCAN_INTERVAL`, and where they lie in
/// the newest picture.
pub(super) struct Blackout {
    apps: Arc<ExcludedApps>,
    /// The recorded monitor on the desktop, or `None` when it could not be found.
    monitor: Option<DesktopRect>,
    windows: Vec<HWND>,
    next_scan: Instant,
    /// The frames of the shown windows in the newest picture, on the desktop.
    frames: Vec<DesktopRect>,
    rects: Vec<Rect>,
}

impl Blackout {
    /// A blackout of `apps`' windows on `monitor`, or `None` when no app is excluded.
    pub(super) fn new(apps: Arc<ExcludedApps>, monitor: RECT) -> Option<Self> {
        (!apps.is_empty()).then(|| Self {
            apps,
            monitor: Some(desktop(monitor)),
            windows: Vec::new(),
            next_scan: Instant::now(),
            frames: Vec::new(),
            rects: Vec::new(),
        })
    }

    /// Notes where the monitor lies now, or that it could not be found.
    pub(super) fn set_monitor(&mut self, monitor: Option<RECT>) {
        self.monitor = monitor.map(desktop);
    }

    /// The rectangles to black out in a picture of `picture` size that shows the monitor.
    pub(super) fn rects(&mut self, picture: Size) -> &[Rect] {
        let now = Instant::now();
        if now >= self.next_scan {
            self.next_scan = now + RESCAN_INTERVAL;
            self.windows = excluded_windows(&self.apps);
        }
        self.frames.clear();
        for &window in &self.windows {
            if is_shown(window)
                && let Some(frame) = probe::window_frame(window)
            {
                self.frames.push(desktop(frame));
            }
        }
        blackout_rects(&self.frames, self.monitor, picture, &mut self.rects);
        &self.rects
    }

    /// The rectangles blacked out in the newest picture: one for each window, or one for a
    /// picture blacked out whole.
    pub(super) fn window_count(&self) -> u32 {
        u32::try_from(self.rects.len()).unwrap_or(u32::MAX)
    }
}

fn desktop(rect: RECT) -> DesktopRect {
    DesktopRect {
        left: rect.left,
        top: rect.top,
        right: rect.right,
        bottom: rect.bottom,
    }
}

/// Whether `window` is drawn on the desktop: visible, not minimised and not cloaked, as a
/// window on another virtual desktop is.
fn is_shown(window: HWND) -> bool {
    let mut cloaked = 0u32;
    // SAFETY: the calls accept a stale handle; the attribute is a u32 and the pointer and size
    // describe the local `cloaked`.
    unsafe {
        IsWindowVisible(window).as_bool()
            && !IsIconic(window).as_bool()
            && (DwmGetWindowAttribute(
                window,
                DWMWA_CLOAKED,
                (&raw mut cloaked).cast::<c_void>(),
                std::mem::size_of::<u32>() as u32,
            )
            .is_err()
                || cloaked == 0)
    }
}

/// The file name of the executable that runs process `process_id`, or `None` when the process
/// cannot be asked, as a protected process cannot.
pub fn process_image_name(process_id: u32) -> Option<String> {
    // SAFETY: the handle is closed below; the buffer and its length match.
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, process_id).ok()?;
        let mut path = [0u16; 1024];
        let mut length = path.len() as u32;
        let queried = QueryFullProcessImageNameW(
            process,
            PROCESS_NAME_WIN32,
            PWSTR(path.as_mut_ptr()),
            &mut length,
        );
        let _ = CloseHandle(process);
        queried.ok()?;
        let path = String::from_utf16_lossy(&path[..length as usize]);
        Some(path.rsplit('\\').next().unwrap_or(&path).to_string())
    }
}

/// The file name of the executable that owns window `handle`, if it can be asked.
pub fn window_image_name(handle: isize) -> Option<String> {
    let mut process_id = 0;
    // SAFETY: the call accepts a stale handle; the out pointer is a valid local.
    let thread =
        unsafe { GetWindowThreadProcessId(HWND(handle as *mut c_void), Some(&mut process_id)) };
    if thread == 0 {
        return None;
    }
    process_image_name(process_id)
}

struct Scan<'a> {
    apps: &'a ExcludedApps,
    /// Whether each process seen so far runs an excluded app.
    processes: HashMap<u32, bool>,
    windows: Vec<HWND>,
}

/// The top-level windows of `apps` that are drawn on the desktop.
fn excluded_windows(apps: &ExcludedApps) -> Vec<HWND> {
    let mut scan = Scan {
        apps,
        processes: HashMap::new(),
        windows: Vec::new(),
    };
    // SAFETY: the callback reads `scan` through the pointer only while EnumWindows runs.
    let _ = unsafe { EnumWindows(Some(scan_window), LPARAM(&raw mut scan as isize)) };
    scan.windows
}

unsafe extern "system" fn scan_window(window: HWND, state: LPARAM) -> BOOL {
    // SAFETY: `excluded_windows` passes a pointer to its live `Scan` and nothing else touches
    // it while EnumWindows runs.
    let scan = unsafe { &mut *(state.0 as *mut Scan<'_>) };
    if !is_shown(window) {
        return true.into();
    }
    let mut process_id = 0;
    // SAFETY: the call accepts any handle EnumWindows gives; the out pointer is a valid local.
    if unsafe { GetWindowThreadProcessId(window, Some(&mut process_id)) } == 0 {
        return true.into();
    }
    let apps = scan.apps;
    let is_excluded = *scan.processes.entry(process_id).or_insert_with(|| {
        process_image_name(process_id).is_some_and(|name| apps.contains_image(&name))
    });
    if is_excluded {
        scan.windows.push(window);
    }
    true.into()
}
