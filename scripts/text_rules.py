"""Plain-text rules every tracked file follows, independent of its language."""

import re
from dataclasses import dataclass
from pathlib import Path

DASHES = {"\u2013": "en dash", "\u2014": "em dash"}
MARKER_PATTERN = re.compile(r"(#|//|/\*|<!--)\s*(TODO|FIXME|XXX)\b")
TAB_ALLOWED_NAMES = frozenset({"Makefile"})
SNIFF_BYTES = 8192


@dataclass(frozen=True, slots=True)
class Problem:
    """One rule broken at one line of one file."""

    path: Path
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path.as_posix()}:{self.line}: {self.message}"


def is_binary(head: bytes) -> bool:
    """Whether a file's first bytes mark it as binary (a NUL byte, as Git decides)."""
    return b"\0" in head


def check_text(path: Path, text: str) -> list[Problem]:
    """Every text rule broken in `text`, read from `path`."""
    problems: list[Problem] = []
    allows_tabs = path.name in TAB_ALLOWED_NAMES
    lines = text.split("\n")
    for number, line in enumerate(lines, start=1):
        for char, name in DASHES.items():
            if char in line:
                problems.append(
                    Problem(path, number, f"{name}; use a colon, comma or new sentence")
                )
        if MARKER_PATTERN.search(line):
            problems.append(
                Problem(path, number, "work marker in a comment; finish it or remove it")
            )
        if line.rstrip(" \t\r") != line.rstrip("\r"):
            problems.append(Problem(path, number, "trailing whitespace"))
        if not allows_tabs and line.startswith("\t"):
            problems.append(Problem(path, number, "tab indentation"))
    if text and not text.endswith("\n"):
        problems.append(Problem(path, len(lines), "no newline at end of file"))
    return problems


def check_file(path: Path) -> list[Problem]:
    """Every text rule broken in the file at `path`; binary files have none."""
    data = path.read_bytes()
    if is_binary(data[:SNIFF_BYTES]):
        return []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        return [Problem(path, 1, f"not UTF-8 ({error.reason})")]
    return check_text(path, text)
