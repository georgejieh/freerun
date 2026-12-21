//! The user's keyboard and mouse while a recording runs: the mark and stop hotkeys, the double
//! Esc stop, and when real input last came.
//!
//! One thread owns a message-only window (class `freerund-input`) that the hotkeys are
//! registered to, and the low-level keyboard and mouse hooks. Low-level hooks are used rather
//! than raw input because their events carry a documented flag for input that software
//! injected, which is how an agent's own `SendInput` clicks and keys are left out. A hook never
//! blocks or swallows input: it reads the flags, stores a time and, at most, queues a command,
//! then passes the event on with `CallNextHookEx`. Neither the key nor the pointer's position is
//! kept anywhere; Esc is told apart only while the double Esc stop is on.

use std::cell::RefCell;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::JoinHandle;

use serde_json::{Map, Value, json};
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    HOT_KEY_MODIFIERS, MOD_NOREPEAT, RegisterHotKey, UnregisterHotKey,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, CreateWindowExW, DefWindowProcW, DestroyWindow, HC_ACTION, HHOOK, HWND_MESSAGE,
    KBDLLHOOKSTRUCT, MSLLHOOKSTRUCT, SetWindowsHookExW, UnhookWindowsHookEx, WH_KEYBOARD_LL,
    WH_MOUSE_LL, WINDOW_EX_STYLE, WINDOW_STYLE, WM_HOTKEY,
};
use windows::core::w;

use super::message;
use crate::activity::{
    ActivityTracker, EscapeTracker, LLKHF_UP, is_injected_key, is_injected_mouse,
};
use crate::clock::RecordingClock;
use crate::hotkey::Hotkey;
use crate::live::controls::{Controls, UserCommand};
use crate::timeline::{HotkeyAction, StopTrigger};

/// The `WM_HOTKEY` id of the mark hotkey.
pub const MARK_ID: i32 = 1;
/// The `WM_HOTKEY` id of the stop hotkey.
pub const STOP_ID: i32 = 2;

/// One hotkey asked for and what registering it gave.
#[derive(Debug, Clone)]
struct HotkeyState {
    action: HotkeyAction,
    keys: String,
    error: Option<String>,
}

#[derive(Debug, Default)]
struct Shared {
    /// Recording time of the newest real input plus one, or 0 before any came.
    last_input: AtomicU64,
    hotkeys: Mutex<Vec<HotkeyState>>,
    hook_error: Mutex<Option<String>>,
}

/// The input thread of a recording. Dropping it unhooks and unregisters everything.
#[derive(Debug)]
pub struct InputWatch {
    thread_id: u32,
    thread: Option<JoinHandle<()>>,
    shared: Arc<Shared>,
    clock: RecordingClock,
    stop_on_double_esc: bool,
}

impl InputWatch {
    /// Registers the hotkeys of `controls`, hooks the keyboard and mouse, and returns the watch
    /// with the commands it sends. A hotkey another program holds is reported, not fatal.
    pub fn start(
        controls: &Controls,
        clock: RecordingClock,
    ) -> Result<(Self, Receiver<UserCommand>), String> {
        let (sender, commands) = std::sync::mpsc::channel();
        let shared = Arc::new(Shared::default());
        let hotkeys: Vec<(HotkeyAction, Hotkey)> = controls.hotkeys().collect();
        let stop_on_double_esc = controls.stop_on_double_esc;
        let (thread_id, thread) = message::spawn("freerund-input", {
            let shared = Arc::clone(&shared);
            let clock = clock.clone();
            move |started| {
                let hook = HookState {
                    clock,
                    shared: Arc::clone(&shared),
                    sender,
                    activity: ActivityTracker::new(),
                    escape: stop_on_double_esc.then(EscapeTracker::new),
                };
                run(&hotkeys, hook, &shared, &started);
            }
        })?;
        Ok((
            Self {
                thread_id,
                thread: Some(thread),
                shared,
                clock,
                stop_on_double_esc,
            },
            commands,
        ))
    }

