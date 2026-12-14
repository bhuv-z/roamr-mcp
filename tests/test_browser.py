"""Tests for roamr_mcp.browser.

Covers element references, settle, closing user tabs, debug tools, and contract
tests for status, URL rejection, key names, unknown methods, the missing-binary
hint, the per-session contexts (idle and cap eviction), the visited map and tab
cap, the history action, the measured viewport and the page scripts. No real
browser is used; the Playwright layer is replaced with small fakes.
"""

import asyncio
import base64
import contextlib
import io
import ipaddress
import json
import logging
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote

import pypdf
import pytest
from playwright.async_api import Error
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from roamr_mcp.browser import (
    _FULL_PAGE_MAX_HEIGHT,
    _HANDOFF_ALPHABET,
    _HANDOFF_FAILED,
    _HANDOFF_NOT_FOUND,
    _HANDOFF_VISIBLE,
    _HANDOFF_WINDOW,
    _READ_HARD_CAP,
    API_VERSION,
    CHANGED,
    HIDDEN,
    STRICT_SENSITIVE,
    Brave,
    BrowserError,
    RefusedError,
    _coerce,
    _device_uas,
    _effective_scale,
    _Session,
    _session_hash,
    _TextRead,
    _visit_key,
)
from roamr_mcp.egress import MAX_REFUSALS, EgressProxy, _parse_request
from roamr_mcp.local_view import TEMP_ROOT, VIEW_DENIED, VIRTUAL_ORIGIN, file_url, virtual_url
from roamr_mcp.page_scripts import SEARCH_RESULTS, SENSITIVE_FOCUS, SOURCE, VISIBLE_TEXT
from roamr_mcp.pdf import PdfError
from roamr_mcp.search_engines import ENGINES, SEARCH_NOTE, SEARCH_TEMPLATES
from roamr_mcp.settings import agent_visible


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
        self.response: Any = None

    async def new_cdp_session(self, page: Any) -> _FakeCDPSession:
        return _FakeCDPSession(self._nav)

    async def reload(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:  # noqa: ASYNC109
        self.reloaded = True
        return self.response

    async def go_back(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:  # noqa: ASYNC109
        self.went_back = True
        return self.response

    async def go_forward(self, wait_until: str = "domcontentloaded", timeout: int = 15000) -> Any:  # noqa: ASYNC109
        self.went_forward = True
        return self.response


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
    _settings(monkeypatch, tmp_path, '{"debug": false, "protection": "standard"}')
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


# --- protection mode (strict) ------------------------------------------------


def test_refused_error_is_a_browser_error() -> None:
    assert issubclass(RefusedError, BrowserError)


async def test_strict_helper_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"protection": "strict"}')
    assert Brave(headless=True)._strict() is True
    _settings(monkeypatch, tmp_path, '{"protection": "standard"}')
    assert Brave(headless=True)._strict() is False
    _settings(monkeypatch, tmp_path, '{"protection": "locked"}')  # invalid: load_settings raises
    assert Brave(headless=True)._strict() is True


async def test_strict_refuses_debug_and_upload_even_with_debug_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    _settings(monkeypatch, tmp_path, '{"protection": "strict", "debug": true}')
    brave = Brave(headless=True)
    touched = False

    async def page(_sess: Any, _tab_id: str) -> dict[str, Any]:
        nonlocal touched
        touched = True
        return {}

    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", page)
    for method in ("upload", "eval", "console", "network"):
        with pytest.raises(RefusedError, match="protection standard"):
            await brave.call(method, {"tabId": "tab-a", "expression": "1", "files": []})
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
    assert result["viewRoots"] == [str(TEMP_ROOT)]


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
    with pytest.raises(BrowserError, match=r"^Invalid URL\.$"):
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


# --- chromium sandbox --------------------------------------------------------


class _FakeChromium:
    """Records launch() kwargs; returns a minimal browser or raises the given error."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def launch(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(on=lambda event, handler: None)


class _FakeProxy:
    """Stand-in for EgressProxy: records what the browser layer asks of it."""

    port = 4321
    username = "proxy-user"
    password = "proxy-pass"  # noqa: S105 - fake

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.allowed_origins: set[str] = set()
        self.navigations: list[tuple[str, int]] = []
        self.refusal: str | None = None
        self.refused_at = float("inf")  # when ``refusal`` was recorded; by default, always recent enough
        self.asked: list[tuple[str, int]] = []
        self.refusal_count = 0

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def register_navigation(self, ip: str, port: int) -> None:
        self.navigations.append((ip, port))

    def recent_refusal(self, host: str, port: int, since: float = 0.0) -> str | None:
        self.asked.append((host, port))
        return self.refusal if self.refused_at >= since else None


def _fake_playwright(monkeypatch: pytest.MonkeyPatch, chromium: _FakeChromium) -> None:
    async def stop() -> None:
        pass

    async def start() -> Any:
        return SimpleNamespace(chromium=chromium, stop=stop)

    monkeypatch.setenv("BRAVE_BIN", "/usr/bin/brave-browser")
    monkeypatch.setattr("roamr_mcp.browser.async_playwright", lambda: SimpleNamespace(start=start))
    monkeypatch.setattr("roamr_mcp.browser.EgressProxy", _FakeProxy)


async def test_launch_requests_chromium_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sweep(_self: Brave) -> None:
        return None

    chromium = _FakeChromium()
    _fake_playwright(monkeypatch, chromium)
    monkeypatch.setattr("roamr_mcp.browser.Brave._idle_sweeper", no_sweep)
    brave = Brave(headless=False)
    await brave._launch()
    assert brave._idle_task is not None
    await brave._idle_task
    assert len(chromium.calls) == 1
    assert chromium.calls[0]["chromium_sandbox"] is True
    assert not any("--no-sandbox" in arg for arg in chromium.calls[0]["args"])


async def test_launch_failure_raises_sandbox_hint_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    cause = Error("No usable sandbox!")
    chromium = _FakeChromium(cause)
    _fake_playwright(monkeypatch, chromium)
    brave = Brave(headless=False)
    with pytest.raises(BrowserError, match="sandbox") as exc:
        await brave._launch()
    assert "No usable sandbox!" in str(exc.value)
    assert "If it is a sandbox error" in str(exc.value)
    assert exc.value.__cause__ is cause
    assert len(chromium.calls) == 1
    assert brave.browser is None
    assert brave.launches == 0
    assert brave._proxy is None  # the guard does not outlive a failed launch


async def test_launch_failure_truncates_cause_to_first_line(monkeypatch: pytest.MonkeyPatch) -> None:
    chromium = _FakeChromium(Error("x" * 300 + "y" * 200 + "\nsecond line"))
    _fake_playwright(monkeypatch, chromium)
    brave = Brave(headless=False)
    with pytest.raises(BrowserError) as exc:
        await brave._launch()
    message = str(exc.value)
    assert f": {'x' * 300}. If it is a sandbox error" in message
    assert "y" * 2 not in message
    assert "second line" not in message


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
    brave.contexts["A"] = sess_a
    brave.contexts["B"] = sess_b
    tabs_a = await brave.call("tabs", {}, session="A")
    tabs_b = await brave.call("tabs", {}, session="B")
    assert [tab["url"] for tab in tabs_a] == ["https://example.com/a"]
    assert [tab["url"] for tab in tabs_b] == ["https://example.com/b"]


async def test_tab_cap_closes_lru_and_reports_closed_tab(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser._TAB_CAP", 3)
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
    monkeypatch.setattr("roamr_mcp.browser._IDLE_SECONDS", 0.000001)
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
    monkeypatch.setattr("roamr_mcp.browser._MAX_CONTEXTS", 2)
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


# --- viewport / removed zoom ---------------------------------------------------


class _FakeEvalPage:
    def __init__(self, result: dict[str, float]) -> None:
        self.result = result
        self.calls = 0

    async def evaluate(self, expression: str) -> dict[str, float]:
        self.calls += 1
        return self.result


async def test_measure_viewport_and_viewport_use_one_evaluate() -> None:
    brave = Brave(headless=True)
    page = _FakeEvalPage({"width": 1585.4, "height": 899.6, "dpr": 1.5, "x": 0, "y": 40})
    assert await brave._measure_viewport(page) == {"width": 1585.4, "height": 899.6, "dpr": 1.5, "x": 0, "y": 40}  # type: ignore[arg-type]
    assert await brave.viewport(page) == {"width": 1585, "height": 900}  # type: ignore[arg-type]
    assert page.calls == 2


@pytest.mark.parametrize(
    ("width", "css_w", "css_h", "dpr", "expected", "image"),
    [
        (None, 1600, 900, 1.0, 0.8, (1280, 720)),
        (None, 1600, 900, 1.5, 0.8, (1280, 720)),
        (None, 2560, 1440, 1.0, 0.75, (1920, 1080)),
        (None, 1920, 1080, 1.0, 0.75, (1440, 810)),
        (None, 800, 600, 1.0, 1.0, (800, 600)),
        (640, 1600, 900, 1.0, 0.4, (640, 360)),
        (1280, 800, 600, 1.0, 1.0, (800, 600)),
    ],
)
def test_effective_scale_reference_values(
    width: int | None, css_w: int, css_h: int, dpr: float, expected: float, image: tuple[int, int]
) -> None:
    e = _effective_scale(width, css_w, css_h, dpr)
    assert e == pytest.approx(expected)
    assert (round(css_w * e), round(css_h * e)) == image


class _FakeShotCDP:
    def __init__(self) -> None:
        self.clips: list[dict[str, Any]] = []
        self.formats: list[str] = []

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert method == "Page.captureScreenshot" and params is not None
        self.clips.append(params["clip"])
        self.formats.append(params["format"])
        return {"data": "UE5H"}

    async def detach(self) -> None:
        pass


class _FakeShotPage:
    """Answers the viewport measurement and hands out a recording CDP session."""

    def __init__(self, width: float, height: float, dpr: float) -> None:
        self.view = {"width": width, "height": height, "dpr": dpr, "x": 3.0, "y": 4.0}
        self.cdp = _FakeShotCDP()
        self.context = self
        self.url = "https://example.com"

    async def evaluate(self, expression: str) -> dict[str, float]:
        return self.view

    async def new_cdp_session(self, page: Any) -> _FakeShotCDP:
        return self.cdp

    def is_closed(self) -> bool:
        return False


async def test_capture_clip_scale_is_effective_scale_over_dpr() -> None:
    brave = Brave(headless=True)
    page = _FakeShotPage(1600, 900, 1.5)
    e = _effective_scale(None, 1600, 900, 1.5)
    await brave._capture(page, page.cdp, page.view, e, fmt="png")  # type: ignore[arg-type]
    assert page.cdp.clips == [{"x": 3.0, "y": 4.0, "width": 1600, "height": 900, "scale": pytest.approx(0.8 / 1.5)}]


async def test_shot_reports_measured_scale_and_size(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    page = _FakeShotPage(2560, 1440, 1.0)
    result = await brave.shot(page, None, session="s")  # type: ignore[arg-type]
    assert result["buffer"] == b"PNG"
    assert result["mimeType"] == "image/png"
    assert result["scale"] == pytest.approx(0.75)
    assert result["viewport"] == {"width": 2560, "height": 1440}
    assert (result["imageWidth"], result["imageHeight"]) == (1920, 1080)
    assert page.cdp.clips[0]["scale"] == pytest.approx(0.75)

    narrow = await brave.shot(page, 640, session="s")  # type: ignore[arg-type]
    assert narrow["mimeType"] == "image/jpeg"
    assert narrow["scale"] == pytest.approx(0.25)
    assert (narrow["imageWidth"], narrow["imageHeight"]) == (640, 360)


async def test_save_shot_native_by_default_and_width_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    brave = Brave(headless=True)
    page = _FakeShotPage(1600, 900, 1.0)
    _, w, h = await brave._save_shot(page, full_page=False, width=None, fmt="png")  # type: ignore[arg-type]
    assert page.cdp.clips[-1]["scale"] == 1.0
    assert (w, h) == (1600, 900)
    _, w, h = await brave._save_shot(page, full_page=False, width=640, fmt="png")  # type: ignore[arg-type]
    assert page.cdp.clips[-1]["scale"] == pytest.approx(0.4)
    assert (w, h) == (640, 360)
    _, w, h = await brave._save_shot(page, full_page=False, width=1280, fmt="png")  # type: ignore[arg-type]
    assert page.cdp.clips[-1]["scale"] == pytest.approx(0.8)
    assert (w, h) == (1280, 720)
    hi = _FakeShotPage(1600, 900, 2.0)
    _, w, h = await brave._save_shot(hi, full_page=False, width=None, fmt="png")  # type: ignore[arg-type]
    assert hi.cdp.clips[-1]["scale"] == 1.0
    assert (w, h) == (3200, 1800)


async def test_zoom_env_is_ignored_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BRAVE_MCP_ZOOM", "abc")
    monkeypatch.delenv("BRAVE_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/brave-browser")
    brave = Brave(headless=False)

    class _Boom(Exception):
        pass

    def fail_start() -> Any:
        raise _Boom

    monkeypatch.setattr("roamr_mcp.browser.async_playwright", fail_start)
    for _ in range(2):
        with pytest.raises(_Boom):
            await brave._launch()
    err = capsys.readouterr().err
    assert err.count("BRAVE_MCP_ZOOM is ignored") == 1


async def test_zoom_env_never_raises_zoom_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRAVE_MCP_ZOOM", "abc")
    monkeypatch.delenv("BRAVE_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(BrowserError, match="brave-browser not found"):
        await Brave(headless=True)._launch()


# --- page scripts ------------------------------------------------------------


# --- read: source mode --------------------------------------------------------

_SOURCE_HTML = '<html><body><script id="embedded">{"marker":"SOURCE_OK"}</script>\ue000</body></html>'


class _SourcePage:
    def __init__(self) -> None:
        self.frames: list[Any] = []
        self.main_frame: Any = None  # read() checks `frame is page.main_frame` for the PDF branch
        self.url = "https://example.com"

    async def title(self) -> str:
        return "Page title"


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
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(FakePage()))
    # guards browser.py _save_shot: `if embeds_forbidden(...): raise BrowserError(...)` (real _save_shot runs)
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: True)
    with pytest.raises(BrowserError, match="embeds a site blocked"):
        await brave.call(
            "save_screenshot", {"tabId": "t", "path": "a.png"}, session="s", screenshot_dirs=[str(tmp_path)]
        )


async def test_save_screenshot_wiring_fullpage_overwrite_jpeg(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(FakePage()))
    shots: list[tuple[bool, int | None, str]] = []
    writes: list[bool] = []

    async def save_shot(page: Any, *, full_page: bool, width: int | None, fmt: str) -> tuple[bytes, int, int]:
        shots.append((full_page, width, fmt))
        return b"x", 100, 200

    def write(root: Any, parts: Any, filename: Any, data: bytes, *, overwrite: bool) -> Any:
        writes.append(overwrite)
        return tmp_path / "a.jpg"

    monkeypatch.setattr(brave, "_save_shot", save_shot)
    # guards browser.py save_screenshot: fullPage/overwrite pass-through and extension -> fmt mapping
    monkeypatch.setattr("roamr_mcp.browser.write_screenshot", write)
    dirs = [str(tmp_path)]
    await brave.call(
        "save_screenshot",
        {"tabId": "t", "path": "a.jpg", "fullPage": True, "overwrite": True},
        session="s",
        screenshot_dirs=dirs,
    )
    assert shots == [(True, None, "jpeg")]
    assert writes == [True]
    await brave.call("save_screenshot", {"tabId": "t", "path": "a.png"}, session="s", screenshot_dirs=dirs)
    assert shots[-1] == (False, None, "png")
    assert writes[-1] is False


class _FakeMouse:
    def __init__(self) -> None:
        self.clicks: list[tuple[Any, ...]] = []

    async def click(self, *args: Any, **kwargs: Any) -> None:
        self.clicks.append(args)

    async def move(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def down(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def up(self, *args: Any, **kwargs: Any) -> None:
        pass


class _FakePointPage:
    def __init__(self) -> None:
        self.mouse = _FakeMouse()
        self.url = "https://example.com/"


async def test_click_with_screenshot_returns_image(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    fake_page = _FakePointPage()
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))

    async def point(sess: _Session, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"page": fake_page, "x": 10.0, "y": 20.0}

    monkeypatch.setattr(brave, "point", point)

    async def shot(page: Any, width: int | None, *, session: str = "default") -> dict[str, Any]:
        return {
            "buffer": b"\x89PNG",
            "mimeType": "image/png",
            "scale": 0.75,
            "viewport": {"width": 2560, "height": 1440},
            "imageWidth": 1920,
            "imageHeight": 1080,
        }

    monkeypatch.setattr(brave, "shot", shot)

    result = await brave.call("click", {"tabId": "t", "x": 10, "y": 20, "screenshot": True}, session="s")
    assert result["clicked"] is True
    assert result["x"] == 10
    assert result["y"] == 20
    assert fake_page.mouse.clicks == [(10.0, 20.0)]
    assert "image" in result
    assert result["mimeType"] == "image/png"
    assert result["scale"] == 0.75
    assert result["viewport"] == {"width": 2560, "height": 1440}
    assert result["imageWidth"] == 1920
    assert result["imageHeight"] == 1080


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


def test_screenshot_log_env_flag_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAVE_MCP_SCREENSHOT_LOG", raising=False)
    assert Brave(headless=True)._screenshot_log is False
    monkeypatch.setenv("BRAVE_MCP_SCREENSHOT_LOG", "1")
    assert Brave(headless=True)._screenshot_log is True


async def test_shot_audits_only_when_screenshot_log_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    page = _FakeShotPage(2560, 1440, 1.0)
    audited: list[Any] = []
    monkeypatch.setattr(brave, "_audit_screenshot", lambda session, *a, **k: audited.append(session))
    brave._screenshot_log = False
    await brave.shot(page, None, session="s")  # type: ignore[arg-type]
    assert audited == []
    brave._screenshot_log = True
    await brave.shot(page, None, session="s")  # type: ignore[arg-type]
    assert audited == ["s"]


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
    default = tmp_path / ".local" / "share" / "roamr-mcp" / "screenshots"
    audit_dir = default / "_audit" / datetime.now(UTC).strftime("%Y-%m-%d") / _session_hash("sess-key")
    assert (audit_dir / "000.png").read_bytes() == b"PNGDATA"
    index = (audit_dir / "index.txt").read_text()
    assert "example.com/x?token=REDACTED" in index
    assert "secret" not in index


def test_audit_screenshot_failure_is_swallowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    brave = Brave(headless=True)
    brave._screenshot_log = True

    def boom(root: Any, parts: list[str], filename: str, data: bytes, *, overwrite: bool) -> Any:
        raise OSError("boom")

    monkeypatch.setattr("roamr_mcp.browser.write_screenshot", boom)
    page: Any = _AuditPage()
    with caplog.at_level(logging.ERROR, logger="roamr_mcp.browser"):
        brave._audit_screenshot("sess-key", page, b"x")
    assert any("audit screenshot write failed" in rec.getMessage() for rec in caplog.records)


# --- local view: initiator gate, route handler, file:// open ------------------

_VIRTUAL_PAGE = virtual_url("/tmp/x.html")  # noqa: S108 - string literal only, never opened


class FakeFrame:
    def __init__(self, url: str, parent_frame: "FakeFrame | None" = None, page: FakePage | None = None) -> None:
        self.url = url
        self.parent_frame = parent_frame
        self.page = page if page is not None else FakePage()


class FakeRequest:
    def __init__(
        self,
        *,
        url: str = _VIRTUAL_PAGE,
        nav: bool = False,
        frame: Any = None,
        frame_raises: bool = False,
    ) -> None:
        self.url = url
        self._nav = nav
        self._frame = frame
        self._frame_raises = frame_raises

    def is_navigation_request(self) -> bool:
        return self._nav

    @property
    def frame(self) -> Any:
        if self._frame_raises:
            raise RuntimeError("no frame")
        return self._frame


_INTERNET = FakeFrame("https://evil.example/")
_VIRTUAL_FRAME = FakeFrame(_VIRTUAL_PAGE)


def _token_case(url: str, token_url: str) -> tuple[FakeRequest, tuple[FakePage, str]]:
    page = FakePage()
    frame = FakeFrame("about:blank", page=page)
    return FakeRequest(url=url, nav=True, frame=frame), (page, token_url)


def _gate(brave: Brave, request_: FakeRequest, *, token: tuple[FakePage, str] | None = None) -> Any:
    if token is not None:
        brave._pending_nav[token[0]] = token[1]  # type: ignore[index]
    return brave._allow_local_request(request_)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("request_", "token"),
    [
        (FakeRequest(nav=True, frame=FakeFrame("about:blank")), None),
        (FakeRequest(nav=True, frame=FakeFrame("https://evil.example/")), None),
        (FakeRequest(nav=True, frame=None), None),
        (FakeRequest(nav=True, frame_raises=True), None),
        (FakeRequest(nav=False, frame=FakeFrame("https://evil.example/")), None),
        (FakeRequest(nav=True, frame=FakeFrame("about:blank", parent_frame=FakeFrame("https://evil.example/"))), None),
        _token_case(_VIRTUAL_PAGE, virtual_url("/tmp/a.html")),  # noqa: S108 - string literal only
    ],
)
async def test_allow_local_request_refuses(request_: FakeRequest, token: tuple[FakePage, str] | None) -> None:
    assert await _gate(Brave(headless=True), request_, token=token) is False


@pytest.mark.parametrize(
    ("request_", "token"),
    [
        _token_case(_VIRTUAL_PAGE, _VIRTUAL_PAGE),
        (FakeRequest(url=_VIRTUAL_PAGE, nav=True, frame=FakeFrame(_VIRTUAL_PAGE)), None),
        (FakeRequest(url=_VIRTUAL_PAGE, nav=False, frame=FakeFrame(_VIRTUAL_PAGE)), None),
        (
            FakeRequest(
                url=_VIRTUAL_PAGE, nav=True, frame=FakeFrame("about:blank", parent_frame=FakeFrame(_VIRTUAL_PAGE))
            ),
            None,
        ),
    ],
)
async def test_allow_local_request_allows(request_: FakeRequest, token: tuple[FakePage, str] | None) -> None:
    assert await _gate(Brave(headless=True), request_, token=token) is True


class _FakeGotoPage:
    def __init__(self, *, fail: bool = False, status: int | None = None) -> None:
        self._fail = fail
        self._status = status
        self.calls = 0

    async def goto(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self._fail:
            raise RuntimeError("boom")
        return SimpleNamespace(status=self._status) if self._status is not None else None


async def test_goto_clears_token_on_raise() -> None:
    brave = Brave(headless=True)
    page = _FakeGotoPage(fail=True)
    with pytest.raises(RuntimeError):
        await brave._goto(page, "https://x")  # type: ignore[arg-type]
    assert page not in brave._pending_nav  # type: ignore[comparison-overlap]


async def test_goto_returns_response_status() -> None:
    brave = Brave(headless=True)
    page = _FakeGotoPage(status=403)
    assert await brave._goto(page, "https://x") == 403  # type: ignore[arg-type]
    assert page not in brave._pending_nav  # type: ignore[comparison-overlap]


async def test_goto_returns_none_without_response() -> None:
    brave = Brave(headless=True)
    page = _FakeGotoPage()
    assert await brave._goto(page, "https://x") is None  # type: ignore[arg-type]


# --- screenshot scale -> coordinate conversion ---------------------------------


class _FakeCoordPage(_FakeEvalPage):
    url = "https://example.com"


def _coord_brave(monkeypatch: pytest.MonkeyPatch, page: Any) -> Brave:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    return brave


async def test_point_divides_xy_by_stored_scale(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    page = _FakeCoordPage({"width": 2560, "height": 1440, "dpr": 1.0, "x": 0, "y": 0})
    brave = _coord_brave(monkeypatch, page)
    brave._shot_scale[page] = {"scale": 0.75, "cssWidth": 2560, "cssHeight": 1440}  # type: ignore[index]
    target = await brave.point(_fake_session(), "t", {"x": 960, "y": 540})
    assert target["page"] is page
    assert target["x"] == pytest.approx(1280.0)
    assert target["y"] == pytest.approx(720.0)


async def test_point_raises_when_window_resized(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    page = _FakeCoordPage({"width": 1920, "height": 1080, "dpr": 1.0, "x": 0, "y": 0})
    brave = _coord_brave(monkeypatch, page)
    brave._shot_scale[page] = {"scale": 0.8, "cssWidth": 1600, "cssHeight": 900}  # type: ignore[index]
    with pytest.raises(BrowserError, match=r"The window was resized; take a new screenshot\."):
        await brave.point(_fake_session(), "t", {"x": 10, "y": 10})


async def test_point_without_screenshot_uses_css_pixels(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    page = _FakeCoordPage({"width": 1600, "height": 900, "dpr": 1.0, "x": 0, "y": 0})
    brave = _coord_brave(monkeypatch, page)
    target = await brave.point(_fake_session(), "t", {"x": 100, "y": 200})
    assert (target["x"], target["y"]) == (100.0, 200.0)
    with pytest.raises(BrowserError, match="Point outside the visible area"):
        await brave.point(_fake_session(), "t", {"x": 1700, "y": 10})


async def test_shot_stores_scale_and_save_shot_does_not(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    page = _FakeShotPage(2560, 1440, 1.0)
    await brave._save_shot(page, full_page=False, width=None, fmt="png")  # type: ignore[arg-type]
    assert page not in brave._shot_scale  # type: ignore[comparison-overlap]
    await brave.shot(page, None, session="s")  # type: ignore[arg-type]
    stored = brave._shot_scale[page]  # type: ignore[index]
    assert stored["scale"] == pytest.approx(0.75)
    assert (stored["cssWidth"], stored["cssHeight"]) == (2560, 1440)


async def test_goto_forget_page_and_history_clear_stored_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"scale": 0.8, "cssWidth": 1600, "cssHeight": 900}
    brave = Brave(headless=True)

    goto_page = _FakeGotoPage(fail=False)
    brave._shot_scale[goto_page] = dict(entry)  # type: ignore[index]
    await brave._goto(goto_page, "https://x")  # type: ignore[arg-type]
    assert goto_page not in brave._shot_scale  # type: ignore[comparison-overlap]

    gone = FakePage()
    brave._shot_scale[gone] = dict(entry)  # type: ignore[index]
    await brave._forget_page(_fake_session(), gone, "t")  # type: ignore[arg-type]
    assert gone not in brave._shot_scale  # type: ignore[comparison-overlap]

    hist = _FakeHistoryPage({"currentIndex": 0, "entries": [{}]})
    brave._shot_scale[hist] = dict(entry)  # type: ignore[index]
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(hist))
    await brave.call("history", {"tabId": "t", "action": "reload"}, session="s")
    assert hist not in brave._shot_scale  # type: ignore[comparison-overlap]


class FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = SimpleNamespace(url=url)
        self.fulfilled: list[dict[str, Any]] = []

    async def fulfill(self, **kwargs: Any) -> None:
        self.fulfilled.append(kwargs)


def _local_brave(monkeypatch: pytest.MonkeyPatch, root: Any, *, allow: bool = True) -> Brave:
    brave = Brave(headless=True)
    monkeypatch.setattr("roamr_mcp.browser.view_roots", lambda cwd=None, view_dirs=None: [root.resolve()])

    async def gate(_request: Any) -> bool:
        return allow

    monkeypatch.setattr(brave, "_allow_local_request", gate)
    return brave


def _open_brave(monkeypatch: pytest.MonkeyPatch, root: Any) -> Brave:
    brave = Brave(headless=True)
    monkeypatch.setattr("roamr_mcp.browser.view_roots", lambda cwd=None, view_dirs=None: [root.resolve()])
    return brave


def _assert_404(route: FakeRoute) -> None:
    assert route.fulfilled == [{"status": 404, "body": b"", "content_type": "text/plain"}]


async def test_route_local_refuses_non_virtual_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = _local_brave(monkeypatch, tmp_path)
    route = FakeRoute("https://example.com/a.html")
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    _assert_404(route)


async def test_route_local_gate_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    (tmp_path / "a.html").write_bytes(b"<p>x</p>")
    brave = _local_brave(monkeypatch, tmp_path, allow=False)
    route = FakeRoute(virtual_url(str(tmp_path.resolve() / "a.html")))
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    _assert_404(route)


async def test_route_local_refuses_wrong_extension(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    (tmp_path / "secret.env").write_bytes(b"KEY=1")
    brave = _local_brave(monkeypatch, tmp_path)
    route = FakeRoute(virtual_url(str(tmp_path.resolve() / "secret.env")))
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    _assert_404(route)


async def test_route_local_refuses_outside_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "out.html").write_bytes(b"x")
    brave = _local_brave(monkeypatch, root)
    route = FakeRoute(virtual_url(str(tmp_path.resolve() / "out.html")))
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    _assert_404(route)


async def test_route_local_serves_html(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    (tmp_path / "a.html").write_bytes(b"<p>hi</p>")
    brave = _local_brave(monkeypatch, tmp_path)
    route = FakeRoute(virtual_url(str(tmp_path.resolve() / "a.html")))
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    assert route.fulfilled == [{"status": 200, "body": b"<p>hi</p>", "content_type": "text/html"}]


async def test_route_local_oversize_body_is_404(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    (tmp_path / "a.html").write_bytes(b"x" * 200_000)
    monkeypatch.setattr("roamr_mcp.browser.MAX_BODY_BYTES", 100_000)
    brave = _local_brave(monkeypatch, tmp_path)
    route = FakeRoute(virtual_url(str(tmp_path.resolve() / "a.html")))
    await brave._route_local(_fake_session(), route)  # type: ignore[arg-type]
    _assert_404(route)


def test_open_target_maps_file_url_and_http(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = _open_brave(monkeypatch, tmp_path)
    page = str(tmp_path.resolve() / "p.html")
    (tmp_path / "p.html").write_bytes(b"x")
    assert brave._open_target("file://" + quote(page, safe="/"), cwd=None, view_dirs=[]) == virtual_url(page)
    assert brave._open_target("https://example.com/", cwd=None, view_dirs=[]) == "https://example.com/"


def test_open_target_refusals_are_path_free(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = _open_brave(monkeypatch, tmp_path)
    env = str(tmp_path.resolve() / ".env")
    (tmp_path / ".env").write_bytes(b"K=1")
    for target in ("/etc/passwd", env, str(tmp_path.resolve() / "missing.html")):
        with pytest.raises(BrowserError) as exc:
            brave._open_target(file_url(target), cwd=None, view_dirs=[])
        assert str(exc.value) == VIEW_DENIED
        assert target not in str(exc.value)


def test_open_target_roots_are_per_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr("roamr_mcp.local_view.TEMP_ROOT", tmp_path / "temp")
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    (dir_a / "p.html").write_bytes(b"x")
    url = file_url(str(dir_a / "p.html"))
    brave = Brave(headless=True)
    assert brave._open_target(url, cwd=str(dir_a), view_dirs=[]) == virtual_url(str(dir_a / "p.html"))
    with pytest.raises(BrowserError) as exc:
        brave._open_target(url, cwd=str(dir_b), view_dirs=[])
    assert str(exc.value) == VIEW_DENIED


async def test_route_local_roots_are_per_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr("roamr_mcp.local_view.TEMP_ROOT", tmp_path / "temp")

    async def gate(_request: Any) -> bool:
        return True

    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_allow_local_request", gate)
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    (dir_a / "p.html").write_bytes(b"<p>hi</p>")
    url = virtual_url(str(dir_a / "p.html"))
    route_a = FakeRoute(url)
    await brave._route_local(_fake_session(cwd=str(dir_a)), route_a)  # type: ignore[arg-type]
    assert route_a.fulfilled == [{"status": 200, "body": b"<p>hi</p>", "content_type": "text/html"}]
    route_b = FakeRoute(url)
    await brave._route_local(_fake_session(cwd=str(dir_b)), route_b)  # type: ignore[arg-type]
    _assert_404(route_b)


async def test_request_updates_only_its_own_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    sess_a = _fake_session()
    sess_b = _fake_session()
    brave.contexts["A"] = sess_a
    brave.contexts["B"] = sess_b

    async def fake_tabs(sess: Any) -> list[Any]:
        return []

    monkeypatch.setattr(brave, "tabs", fake_tabs)
    await brave.call("tabs", {}, session="A", cwd="/dir/a", view_dirs=["/va"])
    await brave.call("tabs", {}, session="B", cwd="/dir/b", view_dirs=["/vb"])
    assert sess_a.cwd == "/dir/a" and sess_a.view_dirs == ["/va"]
    assert sess_b.cwd == "/dir/b" and sess_b.view_dirs == ["/vb"]


async def test_open_file_url_refused_without_launching(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = _open_brave(monkeypatch, tmp_path)
    (tmp_path / "x.env").write_bytes(b"K=1")
    with pytest.raises(BrowserError, match=VIEW_DENIED):
        await brave.call("open", {"url": file_url(str(tmp_path.resolve() / "x.env"))})
    assert brave.launches == 0


# --- visited key / file:// form -----------------------------------------------


def test_visit_key_strips_fragment_and_redacts() -> None:
    assert _visit_key("https://x/p#a") == _visit_key("https://x/p#b") == "https://x/p"
    assert _visit_key("https://x/p?token=s#frag") == "https://x/p?token=REDACTED"
    assert _visit_key("file:///tmp/a.html") == "file:///tmp/a.html"


async def test_watch_records_file_form_for_virtual_origin() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    handlers: dict[str, Any] = {}
    main = FakeFrame(virtual_url("/tmp/x.html"))  # noqa: S108 - string literal only

    class WatchedPage:
        main_frame = main

        def on(self, event: str, handler: Any) -> None:
            handlers[event] = handler

        def is_closed(self) -> bool:
            return False

        async def title(self) -> str:
            return "t"

    page: Any = WatchedPage()
    brave._watch(sess, page)
    handlers["framenavigated"](main)
    await asyncio.sleep(0)
    assert "file:///tmp/x.html" in sess.visited
    assert not any(k.startswith(VIRTUAL_ORIGIN) for k in sess.visited)


async def test_watch_records_redacted_network_and_caps_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    handlers: dict[str, Any] = {}

    class WatchedPage:
        main_frame = FakeFrame("https://x.example/")

        def on(self, event: str, handler: Any) -> None:
            handlers[event] = handler

    page: Any = WatchedPage()
    brave._watch(sess, page)
    log = sess.logs[page]

    def response(url: str) -> Any:
        request = SimpleNamespace(url=url, method="GET", resource_type="xhr")
        return SimpleNamespace(request=request, status=200)

    # guards browser.py on_response: redact_url(request.url)
    handlers["response"](response("https://x.example/v?token=SECRETVALUE"))
    assert len(log["network"]) == 1
    assert "token=REDACTED" in log["network"][0]["url"]
    assert "SECRETVALUE" not in log["network"][0]["url"]
    # guards browser.py on_requestfailed: redact_url(request.url)
    handlers["requestfailed"](
        SimpleNamespace(url="https://x.example/v?auth=SECRET", method="GET", resource_type="xhr", failure="boom")
    )
    assert "auth=REDACTED" in log["network"][1]["url"]
    assert "SECRET" not in log["network"][1]["url"].replace("REDACTED", "")
    # guards browser.py push: `if len(list_) > _RING: del list_[0]`
    monkeypatch.setattr("roamr_mcp.browser._RING", 5)
    log["network"].clear()
    for i in range(7):
        handlers["response"](response(f"https://x.example/{i}"))
    assert len(log["network"]) == 5
    assert log["network"][0]["url"] == "https://x.example/2"
    assert log["network"][-1]["url"] == "https://x.example/6"


async def test_watch_sets_pdf_doc_from_normalised_content_type() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    handlers: dict[str, Any] = {}

    class WatchedPage:
        main_frame = FakeFrame("https://x.example/doc.pdf")

        def on(self, event: str, handler: Any) -> None:
            handlers[event] = handler

    page: Any = WatchedPage()
    brave._watch(sess, page)

    def response(content_type: str) -> Any:
        request = SimpleNamespace(
            url="https://x.example/doc.pdf",
            method="GET",
            resource_type="document",
            frame=page.main_frame,
            is_navigation_request=lambda: True,
        )
        return SimpleNamespace(request=request, status=200, headers={"content-type": content_type})

    # guards browser.py on_response content-type normalisation: media type only
    # (parameters and case ignored), no false positive from prefix match
    for content_type in ("application/pdf; charset=binary", "Application/PDF", "application/pdf"):
        handlers["response"](response(content_type))
        assert brave._pdf_doc[page]
    for content_type in ("text/html", "application/pdfx"):
        handlers["response"](response(content_type))
        assert not brave._pdf_doc[page]


class _FakeDialog:
    """A dialog-like object recording whether it was accepted or dismissed."""

    def __init__(self, type_: str, message: str) -> None:
        self.type = type_
        self.message = message
        self.accepted = 0
        self.dismissed = 0

    async def accept(self) -> None:
        self.accepted += 1

    async def dismiss(self) -> None:
        self.dismissed += 1


def _dialog_watch_page(handlers: dict[str, Any]) -> Any:
    class WatchedPage:
        main_frame = FakeFrame("https://x.example/")

        def on(self, event: str, handler: Any) -> None:
            handlers[event] = handler

    return WatchedPage()


async def test_watch_dialog_records_caps_message_and_resolves() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    handlers: dict[str, Any] = {}
    page = _dialog_watch_page(handlers)
    brave._watch(sess, page)
    assert sess.dialogs[page] == []

    # guards browser.py on_dialog: record entry, 500-char message cap,
    # accept only alert/beforeunload, dismiss everything else
    alert = _FakeDialog("alert", "hello")
    beforeunload = _FakeDialog("beforeunload", "leave?")
    confirm = _FakeDialog("confirm", "sure?")
    prompt = _FakeDialog("prompt", "name?")
    other = _FakeDialog("anything-else", "x")
    for dialog in (alert, beforeunload, confirm, prompt, other):
        handlers["dialog"](dialog)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    entries = sess.dialogs[page]
    assert [e["type"] for e in entries] == ["alert", "beforeunload", "confirm", "prompt", "anything-else"]
    assert all(e["at"] for e in entries)
    long_dialog = _FakeDialog("alert", "y" * 600)
    handlers["dialog"](long_dialog)
    assert entries[-1]["message"] == "y" * 500
    assert [d.accepted for d in (alert, beforeunload, confirm, prompt, other)] == [1, 1, 0, 0, 0]
    assert [d.dismissed for d in (alert, beforeunload, confirm, prompt, other)] == [0, 0, 1, 1, 1]


async def test_watch_dialog_cap_drops_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("roamr_mcp.browser._DIALOG_CAP", 3)
    brave = Brave(headless=True)
    sess = _fake_session()
    handlers: dict[str, Any] = {}
    page = _dialog_watch_page(handlers)
    brave._watch(sess, page)
    for i in range(5):
        handlers["dialog"](_FakeDialog("alert", f"m{i}"))
    assert [e["message"] for e in sess.dialogs[page]] == ["m2", "m3", "m4"]


async def test_console_network_filters_only_errors_filter_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"debug": true, "protection": "standard"}')
    brave = Brave(headless=True)
    sess = _fake_session()
    page: Any = FakePage()
    sess.logs[page] = {
        "console": [
            {"type": "log", "text": "hello"},
            {"type": "error", "text": "Boom one"},
            {"type": "pageerror", "text": "Crash"},
            {"type": "warning", "text": "careful"},
        ],
        "network": [
            {"method": "GET", "url": "https://a.example/ok", "status": 200},
            {"method": "GET", "url": "https://a.example/missing", "status": 404},
            {"method": "GET", "url": "https://b.example/down", "failed": "net::ERR"},
            {"method": "GET", "url": "https://b.example/redir", "status": 302},
        ],
    }
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))

    async def run(method: str, **extra: Any) -> dict[str, Any]:
        return await brave.call(method, {"tabId": "t", **extra}, session="s")  # type: ignore[no-any-return]

    # guards browser.py console/network onlyErrors / filter / limit handling
    res = await run("console", onlyErrors=True)
    assert [e["text"] for e in res["entries"]] == ["Boom one", "Crash"]
    assert res["total"] == 2
    res = await run("network", onlyErrors=True)
    assert [e["url"] for e in res["entries"]] == ["https://a.example/missing", "https://b.example/down"]
    res = await run("network", filter="B.EXAMPLE")
    assert [e["url"] for e in res["entries"]] == ["https://b.example/down", "https://b.example/redir"]
    res = await run("console", filter="BOOM")
    assert [e["text"] for e in res["entries"]] == ["Boom one"]
    res = await run("network", limit=1)
    assert res["total"] == 4
    assert [e["url"] for e in res["entries"]] == ["https://b.example/redir"]


async def test_click_carries_bot_check_fields(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    fake_page = _FakePointPage()
    fake_page.url = "https://www.google.com/sorry/index"
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))

    async def point(sess: _Session, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"page": fake_page, "x": 10.0, "y": 20.0}

    monkeypatch.setattr(brave, "point", point)
    # guards browser.py coordinate-click `**self._bot_check_fields(target["page"].url)`
    result = await brave.call("click", {"tabId": "t", "x": 10, "y": 20}, session="s")
    assert result["clicked"] is True
    assert result["botCheck"] is True
    assert result["hint"]


class _FakeKeyboard:
    async def press(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def type(self, *_args: Any, **_kwargs: Any) -> None:
        return None


async def test_key_carries_bot_check_fields(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"protection": "standard"}')
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    fake_page = _FakePointPage()
    fake_page.url = "https://www.google.com/sorry/index"
    fake_page.keyboard = _FakeKeyboard()  # type: ignore[attr-defined]
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))
    # guards browser.py key: `**self._bot_check_fields(page.url)`
    result = await brave.call("key", {"tabId": "t", "keys": ["Enter"]}, session="s")
    assert result["pressed"] == 1
    assert result["botCheck"] is True
    assert result["hint"]
    assert brave._search.cooling("Google") is True


def test_virtual_origin_is_agent_visible() -> None:
    assert agent_visible(virtual_url("/tmp/x.html"), [], None) is True  # noqa: S108


# --- search throttle, cool-down, bot-check flag, note, sourcesLine ------------

_BRAVE_SEARCH = "https://search.brave.com/search?q=x"


class _NavPage:
    """A page whose goto succeeds (optionally with a status) or raises (optionally an error)."""

    def __init__(self, url: str, *, status: int | None = None, error: BaseException | None = None) -> None:
        self.url = url
        self._status = status
        self._error = error

    async def goto(self, *args: Any, **kwargs: Any) -> Any:
        if self._error is not None:
            raise self._error
        return SimpleNamespace(status=self._status) if self._status is not None else None


class _NavContext:
    def __init__(self, page: _NavPage) -> None:
        self.pages: list[Any] = [page]
        self._page = page

    async def new_page(self) -> _NavPage:
        return self._page


def _record_gap(monkeypatch: pytest.MonkeyPatch, brave: Brave) -> list[int]:
    calls: list[int] = []

    async def wait_gap() -> None:
        calls.append(1)

    monkeypatch.setattr(brave._search, "wait_gap", wait_gap)
    return calls


async def test_open_throttles_search_results_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    calls = _record_gap(monkeypatch, brave)
    for url, expected in ((_BRAVE_SEARCH, 1), ("https://example.com/", 1)):
        sess = _fake_session(context=_NavContext(_NavPage(url)))
        monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
        await brave.call("open", {"url": url}, session="s")
        assert len(calls) == expected


async def test_cooling_engine_refuses_search_without_launching(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    brave._search.record_bot_check("Brave")
    for method in ("open", "navigate"):
        with pytest.raises(BrowserError) as exc:
            await brave.call(method, {"url": _BRAVE_SEARCH, "tabId": "t"})
        assert str(exc.value) == brave._search.refusal("Brave")
    assert brave.launches == 0
    sess = _fake_session(context=_NavContext(_NavPage("https://example.com/")))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call("open", {"url": "https://example.com/"}, session="s")
    assert result["url"] == "https://example.com/"


async def test_open_flags_google_sorry_redirect(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    _record_gap(monkeypatch, brave)
    sess = _fake_session(context=_NavContext(_NavPage("https://www.google.com/sorry/index")))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call("open", {"url": "https://www.google.com/search?q=x"}, session="s")
    assert result["botCheck"] is True
    assert result["hint"]
    assert brave._search.cooling("Google") is True


@pytest.mark.parametrize("status", [403, 429])
async def test_open_rendered_block_flags_bot_check_and_cools_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, status: int
) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    _record_gap(monkeypatch, brave)
    sess = _fake_session(context=_NavContext(_NavPage(_BRAVE_SEARCH, status=status)))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call("open", {"url": _BRAVE_SEARCH}, session="s")
    assert result["botCheck"] is True
    assert result["hint"]
    assert "probable" not in result
    assert brave._search.cooling("Brave") is True


async def test_open_rendered_403_on_non_engine_url_does_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    sess = _fake_session(context=_NavContext(_NavPage("https://example.com/", status=403)))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    result = await brave.call("open", {"url": "https://example.com/"}, session="s")
    assert "botCheck" not in result
    assert brave._search.cooling("Brave") is False


async def test_open_goto_failure_on_engine_url_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    _record_gap(monkeypatch, brave)
    error = RuntimeError("net::ERR_HTTP_RESPONSE_CODE_FAILURE at https://search.brave.com/search?q=x")
    sess = _fake_session(context=_NavContext(_NavPage(_BRAVE_SEARCH, error=error)))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    with pytest.raises(BrowserError) as exc:
        await brave.call("open", {"url": _BRAVE_SEARCH}, session="s")
    assert str(exc.value) == brave._search.block_message("Brave", "error")
    assert brave._search.cooling("Brave") is True


async def test_navigate_goto_failure_on_non_engine_url_reraised(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    error = RuntimeError("net::ERR_HTTP_RESPONSE_CODE_FAILURE at https://example.com/")
    page = _NavPage("https://example.com/", error=error)
    sess = _fake_session(context=_NavContext(page))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    with pytest.raises(RuntimeError) as exc:
        await brave.call("navigate", {"url": "https://example.com/", "tabId": "t"}, session="s")
    assert exc.value is error  # unchanged, not wrapped
    assert brave._search.cooling("Brave") is False
    assert brave._search.cooling("DuckDuckGo") is False


async def test_open_goto_failure_plain_error_reraised(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    _record_gap(monkeypatch, brave)
    error = RuntimeError("boom")
    sess = _fake_session(context=_NavContext(_NavPage(_BRAVE_SEARCH, error=error)))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    with pytest.raises(RuntimeError) as exc:
        await brave.call("open", {"url": _BRAVE_SEARCH}, session="s")
    assert exc.value is error  # unchanged, not wrapped
    assert brave._search.cooling("Brave") is False


async def test_history_flags_bot_check_from_url(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    page = _FakeHistoryPage({"currentIndex": 0, "entries": [{}]}, url="https://consent.google.com/x")
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    result = await brave.call("history", {"tabId": "t", "action": "reload"}, session="s")
    assert result["botCheck"] is True
    assert brave._search.cooling("Google") is True


async def _empty_properties() -> dict[str, Any]:
    return {}


class _ReadResult:
    def __init__(self, href: str, text: str, items: list[dict[str, Any]] | None = None) -> None:
        self._data = {"href": href, "text": text, "items": items if items is not None else []}

    async def evaluate(self, expr: str) -> dict[str, Any]:
        return self._data

    async def get_property(self, name: str) -> Any:
        return SimpleNamespace(get_properties=_empty_properties)

    async def dispose(self) -> None:
        pass


class _ReadFrame:
    def __init__(self, href: str, text: str, items: list[dict[str, Any]] | None = None) -> None:
        self.result = _ReadResult(href, text, items)

    async def evaluate_handle(self, expr: str) -> _ReadResult:
        return self.result


def _text_read(href: str, text: str) -> _TextRead:
    return _TextRead(
        data={
            "href": href,
            "docId": 0.0,
            "text": text,
            "hiddenTextRemoved": 0,
            "hiddenSample": "",
            "hiddenSrOnly": 0,
            "detectionCapped": False,
        },
        cdp=None,
        context_id=None,
        entry_id=None,
    )


async def _stable(page: Any, frame: Any, tread: Any) -> bool:
    return True


async def _read(
    monkeypatch: pytest.MonkeyPatch,
    brave: Brave,
    href: str,
    text: str,
    items: list[dict[str, Any]] | None = None,
    args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fake_page = _SourcePage()
    fake_page.url = href
    fake_frame = _ReadFrame(href, text, items)

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return _text_read(href, text)

    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    read_args: dict[str, Any] = {"tabId": "t"}
    if args:
        read_args.update(args)
    return await brave.read(_fake_session(), read_args)


async def test_read_adds_note_only_on_search_results(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    search = await _read(monkeypatch, brave, _BRAVE_SEARCH, "x" * 1500)
    assert search["note"] == SEARCH_NOTE
    assert "botCheck" not in search
    other = await _read(monkeypatch, brave, "https://example.com/", "hello")
    assert "note" not in other
    assert brave._search.cooling("Brave") is False


async def test_read_flags_bot_check_text(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    result = await _read(monkeypatch, brave, _BRAVE_SEARCH, "Verifying you're not a bot")
    assert result["botCheck"] is True
    assert result["hint"]
    assert result["note"] == SEARCH_NOTE
    assert brave._search.cooling("Brave") is True


async def test_read_probable_flag_sets_probable_and_hint_no_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    result = await _read(monkeypatch, brave, _BRAVE_SEARCH, "sparse")
    assert result["botCheck"] is True
    assert result["probable"] is True
    assert result["hint"] == brave._search.probable_hint("Brave")
    assert result["note"] == SEARCH_NOTE
    assert brave._search.cooling("Brave") is False


async def test_read_probable_uses_unfiltered_control_count(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    items = [{"label": f"link{i}"} for i in range(12)]
    result = await _read(
        monkeypatch,
        brave,
        _BRAVE_SEARCH,
        "sparse",
        items=items,
        args={"controlFilter": "zzz_nomatch"},
    )
    assert result["controlsTotal"] == 0  # the filter matches nothing
    assert "probable" not in result  # but the unfiltered count (12) suppresses the flag
    assert "botCheck" not in result


async def test_read_source_skips_probable(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)

    class _Frame(_SourceFrame):
        async def evaluate(self, expr: str) -> dict[str, str]:
            return {"href": _BRAVE_SEARCH, "html": "<p>sparse</p>"}

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return _SourcePage(), _Frame(), SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    result = await brave.read(_fake_session(), {"tabId": "t", "source": True})
    assert "probable" not in result
    assert "botCheck" not in result


async def test_read_probable_logs_once_with_redacted_url_and_no_body(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    brave = Brave(headless=True)
    url = "https://search.brave.com/search?q=cats&token=SECRETVALUE"
    with caplog.at_level(logging.WARNING, logger="roamr_mcp.browser"):
        result = await _read(monkeypatch, brave, url, "sparse body text")
    assert result["probable"] is True
    warnings = [r for r in caplog.records if r.name == "roamr_mcp.browser" and r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "Brave" in message
    assert "token=REDACTED" in message
    assert "SECRETVALUE" not in message
    assert "sparse body text" not in message


def test_drain_dialogs_moves_pending_and_clears() -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    page: Any = FakePage()
    pending: list[dict[str, Any]] = [{"type": "alert", "message": "hi", "at": "now"}]
    sess.dialogs[page] = pending
    result = brave._drain_dialogs(sess, page, {"clicked": True})
    # guards browser.py _drain_dialogs: copy into result, clear the pending list
    assert result == {"clicked": True, "dialogs": [{"type": "alert", "message": "hi", "at": "now"}]}
    assert pending == []
    empty = brave._drain_dialogs(sess, page, {"clicked": True})
    assert empty == {"clicked": True}  # nothing pending: no dialogs key, result unchanged


async def test_read_delivers_pending_dialogs_and_keeps_them_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    href = "https://example.com/"
    text = "hello"
    fake_page: Any = _SourcePage()
    fake_page.url = href
    fake_frame = _ReadFrame(href, text)
    sess = _fake_session()

    async def frame(_sess: Any, _tab_id: str, _frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)

    async def _read_text(_page: Any, _frame: Any) -> _TextRead:
        return _text_read(href, text)

    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)

    sess.dialogs[fake_page] = [{"type": "alert", "message": "hi", "at": "now"}]
    result = await brave.read(sess, {"tabId": "t"})
    # guards browser.py read: the drain on the successful text-mode return
    assert result["dialogs"] == [{"type": "alert", "message": "hi", "at": "now"}]
    assert sess.dialogs[fake_page] == []

    # error path (CHANGED): dialogs stay pending and are delivered by the next call
    again = [{"type": "confirm", "message": "sure?", "at": "later"}]
    sess.dialogs[fake_page] = again
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: False)
    with pytest.raises(BrowserError):
        await brave.read(sess, {"tabId": "t"})
    assert sess.dialogs[fake_page] == again


async def test_read_source_adds_note_and_flags_bot_check(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    html = "<p>Verifying you're not a bot</p>"

    class _Frame(_SourceFrame):
        async def evaluate(self, expr: str) -> dict[str, str]:
            return {"href": _BRAVE_SEARCH, "html": html}

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return _SourcePage(), _Frame(), SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    result = await brave.read(_fake_session(), {"tabId": "t", "source": True})
    assert result["note"] == SEARCH_NOTE
    assert result["botCheck"] is True
    assert brave._search.cooling("Brave") is True


# --- read: article mode --------------------------------------------------------


class _ArticleFrame:
    async def evaluate(self, expr: str) -> dict[str, str]:
        return {"href": "https://example.com/", "html": "<html><body><p>hi</p></body></html>"}


class _ArticleReader:
    async def extract(self, html: str, visible: str) -> dict[str, Any]:
        return {"title": "T", "author": "", "date": "", "body": "Body text", "articleHiddenRemoved": 0}


async def test_read_article_returns_article_fields_without_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    fake_page = _SourcePage()  # weak-referenceable: read() now looks the page up in sess.dialogs

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, _ArticleFrame(), SimpleNamespace(blocked=[])

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return _text_read("https://example.com/", "visible text")

    async def _article_reader() -> Any:
        return _ArticleReader()

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_article_reader", _article_reader)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    result = await brave.read(_fake_session(), {"tabId": "t", "mode": "article", "maxChars": 6000})
    assert result["text"] == "Body text"
    assert result["title"] == "T"
    assert result["articleHiddenRemoved"] == 0
    assert "controls" not in result
    assert "controlOffset" not in result
    assert "frames" not in result
    with pytest.raises(BrowserError, match="incompatible"):
        await brave.read(_fake_session(), {"tabId": "t", "mode": "article", "source": True})


async def test_reader_started_lazily_and_closed_on_shutdown() -> None:
    brave = Brave(headless=True)
    assert brave._reader is None
    r = await brave._article_reader()
    assert brave._reader is r
    r2 = await brave._article_reader()
    assert r2 is r
    await brave.close()
    assert brave._reader is None

    brave2 = Brave(headless=True)
    rr = await brave2._article_reader()
    proc = rr._proc
    assert proc is not None and proc.returncode is None  # worker alive
    await brave2.close()
    assert proc.returncode is not None  # worker terminated


# --- detection: isolated-world text read, stability check, coercion -----------


class _ReadCDPSession:
    """Fake CDP session answering the isolated-world read protocol."""

    def __init__(self) -> None:
        self.detached = False
        self.calls: list[str] = []

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(method)
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame-1"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 7}
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 0, "entries": [{"id": 99}]}
        if method == "Runtime.evaluate":
            expr = (params or {}).get("expression", "")
            # VISIBLE_TEXT also contains "href:", so only the exact probe prefix marks the stability probe.
            if expr.startswith("({href:"):
                return {"result": {"value": {"href": "https://example.com/", "docId": 0.0}}}
            return {
                "result": {
                    "value": {
                        "href": "https://example.com/",
                        "docId": 0.0,
                        "text": "hello",
                        "hiddenTextRemoved": 0,
                        "hiddenSrOnly": 0,
                        "hiddenSample": "",
                        "detectionCapped": False,
                    }
                }
            }
        raise AssertionError(f"unexpected method {method}")

    async def detach(self) -> None:
        self.detached = True


class _NoWorldCDP(_ReadCDPSession):
    """createIsolatedWorld fails: the read must fall back to the main world."""

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Page.createIsolatedWorld":
            raise RuntimeError("no isolated world")
        return await super().send(method, params)


class _DeadEvalCDP(_ReadCDPSession):
    """Runtime.evaluate fails: the read must raise CHANGED instead of falling back."""

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Runtime.evaluate":
            raise RuntimeError("execution context destroyed")
        return await super().send(method, params)


class _MovedCDP(_ReadCDPSession):
    """The page navigated since the read: a different history entry id and/or href."""

    def __init__(self, entry_id: int, href: str) -> None:
        super().__init__()
        self._entry_id = entry_id
        self._href = href

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 0, "entries": [{"id": self._entry_id}]}
        if method == "Runtime.evaluate":
            return {"result": {"value": {"href": self._href, "docId": 0.0}}}
        return await super().send(method, params)


class _ReadContext:
    def __init__(self, cdp: "_ReadCDPSession") -> None:
        self.cdp = cdp

    async def new_cdp_session(self, page: Any) -> "_ReadCDPSession":
        return self.cdp


class _ReadPage:
    def __init__(self, cdp: "_ReadCDPSession") -> None:
        self.context = _ReadContext(cdp)
        self.frames: list[Any] = []
        self.main_frame: Any = SimpleNamespace()


class _EvalFrame:
    """Main-world frame fake: answers any expression with a matching extractor result."""

    async def evaluate(self, expr: str) -> dict[str, Any]:
        return {
            "href": "https://example.com/",
            "docId": 0.0,
            "text": "hello",
            "hiddenTextRemoved": 0,
            "hiddenSrOnly": 0,
            "hiddenSample": "",
            "detectionCapped": False,
        }


class _MovedFrame:
    """Main-world probe that sees a different href than the read."""

    async def evaluate(self, expr: str) -> dict[str, Any]:
        return {"href": "https://other/", "docId": 0.0}


def test_coerce_validates_and_defaults() -> None:
    data = _coerce(
        {
            "href": "h",
            "text": "t",
            "docId": 1.5,
            "hiddenTextRemoved": 3,
            "hiddenSrOnly": 9,
            "hiddenSample": "x",
            "detectionCapped": True,
        }
    )
    assert data["docId"] == 1.5
    assert data["hiddenTextRemoved"] == 3
    assert data["hiddenSrOnly"] == 3  # clamped to hiddenTextRemoved
    assert data["hiddenSample"] == "x"
    assert data["detectionCapped"] is True

    with pytest.raises(BrowserError) as exc:
        _coerce({})
    assert str(exc.value) == CHANGED

    data = _coerce(
        {"href": "h", "text": "t", "docId": True, "hiddenTextRemoved": True, "hiddenSrOnly": True, "detectionCapped": 1}
    )
    assert data["docId"] == 0  # bool is not a number here
    assert data["hiddenTextRemoved"] == 0
    assert data["hiddenSrOnly"] == 0
    assert data["detectionCapped"] is False


async def test_read_text_isolated_world_success() -> None:
    brave = Brave(headless=True)
    cdp = _ReadCDPSession()
    page = _ReadPage(cdp)
    tread = await brave._read_text(page, page.main_frame)  # type: ignore[arg-type]
    assert tread.data["text"] == "hello"
    assert tread.cdp is cdp  # type: ignore[comparison-overlap]
    assert tread.context_id == 7
    assert tread.entry_id == 99


async def test_read_text_fallback_on_create_isolated_world_failure() -> None:
    brave = Brave(headless=True)
    cdp = _NoWorldCDP()
    page = _ReadPage(cdp)
    frame = _EvalFrame()
    page.main_frame = frame
    tread = await brave._read_text(page, frame)  # type: ignore[arg-type]
    assert tread.cdp is None
    assert tread.data["text"] == "hello"
    assert cdp.detached is True


async def test_read_text_changed_on_runtime_evaluate_failure() -> None:
    brave = Brave(headless=True)
    cdp = _DeadEvalCDP()
    page = _ReadPage(cdp)
    with pytest.raises(BrowserError) as exc:
        await brave._read_text(page, page.main_frame)  # type: ignore[arg-type]
    assert str(exc.value) == CHANGED
    assert cdp.detached is True


async def test_read_text_subframe_uses_main_world() -> None:
    brave = Brave(headless=True)
    cdp = _ReadCDPSession()
    page = _ReadPage(cdp)
    frame = _EvalFrame()  # a different object: not page.main_frame
    tread = await brave._read_text(page, frame)  # type: ignore[arg-type]
    assert tread.cdp is None
    assert tread.data["text"] == "hello"


async def test_text_stable_entry_id_mismatch() -> None:
    brave = Brave(headless=True)
    cdp = _MovedCDP(entry_id=123, href="https://example.com/")
    page = _ReadPage(cdp)
    tread = _text_read("https://example.com/", "hello")
    tread.cdp = cdp  # type: ignore[assignment]
    tread.context_id = 7
    tread.entry_id = 99  # captured before the read; the page has since navigated
    assert await brave._text_stable(page, page.main_frame, tread) is False  # type: ignore[arg-type]


async def test_text_stable_href_mismatch() -> None:
    brave = Brave(headless=True)
    cdp = _MovedCDP(entry_id=99, href="https://other/")
    page = _ReadPage(cdp)
    tread = _text_read("https://example.com/", "hello")
    tread.cdp = cdp  # type: ignore[assignment]
    tread.context_id = 7
    tread.entry_id = 99  # the entry id matches; only the href differs
    assert await brave._text_stable(page, page.main_frame, tread) is False  # type: ignore[arg-type]


async def test_text_stable_fallback_compares() -> None:
    brave = Brave(headless=True)
    page = _ReadPage(_ReadCDPSession())
    tread = _text_read("https://example.com/", "hello")  # cdp is None: the fallback path
    assert await brave._text_stable(page, _EvalFrame(), tread) is True  # type: ignore[arg-type]
    assert await brave._text_stable(page, _MovedFrame(), tread) is False  # type: ignore[arg-type]


async def test_read_detaches_cdp_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    cdp = _ReadCDPSession()
    page = _ReadPage(cdp)
    frame = _ReadFrame("https://example.com/", "hello")
    tread = _TextRead(
        data={
            "href": "https://example.com/",
            "docId": 0.0,
            "text": "hello",
            "hiddenTextRemoved": 0,
            "hiddenSample": "",
            "hiddenSrOnly": 0,
            "detectionCapped": False,
        },
        cdp=cdp,  # type: ignore[arg-type]
        context_id=7,
        entry_id=99,
    )

    async def stub_frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return page, frame, SimpleNamespace(blocked=[])

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return tread

    monkeypatch.setattr(brave, "frame", stub_frame)
    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    result = await brave.read(_fake_session(), {"tabId": "t"})
    assert cdp.detached is True
    assert "hiddenTextRemoved" in result


async def _trace(monkeypatch: pytest.MonkeyPatch, urls: list[str], entries: list[str]) -> dict[str, Any]:
    brave = Brave(headless=True)
    sess = _fake_session()
    for url in urls:
        sess.visited[url] = {"url": url, "title": ""}
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    payload = {"entries": [{"url": url, "summary": "s"} for url in entries]}
    return cast(dict[str, Any], await brave.call("trace", payload, session="s"))


async def test_sources_line_joins_in_visit_order_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = "https://example.com/a", "https://example.com/b"
    result = await _trace(monkeypatch, [a, b], [b, a, b])
    assert result["sourcesLine"] == f"Sources: {a} · {b}"
    assert (await _trace(monkeypatch, [a], ["https://example.com/nope"]))["sourcesLine"] == "Sources: "


async def test_sources_line_caps_at_eight_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [f"https://example.com/{i}" for i in range(10)]
    result = await _trace(monkeypatch, urls, urls)
    assert result["sourcesLine"] == "Sources: " + " · ".join(urls[:8])


async def test_sources_line_caps_at_600_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [f"https://example.com/{i}/" + "x" * 190 for i in range(5)]
    result = await _trace(monkeypatch, urls, urls)
    line = result["sourcesLine"]
    assert len(line) <= 600
    assert line == "Sources: " + " · ".join(urls[:2])


# --- visibility / blocking checks (real checks, only fakes around them) --------

_BLOCKED = '{"blocked": ["bank.de"]}'


class _RedirectPage:
    """A page whose goto() ends on a different URL, like a server-side redirect."""

    def __init__(self, final_url: str) -> None:
        self.url = "about:blank"
        self._final = final_url
        self.closed = False

    async def goto(self, *args: Any, **kwargs: Any) -> Any:
        self.url = self._final
        return SimpleNamespace(status=200)

    async def close(self) -> None:
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed


def _stub_new_page(page: Any) -> Any:
    async def new_page() -> Any:
        return page

    return new_page


# guards browser.py ~1319-1326: open() closes the page and raises HIDDEN when the final URL is not agent-visible
async def test_open_redirect_to_blocked_domain_closes_and_hides(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, _BLOCKED)
    brave = Brave(headless=True)
    page = _RedirectPage("https://bank.de/")
    sess = _fake_session(context=SimpleNamespace(pages=[page], new_page=_stub_new_page(page)))
    monkeypatch.setattr(brave, "_open_target", lambda url, *, cwd, view_dirs: "https://example.com/")
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    with pytest.raises(BrowserError) as exc:
        await brave.call("open", {"url": "https://example.com/"}, session="s")
    assert str(exc.value) == HIDDEN
    assert page.closed is True
    assert page not in sess.opened  # type: ignore[comparison-overlap]


# guards browser.py ~571: tabs() lists only agent-visible pages (blocked and non-http pages are hidden)
async def test_tabs_hides_blocked_and_non_http_pages(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, _BLOCKED)
    brave = Brave(headless=True)
    context = _FakeContext(
        [
            _FakeTab("https://example.com/", "ok"),
            _FakeTab("https://bank.de/", "bank"),
            _FakeTab("about:blank", "blank"),
        ]
    )
    result = await brave.tabs(_fake_session(context=context))
    assert [tab["url"] for tab in result] == ["https://example.com/"]


class _FramePage:
    """A page with a main frame and an explicit frame list."""

    def __init__(self, main_frame: Any, frames: list[Any] | None = None) -> None:
        self.main_frame = main_frame
        self.frames = frames if frames is not None else [main_frame]
        self.url = "https://example.com/"
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed


# guards browser.py ~600: frame() raises HIDDEN when the frame (or an ancestor) is not agent-visible
async def test_frame_hides_blocked_frame(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, _BLOCKED)
    brave = Brave(headless=True)
    blocked = SimpleNamespace(url="https://bank.de/", parent_frame=None)
    monkeypatch.setattr(brave, "page", _stub_page_sess(_FramePage(blocked)))
    with pytest.raises(BrowserError) as exc:
        await brave.frame(_fake_session(), "t", None)
    assert str(exc.value) == HIDDEN
    # a visible child inside a blocked ancestor is hidden too
    child = SimpleNamespace(url="https://example.com/", parent_frame=blocked)
    sess = _fake_session()
    sess.frames["f"] = child  # type: ignore[assignment]
    monkeypatch.setattr(brave, "page", _stub_page_sess(_FramePage(blocked, [blocked, child])))
    with pytest.raises(BrowserError) as exc2:
        await brave.frame(sess, "t", "f")
    assert str(exc2.value) == HIDDEN
    # a fully visible frame is returned
    ok = SimpleNamespace(url="https://example.com/", parent_frame=None)
    ok_page = _FramePage(ok)
    monkeypatch.setattr(brave, "page", _stub_page_sess(ok_page))
    page, frame, _ = await brave.frame(_fake_session(), "t", None)
    assert page is ok_page and frame is ok  # type: ignore[comparison-overlap]


# guards browser.py ~675: non-source read() re-checks the extracted href and raises CHANGED when it is blocked
async def test_read_non_source_rechecks_href(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    page = _SourcePage()
    frame = _ReadFrame("https://bank.de/", "secret text")

    async def stub_frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return page, frame, SimpleNamespace(blocked=["bank.de"])

    monkeypatch.setattr(brave, "frame", stub_frame)

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return _text_read("https://bank.de/", "secret text")

    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED


# guards browser.py ~604-610: unchanged() is False if the page is closed, the frame left the page,
# the frame (or an ancestor) is blocked, or the page URL is blocked
def test_unchanged_false_when_page_blocked_or_closed() -> None:
    brave = Brave(headless=True)
    settings = SimpleNamespace(blocked=["bank.de"])
    frame = SimpleNamespace(url="https://example.com/", parent_frame=None)

    def make(**overrides: Any) -> Any:
        page = _FramePage(frame)
        for name, value in overrides.items():
            setattr(page, name, value)
        return page

    assert brave.unchanged(make(), frame, settings) is True  # type: ignore[arg-type]
    assert brave.unchanged(make(closed=True), frame, settings) is False  # type: ignore[arg-type]
    assert brave.unchanged(make(frames=[]), frame, settings) is False  # type: ignore[arg-type]
    assert brave.unchanged(make(url="https://bank.de/"), frame, settings) is False  # type: ignore[arg-type]
    blocked_frame = SimpleNamespace(url="https://bank.de/", parent_frame=None)
    assert brave.unchanged(make(frames=[blocked_frame]), blocked_frame, settings) is False  # type: ignore[arg-type]


class _SwitchingShotCDP(_FakeShotCDP):
    """Capture succeeds, then the page turns blocked or closed (as if it navigated meanwhile)."""

    def __init__(self, page: "_SwitchingShotPage") -> None:
        super().__init__()
        self._page = page

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        result = await super().send(method, params)
        if self._page.mode == "blocked":
            self._page.url = "https://bank.de/"
        else:
            self._page.closed = True
        return result


class _SwitchingShotPage(_FakeShotPage):
    def __init__(self, mode: str) -> None:
        super().__init__(1600, 900, 1.0)
        self.mode = mode
        self.closed = False
        self.cdp = _SwitchingShotCDP(self)

    def is_closed(self) -> bool:
        return self.closed


# guards browser.py ~825: shot() re-checks the page after capture and raises CHANGED instead of returning the image
@pytest.mark.parametrize("mode", ["blocked", "closed"])
async def test_shot_rechecks_visibility_after_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, mode: str
) -> None:
    _settings(monkeypatch, tmp_path, _BLOCKED)
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    brave = Brave(headless=True)
    page = _SwitchingShotPage(mode)
    with pytest.raises(BrowserError) as exc:
        await brave.shot(page, None, session="s")  # type: ignore[arg-type]
    assert str(exc.value) == CHANGED
    assert page not in brave._shot_scale  # type: ignore[comparison-overlap]


# guards browser.py ~939: point() with x/y refuses when the page embeds a blocked frame
async def test_point_refuses_embeds_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, _BLOCKED)
    brave = Brave(headless=True)
    page = _FramePage(SimpleNamespace(url="https://example.com/", parent_frame=None))
    page.frames.append(SimpleNamespace(url="https://bank.de/", parent_frame=None))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    with pytest.raises(BrowserError, match="use element references instead of coordinates"):
        await brave.point(_fake_session(), "t", {"x": 10, "y": 20})


# --- element references: creation, eviction, validation, session isolation ---


class _FakeElementHandle:
    def __init__(self, tag: str = "button", label: str = "Go") -> None:
        self.described = {"tag": tag, "label": label}
        self.disposed = 0
        self.clicked = 0

    def as_element(self) -> "_FakeElementHandle":
        return self

    async def dispose(self) -> None:
        self.disposed += 1

    async def is_visible(self) -> bool:
        return True

    async def evaluate(self, expr: str) -> dict[str, Any]:
        return self.described

    async def click(self, **kwargs: Any) -> None:
        self.clicked += 1


class _FakeElementsResult(_ReadResult):
    def __init__(self, items: list[dict[str, Any]], handles: list[_FakeElementHandle]) -> None:
        super().__init__("https://example.com/", "text", items)
        self._handles = handles

    async def get_property(self, name: str) -> Any:
        async def get_properties() -> dict[str, Any]:
            return {str(i): handle for i, handle in enumerate(self._handles)}

        return SimpleNamespace(get_properties=get_properties)


async def _read_with_elements(
    monkeypatch: pytest.MonkeyPatch,
    brave: Brave,
    sess: _Session,
    items: list[dict[str, Any]],
    handles: list[_FakeElementHandle],
) -> dict[str, Any]:
    fake_page = _SourcePage()
    result = _FakeElementsResult(items, handles)
    fake_frame = SimpleNamespace(evaluate_handle=lambda expr: _async_value(result))

    async def frame(_sess: Any, _tab_id: str, _frame_id: str | None) -> tuple[Any, Any, Any]:
        return fake_page, fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return _text_read("https://example.com/", "text")

    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    return await brave.read(sess, {"tabId": "t"})


async def _async_value(value: Any) -> Any:
    return value


def _seed_ref(sess: _Session, ref: str, element: _FakeElementHandle, created: int, tab_id: str = "t") -> None:
    sess.refs[ref] = {"element": element, "tabId": tab_id, "frame": None, "description": {}, "created": created}


# guards browser.py ~710-719: sess.refs[ref] = {...tabId...} and listed.append({"ref": ref, ...})
async def test_read_creates_refs_bound_to_tab_and_lists_them(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    handle = _FakeElementHandle()
    result = await _read_with_elements(monkeypatch, brave, sess, [{"tag": "button", "label": "Go"}], [handle])
    assert len(result["controls"]) == 1
    ref = result["controls"][0]["ref"]
    assert isinstance(ref, str)
    assert ref in sess.refs
    assert sess.refs[ref]["tabId"] == "t"
    assert sess.refs[ref]["element"] is handle


# guards browser.py ~721-726: eviction loop (now - created > _REF_TTL_MS or len(refs) > _REF_CAP) + dispose()
async def test_read_evicts_stale_and_over_cap_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    sess = _fake_session()
    stale = _FakeElementHandle()
    _seed_ref(sess, "ref-stale", stale, created=0)
    await _read_with_elements(monkeypatch, brave, sess, [], [])
    assert "ref-stale" not in sess.refs
    assert stale.disposed == 1

    monkeypatch.setattr("roamr_mcp.browser._REF_TTL_MS", 10**12)
    monkeypatch.setattr("roamr_mcp.browser._REF_CAP", 1)
    sess = _fake_session()
    handles = [_FakeElementHandle() for _ in range(3)]
    for i, handle in enumerate(handles):
        _seed_ref(sess, f"ref-{i}", handle, created=brave._now_ms())
    await _read_with_elements(monkeypatch, brave, sess, [], [])
    assert len(sess.refs) == 1
    assert sorted(h.disposed for h in handles) == [0, 1, 1]


def _element_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, frame_url: str, element: _FakeElementHandle, description: Any
) -> tuple[Brave, _Session, Any]:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    sess = _fake_session()
    page = _SourcePage()
    frame = SimpleNamespace(url=frame_url, parent_frame=None, page=page)
    page.frames.append(frame)
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    sess.refs["ref-a"] = {
        "element": element,
        "tabId": "tab-a",
        "frame": frame,
        "description": description,
        "created": brave._now_ms(),
    }
    return brave, sess, page


# guards browser.py ~902 (frame_visible -> HIDDEN) and ~905-906 (tag/label mismatch -> "Element has changed")
async def test_element_rejects_hidden_and_changed_element(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    element = _FakeElementHandle("button", "Go")
    brave, sess, _ = _element_fixture(monkeypatch, tmp_path, "about:blank", element, {"tag": "button", "label": "Go"})
    with pytest.raises(BrowserError) as hidden:
        await brave.element(sess, "tab-a", "ref-a")
    assert str(hidden.value) == HIDDEN

    brave, sess, _ = _element_fixture(
        monkeypatch, tmp_path, "https://example.com/", element, {"tag": "button", "label": "Other"}
    )
    with pytest.raises(BrowserError, match="Element has changed"):
        await brave.element(sess, "tab-a", "ref-a")

    brave, sess, _ = _element_fixture(
        monkeypatch, tmp_path, "https://example.com/", element, {"tag": "button", "label": "Go"}
    )
    assert await brave.element(sess, "tab-a", "ref-a") is element  # type: ignore[comparison-overlap]


# guards browser.py call() per-session dispatch + ~893-895: a ref lives only in its own session's refs
async def test_session_isolation_rejects_other_sessions_ref(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    element = _FakeElementHandle()
    brave, sess_a, _ = _element_fixture(
        monkeypatch, tmp_path, "https://example.com/", element, {"tag": "button", "label": "Go"}
    )
    sess_b = _fake_session()
    brave.contexts["A"] = sess_a
    brave.contexts["B"] = sess_b

    async def settle(*_args: Any, **_kwargs: Any) -> None:
        pass

    async def attach(_page: Any, result: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return result

    monkeypatch.setattr(brave, "settle", settle)
    monkeypatch.setattr(brave, "_attach_screenshot", attach)
    args = {"tabId": "tab-a", "ref": "ref-a"}
    with pytest.raises(BrowserError, match="Stale reference or reference from another tab"):
        await brave.call("click", args, session="B")
    assert element.clicked == 0
    result = await brave.call("click", args, session="A")
    assert result["clicked"] is True
    assert element.clicked == 1


# --- network guard: launch, downloads, status ---------------------------------


async def test_launch_routes_all_traffic_through_the_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:8080"]}')
    chromium = _FakeChromium()
    _fake_playwright(monkeypatch, chromium)
    brave = Brave(headless=False)
    await brave._launch()
    proxy = cast(_FakeProxy, brave._proxy)
    assert proxy.started is True
    assert proxy.kwargs["allowlist"]() == {("10.0.0.5", 8080)}
    assert isinstance(proxy.kwargs["local_addrs"], list)
    launch = chromium.calls[0]
    assert launch["proxy"] == {
        "server": "http://127.0.0.1:4321",
        "username": "proxy-user",
        "password": "proxy-pass",
        "bypass": "",
    }
    assert launch["chromium_sandbox"] is True
    for flag in (
        "--proxy-bypass-list=<-loopback>",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--disable-quic",
        "--dns-prefetch-disable",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--metrics-recording-only",
    ):
        assert flag in launch["args"]
    assert not any(arg.startswith("--force-webrtc-ip-handling-policy") for arg in launch["args"])
    [disabled] = [arg for arg in launch["args"] if arg.startswith("--disable-features=")]
    features = disabled.removeprefix("--disable-features=").split(",")
    assert "WebRtcHideLocalIpsWithMdns" in features
    assert "HttpsUpgrades" in features
    # Playwright drops a default arg only on an exact match: its flag is ours minus the added feature.
    assert launch["ignore_default_args"] == [
        "--enable-automation",
        disabled.removesuffix(",WebRtcHideLocalIpsWithMdns"),
    ]
    brave.browser = None  # as after a disconnect: relaunching replaces the proxy
    await brave._launch()
    assert proxy.stopped is True
    second = cast(_FakeProxy, brave._proxy)
    assert second is not proxy
    brave.browser = None
    await brave.close()
    assert second.stopped is True
    assert brave._proxy is None


class _DownloadContext:
    def __init__(self) -> None:
        self.pages: list[Any] = []
        self.handlers: dict[str, Any] = {}

    async def route(self, pattern: str, handler: Any) -> None:
        pass

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler


async def test_session_context_refuses_downloads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    brave = Brave(headless=False)
    context = _DownloadContext()
    options: list[dict[str, Any]] = []
    cancelled: list[bool] = []

    async def new_context(**kwargs: Any) -> Any:
        options.append(kwargs)
        return context

    async def launch() -> Any:
        return SimpleNamespace(new_context=new_context)

    async def cancel() -> None:
        cancelled.append(True)
        raise RuntimeError("already gone")  # must be swallowed

    monkeypatch.setattr(brave, "_launch", launch)
    await brave._create_session("s")
    assert options == [{"no_viewport": True, "accept_downloads": False}]
    await context.handlers["download"](SimpleNamespace(url="https://x.example/f?token=SECRETVALUE", cancel=cancel))
    assert cancelled == [True]
    assert capsys.readouterr().err == "Download refused: https://x.example/f?token=REDACTED\n"


async def test_status_reports_network_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave = Brave(headless=True)
    assert (await brave.call("status", {}))["networkGuard"] == {"running": False, "refusals": 0}
    proxy = _FakeProxy()
    proxy.refusal_count = 3
    brave._proxy = proxy  # type: ignore[assignment]
    assert (await brave.call("status", {}))["networkGuard"] == {"running": True, "refusals": 3}


def test_egress_refusal_count() -> None:
    proxy = EgressProxy(allowlist=set)
    assert proxy.refusal_count == 0
    proxy._refusals.append((0.0, "10.0.0.1", 80, "private"))
    assert proxy.refusal_count == 1


# --- network guard: navigation token and refusals -----------------------------


def _guarded(monkeypatch: pytest.MonkeyPatch, page: Any) -> tuple[Brave, _FakeProxy]:
    brave = Brave(headless=True)
    proxy = _FakeProxy()
    brave._proxy = proxy  # type: ignore[assignment]
    sess = _fake_session(context=_NavContext(page))
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    return brave, proxy


@pytest.mark.parametrize("method", ["open", "navigate"])
@pytest.mark.parametrize(
    ("allow", "url", "expected"),
    [
        ("10.0.0.5:8080", "http://10.0.0.5:8080/a", [("10.0.0.5", 8080)]),
        ("[::1]:443", "https://[::1]/", [("::1", 443)]),
        ("127.0.0.1:80", "http://127.1/", [("127.0.0.1", 80)]),
        ("10.0.0.5:8080", "http://10.0.0.5:81/", []),
        ("93.184.215.14:443", "https://93.184.215.14/", []),
    ],
)
async def test_token_registered_before_goto_only_for_allowlisted_private(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    method: str,
    allow: str,
    url: str,
    expected: list[tuple[str, int]],
) -> None:
    _settings(monkeypatch, tmp_path, f'{{"allow": ["{allow}"]}}')
    seen: list[list[tuple[str, int]]] = []

    class _Page(_NavPage):
        async def goto(self, *args: Any, **kwargs: Any) -> Any:
            seen.append(list(proxy.navigations))
            return None

    brave, proxy = _guarded(monkeypatch, _Page(url))
    await brave.call(method, {"url": url, "tabId": "t"}, session="s")
    assert seen == [expected]


async def test_token_for_hostname_uses_resolved_addresses(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:80"]}')
    answers = ["10.0.0.5", "93.184.215.14"]

    async def getaddrinfo(host: str, port: int, **kwargs: Any) -> list[Any]:
        return [(0, 0, 0, "", (ip, port)) for ip in answers]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    brave = Brave(headless=True)
    proxy = _FakeProxy()
    brave._proxy = proxy  # type: ignore[assignment]
    await brave._register_private_navigation("http://nas.home/")
    assert proxy.navigations == [("10.0.0.5", 80)]
    assert brave._private_hosts == {("nas.home", 80): {"10.0.0.5"}}


@pytest.mark.parametrize("method", ["open", "navigate"])
@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://10.0.0.5/secret/path?token=SECRETVALUE", "10.0.0.5:443"),
        ("http://[fd00::1]:8080/secret", "[fd00::1]:8080"),
    ],
)
async def test_refused_navigation_suggests_allow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, method: str, url: str, target: str
) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    error = RuntimeError(f"net::ERR_TUNNEL_CONNECTION_FAILED at {url}")
    brave, proxy = _guarded(monkeypatch, _RefusedPage(url, error=error))
    proxy.refusal = "private"
    with pytest.raises(BrowserError) as exc:
        await brave.call(method, {"url": url, "tabId": "t"}, session="s")
    assert str(exc.value) == f"{target} is a private address. The user can allow it with `roamr-mcp allow {target}`."


async def test_refusal_that_allow_cannot_lift_names_the_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, proxy = _guarded(monkeypatch, _RefusedPage("https://10.0.0.5/", error=RuntimeError("x")))
    proxy.refusal = "private-gate"
    with pytest.raises(BrowserError) as exc:
        await brave.call("open", {"url": "https://10.0.0.5/"}, session="s")
    assert str(exc.value) == "10.0.0.5:443 was blocked by the network guard (private-gate)."


async def test_strict_port_refusal_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    url = "http://example.test:8080/"
    brave, proxy = _guarded(monkeypatch, _RefusedPage(url, error=RuntimeError("x")))
    proxy.refusal = "strict-port"
    with pytest.raises(RefusedError) as exc:
        await brave.call("open", {"url": url, "tabId": "t"}, session="s")
    assert str(exc.value) == (
        "Port 8080 is blocked in strict protection mode. The user can switch with `roamr-mcp protection standard`."
    )


async def test_private_refusal_is_not_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    url = "https://10.0.0.5/"
    brave, proxy = _guarded(monkeypatch, _RefusedPage(url, error=RuntimeError("x")))
    proxy.refusal = "private"
    with pytest.raises(BrowserError) as exc:
        await brave.call("open", {"url": url, "tabId": "t"}, session="s")
    assert not isinstance(exc.value, RefusedError)
    assert str(exc.value) == (
        "10.0.0.5:443 is a private address. The user can allow it with `roamr-mcp allow 10.0.0.5:443`."
    )


class _RefusedPage(_NavPage):
    closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("new_refusal", [True, False])
async def test_plain_http_refusal_page_is_an_error_only_if_the_proxy_just_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, new_refusal: bool
) -> None:
    _settings(monkeypatch, tmp_path, "{}")

    class _Page(_RefusedPage):
        async def goto(self, *args: Any, **kwargs: Any) -> Any:
            proxy.refusal_count += int(new_refusal)
            return SimpleNamespace(status=403)

    page = _Page("http://10.0.0.5/")
    brave, proxy = _guarded(monkeypatch, page)
    proxy.refusal = "private"
    if new_refusal:
        with pytest.raises(BrowserError, match=r"roamr-mcp allow 10\.0\.0\.5:80"):
            await brave.call("open", {"url": "http://10.0.0.5/"}, session="s")
        assert page.closed is True
    else:
        assert (await brave.call("open", {"url": "http://10.0.0.5/"}, session="s"))["url"] == "http://10.0.0.5/"


@pytest.mark.parametrize("download", [True, False])
async def test_stale_refusal_is_not_blamed_on_a_later_navigation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, download: bool
) -> None:
    """Refused, then allowed: a later download or the site's own 403 must not report the old refusal."""
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:80"]}')

    class _Page(_RefusedPage):
        async def goto(self, *args: Any, **kwargs: Any) -> Any:
            if download:
                raise RuntimeError("Download is starting")
            return SimpleNamespace(status=403)

    brave, proxy = _guarded(monkeypatch, _Page("http://10.0.0.5/"))
    proxy.refusal = "private"
    proxy.refused_at = time.time() - 60
    proxy.refusal_count = MAX_REFUSALS  # a full ring: the count alone cannot rule out a new refusal
    call = brave.call("open", {"url": "http://10.0.0.5/"}, session="s")
    if download:
        with pytest.raises(RuntimeError, match="Download is starting"):  # the goto error itself
            await call
    else:
        assert (await call)["url"] == "http://10.0.0.5/"
    assert proxy.asked == [("10.0.0.5", 80)]


# --- network guard: history actions -------------------------------------------


_HISTORY_NAV = {
    "currentIndex": 1,
    "entries": [{"url": "http://10.0.0.5/back"}, {"url": "http://10.0.0.5/now"}, {"url": "http://10.0.0.5/fwd"}],
}


@pytest.mark.parametrize("failure", [None, "403", "error"])
@pytest.mark.parametrize(
    ("action", "method", "target"),
    [
        ("reload", "reload", "http://10.0.0.5/now"),
        ("back", "go_back", "http://10.0.0.5/back"),
        ("forward", "go_forward", "http://10.0.0.5/fwd"),
    ],
)
async def test_history_registers_target_before_acting_and_surfaces_refusals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, action: str, method: str, target: str, failure: str | None
) -> None:
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:80"]}')
    events: list[str] = []

    async def act(**kwargs: Any) -> Any:
        events.append(method)
        if failure == "error":
            raise RuntimeError("net::ERR_FAILED")
        if failure == "403":
            proxy.refusal_count += 1
            return SimpleNamespace(status=403)
        return SimpleNamespace(status=200)

    page = _FakeHistoryPage(_HISTORY_NAV, url="http://10.0.0.5/now")
    setattr(page, method, act)
    brave, proxy = _guarded(monkeypatch, page)
    register = brave._register_private_navigation

    async def record(url: str) -> None:
        events.append(url)
        await register(url)

    monkeypatch.setattr(brave, "_register_private_navigation", record)
    call = brave.call("history", {"tabId": "t", "action": action}, session="s")
    if failure is None:
        assert (await call)["tabId"] == "t"
    else:
        proxy.refusal = "private"
        with pytest.raises(BrowserError, match=r"roamr-mcp allow 10\.0\.0\.5:80"):
            await call
    assert events == [target, method]
    assert proxy.navigations == [("10.0.0.5", 80)]


