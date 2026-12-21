# Architecture

freerun is under construction. This document describes the design the code is being built to; the README says which parts work today.

## What it does

freerun gives a Hermes Agent the ability to watch and listen. It records the screen and the sound of the computer into a replay buffer, and gives the agent tools to look back over any stretch of it at the frame rate, size and crop it chooses, with the audio of the same stretch. It can act on the desktop and watch what happens next in one step, watch alongside the user between turns, and draw highlights and notes over other applications. The same read tool works on any video file.

## Why a replay buffer

The models freerun targets through Hermes take media as clips in a request: a batch of images and an audio clip. Live streaming interfaces exist for some models, but not for these. freerun records all the time and lets the model choose what to look at: a read asks for a time range, a frame rate, a size, a crop and whether to include audio, modelled on the `video_read` tool OpenAI defines for its own models. The model gets the moment it asked about, at the detail it asked for, and an idle screen makes no model calls.

## Parts

```
Hermes process                                 freerund (one per signed-in user)
+-------------------------------+   pipe     +----------------------------------+
| plugin (Python, stdlib only)  | <--------> | capture: video, app/system/mic   |
|  tools, hooks, /freerun       |  framed    |   audio on one monotonic clock   |
|  budget, route, companion     |  messages  | replay buffer: hot tier (memory) |
|  video files via ffmpeg       |            |   + cold tier (disk segments)    |
+-------------------------------+            | reads, change scores, timeline   |
                                             | overlay window, global hotkeys   |
                                             +----------------------------------+
```

- **The plugin** is a native Hermes plugin: `plugin.yaml` and `register(ctx)`. It registers the tools, hooks and the `/freerun` command, decides how media reaches the current model, keeps the conversation inside the provider's media limits, and reads video files through ffmpeg. It uses the Python standard library only, so installing it adds nothing to Hermes's environment.
- **freerund** is a Rust program. Everything that runs per frame or per audio sample lives here. It runs as its own process, so a capture fault stays out of the Hermes process. One instance serves all of the user's Hermes processes, so two sessions share one capture.
- **The pipe** is a Windows named pipe in message mode, or a Unix domain socket elsewhere, that only the user can open. Each write is one message and each read returns one message, so the format needs no length prefix. Requests and replies are JSON control messages of at most 64 KiB, each with a request id. A frame or audio reply is a JSON header, then chunk messages of at most 256 KiB of data, each behind a 16-byte binary header that starts with a zero byte so it is never read as JSON, then a JSON trailer; an error reply for the same id can end it in place of the trailer. Frames and audio never pass through a JSON parser. The daemon base64-encodes each JPEG and WAV, so the plugin joins strings and encodes nothing. `plugin/wire.py` and `native/src/wire.rs` implement the format, and both are tested against the same cases in `tests/fixtures/wire/`.

## Finding and attaching to the daemon

Each user has one runtime folder: `%LOCALAPPDATA%\freerun` on Windows, `~/Library/Application Support/freerun` on macOS and `$XDG_RUNTIME_DIR/freerun` on Linux. It holds `daemon.lock` and `daemon.json`.