    /// The `status` fields: `hotkeys`, `stop_on_double_esc` and `user_idle_ms`.
    pub fn status(&self) -> Map<String, Value> {
        let mut hotkeys = Map::new();
        for state in self
            .shared
            .hotkeys
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .iter()
        {
            hotkeys.insert(
                state.action.name().into(),
                json!({
                    "keys": state.keys,
                    "registered": state.error.is_none(),
                    "error": state.error,
                }),
            );
        }
        let hook_error = self
            .shared
            .hook_error
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone();
        let last = self.shared.last_input.load(Ordering::Acquire);
        let last_us = last.checked_sub(1);
        let idle_ms = crate::activity::idle_us(last_us, self.clock.now_us()) / 1_000;
        let mut fields = Map::new();
        fields.insert("hotkeys".into(), Value::Object(hotkeys));
        fields.insert("stop_on_double_esc".into(), json!(self.stop_on_double_esc));
        fields.insert(
            "user_idle_ms".into(),
            if hook_error.is_some() {
                Value::Null
            } else {
                json!(idle_ms)
            },
        );
        if let Some(error) = hook_error {
            fields.insert("input_error".into(), json!(error));
        }
        fields
    }

    /// Unhooks, unregisters and waits for the thread.
    pub fn stop(mut self) {
        self.quit();
    }

    fn quit(&mut self) {
        if let Some(thread) = self.thread.take() {
            message::quit(self.thread_id, thread);
        }
    }
}

impl Drop for InputWatch {
    fn drop(&mut self) {
        self.quit();
    }
}

/// What the hooks on the input thread keep between events.
struct HookState {
    clock: RecordingClock,
    shared: Arc<Shared>,
    sender: Sender<UserCommand>,
    activity: ActivityTracker,
    escape: Option<EscapeTracker>,
}

impl HookState {
    fn input(&mut self, t_us: u64) {
        self.shared.last_input.fetch_max(t_us + 1, Ordering::AcqRel);
        if self.activity.input(t_us) {
            let _ = self.sender.send(UserCommand::Active { t_us });
        }
    }
}

thread_local! {
    static HOOK: RefCell<Option<HookState>> = const { RefCell::new(None) };
}

fn run(
    hotkeys: &[(HotkeyAction, Hotkey)],
    hook: HookState,
    shared: &Shared,
    started: &std::sync::mpsc::SyncSender<Result<u32, String>>,
) {
    let (window, instance) = match create() {
        Ok(created) => created,
        Err(error) => {
            let _ = started.send(Err(format!("the input window did not open: {error}")));
            return;
        }
    };
    let clock = hook.clock.clone();
    let sender = hook.sender.clone();
    let mut states = Vec::new();
    for &(action, hotkey) in hotkeys {
        let id = match action {
            HotkeyAction::Mark => MARK_ID,
            HotkeyAction::Stop => STOP_ID,
        };
        let modifiers = HOT_KEY_MODIFIERS(hotkey.modifiers) | MOD_NOREPEAT;
        // SAFETY: the window belongs to this thread; the hotkey is unregistered below.
        let registered =
            unsafe { RegisterHotKey(Some(window), id, modifiers, u32::from(hotkey.key)) };
        let error = registered.err().map(|error| {
            let _ = sender.send(UserCommand::HotkeyFailed {
                action,
                keys: hotkey.to_string(),
                t_us: clock.now_us(),
            });
            format!("another program may hold it: {}", error.message())
        });
        states.push(HotkeyState {
            action,
            keys: hotkey.to_string(),
            error,
        });
    }
    *shared
        .hotkeys
        .lock()
        .unwrap_or_else(PoisonError::into_inner) = states;
    HOOK.with(|state| *state.borrow_mut() = Some(hook));
    let hooks = hook_input(instance);
    if let Err(error) = &hooks {
        *shared
            .hook_error
            .lock()
            .unwrap_or_else(PoisonError::into_inner) = Some(error.clone());
    }
    let _ = started.send(Ok(message::thread_id()));
    message::run_loop(|message| {
        if message.message != WM_HOTKEY || message.hwnd != window {
            return false;
        }
        let t_us = clock.now_us();
        let command = match i32::try_from(message.wParam.0) {
            Ok(MARK_ID) => UserCommand::Mark { t_us },
            Ok(STOP_ID) => UserCommand::Stop {
                trigger: StopTrigger::Hotkey,
                t_us,
            },
            _ => return true,
        };
        let _ = sender.send(command);
        true
    });
    for hook in hooks.unwrap_or_default() {
        // SAFETY: the hook was set by this thread and is removed once.
        let _ = unsafe { UnhookWindowsHookEx(hook) };
    }
    for id in [MARK_ID, STOP_ID] {
        // SAFETY: unregistering an id that was never registered fails without effect.
        let _ = unsafe { UnregisterHotKey(Some(window), id) };
    }
    HOOK.with(|state| state.borrow_mut().take());
    // SAFETY: the window belongs to this thread.
    let _ = unsafe { DestroyWindow(window) };
}

