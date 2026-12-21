"""Hotkeys as the settings write them, such as `ctrl+alt+m`, checked as freerund checks them.

A hotkey is `ctrl`, `alt` and `shift` in any combination that holds `ctrl` or `alt`, then one
key: a letter, a digit, F1 to F24 without F12, or one of `NAMED_KEYS`. Parts are joined by `+`;
case and spaces around parts are ignored. Windows keeps F12 for debuggers, so it is refused.
"""

MODIFIERS = ("ctrl", "alt", "shift")
NAMED_KEYS = frozenset(
    {
        "space",
        "enter",
        "tab",
        "backspace",
        "esc",
        "insert",
        "delete",
        "home",
        "end",
        "pageup",
        "pagedown",
        "left",
        "up",
        "right",
        "down",
    }
)
F12 = "F12 cannot be a hotkey: Windows keeps it for debuggers"


def is_key(name: str) -> bool:
    """Whether `name`, in lower case, is a key a hotkey may end with, F12 aside."""
    if len(name) == 1:
        return name.isascii() and name.isalnum()
    if name.startswith("f") and name[1:].isdigit() and not name[1:].startswith("0"):
        return 1 <= int(name[1:]) <= 24
    return name in NAMED_KEYS


def parse_hotkey(text: str) -> str:
    """`text` as a hotkey's canonical text, such as `ctrl+alt+m`; empty text turns it off.

    Raises ValueError with the reason for text that is not a hotkey.
    """
    if not text.strip():
        return ""
    modifiers: set[str] = set()
    keys: list[str] = []
    for part in (part.strip().lower() for part in text.split("+")):
        if part in MODIFIERS:
            if part in modifiers:
                raise ValueError(f"`{part}` is named twice")
            modifiers.add(part)
        elif part == "f12":
            raise ValueError(F12)
        elif is_key(part):
            keys.append(part)
        else:
            raise ValueError(
                f"`{part}` is not a modifier or a key; write ctrl, alt or shift and one letter, "
                "digit, F-key or named key, such as ctrl+alt+m"
            )
    if len(keys) != 1:
        raise ValueError("a hotkey names exactly one key besides its modifiers, such as ctrl+alt+m")
    if not modifiers & {"ctrl", "alt"}:
        raise ValueError("a hotkey needs ctrl or alt, so it never takes a key other programs need")
    return "+".join([*(name for name in MODIFIERS if name in modifiers), keys[0]])
