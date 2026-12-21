//! Where a recording's frames lie on the screen: the area its target covers in screen pixels,
//! and the transform from a frame pixel to a screen pixel.

use serde_json::{Value, json};

use crate::scale::{Rect, Size, fit_rect};

/// What a screen area is the rectangle of.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AreaKind {
    /// A whole monitor (`monitor`).
    Monitor,
    /// A window's frame as the compositor draws it: title bar and borders included, the
    /// invisible resize borders and shadow left out (`window_frame`). This mapping assumes
    /// Windows Graphics Capture takes this rectangle, not the client area; that was checked
    /// only for a borderless test window.
    WindowFrame,
}

impl AreaKind {
    /// The kind's name on the wire.
    pub fn name(self) -> &'static str {
        match self {
            Self::Monitor => "monitor",
            Self::WindowFrame => "window_frame",
        }
    }
}

/// The rectangle a target covers on the virtual desktop. The units are physical screen
/// pixels only when the process is per-monitor DPI aware (see `use_physical_pixels`); scaling
/// other than 100% is untested. The primary monitor's top-left corner is (0, 0); a monitor
/// left of or above it has a negative origin.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ScreenArea {
    /// What the rectangle is of.
    pub kind: AreaKind,
    /// Left edge, in screen pixels.
    pub x: i32,
    /// Top edge, in screen pixels.
    pub y: i32,
    /// Width in screen pixels.
    pub width: u32,
    /// Height in screen pixels.
    pub height: u32,
}

/// How a pixel of a frame maps to the screen:
/// `screen_x = area.x + (frame_x - content.left) * scale_x`, and the same for y.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ScreenTransform {
    /// The area the frames show.
    pub area: ScreenArea,
    /// Where the area's picture lies in the frame; the rest of the frame is black.
    pub content: Rect,
    /// Screen pixels per frame pixel, across.
    pub scale_x: f64,
    /// Screen pixels per frame pixel, down.
    pub scale_y: f64,
}

impl ScreenTransform {
    /// The transform for frames of `frame` size that show `area`, fitted as the scaler fits a
    /// picture: the largest rectangle with the area's aspect, centred.
    pub fn new(area: ScreenArea, frame: Size) -> Self {
        let content = fit_rect(Size::new(area.width, area.height), frame);
        Self {
            area,
            content,
            scale_x: f64::from(area.width) / f64::from(content.width.max(1)),
            scale_y: f64::from(area.height) / f64::from(content.height.max(1)),
        }
    }

    /// The screen pixel that frame pixel (`frame_x`, `frame_y`) shows.
    pub fn to_screen(&self, frame_x: f64, frame_y: f64) -> (f64, f64) {
        (
            f64::from(self.area.x) + (frame_x - f64::from(self.content.left)) * self.scale_x,
            f64::from(self.area.y) + (frame_y - f64::from(self.content.top)) * self.scale_y,
        )
    }

    /// The transform as the wire shows it.
    pub fn to_json(&self) -> Value {
        json!({
            "area": self.area.kind.name(),
            "x": self.area.x,
            "y": self.area.y,
            "width": self.area.width,
            "height": self.area.height,
            "content": {
                "left": self.content.left,
                "top": self.content.top,
                "width": self.content.width,
                "height": self.content.height,
            },
            "scale_x": round_scale(self.scale_x),
            "scale_y": round_scale(self.scale_y),
        })
    }
}

/// A scale rounded to six places, for the wire.
fn round_scale(scale: f64) -> f64 {
    (scale * 1_000_000.0).round() / 1_000_000.0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn monitor(x: i32, y: i32, width: u32, height: u32) -> ScreenArea {
        ScreenArea {
            kind: AreaKind::Monitor,
            x,
            y,
            width,
            height,
        }
    }

    #[test]
    fn a_full_hd_monitor_scales_by_two_and_a_half() {
        let transform = ScreenTransform::new(monitor(0, 0, 1920, 1080), Size::new(768, 432));
        assert_eq!(transform.scale_x, 2.5);
        assert_eq!(transform.scale_y, 2.5);
        assert_eq!(transform.to_screen(0.0, 0.0), (0.0, 0.0));
        assert_eq!(transform.to_screen(768.0, 432.0), (1920.0, 1080.0));
        assert_eq!(transform.to_screen(100.0, 40.0), (250.0, 100.0));
    }

    #[test]
    fn a_second_monitor_adds_its_origin() {
        let right = ScreenTransform::new(monitor(1920, 0, 1920, 1080), Size::new(768, 432));
        assert_eq!(right.to_screen(100.0, 40.0), (2170.0, 100.0));
        let left_above =
            ScreenTransform::new(monitor(-2560, -360, 2560, 1440), Size::new(768, 432));
        assert_eq!(left_above.to_screen(0.0, 0.0), (-2560.0, -360.0));
        let (x, y) = left_above.to_screen(384.0, 216.0);
        assert!(
            (x - -1280.0).abs() < 1e-9 && (y - 360.0).abs() < 1e-9,
            "{x} {y}"
        );
    }

    #[test]
    fn a_resized_window_is_pillarboxed_and_its_offset_is_taken_off() {
        let area = ScreenArea {
            kind: AreaKind::WindowFrame,
            x: 300,
            y: 200,
            width: 1000,
            height: 1000,
        };
        let transform = ScreenTransform::new(area, Size::new(768, 432));
        assert_eq!(
            transform.content,
            Rect {
                left: 168,
                top: 0,
                width: 432,
                height: 432
            }
        );
        assert_eq!(transform.to_screen(168.0, 0.0), (300.0, 200.0));
        let (x, y) = transform.to_screen(600.0, 432.0);
        assert!(
            (x - 1300.0).abs() < 1e-9 && (y - 1200.0).abs() < 1e-9,
            "{x} {y}"
        );
    }

    #[test]
    fn a_thin_window_is_letterboxed() {
        let area = ScreenArea {
            kind: AreaKind::WindowFrame,
            x: 0,
            y: 0,
            width: 2000,
            height: 20,
        };
        let transform = ScreenTransform::new(area, Size::new(768, 64));
        assert_eq!(transform.content.top, 28);
        assert_eq!(transform.content.height, 8);
        assert_eq!(transform.to_screen(0.0, 28.0), (0.0, 0.0));
    }

    #[test]
    fn the_wire_names_the_area_and_rounds_the_scale() {
        let area = ScreenArea {
            kind: AreaKind::WindowFrame,
            x: -5,
            y: 7,
            width: 1001,
            height: 751,
        };
        let json = ScreenTransform::new(area, Size::new(768, 576)).to_json();
        assert_eq!(json["area"], "window_frame");
        assert_eq!(json["x"], -5);
        assert_eq!(json["content"]["width"], 768);
        assert_eq!(json["scale_x"], 1.303385);
    }
}
