"""Tests for the guard that sends a web search typed through the screen to a search tool."""

import json

import pytest
from freerun.plugin.consent import Consent
from freerun.plugin.offers import ToolOffers
from freerun.plugin.routes_guard import (
    ADDRESS_BAR,
    SEARCH_BOX,
    Field,
    RoutesGuard,
    Screen,
    browser_of,
    capture_of,
    is_engine_page,
    is_url,
    screen_search,
)
from freerun.plugin.settings import Settings
from live_fakes import LocalTurn, approve

SESSION = "session-1"
CONVERSATION = "conversation-1"
OTHER_SESSION = "session-2"
CLICKED = json.dumps({"ok": True, "action": "click", "verdict": {"decision": "done"}})
FAILED = json.dumps({"ok": False, "action": "click", "error": "no such element"})
WITH_SEARCH = {"tools": [{"name": "computer_use"}, {"name": "web_search"}]}
WITHOUT_SEARCH = {"tools": [{"name": "computer_use"}, {"name": "terminal"}]}
CATALOG = (
    "Search 2 additional tools that are loaded on demand.\n\n"
    "Deferred tool catalog (call schemas via `tool_describe`, invoke via `tool_call`):\n"
    "- web_search: Search the web.\n- web_extract: Extract content from web page URLs."
)
THROUGH_TOOL_SEARCH = {
    "tools": [
        {"name": "computer_use"},
        {"name": "tool_search", "description": CATALOG},
        {"name": "tool_call"},
    ]
}


def capture(app: str, title: str, *elements: tuple[int, str, str]) -> str:
    """A computer_use capture as its JSON text, with `(index, role, label)` elements."""
    return json.dumps({
        "mode": "ax", "width": 1280, "height": 800, "app": app, "window_title": title,
        "elements": [
            {"index": index, "role": role, "label": label, "bounds": [0, 0, 10, 10], "app": app}
            for index, role, label in elements
        ],
        "total_elements": len(elements), "summary": "",
    })  # fmt: skip


CHROME_NEW_TAB = capture(
    "Google Chrome",
    "New Tab - Google Chrome",
    (1, "Edit", "Address and search bar"),
    (2, "Button", "Reload"),
    (3, "Edit", "Search Google or type a URL"),
)
GOOGLE = capture(
    "chrome",
    "Google - Google Chrome",
    (1, "Edit", "Address and search bar"),
    (5, "ComboBox", "Search"),
)
SITE_SEARCH = capture(
    "msedge",
    "Recipes - Example Cooking - Microsoft\u200b Edge",
    (1, "Edit", "Address and search bar"),
    (4, "Edit", "Search recipes"),
)
NOTEPAD = capture("Notepad", "notes.txt - Notepad", (1, "Edit", "Search"), (2, "Document", "Text"))


class Guard:
    """The guard with its own offers table, and a session that ran computer_use calls."""

    def __init__(
        self,
        settings: Settings | None = None,
        request: object = WITH_SEARCH,
        *,
        approved: bool = True,
    ) -> None:
        self.offers = ToolOffers()
        self.offers.record(SESSION, request)
        self.consent = Consent(LocalTurn())
        if approved:
            approve(self.consent, CONVERSATION, SESSION)
        self.guard = RoutesGuard(settings or Settings(), self.offers, self.consent)

    def ran(
        self,
        args: dict[str, object],
        result: object = CLICKED,
        status: str = "ok",
        session_id: str = SESSION,
    ) -> None:
        """The post_tool_call hook for a computer_use call that returned `result`."""
        self.guard.on_post_tool_call(
            tool_name="computer_use", args=args, result=result, status=status,
            session_id=session_id, conversation_id=CONVERSATION if session_id == SESSION else "",
        )  # fmt: skip

    def check(
        self, args: dict[str, object], tool_name: str = "computer_use", session_id: str = SESSION
    ) -> object:
        """What the pre_tool_call hook answers for a call."""
        return self.guard.on_pre_tool_call(tool_name=tool_name, args=args, session_id=session_id)

    def kept(self) -> set[str]:
        """The sessions the guard keeps a target for."""
        return set(self.guard._screens)

    def focus_address_bar(self, page: str = CHROME_NEW_TAB) -> None:
        self.ran({"action": "capture"}, page)
        self.ran({"action": "click", "element": 1})


