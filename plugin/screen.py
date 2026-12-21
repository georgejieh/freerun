"""Where the frames of a live read lie on the screen, parsed from freerund's `screen` field.

freerund reports the area the recording's target covers on the virtual desktop, where the
primary monitor's top-left corner is (0, 0), and where that area's picture lies in a frame. The
units are physical pixels only when freerund is per-monitor DPI aware. The report is the mapping
at the time of the read (a window is looked up again then), not a record per frame. A frame pixel
maps to the screen pixel `area.x + (frame_x - content_left) * scale_x`, and the same for y.

These are virtual-desktop pixels. computer_use's `coordinate` is in the captured window's own
screenshot pixels, so for a window recording the area's x and y are subtracted first.
"""

from collections.abc import Mapping
from dataclasses import dataclass

AREA_WORDS = {
    "monitor": "the monitor",
    "window_frame": "the window's frame (title bar and borders included, not only its client area)",
}


@dataclass(frozen=True, slots=True)
class ScreenTransform:
    """How a frame pixel maps to a screen pixel.

    `area` is `monitor` or `window_frame`; `x`, `y`, `width` and `height` are its rectangle in
    screen pixels. The area's picture fills the frame rectangle at `content_left`,
    `content_top` of `content_width` by `content_height` frame pixels, and the frame is black
    around it. `scale_x` and `scale_y` are screen pixels per frame pixel.
    """

    area: str
    x: int
    y: int
    width: int
    height: int
    content_left: int
    content_top: int
    content_width: int
    content_height: int
    scale_x: float
    scale_y: float

    def to_screen(self, frame_x: float, frame_y: float) -> tuple[float, float]:
        """The screen pixel that frame pixel (`frame_x`, `frame_y`) shows."""
        return (
            self.x + (frame_x - self.content_left) * self.scale_x,
            self.y + (frame_y - self.content_top) * self.scale_y,
        )


def _whole(fields: Mapping[str, object], name: str) -> int:
    value = fields.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"screen field `{name}` is not a whole number: {value!r}")
    return value


def _number(fields: Mapping[str, object], name: str) -> float:
    value = fields.get(name)
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"screen field `{name}` is not a positive number: {value!r}")
    return float(value)


def parse_screen(value: object) -> ScreenTransform | None:
    """The transform in freerund's `screen` field, or None when it reports none.

    Raises ValueError for a field that is not a transform.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"`screen` is not an object: {value!r}")
    content = value.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("`screen` has no `content` rectangle")
    return ScreenTransform(
        area=str(value.get("area", "")),
        x=_whole(value, "x"),
        y=_whole(value, "y"),
        width=_whole(value, "width"),
        height=_whole(value, "height"),
        content_left=_whole(content, "left"),
        content_top=_whole(content, "top"),
        content_width=_whole(content, "width"),
        content_height=_whole(content, "height"),
        scale_x=_number(value, "scale_x"),
        scale_y=_number(value, "scale_y"),
    )


def screen_line(screen: ScreenTransform) -> str:
    """The header line that maps frame pixels to virtual-desktop pixels.

    The result is not computer_use's `coordinate`, which is in the target window's screenshot.
    """
    what = AREA_WORDS.get(screen.area, screen.area)
    line = (
        f"Frame to screen: the frames show {what} at ({screen.x}, {screen.y}), "
        f"{screen.width}x{screen.height} physical screen pixels, where the primary monitor's "
        f"top-left corner is (0, 0). Screen x = {screen.x} + (frame x - {screen.content_left}) "
        f"* {screen.scale_x:g}; screen y = {screen.y} + (frame y - {screen.content_top}) "
        f"* {screen.scale_y:g}."
    )
    if screen.content_left or screen.content_top:
        right = screen.content_left + screen.content_width
        bottom = screen.content_top + screen.content_height
        line += (
            f" The picture fills frame pixels ({screen.content_left}, {screen.content_top}) to "
            f"({right}, {bottom}); the frame is black around it."
        )
    return line
