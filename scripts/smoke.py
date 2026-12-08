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
import ctypes
import ctypes.util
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
from urllib.parse import quote

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.types import RequestParamsMeta

from py_brave_mcp.local_view import virtual_url
from py_brave_mcp.search_engines import SEARCH_NOTE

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


def _shot_meta(result: types.CallToolResult) -> dict[str, Any] | None:
    """The JSON meta block (scale, viewport, imageWidth, imageHeight) of a screenshot result."""
    if len(result.content) >= 2 and isinstance(result.content[1], types.TextContent):
        data = json.loads(result.content[1].text)
        if isinstance(data, dict) and {"scale", "viewport", "imageWidth", "imageHeight"} <= data.keys():
            return cast(dict[str, Any], data)
    return None


def _is_default_headless_shot(meta: dict[str, Any]) -> bool:
    """True for the default headless window: 1600x900 CSS, scale 0.8, a 1280x720 image."""
    return bool(
        meta["imageWidth"] == 1280
        and meta["imageHeight"] == 720
        and abs(meta["scale"] - 0.8) < 0.01
        and meta["viewport"] == {"width": 1600, "height": 900}
    )


async def _eval_json(session: ClientSession, tab_id: str, expression: str) -> Any:
    """Evaluate ``expression`` (debug must be on); the decoded JSON result, or None on error."""
    res = await session.call_tool("brave_eval", {"tabId": tab_id, "expression": expression})
    if res.is_error:
        return None
    return json.loads(_json(res).get("result", "null"))


_TARGET_CENTER_JS = (
    "(() => { const r = document.getElementById('target').getBoundingClientRect();"
    " return {cx: r.left + r.width/2, cy: r.top + r.height/2}; })()"
)


async def _click_roundtrip(session: ClientSession, tab_id: str) -> bool:
    """Click the /click page's button at a screenshot coordinate; True if it got the click.

    Debug must be on. ``scale`` comes from the screenshot meta, never a constant.
    """
    await _eval_json(session, tab_id, "(window.__clicked = false, 1)")
    shot = await session.call_tool("brave_screenshot", {"tabId": tab_id})
    meta = _shot_meta(shot)
    center = await _eval_json(session, tab_id, _TARGET_CENTER_JS)
    if meta is None or not isinstance(center, dict):
        return False
    scale = meta["scale"]
    clicked = await session.call_tool(
        "brave_click",
        {"tabId": tab_id, "x": round(center["cx"] * scale), "y": round(center["cy"] * scale)},
    )
    return not clicked.is_error and await _eval_json(session, tab_id, "window.__clicked === true") is True


def _xserver_env(daemon_pid: int) -> tuple[str, str] | None:
    """(DISPLAY, XAUTHORITY) of the daemon's private Xvfb, read from a descendant's environment."""
    for pid in _descendant_pids(daemon_pid):
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
        if b"DISPLAY" in env and b"XAUTHORITY" in env:
            return env[b"DISPLAY"].decode(), env[b"XAUTHORITY"].decode()
    return None


def _resize_x_windows(display: str, xauthority: str, width: int, height: int) -> bool:
    """Resize every top-level window on the private Xvfb to ``width`` x ``height`` (libX11).

    The only top-level window there is Brave's, and Brave re-lays out the page when
    it is resized, which changes the page's CSS viewport exactly as a user resizing
    or maximising the window would. No window manager runs on that display.
    """
    lib = ctypes.util.find_library("X11")
    if lib is None:
        return False
    xlib = ctypes.CDLL(lib)
    xlib.XOpenDisplay.restype = ctypes.c_void_p
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XDefaultRootWindow.restype = ctypes.c_ulong
    xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    xlib.XQueryTree.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
        ctypes.POINTER(ctypes.c_uint),
    ]
    xlib.XResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint, ctypes.c_uint]
    xlib.XFlush.argtypes = [ctypes.c_void_p]
    xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    previous = os.environ.get("XAUTHORITY")
    os.environ["XAUTHORITY"] = xauthority
    try:
        dpy = xlib.XOpenDisplay(display.encode())
        if not dpy:
            return False
        root_out, parent_out = ctypes.c_ulong(), ctypes.c_ulong()
        kids = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        xlib.XQueryTree(
            dpy,
            xlib.XDefaultRootWindow(dpy),
            ctypes.byref(root_out),
            ctypes.byref(parent_out),
            ctypes.byref(kids),
            ctypes.byref(count),
        )
        for i in range(count.value):
            xlib.XResizeWindow(dpy, kids[i], width, height)
        xlib.XFlush(dpy)
        xlib.XCloseDisplay(dpy)
        return count.value > 0
    finally:
        if previous is None:
            os.environ.pop("XAUTHORITY", None)
        else:
            os.environ["XAUTHORITY"] = previous