SEARCH = {"action": "type", "text": "weather in paris tomorrow"}


def test_a_search_typed_into_the_address_bar_is_blocked_naming_the_search_tool() -> None:
    guard = Guard()
    guard.focus_address_bar()
    directive = guard.check(SEARCH)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"
    assert "web_search tool" in directive["message"]
    assert "address bar of Google Chrome" in directive["message"]
    assert "tool_call" not in directive["message"]


def test_without_a_search_tool_the_same_search_is_allowed() -> None:
    guard = Guard(request=WITHOUT_SEARCH)
    guard.focus_address_bar()
    assert guard.check(SEARCH) is None


def test_a_search_tool_offered_through_the_catalog_is_named_with_the_bridge() -> None:
    guard = Guard(request=THROUGH_TOOL_SEARCH)
    guard.focus_address_bar()
    directive = guard.check(SEARCH)
    assert isinstance(directive, dict)
    assert "call it through tool_call" in directive["message"]


@pytest.mark.parametrize(
    "text",
    [
        "https://www.python.org/downloads/",
        "python.org",
        "localhost:8080/admin",
        "about:blank",
        "  docs.python.org/3/library/re.html\n",
        "192.168.1.1",
    ],
)
def test_typing_a_url_is_allowed(text: str) -> None:
    guard = Guard()
    guard.focus_address_bar()
    assert guard.check({"action": "type", "text": text}) is None
    assert guard.check({"action": "set_value", "element": 1, "value": text}) is None


@pytest.mark.parametrize(
    "args",
    [
        {"action": "click", "element": 1},
        {"action": "key", "keys": "return"},
        {"action": "capture"},
        {"action": "scroll", "direction": "down"},
        {"action": "focus_app", "app": "chrome"},
        {"action": "type"},
        {"action": "type", "text": ""},
    ],
)
def test_a_non_search_action_is_never_blocked(args: dict[str, object]) -> None:
    guard = Guard()
    guard.focus_address_bar()
    assert guard.check(args) is None


def test_typing_into_another_app_is_allowed() -> None:
    guard = Guard()
    guard.ran({"action": "capture"}, NOTEPAD)
    guard.ran({"action": "click", "element": 1})
    assert guard.check(SEARCH) is None
    assert guard.check({"action": "set_value", "element": 1, "value": "weather in paris"}) is None


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [({"action": "capture"}, CHROME_NEW_TAB)],
        [
            ({"action": "capture"}, CHROME_NEW_TAB),
            ({"action": "click", "coordinate": [5, 5]}, None),
        ],
        [({"action": "capture"}, CHROME_NEW_TAB), ({"action": "click", "element": 99}, None)],
        [({"action": "focus_app", "app": "chrome"}, None)],
    ],
    ids=["nothing seen", "focus unknown", "click by coordinate", "unknown element", "focus_app"],
)
def test_an_unknown_target_or_field_is_allowed(
    steps: list[tuple[dict[str, object], object]],
) -> None:
    guard = Guard()
    for args, result in steps:
        guard.ran(args, CLICKED if result is None else result)
    assert guard.check(SEARCH) is None


def test_the_setting_turns_the_guard_off() -> None:
    guard = Guard(Settings(guard_screen_search=False))
    guard.focus_address_bar()
    assert guard.check(SEARCH) is None


def test_only_computer_use_is_checked() -> None:
    guard = Guard()
    guard.focus_address_bar()
    assert guard.check(SEARCH, tool_name="freerun_act_and_watch") is None
    assert (
        guard.check({"calls": [{"name": "computer_use", "arguments": SEARCH}]}, "tool_call") is None
    )


