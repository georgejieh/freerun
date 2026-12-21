//! Unit tests of the audio engine with fake streams.

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};

use super::*;
use crate::audio::{SILENCE_HOLDBACK_US, SampleFormat};

const MONO_48K: StreamFormat = StreamFormat {
    rate: 48_000,
    channels: 1,
    sample: SampleFormat::I16,
    channel_mask: 0,
};

/// A packet the fake stream delivers: its time, frames of one value, and its flags.
#[derive(Debug, Clone, Copy)]
struct FakePacket {
    t_us: u64,
    frames: u32,
    value: i16,
    is_discontinuity: bool,
}

/// What the test controls about the fake streams.
#[derive(Debug, Default)]
struct Script {
    packets: VecDeque<FakePacket>,
    is_lost: bool,
    failed_opens_left: u32,
    opens: u32,
}

struct FakeStream(Arc<Mutex<Script>>);

impl AudioStream for FakeStream {
    fn format(&self) -> StreamFormat {
        MONO_48K
    }

    fn read(&mut self, take: &mut dyn FnMut(&Packet<'_>)) -> Result<(), StreamFault> {
        let mut script = self.0.lock().unwrap();
        if script.is_lost {
            return Err(StreamFault);
        }
        while let Some(packet) = script.packets.pop_front() {
            let data: Vec<u8> =
                std::iter::repeat_n(packet.value.to_le_bytes(), packet.frames as usize)
                    .flatten()
                    .collect();
            take(&Packet {
                t_us: Some(packet.t_us),
                frames: packet.frames,
                data: Some(&data),
                is_discontinuity: packet.is_discontinuity,
            });
        }
        Ok(())
    }
}

#[derive(Debug, Error)]
#[error("the fake device is gone")]
struct FakeError;

struct FakeOpener(Arc<Mutex<Script>>);

impl StreamOpener for FakeOpener {
    type Stream = FakeStream;
    type Error = FakeError;

