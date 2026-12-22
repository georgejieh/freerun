//! The daemon's endpoint on Windows: a duplex message-mode named pipe that only the current user
//! can open.
//!
//! - The first instance is created with `FILE_FLAG_FIRST_PIPE_INSTANCE`, so the daemon refuses
//!   to start when any other process already owns the name. Instances are unlimited, and the
//!   next instance is created before a connected one is handed to its thread, so a client that
//!   connects at that moment always finds one.
//! - `PIPE_REJECT_REMOTE_CLIENTS`, a protected DACL for the current user only, 1 MiB out and
//!   64 KiB in buffers.
//! - A connection is ended with `CloseHandle` only, never `DisconnectNamedPipe`, which would
//!   discard messages the client has not read yet, such as a final error.
//! - All I/O is overlapped, so a receive and a send can wait at the same time on two threads,
//!   and a close from any thread cancels both.

use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::Instant;

use windows::Win32::Foundation::{
    ERROR_IO_PENDING, ERROR_MORE_DATA, ERROR_PIPE_CONNECTED, HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT,
    WIN32_ERROR,
};
use windows::Win32::Storage::FileSystem::{
    FILE_FLAG_FIRST_PIPE_INSTANCE, FILE_FLAG_OVERLAPPED, FILE_FLAGS_AND_ATTRIBUTES,
    PIPE_ACCESS_DUPLEX, ReadFile, WriteFile,
};
use windows::Win32::System::IO::{CancelIoEx, GetOverlappedResult, OVERLAPPED};
use windows::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, PIPE_READMODE_MESSAGE, PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_TYPE_MESSAGE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
};
use windows::Win32::System::Threading::{
    CreateEventW, INFINITE, SetEvent, WaitForMultipleObjects, WaitForSingleObject,
};
use windows::core::{HSTRING, PCWSTR};

use super::security::UserOnly;
use crate::server::{Link, LinkError, Listen};
use crate::wire::MAX_CONTROL_BYTES;

/// Size of each instance's outgoing buffer, in bytes.
pub const OUT_BUFFER_BYTES: u32 = 1024 * 1024;
/// Size of each instance's incoming buffer, in bytes.
pub const IN_BUFFER_BYTES: u32 = 64 * 1024;
/// Attempts to create the next instance before the endpoint gives up.
const INSTANCE_ATTEMPTS: u32 = 20;

/// The pipe name for a random `token`.
pub fn endpoint_name(token: &str) -> String {
    format!(r"\\.\pipe\freerun-{token}")
}

fn raw(handle: &OwnedHandle) -> HANDLE {
    HANDLE(handle.as_raw_handle())
}

fn code_of(error: &windows::core::Error) -> WIN32_ERROR {
    WIN32_ERROR::from_error(error).unwrap_or_default()
}

fn new_event(is_manual_reset: bool) -> io::Result<OwnedHandle> {
    // SAFETY: CreateEventW returns a new handle that the OwnedHandle closes.
    let event = unsafe { CreateEventW(None, is_manual_reset, false, PCWSTR::null()) }?;
    // SAFETY: the handle is valid and owned by nothing else.
    Ok(unsafe { OwnedHandle::from_raw_handle(event.0) })
}

/// The listening end: the instance the next client will connect to.
#[derive(Debug)]
pub struct PipeListener {
    name: String,
    security: UserOnly,
    instance: OwnedHandle,
    connected: OwnedHandle,
}

impl PipeListener {
    /// Creates the first instance of pipe `name`. Fails if any process already owns the name.
    pub fn bind(name: &str) -> io::Result<Self> {
        let security = UserOnly::new("GA")?;
        let instance = create_instance(name, &security, FILE_FLAG_FIRST_PIPE_INSTANCE)?;
        Ok(Self {
            name: name.to_owned(),
            security,
            instance,
            connected: new_event(true)?,
        })
    }

    fn next_instance(&self) -> Result<OwnedHandle, String> {
        let mut last_error = None;
        for attempt in 0..INSTANCE_ATTEMPTS {
            match create_instance(&self.name, &self.security, FILE_FLAGS_AND_ATTRIBUTES(0)) {
                Ok(instance) => return Ok(instance),
                Err(error) => last_error = Some(error),
            }
            std::thread::sleep(std::time::Duration::from_millis(
                10 * u64::from(attempt + 1),
            ));
        }
        Err(format!(
            "no new pipe instance after {INSTANCE_ATTEMPTS} attempts: {last_error:?}"
        ))
    }

    /// Waits for a client on the current instance. Whether or not one connects, the next
    /// instance exists before this returns.
    fn wait_for_client(&self) -> bool {
        let mut overlapped = OVERLAPPED {
            hEvent: raw(&self.connected),
            ..Default::default()
        };
        // SAFETY: `overlapped` lives until the operation completes: it is waited for below.
        match unsafe { ConnectNamedPipe(raw(&self.instance), Some(&mut overlapped)) } {
            Ok(()) => true,
            Err(error) if code_of(&error) == ERROR_PIPE_CONNECTED => true,
            Err(error) if code_of(&error) == ERROR_IO_PENDING => {
                let mut transferred = 0u32;
                // SAFETY: the event belongs to this listener; the result reads `overlapped`,
                // which the pending operation was started with.
                unsafe {
                    WaitForSingleObject(raw(&self.connected), INFINITE);
                    GetOverlappedResult(raw(&self.instance), &overlapped, &mut transferred, true)
                }
                .is_ok()
            }
            Err(_) => false,
        }
    }
}