fn create() -> windows::core::Result<(HWND, HINSTANCE)> {
    let class = w!("freerund-input");
    let instance = message::register_class(class, Some(input_procedure))?;
    // SAFETY: the class is registered with this instance; a message-only window has no
    // surface, and the thread that made it destroys it.
    let window = unsafe {
        CreateWindowExW(
            WINDOW_EX_STYLE(0),
            class,
            w!("freerund input"),
            WINDOW_STYLE(0),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            Some(instance),
            None,
        )
    }?;
    Ok((window, instance))
}

/// Sets the low-level keyboard and mouse hooks on this thread, or removes any set and says
/// why.
fn hook_input(instance: HINSTANCE) -> Result<Vec<HHOOK>, String> {
    let mut hooks = Vec::new();
    for (kind, procedure) in [
        (
            WH_KEYBOARD_LL,
            keyboard_hook as unsafe extern "system" fn(_, _, _) -> _,
        ),
        (WH_MOUSE_LL, mouse_hook),
    ] {
        // SAFETY: the procedure lives for the whole program and runs on this thread, which
        // pumps messages until the hook is removed.
        match unsafe { SetWindowsHookExW(kind, Some(procedure), Some(instance), 0) } {
            Ok(hook) => hooks.push(hook),
            Err(error) => {
                for hook in hooks {
                    // SAFETY: each hook was set above and is removed once.
                    let _ = unsafe { UnhookWindowsHookEx(hook) };
                }
                return Err(format!(
                    "the input hooks could not be set: {}",
                    error.message()
                ));
            }
        }
    }
    Ok(hooks)
}

unsafe extern "system" fn input_procedure(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    // SAFETY: the arguments are the ones Windows passed.
    unsafe { DefWindowProcW(window, message, wparam, lparam) }
}

unsafe extern "system" fn keyboard_hook(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, a low-level keyboard hook's lparam points to a
        // KBDLLHOOKSTRUCT that is valid for this call.
        let event = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        let flags = event.flags.0;
        if !is_injected_key(flags) {
            let virtual_key = event.vkCode;
            HOOK.with(|state| {
                if let Ok(mut state) = state.try_borrow_mut()
                    && let Some(state) = state.as_mut()
                {
                    let t_us = state.clock.now_us();
                    state.input(t_us);
                    let is_up = flags & LLKHF_UP != 0;
                    if let Some(escape) = state.escape.as_mut()
                        && escape.key(virtual_key, is_up, t_us)
                    {
                        let _ = state.sender.send(UserCommand::Stop {
                            trigger: StopTrigger::DoubleEscape,
                            t_us,
                        });
                    }
                }
            });
        }
    }
    // SAFETY: the arguments are the ones Windows passed to this hook.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

unsafe extern "system" fn mouse_hook(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, a low-level mouse hook's lparam points to an MSLLHOOKSTRUCT
        // that is valid for this call.
        let event = unsafe { &*(lparam.0 as *const MSLLHOOKSTRUCT) };
        if !is_injected_mouse(event.flags) {
            HOOK.with(|state| {
                if let Ok(mut state) = state.try_borrow_mut()
                    && let Some(state) = state.as_mut()
                {
                    let t_us = state.clock.now_us();
                    state.input(t_us);
                }
            });
        }
    }
    // SAFETY: the arguments are the ones Windows passed to this hook.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}
