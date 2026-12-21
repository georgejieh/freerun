//! What the person at the computer sees and controls during a live recording, through the
//! `freerund` binary: the indicator, the hotkeys and the blacked-out apps. These need a
//! signed-in desktop, so they are ignored by default; run them with
//! `cargo test --release --test live_controls -- --ignored --test-threads=1`, without touching
//! the keyboard or mouse.
//!
//! The stop hotkey is tested by posting `WM_HOTKEY` to the daemon's input window, the message
//! Windows posts when the keys are pressed, so the test takes the same path as a key press
//! from the message on. A key press through `SendInput` would be injected, and a test cannot
//! make Windows treat it as the user's.

#![cfg(windows)]

mod support;

use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde_json::{Map, Value, json};
use support::pipe::{Daemon, Pipe, read_parts};
use support::window::{TestWindow, WindowSpec};
use windows::Win32::Foundation::{HWND, LPARAM, RECT, WPARAM};
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext,
};
use windows::Win32::UI::WindowsAndMessaging::{
    FindWindowExW, GW_HWNDNEXT, GWL_EXSTYLE, GetWindow, GetWindowDisplayAffinity, GetWindowLongW,
    GetWindowRect, GetWindowThreadProcessId, HWND_MESSAGE, IsWindowVisible, PostMessageW,
    WDA_EXCLUDEFROMCAPTURE, WM_HOTKEY, WS_EX_NOACTIVATE, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
};
use windows::core::{PCWSTR, w};

const BINARY: &str = env!("CARGO_BIN_EXE_freerund");
/// Blue, as 0x00BBGGRR, and as RGB.
const BLUE: u32 = 0x00c0_3010;
const BLUE_RGB: [u8; 3] = [16, 48, 192];
/// Green, as 0x00BBGGRR.
const GREEN: u32 = 0x0000_c000;
/// How far a decoded pixel may stray after H.264 and JPEG.
const TOLERANCE: u8 = 24;
/// Longest time a user's stop may take to end the recording and remove the indicator.
const STOP_LIMIT: Duration = Duration::from_millis(200);

fn physical_pixels() {
    // SAFETY: setting the awareness has no preconditions; a second call fails harmlessly.
    let _ = unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
}

/// The windows of class `class` that process `process_id` owns, top-level when `parent` is
/// `None` or message-only when it is `HWND_MESSAGE`.
fn windows_of(process_id: u32, parent: Option<HWND>, class: PCWSTR) -> Vec<HWND> {
    let mut found = Vec::new();
    let mut after = None;
    // SAFETY: FindWindowExW and GetWindowThreadProcessId accept any handle; the out pointer is
    // a valid local.
    unsafe {
        while let Ok(window) = FindWindowExW(parent, after, class, PCWSTR::null()) {
            let mut owner = 0;
            GetWindowThreadProcessId(window, Some(&mut owner));
            if owner == process_id {
                found.push(window);
            }
            after = Some(window);
        }
    }
    found
}

fn indicator_of(daemon: &Daemon) -> Option<HWND> {
    windows_of(daemon.process_id(), None, w!("freerund-indicator"))
        .into_iter()
        .next()
}

fn start(pipe: &mut Pipe, arguments: Value) -> Map<String, Value> {
    let start = pipe.request(1, "start", arguments);
    assert_eq!(start["ok"], true, "{start:?}");
    start
}

