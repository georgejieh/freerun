"""Tests for reading settings."""

import logging
import math

import pytest
from freerun.plugin.settings import Settings, setting_names


def test_settings_defaults() -> None:
    settings = Settings()
    assert (settings.read_size, settings.read_fps, settings.max_frames_per_read) == (768, 2.0, 50)


def test_settings_read_known_keys() -> None:
    settings = Settings.from_mapping({"read_size": 1024, "read_fps": 5, "max_frames_per_read": 30})
    assert settings.read_size == 1024
    assert settings.read_fps == 5.0
    assert settings.max_frames_per_read == 30


def test_settings_ignore_unknown_and_mistyped_keys(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping(
            {"no_such_key": 1, "read_size": "big", "max_frames_per_read": True, "read_fps": "2"}
        )
    assert settings == Settings()
    assert "read_size" in caplog.text
    assert "max_frames_per_read" in caplog.text


def test_an_explicit_null_is_an_invalid_value_not_the_default(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert Settings.from_mapping({"read_size": None}) == Settings()
    assert "read_size=None is null" in caplog.text
    assert Settings.from_mapping({"daemon_path": None}).capture_refusals == ()


@pytest.mark.parametrize("name", ["excluded_apps", "screen_audio_sources", "window_audio_sources"])
def test_a_null_privacy_setting_refuses_capture(name: str) -> None:
    [reason] = Settings.from_mapping({name: None}).capture_refusals
    assert reason.startswith(f"the setting {name}=None is null")


@pytest.mark.parametrize(
    "name", ["*.exe", "pass?.exe", "a<b.exe", "a>b.exe", 'a"b.exe', "a|b.exe", "a\tb.exe", "a.exe."]
)
def test_excluded_apps_refuse_wildcards_and_characters_no_file_name_holds(name: str) -> None:
    [reason] = Settings.from_mapping({"excluded_apps": [name]}).capture_refusals
    assert "is not an executable's file name" in reason
    assert Settings.from_mapping({"excluded_apps": ["key pass (x86).exe"]}).capture_refusals == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_frames_per_read", 0),
        ("max_frames_per_read", -5),
        ("read_fps", math.nan),
        ("read_fps", math.inf),
        ("read_size", 0),
        ("read_size", 10**400),
        ("read_fps", 10**400),
    ],
)
def test_settings_reject_values_that_are_not_positive_and_finite(
    caplog: pytest.LogCaptureFixture, key: str, value: float
) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping({key: value})
    assert settings == Settings()
    assert f"{key}=" in caplog.text
    assert "positive finite" in caplog.text


def test_settings_read_a_daemon_path_as_text(caplog: pytest.LogCaptureFixture) -> None:
    assert Settings().daemon_path is None
    path = r"C:\tools\freerund.exe"
    assert Settings.from_mapping({"daemon_path": path}).daemon_path == path
    with caplog.at_level(logging.WARNING):
        for value in ("", "  ", 5, True):
            assert Settings.from_mapping({"daemon_path": value}).daemon_path is None
    assert "daemon_path=5 is not a path" in caplog.text


def test_live_settings_defaults() -> None:
    settings = Settings()
    assert settings.capture_fps == 30
    assert settings.screen_audio_sources == ("system", "mic")
    assert settings.window_audio_sources == ("app",)