async def test_history_error_without_a_refusal_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    error = RuntimeError("Timeout 15000ms exceeded")

    async def reload(**kwargs: Any) -> Any:
        raise error

    page = _FakeHistoryPage(_HISTORY_NAV, url="http://10.0.0.5/now")
    monkeypatch.setattr(page, "reload", reload)
    brave, _ = _guarded(monkeypatch, page)
    with pytest.raises(RuntimeError) as exc:
        await brave.call("history", {"tabId": "t", "action": "reload"}, session="s")
    assert exc.value is error


# --- network guard: allowed_origins -------------------------------------------


class _OriginPage:
    def __init__(self) -> None:
        self.main_frame = FakeFrame("about:blank")
        self.handlers: dict[str, list[Any]] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event: str, payload: Any) -> None:
        for handler in self.handlers.get(event, []):
            handler(payload)

    async def title(self) -> str:
        return "t"

    def load(self, url: str, status: int | None = 200) -> None:
        """A main-frame navigation: the response (if observed), then the commit."""
        if status is not None:
            request = SimpleNamespace(
                url=url,
                method="GET",
                resource_type="document",
                frame=self.main_frame,
                is_navigation_request=lambda: True,
            )
            self.fire("response", SimpleNamespace(request=request, status=status))
        self.main_frame.url = url
        self.fire("framenavigated", self.main_frame)


