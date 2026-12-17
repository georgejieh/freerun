# Development

How to set up, check and contribute to freerun. The rules for the code are in [CODE_STANDARD.md](CODE_STANDARD.md) and the design is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Setup

You need Python 3.14 (the version Hermes Agent runs), Git, and ffmpeg on your path or bundled with Hermes. Work on the native daemon also needs Rust through `rustup`.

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

## Contributing a change

1. Branch from `main`: `feat/<topic>`, `fix/<topic>`, `perf/<topic>`, `docs/<topic>`.
2. Keep one logical change per pull request, with its tests and documentation.
3. Run `python scripts/check.py` before pushing.
4. Open a pull request whose title is the commit subject, as a Conventional Commit (see [CODE_STANDARD.md](CODE_STANDARD.md#commits-and-pull-requests)). CI checks the title.
5. The pull request is squash-merged with its title as the subject, so `main` reads as one plain commit per change.

Releases are cut from `main` by release-please: it keeps a release pull request open with the next version and changelog, and merging it tags the release. The workflow opens that pull request with the `RELEASE_PLEASE_TOKEN` secret, a fine-grained token with read and write access to this repository's contents and pull requests, because GitHub runs no workflows on a pull request opened with the workflow's own token. Without the secret it falls back to that token, and the release pull request has no CI run.
