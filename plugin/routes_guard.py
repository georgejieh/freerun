"""The guard that sends a web search typed into a browser through the screen to a search tool.

The `pre_tool_call` hook blocks a computer_use `type` or `set_value` whose text is a web search
going into a browser while the session's latest model request that freerun could read listed a
web search tool, directly or in a recognised Tool Search catalog, and its message names that
tool. Hermes returns the message to the model as the call's result. The guard runs only in
conversations that approved freerun; it neither checks nor keeps anything for other sessions.

computer_use's arguments include `app`, `pid`, `window_id` and `element`, but an app or window id
does not retarget ordinary input: it goes to the target of the last capture or `focus_app`, into
the field that has focus. `set_value` with `element` N sets that element directly. So the
`post_tool_call` hook keeps, per session, what computer_use's own results and arguments showed:
the target's app and window title from the last capture (or the app of the last `focus_app`),
that capture's elements, and the field the last action gave focus to, from an element click or a
key. The check reads the current call's `app` argument as well as that memory. These stay in the
plugin process, for sessions of approved conversations only, whether or not freerun records.

A target is a browser when its app name or bundle id is a known browser's, or its window title
ends with a known browser's name. Text goes into the address bar after a click on an element
labelled as one (such as "Address and search bar" or "Search or enter address"), after a key
that focuses it (ctrl+l, alt+d, f6, cmd+l, ctrl+t, cmd+t, written exactly so), or with
`set_value` of such an element. Text goes into a search engine's search box after a click on an
element whose label or role says search, or with `set_value` of one, on a page the title shows
to be a search engine's: its first part equals a listed engine's name (or ends in " at
DuckDuckGo"), or a later part equals a results marker. The current `set_value` with `element` N
is classified from the captured element N but does not change the remembered focus. A search is
any text that is not a URL or a host name: in the address bar it must also hold whitespace, since
one word may be a site name the browser completes.

Everything else is allowed, so the guard can miss, but a miss is possible, not certain: a focus
shortcut works whatever the language of the labels, and an app not in the list can still match by
its window title. It allows, among other things: typing after a click by coordinates, whose
element is not known; an element the capture did not return; a target or field no capture showed;
a page's own search box on a site that is not a search engine; a one-word query in the address
bar; text pasted or dragged in; a browser driven through another tool. The remembered focus can be
stale: only the app name is compared when a capture arrives, not the window. The guard classifies
strings, not intent, so text is judged as written. pre_tool_call sees computer_use once per
action: Hermes's agent loop unwraps the `tool_call` bridge before the hook and then runs the call
with the hook skipped, and `handle_function_call` unwraps a `tool_call` it is given before running
the hook for the inner call, which is the path `freerun_act_and_watch` takes. The guard looks only
at calls named computer_use, so neither the bridge call nor the `freerun_act_and_watch` call
around an action is checked a second time.
"""

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from .act import COMPUTER_USE, OK_STATUS, action_payload, is_failure
from .consent import Consent, remember
from .offers import TOOL_CALL, ToolOffers
from .settings import Settings

