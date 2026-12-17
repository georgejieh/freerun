"""The user's freerun settings, read from Hermes's plugin settings."""

import dataclasses
import logging
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Settings:
    """Every setting with its default.

    Sizes are long-edge pixels. `companion_quota_stop` is the share of the Codex allowance at
    which the companion stops, from 0 to 1.
    """

    hot_s: int = 60
    cold_s: int = 1800
    read_size: int = 768
    detail_size: int = 1280
    read_fps: float = 2.0
    max_frames_per_read: int = 60
    daemon_path: str = ""
    excluded_apps: tuple[str, ...] = ()
    companion_quota_stop: float = 0.5

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> Settings:
        """Settings from `raw`; unknown keys are ignored, a wrong type keeps the default."""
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
                    type(field.default).__name__,
                    field.default,
                )
                continue
            values[field.name] = value
        return cls(**values)


def coerce(value: object, default: object) -> object | None:
    """`value` as the type of `default`, or None when it cannot be one."""
    match default:
        case bool():
            return value if isinstance(value, bool) else None
        case int():
            return value if isinstance(value, int) and not isinstance(value, bool) else None
        case float():
            is_number = isinstance(value, int | float) and not isinstance(value, bool)
            return float(value) if is_number else None
        case str():
            return value if isinstance(value, str) else None
        case tuple():
            is_strings = isinstance(value, list | tuple) and all(
                isinstance(item, str) for item in value
            )
            return tuple(value) if is_strings else None
    return None
