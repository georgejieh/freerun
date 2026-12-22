"""The user's freerun settings, read from Hermes's plugin settings."""

import dataclasses
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .hotkeys import parse_hotkey

logger = logging.getLogger(__name__)

AUDIO_SOURCES = ("app", "system", "mic")
# Settings that narrow what a recording takes in. Their defaults take in more, so an invalid
# value keeps capture from starting instead of falling back to the default.
PRIVACY_SETTINGS = frozenset({"excluded_apps", "screen_audio_sources", "window_audio_sources"})
MAX_EXCLUDED_APPS = 64
MAX_APP_NAME_CHARS = 255
# Most bytes of UTF-8 the excluded app names may take, so a `start` that carries them stays well
# under the 64 KiB limit of a control message.
MAX_EXCLUDED_APP_BYTES = 32 * 1024
# Characters a Windows file name cannot hold; `*` and `?` are also wildcards.
NOT_IN_FILE_NAMES = frozenset('<>:"/\\|?*')


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting with its default. `read_size` is a long edge in pixels.

    `daemon_path` is the freerund binary to run; None leaves the choice to the plugin.
    `capture_fps` is the frame rate a recording captures at, 1 to 60. `screen_audio_sources` and
    `window_audio_sources` are the audio sources `freerun_start` records when the model names
    none, for a monitor and for a window; an empty list records no audio. `guard_screen_search`
    blocks a web search typed into a browser through computer_use while the session has a search
    tool; false turns the guard off. `hotkey_mark` and `hotkey_stop` are the global hotkeys that
    mark and stop a recording, in canonical form such as `ctrl+alt+m`; empty turns one off.
    `stop_on_double_esc` lets two Esc presses within 400 ms stop a recording. `excluded_apps`
    are executable file names, in lower case, whose windows a monitor recording blacks out and
    whose windows cannot be recorded.

    `capture_refusals` is not a setting: it holds one line for each privacy setting that was set
    to an invalid value, and capture does not start while it holds any.
    """

    read_size: int = 768
    read_fps: float = 2.0
    max_frames_per_read: int = 50
    daemon_path: str | None = None
    capture_fps: int = 30
    screen_audio_sources: tuple[str, ...] = ("system", "mic")
    window_audio_sources: tuple[str, ...] = ("app",)
    guard_screen_search: bool = True
    hotkey_mark: str = "ctrl+alt+m"
    hotkey_stop: str = "ctrl+alt+shift+x"
    stop_on_double_esc: bool = False
    excluded_apps: tuple[str, ...] = ()
    capture_refusals: tuple[str, ...] = dataclasses.field(
        default=(), metadata={"is_setting": False}
    )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "Settings":
        """Settings from `raw`; unknown keys are ignored, and an invalid value keeps the default.

        Only a setting left out of `raw` takes its default quietly. An explicit null is an
        invalid value, except for `daemon_path`, whose default is null. An invalid value of a
        privacy setting also goes into `capture_refusals`, so capture does not start with a
        default that records more than the user asked. When both hotkeys are the same, the mark
        hotkey is turned off and the stop hotkey kept.
        """
        values: dict[str, object] = {}
        refusals: list[str] = []
        for name in setting_names():
            if name not in raw:
                continue
            default = next(field.default for field in dataclasses.fields(cls) if field.name == name)
            if raw[name] is None and default is None:
                continue
            try:
                values[name] = checked(name, raw[name], default)
            except ValueError as error:
                if name in PRIVACY_SETTINGS:
                    refusals.append(f"the setting {name}={raw[name]!r} {error}")
                    logger.warning(
                        "freerun setting %s=%r %s; freerun will not record until it is fixed",
                        name,
                        raw[name],
                        error,
                    )
                else:
                    logger.warning(
                        "freerun setting %s=%r %s; using %r", name, raw[name], error, default
                    )
        settings = cls(**values, capture_refusals=tuple(refusals))
        if settings.hotkey_mark and settings.hotkey_mark == settings.hotkey_stop:
            logger.warning(
                "freerun settings hotkey_mark and hotkey_stop are both %s; the mark hotkey is off",
                settings.hotkey_mark,
            )
            settings = dataclasses.replace(settings, hotkey_mark="")
        return settings


def setting_names() -> tuple[str, ...]:
    """The names of the user's settings, which Hermes's plugin settings hold."""
    return tuple(
        field.name
        for field in dataclasses.fields(Settings)
        if field.metadata.get("is_setting", True)
    )


def checked(name: str, value: object, default: object) -> object:
    """Setting `name` set to `value`. Raises ValueError saying why it is refused."""
    if value is None:
        raise ValueError("is null; give it a value, or leave it out for the default")
    check = FIELD_CHECKS.get(name)
    if check is not None:
        try:
            return check(value)
        except ValueError as error:
            raise ValueError(f"is refused: {error}") from error
    coerced = coerce(value, default)
    if coerced is None:
        raise ValueError(f"is not a {wanted(default)}")
    return coerced


def hotkey_setting(value: object) -> str:
    """A hotkey setting's canonical text. Raises ValueError with the reason it is refused."""
    if not isinstance(value, str):
        raise ValueError("it is not text such as ctrl+alt+m")
    return parse_hotkey(value)