def _origin_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> tuple[Brave, _FakeProxy, _Session]:
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:443", "[fd00::1]:8080"]}')
    brave = Brave(headless=True)
    proxy = _FakeProxy()
    brave._proxy = proxy  # type: ignore[assignment]
    return brave, proxy, _fake_session()


async def test_allowed_origins_follow_the_main_frame(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, proxy, sess = _origin_setup(monkeypatch, tmp_path)
    first, second = _OriginPage(), _OriginPage()
    for page in (first, second):
        brave._watch(sess, page)  # type: ignore[arg-type]
    first.load("https://10.0.0.5/app")
    assert proxy.allowed_origins == {"https://10.0.0.5:443"}
    second.load("http://[fd00::1]:8080/")
    assert proxy.allowed_origins == {"https://10.0.0.5:443", "http://[fd00::1]:8080"}
    second.load("https://example.com/")
    assert proxy.allowed_origins == {"https://10.0.0.5:443"}
    second.load("https://10.0.0.5/other")
    await brave._forget_page(sess, first, "t")  # type: ignore[arg-type]
    assert proxy.allowed_origins == {"https://10.0.0.5:443"}  # the second tab still holds it
    second.fire("close", second)
    assert proxy.allowed_origins == set()


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("https://10.0.0.5:444/", 200),  # port not allowlisted
        ("https://10.0.0.5/", 403),  # the proxy's refusal page commits the URL too
        ("https://10.0.0.5/", None),  # no response observed (e.g. a popup's first load)
        ("https://rebind.example/", 200),  # a name the server never resolved to a private address
    ],
)
async def test_allowed_origins_stay_empty_when_in_doubt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, url: str, status: int | None
) -> None:
    brave, proxy, sess = _origin_setup(monkeypatch, tmp_path)
    page = _OriginPage()
    brave._watch(sess, page)  # type: ignore[arg-type]
    page.load(url, status)
    assert proxy.allowed_origins == set()


