//! The COM apartment each capture and encoder thread joins before it uses Windows Graphics
//! Capture, DXGI or Media Foundation.

use std::sync::OnceLock;

use windows::Win32::System::Com::{
    COINIT_MULTITHREADED, CoIncrementMTAUsage, CoInitializeEx, CoUninitialize,
};
use windows::core::Result;

/// Membership of the calling thread in the multithreaded apartment, left when dropped. The
/// guard stays on the thread that made it.
#[derive(Debug)]
pub struct ComApartment {
    /// Keeps the guard off other threads, since COM membership belongs to one thread.
    _not_send: std::marker::PhantomData<*const ()>,
}

impl ComApartment {
    /// Joins the multithreaded apartment. Fails on a thread already in a single-threaded one.
    ///
    /// The first call also keeps the apartment alive for the rest of the process. Without that,
    /// on Windows 10 19045 the process was seen to crash after the last capture thread left the
    /// apartment, likely because Windows Graphics Capture still released objects on its own
    /// threads after the apartment was torn down.
    pub fn multithreaded() -> Result<Self> {
        keep_apartment()?;
        // SAFETY: no reserved pointer; a success is balanced by CoUninitialize in Drop.
        unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) }.ok()?;
        Ok(Self {
            _not_send: std::marker::PhantomData,
        })
    }
}

impl Drop for ComApartment {
    fn drop(&mut self) {
        // SAFETY: balances the successful CoInitializeEx of `multithreaded` on this thread.
        unsafe { CoUninitialize() };
    }
}

/// Takes one usage of the multithreaded apartment for the life of the process.
fn keep_apartment() -> Result<()> {
    static KEPT: OnceLock<std::result::Result<(), windows::core::HRESULT>> = OnceLock::new();
    let kept = KEPT.get_or_init(|| {
        // SAFETY: no arguments; the cookie is never given back, so the apartment lasts until
        // the process exits.
        unsafe { CoIncrementMTAUsage() }
            .map(|_cookie| ())
            .map_err(|error| error.code())
    });
    kept.map_err(windows::core::Error::from)
}
