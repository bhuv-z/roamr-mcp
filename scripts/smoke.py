"""End-to-end smoke test for the py-brave-mcp stdio server.

Drives the real server over stdio plus its shared headless daemon (a headed Brave
on a private Xvfb display) and the admin CLI in subprocesses, verifying the public
behaviour of the 19 ``brave_*`` tools against a live browser (Part A) and the
multi-client shared-daemon lifecycle (Parts B and C).

Requires ``uv`` and ``brave-browser`` on PATH and network access to
``search.brave.com``. Standalone: imports only the standard library and ``mcp``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.types import RequestParamsMeta

REPO = Path(__file__).resolve().parent.parent

# Brave Search's "Images" vertical tab is a stable labelled link on result pages.
CONTROL_FILTER_TERM = "Images"

READ_ATTEMPTS = 6
READ_RETRY_SECONDS = 2.0

# The exact public tool set (order irrelevant; compared as a set).
_EXPECTED_TOOLS = (
    "brave_status",
    "brave_tabs",
    "brave_read",
    "brave_click",
    "brave_hover",
    "brave_drag",
    "brave_key",
    "brave_console",
    "brave_network",
    "brave_eval",
    "brave_fill",
    "brave_upload",
    "brave_screenshot",
    "brave_navigate",
    "brave_open",
    "brave_close",
    "brave_history",
    "brave_trace",
    "brave_save_screenshot",
)

_PAGE = (
    b'<html><body><form><input type="file" name="f"></form>'
    b'<script id="embedded" type="application/json">{"marker":"SOURCE_OK"}</script>'
    b'<input type="hidden" name="h" value="HIDDEN_SECRET"></body></html>'
)

_ROUTES = {
    "/a": b"<html><body>PAGE A</body></html>",
    "/b": b"<html><body>PAGE B</body></html>",
    "/click": (
        b'<html><body><button id="target" style="position:absolute;left:300px;top:200px;'
        b'width:120px;height:44px" onclick="window.__clicked = true">Target</button></body></html>'
    ),
}


class _UploadPage(BaseHTTPRequestHandler):
    """Serves the upload-form page plus small fixtures for the smoke checks."""

    def do_GET(self) -> None:
        if self.path == "/set-cookie":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Set-Cookie", "smoke=present; Path=/")
            body = b"<html><body>cookie set</body></html>"
        elif self.path == "/echo-cookie":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            body = (self.headers.get("Cookie") or "nocookie").encode("utf-8", "replace")
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            body = _ROUTES.get(self.path, _PAGE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


class Checker:
    """Prints ``PASS``/``FAIL`` lines as checks run and remembers failures."""

    def __init__(self) -> None:
        self.failed: list[str] = []

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        if ok:
            print(f"PASS: {label}")
        else:
            self.failed.append(label)
            print(f"FAIL: {label}" + (f" ({detail})" if detail else ""))


def _text(result: types.CallToolResult) -> str:
    block = result.content[0]
    if not isinstance(block, types.TextContent):
        raise RuntimeError("expected a text content block")
    return block.text


def _json(result: types.CallToolResult) -> dict[str, Any]:
    data = json.loads(_text(result))
    if not isinstance(data, dict):
        raise RuntimeError("expected a JSON object result")
    return data


def _tab_id(result: types.CallToolResult) -> str:
    if result.is_error:
        return ""
    tab_id = _json(result).get("tabId")
    return tab_id if isinstance(tab_id, str) else ""


async def _read_text(session: ClientSession, tab_id: str, meta: RequestParamsMeta) -> str:
    """Read ``tab_id`` a few times until text appears; "" if the page never reads."""
    for _ in range(READ_ATTEMPTS):
        result = await session.call_tool("brave_read", {"tabId": tab_id}, meta=meta)
        if not result.is_error:
            text = _json(result).get("text")
            if isinstance(text, str) and text:
                return text
        await asyncio.sleep(READ_RETRY_SECONDS)
    return ""


def _meta(session_id: str) -> RequestParamsMeta:
    """Request meta carrying the session id under the ``ai.opencode`` key."""
    return cast(RequestParamsMeta, {"ai.opencode/sessionID": session_id})


def _build_env(tmp: Path) -> dict[str, str]:
    runtime = tmp / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    uploads = tmp / "uploads"
    uploads.mkdir()
    (uploads / "hello.txt").write_text("hello from the smoke test\n", encoding="utf-8")
    (tmp / "home").mkdir()
    (tmp / "screenshots").mkdir()
    settings = tmp / "settings.json"
    settings.write_text(json.dumps({"blocked": ["wikipedia.org"], "debug": False}), encoding="utf-8")
    return {
        **os.environ,
        "HOME": str(tmp / "home"),
        "BRAVE_MCP_HEADLESS": "1",
        "BRAVE_MCP_SCREENSHOT_DIRS": str(tmp / "screenshots"),
        "BRAVE_MCP_SCREENSHOT_LOG": "1",
        "BRAVE_MCP_ZOOM": "0.8",
        "BRAVE_MCP_SETTINGS": str(settings),
        "BRAVE_MCP_RUNTIME_DIR": str(runtime),
        "BRAVE_MCP_UPLOAD_DIR": str(uploads),
    }


def _start_http_server() -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), _UploadPage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/"


async def _run_cli(env: dict[str, str], *args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "--directory",
        str(REPO),
        "py-brave-mcp",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    return await proc.wait(), stdout.decode("utf-8", "replace")


def _is_our_daemon(pid: int) -> bool:
    """True if /proc/<pid>/cmdline identifies a py_brave_mcp bridge daemon."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    parts = [p for p in raw.split(b"\0") if p]
    return any(b"py_brave_mcp" in p for p in parts) and any(b"--bridge" in p for p in parts)


