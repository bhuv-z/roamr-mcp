"""End-to-end smoke test for the py-brave-mcp stdio server.

Drives the real server over stdio plus its shared headless daemon (a headed Brave
on a private Xvfb display) and the admin CLI in subprocesses, verifying the public
behaviour of the 16 ``brave_*`` tools against a live browser (Part A) and the
multi-client shared-daemon lifecycle (Part B).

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
from typing import Any

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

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
)

_PAGE = b'<html><body><form><input type="file" name="f"></form></body></html>'


class _UploadPage(BaseHTTPRequestHandler):
    """Serves a page with a single visible file input for the upload checks."""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(_PAGE)))
        self.end_headers()
        self.wfile.write(_PAGE)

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


def _build_env(tmp: Path) -> dict[str, str]:
    runtime = tmp / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    uploads = tmp / "uploads"
    uploads.mkdir()
    (uploads / "hello.txt").write_text("hello from the smoke test\n", encoding="utf-8")
    settings = tmp / "settings.json"
    settings.write_text(json.dumps({"blocked": ["wikipedia.org"], "debug": False}), encoding="utf-8")
    return {
        **os.environ,
        "BRAVE_MCP_HEADLESS": "1",
        "BRAVE_MCP_DATA_DIR": str(tmp / "data"),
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


def _cmdline(pid: int) -> list[str]:
    """Read ``/proc/<pid>/cmdline`` as decoded argv strings (empty on error)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


# The daemon's process group does not include Brave/Chromium (Playwright launches
# it detached) or Xvfb (start_new_session=True), so _terminate_daemon's SIGKILL
# fallback can orphan them; the _leftover_pids scan below reclaims them.
def _leftover_pids(tmp: str, display: str | None) -> list[int]:
    """PIDs of processes attributable to this run: an Xvfb on the recorded
    display, or a Brave/Chromium whose cmdline contains the unique tmp dir
    (their --user-data-dir lives under it)."""
    pids: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        argv = _cmdline(pid)
        if not argv:
            continue
        is_xvfb = argv[0].endswith("Xvfb") and display is not None and len(argv) > 1 and argv[1] == display
        has_tmp = any(tmp in part for part in argv)
        if is_xvfb or has_tmp:
            pids.add(pid)
    return sorted(pids)


async def _terminate_leftovers(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    await asyncio.sleep(3)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


async def _check_leftovers(tmp: Path, display: str | None, checker: Checker) -> None:
    pids = _leftover_pids(str(tmp), display)
    if pids:
        checker.check("no leftover browser/Xvfb processes", False, f"pids={pids}")
        await _terminate_leftovers(pids)
    else:
        checker.check("no leftover browser/Xvfb processes", True)


async def _run_checks(env: dict[str, str], http_url: str, checker: Checker, tmp: Path) -> tuple[int | None, str | None]:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "py-brave-mcp"],
        env=env,
    )
    daemon_pid: int | None = None
    display: str | None = None

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        # (a) exactly 16 tools
        tools = await session.list_tools()
        names = [tool.name for tool in tools.tools]
        checker.check(
            "exactly 16 tools",
            len(names) == 16 and set(names) == set(_EXPECTED_TOOLS),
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
        raw_display = _json(status).get("display")
        if isinstance(raw_display, str):
            display = raw_display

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

    return daemon_pid, display


async def _run_part_b(env: dict[str, str], http_url: str, checker: Checker, tmp: Path) -> None:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "py-brave-mcp"],
        env=env,
    )
    daemon_a: int | None = None
    daemon_b: int | None = None
    display: str | None = None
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
            raw_display = status.get("display")
            if isinstance(raw_display, str):
                display = raw_display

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

        # (d) both clients closed -> the daemon reaches 0 sessions and self-exits.
        if daemon_a is None:
            raise RuntimeError("client 1 did not report a daemon pid")
        gone = await _wait_daemon_gone(daemon_a, 45.0)
        checker.check("daemon self-exits within 45s", gone)
        if gone:
            daemon_a = None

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

        # (g) --stop stops the daemon.
        rc, out = await _run_cli(env, "--stop")
        checker.check("--stop CLI exits 0", rc == 0 and "stopped" in out, f"rc={rc}")
        if daemon_b is None:
            raise RuntimeError("restart did not report a daemon pid")
        gone = await _wait_daemon_gone(daemon_b, 10.0)
        checker.check("--stop stops the daemon", gone)
        if gone:
            daemon_b = None
    finally:
        if daemon_a is not None:
            await _terminate_daemon(daemon_a)
        if daemon_b is not None:
            await _terminate_daemon(daemon_b)

    await _check_leftovers(tmp, display, checker)


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="py-brave-mcp-smoke-"))
    checker = Checker()
    server: HTTPServer | None = None
    daemon_pid: int | None = None
    try:
        env = _build_env(tmp)
        server, http_url = _start_http_server()

        daemon_pid, display = await _run_checks(env, http_url, checker, tmp)
        if daemon_pid is not None:
            await _terminate_daemon(daemon_pid)
            daemon_pid = None
        await _check_leftovers(tmp, display, checker)

        await _run_part_b(env, http_url, checker, tmp)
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
