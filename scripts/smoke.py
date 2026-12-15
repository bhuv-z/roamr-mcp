"""End-to-end smoke test for the roamr-mcp stdio server.

Drives the real server over stdio plus its shared headless daemon (a headed Brave
on a private Xvfb display) and the admin CLI in subprocesses, verifying the public
behaviour of the 24 ``brave_*`` tools against a live browser (Part A) and the
multi-client shared-daemon lifecycle (Parts B and C). Part A also covers the
brave_wait, brave_search and brave_read article-mode checks. Part D
(scripts/handoff_smoke.py) runs a real visible daemon on its own private Xvfb and
verifies the human hand-off (brave_handoff) end to end: context isolation, the
wrong-code and cancel paths through a smoke-owned PTY, and the code window on
the private display.

Requires ``uv`` and ``brave-browser`` on PATH and network access to
``search.brave.com`` and ``duckduckgo.com`` (the default brave_search engine).
Pass ``--offline`` to skip the internet checks (the Brave Search open/read,
the throttle check, controlFilter and brave_search) and use a locally served
page instead, so no network access is needed in offline mode.
Standalone: imports the standard library, ``mcp``, ``pypdf``, ``roamr_mcp`` and
the sibling ``handoff_smoke`` module.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import ctypes
import ctypes.util
import io
import json
import os
import shutil
import signal
import struct
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlsplit

import handoff_smoke
import pypdf
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.types import RequestParamsMeta

from roamr_mcp.local_view import virtual_url
from roamr_mcp.search_engines import SEARCH_NOTE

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
    "brave_search",
    "brave_wait",
    "brave_errors",
    "brave_device",
    "brave_handoff",
)

_PAGE = (
    b'<html><body><form><input type="file" name="f"></form>'
    b'<script id="embedded" type="application/json">{"marker":"SOURCE_OK"}</script>'
    b'<input type="hidden" name="h" value="HIDDEN_SECRET">'
    b'<input type="password" name="pw" value="SUPERSECRET"></body></html>'
)

# 1x1 GIF served for /track.gif (the network-redaction fixture's request).
_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")

_ROUTES = {
    "/a": b"<html><body>PAGE A</body></html>",
    "/b": b"<html><body>PAGE B</body></html>",
    # Control popup target on the (allowed) http origin: proves window.open + postMessage works here.
    "/popup-ok": (
        b"<html><body><script>window.opener && window.opener.postMessage('control', '*');</script></body></html>"
    ),
    "/click": (
        b'<html><body><button id="target" style="position:absolute;left:300px;top:200px;'
        b'width:120px;height:44px" onclick="window.__clicked = true">Target</button></body></html>'
    ),
    "/fill": b'<html><body><input id="name" type="text" aria-label="smokename"></body></html>',
    "/key": b'<html><body><input id="kb" type="text" aria-label="smokekey"></body></html>',
    "/hover": (
        b'<html><body><div id="hoverable" role="button" style="width:200px;height:60px" '
        b'onmouseover="window.__hovered = true">HOVERME</div></body></html>'
    ),
    # Playwright's mouse fires mousedown/mousemove/mouseup (not HTML5 dragstart/drop).
    "/drag": (
        b'<html><body style="user-select:none">'
        b'<div id="src" role="button" style="position:absolute;left:50px;top:100px;width:120px;height:60px" '
        b'onmousedown="window.__down = true">DRAGSRC</div>'
        b'<div id="dst" role="button" style="position:absolute;left:400px;top:100px;width:120px;height:60px" '
        b'onmouseup="window.__dropped = window.__down === true">DROPTGT</div></body></html>'
    ),
    "/console": b'<html><body>console<script>console.log("SMOKE_CONSOLE");</script></body></html>',
    "/net": b'<html><body>net<img src="/track.gif?token=SECRETVALUE"></body></html>',
    "/article": (
        b"<html><head><title>Smoke Article</title></head><body><article><h1>Smoke Article</h1>"
        b"<p>This is the smoke article body paragraph.</p><p>Second paragraph of the article.</p>"
        b"</article></body></html>"
    ),
    "/device": (
        b'<html><head><meta name="viewport" content="width=device-width, initial-scale=1">'
        b"</head><body>DEVICE A</body></html>"
    ),
    "/device2": (
        b'<html><head><meta name="viewport" content="width=device-width, initial-scale=1">'
        b"</head><body>DEVICE B</body></html>"
    ),
    "/tall": (
        b'<html><head><meta name="viewport" content="width=device-width"></head>'
        b'<body><div style="height:6000px"></div></body></html>'
    ),
    # Dialog fixtures: each page raises its dialog on load (auto-answered, reported under ``dialogs``).
    "/alert": b'<html><body><script>alert("SMOKE_ALERT")</script></body></html>',
    "/confirm": b'<html><body><script>window.__confirm = confirm("SMOKE_CONFIRM")</script></body></html>',
    "/before": b"<html><body onbeforeunload=\"return 'SMOKE_BEFOREUNLOAD'\">BEFORE</body></html>",
    "/after": b"<html><body>AFTER</body></html>",
}


def _build_pdf(text: str) -> bytes:
    """One-page PDF whose visible text contains ``text``; built with pypdf (a runtime dep)."""
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    content = pypdf.generic.DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    font = pypdf.generic.DictionaryObject()
    font[pypdf.generic.NameObject("/Type")] = pypdf.generic.NameObject("/Font")
    font[pypdf.generic.NameObject("/Subtype")] = pypdf.generic.NameObject("/Type1")
    font[pypdf.generic.NameObject("/BaseFont")] = pypdf.generic.NameObject("/Helvetica")
    resources = pypdf.generic.DictionaryObject()
    resources[pypdf.generic.NameObject("/Font")] = pypdf.generic.DictionaryObject(
        {pypdf.generic.NameObject("/F1"): writer._add_object(font)}
    )
    page[pypdf.generic.NameObject("/Contents")] = writer._add_object(content)
    page[pypdf.generic.NameObject("/Resources")] = resources
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_encrypted_pdf() -> bytes:
    """A one-page PDF encrypted with an empty user password (RC4, no crypto backend needed)."""
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class _UploadPage(BaseHTTPRequestHandler):
    """Serves the upload-form page plus small fixtures for the smoke checks."""

    pdf_bytes: bytes = b""
    encrypted_pdf_bytes: bytes = b""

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
        elif self.path.startswith("/track.gif"):
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            body = _GIF
        elif self.path == "/pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            body = self.pdf_bytes
        elif self.path == "/encrypted.pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            body = self.encrypted_pdf_bytes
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


def parse_result(text: str) -> Any:
    """Decode a tool text result, flattening the new ``untrusted`` envelope.

    Backward compatible: an old flat JSON object (or list) with no ``untrusted`` key is
    returned unchanged. With the envelope, trusted top-level keys win over untrusted keys;
    a ``tabs`` result (a list under ``untrusted.tabs``) is unwrapped back to the old list.
    """
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("untrusted"), dict):
        return data
    untrusted = data.pop("untrusted")
    if isinstance(untrusted.get("tabs"), list):
        return untrusted["tabs"]
    return {**untrusted, **data}


def _json(result: types.CallToolResult) -> dict[str, Any]:
    data = parse_result(_text(result))
    if not isinstance(data, dict):
        raise RuntimeError("expected a JSON object result")
    return data


def _tab_id(result: types.CallToolResult) -> str:
    if result.is_error:
        return ""
    tab_id = _json(result).get("tabId")
    return tab_id if isinstance(tab_id, str) else ""


# DuckDuckGo hosts that only wrap result addresses; a search result must not point at one.
_DDG_OWN_HOSTS = frozenset({"duckduckgo.com", "html.duckduckgo.com", "links.duckduckgo.com"})


def _url_hostname(url: Any) -> str:
    """The hostname of ``url`` when it is an absolute http(s) URL with a hostname, else ``""``."""
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return ""
    return parts.hostname or ""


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
        data = parse_result(result.content[1].text)
        if isinstance(data, dict) and {"scale", "viewport", "imageWidth", "imageHeight"} <= data.keys():
            return cast(dict[str, Any], data)
    return None


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_size(data: bytes) -> tuple[int, int]:
    """(width, height) read from a PNG's IHDR; raises ValueError if ``data`` is not a PNG."""
    if len(data) < 24 or data[:8] != _PNG_SIGNATURE:
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) read from a JPEG's first SOF marker; raises ValueError if none is found."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:  # standalone markers, no length
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if pos + 9 > len(data):
                break
            height, width = struct.unpack(">HH", data[pos + 5 : pos + 9])
            return width, height
        pos += 2 + length
    raise ValueError("no SOF marker")