SEARCH_TOOLS = ("web_search",)
TYPING_ACTIONS = frozenset({"type", "set_value"})
ADDRESS_BAR = "address bar"
SEARCH_BOX = "search box"
# Normalised app names (lower case, letters and digits only, `.exe` dropped) and bundle ids.
BROWSER_APPS = frozenset({
    "arc", "brave", "bravebrowser", "chrome", "chromium", "chromiumbrowser", "edge", "firefox",
    "firefoxdeveloperedition", "firefoxnightly", "floorp", "googlechrome", "librewolf",
    "microsoftedge", "mozillafirefox", "msedge", "opera", "operagx", "safari", "vivaldi",
    "waterfox", "zenbrowser",
})  # fmt: skip
BROWSER_BUNDLES = frozenset({
    "app.zen-browser.zen", "com.apple.safari", "com.apple.safaritechnologypreview",
    "com.brave.browser", "com.google.chrome", "com.google.chrome.canary", "com.microsoft.edgemac",
    "com.operasoftware.opera", "com.vivaldi.vivaldi", "company.thebrowser.browser",
    "org.chromium.chromium", "org.mozilla.firefox", "org.mozilla.nightly",
})  # fmt: skip
# The last part of a browser window's title, after the page title.
BROWSER_TITLES = frozenset({
    "brave", "chromium", "firefox", "firefox developer edition", "firefox nightly", "floorp",
    "google chrome", "librewolf", "microsoft edge", "mozilla firefox", "opera", "safari",
    "vivaldi", "waterfox", "zen browser",
})  # fmt: skip
# A search engine page: the first part of its title, or a later part that marks its results.
ENGINE_HOMES = frozenset({
    "baidu", "bing", "brave search", "duckduckgo", "ecosia", "google", "kagi", "kagi search",
    "microsoft bing", "qwant", "startpage", "yahoo", "yahoo search", "yandex",
})  # fmt: skip
ENGINE_MARKERS = frozenset({
    "bing", "brave search", "ecosia", "google search", "kagi search", "microsoft bing", "qwant",
    "startpage", "yahoo search", "yandex",
})  # fmt: skip
TITLE_PARTS = re.compile(r"\s+[-|\u2013\u2014]\s+")
ADDRESS_LABEL = re.compile(
    r"address and search bar|search or enter (?:web )?address|search with \S+ or enter address"
    r"|search or type (?:web address|url)|address bar|smart search field|omnibox",
    re.IGNORECASE,
)
SEARCH_LABEL = re.compile(r"search", re.IGNORECASE)
# Keys that put focus in a browser's address bar, after `normal_keys`.
FOCUS_KEYS = frozenset({"ctrl+l", "alt+d", "f6", "cmd+l", "ctrl+t", "cmd+t"})
# Keys that edit the focused field and leave focus where it is.
EDIT_KEYS = frozenset({"ctrl+a", "cmd+a", "backspace", "delete"})
SCHEME_URL = re.compile(r"[a-z][a-z0-9+.-]*:\S*", re.IGNORECASE)
HOST_URL = re.compile(
    r"(?:localhost|\[[0-9a-f:.]+\]|[\w-]+(?:\.[\w-]+)+)(?::\d+)?(?:[/?#]\S*)?", re.IGNORECASE
)
CAPTURE_HEADER = re.compile(
    r"capture mode=\S+ \S+(?: app=(?P<app>.*?))?(?: window=(?P<window>'.*'|\".*\"))?"
)
CAPTURE_ELEMENT = re.compile(r"  #(?P<index>\d+) (?P<role>\S+) (?P<label>'.*?'|\".*?\") @ ")


@dataclass(frozen=True, slots=True)
class Field:
    """A field input can go to, by its accessibility role and label."""

    role: str
    label: str


# The field a focus key moves to.
FOCUSED_ADDRESS_BAR = Field("address bar", "Address bar")


@dataclass(frozen=True, slots=True)
class Screen:
    """What computer_use's results showed of a session's input target.

    `app` and `title` name the target window; `elements` are the last capture's fields by
    index; `focus` is the field the last action gave focus to, None when not known.
    """

    app: str = ""
    title: str = ""
    elements: Mapping[int, Field] = field(default_factory=dict)
    focus: Field | None = None


@dataclass(frozen=True, slots=True)
class Capture:
    """The target window and fields a capture showed."""

    app: str
    title: str
    elements: Mapping[int, Field]


def normal_keys(keys: object) -> str:
    """A key combo in lower case without spaces, as `FOCUS_KEYS` lists them."""
    return re.sub(r"\s+", "", str(keys)).lower() if isinstance(keys, str) else ""


def title_parts(title: str) -> list[str]:
    """A window title's parts, in lower case, without zero-width spaces."""
    clean = title.replace("\u200b", "").strip().lower()
    return [part.strip() for part in TITLE_PARTS.split(clean) if part.strip()]


def browser_of(app: str, title: str) -> str | None:
    """The browser `app` or the window `title` names, or None when neither names one."""
    name = app.strip()
    plain = re.sub(r"[^a-z0-9]", "", name.lower().removesuffix(".exe"))
    if plain in BROWSER_APPS or name.lower() in BROWSER_BUNDLES:
        return name
    parts = title_parts(title)
    if len(parts) > 1 and parts[-1] in BROWSER_TITLES:
        return parts[-1].title()
    return None