async def test_allowed_origins_for_a_navigated_hostname(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, proxy, sess = _origin_setup(monkeypatch, tmp_path)
    brave._private_hosts[("nas.home", 443)] = {"10.0.0.5"}
    page = _OriginPage()
    brave._watch(sess, page)  # type: ignore[arg-type]
    page.load("https://nas.home/")
    assert proxy.allowed_origins == {"https://10.0.0.5:443"}


# --- per-call caps -----------------------------------------------------------


class _LongTextResult:
    """COLLECT handle fake: long visible text and no controls."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def evaluate(self, expression: str) -> dict[str, Any]:
        return {"href": "https://example.com", "text": self.text, "items": []}

    async def get_property(self, name: str) -> "_LongTextResult":
        return self

    async def get_properties(self) -> dict[str, Any]:
        return {}

    async def dispose(self) -> None:
        pass


class _LongFrame:
    url = "https://example.com"
    parent_frame = None

    def __init__(self, length: int) -> None:
        self.body = "a" * length

    async def evaluate(self, expression: str) -> dict[str, str]:
        return {"href": self.url, "html": self.body}

    async def evaluate_handle(self, expression: str) -> _LongTextResult:
        return _LongTextResult(self.body)


@pytest.mark.parametrize(("source", "key"), [(True, "html"), (False, "text")])
async def test_read_clamps_to_hard_cap(monkeypatch: pytest.MonkeyPatch, source: bool, key: str) -> None:
    brave = Brave(headless=True)
    fake_frame = _LongFrame(_READ_HARD_CAP + 50)

    async def frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return _SourcePage(), fake_frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)

    async def _read_text(page: Any, frame: Any) -> _TextRead:
        return _text_read("https://example.com", fake_frame.body)

    monkeypatch.setattr(brave, "_read_text", _read_text)
    monkeypatch.setattr(brave, "_text_stable", _stable)
    args = {"tabId": "t", "source": source, "maxChars": _READ_HARD_CAP * 2}
    first = await brave.read(_fake_session(), args)
    assert len(first[key]) == _READ_HARD_CAP
    assert first["charsTotal"] == _READ_HARD_CAP + 50
    assert first["nextCharOffset"] == _READ_HARD_CAP
    rest = await brave.read(_fake_session(), {**args, "charOffset": first["nextCharOffset"]})
    assert len(rest[key]) == 50
    assert rest["nextCharOffset"] is None


class _FakeFullPage:
    """Answers the scroll-size and viewport scripts and records screenshot() arguments."""

    def __init__(self, scroll_height: int, data: bytes = b"PNG") -> None:
        self.scroll_height = scroll_height
        self.data = data
        self.shots: list[dict[str, Any]] = []

    async def evaluate(self, expression: str) -> dict[str, float]:
        if "scrollHeight" in expression:
            return {"w": 1600, "h": self.scroll_height}
        return {"width": 1600, "height": 900, "dpr": 2.0, "x": 0, "y": 0}

    async def screenshot(self, **kwargs: Any) -> bytes:
        self.shots.append(kwargs)
        return self.data


def _full_page_brave(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Brave:
    _settings(monkeypatch, tmp_path, "{}")
    monkeypatch.setattr("roamr_mcp.browser.embeds_forbidden", lambda *a, **k: False)
    return Brave(headless=True)


async def test_save_shot_full_page_clips_tall_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = _full_page_brave(monkeypatch, tmp_path)
    page = _FakeFullPage(_FULL_PAGE_MAX_HEIGHT + 1000)
    data, w, h = await brave._save_shot(page, full_page=True, width=None, fmt="png")  # type: ignore[arg-type]
    clip = {"x": 0, "y": 0, "width": 1600, "height": _FULL_PAGE_MAX_HEIGHT}
    # full_page accompanies the clip, otherwise Playwright would trim it to the viewport
    assert page.shots == [{"type": "png", "full_page": True, "clip": clip}]
    assert (data, w, h) == (b"PNG", 3200, _FULL_PAGE_MAX_HEIGHT * 2)


async def test_save_shot_full_page_within_limit_is_unclipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave = _full_page_brave(monkeypatch, tmp_path)
    page = _FakeFullPage(_FULL_PAGE_MAX_HEIGHT)
    _, w, h = await brave._save_shot(page, full_page=True, width=None, fmt="png")  # type: ignore[arg-type]
    assert page.shots == [{"type": "png", "full_page": True}]
    assert (w, h) == (3200, _FULL_PAGE_MAX_HEIGHT * 2)


async def test_save_shot_full_page_refuses_oversized_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr("roamr_mcp.browser._FULL_PAGE_MAX_BYTES", 4)
    brave = _full_page_brave(monkeypatch, tmp_path)
    at_limit = _FakeFullPage(900, b"1234")
    data, _, _ = await brave._save_shot(at_limit, full_page=True, width=None, fmt="png")  # type: ignore[arg-type]
    assert data == b"1234"
    with pytest.raises(BrowserError, match=r"^Screenshot too large\.$"):
        await brave._save_shot(_FakeFullPage(900, b"12345"), full_page=True, width=None, fmt="png")  # type: ignore[arg-type]


# --- sensitive-field check (protection mode strict) --------------------------


class _FakeSensitiveElement:
    """Element fake for the fill/key sensitive-field tests."""

    def __init__(self) -> None:
        self.filled: list[tuple[str, int | None]] = []
        self.focused = 0

    async def fill(self, value: str, *, timeout: int | None = None) -> None:  # noqa: ASYNC109
        self.filled.append((value, timeout))

    async def focus(self) -> None:
        self.focused += 1


class _SensitiveCDP(_ReadCDPSession):
    """Answers the sensitive-focus probe with a boolean value."""

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Runtime.evaluate":
            self.calls.append(method)
            return {"result": {"value": True}}
        return await super().send(method, params)


class _SensitiveFrame:
    """Main-world frame fake that records the evaluated expression."""

    def __init__(self) -> None:
        self.evaluated: list[str] = []

    async def evaluate(self, expression: str) -> bool:
        self.evaluated.append(expression)
        return True


def _sensitive_brave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, protection: str
) -> tuple[Brave, _Session, _FakePointPage]:
    _settings(monkeypatch, tmp_path, f'{{"protection": "{protection}"}}')
    brave = Brave(headless=True)
    sess = _fake_session()
    monkeypatch.setattr(brave, "_session_context", _stub_session(sess))
    fake_page = _FakePointPage()
    fake_page.main_frame = SimpleNamespace()  # type: ignore[attr-defined]
    fake_page.keyboard = _FakeKeyboard()  # type: ignore[attr-defined]
    monkeypatch.setattr(brave, "page", _stub_page_sess(fake_page))
    return brave, sess, fake_page


def _stub_sensitive_element(monkeypatch: pytest.MonkeyPatch, brave: Brave, element: _FakeSensitiveElement) -> None:
    async def element_stub(_sess: Any, _tab_id: str, _ref: str) -> _FakeSensitiveElement:
        return element

    monkeypatch.setattr(brave, "element", element_stub)


def _seed_sensitive_ref(sess: _Session, brave: Brave, element: _FakeSensitiveElement) -> None:
    sess.refs["r"] = {
        "element": element,
        "tabId": "t",
        "frame": SimpleNamespace(),
        "description": {},
        "created": brave._now_ms(),
    }


# guards browser.py fill: strict mode refuses a sensitive field before element.fill
async def test_sensitive_fill_refused_in_strict(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, sess, _ = _sensitive_brave(monkeypatch, tmp_path, "strict")
    element = _FakeSensitiveElement()
    _stub_sensitive_element(monkeypatch, brave, element)
    _seed_sensitive_ref(sess, brave, element)

    async def sensitive(_page: Any, _frame: Any, _element: Any) -> bool:
        return True

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    with pytest.raises(RefusedError, match="protection standard") as exc:
        await brave.call("fill", {"tabId": "t", "ref": "r", "text": "x"}, session="s")
    assert str(exc.value) == STRICT_SENSITIVE
    assert element.filled == []  # the fill never ran


# guards browser.py fill: standard mode skips the check entirely
async def test_sensitive_fill_allowed_in_standard(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, sess, _ = _sensitive_brave(monkeypatch, tmp_path, "standard")
    element = _FakeSensitiveElement()
    _stub_sensitive_element(monkeypatch, brave, element)
    _seed_sensitive_ref(sess, brave, element)

    async def sensitive(*_args: Any) -> bool:
        raise AssertionError("the sensitive check must not run in standard mode")

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    result = await brave.call("fill", {"tabId": "t", "ref": "r", "text": "x"}, session="s")
    assert result == {"filled": True}
    assert element.filled == [("x", 8000)]


# guards browser.py fill: strict mode proceeds when the field is not sensitive
async def test_nonsensitive_fill_proceeds_in_strict(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, sess, _ = _sensitive_brave(monkeypatch, tmp_path, "strict")
    element = _FakeSensitiveElement()
    _stub_sensitive_element(monkeypatch, brave, element)
    _seed_sensitive_ref(sess, brave, element)

    async def sensitive(_page: Any, _frame: Any, _element: Any) -> bool:
        return False

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    result = await brave.call("fill", {"tabId": "t", "ref": "r", "text": "x"}, session="s")
    assert result == {"filled": True}
    assert element.filled == [("x", 8000)]


# guards browser.py key: strict mode refuses on the focused element (no ref)
async def test_key_focused_sensitive_refused_in_strict(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, _, fake_page = _sensitive_brave(monkeypatch, tmp_path, "strict")
    calls: list[tuple[Any, Any, Any]] = []

    async def sensitive(page: Any, frame: Any, element: Any) -> bool:
        calls.append((page, frame, element))
        return True

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    with pytest.raises(RefusedError, match="protection standard") as exc:
        await brave.call("key", {"tabId": "t", "keys": ["Enter"]}, session="s")
    assert str(exc.value) == STRICT_SENSITIVE
    assert len(calls) == 1
    assert calls[0][1] is fake_page.main_frame  # type: ignore[attr-defined]  # no ref: the main frame is checked
    assert calls[0][2] is None  # the focused element, not a reference


# guards browser.py key: strict mode refuses a sensitive referenced element
async def test_key_ref_sensitive_refused_in_strict(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, sess, _ = _sensitive_brave(monkeypatch, tmp_path, "strict")
    element = _FakeSensitiveElement()
    _stub_sensitive_element(monkeypatch, brave, element)
    _seed_sensitive_ref(sess, brave, element)
    checked: list[Any] = []

    async def sensitive(_page: Any, _frame: Any, _element: Any) -> bool:
        checked.append(_element)
        return True

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    with pytest.raises(RefusedError, match="protection standard"):
        await brave.call("key", {"tabId": "t", "ref": "r", "keys": ["Enter"]}, session="s")
    assert checked == [element]
    assert element.focused == 0  # refused before the key reached the element


# guards browser.py key: strict mode proceeds for a plain (non-sensitive) box
async def test_key_plain_search_box_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, sess, _ = _sensitive_brave(monkeypatch, tmp_path, "strict")
    checks: list[int] = []

    async def sensitive(_page: Any, _frame: Any, _element: Any) -> bool:
        checks.append(1)
        return False

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    result = await brave.call("key", {"tabId": "t", "keys": ["Enter"]}, session="s")
    assert result["pressed"] == 1
    element = _FakeSensitiveElement()
    _stub_sensitive_element(monkeypatch, brave, element)
    _seed_sensitive_ref(sess, brave, element)
    result = await brave.call("key", {"tabId": "t", "ref": "r", "keys": ["Enter"]}, session="s")
    assert result["pressed"] == 1
    assert element.focused == 1
    assert len(checks) == 2


# guards browser.py key: the check re-runs on every call, never cached
async def test_sensitive_check_runs_fresh_per_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    brave, _, _ = _sensitive_brave(monkeypatch, tmp_path, "strict")
    checks: list[int] = []

    async def sensitive(_page: Any, _frame: Any, _element: Any) -> bool:
        checks.append(1)
        return False

    monkeypatch.setattr(brave, "_sensitive", sensitive)
    for _ in range(2):
        await brave.call("key", {"tabId": "t", "keys": ["Enter"]}, session="s")
    assert len(checks) == 2


async def test_sensitive_isolated_world_detaches_cdp() -> None:
    brave = Brave(headless=True)
    cdp = _SensitiveCDP()
    page = _ReadPage(cdp)
    frame = page.main_frame  # main frame: the isolated-world path
    assert await brave._sensitive_eval(page, frame, SENSITIVE_FOCUS) is True  # type: ignore[arg-type]
    assert cdp.calls == ["Page.getFrameTree", "Page.createIsolatedWorld", "Runtime.evaluate"]
    assert cdp.detached is True


async def test_sensitive_eval_fallback_to_main_world() -> None:
    brave = Brave(headless=True)
    cdp = _ReadCDPSession()
    page = _ReadPage(cdp)  # main_frame is a different object: the subframe path
    frame = _SensitiveFrame()
    assert await brave._sensitive_eval(page, frame, SENSITIVE_FOCUS) is True  # type: ignore[arg-type]
    assert frame.evaluated == [SENSITIVE_FOCUS]
    assert cdp.calls == []  # no CDP session for a subframe


def _run_sensitive_focus(tmp_path: Any, document_expr: str) -> bool:
    """Evaluate SENSITIVE_FOCUS (locator=null) in Node against a fake `document`; return the boolean result."""
    expr = SENSITIVE_FOCUS.replace("__LOCATOR__", "null")
    script = f"globalThis.document = {document_expr};\nprocess.stdout.write(String(Boolean(({expr}))));\n"
    js_file = tmp_path / "sensitive_probe.js"
    js_file.write_text(script, encoding="utf-8")
    out = subprocess.run(  # noqa: S603 - runs the node binary on a script written above
        ["node", str(js_file)],  # noqa: S607 - node is a fixed test dependency
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.strip() == "true"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available for JS-probe tests")
def test_sensitive_probe_cross_origin_iframe_is_sensitive(tmp_path: Any) -> None:
    doc = (
        "{ get activeElement() { return { tagName: 'IFRAME', shadowRoot: null, "
        "get contentDocument() { return null; }, getAttribute() { return null; } }; } }"
    )
    assert _run_sensitive_focus(tmp_path, doc) is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available for JS-probe tests")
def test_sensitive_probe_password_named_input_is_sensitive(tmp_path: Any) -> None:
    doc = (
        "{ get activeElement() { return { tagName: 'INPUT', shadowRoot: null, "
        "getAttribute(n) { return ({type: 'text', name: 'user_password'})[n] || null; } }; } }"
    )
    assert _run_sensitive_focus(tmp_path, doc) is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available for JS-probe tests")
def test_sensitive_probe_plain_search_box_is_not_sensitive(tmp_path: Any) -> None:
    doc = (
        "{ get activeElement() { return { tagName: 'INPUT', shadowRoot: null, "
        "getAttribute(n) { return ({type: 'text', name: 'search'})[n] || null; } }; } }"
    )
    assert _run_sensitive_focus(tmp_path, doc) is False


# --- wait: text polling, CSS selector, network idle ----------------------------


class _WaitHandle:
    def __init__(self) -> None:
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


class _WaitFrame:
    """Frame fake that records the wait calls and can fail them like Playwright does."""

    def __init__(
        self,
        *,
        selector_result: Any = None,
        selector_error: Exception | None = None,
        idle_error: Exception | None = None,
    ) -> None:
        self.selector_calls: list[tuple[str, dict[str, Any]]] = []
        self.load_calls: list[tuple[str, Any]] = []
        self._selector_result = selector_result
        self._selector_error = selector_error
        self._idle_error = idle_error

    async def wait_for_selector(self, selector: str, **kwargs: Any) -> Any:
        self.selector_calls.append((selector, kwargs))
        if self._selector_error is not None:
            raise self._selector_error
        return self._selector_result

    async def wait_for_load_state(self, state: str, *, timeout: Any = None) -> None:  # noqa: ASYNC109
        self.load_calls.append((state, timeout))
        if self._idle_error is not None:
            raise self._idle_error


def _wait_brave(monkeypatch: pytest.MonkeyPatch, frame: Any) -> Brave:
    brave = Brave(headless=True)
    page = _SourcePage()

    async def frame_stub(_sess: Any, _tab_id: str, _frame_id: str | None) -> tuple[Any, Any, Any]:
        return page, frame, SimpleNamespace(blocked=[])

    monkeypatch.setattr(brave, "frame", frame_stub)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    return brave


# guards browser.py wait: the call branch demands exactly one of the three modes
async def test_wait_requires_exactly_one_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    cases: tuple[dict[str, Any], ...] = (
        {"tabId": "t"},
        {"tabId": "t", "text": "x", "selector": "#a"},
        {"tabId": "t", "text": "x", "networkIdle": True},
        {"tabId": "t", "networkIdle": False},
    )
    for args in cases:
        with pytest.raises(BrowserError, match="exactly one"):
            await brave.call("wait", args, session="s")


# guards browser.py wait: network idle succeeds and reports the elapsed milliseconds
async def test_wait_network_idle_met(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _WaitFrame()
    brave = _wait_brave(monkeypatch, frame)
    result = await brave.wait(_fake_session(), {"tabId": "t", "networkIdle": True})
    assert result["met"] is True
    assert isinstance(result["waitedMs"], int)
    assert frame.load_calls == [("networkidle", 10000)]


# guards browser.py wait: a network idle timeout is met false, and the timeout is capped
async def test_wait_network_idle_timeout_returns_not_met(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _WaitFrame(idle_error=PlaywrightTimeoutError("Timeout 30000ms exceeded."))
    brave = _wait_brave(monkeypatch, frame)
    result = await brave.wait(_fake_session(), {"tabId": "t", "networkIdle": True, "timeout": 500000})
    assert result["met"] is False
    assert isinstance(result["waitedMs"], int)
    assert frame.load_calls == [("networkidle", 30000)]  # clamped to the maximum


# guards browser.py wait: the selector is forced behind css= and the handle is disposed
async def test_wait_selector_forces_css_prefix_and_disposes_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _WaitHandle()
    frame = _WaitFrame(selector_result=handle)
    brave = _wait_brave(monkeypatch, frame)
    result = await brave.wait(_fake_session(), {"tabId": "t", "selector": "#main > .go"})
    assert result["met"] is True
    selector, kwargs = frame.selector_calls[0]
    assert selector == "css=#main > .go"
    assert kwargs["state"] == "visible"
    assert kwargs["timeout"] == 10000
    assert handle.disposed == 1


# guards browser.py wait: a selector timeout is met false; Playwright engines are rejected up front
async def test_wait_selector_timeout_and_engine_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _WaitFrame(selector_error=PlaywrightTimeoutError("Timeout 100ms exceeded."))
    brave = _wait_brave(monkeypatch, frame)
    result = await brave.wait(_fake_session(), {"tabId": "t", "selector": "#main", "timeout": 100})
    assert result["met"] is False
    assert frame.selector_calls[0][0] == "css=#main"
    for bad in ("text=Go", "xpath=//button", "id=main", "div >> text=x", "a>>b"):
        with pytest.raises(BrowserError, match="plain CSS"):
            await brave.wait(_fake_session(), {"tabId": "t", "selector": bad})
    assert len(frame.selector_calls) == 1  # the engine and chained selectors never reached the frame


# guards browser.py wait: text mode polls the visible text until the needle appears
async def test_wait_text_polls_until_needle_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _wait_brave(monkeypatch, object())
    texts = iter(["loading results", "results are ready now"])
    reads = 0

    async def read_text(_page: Any, _frame: Any) -> _TextRead:
        nonlocal reads
        reads += 1
        return _text_read("https://example.com/", next(texts))

    async def stable(_page: Any, _frame: Any, _tread: Any) -> bool:
        return True

    monkeypatch.setattr(brave, "_read_text", read_text)
    monkeypatch.setattr(brave, "_text_stable", stable)
    result = await brave.wait(_fake_session(), {"tabId": "t", "text": "ready", "timeout": 5000})
    assert result["met"] is True
    assert reads == 2  # the first poll missed, the second matched
    assert isinstance(result["waitedMs"], int)


# guards browser.py wait: text that never appears is met false, not an error
async def test_wait_text_timeout_returns_not_met(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _wait_brave(monkeypatch, object())

    async def read_text(_page: Any, _frame: Any) -> _TextRead:
        return _text_read("https://example.com/", "nothing here")

    async def stable(_page: Any, _frame: Any, _tread: Any) -> bool:
        return True

    monkeypatch.setattr(brave, "_read_text", read_text)
    monkeypatch.setattr(brave, "_text_stable", stable)
    result = await brave.wait(_fake_session(), {"tabId": "t", "text": "ready", "timeout": 100})
    assert result["met"] is False
    assert isinstance(result["waitedMs"], int)


# guards browser.py wait: navigation during a text wait raises CHANGED
async def test_wait_text_navigation_raises_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _wait_brave(monkeypatch, object())

    async def read_text(_page: Any, _frame: Any) -> _TextRead:
        return _text_read("https://example.com/", "nothing here")

    async def unstable(_page: Any, _frame: Any, _tread: Any) -> bool:
        return False

    monkeypatch.setattr(brave, "_read_text", read_text)
    monkeypatch.setattr(brave, "_text_stable", unstable)
    with pytest.raises(BrowserError) as exc:
        await brave.wait(_fake_session(), {"tabId": "t", "text": "ready", "timeout": 5000})
    assert str(exc.value) == CHANGED


# guards browser.py wait: a page change during any wait mode raises CHANGED
async def test_wait_raises_changed_when_page_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _WaitFrame(selector_result=_WaitHandle())
    brave = _wait_brave(monkeypatch, frame)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: False)
    with pytest.raises(BrowserError) as exc:
        await brave.wait(_fake_session(), {"tabId": "t", "selector": "#main"})
    assert str(exc.value) == CHANGED


# --- search: the engine fallback loop -----------------------------------------


def _search_brave(
    monkeypatch: pytest.MonkeyPatch,
    navs: list[dict[str, Any]],
    extracted: list[dict[str, Any]] | None = None,
    *,
    search_page: _FakeTab | None = None,
) -> tuple[Brave, list[dict[str, Any]]]:
    """Stub navigation, and optionally bypass settling and extraction to test fallback routing alone."""
    brave = Brave(headless=True)
    opened: list[dict[str, Any]] = []

    async def call(method: str, args: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        if method == "open":
            opened.append(args or {})
            return navs.pop(0)
        return {}

    async def extract(_page: Any, _engine: str | None = None) -> dict[str, Any]:
        assert extracted is not None
        return extracted.pop(0)

    async def settle(_page: Any) -> None:
        pass

    monkeypatch.setattr(brave, "call", call)
    if extracted is not None:
        monkeypatch.setattr(brave, "_settle_search_document", settle)
        monkeypatch.setattr(brave, "_search_extract", extract)
    page = search_page or _FakeTab("https://example.com/results", "Results")
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    return brave, opened


_SEARCH_RESULT = {"title": "Example result", "url": "https://example.com/", "snippet": ""}


class _SearchFrame(FakeFrame):
    def __init__(self, url: str, *, change: str = "") -> None:
        super().__init__(url)
        self.change = change
        self.ready_at = time.monotonic() + 0.15
        self.doc_id = 1
        self.reads = 0

    async def evaluate(self, expr: str) -> dict[str, Any]:
        if self.change == "settling":
            self.doc_id += 1  # Reload the same URL with a new document on every poll.
        identity = {"href": self.url, "docId": self.doc_id}
        ready = time.monotonic() >= self.ready_at
        if expr == VISIBLE_TEXT:
            self.reads += 1
            return {**identity, "text": _SEARCH_RESULT["title"] if ready else ""}
        if expr == SEARCH_RESULTS:
            if self.change == "extracting":
                self.doc_id += 1
            return {**identity, "results": [_SEARCH_RESULT] if ready else []}
        assert expr.startswith("({href:")
        return identity


class _SearchPage(_FakeTab):
    def __init__(self, *, change: str = "") -> None:
        super().__init__("https://duckduckgo.com/?q=cats", "Cats")
        self.main_frame = _SearchFrame(self.url, change=change)
        self.frames = [self.main_frame]
        self.context = _ReadContext(_NoWorldCDP())  # Exercise the real search read using the fake frame.


async def test_search_waits_for_delayed_same_document_results(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _SearchPage()
    brave, opened = _search_brave(monkeypatch, [{"tabId": "t1", "botCheck": False}], search_page=page)
    result = await brave.search(
        _fake_session(), {"query": "cats"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert result["results"] == [_SEARCH_RESULT]
    assert page.main_frame.reads == len(opened) == 1


@pytest.mark.parametrize(("change", "reads"), [("settling", 0), ("extracting", 1)])
async def test_search_rejects_document_changes(monkeypatch: pytest.MonkeyPatch, change: str, reads: int) -> None:
    page = _SearchPage(change=change)
    brave, opened = _search_brave(monkeypatch, [{"tabId": "t1", "botCheck": False}], search_page=page)
    with pytest.raises(BrowserError) as exc:
        await brave.search(_fake_session(), {"query": "cats"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[])
    assert str(exc.value) == CHANGED
    assert page.main_frame.reads == reads
    assert len(opened) == 1


# guards browser.py search: results on the first engine are returned without advancing
async def test_search_returns_results_from_first_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    first = {"title": "Alpha", "url": "https://alpha.example/", "snippet": ""}
    brave, opened = _search_brave(
        monkeypatch,
        [{"tabId": "t1", "botCheck": False}],
        [{"results": [first], "hiddenResultsRemoved": 0}],
    )
    result = await brave.search(
        _fake_session(), {"query": "cats"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert result["engine"] == "DuckDuckGo"
    assert result["tried"] == ["DuckDuckGo"]
    assert result["count"] == 1
    assert result["results"] == [first]
    assert result["tabId"] == "t1"
    assert result["note"] == SEARCH_NOTE
    assert len(opened) == 1  # the second engine was never opened
    assert opened[0]["url"] == SEARCH_TEMPLATES["DuckDuckGo"].replace("<query>", quote("cats"))


# guards browser.py search: empty results with a bot check advance to the next engine and cool it down
async def test_search_falls_back_after_bot_check(monkeypatch: pytest.MonkeyPatch) -> None:
    second = {"title": "Beta", "url": "https://beta.example/", "snippet": ""}
    brave, opened = _search_brave(
        monkeypatch,
        [{"tabId": "t1", "botCheck": True}, {"tabId": "t2", "botCheck": False}],
        [{"results": [], "hiddenResultsRemoved": 0}, {"results": [second], "hiddenResultsRemoved": 0}],
    )
    result = await brave.search(
        _fake_session(), {"query": "cats"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert result["engine"] == "Google"
    assert result["tried"] == ["DuckDuckGo", "Google"]
    assert len(result["tried"]) == 2
    assert result["results"] == [second]
    assert len(opened) == 2
    assert brave._search.cooling("DuckDuckGo") is True  # the bot check started a cool-down


# guards browser.py search: maxResults truncates the returned results
async def test_search_truncates_to_max_results(monkeypatch: pytest.MonkeyPatch) -> None:
    results = [{"title": f"R{i}", "url": f"https://r{i}.example/", "snippet": ""} for i in range(3)]
    brave, _opened = _search_brave(
        monkeypatch,
        [{"tabId": "t1", "botCheck": False}],
        [{"results": results, "hiddenResultsRemoved": 2}],
    )
    result = await brave.search(
        _fake_session(), {"query": "cats", "maxResults": 2}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert result["count"] == 2
    assert result["results"] == results[:2]
    assert result["hiddenResultsRemoved"] == 2


# guards browser.py search: all engines empty returns count 0 and at most 3 tried engines
async def test_search_all_engines_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = {"results": [], "hiddenResultsRemoved": 0}
    brave, opened = _search_brave(
        monkeypatch,
        [
            {"tabId": "t1", "botCheck": False},
            {"tabId": "t2", "botCheck": False},
            {"tabId": "t3", "botCheck": False},
        ],
        [empty, empty, empty],
    )
    result = await brave.search(
        _fake_session(), {"query": "cats"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert result["count"] == 0
    assert result["results"] == []
    assert result["tried"] == ["DuckDuckGo", "Google", "Bing"]
    assert len(result["tried"]) <= 3
    assert result["tabId"] == ""
    assert result["engine"] == ""
    assert result["url"] == SEARCH_TEMPLATES["Bing"].replace("<query>", quote("cats"))
    assert len(opened) == 3


# guards browser.py search: explicit Brave returns the notice, opens nothing, changes no cool-down
async def test_search_explicit_brave_returns_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    brave, opened = _search_brave(monkeypatch, [], [])
    result = await brave.search(
        _fake_session(), {"query": "cats", "engine": "Brave"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert opened == []
    assert result["engine"] == "Brave"
    assert result["tried"] == ["Brave"]
    assert result["count"] == 0
    assert result["results"] == []
    assert result["tabId"] == ""
    assert result["hiddenResultsRemoved"] == 0
    assert result["url"] == SEARCH_TEMPLATES["Brave"].replace("<query>", quote("cats"))
    assert "Brave Search hides result addresses (cloaked redirects)" in result["note"]
    assert "DuckDuckGo" in result["note"]
    assert not any(brave._search.cooling(e) for e in ENGINES)


# guards browser.py search: a fallback that reaches Brave stops with the notice and never opens Brave
async def test_search_fallback_reaching_brave_returns_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = {"results": [], "hiddenResultsRemoved": 0}
    brave, opened = _search_brave(monkeypatch, [{"tabId": "t1", "botCheck": False}], [empty])
    result = await brave.search(
        _fake_session(), {"query": "cats", "engine": "Yahoo"}, session="s", screenshot_dirs=[], cwd=None, view_dirs=[]
    )
    assert [o["url"] for o in opened] == [SEARCH_TEMPLATES["Yahoo"].replace("<query>", quote("cats"))]
    assert result["engine"] == "Brave"
    assert result["tried"] == ["Yahoo", "Brave"]
    assert result["count"] == 0
    assert "Brave Search hides result addresses (cloaked redirects)" in result["note"]
    assert "Yahoo" not in result["note"]
    assert not brave._search.cooling("Brave")


# guards browser.py call: the search method dispatches to the search() method
async def test_call_dispatches_search(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    seen: dict[str, Any] = {}

    async def search(sess: Any, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        seen["args"] = args
        seen["kwargs"] = kwargs
        return {"results": []}

    monkeypatch.setattr(brave, "search", search)
    result = await brave.call("search", {"query": "cats"})
    assert result == {"results": []}
    assert seen["args"] == {"query": "cats"}
    assert seen["kwargs"] == {"session": "default", "screenshot_dirs": [], "cwd": None, "view_dirs": []}


# --- brave_errors: local-page console, pageerror and network watcher -----------


class _ErrCDP:
    """Fake CDP session for the error watcher: records sends, fires events into handlers."""

    def __init__(self, frame_id: str = "main-1") -> None:
        self.frame_id = frame_id
        self.handlers: dict[str, Any] = {}
        self.detached = False
        self.sent: list[str] = []

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append(method)
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": self.frame_id}}}
        return {}

    async def detach(self) -> None:
        self.detached = True

    def fire(self, event: str, params: dict[str, Any]) -> None:
        self.handlers[event](params)


class _ErrContext:
    def __init__(self, cdp: _ErrCDP) -> None:
        self.cdp = cdp

    async def new_cdp_session(self, page: Any) -> _ErrCDP:
        return self.cdp


class _ErrPage:
    def __init__(self, url: str) -> None:
        self.url = url
        self.closed = False
        self.context = _ErrContext(_ErrCDP())

    def is_closed(self) -> bool:
        return self.closed


def _err_brave(monkeypatch: pytest.MonkeyPatch, url: str) -> tuple[Brave, _ErrPage]:
    brave = Brave(headless=True)
    page = _ErrPage(url)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    return brave, page


def _err_fire_ctx(cdp: _ErrCDP, ctx_id: int, frame_id: str) -> None:
    aux = {"frameId": frame_id, "isDefault": True}
    cdp.fire("Runtime.executionContextCreated", {"context": {"id": ctx_id, "auxData": aux}})


def _err_console(cdp: _ErrCDP, ctx_id: int, text: str) -> None:
    cdp.fire("Runtime.consoleAPICalled", {"type": "error", "executionContextId": ctx_id, "args": [{"value": text}]})


async def test_errors_refuses_non_local_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, page = _err_brave(monkeypatch, "https://example.com/")
    with pytest.raises(BrowserError, match="local pages"):
        await brave.errors(_fake_session(), {"tabId": "t"})
    # the locality gate runs before the watcher attaches
    assert page not in brave._err_watch  # type: ignore[comparison-overlap]


async def test_errors_allowlisted_http_page_returns_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"allow": ["127.0.0.1:8080"]}')
    brave, page = _err_brave(monkeypatch, "http://127.0.0.1:8080/")
    brave._loaded[page] = ("http", "127.0.0.1", 8080)  # type: ignore[index]
    result = await brave.errors(_fake_session(), {"tabId": "t"})
    assert result["origin"] == "http://127.0.0.1:8080"
    assert result["entries"] == []


async def test_errors_virtual_page_records_console_pageerror_network_and_drops_subframe_and_stale(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, page = _err_brave(monkeypatch, virtual_url("/tmp/x.html"))  # noqa: S108 - string literal only, never opened
    cdp = page.context.cdp
    first = await brave.errors(_fake_session(), {"tabId": "t"})
    assert first["origin"] == VIRTUAL_ORIGIN
    assert first["entries"] == []
    assert cdp.sent == ["Page.enable", "Page.getFrameTree", "Network.enable", "Runtime.enable"]
    assert len(cdp.handlers) == 8

    _err_fire_ctx(cdp, 7, "main-1")  # main-frame default context
    _err_fire_ctx(cdp, 8, "sub-1")  # subframe context: its console errors must be dropped
    _err_console(cdp, 7, "boom")
    _err_console(cdp, 8, "subframe-secret")
    cdp.fire(
        "Runtime.exceptionThrown",
        {"exceptionDetails": {"executionContextId": 7, "exception": {"description": "kaboom"}}},
    )
    cdp.fire("Page.frameNavigated", {"frame": {"id": "main-1", "loaderId": "ld1"}})
    cdp.fire(
        "Network.requestWillBeSent",
        {
            "requestId": "r1",
            "frameId": "main-1",
            "loaderId": "ld1",
            "type": "Fetch",
            "request": {"method": "GET", "url": "https://x/track.gif?token=SECRETVALUE"},
        },
    )
    cdp.fire("Network.responseReceived", {"requestId": "r1", "response": {"status": 404}})

    second = await brave.errors(_fake_session(), {"tabId": "t"})
    assert second["total"] == 3
    assert [e["text"] for e in second["entries"] if e["type"] == "error"] == ["boom"]
    assert [e["text"] for e in second["entries"] if e["type"] == "pageerror"] == ["kaboom"]
    [network] = [e for e in second["entries"] if "status" in e]
    assert network["status"] == 404
    assert "token=REDACTED" in network["url"]
    assert "SECRETVALUE" not in network["url"]
    assert all("subframe-secret" not in str(e.get("text", "")) for e in second["entries"])

    cdp.fire("Runtime.executionContextsCleared", {})  # the document was replaced
    _err_fire_ctx(cdp, 9, "main-1")
    _err_console(cdp, 9, "newdoc")
    third = await brave.errors(_fake_session(), {"tabId": "t"})
    texts = [e.get("text") for e in third["entries"]]
    assert "newdoc" in texts
    assert "boom" not in texts  # entries of the stale document are dropped


async def test_errors_clamps_limit_and_reports_total(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, page = _err_brave(monkeypatch, virtual_url("/tmp/x.html"))  # noqa: S108 - string literal only, never opened
    await brave.errors(_fake_session(), {"tabId": "t"})
    cdp = page.context.cdp
    _err_fire_ctx(cdp, 7, "main-1")
    for text in ("e1", "e2", "e3"):
        _err_console(cdp, 7, text)
    result = await brave.errors(_fake_session(), {"tabId": "t", "limit": 2})
    assert result["total"] == 3
    assert [e["text"] for e in result["entries"]] == ["e2", "e3"]


async def test_errors_rechecks_origin_after_collect(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, _ = _err_brave(monkeypatch, virtual_url("/tmp/x.html"))  # noqa: S108 - string literal only, never opened
    calls = 0

    def flaky_origin(_page: Any) -> str | None:
        nonlocal calls
        calls += 1
        return VIRTUAL_ORIGIN if calls == 1 else None

    monkeypatch.setattr(brave, "_doc_origin", flaky_origin)
    with pytest.raises(BrowserError) as exc:
        await brave.errors(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED


async def test_errors_text_is_truncated(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, "{}")
    brave, page = _err_brave(monkeypatch, virtual_url("/tmp/x.html"))  # noqa: S108 - string literal only, never opened
    await brave.errors(_fake_session(), {"tabId": "t"})
    cdp = page.context.cdp
    _err_fire_ctx(cdp, 7, "main-1")
    _err_console(cdp, 7, "x" * 3000)
    result = await brave.errors(_fake_session(), {"tabId": "t"})
    assert len(result["entries"][0]["text"]) == 2000


# --- device emulation ----------------------------------------------------------


class _DevCDP:
    UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.detached = False

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append((method, params or {}))
        if method == "Browser.getVersion":
            return {"userAgent": self.UA}
        return {}

    async def detach(self) -> None:
        self.detached = True


class _DevContext:
    def __init__(self) -> None:
        self.sessions: list[_DevCDP] = []

    async def new_cdp_session(self, page: Any) -> _DevCDP:
        cdp = _DevCDP()
        self.sessions.append(cdp)
        return cdp


class _DevPage:
    def __init__(self, view: dict[str, float]) -> None:
        self.view = view
        self.context = _DevContext()
        self.main_frame: Any = SimpleNamespace()
        self.framenavigated: list[Any] = []
        self.loads: list[Any] = []
        self.waited: list[float] = []
        self.after_wait: dict[str, float] | None = None
        self.closed = False

    def on(self, event: str, handler: Any) -> None:
        if event == "framenavigated":
            self.framenavigated.append(handler)
        elif event == "load":
            self.loads.append(handler)

    def remove_listener(self, event: str, handler: Any) -> None:
        if event == "framenavigated":
            self.framenavigated.remove(handler)
        elif event == "load":
            self.loads.remove(handler)

    async def wait_for_load_state(self, state: str, **kwargs: Any) -> None:
        return None

    async def wait_for_timeout(self, timeout: float) -> None:  # noqa: ASYNC109
        self.waited.append(timeout)
        if self.after_wait is not None:
            self.view = self.after_wait

    def is_closed(self) -> bool:
        return self.closed

    async def evaluate(self, expr: str) -> dict[str, float]:
        return self.view


def _dev_brave(monkeypatch: pytest.MonkeyPatch, page: _DevPage) -> tuple[Brave, _DevPage]:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "_session_context", _stub_session(_fake_session()))
    monkeypatch.setattr(brave, "page", _stub_page_sess(page))
    return brave, page


def test_device_uas_derivation() -> None:
    desktop = _DevCDP.UA
    d, m, t = _device_uas(desktop)
    assert d == desktop
    assert m == (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    )
    assert t == (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    assert "131.0.0.0" in m and "131.0.0.0" in t


async def test_device_mobile_applies_and_reports_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 390.0, "height": 844.0, "dpr": 3.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    result = await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    assert result == {"tabId": "t", "preset": "mobile", "viewport": {"width": 390, "height": 844}}
    mobile_ua = _device_uas(_DevCDP.UA)[1]
    sent = page.context.sessions[0].sent
    metrics = {
        "width": 390,
        "height": 844,
        "deviceScaleFactor": 3,
        "mobile": True,
        "screenWidth": 390,
        "screenHeight": 844,
    }
    assert ("Emulation.setDeviceMetricsOverride", metrics) in sent
    assert ("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5}) in sent
    assert ("Emulation.setUserAgentOverride", {"userAgent": mobile_ua}) in sent
    assert page in brave._device  # type: ignore[comparison-overlap]
    assert brave._device[page]["cfg"]["kind"] == "mobile"  # type: ignore[index]
    assert page.context.sessions[0].detached is False


async def test_device_desktop_clears_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 1600.0, "height": 900.0, "dpr": 1.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    await brave.device(_fake_session(), {"tabId": "t", "preset": "desktop"})
    assert len(page.context.sessions) == 1
    session = page.context.sessions[0]
    assert ("Emulation.clearDeviceMetricsOverride", {}) in session.sent
    assert ("Emulation.setTouchEmulationEnabled", {"enabled": False}) in session.sent
    assert ("Emulation.setUserAgentOverride", {"userAgent": _DevCDP.UA}) in session.sent
    assert session.detached is True
    assert page not in brave._device  # type: ignore[comparison-overlap]
    assert page.framenavigated == []
    assert page.loads == []


async def test_device_desktop_reports_default_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 390.0, "height": 844.0, "dpr": 3.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    mobile = await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    assert mobile["viewport"] == {"width": 390, "height": 844}
    assert page.waited == []
    page.after_wait = {"width": 1600.0, "height": 900.0, "dpr": 1.0, "x": 0.0, "y": 0.0}
    desktop = await brave.device(_fake_session(), {"tabId": "t", "preset": "desktop"})
    assert page.waited == [100]
    assert desktop["viewport"] == {"width": 1600, "height": 900}


async def test_device_preset_change_reuses_session(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 820.0, "height": 1180.0, "dpr": 2.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    await brave.device(_fake_session(), {"tabId": "t", "preset": "tablet"})
    assert len(page.context.sessions) == 1
    assert len(page.framenavigated) == 1
    overrides = [p for m, p in page.context.sessions[0].sent if m == "Emulation.setDeviceMetricsOverride"]
    assert overrides[-1]["width"] == 820
    assert overrides[-1]["height"] == 1180
    assert overrides[-1]["deviceScaleFactor"] == 2


async def test_device_custom_requires_width_height(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 320.0, "height": 640.0, "dpr": 1.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    with pytest.raises(BrowserError, match="custom preset requires width and height"):
        await brave.device(_fake_session(), {"tabId": "t", "preset": "custom"})


async def test_device_custom_applies_exact_size(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 320.0, "height": 640.0, "dpr": 1.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "custom", "width": 320, "height": 640})
    sent = page.context.sessions[0].sent
    metrics = {
        "width": 320,
        "height": 640,
        "deviceScaleFactor": 1,
        "mobile": False,
        "screenWidth": 320,
        "screenHeight": 640,
    }
    assert ("Emulation.setDeviceMetricsOverride", metrics) in sent
    assert ("Emulation.setTouchEmulationEnabled", {"enabled": False}) in sent


async def test_device_reapplies_after_main_frame_navigation(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 390.0, "height": 844.0, "dpr": 3.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    assert len(page.framenavigated) == 1
    assert len(page.loads) == 1
    metrics = {
        "width": 390,
        "height": 844,
        "deviceScaleFactor": 3,
        "mobile": True,
        "screenWidth": 390,
        "screenHeight": 844,
    }
    session = page.context.sessions[0]
    session.sent.clear()
    page.framenavigated[0](page.main_frame)
    await asyncio.sleep(0.01)
    assert len(page.context.sessions) == 1
    assert ("Emulation.setDeviceMetricsOverride", metrics) in session.sent
    session.sent.clear()
    page.loads[0](page)
    await asyncio.sleep(0.01)
    assert ("Emulation.setDeviceMetricsOverride", metrics) in session.sent


async def test_device_reapply_recreates_dead_session(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 390.0, "height": 844.0, "dpr": 3.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    dead = page.context.sessions[0]

    async def boom(method: str, params: dict[str, Any] | None = None) -> Any:
        raise RuntimeError("session closed")

    dead.send = boom  # type: ignore[method-assign]
    page.framenavigated[0](page.main_frame)
    await asyncio.sleep(0.01)
    assert len(page.context.sessions) == 2
    assert brave._device[page]["cdp"] is page.context.sessions[1]  # type: ignore[index]
    assert any(m == "Emulation.setDeviceMetricsOverride" for m, _ in page.context.sessions[1].sent)


async def test_forget_page_drops_device_state(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _DevPage({"width": 390.0, "height": 844.0, "dpr": 3.0, "x": 0.0, "y": 0.0})
    brave, _ = _dev_brave(monkeypatch, page)
    await brave.device(_fake_session(), {"tabId": "t", "preset": "mobile"})
    await brave._forget_page(_fake_session(), page, "t")  # type: ignore[arg-type]
    assert page not in brave._device  # type: ignore[comparison-overlap]
    assert page not in brave._device_hooked  # type: ignore[comparison-overlap]
    assert page.context.sessions[0].detached is True
    assert page.framenavigated == []
    assert page.loads == []


# --- read: PDF mode -------------------------------------------------------------

_PDF_URL = "https://example.com/doc.pdf"
_PDF_ARTICLE: dict[str, Any] = {
    "text": "PDF body text",
    "title": "Doc title",
    "pdfPages": 3,
    "pdfPagesTruncated": False,
}


def _tiny_pdf() -> bytes:
    """A one-page PDF with known text ("Hello PDF"), built with pypdf for the fetch fake."""
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    content = pypdf.generic.DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 20 100 Td (Hello PDF) Tj ET")
    font = pypdf.generic.DictionaryObject()
    font[pypdf.generic.NameObject("/Type")] = pypdf.generic.NameObject("/Font")
    font[pypdf.generic.NameObject("/Subtype")] = pypdf.generic.NameObject("/Type1")
    font[pypdf.generic.NameObject("/BaseFont")] = pypdf.generic.NameObject("/Helvetica")
    content_ref = writer._add_object(content)  # pinned pypdf has no public object-registration hook
    font_ref = writer._add_object(font)
    resources = pypdf.generic.DictionaryObject()
    resources[pypdf.generic.NameObject("/Font")] = pypdf.generic.DictionaryObject(
        {pypdf.generic.NameObject("/F1"): font_ref}
    )
    page[pypdf.generic.NameObject("/Contents")] = content_ref
    page[pypdf.generic.NameObject("/Resources")] = resources
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _pdf_fetch_value() -> dict[str, Any]:
    return {"base64": base64.b64encode(_tiny_pdf()).decode("ascii")}


class _PdfCDPSession(_ReadCDPSession):
    """Fake CDP session for the PDF read: identity probe plus the in-page fetch expression."""

    def __init__(
        self,
        fetch_value: Any,
        *,
        after_href: str | None = None,
        final_href: str | None = None,
        final_probe_raises: bool = False,
    ) -> None:
        super().__init__()
        self.fetch_value = fetch_value
        self.after_href = after_href
        self.final_href = final_href
        self.final_probe_raises = final_probe_raises
        self.probes = 0

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Runtime.evaluate":
            expr = (params or {}).get("expression", "")
            if expr.startswith("({href:"):
                self.probes += 1
                if self.probes == 3 and self.final_probe_raises:
                    raise Exception("execution context destroyed")
                href = _PDF_URL if self.probes == 1 or self.after_href is None else self.after_href
                if self.probes == 3 and self.final_href is not None:
                    href = self.final_href
                return {"result": {"value": {"href": href, "docId": 0.0}}}
            if "fetch(location.href" in expr:
                return {"result": {"value": self.fetch_value}}
        return await super().send(method, params)


class _HangingPdfCDP(_PdfCDPSession):
    """The in-page fetch never resolves: the read must time out, not hang."""

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Runtime.evaluate":
            expr = (params or {}).get("expression", "")
            if "fetch(location.href" in expr:
                await asyncio.sleep(30)  # never completes within the patched timeout
        return await super().send(method, params)


class _PdfPage(_ReadPage):
    """Read-page fake that also carries the tab URL the PDF read reports."""

    def __init__(self, cdp: _ReadCDPSession) -> None:
        super().__init__(cdp)
        self.url = _PDF_URL


class _FakePdf:
    """Stand-in for the shared Pdf client: returns a canned extraction or raises."""

    def __init__(self, article: dict[str, Any], error: Exception | None = None) -> None:
        self.article = article
        self.error = error

    async def extract(self, data: bytes) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return self.article


def _pdf_brave(monkeypatch: pytest.MonkeyPatch, cdp: _ReadCDPSession, pdf: _FakePdf | None = None) -> Brave:
    """Brave whose frame/pdf-client stubs serve a fake tab marked as a PDF document."""
    brave = Brave(headless=True)
    page = _PdfPage(cdp)

    async def stub_frame(sess: Any, tab_id: str, frame_id: str | None) -> tuple[Any, Any, Any]:
        return page, page.main_frame, SimpleNamespace(blocked=[])

    async def stub_pdf_client() -> _FakePdf:
        return pdf if pdf is not None else _FakePdf(_PDF_ARTICLE)

    brave._pdf_doc[page] = True  # type: ignore[index]
    monkeypatch.setattr(brave, "frame", stub_frame)
    monkeypatch.setattr(brave, "_pdf_client", stub_pdf_client)
    monkeypatch.setattr(brave, "_visible", lambda url, settings: True)
    monkeypatch.setattr(brave, "unchanged", lambda page, frame, settings: True)
    return brave


async def test_read_pdf_returns_pdf_fields_without_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _pdf_brave(monkeypatch, _PdfCDPSession(_pdf_fetch_value()))
    result = await brave.read(_fake_session(), {"tabId": "t"})
    assert result["pdfPages"] == 3
    assert result["pdfPagesTruncated"] is False
    assert result["text"] == "PDF body text"
    assert result["title"] == "Doc title"
    assert result["url"] == _PDF_URL
    assert result["charOffset"] == 0
    assert result["charsTotal"] == len("PDF body text")
    assert result["nextCharOffset"] is None
    assert "controls" not in result
    assert "frames" not in result
    assert "hiddenTextRemoved" not in result
    assert "botCheck" not in result


async def test_read_pdf_pages_with_char_offset_and_max_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _pdf_brave(monkeypatch, _PdfCDPSession(_pdf_fetch_value()))
    result = await brave.read(_fake_session(), {"tabId": "t", "charOffset": 4, "maxChars": 4})
    assert result["text"] == "body"
    assert result["charOffset"] == 4
    assert result["charsTotal"] == len("PDF body text")
    assert result["nextCharOffset"] == 8


async def test_read_pdf_rejects_article_mode_on_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _pdf_brave(monkeypatch, _PdfCDPSession(_pdf_fetch_value()))
    with pytest.raises(BrowserError, match="use mode text"):
        await brave.read(_fake_session(), {"tabId": "t", "mode": "article"})


async def test_read_pdf_rejects_source_on_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = _pdf_brave(monkeypatch, _PdfCDPSession(_pdf_fetch_value()))
    with pytest.raises(BrowserError, match="use mode text"):
        await brave.read(_fake_session(), {"tabId": "t", "source": True})


async def test_read_pdf_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession({"error": "too-large"})
    brave = _pdf_brave(monkeypatch, cdp)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == "PDF too large to read (over 20 MB)."
    assert cdp.detached is True


async def test_read_pdf_changed_on_junk_fetch_result(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession({"error": "fetch-failed"})
    brave = _pdf_brave(monkeypatch, cdp)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED


async def test_read_pdf_maps_pdf_error(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession(_pdf_fetch_value())
    brave = _pdf_brave(monkeypatch, cdp, pdf=_FakePdf(_PDF_ARTICLE, error=PdfError("PDF is encrypted")))
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == "PDF is encrypted"


async def test_read_pdf_changed_when_identity_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession(_pdf_fetch_value(), after_href="https://example.com/other.pdf")
    brave = _pdf_brave(monkeypatch, cdp)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED
    assert cdp.detached is True


async def test_read_pdf_changed_when_identity_changes_after_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession(_pdf_fetch_value(), final_href="https://example.com/other.pdf")
    brave = _pdf_brave(monkeypatch, cdp)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED
    assert cdp.detached is True


async def test_read_pdf_changed_when_final_probe_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp = _PdfCDPSession(_pdf_fetch_value(), final_probe_raises=True)
    brave = _pdf_brave(monkeypatch, cdp)
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == CHANGED
    assert cdp.detached is True


async def test_read_pdf_times_out_on_hanging_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("roamr_mcp.browser._PDF_FETCH_TIMEOUT", 0.05)
    brave = _pdf_brave(monkeypatch, _HangingPdfCDP(_pdf_fetch_value()))
    with pytest.raises(BrowserError) as exc:
        await brave.read(_fake_session(), {"tabId": "t"})
    assert str(exc.value) == "Reading the PDF timed out."


# --- human hand-off (isolated context, adoption) --------------------------------
#
# Unit tests only: every browser object is a fake. They prove the daemon's bookkeeping
# (what is registered where, what is closed on which path, what is never recorded or
# returned), NOT that Chromium isolates the contexts. Needs a real-browser smoke test:
#   - a script in an agent tab (window.open, window.opener, same-origin access) cannot
#     reach the hand-off page, which sits in its own BrowserContext
#   - cookies set in the hand-off context never appear in the agent's other contexts,
#     and DO appear in the adopted tab
#   - a popup opened by the hand-off page (OAuth) stays in the hand-off context, is
#     invisible to brave_tabs, and is closed (not adopted) at done
#   - closing the window or the hand-off context in the real UI cancels the hand-off
#   - the real proxy/guards apply to the hand-off page (same launch flags and proxy)
# (lead's smoke step, outside this file)


class _HPage:
    """A tab or window fake: records close calls and fires registered handlers like Playwright."""

    def __init__(self, ctx: Any = None, url: str = "about:blank", title: str = "") -> None:
        self.context = ctx
        self.url = url
        self.main_frame = FakeFrame(url)
        self._title = title
        self.closed = False
        self.fail_close = False
        self.close_calls = 0
        self.handlers: dict[str, list[Any]] = {}
        self.html = ""

    def on(self, event: str, callback: Any) -> None:
        self.handlers.setdefault(event, []).append(callback)

    def fire(self, event: str, payload: Any = None) -> None:
        for callback in list(self.handlers.get(event, [])):
            callback(payload)

    def load(self, url: str, status: int = 200) -> None:
        request = SimpleNamespace(
            url=url, method="GET", resource_type="document", frame=self.main_frame, is_navigation_request=lambda: True
        )
        self.fire("response", SimpleNamespace(request=request, status=status, headers={}))
        self.url = self.main_frame.url = url
        self.fire("framenavigated", self.main_frame)

    async def title(self) -> str:
        return self._title

    async def set_content(self, html: str) -> None:
        self.html = html

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise Error("close failed")
        if not self.closed:
            self.closed = True
            if self.context is not None and self in self.context.pages:
                self.context.pages.remove(self)
            self.fire("close", self)


class _HCDP:
    """Window-bounds CDP fake: records (method, params, html at call time) and applies bounds like a real window."""

    def __init__(self, ctx: Any, page: Any) -> None:
        self.ctx = ctx
        self.page = page

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        ctx = self.ctx
        ctx.cdp_calls.append((method, params, self.page.html))
        if ctx.cdp_fail == method:
            raise Error("cdp boom")
        if method == "Browser.setWindowBounds":
            assert params is not None
            if not ctx.cdp_ignore_bounds:
                ctx.window_bounds.update(params["bounds"])
        return {"windowId": 7, "bounds": dict(ctx.window_bounds)}

    async def detach(self) -> None:
        self.ctx.cdp_detached += 1


class _HContext:
    def __init__(self, *, fail_page: bool = False, yield_in_new_page: bool = False) -> None:
        self.cdp_calls: list[tuple[str, Any, str]] = []
        self.cdp_fail: str | None = None
        self.cdp_ignore_bounds = False
        self.cdp_detached = 0
        self.window_bounds: dict[str, Any] = {
            "left": 100,
            "top": 80,
            "width": 1200,
            "height": 800,
            "windowState": "normal",
        }
        self.fail_page = fail_page
        self.pages: list[_HPage] = []
        self.handlers: dict[str, list[Any]] = {}
        self.closed = False
        self.close_calls = 0
        self.cookies: dict[str, str] = {}
        self.yield_in_new_page = yield_in_new_page

    def on(self, event: str, callback: Any) -> None:
        self.handlers.setdefault(event, []).append(callback)

    def fire(self, event: str, payload: Any = None) -> None:
        for callback in list(self.handlers.get(event, [])):
            callback(payload)

    async def route(self, *_a: Any, **_k: Any) -> None:
        return None

    async def new_cdp_session(self, page: Any) -> Any:
        return _HCDP(self, page)

    async def new_page(self) -> _HPage:
        if self.yield_in_new_page:
            await asyncio.sleep(0)
        if self.fail_page:
            raise Error("boom")
        page = _HPage(self)
        self.pages.append(page)
        self.fire("page", page)
        return page

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        for page in list(self.pages):
            page.closed = True
            page.fire("close", page)
        self.pages.clear()
        self.fire("close", self)


class _HBrowser:
    """new_context #0 is the code-window context, #1.. are hand-off target contexts."""

    def __init__(
        self, *, fail_at: set[int] | None = None, fail_page: bool = False, yield_new_page: bool = False
    ) -> None:
        self.fail_at = fail_at or set()
        self.fail_page = fail_page
        self.yield_new_page = yield_new_page
        self.contexts: list[_HContext] = []
        self.calls = 0

    async def new_context(self, **_kw: Any) -> _HContext:
        index = self.calls
        self.calls += 1
        await asyncio.sleep(0)
        if index in self.fail_at:
            raise Error("boom")
        ctx = _HContext(fail_page=self.fail_page and index == 0, yield_in_new_page=self.yield_new_page)
        self.contexts.append(ctx)
        return ctx


class _Rig:
    def __init__(self, brave: Brave, sess: _Session, ctx: Any, page: Any, tab_id: str, browser: _HBrowser):
        self.brave = brave
        self.sess = sess
        self.ctx = ctx  # the agent session's own context
        self.page = page  # the agent's source tab
        self.tab_id = tab_id
        self.browser = browser
        self.audit: Any = None
        self.goto_hook: Any = None

    async def start(self, *, session: str = "s", tab: bool = True, **extra: Any) -> tuple[dict[str, Any], Any]:
        args: dict[str, Any] = {"action": "start", "reason": "log in please", "timeoutMinutes": 1, **extra}
        if tab:
            args["tabId"] = self.tab_id
        result = await self.brave.handoff(self.sess, session, args)
        return result, self.brave._handoffs[result["handoffId"]]

    async def status(self, hid: str, session: str = "s") -> dict[str, Any]:
        return await self.brave.handoff(self.sess, session, {"action": "status", "handoffId": hid})

    async def cancel(self, hid: str, session: str = "s") -> dict[str, Any]:
        return await self.brave.handoff(self.sess, session, {"action": "cancel", "handoffId": hid})

    async def done(self, handoff: Any, hid: str, code: str | None = None) -> dict[str, str]:
        return await self.brave.handoff_done({"handoffId": hid, "code": code if code is not None else handoff.code})

    def code_ctx(self) -> _HContext:
        return self.browser.contexts[0]

    def window(self) -> _HPage:
        return self.code_ctx().pages[0]

    def audit_lines(self) -> list[dict[str, Any]]:
        if not self.audit.exists():
            return []
        return [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]


async def _settle() -> None:
    for _ in range(8):
        await asyncio.sleep(0)


async def _make_rig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    *,
    headless: bool = False,
    blocked: list[str] | None = None,
    **kw: Any,
) -> _Rig:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"audit": True, "protection": "standard", "debug": True, "blocked": blocked or []}))
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(settings))
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(tmp_path / "audit.log"))
    brave = Brave(headless=headless)
    fake_browser = _HBrowser(**kw)

    async def launch() -> Any:
        return fake_browser

    monkeypatch.setattr(brave, "_launch", launch)
    agent_ctx = _HContext()
    page = _HPage(agent_ctx, "https://example.com/login", "Secret title")
    agent_ctx.pages.append(page)
    sess = _fake_session(agent_ctx)
    sess.last_used = time.monotonic()
    brave.contexts["s"] = sess
    tab_id = (await brave.tabs(sess))[0]["tabId"]
    rig = _Rig(brave, sess, agent_ctx, page, tab_id, fake_browser)
    rig.audit = tmp_path / "audit.log"

    async def goto(target: Any, href: str) -> int:
        target.url = href
        if rig.goto_hook is not None:
            await rig.goto_hook(target, href)
        return 200

    monkeypatch.setattr(brave, "_goto", goto)
    return rig


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    made = await _make_rig(monkeypatch, tmp_path)
    yield made
    for handoff in made.brave._handoffs.values():
        if handoff.task is not None:
            handoff.task.cancel()
    await _settle()