- **One daemon per user.** `freerund serve --runtime-dir <folder>` takes a lock on `daemon.lock` and holds it while it runs. A second `serve` that finds the lock held exits with code 3. The operating system releases the lock when the process ends, so a killed daemon leaves no stale lock.
- **`daemon.json`** holds the daemon's process id, its pipe name, a random 32-byte key and its protocol version. The pipe name and the key are new on every start. The daemon writes the file readable by the user only and replaces it in one rename, so a client never reads half of it, and deletes it when it exits cleanly.
- **Starting.** The plugin reads `daemon.json` and connects. When no daemon answers there, it starts `freerund serve` detached from the Hermes process, with a minimal environment, and waits for the line `ready`, which the daemon prints once `daemon.json` is in place. When the daemon speaks another protocol version, the plugin asks it to shut down and starts its own build.
- **The attach handshake** runs on every connection before any request. The daemon sends a fresh random nonce. The plugin answers with its own nonce and HMAC-SHA256(key, daemon nonce || plugin nonce). The daemon checks it in constant time and answers HMAC-SHA256(key, plugin nonce || daemon nonce), which the plugin checks the same way. Either side drops the connection on a mismatch, so the daemon serves only processes that can read `daemon.json`, and the plugin sends nothing to a process that took the pipe's name without the key. Fresh nonces on every connection make a recorded answer useless on the next one.
- **The pipe** on Windows admits the current user only, refuses remote clients, and is created with `FILE_FLAG_FIRST_PIPE_INSTANCE`, so the daemon refuses to start if another process owns the name. The plugin opens it allowing the daemon to identify the user but not to act as the user.
- **Requests** share one connection per plugin process. Responses are routed by request id, so `status` and `cancel` are answered while a watch or a read is still running. A non-idempotent request carries a `request_key`; a repeat with the same key gets the first result instead of acting twice. After a lost connection the plugin reconnects within 2 s, starting a new daemon if needed, and repeats only idempotent requests.
- **Stopping.** A plugin sends `release` when it is done. The daemon exits 10 minutes after the last client has released it or disconnected, while it is not recording, or at once on `shutdown`.

## Capture

| | Windows 10 2004 and later | macOS | Linux |
| --- | --- | --- | --- |
| Screen and window | Windows Graphics Capture; DXGI Desktop Duplication for monitors | ScreenCaptureKit | xdg-desktop-portal ScreenCast and PipeWire |
| Application and system audio | WASAPI process loopback and system loopback | ScreenCaptureKit audio | PipeWire |
| Microphone | WASAPI | AVFoundation (ScreenCaptureKit from macOS 15) | PipeWire |
| Hot and cold tier encoding | Media Foundation hardware H.264, software fallback | VideoToolbox | VA-API, software fallback |
| Overlay | Layered click-through window, excluded from freerun's capture | Window excluded through the capture filter | Layer-shell surface where the compositor supports it; it can appear in recordings |

On Windows a window is captured with Windows Graphics Capture, which takes the window's own picture, so windows over it never appear in the frame. A monitor is captured with Windows Graphics Capture where Windows has the setting that asks it to leave out the capture border (build 20348 and later), with DXGI Desktop Duplication on earlier builds, and with duplication on the same monitor when Windows Graphics Capture fails; a rotated monitor uses Windows Graphics Capture only, because duplication delivers its picture unrotated. Capture runs on its own thread at the recording's frame rate, 30 fps by default; when nothing changed since the last tick, the last frame is repeated with a change score of 0. It pauses, with a capture event, while the window is minimised, while the secure desktop (lock screen or UAC prompt) shows, or while the window's app excludes it from capture, so no black frames are recorded in its place. It also pauses when a display change invalidates the capture source, and resumes once capture has reopened it. It ends when the window closes. Capture takes 8-bit BGRA pictures, so HDR content is clipped.

On Windows the hot tier is encoded by the GPU's hardware H.264 encoder through Media Foundation, fed the scaled textures without a copy, with a keyframe forced every 0.5 s of capture time and at most 2 s between keyframes in any case. The encoder is asked for no B-frames, but a hardware encoder may refuse that setting, so the order of its output is checked: a recording whose hardware encoder returns a frame out of capture order switches to the software encoder, which honours the setting, and its encoder status gives the reason `reordered_output`. When no hardware encoder is listed or it refuses a new session, as NVIDIA's does once every session it allows is in use, the system's software encoder takes the frames read back to memory at 15 fps, and the recording's encoder status says why. A recording whose encoder fails in any other way ends with `capture_ended`.

