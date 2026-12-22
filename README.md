# freerun

A Hermes Agent plugin, in early development, that will let the agent watch and listen to your computer.

When finished, freerun records your screen and the sound of your apps into a short replay buffer, and gives the agent tools to look back over any moment at the frame rate, size and crop it chooses, with the audio of that moment. It can act on the desktop and watch what happens next in one step, watch alongside you while you work, and draw highlights and notes over other windows. The same tools let the agent watch any video file.

Uses include playtesting a game you are building, reviewing a music video, following along with a tutorial, and checking that an app behaves the way it should.

## Status

Early development. The design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Watching video files works today. Recording the screen works on Windows with `freerund`, the plugin's native daemon, which the plugin downloads from the release of its version, or which you build from `native/` and name in the `daemon_path` setting. See [Downloading freerund](#downloading-freerund).

| Part | State |
| --- | --- |
| Watching video files (`freerun_metadata`, `freerun_read`) | Works |
| Playtesting a Godot game from a recorded run (addon and skills) | Works |
| Recording and the replay buffer (Windows): live screen and live audio (`freerun_start`, `freerun_read`, `freerun_watch`) | Works with a self-built `freerund`; the download needs a published release |
| Acting on the computer and watching the result (`freerun_act_and_watch`, with Hermes's `computer_use`) | Implemented and tested against a stand-in `computer_use`; not yet run through real Hermes, its approval and cua-driver |
| While recording (Windows): an indicator left out of captures, mark and stop hotkeys, the time since your last input, excluded apps blacked out, and the `/freerun` command | Works with a self-built `freerund`; tested on one Windows 10 machine |
| Watching alongside you, overlays, voice | Not started |
| macOS and Linux | Not started |

## Install

Install the plugin from this repository with Hermes, then enable it:

```bash
hermes plugins install georgejieh/freerun
hermes plugins enable freerun
```

Hermes loads a plugin when it starts, so after installing or updating freerun, restart Hermes, including the gateway (`hermes gateway restart`) if it runs.

To work on the plugin, link a checkout into a separate development Hermes home instead. [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) describes `scripts/dev_link.py`.

The plugin adds these tools and two skills:

- `freerun_metadata` returns the duration, size, frame rate and audio presence of a video file, or describes the live recording.
- `freerun_read` returns frames and audio from a range of a video file, at the frame rate, size and crop the agent chooses, or from a range of the live recording. A read returns at most 50 frames.
- `freerun_start` starts recording the screen, a monitor or a window with its sound, after you approve it once in the conversation. That conversation owns the recording: only it, or its subagents, can stop the recording with `freerun_stop`, and the recording stops when the conversation ends or the Hermes process that started it exits, crashes or is closed. In the classic CLI, `/resume` and `/branch` do not end the recording; it stops when the CLI exits. If `freerund` does not answer a start or stop, freerun closes its connection to it, which stops the recording unless `freerund` has stopped responding; freerun then says it cannot tell what happened, and tells you to press the stop hotkey and, if the hotkey does nothing, to end `freerund.exe` in Task Manager, which stops the recording. A known limit: a start that hangs inside `freerund`, for example while an audio device does not open, can capture the screen before the stop hotkey and the recording indicator exist, and `freerund` does not see meanwhile that freerun closed the connection. Then only ending `freerund.exe` in Task Manager stops the recording. You can stop it from any conversation with `/freerun stop` or the stop hotkey. When freerun cannot use the `freerund` that is running, for example one of another version, `/freerun stop` says so and cannot stop it; the stop hotkey still stops the recording, and so does closing the Hermes process that started it, and if neither does, ending `freerund.exe` in Task Manager stops it. When the recorded window closes, or capture fails for good, the whole recording ends, its sound included, and what it holds can still be read until it is stopped. Until then `freerun_status` and `/freerun status` say it has ended, and it takes no new actions or marks. While it runs, another conversation cannot start a recording, and its reads work but say that two conversations should not use the screen at once. `freerun_status` reports on the recording.
- `freerun_mark` puts a labelled mark on the recording, and `freerun_watch` returns what happens over the next seconds, or until the screen changes or a sound starts.
- `freerun_act_and_watch` runs one action of Hermes's `computer_use` tool, such as a click or a key press, and returns its result with the frames and audio from the moment it started. It does not check that `computer_use` targets the recorded window. If the action succeeds but the read fails, it returns the action's text and the error. Actions the agent runs with `computer_use` itself are put on the recording's timeline too, and an action that takes your pointer and focus is counted, so `freerun_status` says how often that happened (successful actions delivered in the foreground, not observed pointer movement).
- While freerun records, a `computer_use` action that would take your pointer and focus (foreground delivery) waits until you have not touched the keyboard or mouse for 1 s, for up to 10 s; if you are still busy then, or freerun cannot tell, the agent is told to use background delivery or try later. Background actions never wait. Each wait is on the recording's timeline.
- In a conversation that approved freerun, when the latest request freerun could read for the session listed `web_search`, directly or in a recognised Tool Search catalog, a check stops `computer_use` from typing a web search into a browser's address bar or a search engine's box and tells the agent to use `web_search` instead. It recognises the browser and the field from `computer_use`'s earlier results and arguments and from the current call's `app` argument, and allows anything it cannot place, so it can miss. In other conversations it checks nothing and keeps nothing. The `guard_screen_search` setting turns it off.
- The `/freerun` command takes `start [target]`, `stop`, `mark [label]` and `status`, so you can control a recording yourself, even while the agent is working. `stop` works in any local conversation. The others act only in a conversation where you already approved freerun: Hermes runs a command that `/loop` repeats the same way as one you type, so `/freerun start` cannot be the approval. Approve freerun from the conversation first, by asking the agent to record.
- The `freerun:video-review` skill describes how to review a video. The `freerun:playtest` skill describes how to record and review a repeatable run of a Godot game.

## Downloading freerund

Recording on Windows needs `freerund`. When the `daemon_path` setting is not set, the plugin downloads it the first time a recording tool needs the daemon and no verified copy is cached:

- **What:** `freerund-<version>-<target>.zip`, where `<version>` is the plugin's own version and `<target>` is `x86_64-pc-windows-msvc` or `aarch64-pc-windows-msvc` for the machine's architecture, and the release's `SHA256SUMS` file. The zip holds only `freerund.exe`.
- **From where:** release `v<version>` of `georgejieh/freerun` on GitHub. The download starts at `github.com` and follows redirects only to `release-assets.githubusercontent.com`, GitHub's host for release files. The checks below also ask `api.github.com` and the attestation storage the API names (`tmaproduction.blob.core.windows.net`). Every request is HTTPS and sends none of your credentials; the plugin needs no GitHub sign-in.
- **When:** only when a recording tool has to start the daemon and the cache holds no valid copy. Hooks never start the daemon, so they never download. Once cached, nothing is downloaded again until the plugin's version changes or the cached file stops matching.
- **How it is checked:** the zip's SHA-256 must match its line in `SHA256SUMS`; the zip must hold only `freerund.exe`, with no absolute path, drive letter or `..`; and GitHub must list a build provenance attestation for that SHA-256 that names `.github/workflows/release-please.yml` of this repository on `main`, a GitHub-hosted runner, and the commit the `v<version>` tag names, on the one dependency entry that is this repository's `main` branch. That check trusts GitHub's answer over TLS; it does not check the attestation's signature, so on its own it is weaker than a signature check. When the GitHub CLI (`gh`) is installed in a folder on `PATH` and signed in, the plugin also runs `gh attestation verify`, which checks the signature with the workflow, ref and commit constraints that version of `gh` offers, and refuses the file if it fails. Without `gh`, or with `gh` not signed in, only the API check runs. A file that fails any check is deleted, and the error names the check.
- **Where it is cached:** `%LOCALAPPDATA%\freerun\bin\<version>\freerund.exe`, with `freerund.json` beside it recording its SHA-256. The plugin checks the binary against that record every time it starts the daemon and downloads it again if they differ. The record is a local file, so this check catches a damaged or replaced binary, not one replaced together with its record.
- **How to avoid it:** set `daemon_path` to a `freerund.exe` you built (see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)) or downloaded and checked yourself. With `daemon_path` set, the plugin never downloads. `python scripts/verify_native.py <zip> <SHA256SUMS>` runs the same checks on a zip you downloaded.