def test_a_focus_key_puts_the_text_in_the_address_bar_until_focus_moves() -> None:
    guard = Guard()
    guard.ran({"action": "capture"}, GOOGLE)
    guard.ran({"action": "key", "keys": "Ctrl + L"})
    guard.ran({"action": "key", "keys": "ctrl+a"})
    assert guard.check(SEARCH) is not None
    guard.ran({"action": "key", "keys": "escape"})
    assert guard.check(SEARCH) is None


def test_typing_with_a_new_line_ends_the_known_focus() -> None:
    guard = Guard()
    guard.focus_address_bar()
    guard.ran({"action": "type", "text": "example.com\n"})
    assert guard.check(SEARCH) is None


def test_a_failed_click_leaves_the_focus_as_it_was() -> None:
    guard = Guard()
    guard.ran({"action": "capture"}, CHROME_NEW_TAB)
    guard.ran({"action": "click", "element": 1}, FAILED)
    assert guard.check(SEARCH) is None
    guard.ran({"action": "click", "element": 1}, status="blocked")
    assert guard.check(SEARCH) is None


def test_one_word_in_the_address_bar_is_allowed_but_not_in_a_search_engines_box() -> None:
    guard = Guard()
    guard.focus_address_bar(GOOGLE)
    assert guard.check({"action": "type", "text": "github"}) is None
    guard.ran({"action": "click", "element": 5})
    assert guard.check({"action": "type", "text": "github"}) is not None


def test_a_search_set_into_a_search_engines_box_is_blocked() -> None:
    guard = Guard()
    guard.ran({"action": "capture"}, GOOGLE)
    directive = guard.check({"action": "set_value", "element": 5, "value": "weather in paris"})
    assert isinstance(directive, dict)
    assert "search box of chrome" in directive["message"]


def test_a_sites_own_search_box_is_allowed() -> None:
    guard = Guard()
    guard.ran({"action": "capture"}, SITE_SEARCH)
    guard.ran({"action": "click", "element": 4})
    assert guard.check(SEARCH) is None
    guard.ran({"action": "click", "element": 1})
    assert guard.check(SEARCH) is not None


def test_a_new_page_in_the_same_browser_keeps_the_focus_and_another_app_drops_it() -> None:
    guard = Guard()
    guard.focus_address_bar()
    guard.ran({"action": "capture"}, CHROME_NEW_TAB.replace("New Tab", "Docs"))
    assert guard.check(SEARCH) is not None
    guard.ran({"action": "capture"}, NOTEPAD)
    assert guard.check(SEARCH) is None


def test_finalize_and_reset_forget_the_session() -> None:
    guard = Guard()
    guard.focus_address_bar()
    guard.guard.on_session_finalize(session_id=SESSION)
    assert guard.check(SEARCH) is None
    guard.focus_address_bar()
    guard.guard.on_session_reset(old_session_id=SESSION)
    assert guard.check(SEARCH) is None


def test_a_capture_summary_with_an_image_is_read_as_well() -> None:
    summary = (
        '{"ok": true, "action": "click"}\n\n'
        "capture mode=som 1280x800 app=Google Chrome window='Bing - Google Chrome'\n"
        "3 interactable element(s):\n"
        "  #1 Edit 'Address and search bar' @ [0, 0, 10, 10] [Google Chrome]\n"
        '  #2 Edit "Enter your search term" @ bounds-unknown (click by element index)\n'
        "  #3 Button 'Don\\'t' @ [1, 1, 2, 2]"
    )
    result = {"_multimodal": True, "content": [], "text_summary": summary}
    seen = capture_of(result)
    assert seen is not None
    assert (seen.app, seen.title) == ("Google Chrome", "Bing - Google Chrome")
    assert seen.elements == {
        1: Field("Edit", "Address and search bar"),
        2: Field("Edit", "Enter your search term"),
        3: Field("Button", "Don't"),
    }


