# freerun

A Hermes Agent plugin, in early development, that will let the agent watch and listen to your computer.

When finished, freerun records your screen and the sound of your apps into a short replay buffer, and gives the agent tools to look back over any moment at the frame rate, size and crop it chooses, with the audio of that moment. It can act on the desktop and watch what happens next in one step, watch alongside you while you work, and draw highlights and notes over other windows. The same tools let the agent watch any video file.

Uses include playtesting a game you are building, reviewing a music video, following along with a tutorial, and checking that an app behaves the way it should.

## Status

Early development. The design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Watching video files works today; the rest is not started.

| Part | State |
| --- | --- |
| Watching video files (`freerun_metadata`, `freerun_read`) | Works |
| Playtesting a Godot game from a recorded run (addon and skills) | Works |
| Recording and the replay buffer (Windows): live screen and live audio | Not started |
| Acting on the computer and watching the result | Not started |
| Watching alongside you, overlays, voice | Not started |
| macOS and Linux | Not started |

## Install

Install the plugin from this repository with Hermes, then enable it:

```bash
hermes plugins install georgejieh/freerun
hermes plugins enable freerun
```

To work on the plugin, link a checkout into a separate development Hermes home instead. [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) describes `scripts/dev_link.py`.

The plugin adds two tools and two skills:

- `freerun_metadata` returns the duration, size, frame rate and audio presence of a video file.
- `freerun_read` returns frames and audio from a range of a video file, at the frame rate, size and crop the agent chooses. A read returns at most 50 frames.
- The `freerun:video-review` skill describes how to review a video. The `freerun:playtest` skill describes how to record and review a repeatable run of a Godot game.

## Requirements

- Hermes Agent (tested with 1.0.4) and a model that accepts image input. Sound needs a model that also accepts audio input, such as GPT-6.3 Astra through a ChatGPT sign-in.
- `ffmpeg` and `ffprobe` 5.1 or later on `PATH`. ffmpeg 7.0 or later reads the intra-only video that Godot records (MJPEG) fastest, because it can skip the frames a read does not pick before decoding them.
- Windows 10 version 2004 or later first; macOS and Linux later.

## Contributing

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for setup and commands and [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) for the rules the code follows.

## License

[MIT](LICENSE)
