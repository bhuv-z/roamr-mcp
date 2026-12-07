"""Tests for py_brave_mcp.browser.

Ports the applicable Node tests of brave-mcp/test/browser.test.mjs (element
references, settle, closing user tabs, debug tools) and adds contract tests for
status, URL rejection, key names, unknown methods, the missing-binary hint, the
per-session contexts (idle and cap eviction), the visited map and tab cap, the
history action, zoom and the page scripts. No real browser is used; the
Playwright layer is replaced with small fakes.
"""

import asyncio
import shutil
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from py_brave_mcp.browser import (
    API_VERSION,
    HIDDEN,
    Brave,
    BrowserError,
    _capture_scale,
    _point_factor,
    _Session,
    _session_hash,
    _zoom,
)
from py_brave_mcp.page_scripts import COLLECT, CONTROLS, SOURCE


def _stub_page_sess(result: Any) -> Any:
    async def page(_sess: Any, _tab_id: str) -> Any:
        return result

    return page


def _stub_session(sess: _Session) -> Any:
    async def _session_context(_session: str) -> _Session:
        return sess

    return _session_context


def _stub_create_session(sess: _Session) -> Any:
    async def _create_session(_session: str) -> _Session:
        return sess

    return _create_session


def _fake_session(context: Any = None, **overrides: Any) -> _Session:
    sess = _Session(context=context)
    for name, value in overrides.items():
        setattr(sess, name, value)
    return sess


class FakeSettlePage:
    """Minimal stand-in for the wait methods settle() calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def wait_for_load_state(self, state: str, *, timeout: int | None = None) -> None:  # noqa: ASYNC109
        self.calls.append(("load", state, timeout))

    async def wait_for_timeout(self, timeout: float) -> None:  # noqa: ASYNC109
        self.calls.append(("settle", timeout))


class FakePage:
    """Minimal stand-in for a tab returned by the monkeypatched page() method."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeTab:
    """A tab-like object with a URL, title, close and closed flag."""

    def __init__(self, url: str, title: str) -> None:
        self.url = url
        self._title = title
        self.closed = False

    async def title(self) -> str:
        return self._title

    async def close(self) -> None:
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed


class _FakeContext:
    """A context-like object exposing a fixed list of pages."""

    def __init__(self, pages: list[Any]) -> None:
        self.pages = pages


class _FakeCDPSession:
    def __init__(self, nav: dict[str, Any]) -> None:
        self._nav = nav
        self.detached = False

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert method == "Page.getNavigationHistory"
        return self._nav

    async def detach(self) -> None:
        self.detached = True


class _FakeHistoryPage:
    """A page that answers Page.getNavigationHistory and records history actions."""

    def __init__(self, nav: dict[str, Any], url: str = "https://example.com") -> None:
        self._nav = nav
        self.url = url
        self.context = self
        self.reloaded = False
        self.went_back = False
        self.went_forward = False

    async def new_cdp_session(self, page: Any) -> _FakeCDPSession:
        return _FakeCDPSession(self._nav)

    async def reload(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:  # noqa: ASYNC109
        self.reloaded = True

    async def go_back(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:  # noqa: ASYNC109
        self.went_back = True

    async def go_forward(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> None:  # noqa: ASYNC109
        self.went_forward = True


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(path))


# --- element references: another tab / stale ---------------------------------


async def test_refs_cannot_be_used_on_another_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    monkeypatch.setattr(brave, "page", _stub_page_sess({}))
    sess.refs["ref-a"] = {"tabId": "tab-a", "created": brave._now_ms()}
    with pytest.raises(BrowserError, match="another tab"):
        await brave.element(sess, "tab-b", "ref-a")


async def test_stale_references_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    monkeypatch.setattr(brave, "page", _stub_page_sess({}))
    sess.refs["ref-a"] = {"tabId": "tab-a", "created": 0}
    with pytest.raises(BrowserError, match="Stale reference"):
        await brave.element(sess, "tab-a", "ref-a")


# --- settle ------------------------------------------------------------------


async def test_settle_waits_for_load_then_settles() -> None:
    brave = Brave(headless=True)
    page = FakeSettlePage()
    await brave.settle(page)
    assert page.calls == []
    await brave.settle(page, 4000)
    assert page.calls[0] == ("load", "domcontentloaded", 4000)
    assert page.calls[1][0] == "settle"
    assert page.calls[1][1] > 3900, f"settle window nearly fully elapsed: {page.calls[1][1]}"


# --- closing user tabs -------------------------------------------------------


async def test_user_tabs_cannot_be_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    fake = FakePage()
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake))
    with pytest.raises(BrowserError, match="Only tabs opened with brave_open"):
        await brave.call("close", {"tabId": "tab-nutzer"})
    assert fake.closed is False


