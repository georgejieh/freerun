//! Live recording of a real window through the `freerund` binary and its pipe: start, reads,
//! marks, metadata, events, watches, cancel and stop. These need a signed-in desktop, so they
//! are ignored by default; run them with `cargo test --test live_windows -- --ignored`.

#![cfg(windows)]

mod support;

use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde_json::{Map, Value, json};
use support::pipe::{Daemon, Pipe, read_parts};
use support::window::TestWindow;
use windows::Win32::Foundation::{LPARAM, RECT};
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, HDC, HMONITOR};
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext,
};
use windows::core::BOOL;

const BINARY: &str = env!("CARGO_BIN_EXE_freerund");
/// The window's colour as 0x00BBGGRR: RGB (200, 60, 30).
const COLOR: u32 = 0x001e_3cc8;
const RGB: [u8; 3] = [200, 60, 30];
/// How far a decoded pixel may stray from the window's colour after H.264 and JPEG.
const COLOR_TOLERANCE: u8 = 16;

/// A daemon recording a fresh test window, with an attached client.
fn recording(name: &str) -> (TestWindow, Daemon, Pipe) {
    let window = support::window(120, 120, 960, 540, COLOR);
    let daemon = Daemon::start(BINARY, name);
    let mut pipe = daemon.attach();
    let target = format!("window:{}", window.raw());
    let start = pipe.request(1, "start", json!({"target": target}));
    assert_eq!(start["ok"], true, "{start:?}");
    assert_eq!(start["recording_id"].as_str().map(str::len), Some(16));
    assert!(start["target"].as_str().unwrap().starts_with("window 0x"));
    assert_eq!(start["size"]["width"], 768);
    (window, daemon, pipe)
}

fn now_us(pipe: &mut Pipe) -> u64 {
    pipe.request(900, "status", json!({}))["duration_us"]
        .as_u64()
        .unwrap()
}

fn frame_times(header: &Map<String, Value>) -> Vec<u64> {
    header["frames"]
        .as_array()
        .unwrap()
        .iter()
        .map(|frame| frame["t_us"].as_u64().unwrap())
        .collect()
}

