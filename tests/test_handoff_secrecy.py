"""Deterministic synthetic-code secrecy tests for brave_handoff.

Scope (record separately from live evidence): the completion code is forced to a known synthetic
value through the real generation seam (``secrets.choice`` as seen by ``roamr_mcp.browser``;
a monkeypatch in this test only). The real ``build_server`` tool, ``forward``, ``_json_result``,
the real ``Brave.handoff`` / ``handoff_done`` and the real audit writer run against the Playwright
fakes of test_browser. The literal synthetic code must not appear in any tool result, the audit file,
captured logs, stdout/stderr, or any file written under the test's temp dir. The only place it may
appear is the fake code window's HTML (positive control). No real code, browser or daemon is used;
nothing here is a live comparison.
"""

import itertools
import json
import logging
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp_types import CallToolResult, TextContent
from test_browser import _make_rig, _Rig, _settle

from roamr_mcp import bridge
from roamr_mcp import browser as browser_module
from roamr_mcp.browser import BrowserError
from roamr_mcp.server import _FALLBACK_SESSION, build_server

SYNTHETIC = ["ZQXWVKJH", "HJKVWXQZ", "MNPRSTUV"]
REASON = "SYNTHETIC-REASON-MARKER"


class _RealBraveSession:
    """Stands in for ``bridge.Session``: forwards requests to the real in-process ``Brave`` (fakes underneath)."""

    rig: _Rig

    @classmethod
    async def connect(cls, **_kw: Any) -> "_RealBraveSession":
        return cls()

    async def request(self, method: str, args: dict[str, Any] | None = None, *, session: str, **_kw: Any) -> Any:
        brave, sess = self.rig.brave, self.rig.sess
        if method == "handoff":
            return await brave.handoff(sess, session, args or {})
        if method == "tabs":
            return await brave.tabs(sess)
        if method == "save_screenshot":  # the real save sink runs (path checks, write_screenshot)
            return await brave.call(method, args or {}, session=session, screenshot_dirs=_kw.get("screenshot_dirs"))
        raise AssertionError(method)

    async def close(self) -> None:
        return None


def _force_code(monkeypatch: pytest.MonkeyPatch, codes: list[str]) -> None:
    """Replace the generation seam so the n-th hand-off gets codes[n] (module-local, restored by monkeypatch)."""
    chars = itertools.chain.from_iterable(codes)
    fake = SimpleNamespace(choice=lambda _alphabet: next(chars), compare_digest=secrets.compare_digest)
    monkeypatch.setattr(browser_module, "secrets", fake)


def _text(result: CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, TextContent))


def _all_files_text(root: Path) -> str:
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(root.rglob("*")) if p.is_file())


