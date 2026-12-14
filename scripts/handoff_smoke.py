"""Visible-mode hand-off smoke checks (Part D of scripts/smoke.py).

Runs a real visible daemon (``BRAVE_MCP_HEADLESS`` unset) on a private Xvfb
display and verifies the human hand-off contract end to end against the real
MCP server (stdio), the real guarded Brave and the real ``roamr-mcp done``
CLI driven through a smoke-owned PTY (getpass):

* the hand-off page and its popups are isolated from the agent's contexts
  (opener, named windows, BroadcastChannel, localStorage, cookies);
* internal popups never appear in any tool;
* five wrong codes close the whole target context;
* the hand-off code window appears exactly once and is viewable;
* cancel closes the context.

The completion code exists only in the daemon's memory and in the rendered
hand-off window; reading it is human-only work, so the smoke never reads it:
the CLI is driven only with a fixed, intentionally wrong dummy code. Window
lookup and map state come from ``xwininfo``. The code is never printed, not
even on failure.

Runs only through ``scripts/smoke.py``; imports the standard library,
``roamr_mcp.display`` and (lazily, to avoid a circular import) helpers from
``smoke.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pty
import re
import select
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from roamr_mcp.display import VirtualDisplay

REPO = Path(__file__).resolve().parent.parent

# The code window's page title (roamr_mcp.browser._handoff_html).
_WINDOW_TITLE = "Roamr hand-off"
# The X11 window title of the code window is the page title plus Brave's own
# suffix ("Roamr hand-off - Brave"); a bare or differently suffixed title never matches.
_BROWSER_TITLE_SUFFIX = "Brave"
# The CLI getpass prompt (roamr_mcp.server._done).
_PROMPT = "Completion code:"
_WRONG_CODE = "00000000"  # '0' is not in the code alphabet: always wrong
_DONE_TIMEOUT = 60.0
_REPORT_TIMEOUT = 30.0
_BEACON_QUIET = 4.0


# ---------------------------------------------------------------------------
# X11 access via standard tools (the code window is checked on the smoke's Xvfb)
# ---------------------------------------------------------------------------


async def _xwininfo(display: str, xauthority: str, *args: str) -> str:
    """``xwininfo`` on the private display; returns stdout, raises without its text.

    The output carries window titles, so no caller may log or print it.
    """
    env = dict(os.environ)
    env["DISPLAY"] = display
    env["XAUTHORITY"] = xauthority
    proc = await asyncio.create_subprocess_exec(
        "xwininfo",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("xwininfo failed")
    return (out or b"").decode("utf-8", "replace")


def _tree_window_ids(tree: str, title: str) -> list[int]:
    """Window ids whose ``xwininfo -root -tree`` entry title is exactly ``title``.

    Only the ids leave this function: the tree text carries window titles and
    is never logged or returned.
    """
    pattern = re.compile(r'(?m)^\s*(0x[0-9a-fA-F]+) "' + re.escape(title) + r'": ')
    return [int(match.group(1), 16) for match in pattern.finditer(tree)]


def _wininfo_field(info: str, name: str) -> str:
    """The value of one ``name: value`` line of ``xwininfo -id`` output ('' if absent)."""
    pattern = re.compile(r"(?m)^\s*" + re.escape(name) + r":\s*(.*)$")
    match = pattern.search(info)
    return match.group(1).strip() if match else ""


# ---------------------------------------------------------------------------
# Local fixtures (harmless, same-origin, served by the smoke's own HTTP server)
# ---------------------------------------------------------------------------

_TOKEN_A, _TOKEN_B, _TOKEN_C = "toka", "tokb", "tokc"


def _target_page(token: str) -> bytes:
    """The hand-off page: sets a cookie (via the response), storage, a channel,
    opens its named window and an internal popup, and reports/beacons to the smoke."""
    return (
        "<!doctype html><meta charset=utf-8>"
        f"<title>SMOKE HANDOFF TARGET {token}</title>"
        "<body style='margin:0;background:#fff'><p>HANDOFF TARGET OK</p><script>"
        f"const TOKEN={json.dumps(token)};"
        "localStorage.setItem('smokeho','1');"
        "const bc=new BroadcastChannel('smoke-ho');bc.postMessage('HO');"
        "setInterval(()=>bc.postMessage('HO'),500);"
        f"window.open('/ho-named/'+TOKEN,'smoke-ho-named');"
        f"window.open('/ho-popup/'+TOKEN,'_blank');"
        "const beacon=()=>fetch('/alive?token='+TOKEN+'&role=target',{cache:'no-store'}).catch(()=>{});"
        "beacon();setInterval(beacon,500);"
        "fetch('/report?token='+TOKEN+'&role=target&data='+encodeURIComponent(JSON.stringify("
        "{openerNull:window.opener===null,lsSet:localStorage.getItem('smokeho')==='1'})),"
        "{cache:'no-store'}).catch(()=>{});"
        "</script></body>"
    ).encode()


def _child_page(token: str, role: str) -> bytes:
    """The named window / internal popup page: reports and beacons like the target."""
    marked = "window.__marked=true;" if role == "named" else ""
    return (
        "<!doctype html><meta charset=utf-8><title>SMOKE HANDOFF CHILD</title>"
        "<body style='margin:0;background:#fff'><p>CHILD OK</p><script>"
        f"const TOKEN={json.dumps(token)};{marked}"
        "const beacon=()=>fetch('/alive?token='+TOKEN+'&role=" + role + "',{cache:'no-store'}).catch(()=>{});"
        "beacon();setInterval(beacon,500);"
        "fetch('/report?token='+TOKEN+'&role=" + role + "&data='"
        "+encodeURIComponent(JSON.stringify({loaded:true})),"
        "{cache:'no-store'}).catch(()=>{});"
        "</script></body>"
    ).encode()


def _sibling_page(token: str) -> bytes:
    """An agent-context page probing the hand-off context: storage, channel, named
    window sharing and cookies. Reports what it could see after two seconds."""
    return (
        "<!doctype html><meta charset=utf-8><title>SMOKE SIBLING</title>"
        "<body style='margin:0;background:#fff'><p>SIBLING OK</p><script>"
        f"const TOKEN={json.dumps(token)};"
        "localStorage.setItem('smokeagent','1');"
        "const bc=new BroadcastChannel('smoke-ho');let received=0;bc.onmessage=()=>received++;"
        "setTimeout(()=>{"
        "let probe='error';"
        "try{const w=window.open('','smoke-ho-named');"
        "probe=w===null?'null':(w.__marked===true?'shared':'isolated');if(w)w.close();}catch(e){}"
        "fetch('/echo-cookie',{cache:'no-store'}).then(r=>r.text()).then(t=>{"
        "fetch('/report?token='+TOKEN+'&role=sibling&data='+encodeURIComponent(JSON.stringify({"
        "lsHandoff:localStorage.getItem('smokeho'),probe,received,"
        "cookieLeak:t.includes('smokeho_')})),{cache:'no-store'}).catch(()=>{});});"
        "},2000);"
        "</script></body>"
    ).encode()


class _FixtureState:
    def __init__(self) -> None:
        self.beacons: dict[str, list[float]] = {}
        self.reports: dict[tuple[str, str], dict[str, Any]] = {}


class _HandoffPage(BaseHTTPRequestHandler):
    """Serves the hand-off fixtures; records beacons (context liveness) and reports."""

    state: _FixtureState = _FixtureState()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        token = (query.get("token") or [""])[0]
        role = (query.get("role") or [""])[0]
        body: bytes
        extra: list[tuple[str, str]] = []
        if parsed.path == "/alive" and token:
            self.state.beacons.setdefault(token, []).append(time.monotonic())
            body = b""
        elif parsed.path == "/report" and token:
            try:
                data = json.loads((query.get("data") or ["{}"])[0])
            except ValueError:
                data = {}
            if isinstance(data, dict):
                self.state.reports[(token, role)] = data
            body = b""
        elif parsed.path == "/echo-cookie":
            body = (self.headers.get("Cookie") or "nocookie").encode("utf-8", "replace")
        elif parsed.path.startswith("/ho/") and parsed.path.count("/") == 2:
            token = parsed.path.rsplit("/", 1)[1]
            extra = [("Set-Cookie", f"smokeho_{token}=present; Path=/")]
            body = _target_page(token)
        elif parsed.path.startswith("/ho-named/"):
            body = _child_page(parsed.path.rsplit("/", 1)[1], "named")
        elif parsed.path.startswith("/ho-popup/"):
            body = _child_page(parsed.path.rsplit("/", 1)[1], "popup")
        elif parsed.path.startswith("/sibling/"):
            body = _sibling_page(parsed.path.rsplit("/", 1)[1])
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Context closures abort in-flight fetches; the noise carries no signal.
        return


def _start_server() -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), _HandoffPage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/"


# ---------------------------------------------------------------------------
# The real CLI over a smoke-owned PTY (human-side getpass)
# ---------------------------------------------------------------------------


def _drive_master(master: int, code: str, timeout: float) -> str:
    """Read the PTY master until EOF; type ``code`` once the getpass prompt appears."""
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    sent = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        readable, _, _ = select.select([master], [], [], remaining)
        if not readable:
            break
        try:
            data = os.read(master, 4096)
        except OSError:  # EIO: the child closed its end (exited)
            break
        if not data:
            break
        chunks.append(data)
        if not sent and _PROMPT.encode() in b"".join(chunks):
            os.write(master, (code + "\n").encode())
            sent = True
    return b"".join(chunks).decode("utf-8", "replace")


async def _done_via_pty(env: dict[str, str], handoff_id: str, code: str) -> tuple[int | None, str]:
    """``roamr-mcp done <handoffId>`` on a PTY with ``code`` typed at the prompt.

    Returns (exit code, merged output). The code never reaches the caller's logs:
    callers must not print the output or the code.
    """
    master, slave = pty.openpty()
    try:
        proc = await asyncio.create_subprocess_exec(
            "uv",
            "run",
            "--directory",
            str(REPO),
            "roamr-mcp",
            "done",
            handoff_id,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
        )
        os.close(slave)
        output = await asyncio.to_thread(_drive_master, master, code, _DONE_TIMEOUT)
        try:
            rc = await asyncio.wait_for(proc.wait(), 10.0)
        except TimeoutError:
            proc.kill()
            rc = await proc.wait()
        return rc, output
    finally:
        with contextlib.suppress(OSError):
            os.close(master)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _wait_report(state: _FixtureState, token: str, role: str) -> dict[str, Any] | None:
    deadline = time.monotonic() + _REPORT_TIMEOUT
    while time.monotonic() < deadline:
        report = state.reports.get((token, role))
        if report is not None:
            return report
        await asyncio.sleep(0.25)
    return None


async def _beacons_stopped(state: _FixtureState, token: str, since: float) -> bool:
    """True when no beacon for ``token`` arrived after ``since`` (the context is gone)."""
    await asyncio.sleep(_BEACON_QUIET)
    return not any(t > since for t in state.beacons.get(token, []))


def _tabs_urls(tabs: Any) -> list[str]:
    if not isinstance(tabs, list):
        return []
    return [str(t.get("url", "")) for t in tabs if isinstance(t, dict)]


def _failure_kinds(error: BaseException) -> set[str]:
    """Return only allowlisted leaf labels, never exception text or traceback."""
    if isinstance(error, BaseExceptionGroup):
        return {kind for child in error.exceptions for kind in _failure_kinds(child)}
    for known in (AttributeError, IndexError, OSError, RuntimeError, TimeoutError, TypeError, ValueError):
        if type(error) is known:
            return {known.__name__}
    return {"other"}


async def run_part_d(checker: Any) -> None:
    """Part D: visible-mode hand-off checks on a private daemon and Xvfb.

    Failures are reported as FAIL lines; the completion code is never printed.
    """
    # Lazy import: smoke.py is the entry point (__main__) and imports this module.
    from smoke import (
        _check_leftovers,
        _descendant_pids,
        _json,
        _run_cli,
        _tab_id,
        _terminate_daemon,
        _text,
        parse_result,
    )

    tmp = Path(tempfile.mkdtemp(prefix="roamr-mcp-smoke-handoff-"))
    display = VirtualDisplay(width=1600, height=900)
    server: HTTPServer | None = None
    daemon_pid: int | None = None
    phase = "start private Xvfb"
    try:
        if shutil.which("brave-browser") is None:
            checker.check("visible hand-off run", False, "brave-browser not on PATH")
            return
        if shutil.which("xwininfo") is None:
            checker.check("visible hand-off run", False, "xwininfo missing: install x11-utils")
            return
        await display.start()
        phase = "prepare fixtures and MCP session"
        (tmp / "home").mkdir()
        runtime = tmp / "runtime"
        runtime.mkdir(mode=0o700)
        (tmp / "screenshots").mkdir()
        view = tmp / "view"
        view.mkdir()
        settings = tmp / "settings.json"
        settings.write_text(
            json.dumps({"blocked": ["wikipedia.org"], "debug": False, "protection": "standard"}),
            encoding="utf-8",
        )
        env = {key: value for key, value in os.environ.items() if key != "BRAVE_MCP_HEADLESS"}
        env.update(
            HOME=str(tmp / "home"),
            BRAVE_MCP_SETTINGS=str(settings),
            BRAVE_MCP_RUNTIME_DIR=str(runtime),
            BRAVE_MCP_SCREENSHOT_DIRS=str(tmp / "screenshots"),
            BRAVE_MCP_VIEW_DIRS=str(view),
            BRAVE_MCP_AUDIT=str(tmp / "audit.log"),
            DISPLAY=str(display.display),
            XAUTHORITY=str(display.xauthority),
        )
        _HandoffPage.state = _FixtureState()
        server, http_url = _start_server()
        rc, _ = await _run_cli(env, "allow", f"127.0.0.1:{server.server_port}")
        checker.check("hand-off: allow local fixtures", rc == 0, f"rc={rc}")
        rc, _ = await _run_cli(env, "audit", "on")
        checker.check("hand-off: audit on", rc == 0, f"rc={rc}")

        params = StdioServerParameters(command="uv", args=["run", "--directory", str(REPO), "roamr-mcp"], env=env)

        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name: str, args: dict[str, Any]) -> types.CallToolResult:
                return await session.call_tool(name, args)

            async def handoff_status(handoff_id: str) -> dict[str, Any]:
                if not handoff_id:
                    return {}
                result = await call("brave_handoff", {"action": "status", "handoffId": handoff_id})
                if result.is_error:
                    return {}
                try:
                    data = _json(result)
                except (ValueError, RuntimeError):
                    return {}
                return data if isinstance(data, dict) else {}

            async def start_handoff(token: str) -> str:
                result = await call(
                    "brave_handoff",
                    {"action": "start", "reason": "smoke login step", "url": http_url + f"ho/{token}"},
                )
                if result.is_error:
                    return ""
                try:
                    data = _json(result)
                except (ValueError, RuntimeError):
                    return ""
                handoff_id = data.get("handoffId") if isinstance(data, dict) else None
                if not isinstance(data, dict) or data.get("status") != "waiting" or not isinstance(handoff_id, str):
                    return ""
                return handoff_id

            phase = "check the visible-mode tool set"
            tools = await session.list_tools()
            names = [tool.name for tool in tools.tools]
            checker.check(
                "hand-off: 24 tools in visible mode",
                len(names) == 24 and "brave_handoff" in names,
                f"got {len(names)} tools",
            )
            status = _json(await call("brave_status", {}))
            raw_pid = status.get("daemonPid")
            daemon_pid = raw_pid if isinstance(raw_pid, int) else None

            # --- A: isolation fixtures, then five wrong codes close the context ---
            phase = "check isolation and wrong-code cancellation"
            id_a = await start_handoff(_TOKEN_A)
            checker.check("hand-off: start returns waiting", id_a != "")
            if id_a:
                target_report = await _wait_report(_HandoffPage.state, _TOKEN_A, "target")
                checker.check(
                    "hand-off: target page ran isolated",
                    target_report is not None
                    and target_report.get("openerNull") is True
                    and target_report.get("lsSet") is True,
                    "" if target_report is not None else "no target report",
                )
                named_report = await _wait_report(_HandoffPage.state, _TOKEN_A, "named")
                popup_report = await _wait_report(_HandoffPage.state, _TOKEN_A, "popup")
                checker.check(
                    "hand-off: named window and popup opened in the context",
                    named_report is not None and named_report.get("loaded") is True,
                    "" if named_report is not None else "no named-window report",
                )
                checker.check(
                    "hand-off: internal popup opened",
                    popup_report is not None and popup_report.get("loaded") is True,
                    "" if popup_report is not None else "no popup report",
                )
                sibling_tab = _tab_id(await call("brave_open", {"url": http_url + f"sibling/{_TOKEN_A}"}))
                sibling_report = await _wait_report(_HandoffPage.state, _TOKEN_A, "sibling")
                checker.check(
                    "hand-off: sibling sees no hand-off storage",
                    sibling_report is not None and sibling_report.get("lsHandoff") is None,
                    "" if sibling_report is not None else "no sibling report",
                )
                checker.check(
                    "hand-off: BroadcastChannel isolated",
                    sibling_report is not None and sibling_report.get("received") == 0,
                )
                checker.check(
                    "hand-off: named window not shared",
                    sibling_report is not None and sibling_report.get("probe") == "isolated",
                )
                checker.check(
                    "hand-off: cookie hidden from sibling (before)",
                    sibling_report is not None and sibling_report.get("cookieLeak") is False,
                )
                if sibling_tab:
                    await call("brave_close", {"tabId": sibling_tab})
                urls = _tabs_urls(parse_result(_text(await call("brave_tabs", {}))))
                checker.check(
                    "hand-off: internal pages hidden from tools",
                    not any(frag in url for url in urls for frag in ("ho/", "ho-named/", "ho-popup/")),
                    "unexpected internal page in tab list",
                )
                checker.check(
                    "hand-off: target beacons (positive control)",
                    len(_HandoffPage.state.beacons.get(_TOKEN_A, [])) >= 1,
                )
                wrong_ok = True
                for attempt in range(1, 6):
                    done_rc, done_output = await _done_via_pty(env, id_a, _WRONG_CODE)
                    if done_rc != 1 or "Wrong code" not in done_output:
                        wrong_ok = False
                        break
                    if attempt == 5 and "Too many attempts" not in done_output:
                        wrong_ok = False
                checker.check("hand-off: five wrong codes refused", wrong_ok)
                status_a = await handoff_status(id_a)
                checker.check("hand-off: wrong codes end as cancelled", status_a.get("status") == "cancelled")
                checker.check(
                    "hand-off: wrong codes closed the target context",
                    await _beacons_stopped(_HandoffPage.state, _TOKEN_A, time.monotonic()),
                )

            # --- B: the code window is unique and viewable; the code itself stays human-only ---
            phase = "start second hand-off"
            id_b = await start_handoff(_TOKEN_B)
            checker.check("hand-off: second start returns waiting", id_b != "")
            if id_b:
                phase = "wait for second target report"
                await _wait_report(_HandoffPage.state, _TOKEN_B, "target")
                phase = "find rendered code window"
                window = ""  # the code window's X id, in the form xwininfo takes
                expected_title = f"{_WINDOW_TITLE} - {_BROWSER_TITLE_SUFFIX}"
                matches: list[int] = []
                for _ in range(30):
                    tree = await _xwininfo(str(display.display), str(display.xauthority), "-root", "-tree")
                    matches = _tree_window_ids(tree, expected_title)
                    if len(matches) == 1:
                        window = f"0x{matches[0]:x}"
                        break
                    if matches:
                        break  # ambiguous: fail now, never inspect the wrong window
                    await asyncio.sleep(0.5)
                checker.check(
                    "hand-off: code window on the private display",
                    window != "",
                    "" if len(matches) <= 1 else "more than one window matches the hand-off title",
                )
                phase = "read code window map state"
                viewable = False
                if window:
                    info = await _xwininfo(str(display.display), str(display.xauthority), "-id", window)
                    viewable = _wininfo_field(info, "Map State") == "IsViewable"
                if window and not viewable:
                    # Product blocker, reported without workaround: the hand-off window
                    # exists but is not mapped viewable.
                    checker.check(
                        "hand-off window not viewable",
                        False,
                        "product blocker: the matched hand-off window is not IsViewable",
                    )
                phase = "cancel second hand-off"
                await call("brave_handoff", {"action": "cancel", "handoffId": id_b})

            # --- C: cancel closes the context ---
            phase = "check explicit cancellation"
            id_c = await start_handoff(_TOKEN_C)
            checker.check("hand-off: third start returns waiting", id_c != "")
            if id_c:
                await _wait_report(_HandoffPage.state, _TOKEN_C, "target")
                cancel = await call("brave_handoff", {"action": "cancel", "handoffId": id_c})
                cancel_status = ""
                if not cancel.is_error:
                    try:
                        cancel_status = str(_json(cancel).get("status") or "")
                    except (ValueError, RuntimeError):
                        cancel_status = ""
                status_c = await handoff_status(id_c)
                stopped = await _beacons_stopped(_HandoffPage.state, _TOKEN_C, time.monotonic())
                checker.check(
                    "hand-off: cancel closes the context",
                    cancel_status == "cancelled" and status_c.get("status") == "cancelled" and stopped,
                )
    except Exception as error:
        kinds = ", ".join(sorted(_failure_kinds(error)))
        checker.check("visible hand-off run", False, f"{phase}: {kinds}")
    finally:
        if daemon_pid is not None:
            desc = _descendant_pids(daemon_pid)
            await _terminate_daemon(daemon_pid)
            await _check_leftovers(desc, checker)
        if server is not None:
            server.shutdown()
            server.server_close()
        await display.stop()
        shutil.rmtree(tmp, ignore_errors=True)
