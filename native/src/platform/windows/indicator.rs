//! The recording indicator: a small dot near the bottom-right corner of the recorded monitor,
//! or of the monitor that holds the recorded window, shown while a recording runs. It is red
//! while capture runs and an amber ring while capture is paused.
//!
//! The dot is a topmost tool window that never takes focus and lets the pointer through. It asks
//! to be left out of captures with `WDA_EXCLUDEFROMCAPTURE` (Windows 10 version 2004 and later),
//! so freerun's own recording, and others, do not show it. Where that is refused it asks for
//! `WDA_MONITOR`, under which captures show a black dot instead, and `status` reports it as
//! visible in captures. It runs on a thread of its own with a message loop, and is gone as soon
//! as that thread quits.

use std::cell::Cell;
use std::ffi::c_void;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::thread::JoinHandle;
use std::time::Duration;

use serde_json::{Value, json};
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CombineRgn, CreateEllipticRgn, CreateSolidBrush, DeleteObject, EndPaint, FillRect,
    GetMonitorInfoW, HGDIOBJ, InvalidateRect, MONITOR_DEFAULTTONEAREST, MONITORINFO,
    MonitorFromRect, MonitorFromWindow, PAINTSTRUCT, RGN_DIFF, SetWindowRgn,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, HTTRANSPARENT, HWND_TOPMOST, IsWindowVisible,
    LWA_ALPHA, MA_NOACTIVATE, SW_SHOWNOACTIVATE, SWP_NOACTIVATE, SetLayeredWindowAttributes,
    SetTimer, SetWindowDisplayAffinity, SetWindowPos, ShowWindow, WDA_EXCLUDEFROMCAPTURE,
    WDA_MONITOR, WM_ERASEBKGND, WM_MOUSEACTIVATE, WM_NCHITTEST, WM_PAINT, WM_TIMER, WS_EX_LAYERED,
    WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
};
use windows::core::w;

use super::message;
use crate::timeline::{CaptureState, Timeline};

/// How often the indicator checks whether capture is paused.
const POLL: Duration = Duration::from_millis(100);
/// Polls between moves back to the corner and to the top of the topmost windows.
const POLLS_PER_PLACE: u32 = 10;
/// Red, as `0x00BBGGRR`.
const RED: COLORREF = COLORREF(0x0035_39E5);
/// Amber, as `0x00BBGGRR`.
const AMBER: COLORREF = COLORREF(0x0000_B3FF);
/// The dot's opacity, out of 255.
const OPACITY: u8 = 230;

/// What the indicator lies near: a monitor's desktop rectangle or a window.
#[derive(Debug, Clone, Copy)]
pub enum Place {
    /// The monitor at this rectangle of the virtual desktop.
    Monitor(RECT),
    /// The monitor that holds most of this window, by the window handle's value.
    Window(isize),
}

/// How the dot is kept out of captures.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
enum Affinity {
    None = 0,
    Monitor = 1,
    Exclude = 2,
}

impl Affinity {
    fn from_u8(value: u8) -> Self {
        match value {
            2 => Self::Exclude,
            1 => Self::Monitor,
            _ => Self::None,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Exclude => "exclude",
            Self::Monitor => "monitor",
            Self::None => "none",
        }
    }
}

#[derive(Debug, Default)]
struct Shared {
    is_shown: AtomicBool,
    is_paused: AtomicBool,
    affinity: AtomicU8,
}

/// A shown indicator. Dropping it removes the dot.
#[derive(Debug)]
pub struct Indicator {
    thread_id: u32,
    thread: Option<JoinHandle<()>>,
    shared: Arc<Shared>,
}

impl Indicator {
    /// Shows the dot near `place`, following the capture state on `timeline`.
    pub fn show(place: Place, timeline: Arc<Timeline>) -> Result<Self, String> {
        let shared = Arc::new(Shared::default());
        let (thread_id, thread) = message::spawn("freerund-indicator", {
            let shared = Arc::clone(&shared);
            move |started| run(place, &timeline, &shared, &started)
        })?;
        Ok(Self {
            thread_id,
            thread: Some(thread),
            shared,
        })
    }

    /// The `indicator` field of `status`.
    pub fn status(&self) -> Value {
        let affinity = Affinity::from_u8(self.shared.affinity.load(Ordering::Acquire));
        let state = if self.shared.is_paused.load(Ordering::Acquire) {
            "paused"
        } else {
            "recording"
        };
        json!({
            "shown": self.shared.is_shown.load(Ordering::Acquire),
            "state": state,
            "capture_affinity": affinity.name(),
            "visible_in_capture": affinity != Affinity::Exclude,
        })
    }

    /// Removes the dot and waits for its thread.
    pub fn hide(mut self) {
        self.quit();
    }

    fn quit(&mut self) {
        if let Some(thread) = self.thread.take() {
            message::quit(self.thread_id, thread);
        }
    }
}

impl Drop for Indicator {
    fn drop(&mut self) {
        self.quit();
    }
}

thread_local! {
    /// Whether the dot on this thread shows the paused state.
    static PAUSED: Cell<bool> = const { Cell::new(false) };
}

