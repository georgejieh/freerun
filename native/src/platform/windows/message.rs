//! What the daemon's window threads share: registering a window class and running a message
//! loop until the thread is told to quit.

use std::sync::mpsc::SyncSender;
use std::thread::JoinHandle;

use windows::Win32::Foundation::{
    ERROR_CLASS_ALREADY_EXISTS, GetLastError, HINSTANCE, LPARAM, WPARAM,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, GetMessageW, MSG, PostThreadMessageW, RegisterClassExW, WM_QUIT, WNDCLASSEXW,
    WNDPROC,
};
use windows::core::PCWSTR;

/// Registers window class `name` with `procedure` in this executable, once per process, and
/// returns the executable's instance.
pub fn register_class(name: PCWSTR, procedure: WNDPROC) -> windows::core::Result<HINSTANCE> {
    // SAFETY: a null name asks for the executable's own module, which stays loaded.
    let instance: HINSTANCE = unsafe { GetModuleHandleW(PCWSTR::null()) }?.into();
    let class = WNDCLASSEXW {
        cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
        lpfnWndProc: procedure,
        hInstance: instance,
        lpszClassName: name,
        ..Default::default()
    };
    // SAFETY: the description is a valid local whose name outlives the call; the class stays
    // registered for the life of the process.
    let atom = unsafe { RegisterClassExW(&class) };
    // SAFETY: GetLastError only reads the thread's last error.
    if atom == 0 && unsafe { GetLastError() } != ERROR_CLASS_ALREADY_EXISTS {
        return Err(windows::core::Error::from_thread());
    }
    Ok(instance)
}

/// The calling thread's id, which `quit` posts to.
pub fn thread_id() -> u32 {
    // SAFETY: GetCurrentThreadId has no preconditions.
    unsafe { GetCurrentThreadId() }
}

/// Runs the calling thread's message loop until it gets `WM_QUIT`, handing each message to
/// `on_message` first; a message it returns true for is not dispatched.
pub fn run_loop(mut on_message: impl FnMut(&MSG) -> bool) {
    let mut message = MSG::default();
    // SAFETY: the out pointer is a valid local; GetMessageW returns 0 at WM_QUIT and -1 on an
    // error, both of which end the loop.
    while unsafe { GetMessageW(&mut message, None, 0, 0) }.0 > 0 {
        if !on_message(&message) {
            // SAFETY: the message came from GetMessageW on this thread.
            unsafe { DispatchMessageW(&message) };
        }
    }
}

/// Starts a thread named `name` that runs `body`, which sends its thread's id, or why it could
/// not start, through the sender it is given before entering its message loop.
pub fn spawn<F>(name: &str, body: F) -> Result<(u32, JoinHandle<()>), String>
where
    F: FnOnce(SyncSender<Result<u32, String>>) + Send + 'static,
{
    let (started, outcome) = std::sync::mpsc::sync_channel(1);
    let thread = std::thread::Builder::new()
        .name(name.into())
        .spawn(move || body(started))
        .map_err(|error| error.to_string())?;
    match outcome.recv() {
        Ok(Ok(thread_id)) => Ok((thread_id, thread)),
        Ok(Err(error)) => {
            let _ = thread.join();
            Err(error)
        }
        Err(_) => {
            let _ = thread.join();
            Err(format!("the {name} thread ended before it started"))
        }
    }
}

/// Tells the message loop of thread `thread_id` to quit and waits for the thread.
pub fn quit(thread_id: u32, thread: JoinHandle<()>) {
    // SAFETY: posting to a thread that has ended fails without effect.
    let _ = unsafe { PostThreadMessageW(thread_id, WM_QUIT, WPARAM(0), LPARAM(0)) };
    let _ = thread.join();
}
