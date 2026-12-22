//! Capture of the primary monitor into a recording sink. These need a signed-in desktop and a
//! GPU, so most are ignored by default; run them with
//! `cargo test --test capture_monitors -- --ignored`.

#![cfg(windows)]

mod support;

use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use freerund::capture::{CaptureEventKind, SourceMethod};
use freerund::clock::RecordingClock;
use freerund::hot::UNCHANGED_SCORE;
use freerund::platform::windows::capture::{
    Capture, CaptureInfo, CaptureOptions, CaptureTarget, POOL_SLOTS,
};
use freerund::scale::{READ_LONG_EDGE, fit_rect, read_size};
use support::sink::{Holding, Recording, RecordingSink};
use support::window::{BLACK, TestWindow, WHITE, WindowSpec};

/// Grey, as a GDI colour.
const GREY: u32 = 0x0080_8080;
use support::{WAIT, start, window};
use windows::Win32::Foundation::POINT;
use windows::Win32::UI::WindowsAndMessaging::{GetCursorPos, SetCursorPos};

/// Held by tests that capture the primary monitor: one process can duplicate an output only
/// once at a time.
static MONITOR: Mutex<()> = Mutex::new(());

fn lock_monitor() -> MutexGuard<'static, ()> {
    MONITOR.lock().unwrap_or_else(PoisonError::into_inner)
}

