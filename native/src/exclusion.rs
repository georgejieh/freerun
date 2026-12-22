//! Excluded apps: the executables whose windows a monitor recording blacks out, and the
//! rectangle arithmetic that turns a window's place on the desktop into the pixels of a picture
//! to black out.
//!
//! The platform finds the windows; these rules are the same on every platform and are tested
//! without a desktop.

use thiserror::Error;

use crate::scale::{Rect, Size};

/// Most apps `excluded_apps` may name.
pub const MAX_EXCLUDED_APPS: usize = 64;
/// Longest app name, in characters, the longest file name Windows allows.
pub const MAX_APP_NAME_CHARS: usize = 255;
/// Most bytes of app names `ExcludedApps::listed` gives.
pub const MAX_LISTED_BYTES: usize = 4_096;
/// Characters a Windows file name cannot hold; `*` and `?` are also wildcards.
const NOT_IN_FILE_NAMES: [char; 9] = ['<', '>', ':', '"', '/', '\\', '|', '?', '*'];

/// Why an `excluded_apps` list was refused.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum ExclusionError {
    /// More names than `MAX_EXCLUDED_APPS`.
    #[error("`excluded_apps` names at most {MAX_EXCLUDED_APPS} apps")]
    TooMany,
    /// A name is empty, too long, holds a folder, or holds a wildcard or another character a
    /// Windows file name cannot hold.
    #[error("`{0}` is not an executable's file name; name the file alone, such as 1Password.exe")]
    NotAFileName(String),
}

/// The executables, by file name, whose windows are left out of recordings. Names compare
/// without regard to case, as Windows compares file names.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ExcludedApps {
    names: Vec<String>,
}

impl ExcludedApps {
    /// The apps `names` lists, each once. A name with a wildcard is refused rather than taken
    /// as a pattern.
    pub fn parse<'a>(names: impl IntoIterator<Item = &'a str>) -> Result<Self, ExclusionError> {
        let mut held: Vec<String> = Vec::new();
        for name in names {
            let trimmed = name.trim();
            let is_file_name = !trimmed.is_empty()
                && trimmed.chars().count() <= MAX_APP_NAME_CHARS
                && !trimmed.ends_with('.')
                && !trimmed
                    .chars()
                    .any(|mark| NOT_IN_FILE_NAMES.contains(&mark) || u32::from(mark) < 32);
            if !is_file_name {
                return Err(ExclusionError::NotAFileName(name.to_string()));
            }
            let lowered = trimmed.to_lowercase();
            if !held.contains(&lowered) {
                held.push(lowered);
            }
            if held.len() > MAX_EXCLUDED_APPS {
                return Err(ExclusionError::TooMany);
            }
        }
        Ok(Self { names: held })
    }

    /// Whether no app is excluded.
    pub fn is_empty(&self) -> bool {
        self.names.is_empty()
    }

    /// The names, in lower case, in the order first given.
    pub fn names(&self) -> &[String] {
        &self.names
    }

    /// The first names, in the order first given, whose UTF-8 bytes add up to at most
    /// `MAX_LISTED_BYTES`, so a report that lists them stays small however long they are.
    pub fn listed(&self) -> &[String] {
        let mut budget = MAX_LISTED_BYTES;
        let count = self
            .names
            .iter()
            .take_while(|name| match budget.checked_sub(name.len()) {
                Some(left) => {
                    budget = left;
                    true
                }
                None => false,
            })
            .count();
        &self.names[..count]
    }

    /// Whether the executable at `image_path` (a full path or a file name) is excluded.
    pub fn contains_image(&self, image_path: &str) -> bool {
        let file_name = image_path.rsplit(['\\', '/']).next().unwrap_or(image_path);
        let lowered = file_name.to_lowercase();
        self.names.contains(&lowered)
    }
}

/// A rectangle on the virtual desktop, in desktop pixels, right and bottom exclusive.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DesktopRect {
    /// Left edge.
    pub left: i32,
    /// Top edge.
    pub top: i32,
    /// Right edge, outside the rectangle.
    pub right: i32,
    /// Bottom edge, outside the rectangle.
    pub bottom: i32,
}

impl DesktopRect {
    /// The part of both rectangles, or `None` when they share no pixel.
    pub fn intersect(self, other: Self) -> Option<Self> {
        let clipped = Self {
            left: self.left.max(other.left),
            top: self.top.max(other.top),
            right: self.right.min(other.right),
            bottom: self.bottom.min(other.bottom),
        };
        (clipped.left < clipped.right && clipped.top < clipped.bottom).then_some(clipped)
    }
}