# --- debug tools refuse without touching a tab -------------------------------


async def test_debug_tools_refuse_when_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"debug": false}')
    brave = Brave(headless=True)
    touched = False

    async def page(_sess: Any, _tab_id: str) -> dict[str, Any]:
        nonlocal touched
        touched = True
        return {}

    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", page)
    for method in ("console", "network", "eval"):
        with pytest.raises(BrowserError, match="switched off"):
            await brave.call(method, {"tabId": "tab-a", "expression": "1"})
    assert touched is False


# --- status ------------------------------------------------------------------


async def test_status_does_not_launch_and_reports_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    result = await brave.call("status", {})
    assert result["connected"] is False
    assert result["launches"] == 0
    assert result["apiVersion"] == API_VERSION
    assert result["mode"] == "headless"
    assert result["display"] is None
    assert result["debugTools"] is False
    assert "session" in result
    assert "tabs" in result
    assert result["tabs"] == 0


# --- open / navigate URL rejection without launching -------------------------


@pytest.mark.parametrize("method", ["open", "navigate"])
@pytest.mark.parametrize(
    "url", ["ftp://example.com", "https://user:pw@example.com", "javascript:alert(1)", "not-a-url"]
)
async def test_open_and_navigate_reject_bad_urls_without_launching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, method: str, url: str
) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    with pytest.raises(BrowserError, match="without embedded credentials"):
        await brave.call(method, {"url": url})
    assert brave.launches == 0


@pytest.mark.parametrize("method", ["open", "navigate"])
async def test_open_and_navigate_reject_blocked_domain_without_launching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, method: str
) -> None:
    _settings(monkeypatch, tmp_path, '{"blocked": ["bank.de"]}')
    brave = Brave(headless=True)
    with pytest.raises(BrowserError, match="not available to agents"):
        await brave.call(method, {"url": "https://bank.de/"})
    assert brave.launches == 0


# --- key validation before touching a page -----------------------------------


async def test_key_rejects_invalid_key_before_touching_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    touched = False

    async def page(_sess: Any, _tab_id: str) -> dict[str, Any]:
        nonlocal touched
        touched = True
        return {}

    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", page)
    with pytest.raises(BrowserError, match='Unknown key "rm -rf"'):
        await brave.call("key", {"tabId": "tab-a", "keys": ["rm -rf"]})
    assert touched is False


# --- unknown method ----------------------------------------------------------


async def test_unknown_method_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    with pytest.raises(BrowserError, match="Unknown browser function"):
        await brave.call("bogus", {})


# --- missing brave binary ----------------------------------------------------


async def test_missing_brave_binary_raises_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.delenv("BRAVE_BIN", raising=False)
    brave = Brave(headless=True)
    with pytest.raises(BrowserError, match="brave-browser not found"):
        await brave._launch()


# --- per-session: status hash, tab isolation, visited map, tab cap -----------