On Windows, audio is captured with WASAPI in shared mode, event driven, by one thread for all of a recording's audio sources, and only the sources in the approved `audio_sources` are opened. Microsoft documents event-driven loopback from Windows 10 version 1703, and process loopback from Windows build 20348. On the Windows 10 19045 test machine, process loopback activated and captured a game's sound; that was observed, not documented. `app` is process loopback of the target process and every process it starts: the process that owns the captured window, or a process given by its id. If process loopback cannot be activated or initialised, starting `app` fails with the HRESULT; `system` is never taken in its place. `system` is loopback of the default output device and `mic` the default input device. freerun places each packet by the performance counter position WASAPI gives it, mapped onto the recording clock the way video frames are, and converts it into its source's ring of 48 kHz stereo 16-bit PCM: float and 16-, 24- and 32-bit integer samples are read, more than two channels are folded into left and right with weights freerun chooses (`native/src/audio/format.rs`), and other rates are resampled by linear interpolation, which keeps the duration. Packets continue each other by sample count while their times stay within 2 ms of where the count puts them; a larger difference, from a gap or from the device's clock drifting against the recording clock, places the packet at its own time. A packet WASAPI flags with a timestamp error continues the one before it by sample count, or is placed at the time it was read when no packet came before it. Process loopback delivers silence while the target has no audio streams, and on the test machine system loopback delivered no packets while no render stream was open, which was observed, not documented. freerun covers both: whenever no packets came, it fills the ring with silence up to 100 ms behind the clock, and packets marked silent become zeros, so the audio stays aligned with the video. When WASAPI flags a packet, other than the first after a stream opens, with a discontinuity in device positions (a stream transition or a timing glitch), freerun reports an `audio_discontinuity` event. When the default device changes, the device is removed or stops working, or the computer wakes from sleep, freerun opens the source again, with an `audio_lost` and an `audio_reopened` event, and retries every second while that fails. When the `app` target exits, freerun ends that source with `audio_ended`. Every 50 ms, the audio every live source holds is mixed to 16 kHz mono and searched for onsets with the detector the plugin uses on video files, ported to Rust, and each onset becomes an `audio_onset` event; `tests/fixtures/onsets/` holds the audio both detectors are tested on.

Every frame is scaled on the GPU to the default read size (768x432) and encoded as H.264 into the hot tier, a ring in memory with a keyframe every 0.5 s. The cold tier holds H.264 segments on disk at 1280x720 with a keyframe every 2 s, and serves reads at a larger size or with a crop. A read from the hot tier picks frames by timestamp, decodes each from the keyframe at or before it, and encodes the JPEGs the model receives at read time; a read at 2 fps or below whose frames fall on keyframes decodes keyframes only. Audio is kept as PCM on the same clock and cut into a WAV per read.

## How media reaches the model

| Route | When | How |
| --- | --- | --- |
| `codex` | The user signs in to Hermes with ChatGPT | Frames and the clip go back in the tool result; Hermes sends images and audio inside tool output to the Codex backend |
| `frames_only` | Another model that accepts images in tool results | Frames only, and the tool result says the audio was left out |
| `unknown` | A session that has sent no request yet, so its provider is not known | As `frames_only` |

## Privacy

Recording starts only with the user's approval, and only from a session a person opened on the same computer: the CLI, TUI, desktop app or an editor through ACP. Messaging chats, API and webhook sessions, scheduled jobs and sessions Hermes starts itself cannot start a recording, and only a conversation's main agent can. Reading a live recording needs the same local session and the conversation's approval; a subagent of that conversation may read it. One Hermes approval prompt covers the screen, windows, audio and the companion for the rest of the conversation. When Hermes is set to approve without asking (YOLO mode, approvals turned off or a saved answer), that setting stands for the answer. An indicator shows while it runs. Recordings stay on the machine and expire. Only the frames and audio of a read leave it, to the model provider the user already chose, and they stay in the Hermes session history like any other attachment. Excluded applications are blacked out before encoding.