def app_names(value: object) -> tuple[str, ...]:
    """An `excluded_apps` setting as lower-case file names, each once.

    Raises ValueError for anything but a list of executable file names without folders. A name
    with a wildcard, or another character a Windows file name cannot hold, is refused rather
    than taken as a pattern.
    """
    if not isinstance(value, list | tuple) or not all(isinstance(name, str) for name in value):
        raise ValueError("it is not a list of executable file names such as 1Password.exe")
    names: dict[str, None] = {}
    for name in value:
        trimmed = name.strip()
        is_file_name = (
            trimmed not in {"", ".", ".."}
            and len(trimmed) <= MAX_APP_NAME_CHARS
            and not trimmed.endswith(".")
            and not any(mark in NOT_IN_FILE_NAMES or ord(mark) < 32 for mark in trimmed)
        )
        if not is_file_name:
            raise ValueError(f"{name!r} is not an executable's file name; name the file alone")
        names[trimmed.lower()] = None
    if len(names) > MAX_EXCLUDED_APPS:
        raise ValueError(f"it names more than {MAX_EXCLUDED_APPS} apps")
    size = sum(len(name.encode("utf-8")) for name in names)
    if size > MAX_EXCLUDED_APP_BYTES:
        raise ValueError(
            f"its names take {size} bytes of UTF-8, more than the {MAX_EXCLUDED_APP_BYTES} freerun "
            "can send to freerund"
        )
    return tuple(names)


FIELD_CHECKS: dict[str, Callable[[object], object]] = {
    "hotkey_mark": hotkey_setting,
    "hotkey_stop": hotkey_setting,
    "excluded_apps": app_names,
}


def wanted(default: object) -> str:
    """What a setting with `default` takes, in words."""
    if default is None:
        return "path"
    if isinstance(default, bool):
        return "true or false"
    if isinstance(default, tuple):
        return f"list of {', '.join(AUDIO_SOURCES)}"
    return f"positive finite {type(default).__name__}"


def coerce(value: object, default: object) -> object | None:
    """`value` as the type of `default`, else None.

    A setting whose default is None is a path and takes non-empty text. A setting whose default
    is True or False takes True or False. A setting whose default is a tuple takes a list of audio
    source names, each once, and may be empty. Any other setting takes a positive finite number.
    """
    if default is None:
        return value if isinstance(value, str) and value.strip() else None
    if isinstance(default, bool):
        return value if isinstance(value, bool) else None
    if isinstance(default, tuple):
        is_names = isinstance(value, list | tuple) and all(name in AUDIO_SOURCES for name in value)
        return tuple(dict.fromkeys(value)) if is_names else None
    return positive_number(value, default)


def positive_number(value: object, default: object) -> object | None:
    """`value` as a positive finite number of the type of `default`, else None.

    True and False are not numbers, and an integer too large for a float is not finite.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        is_finite = math.isfinite(value)
    except OverflowError:
        return None
    if not is_finite or value <= 0:
        return None
    if isinstance(default, float):
        return float(value)
    return value if isinstance(value, int) else None
