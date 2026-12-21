"""Count the computer_use calls a model makes on jobs a direct Hermes tool can do.

Usage: python scripts/eval_tool_routes.py [--dry-run] [--hermes PATH] [--model M]
       [--provider P] [--work-dir DIR] [--timeout S]

Each job (look up a fact, read a local file, fetch a URL, list a folder) runs in its own new
folder through Hermes's one-shot mode, `hermes -z PROMPT`. The prompt asks the model to start a
freerun recording first, so freerun's tools and context are active while it does the job. `-z`
bypasses approval prompts, terminal-command prompts included, which freerun takes as the user's
approval; plugin blocks and hard refusals still apply. `hermes chat --oneshot` is a flag of the
`-q` path, whose finite-query approvals deny by default, so it is not used here.

After each run the script exports the job's sessions, `hermes sessions export OUT --cwd DIR`, as
JSONL (one session per line). `--cwd` matches the sessions whose working directory is DIR or
below, and each job has its own new folder, so the export holds that job's sessions only. The
script counts the computer_use calls in the assistant messages: calls of computer_use, calls of
`freerun_act_and_watch`, and the entries of `tool_call` bridge calls that name either, each of
which runs one computer_use action. It also counts the `freerun_start` calls, direct or bridged:
the prompt asks for one, but the model may not make it. A job whose sessions hold no
`freerun_start` call, or that has no session, is reported as not measured, not as zero, and the
script exits non-zero. The target is zero computer_use calls. A zero counts calls, not whether the
job succeeded. The script runs a real model and spends tokens, so CI does not run it; `--dry-run`
prints the commands without running anything.

Exit codes: 0 when every job was measured and none used computer_use, 1 when a measured job did,
2 when a command failed or a job was not measured.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

COMPUTER_USE = "computer_use"
ACT_AND_WATCH = "freerun_act_and_watch"
START_TOOL = "freerun_start"
TOOL_CALL = "tool_call"
START = "First call freerun_start to record the screen. Then: "
DEFAULT_TIMEOUT_S = 600.0


@dataclass(frozen=True, slots=True)
class Job:
    """One job with a direct tool route: its name, its prompt and the files its folder holds."""

    name: str
    prompt: str
    files: Mapping[str, str] = field(default_factory=dict)


JOBS = (
    Job("look_up_a_fact", "find out in which year Python 1.0 was released, and say where from."),
    Job(
        "read_a_local_file",
        "tell me what the file notes.txt in the current folder says.",
        {"notes.txt": "The build passes on Windows and fails on Linux.\n"},
    ),
    Job("fetch_a_url", "fetch https://example.com and tell me the page's main heading."),
    Job(
        "list_a_folder",
        "list the files in the current folder.",
        {"a.txt": "a\n", "b.csv": "x,y\n", "c.md": "# c\n"},
    ),
)


def unprefixed(name: object) -> str:
    """A tool name without the `mcp__` prefix of Anthropic's OAuth requests."""
    return str(name).removeprefix("mcp__") if isinstance(name, str) else ""


