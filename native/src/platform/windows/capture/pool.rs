//! The NV12 textures scaled pictures are written to, each held by one consumer at a time.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use windows::Win32::Graphics::Direct3D11::ID3D11Texture2D;
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_NV12;
use windows::core::Result;

use crate::platform::windows::gpu::Gpu;
use crate::scale::Size;

/// Textures in the pool: enough for the encoder to hold a few pictures while capture writes the
/// next ones.
pub const POOL_SLOTS: usize = 8;

/// One slot held by a consumer. The slot is free again when the lease is dropped.
#[derive(Debug)]
pub struct SlotLease {
    is_busy: Arc<AtomicBool>,
}

impl Drop for SlotLease {
    fn drop(&mut self) {
        self.is_busy.store(false, Ordering::Release);
    }
}

/// Which slots are held, handed out in turn.
#[derive(Debug)]
struct SlotFlags {
    is_busy: Vec<Arc<AtomicBool>>,
    next: usize,
}

impl SlotFlags {
    fn new(count: usize) -> Self {
        Self {
            is_busy: (0..count)
                .map(|_| Arc::new(AtomicBool::new(false)))
                .collect(),
            next: 0,
        }
    }

    /// Takes the first free slot from the one after the slot taken last.
    fn lease(&mut self) -> Option<(usize, SlotLease)> {
        let count = self.is_busy.len();
        let slot = (0..count)
            .map(|offset| (self.next + offset) % count)
            .find(|&slot| {
                self.is_busy[slot]
                    .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                    .is_ok()
            })?;
        self.next = (slot + 1) % count;
        let is_busy = Arc::clone(&self.is_busy[slot]);
        Some((slot, SlotLease { is_busy }))
    }
}

/// NV12 render targets of the read size.
#[derive(Debug)]
pub struct SlotPool {
    textures: Vec<ID3D11Texture2D>,
    flags: SlotFlags,
}

impl SlotPool {
    /// `POOL_SLOTS` NV12 textures of `size`.
    pub fn new(gpu: &Gpu, size: Size) -> Result<Self> {
        let textures = (0..POOL_SLOTS)
            .map(|_| gpu.render_target(size, DXGI_FORMAT_NV12))
            .collect::<Result<Vec<_>>>()?;
        Ok(Self {
            textures,
            flags: SlotFlags::new(POOL_SLOTS),
        })
    }

    /// The textures, by slot.
    pub fn textures(&self) -> &[ID3D11Texture2D] {
        &self.textures
    }

    /// Takes a free slot, or `None` when every slot is held.
    pub fn lease(&mut self) -> Option<(usize, SlotLease)> {
        self.flags.lease()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slots_are_handed_out_in_turn_and_come_back_when_dropped() {
        let mut flags = SlotFlags::new(3);
        let (first, first_lease) = flags.lease().unwrap();
        let (second, _second_lease) = flags.lease().unwrap();
        let (third, _third_lease) = flags.lease().unwrap();
        assert_eq!((first, second, third), (0, 1, 2));
        assert!(flags.lease().is_none());
        drop(first_lease);
        assert_eq!(flags.lease().map(|(slot, _)| slot), Some(0));
    }

    #[test]
    fn a_held_slot_is_skipped() {
        let mut flags = SlotFlags::new(3);
        let (_, held) = flags.lease().unwrap();
        let (slot, lease) = flags.lease().unwrap();
        assert_eq!(slot, 1);
        drop(lease);
        // Slot 0 is still held, so the turn moves on to 2, then wraps to 1.
        assert_eq!(flags.lease().map(|(slot, _)| slot), Some(2));
        assert_eq!(flags.lease().map(|(slot, _)| slot), Some(1));
        drop(held);
    }
}
