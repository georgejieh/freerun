//! The capture thread: it opens the target, takes a picture at each tick, and opens the source
//! again when it is lost.

use std::sync::Arc;
use std::sync::mpsc::SyncSender;
use std::time::{Duration, Instant};

use super::blackout::{Blackout, RESCAN_INTERVAL};
use super::pool::{SlotLease, SlotPool};
use super::probe;
use super::scaler::Scaler;
use super::target::{Reopen, Target};
use super::{
    CaptureCounters, CaptureError, CaptureInfo, CaptureOptions, CaptureTarget, FrameSink,
    FrameSource, ScaledFrame, SourceError, SourceFrame,
};
use crate::capture::{
    CaptureEvent, CaptureEventKind, CaptureTracker, EndReason, Observation, SourceMethod, Verdict,
};
use crate::change::{THUMB_PIXELS, Thumbnail, change_score};
use crate::clock::RecordingClock;
use crate::platform::windows::com::ComApartment;
use crate::platform::windows::gpu::Gpu;
use crate::platform::windows::timer::{StopSignal, TickTimer, Wake, qpc_now_hns};
use crate::scale::{Size, read_size};

/// Time between attempts to open a lost source again.
const REOPEN_INTERVAL: Duration = Duration::from_millis(250);
/// Time a lost source may fail to open again, outside the secure desktop, before capture ends.
const REOPEN_LIMIT: Duration = Duration::from_secs(10);
/// Time between counts of the excluded windows on a monitor.
const EXCLUDED_CHECK_INTERVAL: Duration = Duration::from_secs(1);
/// Highest capture rate accepted, in pictures per second.
const MAX_FPS: u32 = 240;

/// The started message the thread sends once: what it opened, or why it could not start.
pub(super) type Started = SyncSender<Result<CaptureInfo, CaptureError>>;

/// Runs one capture on the calling thread until `stop` is set or the target ends, and returns
/// the sink, or `None` when capture could not start (the error went to `started`).
pub(super) fn capture_thread<S, F>(
    target: CaptureTarget,
    options: CaptureOptions,
    clock: RecordingClock,
    make_sink: F,
    stop: &StopSignal,
    counters: Arc<CaptureCounters>,
    started: &Started,
) -> Option<S>
where
    S: FrameSink,
    F: FnOnce(&Gpu, &CaptureInfo) -> Result<S, CaptureError>,
{
    let opened = ComApartment::multithreaded()
        .map_err(CaptureError::from)
        .and_then(|apartment| {
            let running = Running::open(target, options, clock, counters)?;
            let sink = make_sink(&running.gpu, &running.info)?;
            Ok((apartment, running, sink))
        });
    match opened {
        Ok((_apartment, running, sink)) => {
            let _ = started.send(Ok(running.info));
            Some(running.run(sink, stop))
        }
        Err(error) => {
            let _ = started.send(Err(error));
            None
        }
    }
}

struct Running {
    target: Target,
    method: Option<SourceMethod>,
    clock: RecordingClock,
    counters: Arc<CaptureCounters>,
    gpu: Gpu,
    info: CaptureInfo,
    timer: TickTimer,
    source: Option<Box<dyn FrameSource>>,
    scaler: Scaler,
    pool: SlotPool,
    tracker: CaptureTracker,
    events: Vec<CaptureEvent>,
    /// The newest thumbnail and the one before it.
    thumbnail: Thumbnail,
    previous: Thumbnail,
    last_slot: Option<usize>,
    last_t_us: Option<u64>,
    /// No picture is stamped before this time: when the source was last opened.
    floor_t_us: u64,
    is_paused: bool,
    content_size: Option<Size>,
    is_restart: bool,
    lost_since: Option<Instant>,
    next_reopen: Instant,
    next_excluded_check: Instant,
    /// When the monitor's place on the desktop is read again for the blackout.
    next_geometry_check: Instant,
    /// The windows of excluded apps, on a monitor target with apps to exclude.
    blackout: Option<Blackout>,
}