def is_engine_page(title: str) -> bool:
    """Whether a browser window's title is a search engine's home or results page."""
    parts = title_parts(title)
    if not parts:
        return False
    return (
        parts[0] in ENGINE_HOMES
        or parts[0].endswith(" at duckduckgo")
        or any(part in ENGINE_MARKERS for part in parts[1:])
    )


def is_url(text: str) -> bool:
    """Whether `text` is one URL, with or without a scheme, or a host name."""
    text = text.strip()
    if not text or any(char.isspace() for char in text):
        return False
    return bool(SCHEME_URL.fullmatch(text) or HOST_URL.fullmatch(text))


def field_kind(target: Field, title: str) -> str | None:
    """`ADDRESS_BAR`, `SEARCH_BOX` or None for a field of the browser window titled `title`."""
    if ADDRESS_LABEL.search(target.label):
        return ADDRESS_BAR
    is_search = SEARCH_LABEL.search(target.label) or SEARCH_LABEL.search(target.role)
    if is_search and is_engine_page(title):
        return SEARCH_BOX
    return None


def screen_search(args: Mapping[str, object], screen: Screen) -> tuple[str, str] | None:
    """The browser and the place (`ADDRESS_BAR` or `SEARCH_BOX`) a web search is typed into.

    None unless `args` types text through `type` or `set_value`, the target is a browser, the
    field is known to be its address bar or a search engine's search box, and the text is a
    search there.
    """
    action = args.get("action")
    if action not in TYPING_ACTIONS:
        return None
    text = args.get("text" if action == "type" else "value")
    if not isinstance(text, str):
        return None
    app = args.get("app") if isinstance(args.get("app"), str) and args.get("app") else screen.app
    browser = browser_of(str(app), screen.title)
    target = screen.focus
    if action == "set_value" and args.get("element") is not None:
        target = screen.elements.get(as_index(args.get("element")))
    if browser is None or target is None:
        return None
    place = field_kind(target, screen.title)
    query = text.strip()
    if place is None or not query or is_url(query):
        return None
    if place == ADDRESS_BAR and not any(char.isspace() for char in query):
        return None
    return browser, place


def as_index(value: object) -> int:
    """An element index from the model's arguments, or -1."""
    if isinstance(value, bool) or not isinstance(value, int | str):
        return -1
    try:
        return int(value)
    except ValueError:
        return -1


def capture_of(result: object) -> Capture | None:
    """The target and fields a computer_use result shows, or None when it carries no capture.

    A capture comes as JSON text with `app`, `window_title` and `elements`, or as a summary
    whose first line is `capture mode=... app=... window='...'` and whose element lines are
    `  #index role 'label' @ ...`; an action with `capture_after` carries the same.
    """
    text = ""
    if isinstance(result, Mapping):
        text = str(result.get("text_summary") or "")
    elif isinstance(result, str):
        payload = action_payload(result)
        elements = payload.get("elements") if payload else None
        if payload is not None and isinstance(elements, list):
            fields = {}
            for element in elements:
                if isinstance(element, Mapping) and isinstance(element.get("index"), int):
                    fields[element["index"]] = Field(
                        str(element.get("role") or ""), str(element.get("label") or "")
                    )
            return Capture(
                str(payload.get("app") or ""), str(payload.get("window_title") or ""), fields
            )
        text = result
    return summary_capture(text)


def summary_capture(text: str) -> Capture | None:
    """The capture in a computer_use capture summary, or None when it holds none."""
    capture: Capture | None = None
    fields: dict[int, Field] = {}
    for line in text.splitlines():
        if capture is None and (header := CAPTURE_HEADER.fullmatch(line)):
            window = header["window"] or ""
            capture = Capture(header["app"] or "", unquote(window), fields)
        elif capture is not None and (element := CAPTURE_ELEMENT.match(line)):
            fields[int(element["index"])] = Field(element["role"], unquote(element["label"]))
    return capture


def unquote(text: str) -> str:
    """Text Python's `repr` quoted, back as it was; anything else as it is."""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        body = text[1:-1]
        return re.sub(r"\\(['\"\\])", r"\1", body)
    return text