async def _terminate_daemon(pid: int) -> None:
    if not _is_our_daemon(pid):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(50):  # give graceful shutdown up to ~5s
        try:
            os.getpgid(pid)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    if not _is_our_daemon(pid):
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


async def _wait_daemon_gone(pid: int, seconds: float) -> bool:
    """True once the process group leader is gone (reaped) within ``seconds`` seconds."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.getpgid(pid)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.5)
    return False


# The daemon's process group does not include Brave/Chromium (Playwright launches
# it detached) or Xvfb (start_new_session=True), so _terminate_daemon's SIGKILL
# fallback can orphan them; the descendant snapshot below reclaims them.
def _ppid(pid: int) -> int | None:
    """Parent PID from ``/proc/<pid>/stat`` (None if the process is gone or unparseable)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    after = raw.decode("utf-8", "replace").rsplit(")", 1)
    if len(after) < 2:
        return None
    fields = after[1].split()
    if len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _descendant_pids(root_pid: int) -> set[int]:
    """Every process descended from ``root_pid`` (excluding ``root_pid`` itself)."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        parent = _ppid(pid)
        if parent is None:
            continue
        children.setdefault(parent, []).append(pid)
    found: set[int] = set()
    stack = [root_pid]
    while stack:
        parent = stack.pop()
        for child in children.get(parent, []):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def _pid_alive(pid: int) -> bool:
    """True if ``/proc/<pid>`` exists and the process is not a zombie or exited."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    after = raw.decode("utf-8", "replace").rsplit(")", 1)
    if len(after) < 2:
        return False
    state = after[1].split()
    return bool(state) and state[0] not in ("Z", "X")


