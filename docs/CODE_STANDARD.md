# Code standard

The rules the code in freerun follows. [DEVELOPMENT.md](DEVELOPMENT.md) has the commands, [ARCHITECTURE.md](ARCHITECTURE.md) the design and [GLOSSARY.md](GLOSSARY.md) the meaning of each name used in more than one file.

The checks in the first section run locally and in CI. They catch mistakes a reviewer can miss; they do not replace reading the code. A reviewer checks every section.

## Automated checks

- `python scripts/check.py` runs every check below and exits non-zero on the first failure. CI runs the same script.
- Python: `ruff format --check` and `ruff check` with the rule set in `pyproject.toml` (PEP 8 at 100 columns, Google docstrings, type annotations on every signature, import order, the security and complexity rules).
- Rust, run in `native/`: `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings` (which also refuses `todo!`, `unimplemented!` and `dbg!`), `cargo test` and `cargo deny check` (licences, sources and advisories).
- Text: no tab indentation outside Makefiles and GDScript, no line indented with both tabs and spaces, no trailing whitespace, and no `TODO`, `FIXME` or `XXX` work markers in comments.

## Priorities

1. **Speed on the paths a user waits for.** freerun sits between a person, the screen and an agent, so delay on these paths delays the agent's view of the screen. The paths are a read from the replay buffer, the capture loop, change detection, the overlay, and the round trip between the plugin and the daemon. Each has a budget in [perf.md](perf.md) and a benchmark that measures it.
2. **Maintainability everywhere else.** Code that runs once per tool call or per session is written to be read. It is not made harder to read to save time that no user waits for.
3. **Security and correctness, traded for neither.** Hermes owns credentials, approvals and the sandbox. freerun never reads a credential, never widens what the user approved, and keeps each recording on the machine until the model reads it.

## Where code goes

- **Python** is the plugin: tools, hooks, commands, budgets, provider routing and the companion loop. It decides and coordinates. Work on each pixel or audio sample runs in ffmpeg, the daemon or a standard-library call written in C; a Python loop steps over larger units, such as the 10 ms windows the audio onset finder measures.
- **Rust** is `freerund`, the daemon: capture, encoding, the replay buffer, reads, change detection, the overlay and global hotkeys. Anything that runs per frame or per sample lives here.
- **GDScript** only in the Godot adapter, kept to emitting events; logic stays in Python or Rust.
- No other language without a written reason in the pull request that adds it.
- The plugin uses the Python standard library only. A third-party Python package needs a reason a reviewer accepts, because Hermes resolves every plugin's packages together with its own exact pins.

## Speed

- Measure first. A change is faster only when a row in [perf.md](perf.md) moves, and every row names the benchmark that measures it.
- Pick the data structure for the access pattern: a ring for the replay buffer, a binary search over timestamps, a dictionary built once for any lookup done more than once.
- On a hot path nothing is allocated that can be reused, nothing is copied that can be borrowed, and nothing is built that is not read.
- Work happens once. A frame is scaled when it is captured, not again on every read of it; a read at the size it was stored at decodes the frames it picks and scales nothing.
- Nothing polls. Waiting is on an event, a pipe or a condition with a deadline.
- A path that runs once per session is not made harder to read to make it faster.

## Names

- A name says what the thing holds or does: `frame_width`, not `w`; `is_recording`, not `flag`. Short conventional names (`i`, `x`, `ts` inside a ten-line function) are fine in a small scope.
- **One name, one meaning, everywhere.** A name in [GLOSSARY.md](GLOSSARY.md) means the same thing in Python, Rust, the wire protocol and the docs. Two things that differ do not share a name in different modules: a timestamp in microseconds is `*_us` and one in seconds is `*_s`, and they never trade names.
- Units are in the name when the type does not carry them: `duration_s`, `budget_bytes`, `fps`.
- Booleans read as questions: `is_`, `has_`, `should_`.
- No abbreviations a newcomer has to look up, apart from the universal ones (`id`, `url`, `fps`, `pcm`, `jpeg`).
- Python: modules and functions `snake_case`, classes `PascalCase`, constants `CONSTANT_CASE`, private names with a leading underscore. Rust: the Rust API guidelines.