async def _resize_and_shoot(
    session: ClientSession, tab_id: str, xenv: tuple[str, str], width: int, height: int, old_width: int
) -> dict[str, Any] | None:
    """Resize the window to ``width`` x ``height``, wait for the page to follow, return a fresh screenshot meta."""
    if not _resize_x_windows(xenv[0], xenv[1], width, height):
        return None
    for _ in range(10):
        await asyncio.sleep(0.5)
        inner = await _eval_json(session, tab_id, "document.documentElement.clientWidth")
        if isinstance(inner, int) and inner != old_width:
            break
    return _shot_meta(await session.call_tool("brave_screenshot", {"tabId": tab_id}))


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
    view = tmp / "view"
    view.mkdir()
    settings = tmp / "settings.json"
    settings.write_text(json.dumps({"blocked": ["wikipedia.org"], "debug": False}), encoding="utf-8")
    return {
        **os.environ,
        "HOME": str(tmp / "home"),
        "BRAVE_MCP_HEADLESS": "1",
        "BRAVE_MCP_SCREENSHOT_DIRS": str(tmp / "screenshots"),
        "BRAVE_MCP_SCREENSHOT_LOG": "1",
        "BRAVE_MCP_SETTINGS": str(settings),
        "BRAVE_MCP_RUNTIME_DIR": str(runtime),
        "BRAVE_MCP_UPLOAD_DIR": str(uploads),
        "BRAVE_MCP_VIEW_DIRS": str(view),
    }


def _has_root(roots: object, view: Path) -> bool:
    """True if ``view`` (compared by real path) is among the reported view roots."""
    if not isinstance(roots, list):
        return False
    return view.resolve() in [Path(str(r)).resolve() for r in roots]