def _shot_image_size(result: types.CallToolResult) -> tuple[int, int] | None:
    """Real (width, height) decoded from the returned screenshot image bytes; None if undecodable."""
    if not result.content or not isinstance(result.content[0], types.ImageContent):
        return None
    block = result.content[0]
    data = base64.b64decode(block.data)
    try:
        return _png_size(data) if block.mime_type == "image/png" else _jpeg_size(data)
    except ValueError:
        return None


def _shot_matches_meta(result: types.CallToolResult) -> bool:
    """True if the decoded image dimensions equal the meta's imageWidth/imageHeight."""
    meta = _shot_meta(result)
    size = _shot_image_size(result)
    return meta is not None and size is not None and size == (meta["imageWidth"], meta["imageHeight"])


def _file_png_size(path: Path) -> tuple[int, int] | None:
    """(width, height) of a PNG file; None if missing or not a PNG."""
    try:
        return _png_size(path.read_bytes())
    except (OSError, ValueError):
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


async def _open_ref(session: ClientSession, url: str, term: str) -> tuple[str, str]:
    """Open ``url``; (tab id, ref of the first control whose JSON contains ``term``), "" when missing."""
    tab_id = _tab_id(await session.call_tool("brave_open", {"url": url}))
    if not tab_id:
        return "", ""
    res = await session.call_tool("brave_read", {"tabId": tab_id})
    if not res.is_error:
        for control in _json(res).get("controls") or []:
            if isinstance(control, dict) and term in json.dumps(control):
                return tab_id, str(control.get("ref", ""))
    return tab_id, ""


async def _recorded(session: ClientSession, tab_id: str, tool: str, needle: str) -> list[Any]:
    """Entries ``brave_console``/``brave_network`` hold for the tab (debug must be on).

    Reloads once first so the page's own start is captured, then polls until ``needle`` shows up.
    """
    await session.call_tool("brave_history", {"tabId": tab_id, "action": "reload"})
    entries: list[Any] = []
    for _ in range(READ_ATTEMPTS):
        res = await session.call_tool(tool, {"tabId": tab_id, "limit": 300})
        if not res.is_error:
            got = _json(res).get("entries")
            entries = got if isinstance(got, list) else []
            if needle in json.dumps(entries):
                break
        await asyncio.sleep(READ_RETRY_SECONDS)
    return entries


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
) -> types.CallToolResult | None:
    """Resize the window to ``width`` x ``height``, wait for the page to follow, return a fresh screenshot."""
    if not _resize_x_windows(xenv[0], xenv[1], width, height):
        return None
    for _ in range(10):
        await asyncio.sleep(0.5)
        inner = await _eval_json(session, tab_id, "document.documentElement.clientWidth")
        if isinstance(inner, int) and inner != old_width:
            break
    return await session.call_tool("brave_screenshot", {"tabId": tab_id})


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
    settings.write_text(
        json.dumps({"blocked": ["wikipedia.org"], "debug": False, "protection": "standard"}),
        encoding="utf-8",
    )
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
    (view / "style.css").write_text("body { background-color: rgb(240, 240, 240); }", encoding="utf-8")
    (view / "script.js").write_text(
        'document.getElementById("out").textContent = "SCRIPT_OK"; window.__js = "ok";',
        encoding="utf-8",
    )
    # Popup fixture: if the virtual origin served it, it would tell its opener (see the popup check).
    (view / "popup.html").write_text(
        "<html><body><script>window.opener && window.opener.postMessage('local', '*');</script></body></html>",
        encoding="utf-8",
    )
    # Fetched by an internet-origin page: if the virtual origin served it, it would run and set __probe.
    (view / "probe.js").write_text('window.__probe = "ran";', encoding="utf-8")
    (view / "secret.env").write_text("SECRET=1", encoding="utf-8")
    (view / "data.json").write_text("{}", encoding="utf-8")
    (view / ".hidden").mkdir(parents=True)
    (view / ".hidden" / "x.html").write_text("<html><body>HIDDEN</body></html>", encoding="utf-8")
    outside = view.parent / "escape.html"
    outside.write_text("<html><body>ESCAPE</body></html>", encoding="utf-8")
    (view / "link.html").symlink_to(outside)
    (view / "dev.html").write_text(
        '<html><head><meta name="viewport" content="width=device-width"></head><body>DEV FILE</body></html>',
        encoding="utf-8",
    )
    (view / "err.html").write_text(
        '<html><body><script>throw new Error("SMOKE_JS_ERROR")</script><img src="missing.png"></body></html>',
        encoding="utf-8",
    )
    (view / "err_frame.html").write_text(
        '<html><body><script>console.error("SMOKE_IFRAME_ERROR")</script></body></html>',
        encoding="utf-8",
    )
    (view / "err_parent.html").write_text(
        '<html><body><iframe src="err_frame.html"></iframe></body></html>',
        encoding="utf-8",
    )
    (view / "err_clean.html").write_text("<html><body>CLEAN</body></html>", encoding="utf-8")
    # PDF read fixture: one page whose extracted text contains SMOKE_PDF_CONTENT.
    (view / "doc.pdf").write_bytes(_build_pdf("SMOKE_PDF_CONTENT"))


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
        "roamr-mcp",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    return await proc.wait(), stdout.decode("utf-8", "replace")