def test_results_without_a_capture_show_none() -> None:
    assert capture_of(CLICKED) is None
    assert capture_of("not json") is None
    assert capture_of({"action_result": {"ok": True}}) is None


@pytest.mark.parametrize(
    ("app", "title", "browser"),
    [
        ("Google Chrome", "", "Google Chrome"),
        ("msedge.exe", "", "msedge.exe"),
        ("com.apple.Safari", "", "com.apple.Safari"),
        ("", "Inbox - Mozilla Firefox", "Mozilla Firefox"),
        ("", "Page - Profile 1 - Microsoft\u200b Edge", "Microsoft Edge"),
        ("Notepad", "chrome.txt - Notepad", None),
        ("", "Google Chrome", None),
        ("", "", None),
    ],
)
def test_browser_of_reads_the_app_or_the_window_title(
    app: str, title: str, browser: str | None
) -> None:
    assert browser_of(app, title) == browser


@pytest.mark.parametrize(
    ("title", "is_engine"),
    [
        ("Google - Google Chrome", True),
        ("weather - Google Search - Google Chrome", True),
        ("weather at DuckDuckGo - Mozilla Firefox", True),
        ("Microsoft Bing - Microsoft Edge", True),
        ("Binging with Babish - YouTube - Google Chrome", False),
        ("Search - Example - Google Chrome", False),
        ("", False),
    ],
)
def test_is_engine_page_reads_the_page_title(title: str, *, is_engine: bool) -> None:
    assert is_engine_page(title) is is_engine


@pytest.mark.parametrize(
    ("text", "url"),
    [
        ("https://example.com", True),
        ("example.com/path?q=1", True),
        ("[::1]:8000", True),
        ("file:///C:/notes.txt", True),
        ("weather paris", False),
        ("github", False),
        ("", False),
    ],
)
def test_is_url(text: str, *, url: bool) -> None:
    assert is_url(text) is url


def test_screen_search_names_the_place() -> None:
    address = Screen("chrome", "x - Google Chrome", {}, Field("Edit", "Address and search bar"))
    assert screen_search(SEARCH, address) == ("chrome", ADDRESS_BAR)
    box = Screen("chrome", "Google - Google Chrome", {}, Field("ComboBox", "Search"))
    assert screen_search(SEARCH, box) == ("chrome", SEARCH_BOX)
    with_app = Screen("", "", {}, Field("Edit", "Address and search bar"))
    assert screen_search({**SEARCH, "app": "Firefox"}, with_app) == ("Firefox", ADDRESS_BAR)


def test_an_unapproved_conversation_is_never_checked_and_nothing_is_kept() -> None:
    guard = Guard(approved=False)
    guard.focus_address_bar()
    assert guard.kept() == set()
    assert guard.check(SEARCH) is None


def test_only_approved_sessions_are_kept_and_checked() -> None:
    guard = Guard()
    guard.offers.record(OTHER_SESSION, WITH_SEARCH)
    guard.focus_address_bar()
    guard.ran({"action": "capture"}, CHROME_NEW_TAB, session_id=OTHER_SESSION)
    guard.ran({"action": "click", "element": 1}, session_id=OTHER_SESSION)
    assert guard.kept() == {SESSION}
    assert guard.check(SEARCH, session_id=OTHER_SESSION) is None
    directive = guard.check(SEARCH)
    assert isinstance(directive, dict)
    assert directive["action"] == "block"


def test_a_session_whose_grant_ended_is_forgotten() -> None:
    guard = Guard()
    guard.focus_address_bar()
    guard.consent.on_session_finalize(session_id=SESSION)
    assert guard.check(SEARCH) is None
    guard.ran({"action": "capture"}, CHROME_NEW_TAB)
    assert guard.kept() == set()