async def _terminate_leftovers(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    await asyncio.sleep(3)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


async def _check_leftovers(desc: set[int], checker: Checker) -> None:
    remaining = sorted(pid for pid in desc if _pid_alive(pid))
    if remaining:
        checker.check("no leftover descendant processes", False, f"pids={remaining}")
        await _terminate_leftovers(remaining)
    else:
        checker.check("no leftover descendant processes", True)


async def _run_checks(env: dict[str, str], http_url: str, checker: Checker, tmp: Path) -> tuple[int | None, set[int]]:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "py-brave-mcp"],
        env=env,
    )
    daemon_pid: int | None = None
    desc: set[int] = set()

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        # (a) exactly 19 tools
        tools = await session.list_tools()
        names = [tool.name for tool in tools.tools]
        checker.check(
            "exactly 19 tools",
            len(names) == 19 and set(names) == set(_EXPECTED_TOOLS),
            f"got {sorted(names)}",
        )

        # (b) status launches == 0; record the daemon pid for cleanup
        status = await session.call_tool("brave_status", {})
        status_data = _json(status)
        checker.check(
            "status launches == 0",
            status_data.get("launches") == 0,
            f"launches={status_data.get('launches')}",
        )
        raw_pid = status_data.get("daemonPid")
        daemon_pid = raw_pid if isinstance(raw_pid, int) else None

        # (c) blocked open -> error
        blocked = await session.call_tool("brave_open", {"url": "https://wikipedia.org"})
        blocked_ok = blocked.is_error is True and "not available to agents" in _text(blocked)
        checker.check("blocked open -> error", blocked_ok)

        # (d) Brave Search open + read
        search_open = await session.call_tool("brave_open", {"url": "https://search.brave.com/search?q=python"})
        search_tab = _tab_id(search_open)

        status = await session.call_tool("brave_status", {})
        _ = _json(status).get("display")

        read_data: dict[str, Any] = {}
        for _ in range(READ_ATTEMPTS):
            read_res = await session.call_tool("brave_read", {"tabId": search_tab, "maxChars": 6000})
            if not read_res.is_error:
                read_data = _json(read_res)
                if read_data.get("charsTotal", 0) > 1000:
                    break
            await asyncio.sleep(READ_RETRY_SECONDS)

        chars_ok = read_data.get("charsTotal", 0) > 1000
        captcha_ok = "captcha" not in str(read_data.get("text", "")).lower()
        checker.check(
            "brave search open + read",
            chars_ok and captcha_ok,
            f"charsTotal={read_data.get('charsTotal')}",
        )

        filter_res = await session.call_tool("brave_read", {"tabId": search_tab, "controlFilter": CONTROL_FILTER_TERM})
        filter_ok = False
        if not filter_res.is_error:
            filter_ok = _json(filter_res).get("controlsTotal", 0) >= 1
        checker.check("brave search controlFilter", filter_ok, CONTROL_FILTER_TERM)

        click_ref = ""
        controls = read_data.get("controls")
        if isinstance(controls, list) and controls:
            first = controls[0]
            if isinstance(first, dict) and isinstance(first.get("ref"), str):
                click_ref = first["ref"]

        # (e) click a ref
        clicked = False
        if click_ref:
            click_res = await session.call_tool("brave_click", {"tabId": search_tab, "ref": click_ref})
            if not click_res.is_error:
                clicked = _json(click_res).get("clicked") is True
        checker.check("click a ref", clicked)

        # (f) screenshot width 640
        shot = await session.call_tool("brave_screenshot", {"tabId": search_tab, "width": 640})
        image_ok = False
        meta_ok = False
        if shot.content and isinstance(shot.content[0], types.ImageContent):
            image_ok = shot.content[0].mime_type == "image/jpeg"
        if len(shot.content) >= 2 and isinstance(shot.content[1], types.TextContent):
            meta = json.loads(shot.content[1].text)
            meta_ok = meta.get("imageWidth") == 640
        checker.check("screenshot width 640", image_ok and meta_ok)

        # (g) eval refused when debug off
        eval_off = await session.call_tool("brave_eval", {"tabId": search_tab, "expression": "1+1"})
        refused = eval_off.is_error is True and "switched off" in _text(eval_off)
        checker.check("eval refused when debug off", refused)

        # (h) debug on -> eval works -> debug off -> refused again
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on CLI exits 0", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
        eval_on = await session.call_tool("brave_eval", {"tabId": search_tab, "expression": "1+1"})
        eval_ok = False
        if not eval_on.is_error:
            eval_ok = _json(eval_on).get("result") == "2"
        checker.check("debug on -> eval works", eval_ok)

        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off CLI exits 0", rc == 0, f"rc={rc}")
        eval_off_again = await session.call_tool("brave_eval", {"tabId": search_tab, "expression": "1+1"})
        refused_again = eval_off_again.is_error is True and "switched off" in _text(eval_off_again)
        checker.check("debug off -> eval refused again", refused_again)

        # (i) upload local file
        local_open = await session.call_tool("brave_open", {"url": http_url})
        local_tab = _tab_id(local_open)
        file_ref = ""
        if local_tab:
            local_read = await session.call_tool("brave_read", {"tabId": local_tab})
            if not local_read.is_error:
                local_controls = _json(local_read).get("controls")
                if isinstance(local_controls, list):
                    for control in local_controls:
                        if (
                            isinstance(control, dict)
                            and control.get("type") == "file"
                            and isinstance(control.get("ref"), str)
                        ):
                            file_ref = control["ref"]
                            break

        uploaded = False
        if file_ref:
            upload_res = await session.call_tool(
                "brave_upload", {"tabId": local_tab, "ref": file_ref, "files": ["hello.txt"]}
            )
            if not upload_res.is_error:
                uploaded = _json(upload_res).get("uploaded") == 1
        checker.check("upload local file", uploaded)

        # (j) upload path traversal refused
        traversal_ok = False
        if file_ref:
            traversal = await session.call_tool(
                "brave_upload",
                {"tabId": local_tab, "ref": file_ref, "files": ["../settings.json"]},
            )
            traversal_ok = traversal.is_error is True and "File not available for upload." in _text(traversal)
        checker.check("upload path traversal refused", traversal_ok)

        # (k) close own tab
        closed = False
        if local_tab:
            close_res = await session.call_tool("brave_close", {"tabId": local_tab})
            if not close_res.is_error:
                closed = _json(close_res).get("closed") is True
        checker.check("close own tab", closed)

        # (k2) brave_read source:true returns live DOM, strips hidden value
        src_open = await session.call_tool("brave_open", {"url": http_url})
        src_tab = _tab_id(src_open)
        src_ok = False
        if src_tab:
            plain = await session.call_tool("brave_read", {"tabId": src_tab})
            source = await session.call_tool("brave_read", {"tabId": src_tab, "source": True})
            if not plain.is_error and not source.is_error:
                text = _json(plain).get("text")
                html = _json(source).get("html")
                src_ok = (
                    isinstance(text, str)
                    and "SOURCE_OK" not in text
                    and isinstance(html, str)
                    and "SOURCE_OK" in html
                    and "HIDDEN_SECRET" not in html
                )
        checker.check("brave_read source:true returns live DOM, strips hidden value", src_ok)

        # (l) trace accepts visited / rejects unvisited
        trace_open = await session.call_tool("brave_open", {"url": http_url + "a"})
        trace_tab = _tab_id(trace_open)
        trace_res = await session.call_tool(
            "brave_trace",
            {
                "entries": [
                    {"url": http_url + "a", "summary": "visited"},
                    {"url": http_url + "never-opened", "summary": "nope"},
                ]
            },
        )
        trace_data = _json(trace_res)
        accepted = trace_data.get("accepted")
        rejected = trace_data.get("rejected")
        trace_ok = (
            isinstance(accepted, list)
            and len(accepted) == 1
            and isinstance(accepted[0], dict)
            and accepted[0].get("url") == http_url + "a"
            and isinstance(rejected, list)
            and len(rejected) == 1
            and rejected[0] == http_url + "never-opened"
        )
        checker.check("trace accepts visited / rejects unvisited", trace_ok)

        # (m) history back works
        hist_open = await session.call_tool("brave_open", {"url": http_url + "a"})
        hist_tab = _tab_id(hist_open)
        await session.call_tool("brave_navigate", {"tabId": hist_tab, "url": http_url + "b"})
        hist_res = await session.call_tool("brave_history", {"tabId": hist_tab, "action": "back"})
        hist_ok = not hist_res.is_error and str(_json(hist_res).get("url", "")).endswith("/a")
        checker.check("history back works", hist_ok)

        # (n) screenshot-on-action returns a 1280-wide image
        shot_action = await session.call_tool(
            "brave_navigate", {"tabId": trace_tab, "url": http_url + "b", "screenshot": True}
        )
        action_image_ok = bool(shot_action.content) and isinstance(shot_action.content[0], types.ImageContent)
        action_meta_ok = False
        if len(shot_action.content) >= 2 and isinstance(shot_action.content[1], types.TextContent):
            action_meta = json.loads(shot_action.content[1].text)
            action_meta_ok = action_meta.get("imageWidth") == 1280
        checker.check("screenshot-on-action returns 1280-wide image", action_image_ok and action_meta_ok)

        # (o) coordinate click round-trip at zoom 0.8
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on (coordinate click)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
        click_open = await session.call_tool("brave_open", {"url": http_url + "click"})
        click_tab = _tab_id(click_open)
        roundtrip_ok = False
        if click_tab:
            eval_center = await session.call_tool(
                "brave_eval",
                {
                    "tabId": click_tab,
                    "expression": (
                        "(() => { const r = document.getElementById('target').getBoundingClientRect();"
                        " return {cx: r.left + r.width/2, cy: r.top + r.height/2}; })()"
                    ),
                },
            )
            if not eval_center.is_error:
                center = json.loads(_json(eval_center).get("result", "{}"))
                if isinstance(center, dict):
                    cx = center.get("cx")
                    cy = center.get("cy")
                    if isinstance(cx, (int, float)) and isinstance(cy, (int, float)):
                        await session.call_tool(
                            "brave_click", {"tabId": click_tab, "x": round(cx * 0.8), "y": round(cy * 0.8)}
                        )
                        verify = await session.call_tool(
                            "brave_eval", {"tabId": click_tab, "expression": "window.__clicked === true"}
                        )
                        roundtrip_ok = not verify.is_error and _json(verify).get("result") == "true"
        checker.check("coordinate click round-trip at zoom 0.8", roundtrip_ok)
        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (coordinate click)", rc == 0, f"rc={rc}")

        # (p) brave_save_screenshot writes into the screenshot dir and refuses ../
        save_res = await session.call_tool("brave_save_screenshot", {"tabId": click_tab, "path": "sub/foo.png"})
        save_ok = False
        if not save_res.is_error:
            saved = _json(save_res).get("saved")
            if isinstance(saved, str) and saved:
                save_ok = (tmp / "screenshots" / "sub" / "foo.png").is_file()
        checker.check("brave_save_screenshot writes into screenshot dir", save_ok)

        save_refuse = await session.call_tool("brave_save_screenshot", {"tabId": click_tab, "path": "../outside.png"})
        refuse_ok = save_refuse.is_error is True and "Screenshot not saved" in _text(save_refuse)
        checker.check("brave_save_screenshot refuses ../", refuse_ok)

        # (q) audit trail writes when enabled
        audit_root = tmp / "home" / ".local" / "share" / "py-brave-mcp" / "screenshots" / "_audit"
        pngs = list(audit_root.rglob("*.png")) if audit_root.is_dir() else []
        indexes = list(audit_root.rglob("index.txt")) if audit_root.is_dir() else []
        checker.check(
            "audit trail writes when enabled",
            bool(pngs) and bool(indexes),
            f"pngs={len(pngs)} indexes={len(indexes)}",
        )

    if daemon_pid is not None:
        desc = _descendant_pids(daemon_pid)
    return daemon_pid, desc