fn capture_monitor(method: SourceMethod) {
    let _monitor = lock_monitor();
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(method),
            ..CaptureOptions::default()
        },
        false,
    );
    let info = *capture.info();
    let frames = recording.wait_for("one second of pictures", WAIT, |recorded| {
        let first = recorded.frames.first()?.t_us;
        let last = recorded.frames.last()?.t_us;
        (last - first >= 1_000_000).then(|| recorded.frames.clone())
    });
    capture.stop().expect("capture stops");
    assert_eq!(info.method, method);
    assert_eq!(
        info.read_size,
        read_size(info.source_size, READ_LONG_EDGE).unwrap()
    );
    assert!(frames.iter().all(|frame| frame.size == info.read_size));
    assert!(frames[0].is_restart);
    let span_us = frames.last().map_or(0, |frame| frame.t_us) - frames[0].t_us;
    let fps = (frames.len() - 1) as f64 / (span_us as f64 / 1e6);
    assert!((27.0..=33.0).contains(&fps), "{fps} pictures a second");
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_primary_monitor_is_captured_by_duplication() {
    capture_monitor(SourceMethod::Dxgi);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn the_primary_monitor_is_captured_by_graphics_capture() {
    capture_monitor(SourceMethod::Wgc);
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn excluded_windows_on_a_monitor_are_reported() {
    let _monitor = lock_monitor();
    let excluded = window(200, 200, 320, 240, WHITE);
    excluded.set_excluded(true);
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        false,
    );
    let counted = recording.wait_for("capture_excluded", WAIT, |recorded| {
        recorded.events.iter().find_map(|event| match event.kind {
            CaptureEventKind::ExcludedWindows(count) if count >= 1 => Some(count),
            _ => None,
        })
    });
    excluded.set_excluded(false);
    recording.wait_for("capture_excluded with one window fewer", WAIT, |recorded| {
        recorded
            .events
            .iter()
            .any(|event| event.kind == CaptureEventKind::ExcludedWindows(counted - 1))
            .then_some(())
    });
    capture.stop().expect("capture stops");
    excluded.close();
}

#[test]
fn a_monitor_that_does_not_exist_is_refused() {
    let (sink, _) = RecordingSink::new(false);
    let result = Capture::start(
        CaptureTarget::Monitor(64),
        CaptureOptions::default(),
        RecordingClock::start(),
        move |_, _| Ok(sink),
    );
    assert!(result.is_err());
}

/// Pictures in a row that must repeat the one before for the screen to count as settled.
const SETTLED_REPEATS: usize = 10;

/// Waits for a new picture after the first `from` pictures, then for the screen to settle, and
/// returns how many pictures there are then.
fn wait_settled(recording: &Recording, from: usize, what: &str) -> usize {
    recording.wait_for(what, WAIT, |recorded| {
        let after = recorded.frames.get(from..)?;
        let changed = after.iter().position(|frame| !frame.is_repeat)?;
        let tail = after.get(changed + 1..)?;
        (tail.len() >= SETTLED_REPEATS
            && tail[tail.len() - SETTLED_REPEATS..]
                .iter()
                .all(|frame| frame.is_repeat))
        .then_some(recorded.frames.len())
    })
}

/// The summed change score of the pictures from when a black mark of `width` x `height`
/// appears at (`left`, `top`) over the white page until the screen settles.
fn mark_score(recording: &Recording, left: i32, top: i32, width: i32, height: i32) -> f64 {
    let before = recording.lock().frames.len();
    let mark = TestWindow::open(WindowSpec {
        left,
        top,
        width,
        height,
        color: BLACK,
        is_topmost: true,
    });
    let settled = wait_settled(recording, before, "the screen to settle with the mark");
    let score = recording.lock().frames[before..settled]
        .iter()
        .map(|frame| f64::from(frame.change_score))
        .sum();
    mark.close();
    wait_settled(recording, settled, "the screen to settle without the mark");
    score
}

/// Attempts per mark. Other changes on the desktop can only add to a score, so the lowest of a
/// few attempts is the mark's own.
const MARK_ATTEMPTS: usize = 3;

fn lowest_mark_score(recording: &Recording, left: i32, top: i32, width: i32, height: i32) -> f64 {
    (0..MARK_ATTEMPTS)
        .map(|_| mark_score(recording, left, top, width, height))
        .fold(f64::INFINITY, f64::min)
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_typed_word_counts_as_a_change_and_a_caret_blink_does_not() {
    let _monitor = lock_monitor();
    let page = TestWindow::open(WindowSpec {
        left: 200,
        top: 150,
        width: 1200,
        height: 800,
        color: WHITE,
        is_topmost: true,
    });
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        false,
    );
    wait_settled(&recording, 0, "the screen to settle");
    let caret = lowest_mark_score(&recording, 617, 433, 2, 18);
    let word = lowest_mark_score(&recording, 617, 433, 60, 16);
    let line = lowest_mark_score(&recording, 400, 300, 400, 16);
    capture.stop().expect("capture stops");
    page.close();
    assert!(caret < UNCHANGED_SCORE, "a caret scored {caret}");
    assert!(word > UNCHANGED_SCORE, "a word scored {word}");
    assert!(line > word, "a line scored {line}, a word {word}");
}

/// Puts the mouse pointer back where it was when dropped.
struct PointerRestore(POINT);

impl PointerRestore {
    fn save() -> Self {
        let mut position = POINT::default();
        // SAFETY: the out pointer is a valid local.
        unsafe { GetCursorPos(&mut position) }.expect("the pointer position");
        Self(position)
    }
}

impl Drop for PointerRestore {
    fn drop(&mut self) {
        // SAFETY: SetCursorPos only moves the pointer.
        let _ = unsafe { SetCursorPos(self.0.x, self.0.y) };
    }
}

fn move_pointer(x: i32, y: i32) {
    // SAFETY: SetCursorPos only moves the pointer.
    unsafe { SetCursorPos(x, y) }.expect("the pointer moves");
}

/// Side of the square, in desktop pixels, whose top-left corner is the pointer's position and
/// that holds the drawn arrow.
const POINTER_AREA: u32 = 24;

/// The darkest luma in the scaled picture over the square of `POINTER_AREA` at (`x`, `y`) on
/// the primary monitor.
fn darkest(luma: &[u8], info: &CaptureInfo, (x, y): (i32, i32)) -> u8 {
    let (x, y) = (u32::try_from(x).unwrap(), u32::try_from(y).unwrap());
    let placed = fit_rect(info.source_size, info.read_size);
    let scale = |at: u32, source: u32, offset: u32, length: u32| {
        (offset + (u64::from(at) * u64::from(length) / u64::from(source)) as u32) as usize
    };
    let to_x = |at| scale(at, info.source_size.width, placed.left, placed.width);
    let to_y = |at| scale(at, info.source_size.height, placed.top, placed.height);
    let width = info.read_size.width as usize;
    (to_y(y)..=to_y(y + POINTER_AREA))
        .flat_map(|row| (to_x(x)..=to_x(x + POINTER_AREA)).map(move |column| row * width + column))
        .map(|at| luma[at])
        .min()
        .unwrap()
}

#[test]
#[ignore = "needs a desktop session, a GPU and a mouse pointer; moves the pointer briefly"]
fn the_pointer_is_drawn_in_duplicated_frames() {
    let _monitor = lock_monitor();
    let _restore = PointerRestore::save();
    let page = TestWindow::open(WindowSpec {
        left: 200,
        top: 150,
        width: 1200,
        height: 800,
        color: WHITE,
        is_topmost: true,
    });
    let (first, second) = ((1300, 850), (700, 500));
    move_pointer(first.0, first.1);
    let (capture, recording) = start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        true,
    );
    let info = *capture.info();
    let settled = wait_settled(&recording, 0, "the screen to settle");
    move_pointer(second.0, second.1);
    let moved = wait_settled(
        &recording,
        settled,
        "the screen to settle with the pointer moved",
    );
    capture.stop().expect("capture stops");
    page.close();
    let recorded = recording.lock();
    let luma = |index: usize| recorded.frames[index].luma.as_deref().unwrap();
    let (before, after) = (luma(settled - 1), luma(moved - 1));
    let spot = |luma, at| darkest(luma, &info, at);
    let (first_before, first_after) = (spot(before, first), spot(after, first));
    let (second_before, second_after) = (spot(before, second), spot(after, second));
    assert!(
        first_before + 40 < first_after && second_after + 40 < second_before,
        "darkest luma at the first spot {first_before} then {first_after}, \
         at the second spot {second_before} then {second_after}"
    );
}