def _is_our_daemon(pid: int) -> bool:
    """True if /proc/<pid>/cmdline identifies a roamr_mcp bridge daemon."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    parts = [p for p in raw.split(b"\0") if p]
    return any(b"roamr_mcp" in p for p in parts) and any(b"--bridge" in p for p in parts)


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


async def _run_checks(
    env: dict[str, str], http_url: str, checker: Checker, tmp: Path, offline: bool = False
) -> tuple[int | None, set[int]]:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "roamr-mcp"],
        env=env,
    )
    daemon_pid: int | None = None
    desc: set[int] = set()

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        # (a) exactly 24 tools
        tools = await session.list_tools()
        names = [tool.name for tool in tools.tools]
        checker.check(
            "exactly 24 tools",
            len(names) == 24 and set(names) == set(_EXPECTED_TOOLS),
            f"got {sorted(names)}",
        )

        # (a2) the hand-off tool is visible-only: headless refuses it before any bridge call
        handoff_headless = await session.call_tool("brave_handoff", {"action": "status", "handoffId": "x"})
        checker.check(
            "brave_handoff refused in headless",
            handoff_headless.is_error is True and "Hand-off needs the visible browser" in _text(handoff_headless),
            _text(handoff_headless),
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
        read_data: dict[str, Any] = {}
        if offline:
            # Offline: serve a local page as search_tab so the checks that reuse it
            # (screenshot, eval) still run; skip only the internet-dependent checks.
            local_search_open = await session.call_tool("brave_open", {"url": http_url + "a"})
            search_tab = _tab_id(local_search_open)
            for label in (
                "brave search open + read",
                "brave search read has note and no botCheck",
                "three rapid Brave opens throttled",
                "brave search controlFilter",
            ):
                print(f"SKIP: {label} (offline)")
            print("SKIP: brave_errors refused on remote page (offline)")
        else:
            search_open = await session.call_tool("brave_open", {"url": "https://search.brave.com/search?q=python"})
            search_tab = _tab_id(search_open)

            status = await session.call_tool("brave_status", {})
            _ = _json(status).get("display")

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
                opened = await session.call_tool(
                    "brave_open", {"url": f"https://search.brave.com/search?q=throttle{i}"}
                )
                throttle_tabs.append(_tab_id(opened))
            throttle_elapsed = time.monotonic() - throttle_start
            throttle_ok = all(tab for tab in throttle_tabs) and throttle_elapsed >= 3.8
            checker.check(
                "three rapid Brave opens throttled",
                throttle_ok,
                f"elapsed={throttle_elapsed:.1f}s tabs={throttle_tabs}",
            )
            for tab in throttle_tabs:
                if tab:
                    await session.call_tool("brave_close", {"tabId": tab})

            filter_res = await session.call_tool(
                "brave_read", {"tabId": search_tab, "controlFilter": CONTROL_FILTER_TERM}
            )
            filter_ok = False
            filter_detail = CONTROL_FILTER_TERM
            if not filter_res.is_error:
                filter_data = _json(filter_res)
                filtered = filter_data.get("controls")
                filtered_total = filter_data.get("controlsTotal", 0)
                unfiltered_total = read_data.get("controlsTotal", 0)
                term = CONTROL_FILTER_TERM.lower()
                # Every returned control must match the term, and the filter must actually narrow the list.
                filter_ok = (
                    isinstance(filtered, list)
                    and len(filtered) >= 1
                    and all(
                        isinstance(c, dict) and term in f"{c.get('label', '')} {c.get('context') or ''}".lower()
                        for c in filtered
                    )
                    and 1 <= filtered_total < unfiltered_total
                )
                filter_detail = f"filtered={filtered_total} unfiltered={unfiltered_total}"
            checker.check("brave search controlFilter", filter_ok, filter_detail)

            remote_errors = await session.call_tool("brave_errors", {"tabId": search_tab})
            checker.check(
                "brave_errors refused on remote page",
                remote_errors.is_error is True and "local pages" in _text(remote_errors),
                _text(remote_errors),
            )

        # (e) click a ref: read the local /click page's button, click its ref, and check the page's
        # own onclick marker (needs debug on for brave_eval)
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on (click a ref)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
        ref_open = await session.call_tool("brave_open", {"url": http_url + "click"})
        ref_tab = _tab_id(ref_open)
        clicked = False
        click_detail = "no tab"
        if ref_tab:
            ref_read = await session.call_tool("brave_read", {"tabId": ref_tab})
            button_ref = ""
            if not ref_read.is_error:
                for control in _json(ref_read).get("controls") or []:
                    if isinstance(control, dict) and "Target" in str(control.get("label", "")):
                        button_ref = str(control.get("ref", ""))
                        break
            click_detail = "no button ref"
            if button_ref:
                before_click = await _eval_json(session, ref_tab, "window.__clicked === true")
                click_res = await session.call_tool("brave_click", {"tabId": ref_tab, "ref": button_ref})
                after_click = await _eval_json(session, ref_tab, "window.__clicked === true")
                clicked = not click_res.is_error and before_click is False and after_click is True
                click_detail = f"before={before_click} after={after_click}"
            await session.call_tool("brave_close", {"tabId": ref_tab})
        checker.check("click a ref", clicked, click_detail)
        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (click a ref)", rc == 0, f"rc={rc}")

        # (f) screenshot width 640: decoded JPEG header agrees with the meta and the 640 target
        shot = await session.call_tool("brave_screenshot", {"tabId": search_tab, "width": 640})
        image_ok = False
        meta_ok = False
        if shot.content and isinstance(shot.content[0], types.ImageContent):
            image_ok = shot.content[0].mime_type == "image/jpeg"
        meta_detail = ""
        meta = _shot_meta(shot)
        real_size = _shot_image_size(shot)
        if meta is not None:
            meta_detail = f"{meta} decoded={real_size}"
            meta_ok = (
                meta.get("imageWidth") == 640
                and abs(meta["imageHeight"] - round(meta["viewport"]["height"] * meta["scale"])) <= 1
                and real_size is not None
                and real_size[0] == 640
                and _shot_matches_meta(shot)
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

        # (h2) strict protection mode refuses debug tools even with debug on
        rc, _ = await _run_cli(env, "debug", "on")
        checker.check("debug on (strict check)", rc == 0, f"rc={rc}")
        rc, out = await _run_cli(env, "protection", "strict")
        checker.check("protection strict CLI exits 0", rc == 0 and "Protection: strict." in out, f"rc={rc}")
        strict_eval = await session.call_tool("brave_eval", {"tabId": search_tab, "expression": "1+1"})
        strict_refused = strict_eval.is_error is True and "protection standard" in _text(strict_eval)
        checker.check("strict mode refuses eval even with debug on", strict_refused)
        rc, out = await _run_cli(env, "protection", "standard")
        checker.check("protection standard restores", rc == 0 and "Protection: standard." in out, f"rc={rc}")
        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (after strict check)", rc == 0, f"rc={rc}")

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

        # Beyond the result's "uploaded": 1, the page's file input must really hold hello.txt
        # (read back through brave_eval, so debug is on only for this check).
        uploaded = False
        upload_detail = "no file input"
        if file_ref:
            upload_res = await session.call_tool(
                "brave_upload", {"tabId": local_tab, "ref": file_ref, "files": ["hello.txt"]}
            )
            if not upload_res.is_error:
                uploaded = _json(upload_res).get("uploaded") == 1
            rc, out = await _run_cli(env, "debug", "on")
            checker.check("debug on (upload)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")
            files_seen = await _eval_json(
                session,
                local_tab,
                "(() => { const f = document.querySelector('input[type=file]').files;"
                " return {count: f.length, name: f.length ? f[0].name : null}; })()",
            )
            uploaded = uploaded and files_seen == {"count": 1, "name": "hello.txt"}
            upload_detail = f"files={files_seen}"
            rc, _ = await _run_cli(env, "debug", "off")
            checker.check("debug off (upload)", rc == 0, f"rc={rc}")
        checker.check("upload local file", uploaded, upload_detail)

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
        close_detail = "no tab"
        if local_tab:
            close_res = await session.call_tool("brave_close", {"tabId": local_tab})
            if not close_res.is_error:
                closed = _json(close_res).get("closed") is True
            tabs_after = await session.call_tool("brave_tabs", {})
            listed_after = parse_result(_text(tabs_after)) if not tabs_after.is_error else None
            gone = isinstance(listed_after, list) and all(
                not isinstance(t, dict) or t.get("tabId") != local_tab for t in listed_after
            )
            closed = closed and gone
            close_detail = f"tab {local_tab} still listed" if not gone else ""
        checker.check("close own tab", closed, close_detail)

        # (k2) brave_read source:true returns live DOM, strips hidden value
        src_open = await session.call_tool("brave_open", {"url": http_url})
        src_tab = _tab_id(src_open)
        src_ok = False
        src_html: Any = None
        if src_tab:
            plain = await session.call_tool("brave_read", {"tabId": src_tab})
            source = await session.call_tool("brave_read", {"tabId": src_tab, "source": True})
            if not plain.is_error and not source.is_error:
                text = _json(plain).get("text")
                html = _json(source).get("html")
                src_html = html
                src_ok = (
                    isinstance(text, str)
                    and "SOURCE_OK" not in text
                    and isinstance(html, str)
                    and "SOURCE_OK" in html
                    and "HIDDEN_SECRET" not in html
                )
        checker.check("brave_read source:true returns live DOM, strips hidden value", src_ok)
        checker.check(
            "brave_read source:true strips password value",
            isinstance(src_html, str) and "SOURCE_OK" in src_html and "SUPERSECRET" not in src_html,
        )

        # (k2b) fill / key / hover / drag / console / network against live pages (debug on for
        # brave_eval and the log tools; restored right after)
        rc, out = await _run_cli(env, "debug", "on")
        checker.check("debug on (input/pointer/log tools)", rc == 0 and "Debug tools ON" in out, f"rc={rc}")

        fill_tab, fill_ref = await _open_ref(session, http_url + "fill", "smokename")
        fill_seen: Any = None
        if fill_ref:
            fill_res = await session.call_tool("brave_fill", {"tabId": fill_tab, "ref": fill_ref, "text": "SMOKE_FILL"})
            fill_seen = await _eval_json(session, fill_tab, "document.querySelector('#name').value")
            fill_seen = fill_seen if not fill_res.is_error else f"error: {_text(fill_res)}"
        checker.check(
            "brave_fill sets the input value", fill_seen == "SMOKE_FILL", f"ref={fill_ref!r} seen={fill_seen!r}"
        )

        key_tab, key_ref = await _open_ref(session, http_url + "key", "smokekey")
        key_seen: Any = None
        if key_ref:
            key_res = await session.call_tool("brave_key", {"tabId": key_tab, "ref": key_ref, "text": "hello"})
            key_seen = await _eval_json(session, key_tab, "document.querySelector('#kb').value")
            key_seen = key_seen if not key_res.is_error else f"error: {_text(key_res)}"
        checker.check(
            "brave_key types into the focused input", key_seen == "hello", f"ref={key_ref!r} seen={key_seen!r}"
        )

        hover_tab, hover_ref = await _open_ref(session, http_url + "hover", "HOVERME")
        hover_before: Any = None
        hover_after: Any = None
        if hover_ref:
            hover_before = await _eval_json(session, hover_tab, "window.__hovered === true")
            hover_res = await session.call_tool("brave_hover", {"tabId": hover_tab, "ref": hover_ref})
            hover_after = await _eval_json(session, hover_tab, "window.__hovered === true")
            hover_after = hover_after if not hover_res.is_error else f"error: {_text(hover_res)}"
        checker.check(
            "brave_hover fires the element's mouseover",
            hover_before is False and hover_after is True,
            f"ref={hover_ref!r} before={hover_before!r} after={hover_after!r}",
        )

        drag_tab, drag_src = await _open_ref(session, http_url + "drag", "DRAGSRC")
        drag_res_text = ""
        drag_seen: Any = None
        drag_dst = ""
        if drag_src:
            drag_dst_res = await session.call_tool("brave_read", {"tabId": drag_tab})
            for control in _json(drag_dst_res).get("controls") or [] if not drag_dst_res.is_error else []:
                if isinstance(control, dict) and "DROPTGT" in json.dumps(control):
                    drag_dst = str(control.get("ref", ""))
                    break
        if drag_src and drag_dst:
            drag_res = await session.call_tool(
                "brave_drag", {"tabId": drag_tab, "fromRef": drag_src, "toRef": drag_dst}
            )
            drag_res_text = _text(drag_res) if drag_res.is_error else ""
            drag_seen = await _eval_json(session, drag_tab, "window.__dropped === true")
        checker.check(
            "brave_drag presses on the source and releases on the target",
            drag_seen is True,
            f"src={drag_src!r} dst={drag_dst!r} dropped={drag_seen!r} {drag_res_text}",
        )

        console_tab = _tab_id(await session.call_tool("brave_open", {"url": http_url + "console"}))
        console_entries = await _recorded(session, console_tab, "brave_console", "SMOKE_CONSOLE") if console_tab else []
        checker.check(
            "brave_console records the page's console.log",
            any(isinstance(e, dict) and "SMOKE_CONSOLE" in str(e.get("text")) for e in console_entries),
            f"entries={console_entries!r}"[:300],
        )

        net_tab = _tab_id(await session.call_tool("brave_open", {"url": http_url + "net"}))
        net_entries = await _recorded(session, net_tab, "brave_network", "track.gif") if net_tab else []
        net_dump = json.dumps(net_entries)
        checker.check(
            "brave_network redacts secret URL parameters",
            any(isinstance(e, dict) and "token=REDACTED" in str(e.get("url")) for e in net_entries)
            and "SECRETVALUE" not in net_dump,
            net_dump[:300],
        )

        for tab in (fill_tab, key_tab, hover_tab, drag_tab, console_tab, net_tab):
            if tab:
                await session.call_tool("brave_close", {"tabId": tab})
        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (input/pointer/log tools)", rc == 0, f"rc={rc}")

        # (k2c) brave_wait waits for text on a local page
        wait_open = await session.call_tool("brave_open", {"url": http_url + "a"})
        wait_tab = _tab_id(wait_open)
        wait_ok = False
        wait_detail = "no tab"
        if wait_tab:
            wait_res = await session.call_tool("brave_wait", {"tabId": wait_tab, "text": "PAGE A", "timeout": 10000})
            if not wait_res.is_error:
                data = _json(wait_res)
                wait_ok = data.get("met") is True and isinstance(data.get("waitedMs"), int)
                wait_detail = f"met={data.get('met')} waitedMs={data.get('waitedMs')}"
        checker.check("brave_wait text met", wait_ok, wait_detail)
        if wait_tab:
            await session.call_tool("brave_close", {"tabId": wait_tab})

        # (k2d) brave_read article mode extracts the local /article fixture
        art_open = await session.call_tool("brave_open", {"url": http_url + "article"})
        art_tab = _tab_id(art_open)
        art_ok = False
        art_detail = "no tab"
        if art_tab:
            art_res = await session.call_tool("brave_read", {"tabId": art_tab, "mode": "article"})
            if not art_res.is_error:
                art = _json(art_res)
                text = art.get("text") or ""
                art_ok = (
                    art.get("title") == "Smoke Article"
                    and "smoke article body paragraph" in text
                    and isinstance(art.get("articleHiddenRemoved"), int)
                )
                art_detail = f"title={art.get('title')!r} hidden={art.get('articleHiddenRemoved')}"
        checker.check("brave_read article mode", art_ok, art_detail)
        if art_tab:
            await session.call_tool("brave_close", {"tabId": art_tab})

        # (k2d2) PDF reads and page dialogs. These use only local file/http fixtures, so they
        # run in both online and offline mode.

        # PDF from the local file view: read until the text appears, then check the page fields.
        pdf_url = "file://" + quote(str(tmp / "view" / "doc.pdf"), safe="/")
        pdf_open = await session.call_tool("brave_open", {"url": pdf_url})
        pdf_tab = _tab_id(pdf_open)
        pdf_ok = False
        pdf_detail = "no tab"
        if pdf_tab:
            pdf_data: dict[str, Any] = {}
            for _ in range(READ_ATTEMPTS):
                pdf_res = await session.call_tool("brave_read", {"tabId": pdf_tab})
                if not pdf_res.is_error:
                    pdf_data = _json(pdf_res)
                    if "SMOKE_PDF_CONTENT" in str(pdf_data.get("text", "")):
                        break
                await asyncio.sleep(READ_RETRY_SECONDS)
            pdf_ok = (
                "SMOKE_PDF_CONTENT" in str(pdf_data.get("text", ""))
                and pdf_data.get("pdfPages") == 1
                and pdf_data.get("pdfPagesTruncated") is False
            )
            pdf_detail = f"pdfPages={pdf_data.get('pdfPages')} truncated={pdf_data.get('pdfPagesTruncated')}"
            await session.call_tool("brave_close", {"tabId": pdf_tab})
        checker.check("brave_read PDF from file view", pdf_ok, pdf_detail)

        # The same PDF from the allowlisted http origin.
        pdf_http_open = await session.call_tool("brave_open", {"url": http_url + "pdf"})
        pdf_http_tab = _tab_id(pdf_http_open)
        pdf_http_ok = False
        pdf_http_detail = "no tab"
        if pdf_http_tab:
            pdf_http_data: dict[str, Any] = {}
            for _ in range(READ_ATTEMPTS):
                pdf_http_res = await session.call_tool("brave_read", {"tabId": pdf_http_tab})
                if not pdf_http_res.is_error:
                    pdf_http_data = _json(pdf_http_res)
                    if "SMOKE_PDF_CONTENT" in str(pdf_http_data.get("text", "")):
                        break
                await asyncio.sleep(READ_RETRY_SECONDS)
            pdf_http_ok = (
                "SMOKE_PDF_CONTENT" in str(pdf_http_data.get("text", "")) and pdf_http_data.get("pdfPages") == 1
            )
            pdf_http_detail = f"pdfPages={pdf_http_data.get('pdfPages')}"
            await session.call_tool("brave_close", {"tabId": pdf_http_tab})
        checker.check("brave_read PDF from allowlisted http", pdf_http_ok, pdf_http_detail)

        # An encrypted PDF read fails with a clear error instead of extracting text.
        enc_open = await session.call_tool("brave_open", {"url": http_url + "encrypted.pdf"})
        enc_tab = _tab_id(enc_open)
        enc_ok = False
        enc_detail = "no tab"
        if enc_tab:
            enc_res = await session.call_tool("brave_read", {"tabId": enc_tab})
            for _ in range(READ_ATTEMPTS - 1):
                if enc_res.is_error:
                    break
                await asyncio.sleep(READ_RETRY_SECONDS)
                enc_res = await session.call_tool("brave_read", {"tabId": enc_tab})
            enc_ok = enc_res.is_error and "PDF is encrypted" in _text(enc_res)
            enc_detail = _text(enc_res)[:200]
            await session.call_tool("brave_close", {"tabId": enc_tab})
        checker.check("encrypted PDF read -> error", enc_ok, enc_detail)

        # Page dialogs fire on load and are drained into the open/navigate result under ``dialogs``.
        alert_open = await session.call_tool("brave_open", {"url": http_url + "alert"})
        alert_tab = _tab_id(alert_open)
        alert_ok = False
        alert_detail = "no tab"
        if alert_tab:
            dialogs = _json(alert_open).get("dialogs")
            alert_ok = (
                isinstance(dialogs, list)
                and len(dialogs) > 0
                and any(
                    isinstance(d, dict) and d.get("type") == "alert" and "SMOKE_ALERT" in str(d.get("message"))
                    for d in dialogs
                )
            )
            alert_detail = f"dialogs={dialogs!r}"[:200]
            await session.call_tool("brave_close", {"tabId": alert_tab})
        checker.check("alert dialog reported on open", alert_ok, alert_detail)

        confirm_open = await session.call_tool("brave_open", {"url": http_url + "confirm"})
        confirm_tab = _tab_id(confirm_open)
        confirm_ok = False
        confirm_detail = "no tab"
        if confirm_tab:
            dialogs = _json(confirm_open).get("dialogs")
            confirm_ok = isinstance(dialogs, list) and any(
                isinstance(d, dict) and d.get("type") == "confirm" for d in dialogs
            )
            confirm_detail = f"dialogs={dialogs!r}"[:200]
            await session.call_tool("brave_close", {"tabId": confirm_tab})
        checker.check("confirm dialog reported on open", confirm_ok, confirm_detail)

        # beforeunload fires when navigating away from the /before fixture.
        before_open = await session.call_tool("brave_open", {"url": http_url + "before"})
        before_tab = _tab_id(before_open)
        unload_ok = False
        unload_detail = "no tab"
        if before_tab:
            nav_res = await session.call_tool("brave_navigate", {"tabId": before_tab, "url": http_url + "after"})
            if not nav_res.is_error:
                dialogs = _json(nav_res).get("dialogs")
                unload_ok = isinstance(dialogs, list) and any(
                    isinstance(d, dict) and d.get("type") == "beforeunload" for d in dialogs
                )
                unload_detail = f"dialogs={dialogs!r}"[:200]
            else:
                unload_detail = _text(nav_res)[:200]
            await session.call_tool("brave_close", {"tabId": before_tab})
        checker.check("beforeunload dialog reported on navigate", unload_ok, unload_detail)

        # (k2e) brave_search: the default search returns DuckDuckGo results with unwrapped
        # addresses, while an explicit Brave request returns zero results plus the notice
        # (online only)
        if offline:
            print("SKIP: brave_search (offline)")
        else:
            search_res = await session.call_tool("brave_search", {"query": "python", "maxResults": 5})
            search_ok = False
            search_detail = ""
            if not search_res.is_error:
                data = _json(search_res)
                results = data.get("results")
                hits: list[tuple[Any, str]] = []
                if isinstance(results, list):
                    hits = [(r, _url_hostname(r.get("url"))) for r in results if isinstance(r, dict)]
                search_ok = (
                    data.get("engine") == "DuckDuckGo"
                    and isinstance(data.get("count"), int)
                    and data["count"] >= 1
                    and isinstance(results, list)
                    and any(
                        str(r.get("title") or "").strip() and host and host not in _DDG_OWN_HOSTS for r, host in hits
                    )
                    and all(host not in _DDG_OWN_HOSTS for _, host in hits)
                )
                search_detail = (
                    f"engine={data.get('engine')!r} tried={data.get('tried')!r} "
                    f"count={data.get('count')!r} note={data.get('note')!r}"
                )
            else:
                search_detail = _text(search_res)
            checker.check("brave_search default returns DuckDuckGo results", search_ok, search_detail)

            brave_res = await session.call_tool("brave_search", {"query": "python", "engine": "Brave"})
            brave_ok = False
            brave_detail = ""
            if not brave_res.is_error:
                brave_data = _json(brave_res)
                brave_ok = (
                    brave_data.get("engine") == "Brave"
                    and brave_data.get("count") == 0
                    and brave_data.get("results") == []
                    and "Brave Search hides result addresses" in str(brave_data.get("note") or "")
                )
                brave_detail = (
                    f"engine={brave_data.get('engine')!r} tried={brave_data.get('tried')!r} "
                    f"count={brave_data.get('count')!r} note={brave_data.get('note')!r}"
                )
            else:
                brave_detail = _text(brave_res)
            checker.check("brave_search engine=Brave returns zero results and notice", brave_ok, brave_detail)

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

        # brave_device: mobile preset on a meta-viewport page, cross-origin re-apply, desktop reset
        dev_tab = _tab_id(
            await session.call_tool("brave_open", {"url": "file://" + quote(str(view / "dev.html"), safe="/")})
        )
        dev_ok = False
        if dev_tab:
            dev = await session.call_tool("brave_device", {"tabId": dev_tab, "preset": "mobile"})
            dev_ok = not dev.is_error and _json(dev).get("viewport") == {"width": 390, "height": 844}
            # cross-origin: file view -> allowlisted http -> back to file; the emulation must survive
            cross_ok = False
            if dev_ok:
                await session.call_tool("brave_navigate", {"tabId": dev_tab, "url": http_url + "device"})
                shot_http = await session.call_tool("brave_screenshot", {"tabId": dev_tab})
                meta_http = _shot_meta(shot_http)
                await session.call_tool(
                    "brave_navigate", {"tabId": dev_tab, "url": "file://" + quote(str(view / "dev.html"), safe="/")}
                )
                shot_file = await session.call_tool("brave_screenshot", {"tabId": dev_tab})
                meta_file = _shot_meta(shot_file)
                cross_ok = (
                    meta_http is not None
                    and meta_file is not None
                    and meta_http["viewport"]["width"] == 390
                    and meta_file["viewport"]["width"] == 390
                )
            desk = await session.call_tool("brave_device", {"tabId": dev_tab, "preset": "desktop"})
            desk_ok = not desk.is_error and _json(desk).get("viewport") == {"width": 1600, "height": 900}
            checker.check("device mobile viewport 390 (meta viewport)", dev_ok, _text(dev) if dev_ok is False else "")
            checker.check("device survives cross-origin navigation", cross_ok)
            checker.check("device desktop resets to 1600x900", desk_ok, _text(desk) if desk_ok is False else "")
            await session.call_tool("brave_close", {"tabId": dev_tab})
        else:
            checker.check("device mobile viewport 390 (meta viewport)", False, "no tab")

        # brave_errors: local page with a JS error + 404 subresource, subframe dropped, stale-doc dropped
        err_url = "file://" + quote(str(view / "err.html"), safe="/")
        err_tab = _tab_id(await session.call_tool("brave_open", {"url": err_url}))
        err_ok = False
        if err_tab:
            for _ in range(READ_ATTEMPTS):
                res = await session.call_tool("brave_errors", {"tabId": err_tab})
                if not res.is_error:
                    entries = _json(res).get("entries")
                    if (
                        isinstance(entries, list)
                        and any(isinstance(e, dict) and "SMOKE_JS_ERROR" in str(e.get("text")) for e in entries)
                        and any(isinstance(e, dict) and e.get("status") == 404 for e in entries)
                    ):
                        err_ok = True
                        break
                await asyncio.sleep(READ_RETRY_SECONDS)
            checker.check("brave_errors returns local JS error + 404", err_ok)
            # subframe errors absent
            parent_tab = _tab_id(
                await session.call_tool(
                    "brave_open", {"url": "file://" + quote(str(view / "err_parent.html"), safe="/")}
                )
            )
            frame_ok = False
            if parent_tab:
                fres = await session.call_tool("brave_errors", {"tabId": parent_tab})
                if not fres.is_error:
                    entries = _json(fres).get("entries") or []
                    frame_ok = not any("SMOKE_IFRAME_ERROR" in str(e.get("text", "")) for e in entries)
            checker.check("brave_errors drops iframe errors", frame_ok)
            if parent_tab:
                await session.call_tool("brave_close", {"tabId": parent_tab})
            # stale document: navigate away, old errors gone; back, fresh errors present
            await session.call_tool(
                "brave_navigate", {"tabId": err_tab, "url": "file://" + quote(str(view / "err_clean.html"), safe="/")}
            )
            away = await session.call_tool("brave_errors", {"tabId": err_tab})
            away_entries = (_json(away).get("entries") or []) if not away.is_error else []
            away_ok = not any("SMOKE_JS_ERROR" in str(e.get("text", "")) for e in away_entries)
            await session.call_tool("brave_navigate", {"tabId": err_tab, "url": err_url})
            back = await session.call_tool("brave_errors", {"tabId": err_tab})
            back_entries = (_json(back).get("entries") or []) if not back.is_error else []
            back_ok = any("SMOKE_JS_ERROR" in str(e.get("text", "")) for e in back_entries)
            checker.check("brave_errors drops old-document errors after navigation", away_ok)
            checker.check("brave_errors returns fresh errors after returning", back_ok)
            await session.call_tool("brave_close", {"tabId": err_tab})
        else:
            checker.check("brave_errors returns local JS error + 404", False, "no tab")

        tall_tab = _tab_id(await session.call_tool("brave_open", {"url": http_url + "tall"}))
        fp_ok = False
        fp_detail = "no tab"
        if tall_tab:
            fp = await session.call_tool("brave_screenshot", {"tabId": tall_tab, "fullPage": True})
            if not fp.is_error and len(fp.content) >= 2 and isinstance(fp.content[1], types.TextContent):
                meta = parse_result(fp.content[1].text)
                fp_ok = (
                    isinstance(meta, dict)
                    and meta.get("clipped") is True
                    and isinstance(page_height := meta.get("pageHeight"), int)
                    and page_height > 5000
                    and isinstance(image_height := meta.get("imageHeight"), int)
                    and image_height <= 4096
                )
                fp_detail = (
                    f"clipped={meta.get('clipped')} pageHeight={meta.get('pageHeight')}"
                    f" imageHeight={meta.get('imageHeight')}"
                )
            checker.check("brave_screenshot fullPage clipped", fp_ok, fp_detail)
            await session.call_tool("brave_close", {"tabId": tall_tab})
        else:
            checker.check("brave_screenshot fullPage clipped", False, fp_detail)

        rc, _ = await _run_cli(env, "debug", "on")
        checker.check("debug on (local view)", rc == 0, f"rc={rc}")
        bg = await session.call_tool(
            "brave_eval", {"tabId": view_tab, "expression": "getComputedStyle(document.body).backgroundColor"}
        )
        checker.check(
            "style.css subresource loaded",
            not bg.is_error and json.loads(_json(bg).get("result", "null")) == "rgb(240, 240, 240)",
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
            # The page pulls a script from the virtual origin; had it been served it would set
            # window.__probe = "ran". Wait until the load settled, then assert it never ran.
            probe_expr = "({done: window.__done || null, ran: window.__probe === 'ran'})"
            for _ in range(READ_ATTEMPTS):
                probe_res = await session.call_tool(
                    "brave_eval", {"tabId": _tab_id(probe_open), "expression": probe_expr}
                )
                probe_value = json.loads(_json(probe_res).get("result", "null")) if not probe_res.is_error else None
                if isinstance(probe_value, dict) and probe_value.get("done") in ("error", "loaded"):
                    break
                await asyncio.sleep(READ_RETRY_SECONDS)
            probe_ok = (
                isinstance(probe_value, dict) and probe_value.get("done") == "error" and probe_value["ran"] is False
            )
        checker.check("internet-origin page cannot load the virtual origin", probe_ok, f"probe={probe_value!r}")

        # The popup is cross-origin, so its DOM is unreadable. Observable instead: the opener
        # receives a postMessage from any popup page that actually loaded and ran. A control
        # popup to the allowed http origin first proves that channel works (so "no message" is
        # not just "popup never created"); then the popup to the virtual origin must be created
        # (non-null reference), must never message back, and must never appear as an agent tab.
        popup_url = virtual_url(str(view / "popup.html"))
        popup_detail = "no probe tab"
        popup_ok = False
        probe_tab = _tab_id(probe_open)
        if probe_tab:
            listen_expr = "(window.__msgs = [], window.addEventListener('message', e => window.__msgs.push(e.data)), 1)"
            await session.call_tool("brave_eval", {"tabId": probe_tab, "expression": listen_expr})
            control_expr = (
                f"(() => {{ window.__control = window.open({json.dumps(http_url + 'popup-ok')}); "
                "return window.__control === null ? 'null' : 'nonnull'; })()"
            )
            await session.call_tool("brave_eval", {"tabId": probe_tab, "expression": control_expr})
            control_seen = False
            for _ in range(READ_ATTEMPTS):
                msgs = await _eval_json(session, probe_tab, "window.__msgs")
                if isinstance(msgs, list) and "control" in msgs:
                    control_seen = True
                    break
                await asyncio.sleep(READ_RETRY_SECONDS)
            popup_expr = (
                f"(() => {{ window.__popup = window.open({json.dumps(popup_url)}); "
                "return window.__popup === null ? 'null' : 'nonnull'; })()"
            )
            opened = await session.call_tool("brave_eval", {"tabId": probe_tab, "expression": popup_expr})
            if not control_seen:
                popup_detail = "control popup never messaged its opener; popup channel unusable"
            elif opened.is_error or json.loads(_json(opened).get("result", "null")) != "nonnull":
                popup_detail = f"window.open failed: {_text(opened)}"
            else:
                leaked = False
                for _ in range(READ_ATTEMPTS):
                    tabs_res = await session.call_tool("brave_tabs", {})
                    tabs_list = parse_result(_text(tabs_res)) if not tabs_res.is_error else []
                    for tab in tabs_list if isinstance(tabs_list, list) else []:
                        if isinstance(tab, dict) and tab.get("url") == popup_url:
                            leaked = True
                            break
                    if leaked:
                        break
                    await asyncio.sleep(READ_RETRY_SECONDS)
                msgs = await _eval_json(session, probe_tab, "window.__msgs")
                local_ran = not isinstance(msgs, list) or "local" in msgs
                popup_ok = not leaked and not local_ran
                popup_detail = f"popup_url_visible={leaked} messages={msgs!r}"
            await session.call_tool(
                "brave_eval",
                {
                    "tabId": probe_tab,
                    "expression": "(() => { for (const w of [window.__popup, window.__control]) "
                    "{ if (w) { w.close(); } } return 'closed'; })()",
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
            action_image_ok
            and action_meta is not None
            and _is_default_headless_shot(action_meta)
            and _shot_image_size(shot_action) == (1280, 720)
            and _shot_matches_meta(shot_action),
            f"{action_meta} decoded={_shot_image_size(shot_action)}",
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
        save_detail = ""
        if not save_res.is_error:
            save_data = _json(save_res)
            saved = save_data.get("saved")
            if isinstance(saved, str) and saved:
                # The file must be a real PNG whose header size equals the reported width/height.
                file_size = _file_png_size(tmp / "screenshots" / "sub" / "foo.png")
                save_ok = file_size is not None and file_size == (save_data.get("width"), save_data.get("height"))
                save_detail = f"file={file_size} reported={save_data.get('width')}x{save_data.get('height')}"
        checker.check("brave_save_screenshot writes into screenshot dir", save_ok, save_detail)

        save_refuse = await session.call_tool("brave_save_screenshot", {"tabId": click_tab, "path": "../outside.png"})
        refuse_ok = save_refuse.is_error is True and "Screenshot not saved" in _text(save_refuse)
        checker.check("brave_save_screenshot refuses ../", refuse_ok)

        # (q) audit trail writes when enabled
        audit_root = tmp / "home" / ".local" / "share" / "roamr-mcp" / "screenshots" / "_audit"
        pngs = list(audit_root.rglob("*.png")) if audit_root.is_dir() else []
        indexes = list(audit_root.rglob("index.txt")) if audit_root.is_dir() else []
        index_text = "".join(p.read_text(encoding="utf-8", errors="replace") for p in indexes)
        checker.check(
            "audit trail writes when enabled",
            bool(pngs) and bool(indexes) and "http://127.0.0.1:" in index_text and "token=" not in index_text,
            f"pngs={len(pngs)} indexes={len(indexes)} index={index_text[:200]!r}",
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
        default_shot = await session.call_tool("brave_screenshot", {"tabId": vp_tab})
        default_meta = _shot_meta(default_shot)
        checker.check(
            "headless default screenshot is 1280x720 (scale 0.8, viewport 1600x900)",
            default_meta is not None
            and _is_default_headless_shot(default_meta)
            and _shot_image_size(default_shot) == (1280, 720),
            f"{default_meta} decoded={_shot_image_size(default_shot)}",
        )

        # (e) saved file is native size (dpr 1) while the window is still the default size
        native_res = await session.call_tool("brave_save_screenshot", {"tabId": vp_tab, "path": "native.png"})
        native_data = _json(native_res) if not native_res.is_error else {}
        native_file = _file_png_size(tmp / "screenshots" / "native.png")
        checker.check(
            "saved screenshot is native 1600x900",
            native_data.get("width") == 1600 and native_data.get("height") == 900 and native_file == (1600, 900),
            f"{native_data} file={native_file}" if native_data else _text(native_res),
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
                shot_r = await _resize_and_shoot(session, vp_tab, xenv, target_w, target_h, old_width)
                meta_r = _shot_meta(shot_r) if shot_r is not None else None
                label = f"resized window ~{target_w}x{target_h}"
                if shot_r is None or meta_r is None:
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
                    and _shot_matches_meta(shot_r)
                )
                checker.check(
                    f"{label}: screenshot sized to budget/floor, aspect preserved",
                    ok,
                    f"{meta_r} decoded={_shot_image_size(shot_r)}",
                )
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
                resync_meta = _shot_meta(resync)
                # The fresh screenshot must reflect the new window (a different viewport width than
                # before the resize) and a coordinate click must work again.
                resync_ok = (
                    not resync.is_error
                    and resync_meta is not None
                    and resync_meta["viewport"]["width"] != before["viewport"]["width"]
                    and await _click_roundtrip(session, vp_tab)
                )
                checker.check(
                    "fresh screenshot after resize re-syncs",
                    resync_ok,
                    f"before={before['viewport']} after={resync_meta and resync_meta['viewport']}",
                )

        rc, _ = await _run_cli(env, "debug", "off")
        checker.check("debug off (viewport)", rc == 0, f"rc={rc}")

    if daemon_pid is not None:
        desc = _descendant_pids(daemon_pid)
    return daemon_pid, desc


async def _run_part_b(env: dict[str, str], http_url: str, checker: Checker) -> None:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO), "roamr-mcp"],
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
        original_a = daemon_a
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
                daemon_b != original_a,
                f"daemon_a={original_a} daemon_b={daemon_b}",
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
        args=["run", "--directory", str(REPO), "roamr-mcp"],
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
                tabs_b = parse_result(_text(await session_b.call_tool("brave_tabs", {}, meta=meta_b)))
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
            tabs_c = parse_result(_text(await session_c.call_tool("brave_tabs", {}, meta=meta_a)))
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
    parser = argparse.ArgumentParser(description="End-to-end smoke test for the roamr-mcp stdio server.")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="skip the checks that contact the internet (Brave Search open/read, "
        "throttle, controlFilter, brave_search)",
    )
    args = parser.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="roamr-mcp-smoke-"))
    checker = Checker()
    server: HTTPServer | None = None
    daemon_pid: int | None = None
    try:
        env = _build_env(tmp)
        _write_view_fixtures(tmp / "view")
        _ROUTES["/probe"] = (
            '<html><body><script src="'
            + virtual_url(str(tmp / "view" / "probe.js"))
            + '" onload="window.__done=\'loaded\'" onerror="window.__done=\'error\'"></script></body></html>'
        ).encode()
        _UploadPage.pdf_bytes = _build_pdf("SMOKE_PDF_CONTENT")
        _UploadPage.encrypted_pdf_bytes = _build_encrypted_pdf()
        server, http_url = _start_http_server()
        rc, _ = await _run_cli(env, "allow", f"127.0.0.1:{server.server_port}")
        checker.check("allow local server port", rc == 0, f"rc={rc}")

        daemon_pid, desc = await _run_checks(env, http_url, checker, tmp, offline=args.offline)
        if daemon_pid is not None:
            await _terminate_daemon(daemon_pid)
            daemon_pid = None
        await _check_leftovers(desc, checker)

        await _run_part_b(env, http_url, checker)
        await _run_part_c(env, http_url, checker)
        # Part D: the visible-mode hand-off on its own daemon, Xvfb and fixtures.
        await handoff_smoke.run_part_d(checker)
    finally:
        if server is not None:
            await _run_cli(env, "disallow", f"127.0.0.1:{server.server_port}")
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