@pytest.fixture
def private_handoff_gate(rig: _Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Callable[[], bool]:
    _settings(monkeypatch, tmp_path, '{"allow": ["10.0.0.5:443"]}')
    allowed = {("10.0.0.5", 443)}
    proxy = EgressProxy(allowlist=lambda: allowed)
    request = _parse_request(b"CONNECT 10.0.0.5:443 HTTP/1.1", [])
    rig.brave._proxy = proxy
    return lambda: proxy._passes_gate(ipaddress.ip_address("10.0.0.5"), request, allowed)


async def test_handoff_private_origin_before_and_after_adoption(
    rig: _Rig, private_handoff_gate: Callable[[], bool]
) -> None:
    url = "https://10.0.0.5/fixture"
    during_load = []

    async def hook(target: _HPage, href: str) -> None:
        target.load(href)
        during_load.append(private_handoff_gate())

    rig.goto_hook = hook
    result, handoff = await rig.start(tab=False, url=url)
    page = handoff.page
    assert during_load == [True]
    assert private_handoff_gate()
    page.load("https://example.com/")
    assert not private_handoff_gate()
    page.load(url)
    assert private_handoff_gate()
    assert page not in rig.sess.logs
    assert page not in rig.sess.dialogs
    assert page not in rig.brave._err_watch
    assert not rig.sess.visited

    assert await rig.done(handoff, result["handoffId"]) == {"status": "done"}
    assert private_handoff_gate()
    page.load("https://example.com/")
    assert not private_handoff_gate()
    page.load(url, status=403)
    assert not private_handoff_gate()
    page.load(url)
    assert private_handoff_gate()
    await page.close()
    assert not private_handoff_gate()
    assert page not in rig.brave._page_origins
    assert page not in rig.brave._loaded


@pytest.mark.parametrize("ending", ["cancel", "close", "adopt-fails", "start-fails", "cancel-close-fails"])
async def test_handoff_private_origin_cleanup(
    rig: _Rig, private_handoff_gate: Callable[[], bool], monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    url = "https://10.0.0.5/fixture"
    during_load = []

    async def hook(target: _HPage, href: str) -> None:
        target.load(href)
        during_load.append(private_handoff_gate())
        if ending == "start-fails":
            raise Error("net::ERR_CONNECTION_REFUSED")

    rig.goto_hook = hook
    if ending == "start-fails":
        with pytest.raises(Error, match="ERR_CONNECTION_REFUSED"):
            await rig.start(tab=False, url=url)
    else:
        result, handoff = await rig.start(tab=False, url=url)
        if ending == "close":
            handoff.context.fire("close", handoff.context)
            assert not private_handoff_gate()
            await _settle()
        elif ending == "adopt-fails":
            popup = await handoff.context.new_page()
            popup.fail_close = True
            with pytest.raises(BrowserError) as info:
                await rig.done(handoff, result["handoffId"])
            assert str(info.value) == _HANDOFF_FAILED
        else:
            if ending == "cancel-close-fails":

                async def fail_close() -> None:
                    raise Error("close failed")

                monkeypatch.setattr(handoff.context, "close", fail_close)
            assert (await rig.cancel(result["handoffId"]))["status"] == "cancelled"
            if ending == "cancel-close-fails":
                handoff.page.load(url)  # a live orphan cannot register the origin again
    assert during_load == [True]
    assert not private_handoff_gate()
    assert not rig.brave._page_origins
    assert not rig.brave._loaded
    assert not rig.sess.adopted


def _all_text(*parts: Any) -> str:
    return "\n".join(json.dumps(part, default=str) for part in parts)


# A. code secrecy


async def test_handoff_code_shape_and_uniqueness(rig: _Rig) -> None:
    codes = set()
    for _ in range(5):
        result, handoff = await rig.start()
        assert len(handoff.code) == 8
        assert set(handoff.code) <= set(_HANDOFF_ALPHABET)
        codes.add(handoff.code)
        await rig.cancel(result["handoffId"])
    assert len(codes) == 5


def test_alphabet_has_no_ambiguous_characters() -> None:
    assert len(set(_HANDOFF_ALPHABET)) == len(_HANDOFF_ALPHABET)
    assert not set(_HANDOFF_ALPHABET) & set("01OIL")  # the constant's own comment promises this


async def test_code_only_in_code_window_never_in_target_or_urls(rig: _Rig) -> None:
    _, handoff = await rig.start()
    assert handoff.code in rig.window().html
    assert handoff.window is rig.window()
    assert handoff.page.html == ""
    assert handoff.code not in handoff.page.url
    assert handoff.code not in rig.window().url
    assert rig.window().context is rig.code_ctx()
    assert handoff.context is not rig.code_ctx()
    assert handoff.page.context is handoff.context


async def test_code_never_in_any_output(
    rig: _Rig, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    outputs: list[Any] = []
    codes: list[str] = []
    r1, h1 = await rig.start(reason="REASON-ONE")
    codes.append(h1.code)
    outputs += [r1, await rig.status(r1["handoffId"])]
    for _ in range(2):
        with pytest.raises(BrowserError) as info:
            await rig.done(h1, r1["handoffId"], "AAAAAAAA")
        outputs.append(str(info.value))
    with pytest.raises(BrowserError) as info:
        await rig.done(h1, "nope", h1.code)
    outputs.append(str(info.value))
    outputs += [rig.brave.handoff_list(), await rig.cancel(r1["handoffId"])]
    with pytest.raises(BrowserError) as info:
        await rig.done(h1, r1["handoffId"], "AAAAAAAA")
    outputs.append(str(info.value))
    r2, h2 = await rig.start()
    codes.append(h2.code)
    outputs += [r2, await rig.done(h2, r2["handoffId"]), await rig.status(r2["handoffId"])]
    r3, h3 = await rig.start(tab=False, url="https://example.org/a")
    codes.append(h3.code)
    h3.expires_at = time.monotonic()
    await rig.brave._expire_handoff(h3)
    outputs.append(await rig.status(r3["handoffId"]))
    outputs.append(await rig.brave.tabs(rig.sess))
    blob = _all_text(*outputs) + rig.audit.read_text(encoding="utf-8") + caplog.text
    captured = capsys.readouterr()
    blob += captured.out + captured.err
    for code in codes:
        assert code not in blob
    assert "REASON-ONE" not in rig.audit.read_text(encoding="utf-8")
    # every record's code is wiped on a terminal path, including done
    assert all(h.code == "" for h in rig.brave._handoffs.values())


# B. new isolated context; the agent session does not contain it


async def test_target_is_new_context_in_no_session(rig: _Rig) -> None:
    before = len(rig.page.handlers.get("close", []))
    result, handoff = await rig.start()
    assert handoff.context is not rig.ctx
    assert handoff.context is rig.browser.contexts[1]
    assert not any(cast(Any, handoff.context) is c for c in rig.sess.adopted)
    assert handoff.page not in rig.brave._session_pages(rig.sess)
    assert handoff.page not in rig.sess.pages.values()
    assert handoff.page not in rig.sess.logs
    assert handoff.page not in rig.brave._err_watch
    assert set(handoff.page.handlers) == {"close", "framenavigated", "response"}  # proxy bookkeeping only
    assert "page" not in handoff.context.handlers  # no per-page watcher for popups
    assert len(rig.page.handlers.get("close", [])) == before  # source tab not hooked
    assert set(result) == {"handoffId", "status", "expiresAt"}  # no tabId before adoption
    for ctx in rig.brave.contexts.values():
        assert not any(cast(Any, handoff.context) is c for c in (ctx.context, *ctx.adopted))


async def test_source_tab_untouched_and_still_usable(rig: _Rig) -> None:
    result, handoff = await rig.start()
    assert handoff.page.url == "https://example.com/login"  # defaulted to the source tab's URL
    assert not rig.page.closed
    assert rig.page.close_calls == 0
    assert await rig.brave.page(rig.sess, rig.tab_id) is rig.page
    listed = await rig.brave.tabs(rig.sess)
    assert [(t["title"], t["url"]) for t in listed] == [("Secret title", "https://example.com/login")]
    await rig.page.close()  # agent closes its own tab: the hand-off is independent
    await _settle()
    assert (await rig.status(result["handoffId"]))["status"] == "waiting"


async def test_start_with_url_needs_no_tab_and_requires_one_of_them(rig: _Rig) -> None:
    _, handoff = await rig.start(tab=False, url="https://example.org/signin")
    assert handoff.page.url == "https://example.org/signin"
    assert handoff.origin == "https://example.org:443"
    with pytest.raises(BrowserError, match="Give a url or the tabId"):
        await rig.start(tab=False)
    with pytest.raises(BrowserError, match="Give a url or the tabId"):
        await rig.start(tab=False, url=5)


async def test_hidden_popup_in_target_context_is_not_listed_or_buffered(rig: _Rig) -> None:
    _, handoff = await rig.start()
    popup = await handoff.context.new_page()  # e.g. an OAuth window opened by the hand-off page
    popup.fire("console", SimpleNamespace(type="log", text="pw=hunter2"))
    handoff.page.fire("console", SimpleNamespace(type="log", text="pw=hunter2"))
    handoff.page.fire("dialog", SimpleNamespace(type="alert", message="m"))
    assert popup not in rig.brave._session_pages(rig.sess)
    assert popup not in rig.sess.logs
    assert popup not in rig.sess.dialogs
    assert popup not in rig.brave._err_watch
    assert handoff.page not in rig.sess.logs
    assert [t["url"] for t in await rig.brave.tabs(rig.sess)] == ["https://example.com/login"]
    assert not any(v in (popup, handoff.page) for v in rig.sess.pages.values())
    await rig.brave.handoff(rig.sess, "s", {"action": "cancel", "handoffId": next(iter(rig.brave._handoffs))})
    assert popup.closed  # closing the context takes its popups with it


# C. page cannot end a hand-off


async def test_page_actions_never_complete_or_end_handoff(rig: _Rig) -> None:
    result, handoff = await rig.start()
    page = handoff.page
    page.fire("framenavigated", SimpleNamespace(url="https://example.com/done?code=ABCD2345"))
    page.fire("console", SimpleNamespace(type="log", text="Done"))
    page.fire("request", None)
    page.url = "https://example.com/done"  # navigation never completes it
    await _settle()
    assert handoff.status == "waiting"
    assert (await rig.status(result["handoffId"]))["status"] == "waiting"
    assert handoff.context.close_calls == 0


async def test_page_window_close_cancels_and_closes_whole_context(rig: _Rig) -> None:
    _, handoff = await rig.start()
    await handoff.page.close()  # window.close() from the page
    await _settle()
    assert handoff.status == "cancelled"
    assert handoff.context.closed


# D. scoped to the owning session


async def test_other_session_cannot_status_cancel_or_learn_tab(rig: _Rig) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    for action in ("status", "cancel"):
        with pytest.raises(BrowserError) as info:
            await rig.brave.handoff(rig.sess, "other", {"action": action, "handoffId": hid})
        assert str(info.value) == _HANDOFF_NOT_FOUND
    assert handoff.status == "waiting"
    assert not handoff.context.closed
    await rig.done(handoff, hid)
    with pytest.raises(BrowserError) as info:
        await rig.status(hid, session="other")
    assert str(info.value) == _HANDOFF_NOT_FOUND
    assert "tabId" in await rig.status(hid)


async def test_unknown_or_non_string_handoff_id_not_found(rig: _Rig) -> None:
    await rig.start()
    for bad in ("nope", None, 5, ["x"]):
        with pytest.raises(BrowserError) as info:
            await rig.brave.handoff(rig.sess, "s", {"action": "status", "handoffId": bad})
        assert str(info.value) == _HANDOFF_NOT_FOUND


# E. every non-done path closes the whole hand-off context and never adopts


async def test_handoff_done_expired_deadline(rig: _Rig) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    handoff.expires_at = time.monotonic() - 1
    assert handoff.status == "waiting"
    # Call completion before yielding to the expiry task.
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, hid)
    assert str(info.value) == _HANDOFF_NOT_FOUND
    status = await rig.status(hid)
    assert status["status"] == "expired"
    assert "tabId" not in status
    assert handoff.context.closed
    assert rig.code_ctx().closed
    assert handoff.code == ""
    assert handoff.context not in rig.sess.adopted
    assert handoff.page not in rig.brave._session_pages(rig.sess)


async def _t_cancel(rig: _Rig, h: Any, hid: str) -> str:
    assert (await rig.cancel(hid))["status"] == "cancelled"
    return "cancelled"


async def _t_expire(rig: _Rig, h: Any, hid: str) -> str:
    assert h.task is not None
    h.task.cancel()
    h.expires_at = time.monotonic() + 0.01
    await rig.brave._expire_handoff(h)
    return "expired"


async def _t_wrong_codes(rig: _Rig, h: Any, hid: str) -> str:
    for _ in range(4):
        with pytest.raises(BrowserError, match="Wrong code"):
            await rig.done(h, hid, "AAAAAAAA")
        assert h.status == "waiting"
        assert not h.context.closed
    with pytest.raises(BrowserError, match="Too many attempts"):
        await rig.done(h, hid, "AAAAAAAA")
    return "cancelled"


async def _t_window_closed(rig: _Rig, h: Any, hid: str) -> str:
    assert h.window is not None
    await h.window.close()
    await _settle()
    return "cancelled"


async def _t_page_closed(rig: _Rig, h: Any, hid: str) -> str:
    await h.page.close()
    await _settle()
    return "cancelled"


async def _t_context_crash(rig: _Rig, h: Any, hid: str) -> str:
    h.context.fire("close", h.context)  # the browser dropped the context
    await _settle()
    return "cancelled"


async def _t_shutdown(rig: _Rig, h: Any, hid: str) -> str:
    await rig.brave.close()
    return "cancelled"


@pytest.mark.parametrize(
    "trigger",
    [_t_cancel, _t_expire, _t_wrong_codes, _t_window_closed, _t_page_closed, _t_context_crash, _t_shutdown],
)
async def test_non_done_paths_close_context_and_never_adopt(rig: _Rig, trigger: Any) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    code = handoff.code
    window = rig.window()
    expected = await trigger(rig, handoff, hid)
    assert handoff.status == expected
    assert handoff.status != "done"
    assert handoff.context.close_calls >= 1
    assert handoff.context.closed
    assert handoff.tab_id is None
    assert handoff.code == ""
    assert handoff.window is None
    assert window.closed or rig.code_ctx().closed
    assert rig.code_ctx().closed  # no active hand-off left: the code-window context goes too
    assert handoff.context not in rig.sess.adopted
    assert handoff.page not in rig.brave._session_pages(rig.sess)
    assert handoff.page not in rig.sess.pages.values()
    status = (await rig.status(hid)) if trigger is not _t_shutdown else {"status": handoff.status}
    assert status["status"] == expected
    assert "tabId" not in status
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, hid, code)  # even the real code is dead now
    assert str(info.value) == _HANDOFF_NOT_FOUND
    assert "done" not in [e["outcome"] for e in rig.audit_lines()]
    assert not rig.brave._pinned("s")


async def test_end_handoff_is_idempotent_after_terminal(rig: _Rig) -> None:
    _, handoff = await rig.start()
    await rig.brave._end_handoff(handoff, "cancelled")
    calls = handoff.context.close_calls
    await rig.brave._end_handoff(handoff, "expired")
    assert handoff.status == "cancelled"
    assert handoff.context.close_calls == calls
    assert [e["outcome"] for e in rig.audit_lines()] == ["start", "cancel"]


async def test_shutdown_closes_every_hand_off_and_adopted_unaffected_status(rig: _Rig) -> None:
    r1, h1 = await rig.start()
    r2, h2 = await rig.start(tab=False, url="https://example.org/x")
    await rig.brave.close()
    for h in (h1, h2):
        assert h.status == "cancelled"
        assert h.context.closed
        assert h.code == ""
    assert rig.code_ctx().closed
    assert r1["handoffId"] != r2["handoffId"]


# F. done = adoption


async def test_handoff_adoption_refreshes_idle_time(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.monotonic()
    monkeypatch.setattr("roamr_mcp.browser.time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    rig.sess.last_used = now
    result, handoff = await rig.start(timeoutMinutes=30)
    hid = result["handoffId"]
    now += 16 * 60

    assert await rig.done(handoff, hid) == {"status": "done"}
    # Run one idle sweep before any owner call can refresh its activity.
    for session in rig.brave._idle_sessions():
        await rig.brave._evict(session, expired=False)
    assert not handoff.context.closed

    status = await rig.brave.call("handoff", {"action": "status", "handoffId": hid}, session="s")
    assert status["status"] == "done"
    assert await rig.brave.page(rig.sess, status["tabId"]) is handoff.page


@pytest.mark.parametrize("outcome", ["evicts-lru", "eviction-fails", "target-closes"])
async def test_handoff_adoption_enforces_tab_cap(rig: _Rig, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    pages = []
    for index in range(9):
        page = await rig.ctx.new_page()
        page.url = f"https://example.com/{index}"
        rig.sess.tab_use[page] = float(index)
        pages.append(page)
    lru = pages[4]
    rig.sess.tab_use[lru] = -1
    hidden = await rig.ctx.new_page()  # about:blank does not count and cannot be evicted
    rig.sess.tab_use[hidden] = -2
    before = await rig.brave.tabs(rig.sess)
    assert len(before) == 10
    lru_id = next(tab["tabId"] for tab in before if tab["url"] == lru.url)

    result, handoff = await rig.start()
    hid = result["handoffId"]
    if outcome == "eviction-fails":
        lru.fail_close = True
    elif outcome == "target-closes":
        close = lru.close

        async def close_both() -> None:
            await close()
            await handoff.page.close()

        monkeypatch.setattr(lru, "close", close_both)

    if outcome != "evicts-lru":
        with pytest.raises(BrowserError) as info:
            await rig.done(handoff, hid)
        assert str(info.value) == _HANDOFF_FAILED
        status = await rig.status(hid)
        assert status["status"] == "cancelled"
        assert "tabId" not in status
        assert handoff.context.closed
        assert handoff.context not in rig.sess.adopted
        assert await rig.brave.tabs(rig.sess) == [
            tab for tab in before if outcome == "eviction-fails" or tab["tabId"] != lru_id
        ]
    else:
        assert await rig.done(handoff, hid) == {"status": "done"}
        adopted_id = (await rig.status(hid))["tabId"]
        after = await rig.brave.tabs(rig.sess)
        assert len(after) == 10
        assert {tab["tabId"] for tab in after} == ({tab["tabId"] for tab in before} - {lru_id}) | {adopted_id}
        assert lru.closed
        assert await rig.brave.page(rig.sess, adopted_id) is handoff.page
    assert not hidden.closed


@pytest.fixture
async def other_tab_at_cap(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("roamr_mcp.browser._TAB_CAP", 2)
    other = await rig.ctx.new_page()
    other.url = "https://example.com/other"
    return other


@pytest.mark.parametrize("url", [None, "https://example.org/signin"])
async def test_handoff_adoption_preserves_source_on_success(rig: _Rig, other_tab_at_cap: Any, url: str | None) -> None:
    other = other_tab_at_cap
    other_id = next(tab["tabId"] for tab in await rig.brave.tabs(rig.sess) if tab["url"] == other.url)
    result, handoff = await rig.start(url=url)
    hid = result["handoffId"]
    rig.sess.tab_use[rig.page] = 0
    rig.sess.tab_use[other] = 1
    assert handoff.page.url == (url or rig.page.url)
    assert "evictedTabId" not in await rig.status(hid)

    assert await rig.done(handoff, hid) == {"status": "done"}

    assert not rig.page.closed
    assert other.closed
    status = await rig.status(hid)
    assert status["status"] == "done"
    assert status["evictedTabId"] == other_id
    assert rig.sess.pages[status["tabId"]] is handoff.page
    assert rig.sess.pages[rig.tab_id] is rig.page
    assert other_id not in rig.sess.pages


async def test_handoff_adoption_preserves_source_on_failure(
    rig: _Rig, other_tab_at_cap: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = other_tab_at_cap
    result, handoff = await rig.start()
    hid = result["handoffId"]
    rig.sess.tab_use[rig.page] = 0
    rig.sess.tab_use[other] = 1
    watch_errors = rig.brave._watch_errors_quiet

    async def close_target(sess: _Session, page: Any) -> None:
        await watch_errors(sess, page)
        await page.close()

    monkeypatch.setattr(rig.brave, "_watch_errors_quiet", close_target)

    with pytest.raises(BrowserError, match=_HANDOFF_FAILED):
        await rig.done(handoff, hid)

    assert not rig.page.closed
    assert rig.sess.pages[rig.tab_id] is rig.page
    assert other.closed  # eviction is not rolled back
    assert handoff.context.closed
    status = await rig.status(hid)
    assert status["status"] == "cancelled"
    assert "tabId" not in status
    assert "evictedTabId" not in status


async def test_done_adopts_context_and_returns_new_tab_id_only_then(rig: _Rig) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    waiting = await rig.status(hid)
    assert waiting["status"] == "waiting"
    assert "tabId" not in waiting
    handoff.context.cookies["sid"] = "login-cookie"  # set by the human in the hand-off context
    assert await rig.done(handoff, hid) == {"status": "done"}
    status = await rig.status(hid)
    assert status["status"] == "done"
    assert "evictedTabId" not in status
    new_tab = status["tabId"]
    assert new_tab != rig.tab_id
    assert rig.sess.pages[new_tab] is handoff.page
    assert handoff.context in rig.sess.adopted
    assert not handoff.context.closed
    assert handoff.context.close_calls == 0
    assert handoff.window is None
    assert rig.code_ctx().closed
    assert await rig.brave.page(rig.sess, new_tab) is handoff.page
    assert {t["tabId"] for t in await rig.brave.tabs(rig.sess)} == {rig.tab_id, new_tab}
    assert handoff.code == ""
    # cookie jars stay separate objects (real isolation needs the browser smoke test)
    assert rig.ctx.cookies == {}
    assert rig.sess.context is rig.ctx
    assert [e["outcome"] for e in rig.audit_lines()] == ["start", "done"]
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, hid, "AAAAAAAA")  # single use
    assert str(info.value) == _HANDOFF_NOT_FOUND


async def test_adoption_does_not_replay_or_share_buffers(rig: _Rig) -> None:
    result, handoff = await rig.start()
    page = handoff.page
    page.fire("console", SimpleNamespace(type="log", text="typed-secret"))
    page.fire("dialog", SimpleNamespace(type="alert", message="m"))
    await rig.done(handoff, result["handoffId"])
    assert [e["text"] for e in rig.sess.logs[page]["console"]] == []
    assert rig.sess.logs[page]["network"] == []
    assert rig.sess.dialogs[page] == []
    page.fire("console", SimpleNamespace(type="log", text="after"))
    assert [e["text"] for e in rig.sess.logs[page]["console"]] == ["after"]


async def test_adopted_context_watches_later_popups(rig: _Rig) -> None:
    result, handoff = await rig.start()
    await rig.done(handoff, result["handoffId"])
    popup = await handoff.context.new_page()
    assert popup in rig.sess.logs  # normal agent-tab watching after adoption


async def test_done_leaves_other_tabs_and_their_state_alone(rig: _Rig) -> None:
    rig.sess.logs[rig.page] = {"console": [{"text": "mine"}], "network": []}
    result, handoff = await rig.start()
    await rig.done(handoff, result["handoffId"])
    assert rig.sess.logs[rig.page]["console"] == [{"text": "mine"}]
    assert rig.sess.pages[rig.tab_id] is rig.page


async def test_wrong_code_attempts_and_exact_comparison(rig: _Rig) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    near = handoff.code[:-1] + ("2" if handoff.code[-1] != "2" else "3")
    for used, bad in enumerate((near, handoff.code[:-1], handoff.code + "2", "   "), start=1):
        with pytest.raises(BrowserError) as info:
            await rig.done(handoff, hid, bad)
        assert str(info.value) == f"Wrong code. {5 - used} attempts left."
        assert handoff.attempts == used
        assert handoff.status == "waiting"
    for bad_type in (None, 12345678, b"x"):
        with pytest.raises(BrowserError) as info:
            await rig.brave.handoff_done({"handoffId": hid, "code": bad_type})
        assert str(info.value) == _HANDOFF_NOT_FOUND
    assert handoff.attempts == 4
    assert await rig.done(handoff, hid, f"  {handoff.code.lower()}\n") == {"status": "done"}


# F2. adoption races and failures


async def test_adopting_state_is_waiting_and_uncancellable(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    result, handoff = await rig.start()
    hid = result["handoffId"]
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(sess: Any, page: Any) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(rig.brave, "_watch_errors_quiet", gated)
    task = asyncio.create_task(rig.done(handoff, hid))
    await entered.wait()
    assert handoff.status == "adopting"
    status = await rig.status(hid)
    assert status == {"handoffId": hid, "status": "waiting", "expiresAt": handoff.expires_iso}
    assert rig.brave._pinned("s")
    assert rig.brave.handoff_list() == []  # not offered for completion again
    await rig.cancel(hid)  # no effect on an adopting hand-off
    await rig.brave._end_handoff(handoff, "expired")
    assert handoff.status == "adopting"
    assert not handoff.context.closed
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, hid, "AAAAAAAA")
    assert str(info.value) == _HANDOFF_NOT_FOUND
    release.set()
    assert await task == {"status": "done"}
    assert (await rig.status(hid))["status"] == "done"
    assert not rig.brave._pinned("s")


async def test_owner_session_evicted_during_adoption_fails_closed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    result, handoff = await rig.start()

    async def evict(sess: Any, page: Any) -> None:
        rig.brave.contexts.pop("s", None)

    monkeypatch.setattr(rig.brave, "_watch_errors_quiet", evict)
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, result["handoffId"])
    assert str(info.value) == _HANDOFF_FAILED
    assert handoff.status == "cancelled"
    assert handoff.context.closed
    assert handoff.tab_id is None
    assert handoff.context not in rig.sess.adopted
    assert handoff.page not in rig.sess.pages.values()
    assert rig.code_ctx().closed
    assert [e["outcome"] for e in rig.audit_lines()] == ["start", "cancel"]


async def test_target_page_closed_during_adoption_fails_closed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    result, handoff = await rig.start()

    async def close_page(sess: Any, page: Any) -> None:
        await page.close()

    monkeypatch.setattr(rig.brave, "_watch_errors_quiet", close_page)
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, result["handoffId"])
    assert str(info.value) == _HANDOFF_FAILED
    assert handoff.status == "cancelled"
    assert handoff.context.closed
    assert handoff.tab_id is None


async def test_unexpected_error_during_adoption_fails_closed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    result, handoff = await rig.start()

    def boom(sess: Any, page: Any) -> None:
        raise RuntimeError("SECRET-INTERNAL " + handoff.code)

    monkeypatch.setattr(rig.brave, "_watch", boom)
    with pytest.raises(BrowserError) as info:
        await rig.done(handoff, result["handoffId"])
    assert str(info.value) == _HANDOFF_FAILED
    assert "SECRET-INTERNAL" not in str(info.value)
    assert handoff.status == "cancelled"
    assert handoff.context.closed
    assert handoff.tab_id is None


async def test_popup_close_failure_during_adoption_never_hands_popup_to_agent(rig: _Rig) -> None:
    result, handoff = await rig.start()
    popup = await handoff.context.new_page()
    popup.url = "https://oauth.example/consent"
    popup.fail_close = True  # the human's leftover window refuses to close
    try:
        await rig.done(handoff, result["handoffId"])
    except BrowserError:
        # failing closed is fine: the whole context must then be gone
        assert handoff.status == "cancelled"
        assert handoff.context.closed
        assert handoff.tab_id is None
    else:
        # if adoption went on, the leftover popup must not be visible to the agent
        assert popup not in rig.brave._session_pages(rig.sess)
        assert "oauth.example" not in _all_text(await rig.brave.tabs(rig.sess))


# G. window / target problems at start


async def test_code_window_context_failure_creates_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, fail_at={0})
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == _HANDOFF_WINDOW
    assert rig.brave._handoffs == {}
    assert rig.brave._handoff_context is None
    assert rig.browser.contexts == []
    assert not rig.brave._pinned("s")
    assert rig.audit_lines() == []


async def test_code_window_page_failure_closes_window_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, fail_page=True)
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == _HANDOFF_WINDOW
    assert rig.brave._handoffs == {}
    assert rig.brave._handoff_context is None
    assert rig.browser.contexts[0].closed
    assert len(rig.browser.contexts) == 1  # the target context was never created


async def test_set_content_failure_creates_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path)

    async def boom(self: _HPage, html: str) -> None:
        raise Error("boom")

    monkeypatch.setattr(_HPage, "set_content", boom)
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == _HANDOFF_WINDOW
    assert rig.brave._handoffs == {}
    assert rig.browser.contexts[0].closed
    assert len(rig.browser.contexts) == 1