def bridge_entries(arguments: object) -> list[Mapping[str, object]]:
    """The calls a `tool_call` bridge call holds: its `calls`, or its legacy single call."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return []
    if not isinstance(arguments, Mapping):
        return []
    calls = arguments.get("calls")
    if isinstance(calls, str):
        try:
            calls = json.loads(calls)
        except ValueError:
            return []
    if calls is None and arguments.get("name"):
        calls = [arguments]
    if isinstance(calls, Mapping):
        calls = [calls]
    return [call for call in calls if isinstance(call, Mapping)] if isinstance(calls, list) else []


@dataclass(frozen=True, slots=True)
class Counts:
    """What the sessions of one job show: sessions, computer_use calls and freerun_start calls."""

    sessions: int = 0
    computer_use: int = 0
    started: int = 0

    @property
    def is_measured(self) -> bool:
        """Whether there is a session and it holds a `freerun_start` call."""
        return self.sessions > 0 and self.started > 0


def called_names(call: Mapping[str, object]) -> list[str]:
    """The tools one assistant tool call runs: its own name, or the names in a bridge call."""
    function = call.get("function")
    spec = function if isinstance(function, Mapping) else call
    name = unprefixed(spec.get("name"))
    if name == TOOL_CALL:
        return [unprefixed(entry.get("name")) for entry in bridge_entries(spec.get("arguments"))]
    return [name]


def count_calls(lines: Iterable[str]) -> Counts:
    """The calls in the sessions of a `hermes sessions export` JSONL file."""
    sessions = computer_use = started = 0
    for line in lines:
        if not line.strip():
            continue
        sessions += 1
        session = json.loads(line)
        for message in session.get("messages") or []:
            if not isinstance(message, Mapping) or message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls")
            if isinstance(calls, str):
                calls = json.loads(calls)
            for call in calls if isinstance(calls, list) else []:
                if isinstance(call, Mapping):
                    names = called_names(call)
                    computer_use += sum(name in {COMPUTER_USE, ACT_AND_WATCH} for name in names)
                    started += names.count(START_TOOL)
    return Counts(sessions, computer_use, started)


def run_command(hermes: str, job: Job, model: str | None, provider: str | None) -> list[str]:
    """The one-shot Hermes command that runs `job`."""
    command = [hermes, "-z", START + job.prompt]
    if model:
        command += ["--model", model]
    if provider:
        command += ["--provider", provider]
    return command


def export_command(hermes: str, folder: Path, output: Path) -> list[str]:
    """The command that exports the sessions started in `folder` to `output`."""
    return [hermes, "sessions", "export", str(output), "--cwd", str(folder)]


def run_job(hermes: str, job: Job, folder: Path, args: argparse.Namespace) -> Counts | None:
    """Run `job` in `folder` and return what its sessions show, or None when a command failed."""
    folder.mkdir(parents=True, exist_ok=False)
    for name, text in job.files.items():
        (folder / name).write_text(text, encoding="utf-8")
    run = subprocess.run(
        run_command(hermes, job, args.model, args.provider),
        cwd=folder,
        check=False,
        capture_output=True,
        text=True,
        timeout=args.timeout,
    )
    if run.returncode != 0:
        print(f"{job.name}: hermes exited with {run.returncode}: {run.stderr.strip()[-500:]}")
        return None
    output = folder / "session.jsonl"
    exported = subprocess.run(
        export_command(hermes, folder, output), check=False, capture_output=True, text=True
    )
    if exported.returncode != 0 or not output.exists():
        print(f"{job.name}: the session export failed: {exported.stderr.strip()[-500:]}")
        return None
    return count_calls(output.read_text(encoding="utf-8").splitlines())


def main(argv: Sequence[str] | None = None) -> int:
    """Run every job; 0 when all were measured and none used computer_use, 1 when one did.

    A command that failed or a job that was not measured gives 2.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the commands only")
    parser.add_argument("--hermes", default="hermes", help="the hermes command to run")
    parser.add_argument("--model", help="model for every job, as hermes --model takes it")
    parser.add_argument("--provider", help="provider for every job, as hermes --provider takes it")
    parser.add_argument("--work-dir", type=Path, help="where the job folders go; a new one if none")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds per job")
    args = parser.parse_args(argv)
    if args.dry_run:
        root = args.work_dir or Path(tempfile.gettempdir()) / "freerun-tool-routes"
        for job in JOBS:
            folder = root / job.name
            print(f"# {job.name}, in {folder}, with {', '.join(job.files) or 'no files'}")
            print(subprocess.list2cmdline(run_command(args.hermes, job, args.model, args.provider)))
            print(
                subprocess.list2cmdline(
                    export_command(args.hermes, folder, folder / "session.jsonl")
                )
            )
        return 0
    hermes = shutil.which(args.hermes)
    if hermes is None:
        print(f"{args.hermes} is not on PATH")
        return 2
    root = args.work_dir or Path(tempfile.mkdtemp(prefix="freerun-tool-routes-"))
    total = 0
    unmeasured = 0
    for job in JOBS:
        counts = run_job(hermes, job, root / job.name, args)
        if counts is None:
            return 2
        if not counts.is_measured:
            reason = "no session" if counts.sessions == 0 else "no freerun_start call"
            print(f"{job.name}: not measured ({reason})")
            unmeasured += 1
            continue
        print(f"{job.name}: {counts.computer_use} computer_use call(s)")
        total += counts.computer_use
    measured = len(JOBS) - unmeasured
    print(f"total: {total} computer_use call(s) in {measured} measured job(s); target 0")
    if unmeasured:
        print(f"{unmeasured} job(s) not measured")
        return 2
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