impl Running {
    fn open(
        target: CaptureTarget,
        options: CaptureOptions,
        clock: RecordingClock,
        counters: Arc<CaptureCounters>,
    ) -> Result<Self, CaptureError> {
        if options.fps == 0 || options.fps > MAX_FPS {
            return Err(CaptureError::InvalidFps(options.fps));
        }
        let (target, gpu, source, method) = Target::open(target, options.method)?;
        let blackout = match &target {
            Target::Monitor { rect, .. } => Blackout::new(options.excluded_apps, *rect),
            Target::Window(_) => None,
        };
        let source_size = source.size();
        let read_size = read_size(source_size, options.long_edge)?;
        let now = Instant::now();
        Ok(Self {
            target,
            method: options.method,
            clock,
            counters,
            info: CaptureInfo {
                method,
                source_size,
                read_size,
                fps: options.fps,
            },
            timer: TickTimer::new()?,
            source: Some(source),
            scaler: Scaler::new(&gpu, read_size)?,
            pool: SlotPool::new(&gpu, read_size)?,
            gpu,
            tracker: CaptureTracker::new(),
            events: Vec::new(),
            thumbnail: [0; THUMB_PIXELS],
            previous: [0; THUMB_PIXELS],
            last_slot: None,
            last_t_us: None,
            floor_t_us: 0,
            is_paused: false,
            content_size: None,
            is_restart: true,
            lost_since: None,
            next_reopen: now,
            next_excluded_check: now,
            next_geometry_check: now + RESCAN_INTERVAL,
            blackout,
        })
    }

    /// Takes a picture at every tick until `stop` is set or capture ends. A timer that fails
    /// ends capture, with the reason `capture_failed`.
    fn run<S: FrameSink>(mut self, mut sink: S, stop: &StopSignal) -> S {
        let period = Duration::from_secs(1) / self.info.fps;
        let mut next_tick = Instant::now();
        loop {
            let waited = self.timer.wait_until(next_tick, stop);
            if !goes_on_after_wait(waited, &self.clock, &mut sink) {
                break;
            }
            next_tick += period;
            let now = Instant::now();
            if next_tick <= now {
                // A late tick starts the schedule again instead of catching up in a burst.
                next_tick = now + period;
            }
            if sink.is_closed() || !self.tick(&mut sink) {
                break;
            }
        }
        sink
    }

    /// One tick: observe, report, then take a picture unless paused. Returns false at the end.
    fn tick<S: FrameSink>(&mut self, sink: &mut S) -> bool {
        let t_us = self.clock.now_us();
        let observation = self.observe();
        let verdict = self.tracker.observe(t_us, &observation, &mut self.events);
        for event in self.events.drain(..) {
            sink.event(event);
        }
        match verdict {
            Verdict::End => return false,
            Verdict::Pause => {
                if let Some(source) = self.source.as_mut() {
                    source.discard();
                }
                self.last_slot = None;
                self.is_restart = true;
                self.is_paused = true;
                return true;
            }
            Verdict::Capture => {}
        }
        if std::mem::take(&mut self.is_paused) {
            // A picture delivered while paused can still be waiting, and may show what the
            // pause hid, so capture resumes on a newly opened source, whose first picture is
            // the target as it is now.
            self.source = None;
            match self.reopen() {
                Reopen::Opened(source) => self.opened(source),
                Reopen::Gone | Reopen::Failed => self.lose(),
            }
        }
        let Some(source) = self.source.as_mut() else {
            return true;
        };
        // The slot is taken before the source is asked, so a new picture is never taken and
        // then dropped for want of one: while every slot is held, the source keeps its newest
        // picture for a later tick, and no older picture is repeated in its place.
        let Some((slot, lease)) = self.pool.lease() else {
            CaptureCounters::add(&self.counters.dropped);
            return true;
        };
        match source.acquire() {
            Ok(Some(frame)) => {
                if self.take(frame, slot, lease, sink).is_err() {
                    self.lose();
                }
            }
            Ok(None) => self.repeat(t_us, slot, lease, sink),
            Err(SourceError::Lost(_)) => self.lose(),
        }
        true
    }