async def test_code_window_bounds_calls_and_order(rig: _Rig) -> None:
    result, handoff = await rig.start()
    ctx = rig.code_ctx()
    assert [c[0] for c in ctx.cdp_calls] == [
        "Browser.getWindowForTarget",
        "Browser.setWindowBounds",
        "Browser.setWindowBounds",
        "Browser.getWindowForTarget",
    ]
    assert ctx.cdp_calls[1][1] == {"windowId": 7, "bounds": {"windowState": "normal"}}
    assert ctx.cdp_calls[2][1] == {
        "windowId": 7,
        "bounds": {"windowState": "normal", "left": 0, "top": 0, "width": 520, "height": 300},
    }
    assert ctx.window_bounds["width"] == 520 and ctx.window_bounds["height"] == 300
    assert all(call[2] == "" for call in ctx.cdp_calls)  # no code drawn before or during the bounds calls
    assert handoff.code in rig.window().html
    assert ctx.cdp_detached == 1
    assert handoff.code not in _all_text(ctx.cdp_calls)
    assert result["status"] == "waiting"


def test_code_window_html_is_large_monospace_high_contrast() -> None:
    page = Brave._handoff_html("abc", "ABCD2345", "why", "t", "https://example.com")
    assert "bold 48px/64px" in page and "monospace" in page
    assert "letter-spacing:.25em" in page and "color:#000" in page and "background:#fff" in page
    assert page.index("ABCD2345") < page.index("why")  # the code comes first