/// The RGB at desktop point `(x, y)` of the newest frame of a recording of the primary
/// monitor, which lies at the desktop's origin.
fn pixel_at(pipe: &mut Pipe, start: &Map<String, Value>, x: i32, y: i32) -> [u8; 3] {
    let end_us = pipe.request(2, "status", json!({}))["duration_us"]
        .as_u64()
        .unwrap();
    pipe.send_request(
        3,
        "read",
        json!({"start_us": end_us.saturating_sub(1_000_000), "end_us": end_us, "fps": 4}),
    );
    let (blob, _) = pipe.blob();
    let (header, payload) = read_parts(&blob);
    let frame = header["frames"]
        .as_array()
        .and_then(|frames| frames.last())
        .unwrap_or_else(|| {
            let status = pipe.request(9, "status", json!({}));
            let metadata = pipe.request(10, "metadata", json!({}));
            panic!("no frame in {header:?}; {status:?}; {metadata:?}")
        })
        .clone();
    let offset = frame["offset"].as_u64().unwrap() as usize;
    let length = frame["length"].as_u64().unwrap() as usize;
    let jpeg = STANDARD.decode(&payload[offset..offset + length]).unwrap();
    let mut decoder = zune_jpeg::JpegDecoder::new(std::io::Cursor::new(jpeg));
    let pixels = decoder.decode().unwrap();
    let info = decoder.info().unwrap();
    let (width, height) = (usize::from(info.width), usize::from(info.height));
    let source_width = start["source_size"]["width"].as_u64().unwrap() as usize;
    let source_height = start["source_size"]["height"].as_u64().unwrap() as usize;
    let column = (x.max(0) as usize * width / source_width).min(width - 1);
    let row = (y.max(0) as usize * height / source_height).min(height - 1);
    let index = (row * width + column) * 3;
    [pixels[index], pixels[index + 1], pixels[index + 2]]
}

