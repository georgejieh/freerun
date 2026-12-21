//! A recording's decode workers: threads that each own one H.264 decoder and one JPEG encoder
//! and turn the plans of a read into base64 JPEGs.
//!
//! A read splits its plans into one contiguous chunk per worker, balanced by the units each
//! decodes and the JPEG each encodes. A worker decodes its chunk from the keyframe of its first
//! plan, and goes on from the unit it decoded last whenever the next plan extends it, so a chunk
//! of plans in one GOP decodes each unit once. Every decoder is made on its worker's thread and
//! never leaves it.

use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::JoinHandle;

use thiserror::Error;

use crate::hot::DecodePlan;
use crate::jpeg::{JpegEncoder, Nv12Picture};
use crate::server::stop::StopSignal;

/// Workers per recording, and so the most JPEGs encoded at once.
pub const WORKERS: usize = 4;
/// What encoding one JPEG costs, counted in decoded access units, for balancing chunks.
const JPEG_COST_UNITS: u64 = 3;

/// Why a decoder could not start or decode a unit.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("{0}")]
pub struct DecodeError(pub String);

/// An H.264 decoder for one worker. Units are fed in decode order, each with its sequence
/// number in the hot tier.
pub trait FrameDecoder {
    /// Forgets the units fed so far, before a keyframe that does not continue them.
    fn reset(&mut self) -> Result<(), DecodeError>;

    /// Decodes one access unit. With `picture`, the unit's own decoded picture is written into
    /// it before the call returns.
    fn decode(
        &mut self,
        unit: &[u8],
        seq: u64,
        picture: Option<&mut Nv12Picture>,
    ) -> Result<(), DecodeError>;
}

/// Makes the decoder of one worker, on that worker's thread.
pub type DecoderFactory = Arc<dyn Fn() -> Result<Box<dyn FrameDecoder>, DecodeError> + Send + Sync>;

/// What a worker reports to the read that gave it a chunk.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WorkerReport {
    /// The plan at `index` in the read became this base64 JPEG.
    Frame {
        /// Index of the plan in the read.
        index: usize,
        /// The frame as base64 JPEG.
        jpeg_base64: String,
    },
    /// The plan at `index` could not be decoded or encoded.
    Failed {
        /// Index of the plan in the read.
        index: usize,
        /// Why.
        error: String,
    },
    /// The chunk ended, finished or stopped.
    ChunkDone,
}

struct Job {
    stream: u64,
    first_index: usize,
    plans: Vec<DecodePlan>,
    stop: StopSignal,
    reports: Sender<WorkerReport>,
}

/// The worker threads of one recording. Dropping it ends them once their jobs are done.
pub struct DecodeWorkers {
    jobs: Option<Sender<Job>>,
    threads: Vec<JoinHandle<()>>,
}

impl std::fmt::Debug for DecodeWorkers {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("DecodeWorkers")
            .field("threads", &self.threads.len())
            .finish_non_exhaustive()
    }
}

impl DecodeWorkers {
    /// Starts `count` workers, each making its decoder with `factory` as it starts.
    pub fn start(count: usize, factory: DecoderFactory) -> std::io::Result<Self> {
        let (jobs, queue) = mpsc::channel::<Job>();
        let queue = Arc::new(Mutex::new(queue));
        let mut threads = Vec::with_capacity(count);
        for _ in 0..count {
            let queue = Arc::clone(&queue);
            let factory = Arc::clone(&factory);
            threads.push(
                std::thread::Builder::new()
                    .name("decode".into())
                    .spawn(move || work(&queue, &factory))?,
            );
        }
        Ok(Self {
            jobs: Some(jobs),
            threads,
        })
    }

    /// Hands the plans of one read to the workers, in chunks, and returns where the reports
    /// arrive and how many chunks will report `ChunkDone`. `stream` identifies the hot tier the
    /// plans come from, so a worker never continues a decode across two recordings.
    pub fn decode(
        &self,
        stream: u64,
        plans: Vec<DecodePlan>,
        stop: &StopSignal,
    ) -> (Receiver<WorkerReport>, usize) {
        let (reports, received) = mpsc::channel();
        let mut chunk_count = 0;
        for (first_index, chunk) in split(plans, self.threads.len()) {
            let job = Job {
                stream,
                first_index,
                plans: chunk,
                stop: stop.clone(),
                reports: reports.clone(),
            };
            if let Some(jobs) = &self.jobs
                && jobs.send(job).is_ok()
            {
                chunk_count += 1;
            }
        }
        (received, chunk_count)
    }
}

