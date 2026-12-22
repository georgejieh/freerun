"""The target freerund records, from the model's `target` argument.

freerund takes `screen`, `monitor:<n>` and `window:<handle>`. The model may also name a window by
its title, `window:<title>`, which this module looks up among the visible top-level windows.
"""

import ctypes
import ctypes.wintypes
import sys
from dataclasses import dataclass

# Most matching windows an error lists.
MAX_LISTED = 5


@dataclass(frozen=True, slots=True)
class Window:
    """A visible top-level window: its handle and title."""

    handle: int
    title: str


def visible_windows() -> list[Window]:
    """The visible top-level windows that have a title, in z-order. Windows only."""
    if sys.platform != "win32":
        raise ValueError("windows can be found by title on Windows only")
    # A library object of its own, so the argument types set here reach no other caller.
    user32 = ctypes.WinDLL("user32")
    hwnd = ctypes.wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [hwnd]
    user32.GetWindowTextW.argtypes = [hwnd, ctypes.wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [hwnd]
    enum_proc = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, hwnd, ctypes.wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, ctypes.wintypes.LPARAM]
    found: list[Window] = []

    def visit(handle: int | None, _: int) -> bool:
        length = user32.GetWindowTextLengthW(handle)
        if handle and length and user32.IsWindowVisible(handle):
            text = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(handle, text, length + 1)
            found.append(Window(handle, text.value))
        return True

    user32.EnumWindows(enum_proc(visit), 0)
    return found


def is_handle(text: str) -> bool:
    """Whether `text` is a window handle in decimal or `0x` hex."""
    is_hex = text.lower().startswith("0x")
    try:
        int(text[2:] if is_hex else text, 16 if is_hex else 10)
    except ValueError:
        return False
    return True


def resolve_target(target: object) -> tuple[str, bool]:
    """The target to send freerund, and whether it is a window.

    A window named by title becomes `window:<handle>`: the window whose title is `target`'s
    text, ignoring case, or else the one window whose title contains it. Other targets go to
    freerund as given, which checks them. Raises ValueError when no window or more than one
    matches.
    """
    if not isinstance(target, str) or not target.strip():
        raise ValueError(
            f"target must be screen, monitor:<n>, window:<handle> or window:<title>, not {target!r}"
        )
    kind, _, name = target.partition(":")
    if kind != "window" or not name or is_handle(name):
        return target, kind == "window"
    wanted = name.casefold()
    candidates = visible_windows()
    matches = [window for window in candidates if window.title.casefold() == wanted]
    if not matches:
        matches = [window for window in candidates if wanted in window.title.casefold()]
    if len(matches) == 1:
        return f"window:{matches[0].handle}", True
    if not matches:
        raise ValueError(f"no visible window has a title containing {name!r}")
    listed = ", ".join(
        f"{window.title!r} (window:{window.handle:#x})" for window in matches[:MAX_LISTED]
    )
    raise ValueError(
        f"{len(matches)} windows match {name!r}: {listed}. Name one by its handle or full title."
    )