fn run(
    place: Place,
    timeline: &Timeline,
    shared: &Shared,
    started: &std::sync::mpsc::SyncSender<Result<u32, String>>,
) {
    let window = match create() {
        Ok(window) => window,
        Err(error) => {
            let _ = started.send(Err(format!("the indicator did not open: {error}")));
            return;
        }
    };
    // SAFETY: the window belongs to this thread and is live until DestroyWindow below.
    let affinity = unsafe {
        if SetWindowDisplayAffinity(window, WDA_EXCLUDEFROMCAPTURE).is_ok() {
            Affinity::Exclude
        } else if SetWindowDisplayAffinity(window, WDA_MONITOR).is_ok() {
            Affinity::Monitor
        } else {
            Affinity::None
        }
    };
    shared.affinity.store(affinity as u8, Ordering::Release);
    let size = put_in_corner(window, place, false);
    // SAFETY: as above; the timer is owned by the window and ends with it.
    unsafe {
        let _ = ShowWindow(window, SW_SHOWNOACTIVATE);
        SetTimer(Some(window), 1, POLL.as_millis() as u32, None);
        shared
            .is_shown
            .store(IsWindowVisible(window).as_bool(), Ordering::Release);
    }
    let _ = started.send(Ok(message::thread_id()));
    let mut polls = 0u32;
    let mut size = size;
    message::run_loop(|message| {
        if message.message != WM_TIMER || message.hwnd != window {
            return false;
        }
        let is_paused = matches!(timeline.lock().capture_state(), CaptureState::Paused(_));
        if PAUSED.replace(is_paused) != is_paused {
            shared.is_paused.store(is_paused, Ordering::Release);
            set_shape(window, size, is_paused);
        }
        polls += 1;
        if polls >= POLLS_PER_PLACE {
            polls = 0;
            size = put_in_corner(window, place, is_paused);
        }
        true
    });
    shared.is_shown.store(false, Ordering::Release);
    // SAFETY: the window belongs to this thread.
    let _ = unsafe { DestroyWindow(window) };
}

fn create() -> windows::core::Result<HWND> {
    let class = w!("freerund-indicator");
    let instance = message::register_class(class, Some(indicator_procedure))?;
    // SAFETY: the class is registered with this instance; the window is destroyed by the
    // thread that made it.
    let window = unsafe {
        CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT,
            class,
            w!("freerun is recording"),
            WS_POPUP,
            0,
            0,
            1,
            1,
            None,
            None,
            Some(instance),
            None,
        )
    }?;
    // SAFETY: the window is live and layered.
    unsafe { SetLayeredWindowAttributes(window, COLORREF(0), OPACITY, LWA_ALPHA) }?;
    Ok(window)
}

/// Moves the dot to the bottom-right corner of the work area of `place`'s monitor and to the
/// top of the topmost windows, and returns its size. The dot is a sixtieth of the work area's
/// height, at least 12 pixels, and lies one dot's width from the edges.
fn put_in_corner(window: HWND, place: Place, is_paused: bool) -> i32 {
    // SAFETY: both lookups accept any rectangle or handle and fall back to the nearest
    // monitor; the info structure is a valid local with its size set.
    let work = unsafe {
        let monitor = match place {
            Place::Monitor(rect) => MonitorFromRect(&rect, MONITOR_DEFAULTTONEAREST),
            Place::Window(handle) => {
                MonitorFromWindow(HWND(handle as *mut c_void), MONITOR_DEFAULTTONEAREST)
            }
        };
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        let _ = GetMonitorInfoW(monitor, &mut info);
        info.rcWork
    };
    let size = ((work.bottom - work.top) / 60).max(12);
    let x = work.right - 2 * size;
    let y = work.bottom - 2 * size;
    // SAFETY: the window belongs to this thread.
    let _ = unsafe { SetWindowPos(window, Some(HWND_TOPMOST), x, y, size, size, SWP_NOACTIVATE) };
    set_shape(window, size, is_paused);
    size
}

/// Gives the window the shape of a dot, or of a ring while paused, and repaints it.
fn set_shape(window: HWND, size: i32, is_paused: bool) {
    // SAFETY: the regions are made here; SetWindowRgn takes ownership of the one it is given
    // and the others are deleted.
    unsafe {
        let outer = CreateEllipticRgn(0, 0, size + 1, size + 1);
        if is_paused {
            let ring = size / 4;
            let inner = CreateEllipticRgn(ring, ring, size + 1 - ring, size + 1 - ring);
            CombineRgn(Some(outer), Some(outer), Some(inner), RGN_DIFF);
            let _ = DeleteObject(HGDIOBJ(inner.0));
        }
        SetWindowRgn(window, Some(outer), true);
        let _ = InvalidateRect(Some(window), None, true);
    }
}

unsafe extern "system" fn indicator_procedure(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match message {
        WM_PAINT => {
            let mut paint = PAINTSTRUCT::default();
            let color = if PAUSED.get() { AMBER } else { RED };
            // SAFETY: the window is live while it gets messages; the brush is deleted after use
            // and the paint structure is a valid local.
            unsafe {
                let context = BeginPaint(window, &mut paint);
                let brush = CreateSolidBrush(color);
                FillRect(context, &paint.rcPaint, brush);
                let _ = DeleteObject(HGDIOBJ(brush.0));
                let _ = EndPaint(window, &paint);
            }
            LRESULT(0)
        }
        WM_ERASEBKGND => LRESULT(1),
        WM_NCHITTEST => LRESULT(HTTRANSPARENT as isize),
        WM_MOUSEACTIVATE => LRESULT(MA_NOACTIVATE as isize),
        // SAFETY: the arguments are the ones Windows passed.
        _ => unsafe { DefWindowProcW(window, message, wparam, lparam) },
    }
}
