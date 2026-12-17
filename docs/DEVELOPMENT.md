# Development

How to set up, check and contribute to freerun. The rules for the code are in [CODE_STANDARD.md](CODE_STANDARD.md) and the design is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Setup

You need Python 3.14 (the version Hermes Agent runs), Git, and ffmpeg on your path or bundled with Hermes. Work on the native daemon also needs Rust through `rustup`. Reads of MJPEG and other intra-only video are faster with ffmpeg 7.0 or later, which can drop unpicked frames before decoding them; older versions decode every frame. One test fixture is H.264, so the ffmpeg build needs libx264.

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt        # Windows: .venv\Scripts\python
```

With `uv` instead: `uv venv --python 3.14` and `uv pip install -r requirements-dev.txt`.

Clone into a folder named `freerun`. The repository root is the plugin package; Hermes installs it under that name and the tests import it under that name.

## Commands

Run them from the repository root.

| Command | What it does |
| --- | --- |
| `python scripts/check.py` | Every check CI runs: formatting, lint, the text rules and the tests. Exits non-zero on the first failure |
| `python scripts/check.py --fix` | Formats and applies safe lint fixes first, then checks |
| `python -m pytest` | The Python tests alone |
| `python scripts/make_fixtures.py` | Builds the test videos in `.cache/fixtures/` from ffmpeg's test sources. The tests build them on first use; tests that need ffmpeg are skipped without it, and fail in CI |
| `python scripts/dev_link.py` | Links this checkout into your Hermes home as the plugin `freerun`; `--remove` takes the link away |
| `python scripts/bench_read.py` | Times `freerun_read` on a 1080p file for the file-read row of [perf.md](perf.md) |

## Recording a repeatable run

The Godot addon in `godot/addons/freerun` plays a replay script, so a game records the same run twice, for example before and after a change.

1. Copy `godot/addons/freerun` into the game's `addons` folder and enable it under Project Settings, Plugins. Enabling it adds the autoload `FreerunReplay`.
2. Write a replay script, a JSON file of timed inputs:

   ```json
   {"seed": 7, "quit_after_s": 6.0, "inputs": [
     {"t_s": 1.0, "action": "ui_accept", "pressed": true},
     {"t_s": 2.0, "key": "SPACE", "pressed": true},
     {"t_s": 2.5, "mouse_button": 1, "position": [640, 360], "pressed": true}
   ]}
   ```

3. Record with Godot's Movie Maker mode, passing the script after `--`:

   ```bash
   godot --path <game> --write-movie run.avi --fixed-fps 60 -- --freerun-script inputs.json
   ```

Each input has `t_s`, `pressed` and one of `action` (an input action name), `key` (a key name such as `SPACE`) or `mouse_button` (a button index, with `position` as `[x, y]`). The addon injects an input on the first frame whose elapsed time is at least `t_s`, and it needs the inputs sorted by `t_s`. `seed` seeds the random number generator at start and `quit_after_s` quits the game. A file that is missing, is not valid JSON or has an invalid input prints an error and exits with code 1. Without `--freerun-script` the addon does nothing.

The Godot tests run with `python -m pytest -m godot`. They need Godot 4.7 on `PATH` or named in `FREERUN_GODOT`, and skip without it.

## Contributing a change

1. Branch from `main`: `feat/<topic>`, `fix/<topic>`, `perf/<topic>`, `docs/<topic>`.
2. Keep one logical change per pull request, with its tests and documentation.
3. Run `python scripts/check.py` before pushing.
4. Open a pull request whose title is the commit subject, as a Conventional Commit (see [CODE_STANDARD.md](CODE_STANDARD.md#commits-and-pull-requests)). CI checks the title.
5. The pull request is squash-merged with its title as the subject, so `main` reads as one plain commit per change.

Releases are cut from `main` by release-please: it keeps a release pull request open with the next version and changelog, and merging it tags the release. The workflow opens that pull request with the `RELEASE_PLEASE_TOKEN` secret, a fine-grained token with read and write access to this repository's contents and pull requests, because GitHub runs no workflows on a pull request opened with the workflow's own token. Without the secret it falls back to that token, and the release pull request has no CI run.