impl Drop for DecodeWorkers {
    fn drop(&mut self) {
        self.jobs.take();
        for thread in self.threads.drain(..) {
            let _ = thread.join();
        }
    }
}

/// Splits `plans` into at most `count` contiguous chunks of about equal cost, each with the
/// index of its first plan.
pub fn split(plans: Vec<DecodePlan>, count: usize) -> Vec<(usize, Vec<DecodePlan>)> {
    let count = count.min(plans.len()).max(1);
    let costs: Vec<u64> = plans
        .iter()
        .enumerate()
        .map(|(index, plan)| {
            let continued = index
                .checked_sub(1)
                .map(|previous| &plans[previous])
                .filter(|previous| previous.keyframe_seq == plan.keyframe_seq);
            let units =
                continued.map_or(plan.units.len() as u64, |previous| plan.seq - previous.seq);
            units + JPEG_COST_UNITS
        })
        .collect();
    let total: u64 = costs.iter().sum();
    let mut chunks: Vec<(usize, Vec<DecodePlan>)> = Vec::with_capacity(count);
    let mut spent = 0;
    for (index, (plan, cost)) in plans.into_iter().zip(costs).enumerate() {
        let due = chunks.len() as u64 * total / count as u64;
        let is_new_chunk = chunks.is_empty() || (chunks.len() < count && spent >= due);
        if is_new_chunk {
            chunks.push((index, Vec::new()));
        }
        if let Some((_, chunk)) = chunks.last_mut() {
            chunk.push(plan);
        }
        spent += cost;
    }
    chunks
}

/// One worker: takes jobs until the queue closes.
fn work(queue: &Mutex<Receiver<Job>>, factory: &DecoderFactory) {
    let mut decoder = factory();
    let mut worker = Worker {
        jpeg: JpegEncoder::new(),
        picture: Nv12Picture::default(),
        position: None,
    };
    loop {
        let job = queue.lock().unwrap_or_else(PoisonError::into_inner).recv();
        let Ok(job) = job else {
            return;
        };
        match &mut decoder {
            Ok(decoder) => worker.run(decoder.as_mut(), &job),
            Err(error) => {
                for offset in 0..job.plans.len() {
                    let _ = job.reports.send(WorkerReport::Failed {
                        index: job.first_index + offset,
                        error: error.to_string(),
                    });
                }
            }
        }
        let _ = job.reports.send(WorkerReport::ChunkDone);
    }
}

struct Worker {
    jpeg: JpegEncoder,
    picture: Nv12Picture,
    /// The stream and sequence number of the unit decoded last, while the decoder holds it.
    position: Option<(u64, u64)>,
}

impl Worker {
    fn run(&mut self, decoder: &mut dyn FrameDecoder, job: &Job) {
        for (offset, plan) in job.plans.iter().enumerate() {
            if job.stop.is_stopped() {
                return;
            }
            let index = job.first_index + offset;
            let report = match self.decode(decoder, job.stream, plan) {
                Ok(()) => match self.jpeg.encode_base64(&self.picture) {
                    Ok(jpeg_base64) => WorkerReport::Frame { index, jpeg_base64 },
                    Err(error) => WorkerReport::Failed {
                        index,
                        error: error.to_string(),
                    },
                },
                Err(error) => WorkerReport::Failed {
                    index,
                    error: error.to_string(),
                },
            };
            let _ = job.reports.send(report);
        }
    }

