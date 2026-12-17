"""The user's freerun settings, read from Hermes's plugin settings."""

import dataclasses
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting with its default. `read_size` is a long edge in pixels."""

    read_size: int = 768
    read_fps: float = 2.0
    max_frames_per_read: int = 50

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> Settings:
        """Settings from `raw`; unknown keys are ignored, and an invalid value keeps the default."""
        values: dict[str, object] = {}
        for field in dataclasses.fields(cls):
            if field.name not in raw or raw[field.name] is None:
                continue
            value = coerce(raw[field.name], field.default)
            if value is None:
                logger.warning(
                    "freerun setting %s=%r is not a positive finite %s; using %r",
                    field.name,
                    raw[field.name],
                    type(field.default).__name__,
                    field.default,
                )
                continue
            values[field.name] = value
        return cls(**values)


def coerce(value: object, default: object) -> object | None:
    """`value` as the type of `default` when it is a positive finite number, else None.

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