## Settings

freerun reads these plugin settings from Hermes. A setting left out takes its default. A value it cannot use, null included, is logged and replaced by the default, with one exception: `excluded_apps`, `screen_audio_sources` and `window_audio_sources` narrow what a recording takes in, and their defaults take in more, so while one of them holds a value freerun cannot use, freerun does not record at all, and `freerun_start` and `/freerun start` say which setting to fix.

| Setting | Default | What it does |
| --- | --- | --- |
| `read_size` | 768 | Long edge of frames in a read, in pixels |
| `read_fps` | 2.0 | Frames per second in a read when the agent does not choose |
| `max_frames_per_read` | 50 | Most frames one read returns |
| `daemon_path` | none | The `freerund` binary to start. When it is not set, the plugin downloads and checks one, as described above |
| `capture_fps` | 30 | Frames per second a recording captures, 1 to 60; a higher value records at 60 |
| `screen_audio_sources`, `window_audio_sources` | `[system, mic]`, `[app]` | Audio a recording of a monitor or a window takes when the agent names none |
| `guard_screen_search` | true | The screen search guard described above |
| `hotkey_mark` | `ctrl+alt+m` | Hotkey that puts a mark labelled `hotkey` on the recording. Empty turns it off |
| `hotkey_stop` | `ctrl+alt+shift+x` | Hotkey that stops the recording. Empty turns it off |
| `stop_on_double_esc` | false | Stop the recording when Esc is pressed twice within 400 ms |
| `excluded_apps` | `[]` | Executable file names, such as `1Password.exe`, compared without case. At most 64 names, of up to 255 characters each and 32 KiB of UTF-8 in all. A name with a folder, a wildcard such as `*` or `?`, or another character a Windows file name cannot hold is refused. Their windows are blacked out in monitor recordings, and a window of theirs cannot be recorded |

