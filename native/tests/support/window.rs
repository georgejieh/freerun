//! A solid-colour window for capture tests, on its own thread with a message loop. It is shown
//! without activation, and it closes when dropped. Windows Graphics Capture refuses windows
//! with `WS_EX_NOACTIVATE`, so the window does not use that style.

use std::sync::mpsc;
use std::thread::JoinHandle;

use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, HDC, HGDIOBJ, InvalidateRect,
    PAINTSTRUCT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DispatchMessageW, GWLP_USERDATA, GetClientRect, GetMessageW,
    GetWindowLongPtrW, IDC_ARROW, KillTimer, LoadCursorW, MSG, PostMessageW, PostQuitMessage,
    RegisterClassW, SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE, SWP_NOACTIVATE, SWP_NOMOVE,
    SWP_NOZORDER, SetTimer, SetWindowDisplayAffinity, SetWindowLongPtrW, SetWindowPos, ShowWindow,
    ShowWindowAsync, TranslateMessage, WDA_EXCLUDEFROMCAPTURE, WDA_NONE, WINDOW_EX_STYLE,
    WINDOW_LONG_PTR_INDEX, WM_CLOSE, WM_DESTROY, WM_ERASEBKGND, WM_PAINT, WM_TIMER, WM_USER,
    WNDCLASSW, WS_EX_TOPMOST, WS_POPUP,
};
use windows::core::{PCWSTR, w};

const CLASS_NAME: PCWSTR = w!("freerun-test-window");
/// Asks the window's thread to set or clear its capture exclusion (`wparam` 1 or 0).
const SET_EXCLUDED: u32 = WM_USER + 1;
/// Asks the window's thread to start moving a block across the window at about 60 fps.
const ANIMATE: u32 = WM_USER + 2;
const ANIMATION_TIMER: usize = 1;
const ANIMATION_MS: u32 = 15;
/// Bytes of the window's own storage: the animation step.
const EXTRA_BYTES: i32 = std::mem::size_of::<isize>() as i32;
const STEP_INDEX: WINDOW_LONG_PTR_INDEX = WINDOW_LONG_PTR_INDEX(0);

/// Black, as a GDI colour.
pub const BLACK: u32 = 0x0000_0000;
/// White, as a GDI colour.
pub const WHITE: u32 = 0x00ff_ffff;

/// Where a test window goes and how it looks.
#[derive(Debug, Clone, Copy)]
pub struct WindowSpec {
    /// Left edge on the virtual desktop, in pixels.
    pub left: i32,
    /// Top edge on the virtual desktop, in pixels.
    pub top: i32,
    /// Width in pixels.
    pub width: i32,
    /// Height in pixels.
    pub height: i32,
    /// Fill colour, as 0x00BBGGRR.
    pub color: u32,
    /// Whether it stays above other windows.
    pub is_topmost: bool,
}

/// A test window. Dropping it closes the window and ends its thread.
pub struct TestWindow {
    window: isize,
    thread: Option<JoinHandle<()>>,
}

impl TestWindow {
    /// Opens a window as `spec` says and waits until it exists.
    pub fn open(spec: WindowSpec) -> Self {
        let (sender, receiver) = mpsc::channel();
        let thread = std::thread::spawn(move || window_thread(spec, &sender));
        let window = receiver
            .recv()
            .expect("the test window thread sends its handle");
        Self {
            window,
            thread: Some(thread),
        }
    }

    /// The handle's value, as `CaptureTarget::Window` takes it.
    pub fn raw(&self) -> isize {
        self.window
    }

    fn handle(&self) -> HWND {
        HWND(self.window as *mut _)
    }

    /// Repaints the window in `color`.
    pub fn set_color(&self, color: u32) {
        // SAFETY: the handle is this test's window; both calls only post to it.
        unsafe {
            SetWindowLongPtrW(self.handle(), GWLP_USERDATA, color as isize);
            let _ = InvalidateRect(Some(self.handle()), None, true);
        }
    }

    /// Minimises the window without activating another.
    pub fn minimise(&self) {
        // SAFETY: the handle is this test's window; the call only posts to it.
        unsafe {
            let _ = ShowWindowAsync(self.handle(), SW_SHOWMINNOACTIVE);
        }
    }

    /// Restores the window without activating it.
    pub fn restore(&self) {
        // SAFETY: the handle is this test's window; the call only posts to it.
        unsafe {
            let _ = ShowWindowAsync(self.handle(), SW_SHOWNOACTIVATE);
        }
    }

    /// Resizes the window, keeping its place.
    pub fn resize(&self, width: i32, height: i32) {
        // SAFETY: the handle is this test's window, alive until `close`.
        unsafe {
            SetWindowPos(
                self.handle(),
                None,
                0,
                0,
                width,
                height,
                SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
            )
            .expect("the test window resizes");
        }
    }

    /// Starts moving a black block across the window and shifting its colour about 60 times a
    /// second, so every frame differs.
    pub fn animate(&self) {
        // SAFETY: the handle is this test's window; the call only posts to it.
        unsafe {
            PostMessageW(Some(self.handle()), ANIMATE, WPARAM(0), LPARAM(0))
                .expect("the test window takes the message");
        }
    }

