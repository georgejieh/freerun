//! Waiting for capture ticks and stops, and reading the performance counter the capture APIs
//! stamp pictures with.

use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::time::Instant;

use windows::Win32::Foundation::{HANDLE, WAIT_OBJECT_0};
use windows::Win32::System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency};
use windows::Win32::System::Threading::{
    CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, CreateEventW, CreateWaitableTimerExW, INFINITE,
    SetEvent, SetWaitableTimer, TIMER_ALL_ACCESS, WaitForMultipleObjects, WaitForSingleObject,
};
use windows::core::PCWSTR;

/// 100 ns units per second, the unit of capture timestamps and Media Foundation sample times.
pub const HNS_PER_SECOND: i64 = 10_000_000;

fn raw(handle: &OwnedHandle) -> HANDLE {
    HANDLE(handle.as_raw_handle())
}

fn owned(handle: HANDLE) -> OwnedHandle {
    // SAFETY: the handle was just created and nothing else owns it.
    unsafe { OwnedHandle::from_raw_handle(handle.0) }
}

/// A one-way signal that tells a capture or encoder thread to stop. Setting it twice is fine.
#[derive(Debug)]
pub struct StopSignal {
    event: OwnedHandle,
}

impl StopSignal {
    /// A signal that has not been set.
    pub fn new() -> io::Result<Self> {
        // SAFETY: CreateEventW returns a new manual-reset event handle or an error.
        let event = unsafe { CreateEventW(None, true, false, PCWSTR::null()) }?;
        Ok(Self {
            event: owned(event),
        })
    }

    /// Sets the signal.
    pub fn stop(&self) {
        // SAFETY: the event handle is live for as long as `self`.
        unsafe {
            let _ = SetEvent(raw(&self.event));
        }
    }

    /// The event the signal sets, for a wait on it with other handles.
    pub fn handle(&self) -> HANDLE {
        raw(&self.event)
    }

    /// Whether the signal is set.
    pub fn is_stopped(&self) -> bool {
        // SAFETY: a zero timeout only tests the event's state.
        unsafe { WaitForSingleObject(raw(&self.event), 0) == WAIT_OBJECT_0 }
    }
}

/// Why `TickTimer::wait_until` returned.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Wake {
    /// The deadline passed.
    Tick,
    /// The stop signal was set.
    Stop,
}

/// A waitable timer, high-resolution where Windows offers one, so a 30 fps tick lands within
/// about a millisecond instead of the 15.6 ms default timer step.
#[derive(Debug)]
pub struct TickTimer {
    timer: OwnedHandle,
}

impl TickTimer {
    /// A new timer.
    pub fn new() -> io::Result<Self> {
        // SAFETY: both calls return a new timer handle or an error.
        let timer = unsafe {
            CreateWaitableTimerExW(
                None,
                PCWSTR::null(),
                CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
                TIMER_ALL_ACCESS.0,
            )
            .or_else(|_| CreateWaitableTimerExW(None, PCWSTR::null(), 0, TIMER_ALL_ACCESS.0))
        }?;
        Ok(Self {
            timer: owned(timer),
        })
    }

    /// Waits until `deadline` or until `stop` is set, whichever comes first.
    pub fn wait_until(&self, deadline: Instant, stop: &StopSignal) -> io::Result<Wake> {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Ok(if stop.is_stopped() {
                Wake::Stop
            } else {
                Wake::Tick
            });
        }
        // A negative due time is relative, in 100 ns units.
        let due = -i64::try_from(remaining.as_nanos() / 100).unwrap_or(i64::MAX);
        // SAFETY: the timer handle is live; `due` outlives the call; no completion routine.
        unsafe { SetWaitableTimer(raw(&self.timer), &due, 0, None, None, false) }?;
        let handles = [raw(&stop.event), raw(&self.timer)];
        // SAFETY: both handles are live for the whole wait.
        let woke = unsafe { WaitForMultipleObjects(&handles, false, INFINITE) };
        if woke == WAIT_OBJECT_0 {
            Ok(Wake::Stop)
        } else if woke.0 == WAIT_OBJECT_0.0 + 1 {
            Ok(Wake::Tick)
        } else {
            Err(io::Error::last_os_error())
        }
    }
}

/// The performance counter now, in 100 ns units.
pub fn qpc_now_hns() -> i64 {
    let mut ticks = 0;
    // SAFETY: the out pointer is a valid local; the call cannot fail on Windows XP and later.
    let _ = unsafe { QueryPerformanceCounter(&mut ticks) };
    qpc_ticks_to_hns(ticks)
}

/// Performance counter ticks in 100 ns units.
pub fn qpc_ticks_to_hns(ticks: i64) -> i64 {
    let mut frequency = 0;
    // SAFETY: the out pointer is a valid local; the call cannot fail on Windows XP and later.
    let _ = unsafe { QueryPerformanceFrequency(&mut frequency) };
    if frequency <= 0 {
        return 0;
    }
    let hns = i128::from(ticks) * i128::from(HNS_PER_SECOND) / i128::from(frequency);
    i64::try_from(hns).unwrap_or(i64::MAX)
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    #[test]
    fn the_timer_wakes_at_the_deadline() {
        let timer = TickTimer::new().unwrap();
        let stop = StopSignal::new().unwrap();
        let started = Instant::now();
        let deadline = started + Duration::from_millis(20);
        assert_eq!(timer.wait_until(deadline, &stop).unwrap(), Wake::Tick);
        assert!(Instant::now() >= deadline);
    }

    #[test]
    fn a_set_stop_signal_wakes_the_timer_at_once() {
        let timer = TickTimer::new().unwrap();
        let stop = StopSignal::new().unwrap();
        stop.stop();
        let started = Instant::now();
        let woke = timer
            .wait_until(started + Duration::from_secs(10), &stop)
            .unwrap();
        assert_eq!(woke, Wake::Stop);
        assert!(started.elapsed() < Duration::from_secs(5));
        assert!(stop.is_stopped());
    }

    #[test]
    fn the_counter_runs_with_the_monotonic_clock_in_100_ns_units() {
        let first = qpc_now_hns();
        let started = Instant::now();
        while started.elapsed() < Duration::from_millis(15) {
            std::hint::spin_loop();
        }
        let elapsed_hns = qpc_now_hns() - first;
        let instant_hns = i64::try_from(started.elapsed().as_nanos() / 100).unwrap();
        // Both read the same counter, so they agree to within the time between the reads.
        assert!(
            (elapsed_hns - instant_hns).abs() < 10_000,
            "{elapsed_hns} {instant_hns}"
        );
    }
}