/// The pixels of a monitor's picture of `picture` size that `window` covers, when the picture
/// shows `monitor` on the desktop: the window clipped to the monitor, moved to the picture's
/// origin and scaled to its size, rounded outward. `None` when the window is off the monitor.
pub fn picture_rect(window: DesktopRect, monitor: DesktopRect, picture: Size) -> Option<Rect> {
    let clipped = window.intersect(monitor)?;
    let monitor_width = i64::from(monitor.right) - i64::from(monitor.left);
    let monitor_height = i64::from(monitor.bottom) - i64::from(monitor.top);
    let scale = |offset: i32, origin: i32, length: u32, extent: i64, is_end: bool| -> u32 {
        let offset = i64::from(offset) - i64::from(origin);
        let numerator = offset * i64::from(length);
        let scaled = if is_end {
            numerator.div_euclid(extent) + i64::from(numerator.rem_euclid(extent) != 0)
        } else {
            numerator.div_euclid(extent)
        };
        u32::try_from(scaled.clamp(0, i64::from(length))).unwrap_or(0)
    };
    let left = scale(
        clipped.left,
        monitor.left,
        picture.width,
        monitor_width,
        false,
    );
    let top = scale(
        clipped.top,
        monitor.top,
        picture.height,
        monitor_height,
        false,
    );
    let right = scale(
        clipped.right,
        monitor.left,
        picture.width,
        monitor_width,
        true,
    );
    let bottom = scale(
        clipped.bottom,
        monitor.top,
        picture.height,
        monitor_height,
        true,
    );
    (right > left && bottom > top).then_some(Rect {
        left,
        top,
        width: right - left,
        height: bottom - top,
    })
}

/// The pixels to black out in a picture of `picture` size that shows `monitor`, for excluded
/// windows whose frames lie at `windows` on the desktop, written to `rects`. When the monitor's
/// place is not known, or its size differs from the picture's, as for a picture taken just
/// before or after a resolution change, where the windows lie in the picture cannot be told,
/// and the whole picture is blacked out.
pub fn blackout_rects(
    windows: &[DesktopRect],
    monitor: Option<DesktopRect>,
    picture: Size,
    rects: &mut Vec<Rect>,
) {
    rects.clear();
    if picture.width == 0 || picture.height == 0 {
        return;
    }
    let agrees = monitor.filter(|monitor| {
        i64::from(monitor.right) - i64::from(monitor.left) == i64::from(picture.width)
            && i64::from(monitor.bottom) - i64::from(monitor.top) == i64::from(picture.height)
    });
    let Some(monitor) = agrees else {
        rects.push(Rect {
            left: 0,
            top: 0,
            width: picture.width,
            height: picture.height,
        });
        return;
    };
    rects.extend(
        windows
            .iter()
            .filter_map(|&window| picture_rect(window, monitor, picture)),
    );
}