    /// Sets or clears `WDA_EXCLUDEFROMCAPTURE` on the window, from its own thread.
    pub fn set_excluded(&self, is_excluded: bool) {
        // SAFETY: the handle is this test's window; the call only posts to it.
        unsafe {
            PostMessageW(
                Some(self.handle()),
                SET_EXCLUDED,
                WPARAM(usize::from(is_excluded)),
                LPARAM(0),
            )
            .expect("the test window takes the message");
        }
    }

    /// Closes the window and waits for its thread to end.
    pub fn close(mut self) {
        self.close_now();
    }

    fn close_now(&mut self) {
        if let Some(thread) = self.thread.take() {
            // SAFETY: posting to a closed window fails harmlessly.
            unsafe {
                let _ = PostMessageW(Some(self.handle()), WM_CLOSE, WPARAM(0), LPARAM(0));
            }
            let _ = thread.join();
        }
    }
}

impl Drop for TestWindow {
    fn drop(&mut self) {
        self.close_now();
    }
}

fn window_thread(spec: WindowSpec, sender: &mpsc::Sender<isize>) {
    // SAFETY: the class and window are made and used on this thread; the message structure
    // is a valid local.
    unsafe {
        let instance = GetModuleHandleW(None).expect("the module handle");
        let class = WNDCLASSW {
            lpfnWndProc: Some(window_proc),
            hInstance: instance.into(),
            lpszClassName: CLASS_NAME,
            cbWndExtra: EXTRA_BYTES,
            // The arrow, so a pointer over the window has a known shape.
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            ..Default::default()
        };
        // A second registration in the same process fails harmlessly.
        RegisterClassW(&class);
        let mut ex_style = WINDOW_EX_STYLE(0);
        if spec.is_topmost {
            ex_style |= WS_EX_TOPMOST;
        }
        let window = CreateWindowExW(
            WINDOW_EX_STYLE(ex_style.0),
            CLASS_NAME,
            w!("freerun capture test"),
            WS_POPUP,
            spec.left,
            spec.top,
            spec.width,
            spec.height,
            None,
            None,
            Some(instance.into()),
            None,
        )
        .expect("the test window opens");
        SetWindowLongPtrW(window, GWLP_USERDATA, spec.color as isize);
        // Shown without activation, so the test never takes the keyboard focus.
        let _ = ShowWindow(window, SW_SHOWNOACTIVATE);
        sender
            .send(window.0 as isize)
            .expect("the test waits for the handle");
        let mut message = MSG::default();
        while GetMessageW(&mut message, None, 0, 0).as_bool() {
            let _ = TranslateMessage(&message);
            DispatchMessageW(&message);
        }
    }
}

unsafe extern "system" fn window_proc(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    // SAFETY: Windows calls this on the window's thread with a live handle; `wparam` of
    // WM_ERASEBKGND is the device context to paint.
    unsafe {
        match message {
            WM_ERASEBKGND => {
                let color = GetWindowLongPtrW(window, GWLP_USERDATA) as u32;
                let step = GetWindowLongPtrW(window, STEP_INDEX);
                let mut rect = RECT::default();
                let _ = GetClientRect(window, &mut rect);
                let context = HDC(wparam.0 as *mut _);
                let brush = CreateSolidBrush(COLORREF(color));
                FillRect(context, &rect, brush);
                let _ = DeleteObject(HGDIOBJ(brush.0));
                if step > 0 {
                    let width = (rect.right - rect.left).max(1);
                    let left = ((step * 9) % isize::try_from(width).unwrap_or(1)) as i32;
                    let block = RECT {
                        left,
                        top: rect.bottom / 3,
                        right: left + width / 6,
                        bottom: rect.bottom * 2 / 3,
                    };
                    let black = CreateSolidBrush(COLORREF(BLACK));
                    FillRect(context, &block, black);
                    let _ = DeleteObject(HGDIOBJ(black.0));
                }
                LRESULT(1)
            }
            ANIMATE => {
                SetWindowLongPtrW(window, STEP_INDEX, 1);
                SetTimer(Some(window), ANIMATION_TIMER, ANIMATION_MS, None);
                LRESULT(0)
            }
            WM_TIMER => {
                let step = GetWindowLongPtrW(window, STEP_INDEX) + 1;
                SetWindowLongPtrW(window, STEP_INDEX, step);
                let color = GetWindowLongPtrW(window, GWLP_USERDATA) as u32;
                let shifted = color.wrapping_add(0x0003_0507) & 0x00ff_ffff;
                SetWindowLongPtrW(window, GWLP_USERDATA, shifted as isize);
                let _ = InvalidateRect(Some(window), None, true);
                LRESULT(0)
            }
            WM_PAINT => {
                let mut paint = PAINTSTRUCT::default();
                BeginPaint(window, &mut paint);
                let _ = EndPaint(window, &paint);
                LRESULT(0)
            }
            SET_EXCLUDED => {
                let affinity = if wparam.0 == 0 {
                    WDA_NONE
                } else {
                    WDA_EXCLUDEFROMCAPTURE
                };
                let _ = SetWindowDisplayAffinity(window, affinity);
                LRESULT(0)
            }
            WM_DESTROY => {
                let _ = KillTimer(Some(window), ANIMATION_TIMER);
                PostQuitMessage(0);
                LRESULT(0)
            }
            _ => DefWindowProcW(window, message, wparam, lparam),
        }
    }
}
