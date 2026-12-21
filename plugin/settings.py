"""The user's freerun settings, read from Hermes's plugin settings."""

import dataclasses
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

AUDIO_SOURCES = ("app", "system", "mic")


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting with its default. `read_size` is a long edge in pixels.

    `daemon_path` is the freerund binary to run; None leaves the choice to the plugin.
    `capture_fps` is the frame rate a recording captures at, 1 to 60. `screen_audio_sources` and
    `window_audio_sources` are the audio sources `freerun_start` records when the model names
    none, for a monitor and for a window; an empty list records no audio. `guard_screen_search`
    blocks a web search typed into a browser through computer_use while the session has a search
    tool; false turns the guard off.
    """

    read_size: int = 768
    read_fps: float = 2.0
    max_frames_per_read: int = 50
    daemon_path: str | None = None
    capture_fps: int = 30
    screen_audio_sources: tuple[str, ...] = ("system", "mic")
    window_audio_sources: tuple[str, ...] = ("app",)
    guard_screen_search: bool = True

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "Settings":
        """Settings from `raw`; unknown keys are ignored, and an invalid value keeps the default."""
        values: dict[str, object] = {}
        for field in dataclasses.fields(cls):
            if field.name not in raw or raw[field.name] is None:
                continue
            value = coerce(raw[field.name], field.default)
            if value is None:
                logger.warning(
                    "freerun setting %s=%r is not a %s; using %r",
                    field.name,
                    raw[field.name],
                    wanted(field.default),
                    field.default,
                )
                continue
            values[field.name] = value
        return cls(**values)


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
