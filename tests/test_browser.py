"""Tests for py_brave_mcp.browser.

Ports the applicable Node tests of brave-mcp/test/browser.test.mjs (element
references, settle, closing user tabs, debug tools) and adds contract tests for
status, URL rejection, key names, unknown methods, the missing-binary hint, the
profile path and the page scripts. No real browser is used; the Playwright layer
is replaced with small fakes.
"""

import shutil
from typing import Any

import pytest

from py_brave_mcp.browser import API_VERSION, Brave, BrowserError
from py_brave_mcp.page_scripts import COLLECT, CONTROLS


def _stub_page(result: Any) -> Any:
    async def page(_tab_id: str) -> Any:
        return result

    return page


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


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(path))


# --- element references: another tab / stale ---------------------------------


async def test_refs_cannot_be_used_on_another_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "page", _stub_page({}))
    entry: dict[str, Any] = {"tabId": "tab-a", "created": brave._now_ms()}
    brave.refs["ref-a"] = entry
    with pytest.raises(BrowserError, match="another tab"):
        await brave.element("tab-b", "ref-a")


async def test_stale_references_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    brave = Brave(headless=True)
    monkeypatch.setattr(brave, "page", _stub_page({}))
    entry: dict[str, Any] = {"tabId": "tab-a", "created": 0}
    brave.refs["ref-a"] = entry
    with pytest.raises(BrowserError, match="Stale reference"):
        await brave.element("tab-a", "ref-a")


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
    monkeypatch.setattr(brave, "page", _stub_page(fake))
    with pytest.raises(BrowserError, match="Only tabs opened with brave_open"):
        await brave.call("close", {"tabId": "tab-nutzer"})
    assert fake.closed is False


# --- debug tools refuse without touching a tab -------------------------------


async def test_debug_tools_refuse_when_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _settings(monkeypatch, tmp_path, '{"debug": false}')
    brave = Brave(headless=True)
    touched = False

    async def page(_tab_id: str) -> dict[str, Any]:
        nonlocal touched
        touched = True
        return {}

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
    assert result["launches"] == 0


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

    async def page(_tab_id: str) -> dict[str, Any]:
        nonlocal touched
        touched = True
        return {}

    monkeypatch.setattr(brave, "page", page)
    with pytest.raises(BrowserError, match='Unknown key "rm -rf"'):
        await brave.call("key", {"tabId": "tab-a", "keys": ["rm -rf"]})
    assert touched is False


# --- unknown method ----------------------------------------------------------


async def test_unknown_method_raises() -> None:
    brave = Brave(headless=True)
    with pytest.raises(BrowserError, match="Unknown browser function"):
        await brave.call("bogus", {})


# --- missing brave binary ----------------------------------------------------


async def test_missing_brave_binary_raises_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.delenv("BRAVE_BIN", raising=False)
    brave = Brave(headless=True)
    with pytest.raises(BrowserError, match="brave-browser not found"):
        await brave._launch()


# --- profile path ------------------------------------------------------------


def test_profile_directory_honours_data_dir_and_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("BRAVE_MCP_DATA_DIR", str(tmp_path / "data"))
    headless = Brave(headless=True)
    visible = Brave(headless=False)
    assert headless._profile_directory() == tmp_path / "data" / "headless" / "profile"
    assert visible._profile_directory() == tmp_path / "data" / "visible" / "profile"


# --- page scripts ------------------------------------------------------------


def test_collect_starts_with_paren_and_contains_controls() -> None:
    assert COLLECT.startswith("(")
    assert CONTROLS in COLLECT