def after_action(screen: Screen, args: Mapping[str, object], result: object) -> Screen:
    """What the session's target looks like after a computer_use action succeeded."""
    action = args.get("action")
    focus = screen.focus
    if action in {"click", "double_click"}:
        focus = screen.elements.get(as_index(args.get("element")))
    elif action in {"right_click", "middle_click", "drag"}:
        focus = None
    elif action == "key":
        keys = normal_keys(args.get("keys"))
        focus = FOCUSED_ADDRESS_BAR if keys in FOCUS_KEYS else focus if keys in EDIT_KEYS else None
    elif action == "type":
        text = args.get("text")
        if isinstance(text, str) and ("\n" in text or "\t" in text):
            focus = None
    elif action == "focus_app":
        app = args.get("app")
        return Screen(app=str(app) if isinstance(app, str) else "")
    screen = replace(screen, focus=focus)
    capture = capture_of(result)
    if capture is None:
        return screen
    if capture.app != screen.app:
        focus = None
    return Screen(capture.app, capture.title, capture.elements, focus)


def block_message(args: Mapping[str, object], browser: str, place: str, tool: str, via: str) -> str:
    """The message a blocked action returns to the model."""
    how = f" (call it through {TOOL_CALL})" if via == TOOL_CALL else ""
    return (
        f"freerun stopped this computer_use {args.get('action')}: it types a web search into the "
        f"{place} of {browser}. Run the search with the {tool} tool instead{how}, and use the "
        "screen only for what needs it. The user can turn this check off with freerun's "
        "guard_screen_search setting."
    )


class RoutesGuard:
    """The screen search guard, and what it keeps of each session's computer_use target.

    Only sessions whose conversation holds freerun's grant are checked or kept. The table keeps
    the `MAX_ENTRIES` sessions with the most recent actions, and every access holds the lock.
    """

    def __init__(self, settings: Settings, offers: ToolOffers, consent: Consent) -> None:
        self._settings = settings
        self._offers = offers
        self._consent = consent
        self._lock = threading.Lock()
        self._screens: dict[str, Screen] = {}

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        session_id: str = "",
        conversation_id: str = "",
        **_: object,
    ) -> dict[str, str] | None:
        """Block a computer_use action that types a web search a search tool could run."""
        if tool_name != COMPUTER_USE or not self._settings.guard_screen_search:
            return None
        args = args or {}
        if args.get("action") not in TYPING_ACTIONS:
            return None
        if not self._consent.approved(conversation_id or "", session_id or ""):
            return None
        reachable = [
            (name, via)
            for name in SEARCH_TOOLS
            if (via := self._offers.tool_for(session_id or "", name)) is not None
        ]
        if not reachable:
            return None
        with self._lock:
            screen = self._screens.get(session_id or "", Screen())
        found = screen_search(args, screen)
        if found is None:
            return None
        tool, via = reachable[0]
        return {"action": "block", "message": block_message(args, *found, tool, via)}

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Mapping[str, object] | None = None,
        result: object = None,
        session_id: str = "",
        **call: object,
    ) -> None:
        """Note what a computer_use call that succeeded showed of, or did to, its target.

        A session whose conversation holds no grant is forgotten instead.
        """
        if tool_name != COMPUTER_USE or not session_id or not self._settings.guard_screen_search:
            return
        if not self._consent.approved(str(call.get("conversation_id") or ""), session_id):
            self._forget(session_id)
            return
        if call.get("status") not in OK_STATUS or is_failure(action_payload(result)):
            return
        with self._lock:
            screen = self._screens.get(session_id, Screen())
            remember(self._screens, session_id, after_action(screen, args or {}, result))

    def on_session_finalize(self, *, session_id: str = "", **_: object) -> None:
        """Forget a closed session."""
        self._forget(session_id)

    def on_session_reset(self, *, old_session_id: str = "", **_: object) -> None:
        """Forget the session a reset replaced."""
        self._forget(old_session_id)

    def _forget(self, session_id: str) -> None:
        """Drop `session_id`, if known."""
        if session_id:
            with self._lock:
                self._screens.pop(session_id, None)
