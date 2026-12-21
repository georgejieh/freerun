# freerun

A Hermes Agent plugin, in early development, that will let the agent watch and listen to your computer.

When finished, freerun records your screen and the sound of your apps into a short replay buffer, and gives the agent tools to look back over any moment at the frame rate, size and crop it chooses, with the audio of that moment. It can act on the desktop and watch what happens next in one step, watch alongside you while you work, and draw highlights and notes over other windows. The same tools let the agent watch any video file.

Uses include playtesting a game you are building, reviewing a music video, following along with a tutorial, and checking that an app behaves the way it should.

## Status

Early development. The design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Watching video files works today. Recording the screen works on Windows with a `freerund` you build from `native/` and name in the `daemon_path` setting; there is no download of it yet.

| Part | State |
| --- | --- |
| Watching video files (`freerun_metadata`, `freerun_read`) | Works |
| Playtesting a Godot game from a recorded run (addon and skills) | Works |
| Recording and the replay buffer (Windows): live screen and live audio (`freerun_start`, `freerun_read`, `freerun_watch`) | Works with a self-built `freerund` |
| Acting on the computer and watching the result (`freerun_act_and_watch`, with Hermes's `computer_use`) | Implemented and tested against a stand-in `computer_use`; not yet run through real Hermes, its approval and cua-driver |
| Watching alongside you, overlays, voice | Not started |
| macOS and Linux | Not started |

## Install

Install the plugin from this repository with Hermes, then enable it:

```bash
hermes plugins install georgejieh/freerun
hermes plugins enable freerun
```

To work on the plugin, link a checkout into a separate development Hermes home instead. [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) describes `scripts/dev_link.py`.

The plugin adds these tools and two skills:

- `freerun_metadata` returns the duration, size, frame rate and audio presence of a video file, or describes the live recording.
- `freerun_read` returns frames and audio from a range of a video file, at the frame rate, size and crop the agent chooses, or from a range of the live recording. A read returns at most 50 frames.
- `freerun_start` starts recording the screen, a monitor or a window with its sound, after you approve it once in the conversation. `freerun_stop` stops it and `freerun_status` reports on it.
- `freerun_mark` puts a labelled mark on the recording, and `freerun_watch` returns what happens over the next seconds, or until the screen changes or a sound starts.
- `freerun_act_and_watch` runs one action of Hermes's `computer_use` tool, such as a click or a key press, and returns its result with the frames and audio from the moment it started. It does not check that `computer_use` targets the recorded window. If the action succeeds but the read fails, it returns the action's text and the error. Actions the agent runs with `computer_use` itself are put on the recording's timeline too, and an action that takes your pointer and focus is counted, so `freerun_status` says how often that happened (successful actions delivered in the foreground, not observed pointer movement).
- When the latest request freerun could read for a session listed `web_search`, directly or in a recognised Tool Search catalog, a check stops `computer_use` from typing a web search into a browser's address bar or a search engine's box and tells the agent to use `web_search` instead. It recognises the browser and the field from `computer_use`'s earlier results and arguments and from the current call's `app` argument, and allows anything it cannot place, so it can miss. The `guard_screen_search` setting turns it off.
- The `freerun:video-review` skill describes how to review a video. The `freerun:playtest` skill describes how to record and review a repeatable run of a Godot game.

## Requirements

- Hermes Agent (tested with 1.0.4) and a model that accepts image input. Sound needs a model that also accepts audio input, such as GPT-6.3 Astra through a ChatGPT sign-in.
- Python 3.11 or later, as Hermes Agent requires.
- `ffmpeg` and `ffprobe` 5.1 or later on `PATH`. ffmpeg 7.0 or later reads the intra-only video that Godot records (MJPEG) fastest, because it can skip the frames a read does not pick before decoding them.
- Windows 10 version 2004 or later first; macOS and Linux later.

## Contributing

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for setup and commands and [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) for the rules the code follows.

## License

[MIT](LICENSE)