    fn open(&mut self, _audio_source: AudioSource) -> Result<FakeStream, FakeError> {
        let mut script = self.0.lock().unwrap();
        script.opens += 1;
        if script.failed_opens_left > 0 {
            script.failed_opens_left -= 1;
            return Err(FakeError);
        }
        script.is_lost = false;
        Ok(FakeStream(Arc::clone(&self.0)))
    }
}

fn engine(audio_sources: &[AudioSource]) -> (AudioEngine<FakeOpener>, Arc<Mutex<Script>>) {
    let script = Arc::new(Mutex::new(Script::default()));
    let engine = AudioEngine::start(FakeOpener(Arc::clone(&script)), audio_sources, 10, 0)
        .unwrap_or_else(|_| panic!("the fake sources open"));
    (engine, script)
}

fn kinds(events: &[AudioEvent]) -> Vec<AudioEventKind> {
    events.iter().map(|event| event.kind).collect()
}

#[test]
fn silence_advances_the_ring_while_the_source_sends_nothing() {
    let (mut engine, _script) = engine(&[AudioSource::System]);
    let mut events = Vec::new();
    engine.read(AudioSource::System, 2_000_000, &mut events);
    engine.tick(2_000_000, &mut events);
    let ring = engine.ring(AudioSource::System).unwrap().lock().unwrap();
    assert_eq!(ring.span(), Some((0, 2_000_000 - SILENCE_HOLDBACK_US)));
    assert!(ring.slice(0, 1_900_000).iter().all(|&sample| sample == 0));
    assert!(events.is_empty(), "{events:?}");
}

#[test]
fn device_loss_emits_an_event_and_reopens_the_stream() {
    let (mut engine, script) = engine(&[AudioSource::Mic]);
    script.lock().unwrap().is_lost = true;
    let mut events = Vec::new();
    engine.read(AudioSource::Mic, 500_000, &mut events);
    assert_eq!(
        kinds(&events),
        [
            AudioEventKind::Lost(AudioSource::Mic, LossReason::DeviceLost),
            AudioEventKind::Reopened(AudioSource::Mic),
        ]
    );
    assert!(events.iter().all(|event| event.t_us == 500_000));
    assert_eq!(script.lock().unwrap().opens, 2);
    assert!(engine.stream(AudioSource::Mic).is_some());
}

#[test]
fn a_stream_that_will_not_reopen_is_retried_while_silence_fills() {
    let (mut engine, script) = engine(&[AudioSource::System]);
    {
        let mut script = script.lock().unwrap();
        script.is_lost = true;
        script.failed_opens_left = 1;
    }
    let mut events = Vec::new();
    engine.read(AudioSource::System, 1_000_000, &mut events);
    assert_eq!(
        kinds(&events),
        [AudioEventKind::Lost(
            AudioSource::System,
            LossReason::DeviceLost
        )]
    );
    assert!(engine.stream(AudioSource::System).is_none());
    events.clear();
    engine.tick(1_500_000, &mut events);
    assert!(events.is_empty(), "too early to retry: {events:?}");
    engine.tick(2_000_000, &mut events);
    assert_eq!(
        kinds(&events),
        [AudioEventKind::Reopened(AudioSource::System)]
    );
    let span = engine
        .ring(AudioSource::System)
        .unwrap()
        .lock()
        .unwrap()
        .span();
    assert_eq!(span, Some((0, 2_000_000 - SILENCE_HOLDBACK_US)));
}

#[test]
fn a_default_device_change_reopens_with_its_reason() {
    let (mut engine, _script) = engine(&[AudioSource::System, AudioSource::Mic]);
    let mut events = Vec::new();
    engine.lose(
        AudioSource::System,
        LossReason::DeviceChanged,
        7,
        &mut events,
    );
    assert_eq!(
        kinds(&events),
        [
            AudioEventKind::Lost(AudioSource::System, LossReason::DeviceChanged),
            AudioEventKind::Reopened(AudioSource::System),
        ]
    );
}

#[test]
fn a_gap_flag_after_the_first_packet_is_an_event() {
    let (mut engine, script) = engine(&[AudioSource::App]);
    script.lock().unwrap().packets.extend([
        FakePacket {
            t_us: 0,
            frames: 480,
            value: 0,
            is_discontinuity: true,
        },
        FakePacket {
            t_us: 30_000,
            frames: 480,
            value: 0,
            is_discontinuity: true,
        },
    ]);
    let mut events = Vec::new();
    engine.read(AudioSource::App, 40_000, &mut events);
    assert_eq!(
        events,
        [AudioEvent {
            t_us: 30_000,
            kind: AudioEventKind::Discontinuity(AudioSource::App),
        }]
    );
}

#[test]
fn an_ended_source_stops_and_never_reopens() {
    let (mut engine, script) = engine(&[AudioSource::App, AudioSource::Mic]);
    let mut events = Vec::new();
    engine.end(AudioSource::App, 300_000, &mut events);
    engine.lose(AudioSource::App, LossReason::Resumed, 400_000, &mut events);
    engine.tick(5_000_000, &mut events);
    assert_eq!(kinds(&events), [AudioEventKind::Ended(AudioSource::App)]);
    assert!(engine.has_ended(AudioSource::App));
    assert_eq!(script.lock().unwrap().opens, 2);
    assert_eq!(
        engine
            .ring(AudioSource::App)
            .unwrap()
            .lock()
            .unwrap()
            .span(),
        None
    );
    let mic = engine
        .ring(AudioSource::Mic)
        .unwrap()
        .lock()
        .unwrap()
        .span();
    assert_eq!(mic, Some((0, 5_000_000 - SILENCE_HOLDBACK_US)));
}

#[test]
fn a_source_that_does_not_open_fails_the_start() {
    let script = Arc::new(Mutex::new(Script {
        failed_opens_left: 1,
        ..Script::default()
    }));
    let started = AudioEngine::start(FakeOpener(script), &[AudioSource::App], 10, 0);
    match started {
        Err(StartError::Open { audio_source, .. }) => assert_eq!(audio_source, AudioSource::App),
        _ => panic!("the start should fail"),
    }
}

#[test]
fn a_sound_in_the_packets_becomes_an_onset_event() {
    let (mut engine, script) = engine(&[AudioSource::System]);
    {
        let mut script = script.lock().unwrap();
        for index in 0..150u64 {
            let value = if index >= 100 { 8_000 } else { 0 };
            script.packets.push_back(FakePacket {
                t_us: index * 10_000,
                frames: 480,
                value,
                is_discontinuity: false,
            });
        }
    }
    let mut events = Vec::new();
    engine.read(AudioSource::System, 1_500_000, &mut events);
    engine.tick(1_500_000, &mut events);
    assert_eq!(
        events,
        [AudioEvent {
            t_us: 1_000_000,
            kind: AudioEventKind::Onset,
        }]
    );
}