@pytest.mark.parametrize("fail", ["Browser.getWindowForTarget", "Browser.setWindowBounds"])
async def test_code_window_bounds_error_fails_atomically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, fail: str
) -> None:
    rig = await _make_rig(monkeypatch, tmp_path)
    original = _HContext.new_cdp_session

    async def failing(self: _HContext, page: Any) -> Any:
        self.cdp_fail = fail
        return await original(self, page)

    monkeypatch.setattr(_HContext, "new_cdp_session", failing)
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == _HANDOFF_WINDOW
    ctx = rig.browser.contexts[0]
    assert all(call[2] == "" for call in ctx.cdp_calls)
    assert ctx.cdp_detached == 1
    assert ctx.closed
    assert len(rig.browser.contexts) == 1  # target never created
    assert rig.brave._handoffs == {}
    assert rig.brave._handoff_context is None
    assert rig.audit_lines() == []


async def test_code_window_bounds_not_applied_fails_atomically(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path)
    original = _HContext.new_cdp_session

    async def ignoring(self: _HContext, page: Any) -> Any:
        self.cdp_ignore_bounds = True
        return await original(self, page)

    monkeypatch.setattr(_HContext, "new_cdp_session", ignoring)
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == _HANDOFF_WINDOW
    ctx = rig.browser.contexts[0]
    assert all(call[2] == "" for call in ctx.cdp_calls)
    assert ctx.closed and len(rig.browser.contexts) == 1
    assert rig.brave._handoffs == {} and rig.brave._handoff_context is None
    assert not rig.brave._pinned("s")