async def _run_part_b(env: dict[str, str], http_url: str, checker: Checker) -> None:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "py-brave-mcp"],
        env=env,
    )
    daemon_a: int | None = None
    daemon_b: int | None = None
    desc_a: set[int] = set()
    desc_b: set[int] = set()
    try:
        # (a) client 1 gets a fresh daemon with zero launches.
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            status = _json(await session.call_tool("brave_status", {}))
            checker.check(
                "client 1 fresh daemon (launches == 0)",
                status.get("launches") == 0,
                f"launches={status.get('launches')}",
            )
            daemon_a = int(status["daemonPid"])

            # (b) client 1 open launches the browser.
            await session.call_tool("brave_open", {"url": http_url})
            status = _json(await session.call_tool("brave_status", {}))
            checker.check(
                "client 1 open launches browser (launches == 1)",
                status.get("launches") == 1,
                f"launches={status.get('launches')}",
            )

            # (c) client 2 joins while client 1 is still connected.
            async with stdio_client(params) as (read2, write2), ClientSession(read2, write2) as session2:
                await session2.initialize()
                status2 = _json(await session2.call_tool("brave_status", {}))
                checker.check(
                    "client 2 joins the same daemon",
                    status2.get("daemonPid") == daemon_a,
                    f"daemonPid={status2.get('daemonPid')} expected {daemon_a}",
                )
                checker.check(
                    "client 2 sees the existing launch",
                    status2.get("launches") == 1,
                    f"launches={status2.get('launches')}",
                )

            # Snapshot the daemon's descendants while it is still running.
            desc_a = _descendant_pids(daemon_a)

        # (d) both clients closed -> the daemon reaches 0 sessions and self-exits.
        if daemon_a is None:
            raise RuntimeError("client 1 did not report a daemon pid")
        gone = await _wait_daemon_gone(daemon_a, 45.0)
        checker.check("daemon self-exits within 45s", gone)
        if gone:
            daemon_a = None
        await _check_leftovers(desc_a, checker)

        # (f) restart gets a new daemon.
        async with stdio_client(params) as (read3, write3), ClientSession(read3, write3) as session3:
            await session3.initialize()
            status3 = _json(await session3.call_tool("brave_status", {}))
            daemon_b = int(status3["daemonPid"])
            checker.check(
                "restart gets a new daemon",
                daemon_b != daemon_a,
                f"daemon_a={daemon_a} daemon_b={daemon_b}",
            )
            desc_b = _descendant_pids(daemon_b)

        # (g) --stop stops the daemon.
        rc, out = await _run_cli(env, "--stop")
        checker.check("--stop CLI exits 0", rc == 0 and "stopped" in out, f"rc={rc}")
        if daemon_b is None:
            raise RuntimeError("restart did not report a daemon pid")
        gone = await _wait_daemon_gone(daemon_b, 10.0)
        checker.check("--stop stops the daemon", gone)
        if gone:
            daemon_b = None
        await _check_leftovers(desc_b, checker)
    finally:
        if daemon_a is not None:
            await _terminate_daemon(daemon_a)
        if daemon_b is not None:
            await _terminate_daemon(daemon_b)


