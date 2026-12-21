# Development

How to set up, check and contribute to freerun. The rules for the code are in [CODE_STANDARD.md](CODE_STANDARD.md) and the design is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Setup

The plugin needs Python 3.11 or later and runs on 3.11 through 3.14, the versions Hermes Agent supports. The development checks run on Python 3.14; CI also runs the tests on 3.11. You need Python 3.14, Git, and ffmpeg 5.1 or later on your path or bundled with Hermes. Work on the native daemon also needs Rust through `rustup` and `cargo-deny` (`cargo install cargo-deny --locked`); `native/rust-toolchain.toml` picks the toolchain, and on Windows that is the MSVC one. Reads of MJPEG and other intra-only video are faster with ffmpeg 7.0 or later, which can drop unpicked frames before decoding them; older versions decode every frame. The H.264 test fixtures, which `scripts/make_fixtures.py` names, need an ffmpeg build with libx264.

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt        # Windows: .venv\Scripts\python
```

With `uv` instead: `uv venv --python 3.14` and `uv pip install -r requirements-dev.txt`.

A plugin without the `daemon_path` setting downloads the freerund of its version from the GitHub release (see the README). A development checkout usually has a version with no release yet, so set `daemon_path` to a build of your own: `cargo build --release` in `native/` writes `native/target/release/freerund.exe`. The release workflow also builds `aarch64-pc-windows-msvc`; building that target needs `rustup target add aarch64-pc-windows-msvc` and the MSVC ARM64 build tools from the Visual Studio installer.

Clone into a folder named `freerun`. The repository root is the plugin package; Hermes installs it under that name and the tests import it under that name.

## Commands

Run them from the repository root.

| Command | What it does |
| --- | --- |
| `python scripts/check.py` | Every check CI runs: formatting, lint, the text rules and the tests, and for the crate in `native/` `cargo build` before the tests (the `native` tests run that debug build of freerund; they are skipped off Windows), then `cargo fmt`, `cargo clippy`, `cargo test` and `cargo deny check`. Without cargo-deny it skips that step with a note, except in CI. Exits non-zero on the first failure |
| `python scripts/check.py --fix` | Formats and applies safe lint fixes first, then checks |
| `python -m pytest` | The Python tests alone |
| `python scripts/make_fixtures.py` | Builds the test videos in `.cache/fixtures/` from ffmpeg's test sources. The tests build them on first use; tests that need ffmpeg are skipped without it, and fail in CI |
| `python scripts/dev_link.py --home DIR` | Links this checkout into the Hermes home `DIR` as the plugin `freerun`; `--remove` takes the link away. Without `--home` it uses `HERMES_HOME`, and without either it stops |
| `python scripts/make_wire_golden.py` | Writes the wire protocol cases in `tests/fixtures/wire/`, which the Python and Rust tests both read. Run it after changing a case; a second run changes nothing |
| `python scripts/verify_native.py ZIP SHA256SUMS` | Runs the plugin's checks on a downloaded freerund zip: its SHA-256 against `SHA256SUMS`, its contents, and its build provenance through GitHub's attestations API, plus `gh attestation verify` when `gh` is installed and signed in. `--version` gives the release when the zip's name does not |
| `cargo test --release -- --ignored --test-threads=1` in `native/` | The Windows tests that need a desktop, a GPU, audio devices and `ffplay` on the path, which `check.py` leaves out. Keep the display on while they run: on the machine they were written on, DXGI Desktop Duplication handed over no frames while the display was off, and the monitor tests failed. `tests/live_controls.rs` checks that the indicator never takes focus and stays out of a monitor recording, that the mark and stop hotkeys act within 200 ms, and that an excluded app's window is black. The hotkey test posts the hotkey message to freerund's input window instead of pressing keys, because Windows delivers a registered hotkey only for keys a person presses or another program sends to the whole desktop |
| `cargo bench --bench capture` in `native/` | The capture rows of [perf.md](perf.md); `-- audio` measures audio capture, and `-- controls` measures recording with the indicator shown and with excluded apps |
| `python scripts/bench_read.py` | Times `freerun_read` on a 1080p file for the file-read row of [perf.md](perf.md) |
| `python scripts/eval_tool_routes.py` | Runs jobs a direct Hermes tool can do through `hermes -z` with freerun recording and counts the `computer_use` calls in their sessions; the target is zero. The count is of calls, not of whether the job succeeded. It runs a real model and spends tokens, so CI does not run it; `--dry-run` prints the commands. `-z` bypasses approval prompts, terminal-command prompts included, while plugin blocks and hard refusals still apply, so run it only on a machine where that is acceptable. A job whose session holds no `freerun_start` call, or that has no session, is reported as not measured and the script exits non-zero |

## Linking into a development Hermes home

Use a Hermes home that is separate from the one you use every day, so a half-finished plugin never loads into your normal sessions:

```bash
python scripts/dev_link.py --home ~/hermes-dev        # or set HERMES_HOME to that folder
HERMES_HOME=~/hermes-dev hermes plugins enable freerun
```

The script has no default home. It stops with a message when neither `--home` nor `HERMES_HOME` is given.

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

Each input has `t_s`, `pressed` and one of `action` (a non-empty input action name), `key` (a key name such as `SPACE`) or `mouse_button` (a positive integer button index, with `position` as `[x, y]`), and never more than one of the three. The addon injects an input on the frame whose recording time is `t_s`: with `--fixed-fps 60`, the frame with index k is at k / 60 s, and the input is injected during that frame. The inputs must be sorted by `t_s`. `seed` seeds the random number generator at start. `quit_after_s` is required and must be a finite number above 0; the game quits after that many seconds of frames. A file that is missing, is not valid JSON or has an invalid script or input prints an error and exits with code 1. Without `--freerun-script` the addon does nothing.

The Godot tests run with `python -m pytest -m godot`. They need Godot 4.7 on `PATH` or named in `FREERUN_GODOT`, and skip without it.

## Contributing a change

1. Branch from `main`: `feat/<topic>`, `fix/<topic>`, `perf/<topic>`, `docs/<topic>`.
2. Keep one logical change per pull request, with its tests and documentation.
3. Run `python scripts/check.py` before pushing.
4. Open a pull request whose title is the commit subject, as a Conventional Commit (see [CODE_STANDARD.md](CODE_STANDARD.md#commits-and-pull-requests)). CI checks the title.
5. The pull request is squash-merged with its title as the subject, so `main` reads as one plain commit per change.

Releases are cut from `main` by release-please: it keeps a release pull request open with the next version and changelog, and merging it tags the release. The workflow opens that pull request with the `RELEASE_PLEASE_TOKEN` secret, a fine-grained token with read and write access to this repository's contents and pull requests, because GitHub runs no workflows on a pull request opened with the workflow's own token. Without the secret it falls back to that token, and the release pull request has no CI run.

When release-please creates a release, the `native` job of the same workflow checks that the run is for the tagged commit, builds freerund in release mode for `x86_64-pc-windows-msvc` and `aarch64-pc-windows-msvc` on a Windows runner, zips each as `freerund-<version>-<target>.zip`, writes `SHA256SUMS`, attests the zips with `actions/attest-build-provenance` and uploads the zips and `SHA256SUMS` to the release. Only that job has the `id-token` and `attestations` permissions. The attestations name the workflow, `refs/heads/main` (the ref that triggered the run, not the tag) and the commit the run is for, which is what the plugin checks before it installs a download. If release-please creates the release in a run for a different commit than the one it tags, the job fails and the release has no freerund assets; re-running that run does not help, because a re-run keeps its commit.
