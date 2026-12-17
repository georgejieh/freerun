"""Tests for the plain-text rules."""

from pathlib import Path

import pytest
from text_rules import check_file, check_text, is_binary

DOC = Path("docs/example.md")


def messages(text: str, path: Path = DOC) -> list[str]:
    return [problem.message for problem in check_text(path, text)]


def test_clean_text_has_no_problems() -> None:
    assert messages("A plain line: with a colon.\n") == []


@pytest.mark.parametrize(("char", "name"), [("\u2014", "em dash"), ("\u2013", "en dash")])
def test_dash_is_reported_by_name(char: str, name: str) -> None:
    assert messages(f"one {char} two\n") == [f"{name}; use a colon, comma or new sentence"]


@pytest.mark.parametrize(
    ("opener", "marker"), [("#", "TODO"), ("//", "FIXME"), ("<!--", "XXX"), ("/*", "TODO")]
)
def test_work_marker_in_a_comment_is_reported(opener: str, marker: str) -> None:
    line = f"{opener} {marker} later\n"
    assert messages(line) == ["work marker in a comment; finish it or remove it"]


def test_marker_named_in_prose_is_allowed() -> None:
    assert messages("No `TODO`, `FIXME` or `XXX` in tracked files.\n") == []


def test_trailing_whitespace_is_reported() -> None:
    assert messages("text \n") == ["trailing whitespace"]


def test_carriage_return_alone_is_not_trailing_whitespace() -> None:
    assert messages("text\r\n") == []


def test_tab_indentation_is_reported_outside_makefiles() -> None:
    assert messages("\tindented\n") == ["tab indentation"]
    assert messages("\tindented\n", Path("Makefile")) == []


def test_missing_final_newline_is_reported_on_the_last_line() -> None:
    problems = check_text(DOC, "one\ntwo")
    assert [(problem.line, problem.message) for problem in problems] == [
        (2, "no newline at end of file")
    ]


def test_problem_prints_as_path_line_message() -> None:
    (problem,) = check_text(DOC, "x \n")
    assert str(problem) == "docs/example.md:1: trailing whitespace"


def test_nul_byte_marks_a_file_binary() -> None:
    assert is_binary(b"PNG\0data")
    assert not is_binary(b"plain text")


def test_binary_file_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "frame.jpg"
    path.write_bytes(b"\xff\xd8\0\x14 trailing ")
    assert check_file(path) == []


def test_non_utf8_text_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "latin.txt"
    path.write_bytes(b"caf\xe9\n")
    (problem,) = check_file(path)
    assert problem.message.startswith("not UTF-8")