def _write_view_fixtures(view: Path) -> None:
    """Write the local-view fixtures: a two-page site plus refusal cases."""
    (view / "page1.html").write_text(
        '<html><body>PAGE ONE <a href="page2.html">next</a></body></html>', encoding="utf-8"
    )
    (view / "page2.html").write_text(
        '<html><head><link rel="stylesheet" href="style.css"></head><body>PAGE TWO'
        '<div id="out"></div><script src="script.js"></script></body></html>',
        encoding="utf-8",
    )
    (view / "style.css").write_text("body { background-color: rgb(1, 2, 3); }", encoding="utf-8")
    (view / "script.js").write_text(
        'document.getElementById("out").textContent = "SCRIPT_OK"; window.__js = "ok";',
        encoding="utf-8",
    )
    (view / "secret.env").write_text("SECRET=1", encoding="utf-8")
    (view / "data.json").write_text("{}", encoding="utf-8")
    (view / ".hidden").mkdir(parents=True)
    (view / ".hidden" / "x.html").write_text("<html><body>HIDDEN</body></html>", encoding="utf-8")
    outside = view.parent / "escape.html"
    outside.write_text("<html><body>ESCAPE</body></html>", encoding="utf-8")
    (view / "link.html").symlink_to(outside)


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

        note_ok = read_data.get("note") == SEARCH_NOTE
        botcheck_ok = read_data.get("botCheck") is not True
        checker.check(
            "brave search read has note and no botCheck",
            note_ok and botcheck_ok,
            f"note={read_data.get('note')!r} botCheck={read_data.get('botCheck')!r}",
        )

        throttle_start = time.monotonic()
        throttle_tabs: list[str] = []
        for i in range(3):
            opened = await session.call_tool("brave_open", {"url": f"https://search.brave.com/search?q=throttle{i}"})
            throttle_tabs.append(_tab_id(opened))
        throttle_elapsed = time.monotonic() - throttle_start
        throttle_ok = all(tab for tab in throttle_tabs) and throttle_elapsed >= 3.0
        checker.check(
            "three rapid Brave opens throttled",
            throttle_ok,
            f"elapsed={throttle_elapsed:.1f}s tabs={throttle_tabs}",
        )
        for tab in throttle_tabs:
            if tab:
                await session.call_tool("brave_close", {"tabId": tab})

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
        meta_detail = ""
        meta = _shot_meta(shot)
        if meta is not None:
            meta_detail = str(meta)
            meta_ok = (
                meta.get("imageWidth") == 640
                and abs(meta["imageHeight"] - round(meta["viewport"]["height"] * meta["scale"])) <= 1
            )
        checker.check("screenshot width 640", image_ok and meta_ok, meta_detail)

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

        # (k3) local page viewing through the virtual origin
        view = tmp / "view"
        view_status = _json(await session.call_tool("brave_status", {}))
        roots = view_status.get("viewRoots")
        roots_ok = _has_root(roots, view)
        checker.check("brave_status reports the view root", roots_ok, f"viewRoots={roots}")

        page1_url = "file://" + quote(str(view / "page1.html"), safe="/")
        page2_url = "file://" + quote(str(view / "page2.html"), safe="/")
        view_open = await session.call_tool("brave_open", {"url": page1_url})
        view_tab = _tab_id(view_open)
        text1 = ""
        for _ in range(READ_ATTEMPTS):
            if not view_tab:
                break
            read1 = await session.call_tool("brave_read", {"tabId": view_tab})
            if not read1.is_error:
                value1 = _json(read1).get("text")
                text1 = value1 if isinstance(value1, str) else ""
                if "PAGE ONE" in text1:
                    break
            await asyncio.sleep(READ_RETRY_SECONDS)
        checker.check("file:// open shows page one", "PAGE ONE" in text1, f"text={text1!r}")

        view_nav = await session.call_tool("brave_navigate", {"tabId": view_tab, "url": page2_url})
        text2 = ""
        for _ in range(READ_ATTEMPTS):
            if view_nav.is_error:
                break
            read2 = await session.call_tool("brave_read", {"tabId": view_tab})
            if not read2.is_error:
                value = _json(read2).get("text")
                text2 = value if isinstance(value, str) else ""
                if "PAGE TWO" in text2 and "SCRIPT_OK" in text2:
                    break
            await asyncio.sleep(READ_RETRY_SECONDS)
        checker.check(
            "file:// navigate shows page two with script subresource",
            "PAGE TWO" in text2 and "SCRIPT_OK" in text2,
            f"text={text2!r}",
        )

        rc, _ = await _run_cli(env, "debug", "on")
        checker.check("debug on (local view)", rc == 0, f"rc={rc}")
        bg = await session.call_tool(
            "brave_eval", {"tabId": view_tab, "expression": "getComputedStyle(document.body).backgroundColor"}
        )
        checker.check(
            "style.css subresource loaded",
            not bg.is_error and json.loads(_json(bg).get("result", "null")) == "rgb(1, 2, 3)",
            _text(bg),
        )
        js = await session.call_tool("brave_eval", {"tabId": view_tab, "expression": "window.__js"})
        checker.check(
            "script.js subresource ran",
            not js.is_error and json.loads(_json(js).get("result", "null")) == "ok",
            _text(js),
        )

        refusal_urls = [
            "file://" + quote(str(view / rel), safe="/")
            for rel in ("secret.env", "data.json", ".hidden/x.html", "link.html")
        ] + ["file:///etc/passwd"]
        for refusal_url in refusal_urls:
            refused_res = await session.call_tool("brave_open", {"url": refusal_url})
            message = _text(refused_res)
            leaked = any(part in message for part in ("secret.env", "data.json", ".hidden", "link.html", "passwd"))
            checker.check(
                f"local view refused: {refusal_url.rsplit('/', 1)[-1]}",
                refused_res.is_error is True and message == "File not available for viewing." and not leaked,
                message,
            )

        probe_open = await session.call_tool("brave_open", {"url": http_url + "probe"})
        probe_ok = False
        probe_value: Any = ""
        if not probe_open.is_error:
            for _ in range(READ_ATTEMPTS):
                probe_res = await session.call_tool(
                    "brave_eval", {"tabId": _tab_id(probe_open), "expression": "window.__probe"}
                )
                probe_value = json.loads(_json(probe_res).get("result", "null")) if not probe_res.is_error else None
                if probe_value in ("error", "loaded"):
                    break
                await asyncio.sleep(READ_RETRY_SECONDS)
            probe_ok = probe_value == "error"
        checker.check("internet-origin page cannot load the virtual origin", probe_ok, f"probe={probe_value!r}")

        popup_url = virtual_url(str(view / "page1.html"))
        popup_detail = "no probe tab"
        popup_ok = False
        probe_tab = _tab_id(probe_open)
        if probe_tab:
            popup_expr = (
                f"(() => {{ window.__popup = window.open({json.dumps(popup_url)}); "
                "return window.__popup === null ? 'null' : 'nonnull'; })()"
            )
            opened = await session.call_tool("brave_eval", {"tabId": probe_tab, "expression": popup_expr})
            if opened.is_error or json.loads(_json(opened).get("result", "null")) != "nonnull":
                popup_detail = f"window.open failed: {_text(opened)}"
            else:
                leaked = False
                for _ in range(READ_ATTEMPTS):
                    tabs_res = await session.call_tool("brave_tabs", {})
                    tabs_list = json.loads(_text(tabs_res)) if not tabs_res.is_error else []
                    for tab in tabs_list if isinstance(tabs_list, list) else []:
                        if isinstance(tab, dict) and tab.get("url") == popup_url:
                            leaked = True
                            break
                    if leaked:
                        break
                    await asyncio.sleep(READ_RETRY_SECONDS)
                popup_ok = not leaked
                popup_detail = f"popup_url_visible={leaked}"
            await session.call_tool(
                "brave_eval",
                {
                    "tabId": probe_tab,
                    "expression": "(() => { if (window.__popup) { window.__popup.close(); } return 'closed'; })()",
                },
            )
        checker.check("window.open popup gets no local content", popup_ok, popup_detail)

        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (local view)", rc == 0, f"rc={rc}")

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
        action_meta = _shot_meta(shot_action)
        checker.check(
            "screenshot-on-action returns 1280-wide image",
            action_image_ok and action_meta is not None and _is_default_headless_shot(action_meta),
            str(action_meta),
        )

        # (o) screenshot-coordinate click round-trip (scale read from the screenshot meta)
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on (coordinate click)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
        click_open = await session.call_tool("brave_open", {"url": http_url + "click"})
        click_tab = _tab_id(click_open)
        roundtrip_ok = False
        if click_tab:
            roundtrip_ok = await _click_roundtrip(session, click_tab)
        checker.check("coordinate click round-trip at the screenshot's scale", roundtrip_ok)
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

        # --- Fluid viewport: screenshot sizing, coordinates and window resizes ---
        # The browser tools cannot resize the window (window.resizeTo is ignored in a tab and
        # window.open popups open at the default size), so the smoke resizes Brave's window on
        # the private Xvfb display directly through libX11, like a user maximising the window.
        # This section runs last in Part A: the window stays resized afterwards.
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on (viewport)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
        vp_tab = _tab_id(await session.call_tool("brave_open", {"url": http_url + "click"}))

        # (a) default headless screenshot is exactly 1280x720 at scale 0.8 of a 1600x900 viewport
        default_meta = _shot_meta(await session.call_tool("brave_screenshot", {"tabId": vp_tab}))
        checker.check(
            "headless default screenshot is 1280x720 (scale 0.8, viewport 1600x900)",
            default_meta is not None and _is_default_headless_shot(default_meta),
            str(default_meta),
        )

        # (e) saved file is native size (dpr 1) while the window is still the default size
        native_res = await session.call_tool("brave_save_screenshot", {"tabId": vp_tab, "path": "native.png"})
        native_data = _json(native_res) if not native_res.is_error else {}
        checker.check(
            "saved screenshot is native 1600x900",
            native_data.get("width") == 1600 and native_data.get("height") == 900,
            str(native_data) if native_data else _text(native_res),
        )

        # (c0) the round trip at the default size, scale from the meta
        checker.check("click at screenshot coordinate (default window)", await _click_roundtrip(session, vp_tab))

        xenv = _xserver_env(daemon_pid) if daemon_pid is not None else None
        checker.check("found the Xvfb display to resize", xenv is not None)
        if xenv is not None:
            old_width = default_meta["viewport"]["width"] if default_meta else 1600
            # (b) resized windows: the floor (0.75) binds when sqrt(921600/area) < 0.75,
            # the budget when above, and never an upscale at dpr 1. The assertions use the
            # viewport measured by the screenshot, not the resize target.
            for target_w, target_h in ((1900, 1050), (1700, 1000), (1200, 800)):
                meta_r = await _resize_and_shoot(session, vp_tab, xenv, target_w, target_h, old_width)
                label = f"resized window ~{target_w}x{target_h}"
                if meta_r is None:
                    checker.check(f"{label}: screenshot sized to budget/floor, aspect preserved", False, "no meta")
                    continue
                css_w, css_h = meta_r["viewport"]["width"], meta_r["viewport"]["height"]
                scale = meta_r["scale"]
                expected = min(1.0, max(0.75, (921600 / (css_w * css_h)) ** 0.5))
                floor_binds = (921600 / (css_w * css_h)) ** 0.5 < 0.75
                ok = (
                    (css_w, css_h) != (1600, 900)
                    and abs(scale - expected) < 0.01
                    and (not floor_binds or abs(scale - 0.75) < 0.01)
                    and meta_r["imageWidth"] == round(css_w * scale)
                    and meta_r["imageHeight"] == round(css_h * scale)
                    and abs(meta_r["imageWidth"] / css_w - meta_r["imageHeight"] / css_h) < 0.01
                )
                checker.check(f"{label}: screenshot sized to budget/floor, aspect preserved", ok, str(meta_r))
                old_width = css_w

                if (target_w, target_h) == (1900, 1050):
                    # (c) a click at a screenshot coordinate hits the target in the resized window
                    checker.check(
                        f"{label}: click at screenshot coordinate hits the target",
                        await _click_roundtrip(session, vp_tab),
                    )

            # (d) a click after the window changed since the last screenshot is refused
            before = _shot_meta(await session.call_tool("brave_screenshot", {"tabId": vp_tab}))
            if before is not None:
                _resize_x_windows(xenv[0], xenv[1], 1500, 900)
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    inner = await _eval_json(session, vp_tab, "document.documentElement.clientWidth")
                    if inner != before["viewport"]["width"]:
                        break
                stale = await session.call_tool(
                    "brave_click",
                    {"tabId": vp_tab, "x": round(300 * before["scale"]), "y": round(200 * before["scale"])},
                )
                checker.check(
                    "click after window resize -> error",
                    stale.is_error is True and _text(stale) == "The window was resized; take a new screenshot.",
                    _text(stale),
                )
                resync = await session.call_tool("brave_screenshot", {"tabId": vp_tab})
                checker.check("fresh screenshot after resize re-syncs", not resync.is_error)

        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (viewport)", rc == 0, f"rc={rc}")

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
        _write_view_fixtures(tmp / "view")
        _ROUTES["/probe"] = (
            '<html><body><img id="probe" src="'
            + virtual_url(str(tmp / "view" / "page1.html"))
            + '" onload="window.__probe=\'loaded\'" onerror="window.__probe=\'error\'"></body></html>'
        ).encode()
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
