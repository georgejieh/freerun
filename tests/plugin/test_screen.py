"""Tests for mapping the frames of a live read to the screen."""

import pytest
from freerun.plugin.screen import ScreenTransform, parse_screen, screen_line


def wire_screen(**fields: object) -> dict[str, object]:
    """The `screen` field freerund sends for a 1920x1080 monitor at the origin in 768x432 frames."""
    return {
        "area": "monitor", "x": 0, "y": 0, "width": 1920, "height": 1080,
        "content": {"left": 0, "top": 0, "width": 768, "height": 432},
        "scale_x": 2.5, "scale_y": 2.5, **fields,
    }  # fmt: skip


def test_frame_pixels_scale_to_screen_pixels() -> None:
    screen = parse_screen(wire_screen())
    assert screen is not None
    assert screen.to_screen(100, 40) == (250.0, 100.0)
    assert screen.to_screen(768, 432) == (1920.0, 1080.0)
    assert screen_line(screen) == (
        "Frame to screen: the frames show the monitor at (0, 0), 1920x1080 physical screen "
        "pixels, where the primary monitor's top-left corner is (0, 0). Screen x = 0 + (frame x "
        "- 0) * 2.5; screen y = 0 + (frame y - 0) * 2.5."
    )


def test_a_monitor_beside_the_primary_adds_its_origin() -> None:
    screen = parse_screen(wire_screen(x=1920, y=-200))
    assert screen is not None
    assert screen.to_screen(100, 40) == (2170.0, -100.0)
    assert "at (1920, -200)" in screen_line(screen)


def test_a_letterboxed_window_takes_off_its_offset_and_says_where_the_picture_lies() -> None:
    content = {"left": 168, "top": 0, "width": 432, "height": 432}
    window = wire_screen(area="window_frame", x=300, y=200, width=1000, height=1000,
                         content=content, scale_x=1000 / 432, scale_y=1000 / 432)  # fmt: skip
    screen = parse_screen(window)
    assert isinstance(screen, ScreenTransform)
    assert screen.to_screen(168, 0) == (300.0, 200.0)
    x, y = screen.to_screen(600, 432)
    assert (round(x, 6), round(y, 6)) == (1300.0, 1200.0)
    line = screen_line(screen)
    assert "the window's frame (title bar and borders included" in line
    assert "fills frame pixels (168, 0) to (600, 432)" in line


def test_no_screen_is_none_and_a_malformed_one_is_refused() -> None:
    assert parse_screen(None) is None
    for bad in ["monitor", wire_screen(content=None), wire_screen(x=1.5), wire_screen(scale_x=0)]:
        with pytest.raises(ValueError, match="screen"):
            parse_screen(bad)