/// The RGB of the centre pixel of each frame.
fn centre_pixels(header: &Map<String, Value>, payload: &[u8]) -> Vec<[u8; 3]> {
    header["frames"]
        .as_array()
        .unwrap()
        .iter()
        .map(|frame| {
            let offset = frame["offset"].as_u64().unwrap() as usize;
            let length = frame["length"].as_u64().unwrap() as usize;
            let jpeg = STANDARD.decode(&payload[offset..offset + length]).unwrap();
            let mut decoder = zune_jpeg::JpegDecoder::new(std::io::Cursor::new(jpeg));
            let pixels = decoder.decode().unwrap();
            let info = decoder.info().unwrap();
            let (width, height) = (usize::from(info.width), usize::from(info.height));
            let centre = ((height / 2) * width + width / 2) * 3;
            [pixels[centre], pixels[centre + 1], pixels[centre + 2]]
        })
        .collect()
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_window_is_recorded_read_marked_and_stopped_over_the_pipe() {
    let (_window, _daemon, mut pipe) = recording("live-read");
    std::thread::sleep(Duration::from_millis(1_500));
    let end_us = now_us(&mut pipe);
    pipe.send_request(
        2,
        "read",
        json!({"start_us": 0, "end_us": end_us, "fps": 4}),
    );
    let (blob, _) = pipe.blob();
    assert_eq!(blob.content_type, "application/x-freerun-read");
    let (header, payload) = read_parts(&blob);
    let times = frame_times(&header);
    assert!(times.len() >= 4, "{header:?}");
    for pixel in centre_pixels(&header, payload) {
        for (got, want) in pixel.iter().zip(RGB) {
            assert!(
                got.abs_diff(want) <= COLOR_TOLERANCE,
                "{pixel:?} against {RGB:?}"
            );
        }
    }
    assert_eq!(header["audio"], Value::Null);

    let status = pipe.request(3, "status", json!({}));
    assert_eq!(status["recording"], true);
    assert_eq!(status["state"], "running");
    println!(
        "encoder {}, decoder {}",
        status["encoder"]["kind"], status["decoder"]
    );

    let mark = pipe.request(4, "mark", json!({"label": "checkpoint"}));
    let mark_us = mark["t_us"].as_u64().unwrap();
    let metadata = pipe.request(5, "metadata", json!({}));
    assert_eq!(
        metadata["marks"],
        json!([{"t_us": mark_us, "label": "checkpoint"}])
    );
    assert!(metadata["span"]["end_us"].as_u64().unwrap() > 1_000_000);
    let mut screen = metadata["screen"].clone();
    let at_us = screen
        .as_object_mut()
        .and_then(|fields| fields.remove("at_us"))
        .and_then(|at_us| at_us.as_u64())
        .unwrap();
    assert!(
        at_us > 1_000_000,
        "a window's mapping holds for now: {at_us}"
    );
    assert_eq!(
        screen,
        json!({
            "area": "window_frame", "x": 120, "y": 120, "width": 960, "height": 540,
            "content": {"left": 0, "top": 0, "width": 768, "height": 432},
            "scale_x": 1.25, "scale_y": 1.25,
        })
    );
    let events = pipe.request(6, "events", json!({}));
    let kinds: Vec<&str> = events["events"]
        .as_array()
        .unwrap()
        .iter()
        .map(|event| event["kind"].as_str().unwrap())
        .collect();
    assert!(kinds.contains(&"mark"), "{kinds:?}");

    let stop = pipe.request(7, "stop", json!({}));
    assert_eq!(stop["ok"], true, "{stop:?}");
    let after = pipe.request(8, "read", json!({"start_us": 0, "fps": 1}));
    assert_eq!(after["error"]["code"], "not_recording");
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_read_that_ends_in_the_future_waits_for_its_end() {
    let (window, _daemon, mut pipe) = recording("live-future");
    window.animate();
    std::thread::sleep(Duration::from_millis(500));
    let start_us = now_us(&mut pipe);
    let end_us = start_us + 1_000_000;
    let asked = Instant::now();
    pipe.send_request(
        2,
        "read",
        json!({"start_us": start_us, "end_us": end_us, "fps": 4}),
    );
    let (blob, _) = pipe.blob();
    let waited = asked.elapsed();
    assert!(waited >= Duration::from_millis(900), "{waited:?}");
    assert!(waited < Duration::from_millis(3_000), "{waited:?}");
    let (header, _) = read_parts(&blob);
    let times = frame_times(&header);
    assert_eq!(times.len(), 4, "{times:?}");
    assert!(*times.last().unwrap() >= end_us - 300_000, "{times:?}");
    assert!(*times.last().unwrap() < end_us);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_watch_returns_and_a_cancelled_one_returns_promptly() {
    let (window, _daemon, mut pipe) = recording("live-watch");
    window.animate();
    std::thread::sleep(Duration::from_millis(300));
    let asked = Instant::now();
    pipe.send_request(2, "watch", json!({"seconds": 1, "fps": 2}));
    let (blob, _) = pipe.blob();
    assert!(asked.elapsed() < Duration::from_millis(3_000));
    let (header, _) = read_parts(&blob);
    assert_eq!(header["ended_by"], "end");
    assert_eq!(frame_times(&header).len(), 2);

    pipe.send_request(3, "watch", json!({"seconds": 20, "fps": 2}));
    std::thread::sleep(Duration::from_millis(1_200));
    let cancelled_at = Instant::now();
    pipe.send_request(4, "cancel", json!({"request_id": 3}));
    let (blob, controls) = pipe.blob();
    assert!(
        cancelled_at.elapsed() < Duration::from_millis(1_000),
        "{:?}",
        cancelled_at.elapsed()
    );
    let (header, _) = read_parts(&blob);
    assert_eq!(header["cancelled"], true);
    assert_eq!(header["ended_by"], "cancelled");
    assert!(!frame_times(&header).is_empty());
    let cancel = controls
        .into_iter()
        .find(|fields| fields["id"] == 4)
        .unwrap_or_else(|| pipe.receive().unwrap().as_object().cloned().unwrap());
    assert_eq!(cancel["found"], true);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_change_of_colour_shows_in_the_frames_and_the_events() {
    let (window, _daemon, mut pipe) = recording("live-change");
    std::thread::sleep(Duration::from_millis(1_000));
    window.set_color(0x0000_ff00);
    std::thread::sleep(Duration::from_millis(1_200));
    pipe.send_request(
        2,
        "read",
        json!({"start_us": 0, "fps": 2, "skip_unchanged": true}),
    );
    let (blob, _) = pipe.blob();
    let (header, payload) = read_parts(&blob);
    let pixels = centre_pixels(&header, payload);
    let last = pixels.last().unwrap();
    assert!(last[1] > 200 && last[0] < 40 && last[2] < 40, "{pixels:?}");
    assert!(
        !header["skipped"].as_array().unwrap().is_empty(),
        "{header:?}"
    );
    let events = pipe.request(3, "events", json!({}));
    let changes = events["events"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|event| event["kind"] == "change")
        .count();
    assert!(changes >= 1, "{events:?}");
}

/// The rectangle of every monitor on the desktop, in physical pixels.
fn monitor_rects() -> Vec<[i64; 4]> {
    unsafe extern "system" fn collect(
        _monitor: HMONITOR,
        _dc: HDC,
        rect: *mut RECT,
        state: LPARAM,
    ) -> BOOL {
        // SAFETY: `state` is the address of the vector below, alive for the call, and Windows
        // passes a valid rectangle.
        let (rects, rect) = unsafe { (&mut *(state.0 as *mut Vec<[i64; 4]>), &*rect) };
        rects.push([
            i64::from(rect.left),
            i64::from(rect.top),
            i64::from(rect.right - rect.left),
            i64::from(rect.bottom - rect.top),
        ]);
        BOOL(1)
    }
    let mut rects: Vec<[i64; 4]> = Vec::new();
    // SAFETY: setting the awareness has no preconditions; a second call fails harmlessly. The
    // callback writes only to `rects`, which outlives the enumeration.
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let _ = EnumDisplayMonitors(None, None, Some(collect), LPARAM((&raw mut rects) as isize));
    }
    rects
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn each_monitor_reports_its_place_on_the_desktop() {
    let rects = monitor_rects();
    let daemon = Daemon::start(BINARY, "live-monitors");
    let mut pipe = daemon.attach();
    for index in 0..rects.len() {
        let target = format!("monitor:{index}");
        let start = pipe.request(1, "start", json!({"target": target, "audio_sources": []}));
        assert_eq!(start["ok"], true, "{start:?}");
        let screen = pipe.request(2, "metadata", json!({}))["screen"].clone();
        let place = ["x", "y", "width", "height"].map(|key| screen[key].as_i64().unwrap());
        assert_eq!(screen["area"], "monitor");
        assert!(rects.contains(&place), "{place:?} not in {rects:?}");
        if index == 0 {
            assert_eq!(place[..2], [0, 0]);
        }
        assert_eq!(
            [place[2], place[3]],
            [
                start["source_size"]["width"].as_i64().unwrap(),
                start["source_size"]["height"].as_i64().unwrap()
            ]
        );
        println!("monitor {index}: {screen}");
        assert_eq!(pipe.request(3, "stop", json!({}))["ok"], true);
    }
}