async def test_synthetic_code_absent_from_tool_results_audit_logs_and_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rig = await _make_rig(monkeypatch, tmp_path)
    shots = tmp_path / "shots"
    shots.mkdir()
    monkeypatch.setenv("BRAVE_MCP_SCREENSHOT_DIRS", str(shots))
    fake_png = b"\x89PNG\r\n\x1a\nFAKE-NORMAL-SCREENSHOT-BYTES"

    async def fake_shot(page: Any, **_kw: Any) -> tuple[bytes, int, int]:  # capture stubbed; save path is real
        assert page is rig.page  # only the agent's own tab can be captured
        return fake_png, 10, 10

    monkeypatch.setattr(rig.brave, "_save_shot", fake_shot)
    _force_code(monkeypatch, SYNTHETIC)
    _RealBraveSession.rig = rig
    monkeypatch.setattr(bridge, "Session", _RealBraveSession)
    rig.brave.contexts[_FALLBACK_SESSION] = rig.sess
    caplog.set_level(logging.DEBUG)
    server = build_server(headless=False)
    results: list[CallToolResult] = []

    async def tool(name: str, args: dict[str, Any]) -> CallToolResult:
        out = await server.call_tool(name, args)
        assert isinstance(out, CallToolResult)
        results.append(out)
        return out

    start = {"action": "start", "reason": REASON, "tabId": rig.tab_id, "timeoutMinutes": 1}
    first = json.loads(_text(await tool("brave_handoff", start)))
    hid1 = first["handoffId"]
    handoff1 = rig.brave._handoffs[hid1]
    # positive control: the seam took effect and the code is only in the code window
    assert handoff1.code == SYNTHETIC[0]
    assert handoff1.window is not None
    assert SYNTHETIC[0] in cast(Any, handoff1.window).html

    await tool("brave_handoff", {"action": "status", "handoffId": hid1})
    # pending hand-off: save a screenshot of the accessible agent tab through the real sink
    saved = json.loads(_text(await tool("brave_save_screenshot", {"tabId": rig.tab_id, "path": "pending.png"})))
    saved_file = shots / "pending.png"
    assert saved.get("saved", saved.get("untrusted", {}).get("saved")) == str(saved_file), saved
    assert saved_file.read_bytes() == fake_png
    # the isolated code window and hand-off page are not selectable by any tool
    isolated = [handoff1.window, handoff1.page]
    await tool("brave_tabs", {})
    assert not any(p in rig.brave._session_pages(rig.sess) for p in isolated)
    assert not any(p in rig.sess.pages.values() for p in isolated)
    assert [t["tabId"] for t in await rig.brave.tabs(rig.sess)] == [rig.tab_id]
    for bad_id in (hid1, "window", "tab-2", "tab-3", "tab-4", "t2", "t3"):
        refused = await tool("brave_save_screenshot", {"tabId": bad_id, "path": f"bad-{bad_id}.png"})
        assert refused.is_error
    assert sorted(f.name for f in shots.iterdir()) == ["pending.png"]
    errors: list[str] = []
    for _ in range(2):  # wrong codes: error text must not echo the right (or typed) code
        with pytest.raises(BrowserError) as info:
            await rig.brave.handoff_done({"handoffId": hid1, "code": "AAAAAAAA"})
        errors.append(str(info.value))
    await tool("brave_handoff", {"action": "cancel", "handoffId": hid1})
    await tool("brave_handoff", {"action": "status", "handoffId": hid1})

    second = json.loads(_text(await tool("brave_handoff", start)))
    hid2 = second["handoffId"]
    handoff2 = rig.brave._handoffs[hid2]
    assert handoff2.code == SYNTHETIC[1]
    assert handoff2.window is not None
    assert SYNTHETIC[1] in cast(Any, handoff2.window).html
    errors.append(str(await rig.brave.handoff_done({"handoffId": hid2, "code": SYNTHETIC[1]})))
    await tool("brave_handoff", {"action": "status", "handoffId": hid2})
    await tool("brave_tabs", {})

    third = json.loads(_text(await tool("brave_handoff", {**start, "tabId": None, "url": "https://example.org/a"})))
    handoff3 = rig.brave._handoffs[third["handoffId"]]
    assert handoff3.code == SYNTHETIC[2]
    handoff3.expires_at = 0.0
    await rig.brave._expire_handoff(handoff3)
    await tool("brave_handoff", {"action": "status", "handoffId": third["handoffId"]})
    await _settle()

    serialized = [r.model_dump_json() for r in results] + [_text(r) for r in results]
    audit = rig.audit.read_text(encoding="utf-8")
    assert '"tool": "handoff"' in audit  # real audit lines were written by both paths
    files = _all_files_text(tmp_path)
    captured = capsys.readouterr()
    sinks = {
        "tool results": "\n".join(serialized),
        "errors": "\n".join(errors),
        "audit file": audit,
        "files under tmp": files,
        "log records": caplog.text,
        "stdout/stderr": captured.out + captured.err,
    }
    for code in SYNTHETIC:
        for name, blob in sinks.items():
            assert code not in blob, f"synthetic code leaked into {name}"
    assert REASON not in audit  # the agent's reason is also never audited
    assert all(h.code == "" for h in rig.brave._handoffs.values())
    for h in rig.brave._handoffs.values():
        if h.task is not None:
            h.task.cancel()
    await _settle()