    /// Decodes `plan` into `self.picture`, from the unit after the last one decoded when the
    /// plan extends it, or from its keyframe.
    fn decode(
        &mut self,
        decoder: &mut dyn FrameDecoder,
        stream: u64,
        plan: &DecodePlan,
    ) -> Result<(), DecodeError> {
        let first = match self.position.take() {
            Some((held_stream, seq))
                if held_stream == stream && plan.keyframe_seq <= seq && seq < plan.seq =>
            {
                (seq + 1 - plan.keyframe_seq) as usize
            }
            _ => {
                decoder.reset()?;
                0
            }
        };
        let last = plan.units.len().saturating_sub(1);
        for (offset, unit) in plan.units.iter().enumerate().skip(first) {
            let seq = plan.keyframe_seq + offset as u64;
            let picture = (offset == last).then_some(&mut self.picture);
            decoder.decode(unit, seq, picture)?;
        }
        self.position = Some((stream, plan.seq));
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use crate::hot::{AccessUnit, HotRing, PushOutcome};

    /// Plans for `fps` over 2 s of 30 fps units with a keyframe every 15.
    fn plans(fps: f64) -> Vec<DecodePlan> {
        let mut ring = HotRing::new(usize::MAX);
        for index in 0..60u64 {
            let unit = AccessUnit {
                t_us: index * 33_333,
                is_keyframe: index % 15 == 0,
                change_score: 0.5,
                data: index.to_le_bytes().to_vec(),
            };
            assert_eq!(ring.push(unit), Ok(PushOutcome::Stored));
        }
        ring.select(0, 2_000_000, fps, false).unwrap().plans
    }

    #[test]
    fn chunks_are_contiguous_and_cover_every_plan() {
        let all = plans(10.0);
        let count = all.len();
        let chunks = split(all, 4);
        assert_eq!(chunks.len(), 4);
        let mut next = 0;
        for (first, chunk) in &chunks {
            assert_eq!(*first, next);
            assert!(!chunk.is_empty());
            next += chunk.len();
        }
        assert_eq!(next, count);
        assert_eq!(split(plans(1.0), 4).len(), 2);
        assert!(split(Vec::new(), 4).is_empty());
    }

    /// A decoder that records the sequence numbers it is fed and draws each picture's luma
    /// from the unit's first byte.
    struct Recorder(Arc<Mutex<Vec<Option<u64>>>>);

    impl FrameDecoder for Recorder {
        fn reset(&mut self) -> Result<(), DecodeError> {
            self.0.lock().unwrap().push(None);
            Ok(())
        }

        fn decode(
            &mut self,
            unit: &[u8],
            seq: u64,
            picture: Option<&mut Nv12Picture>,
        ) -> Result<(), DecodeError> {
            self.0.lock().unwrap().push(Some(seq));
            if let Some(picture) = picture {
                *picture = Nv12Picture::solid(16, 16, 16 + unit[0], 128, 128);
            }
            Ok(())
        }
    }

    #[test]
    fn a_worker_continues_a_gop_and_resets_before_the_next_keyframe() {
        let fed = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&fed);
        let factory: DecoderFactory =
            Arc::new(move || Ok(Box::new(Recorder(Arc::clone(&recorded))) as Box<_>));
        let workers = DecodeWorkers::start(1, factory).unwrap();
        // Picks at units 0, 10 and 20: 10 continues 0, 20 needs keyframe 15.
        let picked = plans(3.0);
        assert_eq!(
            picked.iter().map(|plan| plan.seq).collect::<Vec<_>>(),
            [0, 10, 20, 30, 40, 50]
        );
        let (reports, chunks) = workers.decode(7, picked[..3].to_vec(), &StopSignal::new());
        assert_eq!(chunks, 1);
        let frames: Vec<WorkerReport> = reports.iter().take(4).collect();
        assert_eq!(frames.len(), 4);
        assert!(matches!(frames[3], WorkerReport::ChunkDone));
        let fed = fed.lock().unwrap().clone();
        let mut expected = vec![None];
        expected.extend((0..=10).map(Some));
        expected.push(None);
        expected.extend((15..=20).map(Some));
        assert_eq!(fed, expected);
    }

    #[test]
    fn a_stopped_job_reports_only_chunk_done() {
        let factory: DecoderFactory = Arc::new(|| Ok(Box::new(Recorder(Arc::default())) as Box<_>));
        let workers = DecodeWorkers::start(2, factory).unwrap();
        let stop = StopSignal::new();
        stop.stop();
        let (reports, chunks) = workers.decode(1, plans(10.0), &stop);
        let received: Vec<WorkerReport> = reports.iter().take(chunks).collect();
        assert!(
            received
                .iter()
                .all(|report| *report == WorkerReport::ChunkDone)
        );
    }

    #[test]
    fn a_decoder_that_cannot_start_fails_every_plan() {
        let factory: DecoderFactory = Arc::new(|| Err(DecodeError("no decoder".into())));
        let workers = DecodeWorkers::start(1, factory).unwrap();
        let (reports, _) = workers.decode(1, plans(2.0), &StopSignal::new());
        let failed = reports
            .iter()
            .take_while(|report| *report != WorkerReport::ChunkDone)
            .filter(|report| matches!(report, WorkerReport::Failed { .. }))
            .count();
        assert_eq!(failed, 4);
    }
}