## Shape

- One module per concern. No `utils`, `helpers`, `common` or `misc`.
- A file stays under about 400 lines and a function under about 50. One that must be longer says why in one line at its top.
- No abstraction until a second concrete use exists: no base class, parameter object or callback with one user, no parameter every caller passes the same value for, no wrapper that only forwards.
- A record passed between functions is a frozen dataclass with slots (Python) or a struct (Rust), not a dictionary read by key or a tuple read by index. JSON from outside is parsed into one at the edge.
- When an approach is replaced, the old path goes in the same change, with its tests and documentation.

## Comments

- Every module, class and public function has a docstring (Python) or doc comment (Rust). A docstring says what the thing does or holds, with units, in one line when one line is enough. It runs to more lines only for behaviour a reader could not guess, such as an ordering rule, a side effect or a limit.
- A docstring is self-contained. It does not cite an issue, a pull request, a discussion or the history of the code. If a reason matters, state the reason.
- Inline comments are rare. They explain a number whose origin is not obvious (`# 48 kHz x 2 channels x 2 bytes`), an operating-system quirk, or code that looks wrong but is right. They do not restate the line below or narrate a change.
- Rust `unsafe` blocks carry a `// SAFETY:` comment saying why the invariant holds.
- Docstrings, comments and documents use plain technical English in the present tense, in full sentences. A word that adds no information, such as an adjective or adverb a sentence works without, is left out.

## Python

- The plugin and everything it imports run on Python 3.11 through 3.14, the versions Hermes supports, so they use no syntax or standard-library call newer than 3.11 (no `type` statements, no `except A, B:` without parentheses, no `math.sumprod`). Annotations are evaluated when the function is defined on 3.11, so an annotation that names a class not yet defined, or subscripts a type that is not generic on 3.11 such as `array.array`, is written as a string. Code follows the Google style guide.
- `from __future__ import annotations` is not used.
- Every signature is annotated on the `def` line. No type comments.
- `logging.getLogger(__name__)` for diagnostics; never `print` outside scripts.
- Exceptions: raise the narrowest built-in or a small freerun class; a tool handler turns them into a tool error the model can read and act on.
- Threads: Hermes runs tools on several threads. Shared state is guarded by a lock or owned by one thread; lazy initialisation uses a lock.
- Only documented Hermes surfaces: `ctx.register_*`, the documented hooks and the modules listed as public. Never assign to a Hermes attribute or private table.

## Rust

- The stable toolchain is pinned in the crate's `rust-toolchain.toml`.
- No `unwrap` or `expect` outside tests and `main`'s startup. Errors are `thiserror` enums at module edges.
- `unsafe` only in the platform modules, each block with its `// SAFETY:` comment.
- No global mutable state. Threads own their data and talk over channels.
- Dependencies are permissively licensed (MIT, Apache-2.0, BSD, Zlib, ISC), checked by `cargo deny`.

## Tests

- Python tests mirror the source: `tests/plugin/test_video_file.py` tests `plugin/video_file.py`. Rust unit tests sit beside the code; integration tests live in the crate's `tests/` folder.
- A test proves one behaviour and its name says which: `test_read_rejects_fps_above_capture_rate`.
- No fixed sleeps. A test that waits names what it waits for and fails with what never came.
- Media fixtures are generated from ffmpeg's test sources with fixed settings. They are small and are not committed.
- Tests never touch the user's Hermes home: they run against a temporary one.
- Randomness takes a seed.

## Commits and pull requests

- Every change reaches `main` through a pull request that CI has passed, squash-merged.
- The pull request title is the commit subject, written as a [Conventional Commit](https://www.conventionalcommits.org/en/v1.0.0/): `feat(read): read frames at the requested rate`. Types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`. The text after the colon is a plain sentence in the imperative, lower case, no full stop.
- The body, when there is one, says why, not what; the diff shows what.
