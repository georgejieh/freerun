"""The user's freerun settings, read from Hermes's plugin settings."""

import dataclasses
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting with its default. `read_size` is a long edge in pixels.

    `daemon_path` is the freerund binary to run; None leaves the choice to the plugin.
    """

    read_size: int = 768
    read_fps: float = 2.0
    max_frames_per_read: int = 50
    daemon_path: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> Settings:
        """Settings from `raw`; unknown keys are ignored, and an invalid value keeps the default."""
        values: dict[str, object] = {}
        for field in dataclasses.fields(cls):
            if field.name not in raw or raw[field.name] is None:
                continue
            value = coerce(raw[field.name], field.default)
            if value is None:
                wanted = (
                    "path"
                    if field.default is None
                    else f"positive finite {type(field.default).__name__}"
                )
                logger.warning(
                    "freerun setting %s=%r is not a %s; using %r",
                    field.name,
                    raw[field.name],
                    wanted,
                    field.default,
                )
                continue
            values[field.name] = value
        return cls(**values)


def coerce(value: object, default: object) -> object | None:
    """`value` as the type of `default`, else None.

    A setting whose default is None is a path and takes non-empty text. Any other setting takes
    a positive finite number; True and False are not numbers, and an integer too large for a
    float is not finite.
    """
    if default is None:
        return value if isinstance(value, str) and value.strip() else None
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