fn create_instance(
    name: &str,
    security: &UserOnly,
    first: FILE_FLAGS_AND_ATTRIBUTES,
) -> io::Result<OwnedHandle> {
    let attributes = security.attributes();
    // SAFETY: the name and attributes outlive the call; the returned handle is owned below.
    let instance = unsafe {
        CreateNamedPipeW(
            &HSTRING::from(name),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | first,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES,
            OUT_BUFFER_BYTES,
            IN_BUFFER_BYTES,
            0,
            Some(&attributes),
        )
    };
    if instance.is_invalid() {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: CreateNamedPipeW returned a valid handle that nothing else owns.
    Ok(unsafe { OwnedHandle::from_raw_handle(instance.0) })
}

impl Listen for PipeListener {
    type Link = PipeLink;

    fn accept(&mut self) -> Result<PipeLink, String> {
        loop {
            let is_connected = self.wait_for_client();
            let next = self.next_instance()?;
            let instance = std::mem::replace(&mut self.instance, next);
            if is_connected {
                return PipeLink::new(instance).map_err(|error| error.to_string());
            }
        }
    }
}

/// The event and buffer that receives use, one receive at a time.
#[derive(Debug)]
struct Reading {
    event: OwnedHandle,
    buffer: Vec<u8>,
}

/// One connected client.
#[derive(Debug)]
pub struct PipeLink {
    pipe: OwnedHandle,
    closed: OwnedHandle,
    reading: Mutex<Reading>,
    /// The event sends use, one send at a time.
    writing: Mutex<OwnedHandle>,
}

enum Completion {
    Done(u32),
    MoreData,
}

impl PipeLink {
    fn new(pipe: OwnedHandle) -> io::Result<Self> {
        Ok(Self {
            pipe,
            closed: new_event(true)?,
            reading: Mutex::new(Reading {
                event: new_event(true)?,
                buffer: vec![0; MAX_CONTROL_BYTES],
            }),
            writing: Mutex::new(new_event(true)?),
        })
    }

    /// Waits for the operation started with `overlapped` until it completes, the link is
    /// closed or `deadline` passes. On every path the operation has finished when this returns,
    /// so its buffer and `overlapped` may be dropped.
    fn finish(
        &self,
        overlapped: &OVERLAPPED,
        event: &OwnedHandle,
        deadline: Option<Instant>,
    ) -> Result<Completion, LinkError> {
        let timeout_ms = deadline.map_or(INFINITE, |deadline| {
            let remaining = deadline.saturating_duration_since(Instant::now());
            u32::try_from(remaining.as_millis()).unwrap_or(INFINITE - 1)
        });
        let handles = [raw(event), raw(&self.closed)];
        // SAFETY: both handles belong to this link and stay open during the wait.
        let woken = unsafe { WaitForMultipleObjects(&handles, false, timeout_ms) };
        let mut transferred = 0u32;
        if woken == WAIT_OBJECT_0 {
            // SAFETY: the operation started with `overlapped` has completed.
            let result = unsafe {
                GetOverlappedResult(raw(&self.pipe), overlapped, &mut transferred, false)
            };
            return match result {
                Ok(()) => Ok(Completion::Done(transferred)),
                Err(error) if code_of(&error) == ERROR_MORE_DATA => Ok(Completion::MoreData),
                Err(_) => Err(LinkError::Closed),
            };
        }
        // SAFETY: cancels only this operation, then waits until it has really finished so the
        // caller's buffer is no longer in use.
        unsafe {
            let _ = CancelIoEx(raw(&self.pipe), Some(overlapped));
            let _ = GetOverlappedResult(raw(&self.pipe), overlapped, &mut transferred, true);
        }
        Err(if woken == WAIT_TIMEOUT {
            LinkError::TimedOut
        } else {
            LinkError::Closed
        })
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Link for PipeLink {
    fn receive(&self, deadline: Option<Instant>) -> Result<Vec<u8>, LinkError> {
        let mut reading = lock(&self.reading);
        let Reading { event, buffer } = &mut *reading;
        let mut overlapped = OVERLAPPED {
            hEvent: raw(event),
            ..Default::default()
        };
        // SAFETY: `buffer` and `overlapped` live until `finish` has seen the read complete.
        let started = unsafe {
            ReadFile(
                raw(&self.pipe),
                Some(buffer.as_mut_slice()),
                None,
                Some(&mut overlapped),
            )
        };
        match started {
            Ok(()) => {}
            Err(error) if [ERROR_IO_PENDING, ERROR_MORE_DATA].contains(&code_of(&error)) => {}
            Err(_) => return Err(LinkError::Closed),
        }
        match self.finish(&overlapped, event, deadline)? {
            Completion::Done(length) => {
                let length = usize::try_from(length).map_err(|_| LinkError::Closed)?;
                Ok(buffer[..length].to_vec())
            }
            Completion::MoreData => Err(LinkError::TooLarge(buffer.len())),
        }
    }

    fn send(&self, message: &[u8], deadline: Option<Instant>) -> Result<(), LinkError> {
        let event = lock(&self.writing);
        let mut overlapped = OVERLAPPED {
            hEvent: raw(&event),
            ..Default::default()
        };
        // SAFETY: `message` and `overlapped` live until `finish` has seen the write complete.
        let started =
            unsafe { WriteFile(raw(&self.pipe), Some(message), None, Some(&mut overlapped)) };
        match started {
            Ok(()) => {}
            Err(error) if code_of(&error) == ERROR_IO_PENDING => {}
            Err(_) => return Err(LinkError::Closed),
        }
        match self.finish(&overlapped, &event, deadline)? {
            Completion::Done(written) if usize::try_from(written) == Ok(message.len()) => Ok(()),
            _ => Err(LinkError::Closed),
        }
    }

    fn close(&self) {
        // SAFETY: the event belongs to this link. Setting it ends both directions' waits.
        let _ = unsafe { SetEvent(raw(&self.closed)) };
    }
}