fn is_near(pixel: [u8; 3], want: [u8; 3]) -> bool {
    pixel
        .iter()
        .zip(want)
        .all(|(got, want)| got.abs_diff(want) <= TOLERANCE)
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_indicator_shows_without_focus_and_stays_out_of_the_recording() {
    physical_pixels();
    let daemon = Daemon::start(BINARY, "live-indicator");
    let mut pipe = daemon.attach();
    let start = start(&mut pipe, json!({"target": "screen"}));
    std::thread::sleep(Duration::from_millis(300));
    let indicator = indicator_of(&daemon).expect("the daemon shows an indicator");
    let mut rect = RECT::default();
    let mut affinity = 0;
    // SAFETY: the handle is the daemon's live indicator; the out pointers are valid locals.
    unsafe {
        assert!(IsWindowVisible(indicator).as_bool());
        GetWindowDisplayAffinity(indicator, &mut affinity).unwrap();
        GetWindowRect(indicator, &mut rect).unwrap();
        let style = GetWindowLongW(indicator, GWL_EXSTYLE) as u32;
        for flag in [WS_EX_TOPMOST, WS_EX_NOACTIVATE, WS_EX_TRANSPARENT] {
            assert_ne!(style & flag.0, 0, "style {style:#x} lacks {:#x}", flag.0);
        }
    }
    assert_eq!(affinity, WDA_EXCLUDEFROMCAPTURE.0);
    let status = pipe.request(4, "status", json!({}));
    assert_eq!(
        status["indicator"],
        json!({"shown": true, "state": "recording", "capture_affinity": "exclude",
               "visible_in_capture": false})
    );

    // A blue window under the dot: the recording shows blue where the dot is.
    let (centre_x, centre_y) = ((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2);
    let under = TestWindow::open(WindowSpec {
        left: centre_x - 120,
        top: centre_y - 120,
        width: 240,
        height: 240,
        color: BLUE,
        is_topmost: true,
    });
    // The indicator moves back to the top of the topmost windows every second.
    std::thread::sleep(Duration::from_millis(1_500));
    let mut below = indicator;
    let mut is_above = false;
    for _ in 0..10_000 {
        // SAFETY: GetWindow accepts any handle and ends the chain with an error.
        match unsafe { GetWindow(below, GW_HWNDNEXT) } {
            Ok(next) if next.0 as isize == under.raw() => {
                is_above = true;
                break;
            }
            Ok(next) => below = next,
            Err(_) => break,
        }
    }
    assert!(is_above, "the dot lies above the blue window on screen");
    let pixel = pixel_at(&mut pipe, &start, centre_x, centre_y);
    assert!(is_near(pixel, BLUE_RGB), "{pixel:?} where the dot is");
    drop(under);
    assert_eq!(pipe.request(5, "stop", json!({}))["ok"], true);
    std::thread::sleep(Duration::from_millis(100));
    assert!(
        indicator_of(&daemon).is_none(),
        "the dot goes with the recording"
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_mark_and_stop_hotkeys_mark_and_end_the_recording_at_once() {
    physical_pixels();
    let daemon = Daemon::start(BINARY, "live-hotkeys");
    let mut pipe = daemon.attach();
    start(
        &mut pipe,
        json!({"target": "screen", "hotkey_mark": "ctrl+alt+shift+f7",
               "hotkey_stop": "ctrl+alt+shift+f8"}),
    );
    let status = pipe.request(2, "status", json!({}));
    assert_eq!(status["hotkeys"]["mark"]["keys"], "ctrl+alt+shift+f7");
    assert_eq!(status["hotkeys"]["mark"]["registered"], true, "{status:?}");
    assert_eq!(status["hotkeys"]["stop"]["registered"], true, "{status:?}");
    assert!(status["user_idle_ms"].is_u64(), "{status:?}");
    let input = windows_of(
        daemon.process_id(),
        Some(HWND_MESSAGE),
        w!("freerund-input"),
    );
    let input = *input.first().expect("the daemon's input window");
    let post = |id: usize| {
        // SAFETY: posting to the daemon's message-only window has no other effect.
        unsafe { PostMessageW(Some(input), WM_HOTKEY, WPARAM(id), LPARAM(0)) }.unwrap();
    };

    post(1);
    std::thread::sleep(Duration::from_millis(200));
    let metadata = pipe.request(3, "metadata", json!({}));
    let marks = metadata["marks"].as_array().unwrap();
    assert_eq!(marks.len(), 1, "{metadata:?}");
    assert_eq!(marks[0]["label"], "hotkey");

    let pressed = Instant::now();
    post(2);
    let mut stopped = None;
    while pressed.elapsed() < Duration::from_secs(2) {
        let status = pipe.request(4, "status", json!({}));
        if status["recording"] == false && indicator_of(&daemon).is_none() {
            stopped = Some((pressed.elapsed(), status));
            break;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    let (elapsed, status) = stopped.expect("the stop hotkey ends the recording");
    println!(
        "stopped and the indicator gone {} ms after the hotkey",
        elapsed.as_millis()
    );
    assert!(elapsed <= STOP_LIMIT, "{elapsed:?}");
    assert_eq!(status["user_stop"]["trigger"], "hotkey");
    assert!(
        windows_of(
            daemon.process_id(),
            Some(HWND_MESSAGE),
            w!("freerund-input")
        )
        .is_empty()
    );
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn an_excluded_apps_window_is_black_and_cannot_be_the_target() {
    physical_pixels();
    let exe = std::env::current_exe().unwrap();
    let name = exe.file_name().unwrap().to_string_lossy().into_owned();
    let window = TestWindow::open(WindowSpec {
        left: 300,
        top: 200,
        width: 400,
        height: 300,
        color: GREEN,
        is_topmost: true,
    });
    std::thread::sleep(Duration::from_millis(300));
    let daemon = Daemon::start(BINARY, "live-excluded");
    let mut pipe = daemon.attach();

    let refused = pipe.request(
        1,
        "start",
        json!({"target": format!("window:{}", window.raw()), "excluded_apps": [name.to_uppercase()]}),
    );
    assert_eq!(refused["ok"], false, "{refused:?}");
    assert_eq!(refused["error"]["code"], "bad_request");
    assert!(
        refused["error"]["message"]
            .as_str()
            .unwrap()
            .contains("excluded_apps")
    );

    let start = start(
        &mut pipe,
        json!({"target": "screen", "excluded_apps": [name]}),
    );
    std::thread::sleep(Duration::from_millis(1_000));
    for (x, y) in [(500, 350), (310, 210), (690, 490)] {
        let pixel = pixel_at(&mut pipe, &start, x, y);
        assert!(
            pixel.iter().all(|&value| value <= 24),
            "{pixel:?} at {x},{y}"
        );
    }
    let status = pipe.request(4, "status", json!({}));
    assert_eq!(status["exclusions"]["windows"], 1, "{status:?}");
    assert!(
        status["exclusions"]["frames"].as_u64().unwrap() > 10,
        "{status:?}"
    );
    let events = pipe.request(5, "events", json!({"start_us": 0}));
    assert!(
        events["events"]
            .as_array()
            .unwrap()
            .iter()
            .any(|event| event["kind"] == "capture_blacked_out" && event["windows"] == 1),
        "{events:?}"
    );
}