    fn observe(&mut self) -> Observation {
        let now = Instant::now();
        let is_secure_desktop = probe::is_secure_desktop();
        let mut observation = Observation {
            is_secure_desktop,
            content_size: self.content_size,
            ..Observation::default()
        };
        if self
            .source
            .as_ref()
            .is_some_and(|source| source.is_closed())
        {
            // A closed window is gone; a closed monitor may have changed or been disconnected,
            // which opening it again tells apart.
            self.lose();
        }
        match &mut self.target {
            Target::Window(window) => {
                observation.is_target_gone = window.is_gone();
                observation.is_minimised = window.is_minimised();
                observation.is_excluded = window.is_excluded();
            }
            Target::Monitor {
                device_name, rect, ..
            } => {
                if let Some(blackout) = self.blackout.as_mut()
                    && now >= self.next_geometry_check
                {
                    // A display change can move the monitor or change its resolution without
                    // closing the source, so the blackout follows the monitor's place.
                    self.next_geometry_check = now + RESCAN_INTERVAL;
                    let found = probe::monitor_rect(device_name);
                    if let Some(found) = found {
                        *rect = found;
                    }
                    blackout.set_monitor(found);
                }
                if now >= self.next_excluded_check {
                    self.next_excluded_check = now + EXCLUDED_CHECK_INTERVAL;
                    observation.excluded_windows = Some(probe::excluded_windows(*rect));
                }
            }
        }
        if let Some(count) = self.blackout.as_ref().map(Blackout::window_count) {
            observation.blacked_out_windows = Some(count);
            let windows = &self.counters.blacked_out_windows;
            windows.store(u64::from(count), std::sync::atomic::Ordering::Relaxed);
        }
        if self.source.is_none() && !observation.is_target_gone {
            if is_secure_desktop {
                // The source cannot open while the secure desktop shows; that time does not
                // count towards giving up.
                self.lost_since = Some(now);
            }
            if now >= self.next_reopen {
                self.next_reopen = now + REOPEN_INTERVAL;
                match self.reopen() {
                    Reopen::Opened(source) => self.opened(source),
                    Reopen::Gone => observation.is_target_gone = true,
                    Reopen::Failed => {
                        observation.has_source_failed = self
                            .lost_since
                            .is_some_and(|since| now.duration_since(since) >= REOPEN_LIMIT);
                    }
                }
            }
        }
        observation.is_source_lost = self.source.is_none();
        observation
    }

    fn opened(&mut self, source: Box<dyn FrameSource>) {
        self.source = Some(source);
        self.lost_since = None;
        self.floor_t_us = self.clock.now_us();
        if let (Target::Monitor { rect, .. }, Some(blackout)) = (&self.target, &mut self.blackout) {
            // Opening the monitor again read its place, which a display change can move.
            blackout.set_monitor(Some(*rect));
        }
    }

    fn lose(&mut self) {
        self.source = None;
        self.last_slot = None;
        self.is_restart = true;
        self.lost_since.get_or_insert_with(Instant::now);
    }

    fn reopen(&mut self) -> Reopen {
        self.target.reopen(&self.gpu, self.method)
    }

    /// Scales a new picture into `slot` and hands it to the sink.
    fn take<S: FrameSink>(
        &mut self,
        frame: SourceFrame,
        slot: usize,
        lease: SlotLease,
        sink: &mut S,
    ) -> Result<(), CaptureError> {
        let taken_hns = qpc_now_hns();
        let now_us = self.clock.now_us();
        let blackout = self
            .blackout
            .as_mut()
            .map_or(&[][..], |out| out.rects(frame.content));
        self.scaler.scale(
            &self.gpu,
            &frame.texture,
            frame.content,
            self.pool.textures(),
            slot,
            blackout,
        )?;
        if !blackout.is_empty() {
            CaptureCounters::add(&self.counters.blacked_out);
        }
        std::mem::swap(&mut self.previous, &mut self.thumbnail);
        self.scaler.read_thumbnail(&self.gpu, &mut self.thumbnail)?;
        let age_us = u64::try_from((taken_hns - frame.present_hns).max(0) / 10).unwrap_or(0);
        let source_size = frame.content;
        // The GPU has finished with the picture once the thumbnail is read.
        drop(frame);
        let is_restart = std::mem::take(&mut self.is_restart);
        let change_score = if is_restart {
            1.0
        } else {
            change_score(&self.previous, &self.thumbnail)
        };
        let t_us = self.next_t_us(now_us.saturating_sub(age_us).max(self.floor_t_us));
        self.content_size = Some(source_size);
        self.last_slot = Some(slot);
        let texture = self
            .pool
            .textures()
            .get(slot)
            .ok_or(CaptureError::NoSlot(slot))?;
        CaptureCounters::add(&self.counters.captured);
        sink.frame(
            &self.gpu,
            ScaledFrame {
                t_us,
                taken_hns,
                texture,
                lease,
                size: self.info.read_size,
                source_size,
                change_score,
                is_repeat: false,
                is_restart,
                thumbnail: &self.thumbnail,
            },
        );
        Ok(())
    }