A hotkey is `ctrl`, `alt` and `shift` joined by `+` with one key: a letter, a digit, F1 to F24, or `space`, `enter`, `tab`, `backspace`, `esc`, `insert`, `delete`, `home`, `end`, `pageup`, `pagedown`, `left`, `up`, `right` or `down`. It needs `ctrl` or `alt`. F12 is refused, because Windows keeps it for debuggers. When both hotkeys are the same, the mark hotkey is turned off. The hotkeys are registered only while a recording runs; when another program holds one, the recording still starts, and `freerun_status` and the timeline say which hotkey failed.

While a recording runs, a small red dot shows near the bottom-right corner of the recorded monitor, or of the monitor that holds the recorded window; it is an amber ring while capture is paused. It never takes focus, the pointer passes through it, and Windows leaves it out of captures. Where Windows refuses that, captures show it, and `freerun_status` says so.

Excluded apps have limits: a window that opens or is restored from minimised can show for up to 250 ms before it is blacked out; after a display change moves the recorded monitor, the black rectangles can be out of place for up to 250 ms, and after a change of its resolution the whole picture is black for that time; a window's whole rectangle is blacked out even where other windows cover it; windows of a process freerund cannot query, such as some protected or elevated processes, are not found; and a window recording does not black out other apps' windows, because it captures only its own window.

## Requirements

- Hermes Agent (tested with 1.0.4) and a model that accepts image input. Sound needs a model that also accepts audio input, such as GPT-6.3 Astra through a ChatGPT sign-in.
- Python 3.11 or later, as Hermes Agent requires.
- `ffmpeg` and `ffprobe` 5.1 or later on `PATH`. freerun looks for `gh`, `ffmpeg` and `ffprobe` only in the absolute folders `PATH` names, never in the folder Hermes was started in, even when `PATH` names it, and on Windows runs only their `.exe` files. ffmpeg 7.0 or later reads the intra-only video that Godot records (MJPEG) fastest, because it can skip the frames a read does not pick before decoding them.
- Windows 10 version 2004 or later first; macOS and Linux later.

## Contributing

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for setup and commands and [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) for the rules the code follows.

## License

[MIT](LICENSE)
