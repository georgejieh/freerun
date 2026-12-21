//! Notices the audio thread acts on that come from Windows' own threads: a change of the default
//! output or input device, and the computer waking from sleep.

use std::ffi::c_void;
use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex, OnceLock, PoisonError, Weak};

use windows::Win32::Foundation::{HANDLE, PROPERTYKEY, WIN32_ERROR};
use windows::Win32::Media::Audio::{
    DEVICE_STATE, EDataFlow, ERole, IMMDeviceEnumerator, IMMNotificationClient,
    IMMNotificationClient_Impl, eCapture, eConsole, eRender,
};
use windows::Win32::System::Power::{
    DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS, PowerRegisterSuspendResumeNotification,
};
use windows::Win32::System::Threading::{CreateEventW, SetEvent};
use windows::Win32::UI::WindowsAndMessaging::{DEVICE_NOTIFY_CALLBACK, PBT_APMRESUMEAUTOMATIC};
use windows::core::{PCWSTR, implement};

/// The default output device changed.
pub const SYSTEM_DEVICE_CHANGED: u32 = 1;
/// The default input device changed.
pub const MIC_DEVICE_CHANGED: u32 = 2;
/// The computer woke from sleep.
pub const RESUMED: u32 = 4;

/// Notices posted and not yet taken, with an event that wakes the audio thread.
#[derive(Debug)]
pub struct Notices {
    pending: AtomicU32,
    wake: OwnedHandle,
}

impl Notices {
    /// No notices yet.
    pub fn new() -> io::Result<Arc<Self>> {
        // SAFETY: CreateEventW returns a new auto-reset event handle or an error.
        let event = unsafe { CreateEventW(None, false, false, PCWSTR::null()) }?;
        Ok(Arc::new(Self {
            pending: AtomicU32::new(0),
            // SAFETY: the handle was just created and nothing else owns it.
            wake: unsafe { OwnedHandle::from_raw_handle(event.0) },
        }))
    }

    /// The event set whenever a notice is posted.
    pub fn wake(&self) -> HANDLE {
        HANDLE(self.wake.as_raw_handle())
    }

    /// Adds the notices in `bits` and wakes the audio thread.
    pub fn post(&self, bits: u32) {
        self.pending.fetch_or(bits, Ordering::AcqRel);
        // SAFETY: the event handle is live for as long as `self`.
        unsafe {
            let _ = SetEvent(self.wake());
        }
    }

    /// The notices posted since the last call.
    pub fn take(&self) -> u32 {
        self.pending.swap(0, Ordering::AcqRel)
    }
}

/// Posts a notice when the default console device for output or input changes. Windows calls
/// it on its own threads; it only posts.
#[implement(IMMNotificationClient)]
struct DeviceListener {
    notices: Arc<Notices>,
}

impl IMMNotificationClient_Impl for DeviceListener_Impl {
    fn OnDeviceStateChanged(
        &self,
        _device_id: &PCWSTR,
        _state: DEVICE_STATE,
    ) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDeviceAdded(&self, _device_id: &PCWSTR) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDeviceRemoved(&self, _device_id: &PCWSTR) -> windows::core::Result<()> {
        Ok(())
    }

    fn OnDefaultDeviceChanged(
        &self,
        flow: EDataFlow,
        role: ERole,
        _device_id: &PCWSTR,
    ) -> windows::core::Result<()> {
        if role == eConsole {
            if flow == eRender {
                self.notices.post(SYSTEM_DEVICE_CHANGED);
            } else if flow == eCapture {
                self.notices.post(MIC_DEVICE_CHANGED);
            }
        }
        Ok(())
    }

    fn OnPropertyValueChanged(
        &self,
        _device_id: &PCWSTR,
        _key: &PROPERTYKEY,
    ) -> windows::core::Result<()> {
        Ok(())
    }
}

/// The notices of every live `Watch`, which the wake callback posts to. The callback reads only
/// this static, so a callback that runs while a `Watch` is dropped reads nothing freed.
static WAKE_LISTENERS: Mutex<Vec<Weak<Notices>>> = Mutex::new(Vec::new());

/// Whether the process is registered for waking from sleep. One registration serves every
/// `Watch` and stays for the life of the process, so its parameters are never freed.
static WAKE_REGISTERED: OnceLock<bool> = OnceLock::new();

/// Posts `RESUMED` to every live `Watch` when the computer wakes from sleep. Windows calls it on
/// its own thread.
unsafe extern "system" fn power_changed(
    _context: *const c_void,
    kind: u32,
    _setting: *const c_void,
) -> u32 {
    if kind == PBT_APMRESUMEAUTOMATIC {
        let listeners = WAKE_LISTENERS
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        for notices in listeners.iter().filter_map(Weak::upgrade) {
            notices.post(RESUMED);
        }
    }
    0
}

/// Registers the process for waking from sleep, once. Returns whether Windows accepted it.
fn register_wake() -> bool {
    *WAKE_REGISTERED.get_or_init(|| {
        let parameters = Box::leak(Box::new(DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS {
            Callback: Some(power_changed),
            Context: std::ptr::null_mut(),
        }));
        let mut handle: *mut c_void = std::ptr::null_mut();
        // SAFETY: with DEVICE_NOTIFY_CALLBACK the recipient is a pointer to the parameters,
        // which are leaked so they outlive the registration; the handle is a valid local.
        let result = unsafe {
            PowerRegisterSuspendResumeNotification(
                DEVICE_NOTIFY_CALLBACK,
                HANDLE((&raw mut *parameters).cast()),
                &mut handle,
            )
        };
        result == WIN32_ERROR(0)
    })
}

/// The registrations that post notices, removed when dropped.
pub struct Watch {
    enumerator: IMMDeviceEnumerator,
    listener: IMMNotificationClient,
    notices: Weak<Notices>,
}

impl Watch {
    /// Registers for default-device changes on `enumerator` and for waking from sleep. Waking
    /// is left out, without an error, where Windows refuses that registration.
    pub fn register(
        enumerator: &IMMDeviceEnumerator,
        notices: &Arc<Notices>,
    ) -> windows::core::Result<Self> {
        let listener: IMMNotificationClient = DeviceListener {
            notices: Arc::clone(notices),
        }
        .into();
        // SAFETY: the listener is a live COM object; it is unregistered in Drop.
        unsafe { enumerator.RegisterEndpointNotificationCallback(&listener) }?;
        let notices = Arc::downgrade(notices);
        if register_wake() {
            WAKE_LISTENERS
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push(Weak::clone(&notices));
        }
        Ok(Self {
            enumerator: enumerator.clone(),
            listener,
            notices,
        })
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        // SAFETY: the listener was registered in `register` and is removed once; it owns the
        // notices it posts to, so a call that races this one reads nothing freed.
        let _ = unsafe {
            self.enumerator
                .UnregisterEndpointNotificationCallback(&self.listener)
        };
        WAKE_LISTENERS
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .retain(|notices| notices.strong_count() > 0 && !notices.ptr_eq(&self.notices));
    }
}