    /// Hands the last picture over again, in `slot`, at the tick's time.
    fn repeat<S: FrameSink>(&mut self, tick_us: u64, slot: usize, lease: SlotLease, sink: &mut S) {
        let Some(last) = self.last_slot else {
            return;
        };
        {
            let textures = self.pool.textures();
            let (Some(texture), Some(last_texture)) = (textures.get(slot), textures.get(last))
            else {
                return;
            };
            // SAFETY: both textures are live NV12 textures of the same size; neither is mapped.
            unsafe { self.gpu.context().CopyResource(texture, last_texture) };
        }
        let content = self.content_size.unwrap_or(self.info.source_size);
        // Windows to black out may have moved or opened since the picture was taken.
        let blackout = self
            .blackout
            .as_mut()
            .map_or(&[][..], |out| out.rects(content));
        if !blackout.is_empty() {
            if self.scaler.clear_slot(slot, content, blackout).is_err() {
                return;
            }
            CaptureCounters::add(&self.counters.blacked_out);
        }
        let t_us = self.next_t_us(tick_us);
        self.last_slot = Some(slot);
        CaptureCounters::add(&self.counters.repeated);
        let Some(texture) = self.pool.textures().get(slot) else {
            return;
        };
        sink.frame(
            &self.gpu,
            ScaledFrame {
                t_us,
                taken_hns: qpc_now_hns(),
                texture,
                lease,
                size: self.info.read_size,
                source_size: content,
                change_score: 0.0,
                is_repeat: true,
                is_restart: false,
                thumbnail: &self.thumbnail,
            },
        );
    }

    /// The capture time for a picture taken at `t_us`, kept after the picture before.
    fn next_t_us(&mut self, t_us: u64) -> u64 {
        let t_us = match self.last_t_us {
            Some(last_t_us) => t_us.max(last_t_us + 1),
            None => t_us,
        };
        self.last_t_us = Some(t_us);
        t_us
    }
}

/// Whether capture goes on after its wait for a tick: not when the stop signal was set, and
/// not when the timer failed, which ends capture with `capture_ended` and the reason
/// `capture_failed`, told to `sink` at the time on `clock`.
fn goes_on_after_wait<S: FrameSink>(
    waited: std::io::Result<Wake>,
    clock: &RecordingClock,
    sink: &mut S,
) -> bool {
    match waited {
        Ok(Wake::Tick) => true,
        Ok(Wake::Stop) => false,
        Err(_) => {
            sink.event(CaptureEvent {
                t_us: clock.now_us(),
                kind: CaptureEventKind::Ended(EndReason::CaptureFailed),
            });
            false
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A sink that keeps the events it is told.
    #[derive(Default)]
    struct Events(Vec<CaptureEvent>);

    impl FrameSink for Events {
        fn frame(&mut self, _gpu: &Gpu, _frame: ScaledFrame<'_>) {}

        fn event(&mut self, event: CaptureEvent) {
            self.0.push(event);
        }
    }

    #[test]
    fn a_tick_goes_on_and_a_stop_ends_capture_without_an_event() {
        let clock = RecordingClock::start();
        let mut sink = Events::default();
        assert!(goes_on_after_wait(Ok(Wake::Tick), &clock, &mut sink));
        assert!(!goes_on_after_wait(Ok(Wake::Stop), &clock, &mut sink));
        assert!(sink.0.is_empty());
    }

    #[test]
    fn a_failed_timer_ends_capture_as_capture_failed() {
        let clock = RecordingClock::start();
        let mut sink = Events::default();
        let failed = Err(std::io::Error::other("the timer failed"));
        assert!(!goes_on_after_wait(failed, &clock, &mut sink));
        let kinds: Vec<CaptureEventKind> = sink.0.iter().map(|event| event.kind).collect();
        assert_eq!(kinds, [CaptureEventKind::Ended(EndReason::CaptureFailed)]);
        assert!(sink.0[0].t_us <= clock.now_us());
    }
}