/// `rect`, a rectangle of a picture of `source` size, in the pixels of `target`, the rectangle
/// of an output picture the source is scaled into. It is rounded outward, widened by `margin`
/// output pixels on each side, so the scaler's filter carries none of its pixels past the
/// result, aligned outward to multiples of `align` and clipped to `target`.
pub fn map_outward(
    rect: Rect,
    source: Size,
    target: Rect,
    margin: u32,
    align: u32,
) -> Option<Rect> {
    if source.width == 0 || source.height == 0 || rect.width == 0 || rect.height == 0 {
        return None;
    }
    let align = u64::from(align.max(1));
    let axis = |start: u32, length: u32, from: u32, into_start: u32, into_length: u32| {
        let (from, into_length) = (u64::from(from), u64::from(into_length));
        let first = u64::from(start) * into_length / from;
        let last = (u64::from(start) + u64::from(length)) * into_length;
        let last = last.div_ceil(from);
        let first = (u64::from(into_start) + first).saturating_sub(u64::from(margin));
        let last = u64::from(into_start) + last + u64::from(margin);
        let first = (first / align * align).max(u64::from(into_start));
        let last = last
            .div_ceil(align)
            .saturating_mul(align)
            .min(u64::from(into_start) + into_length);
        (first < last).then(|| (first as u32, (last - first) as u32))
    };
    let (left, width) = axis(
        rect.left,
        rect.width,
        source.width,
        target.left,
        target.width,
    )?;
    let (top, height) = axis(
        rect.top,
        rect.height,
        source.height,
        target.top,
        target.height,
    )?;
    Some(Rect {
        left,
        top,
        width,
        height,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn desktop(left: i32, top: i32, right: i32, bottom: i32) -> DesktopRect {
        DesktopRect {
            left,
            top,
            right,
            bottom,
        }
    }

    fn rect(left: u32, top: u32, width: u32, height: u32) -> Rect {
        Rect {
            left,
            top,
            width,
            height,
        }
    }

    #[test]
    fn names_are_file_names_compared_without_case() {
        let apps =
            ExcludedApps::parse(["1Password.exe", "KeePassXC.exe", "1password.EXE"]).unwrap();
        assert_eq!(apps.names(), ["1password.exe", "keepassxc.exe"]);
        assert!(apps.contains_image(r"C:\Program Files\1Password\app\8\1Password.exe"));
        assert!(apps.contains_image("KEEPASSXC.EXE"));
        assert!(!apps.contains_image(r"C:\Windows\explorer.exe"));
        assert!(!apps.contains_image(r"C:\1Password.exe\other.exe"));
    }

    #[test]
    fn paths_and_empty_names_are_refused() {
        for name in ["", "  ", r"C:\apps\a.exe", "apps/a.exe", "c:a.exe", ".."] {
            assert_eq!(
                ExcludedApps::parse([name]),
                Err(ExclusionError::NotAFileName(name.into()))
            );
        }
    }

    #[test]
    fn wildcards_and_characters_no_file_name_holds_are_refused() {
        for name in [
            "*.exe",
            "pass?.exe",
            "a<b.exe",
            "a>b.exe",
            "a\"b.exe",
            "a|b.exe",
            "a\tb.exe",
            "a.exe.",
        ] {
            assert_eq!(
                ExcludedApps::parse([name]),
                Err(ExclusionError::NotAFileName(name.into()))
            );
        }
        assert!(ExcludedApps::parse(["key pass (x86).exe"]).is_ok());
    }

    #[test]
    fn long_lists_are_refused() {
        let many: Vec<String> = (0..=MAX_EXCLUDED_APPS)
            .map(|n| format!("{n}.exe"))
            .collect();
        assert_eq!(
            ExcludedApps::parse(many.iter().map(String::as_str)),
            Err(ExclusionError::TooMany)
        );
        assert!(ExcludedApps::parse([]).unwrap().is_empty());
    }

    #[test]
    fn listed_names_stay_within_their_byte_budget() {
        let short = ExcludedApps::parse(["a.exe", "b.exe"]).unwrap();
        assert_eq!(short.listed(), short.names());
        // Four bytes of UTF-8 each, so every allowed name is about 1 KiB.
        let wide: Vec<String> = (0..MAX_EXCLUDED_APPS)
            .map(|n| format!("{n:02}{}", "\u{1D11E}".repeat(MAX_APP_NAME_CHARS - 2)))
            .collect();
        let apps = ExcludedApps::parse(wide.iter().map(String::as_str)).unwrap();
        let listed = apps.listed();
        let bytes: usize = listed.iter().map(String::len).sum();
        assert!(bytes <= MAX_LISTED_BYTES, "{bytes}");
        assert!(!listed.is_empty() && listed.len() < apps.names().len());
        assert_eq!(listed, &apps.names()[..listed.len()]);
    }

    #[test]
    fn a_window_is_clipped_to_the_monitor_and_moved_to_the_picture() {
        let monitor = desktop(1920, 0, 3840, 1080);
        let picture = Size::new(1920, 1080);
        assert_eq!(
            picture_rect(desktop(2020, 100, 2420, 400), monitor, picture),
            Some(rect(100, 100, 400, 300))
        );
        assert_eq!(
            picture_rect(desktop(1800, -50, 2000, 50), monitor, picture),
            Some(rect(0, 0, 80, 50))
        );
        assert_eq!(
            picture_rect(desktop(3700, 1000, 4000, 1200), monitor, picture),
            Some(rect(1780, 1000, 140, 80))
        );
    }

    #[test]
    fn a_window_off_the_monitor_covers_nothing() {
        let monitor = desktop(0, 0, 1920, 1080);
        let picture = Size::new(1920, 1080);
        assert_eq!(
            picture_rect(desktop(-500, 0, 0, 500), monitor, picture),
            None
        );
        assert_eq!(
            picture_rect(desktop(1920, 0, 2500, 500), monitor, picture),
            None
        );
        assert_eq!(
            picture_rect(desktop(10, 10, 10, 500), monitor, picture),
            None
        );
    }

    #[test]
    fn a_picture_of_another_size_scales_the_window_outward() {
        let monitor = desktop(0, 0, 3840, 2160);
        let picture = Size::new(1920, 1080);
        assert_eq!(
            picture_rect(desktop(101, 101, 301, 303), monitor, picture),
            Some(rect(50, 50, 101, 102))
        );
    }

    #[test]
    fn blackout_maps_each_window_while_the_monitor_matches_the_picture() {
        let windows = [desktop(2020, 100, 2420, 400), desktop(0, 0, 500, 500)];
        let mut rects = Vec::new();
        blackout_rects(
            &windows,
            Some(desktop(1920, 0, 3840, 1080)),
            Size::new(1920, 1080),
            &mut rects,
        );
        assert_eq!(rects, [rect(100, 100, 400, 300)]);
    }

    #[test]
    fn blackout_follows_a_monitor_that_moved() {
        // The monitor moved from the right of the primary to its left; the window moved with
        // it, so the old place would black out nothing.
        let window = [desktop(-1820, 100, -1420, 400)];
        let mut rects = Vec::new();
        blackout_rects(
            &window,
            Some(desktop(1920, 0, 3840, 1080)),
            Size::new(1920, 1080),
            &mut rects,
        );
        assert!(rects.is_empty());
        blackout_rects(
            &window,
            Some(desktop(-1920, 0, 0, 1080)),
            Size::new(1920, 1080),
            &mut rects,
        );
        assert_eq!(rects, [rect(100, 100, 400, 300)]);
    }

    #[test]
    fn blackout_covers_a_picture_whose_size_the_monitor_does_not_have() {
        let window = [desktop(100, 100, 200, 200)];
        let mut rects = Vec::new();
        blackout_rects(
            &window,
            Some(desktop(0, 0, 1920, 1080)),
            Size::new(2560, 1440),
            &mut rects,
        );
        assert_eq!(rects, [rect(0, 0, 2560, 1440)]);
        blackout_rects(&window, None, Size::new(1920, 1080), &mut rects);
        assert_eq!(rects, [rect(0, 0, 1920, 1080)]);
        blackout_rects(&window, None, Size::new(0, 0), &mut rects);
        assert!(rects.is_empty());
    }

    #[test]
    fn mapping_into_the_output_rounds_outward_and_adds_the_margin() {
        let source = Size::new(1920, 1080);
        let output = rect(0, 0, 768, 432);
        // 100..500 of 1920 is 40..200 of 768; 100..400 of 1080 is 40..160 of 432.
        assert_eq!(
            map_outward(rect(100, 100, 400, 300), source, output, 0, 1),
            Some(rect(40, 40, 160, 120))
        );
        assert_eq!(
            map_outward(rect(101, 101, 400, 300), source, output, 0, 1),
            Some(rect(40, 40, 161, 121))
        );
        assert_eq!(
            map_outward(rect(100, 100, 400, 300), source, output, 2, 1),
            Some(rect(38, 38, 164, 124))
        );
    }

    #[test]
    fn mapping_aligns_outward_for_subsampled_chroma() {
        let source = Size::new(768, 432);
        let output = rect(0, 0, 768, 432);
        assert_eq!(
            map_outward(rect(11, 13, 5, 5), source, output, 0, 2),
            Some(rect(10, 12, 6, 6))
        );
    }

    #[test]
    fn mapping_stays_inside_the_fitted_picture() {
        // A 4:3 source fitted into 768x432 fills 576x432 from x = 96.
        let source = Size::new(1440, 1080);
        let target = rect(96, 0, 576, 432);
        assert_eq!(
            map_outward(rect(0, 0, 1440, 1080), source, target, 2, 2),
            Some(target)
        );
        assert_eq!(
            map_outward(rect(720, 540, 720, 540), source, target, 0, 1),
            Some(rect(384, 216, 288, 216))
        );
        assert_eq!(map_outward(rect(0, 0, 0, 10), source, target, 2, 2), None);
    }

    #[test]
    fn a_small_window_still_covers_a_thumbnail_pixel() {
        let source = Size::new(1920, 1080);
        let thumbnail = rect(0, 0, 64, 36);
        assert_eq!(
            map_outward(rect(1000, 500, 4, 4), source, thumbnail, 0, 1),
            Some(rect(33, 16, 1, 1))
        );
    }
}
