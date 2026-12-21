"""Run every check CI runs, in order, stopping at the first failure.

Usage: python scripts/check.py [--fix]

With --fix, formatting and safe lint fixes are applied before checking.
"""

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from text_rules import check_file

ROOT = Path(__file__).resolve().parent.parent
NATIVE_MANIFEST = ROOT / "native" / "Cargo.toml"


@dataclass(frozen=True, slots=True)
class Step:
    """One named command of the check, run in `cwd` (the repository root when None)."""

    name: str
    command: tuple[str, ...]
    cwd: Path | None = None


def tracked_files() -> list[Path]:
    """Files Git tracks or would track, relative to the root."""
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    names = {name for name in listing.decode("utf-8").split("\0") if name}
    return [Path(name) for name in sorted(names) if (ROOT / name).is_file()]


def steps(*, should_fix: bool) -> list[Step]:
    """The commands to run, in order."""
    python = sys.executable
    plan: list[Step] = []
    if should_fix:
        plan += [
            Step("ruff format", (python, "-m", "ruff", "format", ".")),
            Step("ruff fix", (python, "-m", "ruff", "check", "--fix", ".")),
        ]
    plan += [
        Step("ruff format", (python, "-m", "ruff", "format", "--check", ".")),
        Step("ruff lint", (python, "-m", "ruff", "check", ".")),
    ]
    # From the crate's folder, so rustup reads its rust-toolchain.toml.
    native = NATIVE_MANIFEST.parent
    if NATIVE_MANIFEST.exists() and shutil.which("cargo") is not None:
        # The `native` tests run the debug build of freerund, so it is built before pytest.
        plan.append(Step("cargo build", ("cargo", "build"), native))
    plan.append(Step("pytest", (python, "-m", "pytest")))
    if NATIVE_MANIFEST.exists():
        plan += [
            Step("cargo fmt", ("cargo", "fmt", "--check"), native),
            Step(
                "cargo clippy", ("cargo", "clippy", "--all-targets", "--", "-D", "warnings"), native
            ),
            Step("cargo test", ("cargo", "test"), native),
        ]
        if has_cargo_deny():
            plan.append(Step("cargo deny", ("cargo", "deny", "check"), native))
        else:
            print("== cargo deny skipped: cargo-deny is not installed", flush=True)
    return plan


def has_cargo_deny() -> bool:
    """Whether cargo-deny is installed. In CI its absence is an error, not a reason to skip."""
    if shutil.which("cargo-deny") is not None:
        return True
    if os.environ.get("CI"):
        raise SystemExit("cargo-deny is not installed; CI must run `cargo deny check`")
    return False


def check_text_rules() -> bool:
    """Print text-rule problems in tracked files and return whether there were none."""
    is_clean = True
    for path in tracked_files():
        for problem in check_file(ROOT / path):
            print(f"{path.as_posix()}:{problem.line}: {problem.message}")
            is_clean = False
    return is_clean


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fix", action="store_true", help="format and apply safe fixes first")
    args = parser.parse_args(argv)

    print("== text rules", flush=True)
    if not check_text_rules():
        return 1
    for step in steps(should_fix=args.fix):
        print(f"== {step.name}", flush=True)
        if subprocess.run(step.command, cwd=step.cwd or ROOT, check=False).returncode != 0:
            print(f"check failed at: {step.name}", file=sys.stderr)
            return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