async def _run_part_c(env: dict[str, str], http_url: str, checker: Checker) -> None:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "py-brave-mcp"],
        env=env,
    )
    meta_a = _meta("session-A")
    meta_b = _meta("session-B")
    daemon_c: int | None = None
    desc_c: set[int] = set()
    try:
        # (a) session A sets a cookie; session B stays isolated from A's context.
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session_a:
            await session_a.initialize()
            await session_a.call_tool("brave_open", {"url": http_url + "set-cookie"}, meta=meta_a)
            echo_a = await session_a.call_tool("brave_open", {"url": http_url + "echo-cookie"}, meta=meta_a)
            text_a = await _read_text(session_a, _tab_id(echo_a), meta_a)
            checker.check("session A sees its own cookie", "present" in text_a, f"text={text_a!r}")

            async with stdio_client(params) as (read2, write2), ClientSession(read2, write2) as session_b:
                await session_b.initialize()
                tabs_b = json.loads(_text(await session_b.call_tool("brave_tabs", {}, meta=meta_b)))
                checker.check("session B cannot see A's tabs", tabs_b == [])
                echo_b = await session_b.call_tool("brave_open", {"url": http_url + "echo-cookie"}, meta=meta_b)
                text_b = await _read_text(session_b, _tab_id(echo_b), meta_b)
                checker.check(
                    "session B is isolated (no cookie)",
                    text_b != "" and "present" not in text_b,
                    f"text={text_b!r}",
                )

        # (b) ephemeral: stop the daemon, reconnect, the cookie and tabs are gone.
        rc, out = await _run_cli(env, "--stop")
        checker.check("--stop for ephemeral restart", rc == 0 and "stopped" in out, f"rc={rc}")
        async with stdio_client(params) as (read3, write3), ClientSession(read3, write3) as session_c:
            await session_c.initialize()
            tabs_c = json.loads(_text(await session_c.call_tool("brave_tabs", {}, meta=meta_a)))
            checker.check("ephemeral: no tabs after restart", tabs_c == [])
            echo_c = await session_c.call_tool("brave_open", {"url": http_url + "echo-cookie"}, meta=meta_a)
            text_c = await _read_text(session_c, _tab_id(echo_c), meta_a)
            checker.check(
                "ephemeral: cookie not persisted",
                text_c != "" and "present" not in text_c,
                f"text={text_c!r}",
            )
            raw_pid_c = _json(await session_c.call_tool("brave_status", {})).get("daemonPid")
            if isinstance(raw_pid_c, int):
                daemon_c = raw_pid_c
                desc_c = _descendant_pids(daemon_c)

        if daemon_c is not None:
            await _terminate_daemon(daemon_c)
            daemon_c = None
        await _check_leftovers(desc_c, checker)
    finally:
        if daemon_c is not None:
            await _terminate_daemon(daemon_c)


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="py-brave-mcp-smoke-"))
    checker = Checker()
    server: HTTPServer | None = None
    daemon_pid: int | None = None
    try:
        env = _build_env(tmp)
        server, http_url = _start_http_server()

        daemon_pid, desc = await _run_checks(env, http_url, checker, tmp)
        if daemon_pid is not None:
            await _terminate_daemon(daemon_pid)
            daemon_pid = None
        await _check_leftovers(desc, checker)

        await _run_part_b(env, http_url, checker)
        await _run_part_c(env, http_url, checker)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if daemon_pid is not None:
            await _terminate_daemon(daemon_pid)
        shutil.rmtree(tmp, ignore_errors=True)

    if checker.failed:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    asyncio.run(main())
