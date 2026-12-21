//! A recording's audio sources from start to stop: their streams, rings and events, and the
//! reopening of a stream that was lost.

use std::sync::{Arc, Mutex};

use thiserror::Error;

use super::format::StreamFormat;
use super::mix::OnsetMix;
use super::track::Track;
use super::{AudioEvent, AudioEventKind, AudioSource, LossReason};
use crate::hot::{PcmError, PcmRing};

/// Time between attempts to open a lost stream again, in microseconds.
const REOPEN_INTERVAL_US: u64 = 1_000_000;

/// One packet of a capture stream.
#[derive(Debug, Clone, Copy)]
pub struct Packet<'a> {
    /// The time of its first frame on the recording clock, or `None` when the device marked
    /// the time as wrong.
    pub t_us: Option<u64>,
    /// Frames in the packet.
    pub frames: u32,
    /// The frames in the stream's format, or `None` when the device marked them silent.
    pub data: Option<&'a [u8]>,
    /// Whether the device reported a gap before this packet.
    pub is_discontinuity: bool,
}

/// A stream that stopped working and has to be opened again.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Error)]
#[error("the audio stream was lost")]
pub struct StreamFault;

/// An open capture stream of one audio source.
pub trait AudioStream {
    /// The format of its packets.
    fn format(&self) -> StreamFormat;
    /// Hands every packet available now to `take`, in order.
    fn read(&mut self, take: &mut dyn FnMut(&Packet<'_>)) -> Result<(), StreamFault>;
}

/// Opens capture streams. The same source always opens the same kind of stream: a source is
/// never served by another in its place.
pub trait StreamOpener {
    /// The streams it opens.
    type Stream: AudioStream;
    /// Why a stream could not be opened.
    type Error: std::error::Error;
    /// Opens a stream of `audio_source`.
    fn open(&mut self, audio_source: AudioSource) -> Result<Self::Stream, Self::Error>;
}

/// Why the audio of a recording could not start.
#[derive(Debug, Error)]
pub enum StartError<E: std::error::Error> {
    /// A ring could not be made.
    #[error("audio ring: {0}")]
    Ring(#[from] PcmError),
    /// A source could not be opened.
    #[error("{audio_source} audio could not start: {error}")]
    Open {
        /// The source.
        audio_source: AudioSource,
        /// Why.
        error: E,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum State {
    Live,
    Lost { retry_us: u64 },
    Ended,
}

struct Slot<S> {
    audio_source: AudioSource,
    track: Track,
    stream: Option<S>,
    state: State,
    /// Whether the next packet is the first of a newly opened stream, whose gap flag only
    /// marks the start.
    is_first_packet: bool,
}

/// The audio sources of one recording, each with its stream, track and ring.
pub struct AudioEngine<O: StreamOpener> {
    opener: O,
    slots: Vec<Slot<O::Stream>>,
    mix: OnsetMix,
}

impl<O: StreamOpener> AudioEngine<O> {
    /// Opens each of `audio_sources` with rings of `ring_seconds` that start at `now_us`. Any
    /// source that does not open fails the start.
    pub fn start(
        mut opener: O,
        audio_sources: &[AudioSource],
        ring_seconds: u32,
        now_us: u64,
    ) -> Result<Self, StartError<O::Error>> {
        let mut slots: Vec<Slot<O::Stream>> = Vec::new();
        for &audio_source in audio_sources {
            if slots.iter().any(|slot| slot.audio_source == audio_source) {
                continue;
            }
            let stream = opener
                .open(audio_source)
                .map_err(|error| StartError::Open {
                    audio_source,
                    error,
                })?;
            let mut track = Track::new(ring_seconds, now_us)?;
            track.set_format(stream.format());
            slots.push(Slot {
                audio_source,
                track,
                stream: Some(stream),
                state: State::Live,
                is_first_packet: true,
            });
        }
        Ok(Self {
            opener,
            slots,
            mix: OnsetMix::new(now_us),
        })
    }

    /// The sources, in the order they were opened.
    pub fn audio_sources(&self) -> Vec<AudioSource> {
        self.slots.iter().map(|slot| slot.audio_source).collect()
    }

    /// The ring of `audio_source`, if the recording takes it.
    pub fn ring(&self, audio_source: AudioSource) -> Option<&Arc<Mutex<PcmRing>>> {
        self.slot(audio_source).map(|slot| slot.track.ring())
    }

    /// The open stream of `audio_source`, if it has one now.
    pub fn stream(&self, audio_source: AudioSource) -> Option<&O::Stream> {
        self.slot(audio_source)?.stream.as_ref()
    }

    /// The opener, for the platform's own checks.
    pub fn opener(&self) -> &O {
        &self.opener
    }

    /// Whether `audio_source` ended for good.
    pub fn has_ended(&self, audio_source: AudioSource) -> bool {
        self.slot(audio_source)
            .is_some_and(|slot| slot.state == State::Ended)
    }

    /// Reads every packet `audio_source` has ready. A stream that fails is lost and opened
    /// again.
    pub fn read(&mut self, audio_source: AudioSource, now_us: u64, events: &mut Vec<AudioEvent>) {
        let Some(slot) = self.slot_mut(audio_source) else {
            return;
        };
        let Some(stream) = slot.stream.as_mut() else {
            return;
        };
        let track = &mut slot.track;
        let is_first_packet = &mut slot.is_first_packet;
        let mut gap_us: Option<u64> = None;
        let result = stream.read(&mut |packet| {
            if packet.is_discontinuity && !*is_first_packet && gap_us.is_none() {
                gap_us = Some(packet.t_us.unwrap_or(now_us));
            }
            *is_first_packet = false;
            track.take(packet, now_us);
        });
        if let Some(t_us) = gap_us {
            events.push(AudioEvent {
                t_us,
                kind: AudioEventKind::Discontinuity(audio_source),
            });
        }
        if result.is_err() {
            self.lose(audio_source, LossReason::DeviceLost, now_us, events);
        }
    }

    /// Closes the stream of a live `audio_source` for `reason` and opens it again at once, or
    /// later when that fails; a source already lost is retried at once. Its ring holds silence
    /// in between.
    pub fn lose(
        &mut self,
        audio_source: AudioSource,
        reason: LossReason,
        now_us: u64,
        events: &mut Vec<AudioEvent>,
    ) {
        let Some(index) = self.index(audio_source) else {
            return;
        };
        match self.slots[index].state {
            State::Ended => return,
            State::Lost { .. } => {}
            State::Live => {
                let slot = &mut self.slots[index];
                slot.stream = None;
                slot.state = State::Lost { retry_us: now_us };
                events.push(AudioEvent {
                    t_us: now_us,
                    kind: AudioEventKind::Lost(audio_source, reason),
                });
            }
        }
        self.reopen(index, now_us, events);
    }

    /// Ends `audio_source` for good, as when its target process exited.
    pub fn end(&mut self, audio_source: AudioSource, now_us: u64, events: &mut Vec<AudioEvent>) {
        let Some(slot) = self.slot_mut(audio_source) else {
            return;
        };
        if slot.state == State::Ended {
            return;
        }
        slot.stream = None;
        slot.state = State::Ended;
        events.push(AudioEvent {
            t_us: now_us,
            kind: AudioEventKind::Ended(audio_source),
        });
    }

    /// Retries lost streams that are due, fills silence where no packets came, and finds the
    /// onsets in what every live source now holds.
    pub fn tick(&mut self, now_us: u64, events: &mut Vec<AudioEvent>) {
        for index in 0..self.slots.len() {
            if let State::Lost { retry_us } = self.slots[index].state
                && retry_us <= now_us
            {
                self.reopen(index, now_us, events);
            }
        }
        for slot in &mut self.slots {
            if slot.state != State::Ended {
                slot.track.fill_silence(now_us);
            }
        }
        let rings: Vec<(&Mutex<PcmRing>, bool)> = self
            .slots
            .iter()
            .map(|slot| (slot.track.ring().as_ref(), slot.state != State::Ended))
            .collect();
        self.mix.run(&rings, events);
    }

    fn reopen(&mut self, index: usize, now_us: u64, events: &mut Vec<AudioEvent>) {
        let slot = &mut self.slots[index];
        match self.opener.open(slot.audio_source) {
            Ok(stream) => {
                slot.track.set_format(stream.format());
                slot.stream = Some(stream);
                slot.state = State::Live;
                slot.is_first_packet = true;
                events.push(AudioEvent {
                    t_us: now_us,
                    kind: AudioEventKind::Reopened(slot.audio_source),
                });
            }
            Err(_) => {
                slot.state = State::Lost {
                    retry_us: now_us + REOPEN_INTERVAL_US,
                };
            }
        }
    }

    fn index(&self, audio_source: AudioSource) -> Option<usize> {
        self.slots
            .iter()
            .position(|slot| slot.audio_source == audio_source)
    }

    fn slot(&self, audio_source: AudioSource) -> Option<&Slot<O::Stream>> {
        self.slots
            .iter()
            .find(|slot| slot.audio_source == audio_source)
    }

    fn slot_mut(&mut self, audio_source: AudioSource) -> Option<&mut Slot<O::Stream>> {
        self.slots
            .iter_mut()
            .find(|slot| slot.audio_source == audio_source)
    }
}

#[cfg(test)]
mod tests;
