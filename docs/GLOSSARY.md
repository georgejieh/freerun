# Glossary

Each name used in more than one file means one thing in Python, Rust, the wire protocol and the documents. A new shared name is added here in the same change that introduces it. Two different things never share a name.

| Name | Meaning |
| --- | --- |
| `freerund` | The native daemon that captures, buffers, reads and draws. One per signed-in user; plugins attach to it over a local pipe |
| plugin | The Python package Hermes loads (`plugin.yaml` and `register(ctx)`) |
| cache folder | `%LOCALAPPDATA%\freerun\bin\<version>`: the freerund the plugin downloaded and verified for its version, `freerund.exe` with `freerund.json` recording its SHA-256, version and target |
| source | What a read is taken from: `live` (the replay buffer) or a video file path |
| target | What a recording captures: a monitor, a window or an application |
| recording | One continuous capture of one target, from start to stop. Identified by `recording_id` |
| replay buffer | The recent past of the current recording, kept for reads. It has a hot tier and a cold tier |
| hot tier | The newest seconds of the replay buffer (60 by default), held in memory as H.264 at the default read size (768x432, a keyframe every 0.5 s) and PCM audio. A read decodes the frames it picks and encodes them as JPEG |
| cold tier | The older part of the replay buffer, held on disk as H.264 segments at 1280x720 and audio, decoded only when read |
| segment | One fixed-length, keyframe-aligned file of the cold tier |
| access unit | One encoded H.264 picture of the hot tier, with its capture time, whether it is a keyframe and its change score |
| step | One 1/fps slice of a read's range, from the range's start. Its frame is the first access unit in it; a unit up to 1 ms (`STEP_TOLERANCE_US`) before the step's start counts in the step |
| carried change score | The change score a read gives a frame: the sum of the scores of the access units since the read's previous frame, at most 1.0. The first frame carries its own unit's score |
| skipped span | Frames `skip_unchanged` left out of a read one after another, by the capture times of the first and last and their count |
| keyframe | An access unit that decodes without any earlier one. The hot tier holds one every 0.5 s and evicts from one keyframe to the next |
| decode worker | One of a recording's 4 threads that decode the picks of a read and encode them as JPEG. Each owns its H.264 decoder (`FrameDecoder`), made on its thread |
| `DecodePlan` | One frame a hot-tier read picked and the access units a decoder needs for it: the keyframe at or before it, the units between and the picked unit |
| in-flight bytes | Bytes of access units the hot tier has evicted that a read still holds. They count against the hot tier's byte budget |
| frame | One still image with its capture time |
| clip | The audio of one read: one WAV covering the read's time range |
| `ReadRequest` | One read as the plugin holds it: source, time range, frame rate, size, crop, whether it returns frames and whether it returns audio |
| `VideoInfo` | What `ffprobe` reports about a video file: duration (unknown for a file that states none), display size, frame rate and average frame rate, whether it has audio, first timestamp, where its video and audio streams start, rotation and codec |
| `ReadSource` | The video file a read decodes, with its `VideoInfo`, the ffmpeg and ffprobe it runs, ffmpeg's version and the read's deadline |
| `ReadProcesses` | The child processes of one read, shared by its frame and audio reads and stopped together when the read ends |
| `FramePlan` | How the frame process of a read runs: where its input seek lies, whether it drops unpicked packets before decoding, whether its encoder keeps the filters' time base, and the advice its timeout error gives |
| `FrameDecode` | What one frame process of a read returned: the frames it wrote, from the first frame the decoder output, the time of that first frame, the time base of their times, and whether ffmpeg read a packet of the video stream |
| `has_audio` | Whether a video file has an audio stream (`VideoInfo`, and in the `freerun_metadata` result), or whether a read returns a clip (`ReadRequest`) |
| audio source | Where a recording's audio comes from: `app` (process loopback of the target process and the processes it starts), `system` (loopback of the default output device) or `mic` (the default input device). A recording opens only the sources in its approved `audio_sources` list, each in its own ring, and never takes one source in place of another |
| audio event | An event audio reports on the recording's clock: `audio_onset` (a sound begins in the mix of the recording's audio sources), `audio_lost` with the source and a reason (`device_changed`, `device_lost`, `resumed`), `audio_reopened` with the source, `audio_discontinuity` with the source (WASAPI reported a discontinuity in device positions, from a stream transition or a timing glitch), and `audio_ended` with the source (its target process exited) |
| audio onset | A time, in seconds on the source's clock, where a sound begins in the audio of a read. The read header lists them. A sound already present at the start of the read is not an onset |
| read | One request for frames and a clip over a time range, at a frame rate, size and crop. The answer to a read of a video file is a `ReadResult`; the answer to a read of the live recording is a read blob |
| read blob | The blob that answers `read` and `watch`, of type `application/x-freerun-read`: a JSON header on one line, a line feed, then the base64 JPEGs and WAV back to back, each placed by `offset` and `length`. The plugin parses it into a `LiveRead` |
| read slot | One of the 2 reads or watches that may run at once across a daemon. A read keeps its slot until its blob has been sent. A request that finds both taken answers `busy` |
| watch | A read of what happens from the time of the request for `seconds`. With `until_event` it ends 1 s after the first change burst or audio onset, and `ended_by` says why it ended: `end`, `change`, `audio_onset`, `cancelled` or `recording_ended` |
| test pattern | The `test_pattern` target of debug builds: a recording with no capture device whose colour steps every second and whose audio sources hold a tone in odd seconds, for tests through the pipe. Its screen area is a 1536x864 monitor at (-1536, 0) |
| `LiveRequest` | A live `read` or `watch` as the plugin sends it: its wire arguments, whether its start still has to be found, whether frames are wanted, and its notes |
| `TimelineEvent` | One event of an `events` answer, parsed by the plugin: its time, kind and the fields of that kind |
| `capture_fps` | The setting for the frame rate `freerun_start` asks a recording to capture at, 30 by default |
| `guard_screen_search` | The setting that turns the screen search guard on (true, the default) or off |
| screen search guard | The `pre_tool_call` check (`RoutesGuard` in `plugin/routes_guard.py`) that blocks a `computer_use` `type` or `set_value` typing a web search into a browser's address bar or a search engine's box when the latest request freerun could read for the session listed `web_search` directly or in a recognised Tool Search catalog, naming that tool in its message. It runs only in conversations that approved freerun |
| tool route | A way to do a job with a direct Hermes tool (web search, files, terminal, the browser tool) instead of the screen. The order to try is a Hermes tool, then the program's own channel, then the screen |
| offer | The tools the latest model request freerun could read for a session listed, directly or in a recognised Tool Search catalog, as `ToolOffers` in `plugin/offers.py` records them |
| `screen_audio_sources`, `window_audio_sources` | The settings for the audio sources `freerun_start` records when the model names none: `system` and `mic` for a monitor, `app` for a window, by default |
| live tools | `freerun_start`, `freerun_stop`, `freerun_status`, `freerun_mark`, `freerun_watch`, `freerun_act_and_watch`, and `freerun_read` and `freerun_metadata` without a file. `LiveTools` in `plugin/live.py` holds their handlers, and `Acting` in `plugin/act.py` that of `freerun_act_and_watch` |
| acting action | A `computer_use` action that acts on the screen: `click`, `double_click`, `right_click`, `middle_click`, `drag`, `scroll`, `type`, `key`, `set_value` or `focus_app`. The others (`capture`, `wait`, `list_apps`, `list_windows`) only look, wait or list, and are not put on the timeline |
| delivery | How `computer_use` delivered an action's input: `background` (to the target window, leaving the user's pointer and keyboard focus alone) or `foreground` (through the user's pointer and focus), and `bring_to_front` when the window was raised first. An action event carries it in `delivery` and `bring_to_front`. Not to be confused with route |
| `cursor_taken` | The event an acting action delivered in the foreground adds at the action's start. `freerun_status` counts them on the recording (`cursor_taken`) and for the calling session (`cursor_taken_in_session`: this session's foreground actions in the current recording, kept in the plugin process, reset by a new recording or a Hermes restart). They count successful actions classified as foreground, not observed pointer movement |
| owner | The conversation that started the live recording, which freerund keeps as the `owner` text `start` gave. Only the owner, or a subagent or fork of it, stops the recording with `freerun_stop`; `/freerun stop`, a `stop` without an owner and the stop hotkey stop any recording. While one runs, a `start` naming another owner answers `not_owner` |
| owner record | The plugin's record of the recording its Hermes process started (`Ownership` in `plugin/ownership.py`): the exact owner id `start` sent, the conversation and session keys that owner answers to, the recording id and the connection the start went on. It holds only while that connection is open. A start reserves it before it sends `start`, and only an answer from freerund commits it; when a `start` or `stop` gets no answer, the plugin closes the connection, which stops the recording unless freerund has stopped responding, and the record goes with it. An answer that names no recording, or another one, drops it, as after the stop hotkey |
| `outcome_unknown` | The tool error code for a `start` or `stop` freerund gave no answer to. The plugin then closed its connection to freerund, and freerund stops a recording when the connection that started it ends, unless it has stopped responding. The stop hotkey may stop it then; when the hotkey does nothing, as while a start hangs before freerund registered it, ending `freerund.exe` in Task Manager stops the recording. A `start` or `stop` the plugin knows it never sent gets `bad_request`, `daemon_gone` or `timeout` instead |
| `agent_paused` | The event a foreground `computer_use` action adds when it waited for the user to be idle for 1 s before it ran: at the time the wait began, with `duration_us` and `gave_up` (true when the user was still active after 10 s and the call was blocked) |
| screen area | The rectangle a recording's target covers on the virtual desktop, in screen pixels with the primary monitor's top-left corner at (0, 0), physical only when freerund is per-monitor DPI aware: `monitor`, or `window_frame` (a window's frame as the compositor draws it, title bar and borders included, so not its client area; that capture takes the same rectangle is assumed). `ScreenArea` in Rust |
| `screen` | The field of `metadata` and of each read header that maps frame pixels to screen pixels: the screen area, the rectangle the area's picture fills in the frame (`content`) and the screen pixels per frame pixel (`scale_x`, `scale_y`). It is the mapping at the time of the report, not a record per frame, and can be null. It gives virtual-desktop pixels, not the window-relative `coordinate` of `computer_use`. `ScreenTransform` in Rust and Python |
| `started_unix_ms` | When a recording started, in milliseconds since the Unix epoch, in `start` and `metadata` |
| `mark_count` | The number of marks a recording holds, in `metadata`, whose `marks` lists only the 32 latest in time |
| indicator | The dot freerund shows near a corner of the recorded monitor while a recording runs, left out of captures where Windows allows. `status` reports it under `indicator` |
| `hotkey_mark`, `hotkey_stop` | The settings for the global hotkeys that mark and stop the recording, such as `ctrl+alt+m`; empty turns one off. Registered only while a recording runs |
| `stop_on_double_esc` | The setting that lets two Esc presses within 400 ms stop the recording |
| `user_idle_ms` | The time since the user's last keyboard or mouse input that no program injected, in `status` |
| user event | An event of the user's own input: `user_active` (input after at least 1 s without any), `user_stop` with its `trigger` (`hotkey` or `double_esc`), or `hotkey_failed` with the `action` and `keys` that could not be registered |
| `excluded_apps` | The setting that names executables, by file name and without case, whose windows a monitor recording blacks out and whose windows cannot be recorded |
| blackout | Filling the rectangles of excluded apps' windows with black in the scaled picture and its thumbnail, on the GPU before encoding. `capture_blacked_out` on the timeline gives the number of windows when it changes |
| `/freerun` | The slash command for `start`, `stop`, `mark` and `status`. It acts only on an approval the conversation already holds |
| mark | A labelled point in time, set by the user's hotkey or by the model |
| event | One entry on the timeline: a capture event, an audio event, a mark, an action event, `cursor_taken`, a user event or a change burst. `events` lists them in time order |
| timeline | The ordered list of events for a source. For a recording, freerund keeps it in `Timeline`, which capture and audio report to and reads wait on |
| action event | An event the plugin adds with the `event` op around something the agent does: `action_start` or `action_end`, with an optional label and delivery. The `event` op places it now, at `t_us`, or `ago_us` before now |
| change burst | Stored access units with a change score of 0.02 or more, each less than 1 s after the one before, joined into one `change` event with its start, end and peak score |
| `since` | Where a read's range starts instead of `start_us`: `last_mark` (the mark latest in time) or `last_action` (the newest `action_start`) |
| change score | How much a frame differs from the one before, from 0.0 (same) to 1.0 (all different). Computed from the luma of the two frames' thumbnails: a pixel that moved less than 2 counts for nothing, one that moved 64 or more counts fully |
| thumbnail | The 64x36 luma image of a captured frame that its change score is computed from |
| read size | The size frames are captured at for the hot tier: the target's aspect, the long edge 768 px or the target's own when smaller, both sides even |
| repeated frame | A frame capture hands on again because the screen has not changed since the last tick, at the tick's time with a change score of 0, so a recording advances at a steady frame rate |
| encoder status | Which H.264 encoder a recording uses: its kind (`hardware` or `software`), name, frame rate, bitrate, the fallback reason when it is software, and the settings it refused |
| fallback reason | Why a recording encodes in software: `no_hardware_encoder`, `session_limit` (the hardware encoder refused a new session while freerund already held one, so probably every session it allows is in use), `hardware_refused` (with the error code), `not_d3d11_aware` (the hardware encoder does not take Direct3D 11 textures), `reordered_output` (the hardware encoder returned a frame out of capture order, so the recording switched to software after it started) or `forced` |
| capture method | How a target is captured: `wgc` (Windows Graphics Capture) or `dxgi` (DXGI Desktop Duplication) |
| capture event | An event capture reports on the recording's clock: `capture_paused` with a reason (`minimised`, `secure_desktop`, `display_change`, `excluded`), `capture_resumed`, `capture_ended` with a reason (`target_closed`, `source_failed`, `encoder_failed`, `capture_failed`), `capture_resized` with the target's new size, and `capture_excluded` with the number of windows on a monitor that their apps exclude from capture, and `capture_blacked_out` with the number of excluded apps' windows freerun blacks out |
| overlay | The click-through layer freerund draws over other windows: highlights, outlines, arrows and notes |
| anchor | What an overlay item is attached to: a screen rectangle, a UI element or a text match |
| companion | The loop that watches alongside the user between turns and writes notes or overlay items |
| route | How media reaches the model for the current provider: `codex`, `frames_only`, or `unknown` before the session's first request |
| budget | The most one read may return (frames, long edge, audio seconds and base64 bytes), so the read fits in one provider request. Held as `Limits` |
| control message | A JSON object of at most 64 KiB with a request `id`, sent as one pipe message |
| chunk | One pipe message of a blob: a 16-byte binary header (request `id`, `sequence`) and at most 256 KiB of data |
| blob | Bytes sent as a JSON header (`total_bytes`, `chunks`, `content_type`), chunks in sequence and a JSON trailer (`end`, `bytes_sent`, `stopped`) |
| runtime folder | The per-user folder that holds `daemon.lock` and `daemon.json` |
| `daemon.json` | The file in the runtime folder that tells clients the running daemon's process id, pipe name, key and protocol version. Readable by the user only |
| attach handshake | The exchange of nonces and HMAC-SHA256 proofs over the key in `daemon.json` that opens every connection, before any request |
| `request_key` | Text a client sends with a non-idempotent request, so the daemon answers a repeat with the first result instead of acting twice |
| `request_id` | The argument of `cancel`: the id of the pending request on the same connection to end early |
| release | A client's `release` request: it is done with the daemon, which closes the connection and stops counting the client |
| replay script | A JSON file of timed inputs, a seed and a quit time that the Godot addon plays so a run repeats |
| `*_us` | A time in microseconds on the recording's monotonic clock |
| `*_s` | A duration or time in seconds, as the model sees it |