def test_audio_source_settings_take_lists_of_known_sources(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings.from_mapping(
        {"screen_audio_sources": ["mic", "mic", "system"], "window_audio_sources": []}
    )
    assert settings.screen_audio_sources == ("mic", "system")
    assert settings.window_audio_sources == ()
    with caplog.at_level(logging.WARNING):
        refused = Settings.from_mapping({"screen_audio_sources": ["speakers"]})
    assert "is not a list of app, system, mic" in caplog.text
    [reason] = refused.capture_refusals
    assert (
        reason == "the setting screen_audio_sources=['speakers'] is not a list of app, system, mic"
    )


def test_the_screen_search_guard_is_on_by_default_and_takes_true_or_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert Settings().guard_screen_search is True
    assert Settings.from_mapping({"guard_screen_search": False}).guard_screen_search is False
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping({"guard_screen_search": 0})
    assert settings.guard_screen_search is True
    assert "true or false" in caplog.text


def test_control_settings_defaults() -> None:
    settings = Settings()
    assert settings.hotkey_mark == "ctrl+alt+m"
    assert settings.hotkey_stop == "ctrl+alt+shift+x"
    assert settings.stop_on_double_esc is False
    assert settings.excluded_apps == ()


def test_hotkeys_are_read_in_canonical_form_and_empty_turns_one_off() -> None:
    settings = Settings.from_mapping(
        {"hotkey_mark": " Shift + ALT + F9 ", "hotkey_stop": "", "stop_on_double_esc": True}
    )
    assert settings.hotkey_mark == "alt+shift+f9"
    assert settings.hotkey_stop == ""
    assert settings.stop_on_double_esc is True


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("ctrl+f12", "F12 cannot be a hotkey: Windows keeps it for debuggers"),
        ("shift+m", "needs ctrl or alt"),
        ("ctrl+win+m", "`win` is not a modifier or a key"),
        ("ctrl+alt", "exactly one key"),
        ("ctrl+m+n", "exactly one key"),
        ("ctrl+ctrl+m", "named twice"),
        (5, "not text"),
    ],
)
def test_bad_hotkeys_keep_the_default_and_say_why(
    caplog: pytest.LogCaptureFixture, value: object, reason: str
) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping({"hotkey_stop": value})
    assert settings.hotkey_stop == "ctrl+alt+shift+x"
    assert "hotkey_stop=" in caplog.text
    assert reason in caplog.text


def test_the_same_hotkey_twice_turns_the_mark_hotkey_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        settings = Settings.from_mapping({"hotkey_mark": "ctrl+alt+shift+x"})
    assert (settings.hotkey_mark, settings.hotkey_stop) == ("", "ctrl+alt+shift+x")
    assert "mark hotkey is off" in caplog.text


def test_excluded_apps_are_file_names_in_lower_case_each_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings.from_mapping(
        {"excluded_apps": ["1Password.exe", " KeePassXC.exe", "1password.EXE"]}
    )
    assert settings.excluded_apps == ("1password.exe", "keepassxc.exe")
    with caplog.at_level(logging.WARNING):
        for value in (
            [r"C:\apps\a.exe"],
            ["a/b.exe"],
            [""],
            "a.exe",
            [3],
            [f"{n}.exe" for n in range(65)],
        ):
            refused = Settings.from_mapping({"excluded_apps": value})
            [reason] = refused.capture_refusals
            assert reason.startswith("the setting excluded_apps=")
    assert "excluded_apps=" in caplog.text
    assert "name the file alone" in caplog.text
    assert "freerun will not record until it is fixed" in caplog.text


def test_one_bad_excluded_app_keeps_capture_from_starting_rather_than_dropping_the_list() -> None:
    refused = Settings.from_mapping({"excluded_apps": ["1Password.exe", "C:/apps/x.exe"]})
    [reason] = refused.capture_refusals
    assert "'C:/apps/x.exe' is not an executable's file name" in reason


def test_excluded_apps_too_long_to_send_to_freerund_keep_capture_from_starting() -> None:
    wide = [f"{index:02}{chr(0x1D11E) * 249}.exe" for index in range(64)]
    refused = Settings.from_mapping({"excluded_apps": wide})
    [reason] = refused.capture_refusals
    assert "bytes of UTF-8" in reason
    accepted = Settings.from_mapping({"excluded_apps": wide[:30]})
    assert accepted.capture_refusals == ()
    assert len(accepted.excluded_apps) == 30


@pytest.mark.parametrize(
    "raw",
    [
        {"read_fps": "2"},
        {"hotkey_stop": 5},
        {"guard_screen_search": 0},
        {"window_audio_sources": []},
    ],
)
def test_settings_that_cannot_widen_capture_never_refuse_it(raw: dict[str, object]) -> None:
    assert Settings.from_mapping(raw).capture_refusals == ()


def test_only_the_settings_are_setting_names() -> None:
    assert "capture_refusals" not in setting_names()
    assert {"excluded_apps", "read_size", "daemon_path"} <= set(setting_names())