async def test_session_hash_is_short_and_not_raw(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    first = await brave.call("status", {}, session="secret-session-id")
    second = await brave.call("status", {}, session="secret-session-id")
    assert first["session"] == second["session"]
    assert len(first["session"]) == 8
    assert first["session"] != "secret-session-id"
    int(first["session"], 16)  # raises ValueError if not hex


async def test_tabs_are_per_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    sess_a = _fake_session(context=_FakeContext([_FakeTab("https://example.com/a", "A")]))
    sess_b = _fake_session(context=_FakeContext([_FakeTab("https://example.com/b", "B")]))
    tabs_a = await brave.tabs(sess_a)
    tabs_b = await brave.tabs(sess_b)
    assert [tab["url"] for tab in tabs_a] == ["https://example.com/a"]
    assert [tab["url"] for tab in tabs_b] == ["https://example.com/b"]


async def test_tab_cap_closes_lru_and_reports_closed_tab(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("py_brave_mcp.browser._TAB_CAP", 3)
    brave = Brave(headless=True)
    pages: list[Any] = [_FakeTab(f"https://example.com/{i}?token=secret{i}", f"T{i}") for i in range(5)]
    sess = _fake_session(context=_FakeContext(pages))
    for i, page in enumerate(pages):
        sess.pages[f"tab-{i}"] = page
        sess.tab_use[page] = float(i)
    closed = await brave._enforce_tab_cap(sess, exclude=pages[-1])
    assert closed is not None
    assert closed["tabId"] == "tab-0"
    assert "token=REDACTED" in closed["url"]
    assert "secret0" not in closed["url"]
    assert len(closed["title"]) <= 120
    assert pages[0].closed is True
    assert "tab-0" not in sess.pages


async def test_visited_records_and_caps() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    page: Any = _FakeTab("https://example.com", "t")
    for i in range(41):
        brave._record_visit(sess, page, f"https://example.com/{i}?token=secret{i}")
    await asyncio.sleep(0)
    assert len(sess.visited) == 40
    assert "https://example.com/0?token=REDACTED" not in sess.visited
    last = "https://example.com/40?token=REDACTED"
    assert last in sess.visited
    assert "token=REDACTED" in last
    assert "secret40" not in last


async def test_visited_title_truncated() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    page: Any = _FakeTab("https://example.com", "x" * 200)
    brave._record_visit(sess, page, "https://example.com/page")
    await asyncio.sleep(0)
    assert sess.visited["https://example.com/page"]["title"] == "x" * 120


# --- history action ----------------------------------------------------------


async def test_history_back_with_no_history_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    page = _FakeHistoryPage({"currentIndex": 0, "entries": [{}]})
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    with pytest.raises(BrowserError, match="No page to go back"):
        await brave.call("history", {"tabId": "t", "action": "back"}, session="s")


async def test_history_forward_with_no_history_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    page = _FakeHistoryPage({"currentIndex": 1, "entries": [{}, {}]})
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    with pytest.raises(BrowserError, match="No page to go forward"):
        await brave.call("history", {"tabId": "t", "action": "forward"}, session="s")


async def test_history_reload_returns_tab_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    page = _FakeHistoryPage({"currentIndex": 0, "entries": [{}]}, url="https://example.com/done")
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    result = await brave.call("history", {"tabId": "t", "action": "reload"}, session="s")
    assert result["tabId"] == "t"
    assert result["url"] == "https://example.com/done"
    assert "visited" in result
    assert page.reloaded is True


# --- trace --------------------------------------------------------------------


async def test_trace_accepts_visited_and_rejects_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    sess.visited["https://example.com/ok"] = {"url": "https://example.com/ok", "title": "T"}
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call(
        "trace",
        {
            "entries": [
                {"url": "https://example.com/ok", "summary": "good"},
                {"url": "https://example.com/nope", "summary": "bad"},
            ]
        },
        session="s",
    )
    assert result["accepted"] == [{"url": "https://example.com/ok", "title": "T", "summary": "good"}]
    assert result["rejected"] == ["https://example.com/nope"]


async def test_trace_redacts_submitted_url(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    sess.visited["https://example.com/x?token=REDACTED"] = {"url": "https://example.com/x?token=REDACTED", "title": ""}
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call(
        "trace", {"entries": [{"url": "https://example.com/x?token=SECRETVALUE", "summary": "s"}]}, session="s"
    )
    assert result["rejected"] == []
    accepted_url = result["accepted"][0]["url"]
    assert accepted_url == "https://example.com/x?token=REDACTED"
    assert "SECRETVALUE" not in accepted_url


# --- session eviction --------------------------------------------------------


async def test_idle_context_is_evicted_and_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("py_brave_mcp.browser._IDLE_SECONDS", 0.000001)
    brave = Brave(headless=True)
    idle = _fake_session()
    idle.last_used = time.monotonic() - 10
    brave.contexts["idle"] = idle
    monkeypatch.setattr(brave, "_create_session", _stub_create_session(_fake_session()))
    sess = await brave._session_context("other")
    assert sess is not None
    assert "idle" not in brave.contexts
    assert "idle" not in brave._expired


async def test_cap_eviction_marks_session_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("py_brave_mcp.browser._MAX_CONTEXTS", 2)
    brave = Brave(headless=True)
    now = time.monotonic()
    a = _fake_session()
    a.last_used = now - 1.0
    b = _fake_session()
    b.last_used = now
    brave.contexts["a"] = a
    brave.contexts["b"] = b
    monkeypatch.setattr(brave, "_create_session", _stub_create_session(_fake_session()))
    await brave._session_context("third")
    assert "a" not in brave.contexts
    assert "a" in brave._expired
    assert "b" in brave.contexts
    assert "third" in brave.contexts
    with pytest.raises(BrowserError, match="Session expired"):
        await brave._session_context("a")


# --- zoom --------------------------------------------------------------------


def test_zoom_default_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAVE_MCP_ZOOM", raising=False)
    assert _zoom() == 0.8
    monkeypatch.setenv("BRAVE_MCP_ZOOM", "0.5")
    assert _zoom() == 0.5
    monkeypatch.setenv("BRAVE_MCP_ZOOM", "1.0")
    assert _zoom() == 1.0
    for bad in ("0.4", "1.1", "abc"):
        monkeypatch.setenv("BRAVE_MCP_ZOOM", bad)
        with pytest.raises(BrowserError, match="BRAVE_MCP_ZOOM"):
            _zoom()


# --- capture/zoom math -------------------------------------------------------


def test_point_factor_default_uses_zoom() -> None:
    assert _point_factor(screenshot_width=None, view_width=1600, zoom=0.8) == pytest.approx(1.25)


def test_point_factor_screenshot_width() -> None:
    assert _point_factor(screenshot_width=640, view_width=1600, zoom=0.8) == pytest.approx(2.5)


def test_point_factor_zoom_1_0() -> None:
    assert _point_factor(screenshot_width=None, view_width=1280, zoom=1.0) == pytest.approx(1.0)


def test_capture_scale_default_is_device() -> None:
    assert _capture_scale(width=None, css_width=1600, zoom=0.8) == 1.0


def test_capture_scale_downscale() -> None:
    assert _capture_scale(width=640, css_width=1600, zoom=0.8) == pytest.approx(0.5)


def test_capture_scale_zoom_1_0() -> None:
    assert _capture_scale(width=640, css_width=1280, zoom=1.0) == pytest.approx(0.5)


def test_brave_init_does_not_validate_zoom(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAVE_MCP_ZOOM", "abc")
    brave = Brave(headless=True)
    assert brave._zoom == 0.8


def test_viewport_size_from_zoom() -> None:
    brave = Brave(headless=True)
    brave._zoom = 0.8
    assert brave.viewport() == {"width": 1600, "height": 900}
    brave._zoom = 0.5
    assert brave.viewport() == {"width": 2560, "height": 1440}


# --- page scripts ------------------------------------------------------------


def test_collect_starts_with_paren_and_contains_controls() -> None:
    assert COLLECT.startswith("(")
    assert CONTROLS in COLLECT


# --- read: source mode --------------------------------------------------------

_SOURCE_HTML = '<html><body><script id="embedded">{"marker":"SOURCE_OK"}</script>\ue000</body></html>'


class _SourcePage:
    def __init__(self) -> None:
        self.frames: list[Any] = []


class _SourceFrame:
    def __init__(self) -> None:
        self.url = "https://example.com"
        self.parent_frame = None

    async def evaluate(self, expr: str) -> dict[str, str]:
        return {"href": "https://example.com", "html": _SOURCE_HTML}


def test_source_strips_hidden_and_password_value_attributes() -> None:
    assert "input[type=hidden],input[type=password]" in SOURCE
    assert "removeAttribute('value')" in SOURCE


async def test_read_source_returns_html_verbatim_and_empty_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    fake_page = _SourcePage()
    fake_frame = _SourceFrame()

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)

    result = await brave.read(sess, {"tabId": "t", "source": True})
    assert result["html"] == _SOURCE_HTML
    assert result["charsTotal"] == len(_SOURCE_HTML)
    assert result["controls"] == []
    assert result["controlsTotal"] == 0
    assert result["nextControlOffset"] is None
    assert result["nextCharOffset"] is None
    assert result["url"] == "https://example.com"


async def test_read_source_refuses_hidden_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        raise BrowserError(HIDDEN)

    monkeypatch.setattr(brave, "frame", frame)
    with pytest.raises(BrowserError, match="not available to agents"):
        await brave.read(sess, {"tabId": "t", "source": True})


async def test_read_source_refuses_blocked_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    fake_page = _SourcePage()
    fake_frame = _SourceFrame()

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: False)
    with pytest.raises(BrowserError, match="page changed"):
        await brave.read(sess, {"tabId": "t", "source": True})


# --- save_screenshot ---------------------------------------------------------


async def test_save_screenshot_writes_and_returns_meta(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(FakePage()))

    async def save_shot(page: Any, *, full_page: bool, width: int | None, fmt: str) -> tuple[bytes, int, int]:
        return b"PNGDATA", 1280, 720

    monkeypatch.setattr(brave, "_save_shot", save_shot)
    result = await brave.call(
        "save_screenshot", {"tabId": "t", "path": "a.png"}, session="s", screenshot_dirs=[str(tmp_path)]
    )
    assert result["saved"] == str((tmp_path / "a.png").resolve())
    assert result["bytes"] == 7
    assert result["width"] == 1280
    assert result["height"] == 720
    assert (tmp_path / "a.png").exists()


async def test_save_screenshot_refuses_embeds_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(FakePage()))

    async def save_shot(page: Any, *, full_page: bool, width: int | None, fmt: str) -> tuple[bytes, int, int]:
        raise BrowserError("This page embeds a site blocked for agents; screenshots are disabled on it.")

    monkeypatch.setattr(brave, "_save_shot", save_shot)
    with pytest.raises(BrowserError, match="embeds a site blocked"):
        await brave.call(
            "save_screenshot", {"tabId": "t", "path": "a.png"}, session="s", screenshot_dirs=[str(tmp_path)]
        )


class _FakeMouse:
    async def click(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def move(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def down(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def up(self, *args: Any, **kwargs: Any) -> None:
        pass


class _FakePointPage:
    def __init__(self) -> None:
        self.mouse = _FakeMouse()


async def test_click_with_screenshot_returns_image(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    fake_page = _FakePointPage()
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))

    async def point(sess: _Session, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"page": fake_page, "x": 10.0, "y": 20.0}

    monkeypatch.setattr(brave, "point", point)

    async def shot(page: Any, width: int | None, *, session: str = "default") -> dict[str, Any]:
        return {"buffer": b"\x89PNG", "mimeType": "image/png"}

    monkeypatch.setattr(brave, "shot", shot)
    monkeypatch.setattr(brave, "viewport", lambda: {"width": 1600, "height": 900})

    result = await brave.call("click", {"tabId": "t", "x": 10, "y": 20, "screenshot": True}, session="s")
    assert "image" in result
    assert result["mimeType"] == "image/png"
    assert result["imageWidth"] == 1280
    assert result["imageHeight"] == 720


async def test_action_screenshot_refused_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    fake_page = _FakePointPage()
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))

    async def point(sess: _Session, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"page": fake_page, "x": 10.0, "y": 20.0}

    monkeypatch.setattr(brave, "point", point)

    async def shot(page: Any, width: int | None, *, session: str = "default") -> dict[str, Any]:
        raise BrowserError("This page embeds a site blocked for agents; screenshots are disabled on it.")

    monkeypatch.setattr(brave, "shot", shot)

    result = await brave.call("click", {"tabId": "t", "x": 10, "y": 20, "screenshot": True}, session="s")
    assert result["screenshot"].startswith("refused: This page embeds a site blocked")
    assert "screenshots are disabled" in result["screenshot"]
    assert "image" not in result


# --- screenshot audit log -----------------------------------------------------


def test_screenshot_log_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAVE_MCP_SCREENSHOT_LOG", raising=False)
    assert Brave(headless=True)._screenshot_log is False


def test_screenshot_log_env_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAVE_MCP_SCREENSHOT_LOG", "1")
    assert Brave(headless=True)._screenshot_log is True


class _AuditPage:
    """Tiny stand-in exposing only the URL the audit log reads."""

    def __init__(self) -> None:
        self.url = "https://example.com/x?token=secret"


def test_audit_screenshot_writes_png_and_index(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    brave = Brave(headless=True)
    brave._screenshot_log = True
    page: Any = _AuditPage()
    brave._audit_screenshot("sess-key", page, b"PNGDATA")
    default = tmp_path / ".local" / "share" / "py-brave-mcp" / "screenshots"
    audit_dir = default / "_audit" / datetime.now(UTC).strftime("%Y-%m-%d") / _session_hash("sess-key")
    assert (audit_dir / "000.png").read_bytes() == b"PNGDATA"
    index = (audit_dir / "index.txt").read_text()
    assert "example.com/x?token=REDACTED" in index
    assert "secret" not in index


def test_audit_screenshot_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    brave = Brave(headless=True)
    brave._screenshot_log = True

    def boom(root: Any, parts: list[str], filename: str, data: bytes, *, overwrite: bool) -> Any:
        raise OSError("boom")

    monkeypatch.setattr("py_brave_mcp.browser.write_screenshot", boom)
    page: Any = _AuditPage()
    brave._audit_screenshot("sess-key", page, b"x")