async def test_target_context_failure_closes_code_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, fail_at={1})
    with pytest.raises(Error):
        await rig.start()
    assert rig.brave._handoffs == {}
    assert rig.brave._handoff_context is None
    assert rig.code_ctx().closed
    assert rig.audit_lines() == []


async def test_target_load_failure_closes_both_contexts(rig: _Rig) -> None:
    async def hook(target: Any, href: str) -> None:
        raise Error("net::ERR_CONNECTION_REFUSED")

    rig.goto_hook = hook
    with pytest.raises(Exception, match="ERR_CONNECTION_REFUSED"):
        await rig.start()
    assert rig.brave._handoffs == {}
    assert rig.browser.contexts[1].closed
    assert rig.code_ctx().closed
    assert rig.brave._handoff_context is None
    assert not rig.brave._pinned("s")
    assert rig.audit_lines() == []


async def test_redirect_to_blocked_host_closes_both_contexts(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, blocked=["evil.example"])

    async def hook(target: Any, href: str) -> None:
        target.url = "https://evil.example/landing"

    rig.goto_hook = hook
    with pytest.raises(BrowserError) as info:
        await rig.start()
    assert str(info.value) == HIDDEN
    assert rig.brave._handoffs == {}
    assert rig.browser.contexts[1].closed
    assert rig.code_ctx().closed


async def test_blocked_start_url_creates_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, blocked=["evil.example"])
    with pytest.raises(BrowserError) as info:
        await rig.start(tab=False, url="https://evil.example/x")
    assert str(info.value) == HIDDEN
    assert rig.browser.contexts == []
    assert rig.brave._handoffs == {}


async def test_window_closed_during_target_startup_is_not_left_waiting(rig: _Rig) -> None:
    async def hook(target: Any, href: str) -> None:
        await rig.window().close()  # the human (or a crash) closes the code window while the target loads

    rig.goto_hook = hook
    with contextlib.suppress(BrowserError):
        await rig.start()
    await _settle()
    # a hand-off whose code window is gone can never be completed by a human: it must not stay active
    assert rig.brave.handoff_list() == []
    assert not rig.brave._pinned("s")
    for ctx in rig.browser.contexts[1:]:
        assert ctx.closed


async def test_target_page_closed_during_startup_is_not_left_waiting(rig: _Rig) -> None:
    async def hook(target: Any, href: str) -> None:
        await target.close()

    rig.goto_hook = hook
    with contextlib.suppress(BrowserError):
        await rig.start()
    await _settle()
    assert rig.brave.handoff_list() == []
    assert not rig.brave._pinned("s")
    assert rig.browser.contexts[1].closed


async def test_target_context_crash_during_startup_is_not_left_waiting(rig: _Rig) -> None:
    async def hook(target: Any, href: str) -> None:
        target.context.fire("close", target.context)

    rig.goto_hook = hook
    with contextlib.suppress(BrowserError):
        await rig.start()
    await _settle()
    assert rig.brave.handoff_list() == []
    assert not rig.brave._pinned("s")


# H. pinning, caps, concurrency


async def test_pinned_session_skips_idle_lru_and_evict(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("roamr_mcp.browser._IDLE_SECONDS", 0.000001)
    brave = rig.brave
    rig.sess.last_used = time.monotonic() - 100
    idle = _fake_session(_HContext())
    idle.last_used = time.monotonic() - 50
    brave.contexts["idle"] = idle
    assert set(brave._idle_sessions()) == {"s", "idle"}
    await rig.start()
    assert brave._pinned("s")
    assert brave._idle_sessions() == ["idle"]
    assert brave._lru_session() == "idle"
    await brave._evict("s", expired=True)
    assert "s" in brave.contexts
    assert "s" not in brave._expired
    await brave._evict("idle", expired=False)
    assert "idle" not in brave.contexts
    assert brave._lru_session() is None


async def test_evicting_unpinned_session_closes_adopted_contexts_too(rig: _Rig) -> None:
    result, handoff = await rig.start()
    await rig.done(handoff, result["handoffId"])
    assert not rig.brave._pinned("s")
    await rig.brave._evict("s", expired=False)
    assert handoff.context.closed
    assert rig.ctx.closed


async def test_hand_off_context_of_other_session_not_closed_by_evicting_another(rig: _Rig) -> None:
    other = _fake_session(_HContext())
    other.last_used = time.monotonic()
    rig.brave.contexts["o"] = other
    _, handoff = await rig.start()
    await rig.brave._evict("o", expired=False)
    assert not handoff.context.closed
    assert handoff.status == "waiting"


async def test_max_active_and_independent_ids_codes_attempts(rig: _Rig) -> None:
    started = [await rig.start(tab=False, url=f"https://example.org/{n}") for n in range(3)]
    ids = [r["handoffId"] for r, _ in started]
    codes = [h.code for _, h in started]
    assert len(set(ids)) == 3
    assert len(set(codes)) == 3
    with pytest.raises(BrowserError, match="Too many hand-offs"):
        await rig.start()
    assert len(rig.browser.contexts) == 4  # code window + 3 targets; nothing created for the refused one
    a, b = started[0][1], started[1][1]
    with pytest.raises(BrowserError, match="Wrong code"):
        await rig.done(a, ids[0], codes[1])  # B's code on A
    assert a.attempts == 1
    assert b.attempts == 0
    await rig.cancel(ids[0])
    assert a.context.closed
    assert not b.context.closed
    assert not rig.code_ctx().closed  # still needed by the others
    assert {i["handoffId"] for i in rig.brave.handoff_list()} == {ids[1], ids[2]}
    await rig.done(b, ids[1])
    assert not rig.code_ctx().closed  # one more still waiting
    await rig.cancel(ids[2])
    assert rig.code_ctx().closed
    tab_b = (await rig.status(ids[1]))["tabId"]
    assert rig.sess.pages[tab_b] is b.page


async def test_concurrent_starts_do_not_leak_a_code_window_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, yield_new_page=True)
    first, second = await asyncio.gather(
        rig.start(tab=False, url="https://example.org/a"), rig.start(tab=False, url="https://example.org/b")
    )
    assert first[0]["handoffId"] != second[0]["handoffId"]
    await rig.cancel(first[0]["handoffId"])
    await rig.cancel(second[0]["handoffId"])
    await _settle()
    # every context the daemon opened is closed once nothing is active
    assert all(c.closed for c in rig.browser.contexts)


async def test_adopted_cap_and_pruning(rig: _Rig) -> None:
    hands = []
    for n in range(4):
        result, handoff = await rig.start(tab=False, url=f"https://example.org/{n}")
        await rig.done(handoff, result["handoffId"])
        hands.append(handoff)
    assert len(rig.sess.adopted) == 4
    with pytest.raises(BrowserError, match="Too many hand-off tabs"):
        await rig.start(tab=False, url="https://example.org/5")
    await hands[0].page.close()  # the agent closes one adopted tab; its empty context is pruned next start
    await rig.start(tab=False, url="https://example.org/6")
    await _settle()
    assert hands[0].context.closed
    assert hands[0].context not in rig.sess.adopted


async def test_handoff_reserves_adoption_capacity_while_waiting(rig: _Rig) -> None:
    for _ in range(3):
        result, handoff = await rig.start()
        await rig.done(handoff, result["handoffId"])

    result, pending = await rig.start()
    assert pending.context not in rig.sess.adopted
    calls = rig.browser.calls
    with pytest.raises(BrowserError, match="Too many hand-off tabs"):
        await rig.start()
    assert rig.browser.calls == calls

    await rig.cancel(result["handoffId"])
    result, replacement = await rig.start()
    await rig.done(replacement, result["handoffId"])
    assert len(rig.sess.adopted) == 4


async def test_handoff_reserves_adoption_capacity_during_start(rig: _Rig) -> None:
    for _ in range(3):
        result, handoff = await rig.start()
        await rig.done(handoff, result["handoffId"])

    loading = asyncio.Event()
    finish = asyncio.Event()
    url = "https://example.org/slow"

    async def hook(target: Any, href: str) -> None:
        if href == url:
            loading.set()
            await finish.wait()

    rig.goto_hook = hook
    starting = asyncio.create_task(rig.start(tab=False, url=url))
    try:
        await loading.wait()
        assert rig.brave.handoff_list() == []
        with pytest.raises(BrowserError, match="Too many hand-off tabs"):
            await rig.start()
    finally:
        starting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await starting

    result, replacement = await rig.start()
    await rig.done(replacement, result["handoffId"])
    assert len(rig.sess.adopted) == 4


async def test_finished_records_are_bounded(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("roamr_mcp.browser._HANDOFF_KEEP", 2)
    ids = []
    for n in range(5):
        result, _ = await rig.start(tab=False, url=f"https://example.org/{n}")
        ids.append(result["handoffId"])
        await rig.cancel(result["handoffId"])
    await rig.start(tab=False, url="https://example.org/z")
    assert len(rig.brave._handoffs) <= 3
    with pytest.raises(BrowserError) as info:
        await rig.status(ids[0])
    assert str(info.value) == _HANDOFF_NOT_FOUND


# I. headless refusal and input validation


async def test_headless_refuses_handoff_and_creates_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    rig = await _make_rig(monkeypatch, tmp_path, headless=True)
    for action in ("start", "status", "cancel"):
        with pytest.raises(BrowserError) as info:
            await rig.brave.handoff(
                rig.sess, "s", {"action": action, "tabId": rig.tab_id, "reason": "r", "handoffId": "x"}
            )
        assert str(info.value) == _HANDOFF_VISIBLE
    with pytest.raises(BrowserError) as info:
        await rig.brave.call("handoff", {"action": "start", "tabId": rig.tab_id, "reason": "r"}, session="s")
    assert str(info.value) == _HANDOFF_VISIBLE
    assert rig.brave._handoffs == {}
    assert rig.browser.contexts == []


async def test_start_input_validation_creates_nothing(rig: _Rig) -> None:
    for extra in (
        {"reason": ""},
        {"reason": "x" * 201},
        {"reason": 5},
        {"timeoutMinutes": 0},
        {"timeoutMinutes": 31},
        {"timeoutMinutes": True},
        {"timeoutMinutes": "5"},
    ):
        with pytest.raises(BrowserError):
            await rig.start(**extra)
    with pytest.raises(BrowserError, match="Unknown hand-off action"):
        await rig.brave.handoff(rig.sess, "s", {"action": "bogus"})
    assert rig.brave._handoffs == {}
    assert rig.browser.contexts == []


# K. audit lines


async def test_handoff_audit_lines_origin_only(rig: _Rig) -> None:
    leaky = "SECRETREASON-do-not-log"
    r1, h1 = await rig.start(reason=leaky, tab=False, url="https://example.org/path/secret?token=abc")
    c1 = h1.code
    await rig.cancel(r1["handoffId"])
    r2, h2 = await rig.start(reason=leaky)
    c2 = h2.code
    await rig.done(h2, r2["handoffId"], c2)
    _, h3 = await rig.start(reason=leaky, tab=False, url="https://example.net/")
    c3 = h3.code
    h3.expires_at = time.monotonic()
    await rig.brave._expire_handoff(h3)
    lines = rig.audit_lines()
    assert [(e["tool"], e["outcome"]) for e in lines] == [
        ("handoff", "start"),
        ("handoff", "cancel"),
        ("handoff", "start"),
        ("handoff", "done"),
        ("handoff", "start"),
        ("handoff", "expire"),
    ]
    assert [e["origin"] for e in lines] == [
        "https://example.org:443",
        "https://example.org:443",
        "https://example.com:443",
        "https://example.com:443",
        "https://example.net:443",
        "https://example.net:443",
    ]
    raw = rig.audit.read_text(encoding="utf-8")
    for needle in (c1, c2, c3, "SECRETREASON", "token=abc", "/path", "/login", r1["handoffId"]):
        assert needle not in raw
    assert all(set(e) == {"time", "session", "tool", "outcome", "origin"} for e in lines)


async def test_handoff_audit_failure_is_swallowed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**_kw: Any) -> None:
        raise OSError("disk")

    monkeypatch.setattr("roamr_mcp.browser.audit_log.write_audit", boom)
    _, handoff = await rig.start()
    assert handoff.status == "waiting"


async def test_handoff_audit_off_writes_nothing(rig: _Rig, tmp_path: Any) -> None:
    (tmp_path / "settings.json").write_text(json.dumps({"audit": False}))
    await rig.start()
    assert rig.audit_lines() == []


# M. expiry via timer, not polling


async def test_start_schedules_one_timer_task_that_expires(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def fake_sleep(delay: float, *a: Any, **k: Any) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("roamr_mcp.browser.asyncio.sleep", fake_sleep)
    _, handoff = await rig.start(timeoutMinutes=1)
    assert isinstance(handoff.task, asyncio.Task)
    await handoff.task
    waits = [d for d in delays if d > 1]  # other fake awaits sleep(0)
    assert len(waits) == 1
    assert 55 < waits[0] <= 60
    assert handoff.status == "expired"
    assert handoff.context.closed
    assert [e["outcome"] for e in rig.audit_lines()] == ["start", "expire"]


async def test_expire_waits_remaining_time_then_ends(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _, handoff = await rig.start()
    assert handoff.task is not None
    assert not handoff.task.done()
    handoff.task.cancel()
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float, *a: Any, **k: Any) -> None:
        waits.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("roamr_mcp.browser.asyncio.sleep", fake_sleep)
    handoff.expires_at = time.monotonic() + 7
    await rig.brave._expire_handoff(handoff)
    assert 6 < waits[0] <= 7
    assert handoff.status == "expired"
    past = rig.brave._handoffs[next(iter(rig.brave._handoffs))]
    assert past is handoff
    handoff.status = "waiting"
    handoff.expires_at = 0.0
    await rig.brave._expire_handoff(handoff)
    assert waits[-1] == 0.0


async def test_done_cancels_expiry_timer_and_late_expiry_is_noop(rig: _Rig) -> None:
    result, handoff = await rig.start()
    task = handoff.task
    assert task is not None
    await rig.done(handoff, result["handoffId"])
    await _settle()
    assert task.cancelled()
    await rig.brave._end_handoff(handoff, "expired")
    assert handoff.status == "done"
    assert not handoff.context.closed


async def test_handoff_list_has_no_codes_and_only_waiting(rig: _Rig) -> None:
    result, handoff = await rig.start()
    listing = rig.brave.handoff_list()
    assert listing == [
        {"handoffId": result["handoffId"], "origin": "https://example.com:443", "expiresAt": handoff.expires_iso}
    ]
    assert handoff.code not in json.dumps(listing)
    assert await rig.brave.call("handoff_list", {}, session="s") == listing
    await rig.brave.call("handoff_done", {"handoffId": result["handoffId"], "code": handoff.code}, session="s")
    assert rig.brave.handoff_list() == []