/// The luma of the scaled picture at (`x`, `y`) on the primary monitor.
fn luma_at(luma: &[u8], info: &CaptureInfo, (x, y): (u32, u32)) -> u8 {
    let placed = fit_rect(info.source_size, info.read_size);
    let column = placed.left as u64
        + u64::from(x) * u64::from(placed.width) / u64::from(info.source_size.width);
    let row = placed.top as u64
        + u64::from(y) * u64::from(placed.height) / u64::from(info.source_size.height);
    luma[row as usize * info.read_size.width as usize + column as usize]
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn a_change_while_every_slot_is_held_shows_once_a_slot_is_free() {
    let _monitor = lock_monitor();
    let cover = TestWindow::open(WindowSpec {
        left: 200,
        top: 200,
        width: 400,
        height: 300,
        color: BLACK,
        is_topmost: true,
    });
    let holding = Arc::new(Holding::default());
    let (sink, recording) = RecordingSink::new(true);
    let sink = sink.holding(Arc::clone(&holding));
    // Duplication delivers a picture only when the desktop changed, so a change it delivered
    // and capture then dropped would not come again on a still desktop.
    let capture = Capture::start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Dxgi),
            ..CaptureOptions::default()
        },
        RecordingClock::start(),
        move |_, _| Ok(sink),
    )
    .expect("capture starts");
    let info = *capture.info();
    let centre = (400, 350);
    recording.wait_for("the black window", WAIT, |recorded| {
        let luma = recorded.frames.last()?.luma.as_ref()?;
        (luma_at(luma, &info, centre) < 40).then_some(())
    });
    holding.hold.store(true, Ordering::Release);
    let deadline = Instant::now() + WAIT;
    while holding.leases.lock().expect("the lease lock").len() < POOL_SLOTS {
        assert!(Instant::now() < deadline, "the sink never held every slot");
        std::thread::sleep(Duration::from_millis(10));
    }
    // Every slot is held, as by an encoder that fell behind, when the window changes.
    cover.set_color(WHITE);
    std::thread::sleep(Duration::from_millis(1_000));
    let held_at = recording.lock().frames.len();
    holding.hold.store(false, Ordering::Release);
    holding.leases.lock().expect("the lease lock").clear();
    // A still desktop gives duplication nothing new, so the change has to come from the
    // picture the source kept, within a few ticks.
    recording.wait_for(
        "the white window once slots came free",
        Duration::from_secs(1),
        |recorded| {
            recorded
                .frames
                .iter()
                .skip(held_at)
                .filter_map(|frame| frame.luma.as_ref())
                .any(|luma| luma_at(luma, &info, centre) > 200)
                .then_some(())
        },
    );
    capture.stop().expect("capture stops");
    cover.close();
}

#[test]
#[ignore = "needs a desktop session and a GPU"]
fn graphics_capture_shows_the_newest_change_once_held_slots_come_free() {
    let _monitor = lock_monitor();
    let cover = TestWindow::open(WindowSpec {
        left: 200,
        top: 200,
        width: 400,
        height: 300,
        color: BLACK,
        is_topmost: true,
    });
    let holding = Arc::new(Holding::default());
    let (sink, recording) = RecordingSink::new(true);
    let sink = sink.holding(Arc::clone(&holding));
    // Graphics Capture keeps two pictures in its pool. Three changes while capture takes
    // none out must still end on the newest, not on a picture the pool kept from before.
    let capture = Capture::start(
        CaptureTarget::Monitor(0),
        CaptureOptions {
            method: Some(SourceMethod::Wgc),
            ..CaptureOptions::default()
        },
        RecordingClock::start(),
        move |_, _| Ok(sink),
    )
    .expect("capture starts");
    let info = *capture.info();
    let centre = (400, 350);
    recording.wait_for("the black window", WAIT, |recorded| {
        let luma = recorded.frames.last()?.luma.as_ref()?;
        (luma_at(luma, &info, centre) < 40).then_some(())
    });
    holding.hold.store(true, Ordering::Release);
    let deadline = Instant::now() + WAIT;
    while holding.leases.lock().expect("the lease lock").len() < POOL_SLOTS {
        assert!(Instant::now() < deadline, "the sink never held every slot");
        std::thread::sleep(Duration::from_millis(10));
    }
    for color in [WHITE, BLACK, GREY] {
        cover.set_color(color);
        std::thread::sleep(Duration::from_millis(400));
    }
    let held_at = recording.lock().frames.len();
    holding.hold.store(false, Ordering::Release);
    holding.leases.lock().expect("the lease lock").clear();
    recording.wait_for(
        "the grey window once slots came free",
        Duration::from_secs(1),
        |recorded| {
            recorded
                .frames
                .iter()
                .skip(held_at)
                .filter_map(|frame| frame.luma.as_ref())
                .any(|luma| (90..170).contains(&luma_at(luma, &info, centre)))
                .then_some(())
        },
    );
    capture.stop().expect("capture stops");
    cover.close();
}
