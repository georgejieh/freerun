# freerun

A Hermes Agent plugin, in early development, that will let the agent watch and listen to your computer.

When finished, freerun records your screen and the sound of your apps into a short replay buffer, and gives the agent tools to look back over any moment at the frame rate, size and crop it chooses, with the audio of that moment. It can act on the desktop and watch what happens next in one step, watch alongside you while you work, and draw highlights and notes over other windows. The same tools let the agent watch any video file.

Uses include playtesting a game you are building, reviewing a music video, following along with a tutorial, and checking that an app behaves the way it should.

## Status

Early development. There is nothing to install yet. The design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Part | State |
| --- | --- |
| Watching video files | Not started |
| Recording and the replay buffer (Windows) | Not started |
| Acting and watching | Not started |
| Watching alongside you, overlays, voice | Not started |
| macOS and Linux | Not started |

## Requirements

- Hermes Agent with a model that accepts image input. Sound needs a model that also accepts audio input, such as GPT-6.3 Astra through a ChatGPT sign-in.
- Windows 10 version 2004 or later first; macOS and Linux later.

## Contributing

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for setup and commands and [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) for the rules the code follows.

## License

[MIT](LICENSE)
