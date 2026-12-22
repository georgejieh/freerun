//! What capture checks about its target and the desktop at each tick, and the monitors it can
//! capture.

use std::ffi::c_void;

use windows::Win32::Foundation::{E_ACCESSDENIED, HANDLE, HWND, LPARAM, RECT};
use windows::Win32::Graphics::Dwm::{DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
use windows::Win32::Graphics::Dxgi::Common::{
    DXGI_MODE_ROTATION_IDENTITY, DXGI_MODE_ROTATION_UNSPECIFIED,
};
use windows::Win32::Graphics::Dxgi::{
    CreateDXGIFactory1, IDXGIAdapter1, IDXGIFactory1, IDXGIOutput1,
};
use windows::Win32::Graphics::Gdi::HMONITOR;
use windows::Win32::System::StationsAndDesktops::{
    CloseDesktop, DESKTOP_CONTROL_FLAGS, DESKTOP_READOBJECTS, GetUserObjectInformationW,
    OpenInputDesktop, UOI_NAME,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetWindowDisplayAffinity, GetWindowRect, GetWindowThreadProcessId, IsIconic,
    IsWindow, IsWindowVisible, WDA_NONE,
};
use windows::core::{BOOL, Interface};

/// The target window and the process that owned it when capture started, so a handle that
/// Windows reuses for another process's window counts as the target gone.
#[derive(Debug)]
pub struct WindowProbe {
    window: HWND,
    process_id: u32,
}

impl WindowProbe {
    /// A probe of `window`, or `None` when no such window exists.
    pub fn new(window: HWND) -> Option<Self> {
        // SAFETY: IsWindow accepts any value; GetWindowThreadProcessId writes a valid local.
        unsafe {
            if !IsWindow(Some(window)).as_bool() {
                return None;
            }
            let mut process_id = 0;
            GetWindowThreadProcessId(window, Some(&mut process_id));
            Some(Self { window, process_id })
        }
    }

    /// The window.
    pub fn window(&self) -> HWND {
        self.window
    }

    /// Whether the window closed.
    pub fn is_gone(&self) -> bool {
        let mut process_id = 0;
        // SAFETY: both calls accept a stale handle; the out pointer is a valid local.
        unsafe {
            !IsWindow(Some(self.window)).as_bool()
                || GetWindowThreadProcessId(self.window, Some(&mut process_id)) == 0
                || process_id != self.process_id
        }
    }

    /// Whether the window is minimised.
    pub fn is_minimised(&self) -> bool {
        // SAFETY: IsIconic accepts a stale handle.
        unsafe { IsIconic(self.window).as_bool() }
    }

    /// Whether the window asks to be left out of captures.
    pub fn is_excluded(&self) -> bool {
        is_excluded(self.window)
    }
}

/// The rectangle of `window`'s frame on the desktop as the compositor draws it, in physical
/// pixels whatever the process's DPI awareness, or `None` when Windows does not say.
pub fn window_frame(window: HWND) -> Option<RECT> {
    let mut rect = RECT::default();
    // SAFETY: the attribute is a RECT and the pointer and size describe the local `rect`; a
    // stale handle gives an error.
    let result = unsafe {
        DwmGetWindowAttribute(
            window,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            (&raw mut rect).cast::<c_void>(),
            std::mem::size_of::<RECT>() as u32,
        )
    };
    result.ok().map(|()| rect)
}

fn is_excluded(window: HWND) -> bool {
    let mut affinity = 0;
    // SAFETY: the out pointer is a valid local; a stale handle gives an error.
    unsafe { GetWindowDisplayAffinity(window, &mut affinity) }.is_ok() && affinity != WDA_NONE.0
}

/// Whether the secure desktop (the lock screen, a UAC prompt or a secure screen saver) has the
/// input. A program of the signed-in user cannot open the input desktop then, and any desktop
/// other than `Default` is one of those.
pub fn is_secure_desktop() -> bool {
    // SAFETY: OpenInputDesktop returns a handle closed below, or an error.
    let desktop =
        match unsafe { OpenInputDesktop(DESKTOP_CONTROL_FLAGS(0), false, DESKTOP_READOBJECTS) } {
            Ok(desktop) => desktop,
            Err(error) => return error.code() == E_ACCESSDENIED,
        };
    let mut name = [0u16; 64];
    let name_bytes = u32::try_from(std::mem::size_of_val(&name)).unwrap_or(0);
    // SAFETY: the buffer and its length match; the desktop handle is live until CloseDesktop.
    let has_name = unsafe {
        let has_name = GetUserObjectInformationW(
            HANDLE(desktop.0),
            UOI_NAME,
            Some(name.as_mut_ptr().cast::<c_void>()),
            name_bytes,
            None,
        )
        .is_ok();
        let _ = CloseDesktop(desktop);
        has_name
    };
    let length = name
        .iter()
        .position(|&unit| unit == 0)
        .unwrap_or(name.len());
    has_name && String::from_utf16_lossy(&name[..length]) != "Default"
}

/// Visible windows that ask to be left out of captures and overlap `monitor`.
pub fn excluded_windows(monitor: RECT) -> u32 {
    let mut count = ExcludedCount { monitor, count: 0 };
    // SAFETY: the callback reads `count` through the pointer only while EnumWindows runs.
    let _ = unsafe { EnumWindows(Some(count_excluded), LPARAM(&raw mut count as isize)) };
    count.count
}

struct ExcludedCount {
    monitor: RECT,
    count: u32,
}

unsafe extern "system" fn count_excluded(window: HWND, state: LPARAM) -> BOOL {
    // SAFETY: `excluded_windows` passes a pointer to its live `ExcludedCount` and nothing else
    // touches it while EnumWindows runs.
    let state = unsafe { &mut *(state.0 as *mut ExcludedCount) };
    let mut rect = RECT::default();
    // SAFETY: the calls accept any handle EnumWindows gives; the out pointer is a valid local.
    let is_candidate = unsafe {
        IsWindowVisible(window).as_bool()
            && !IsIconic(window).as_bool()
            && GetWindowRect(window, &mut rect).is_ok()
    };
    if is_candidate && overlaps(&rect, &state.monitor) && is_excluded(window) {
        state.count += 1;
    }
    true.into()
}

fn overlaps(a: &RECT, b: &RECT) -> bool {
    a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom
}

/// A monitor attached to the desktop and the DXGI objects that drive it.
pub struct Monitor {
    /// The display device name, such as `\\.\DISPLAY1`, which stays the same across mode
    /// changes.
    pub device_name: String,
    /// The monitor's place on the virtual desktop.
    pub rect: RECT,
    /// Whether the desktop's origin lies on this monitor.
    pub is_primary: bool,
    /// Whether the monitor shows its desktop rotated, as for a monitor stood on its side.
    pub is_rotated: bool,
    /// The monitor's handle.
    pub handle: HMONITOR,
    /// The adapter the monitor is attached to.
    pub adapter: IDXGIAdapter1,
    /// The monitor's DXGI output.
    pub output: IDXGIOutput1,
}

/// The monitors attached to the desktop, the primary first and the others in the order DXGI
/// lists them.
pub fn monitors() -> windows::core::Result<Vec<Monitor>> {
    // SAFETY: the factory and the objects it lists are released when dropped.
    let factory: IDXGIFactory1 = unsafe { CreateDXGIFactory1() }?;
    let mut monitors = Vec::new();
    // SAFETY: each call lists one adapter or output, or fails past the last one.
    for adapter in (0..).map_while(|index| unsafe { factory.EnumAdapters1(index) }.ok()) {
        for output in (0..).map_while(|index| unsafe { adapter.EnumOutputs(index) }.ok()) {
            // SAFETY: GetDesc only reads the live output.
            let description = unsafe { output.GetDesc() }?;
            if !description.AttachedToDesktop.as_bool() {
                continue;
            }
            let name_length = description
                .DeviceName
                .iter()
                .position(|&unit| unit == 0)
                .unwrap_or(description.DeviceName.len());
            let rect = description.DesktopCoordinates;
            monitors.push(Monitor {
                device_name: String::from_utf16_lossy(&description.DeviceName[..name_length]),
                rect,
                is_primary: rect.left == 0 && rect.top == 0,
                is_rotated: description.Rotation != DXGI_MODE_ROTATION_IDENTITY
                    && description.Rotation != DXGI_MODE_ROTATION_UNSPECIFIED,
                handle: description.Monitor,
                adapter: adapter.clone(),
                output: output.cast()?,
            });
        }
    }
    monitors.sort_by_key(|monitor| !monitor.is_primary);
    Ok(monitors)
}

/// Where the monitor named `device_name` lies on the desktop now, or `None` when it is not
/// attached or the monitors cannot be listed. It is read from DXGI, as `monitors` reads it,
/// so it is in physical pixels whatever the process's DPI awareness.
pub fn monitor_rect(device_name: &str) -> Option<RECT> {
    // SAFETY: the factory and the objects it lists are released when dropped.
    let factory: IDXGIFactory1 = unsafe { CreateDXGIFactory1() }.ok()?;
    // SAFETY: each call lists one adapter or output, or fails past the last one.
    for adapter in (0..).map_while(|index| unsafe { factory.EnumAdapters1(index) }.ok()) {
        // SAFETY: as above.
        for output in (0..).map_while(|index| unsafe { adapter.EnumOutputs(index) }.ok()) {
            // SAFETY: GetDesc only reads the live output.
            let Ok(description) = (unsafe { output.GetDesc() }) else {
                continue;
            };
            let name_length = description
                .DeviceName
                .iter()
                .position(|&unit| unit == 0)
                .unwrap_or(description.DeviceName.len());
            if description.AttachedToDesktop.as_bool()
                && String::from_utf16_lossy(&description.DeviceName[..name_length]) == device_name
            {
                return Some(description.DesktopCoordinates);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rect(left: i32, top: i32, right: i32, bottom: i32) -> RECT {
        RECT {
            left,
            top,
            right,
            bottom,
        }
    }

    #[test]
    fn rectangles_that_share_area_overlap() {
        let monitor = rect(0, 0, 1920, 1080);
        assert!(overlaps(&rect(100, 100, 200, 200), &monitor));
        assert!(overlaps(&rect(-50, -50, 10, 10), &monitor));
        assert!(!overlaps(&rect(1920, 0, 3840, 1080), &monitor));
        assert!(!overlaps(&rect(0, 1080, 100, 1200), &monitor));
    }
}
