//! A test pattern played by `ffplay`, as full-motion video for the capture bench. The player
//! is stopped when dropped.

use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{HWND, LPARAM};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetWindowThreadProcessId, IsWindowVisible,
};
use windows::core::BOOL;

/// Longest wait for the player's window to appear.
const WINDOW_WAIT: Duration = Duration::from_secs(10);

pub struct Player {
    child: Child,
    window: isize,
}

impl Player {
    /// Plays a 1920x1080 pattern at 30 fps over the whole primary screen.
    pub fn full_screen() -> Result<Self, String> {
        Self::start(&["-fs"], "1920x1080")
    }

    /// Plays a 1280x720 pattern at 30 fps in a window.
    pub fn windowed() -> Result<Self, String> {
        Self::start(&["-left", "100", "-top", "100"], "1280x720")
    }

    fn start(placement: &[&str], size: &str) -> Result<Self, String> {
        let source = format!("testsrc2=size={size}:rate=30");
        let child = Command::new("ffplay")
            .args(["-hide_banner", "-loglevel", "error", "-an", "-f", "lavfi"])
            .args(placement)
            .args(["-i", &source])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|error| format!("ffplay did not start: {error}"))?;
        let mut player = Self { child, window: 0 };
        let deadline = Instant::now() + WINDOW_WAIT;
        loop {
            if let Some(window) = window_of(player.child.id()) {
                player.window = window;
                // The first frames of the pattern settle the window before measuring.
                std::thread::sleep(Duration::from_secs(1));
                return Ok(player);
            }
            if Instant::now() >= deadline {
                return Err("ffplay showed no window".into());
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    /// The player's window, as `CaptureTarget::Window` takes it.
    pub fn window(&self) -> isize {
        self.window
    }
}

impl Drop for Player {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// The first visible top-level window of process `pid`.
fn window_of(pid: u32) -> Option<isize> {
    struct Search {
        pid: u32,
        found: Option<isize>,
    }
    unsafe extern "system" fn visit(window: HWND, data: LPARAM) -> BOOL {
        // SAFETY: `data` is the `Search` that `window_of` passed, alive for the enumeration.
        let search = unsafe { &mut *(data.0 as *mut Search) };
        let mut pid = 0;
        // SAFETY: reads from a window handle Windows enumerated; writes a valid local.
        unsafe { GetWindowThreadProcessId(window, Some(&mut pid)) };
        // SAFETY: IsWindowVisible only reads the handle.
        if pid == search.pid && unsafe { IsWindowVisible(window) }.as_bool() {
            search.found = Some(window.0 as isize);
            return BOOL(0);
        }
        BOOL(1)
    }
    let mut search = Search { pid, found: None };
    // SAFETY: the callback only uses `search` through the pointer, during this call.
    let _ = unsafe { EnumWindows(Some(visit), LPARAM(&mut search as *mut Search as isize)) };
    search.found
}
