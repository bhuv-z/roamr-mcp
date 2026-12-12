"""Detection probe for the roamr-mcp fixture corpus (``tests/fixtures/detection/``).

Drives the real stdio server plus its shared headless daemon (exactly like
``scripts/smoke.py``) over every fixture, in the fixed order of the spec's
confusion table, and prints the confusion table plus the summary targets.

Detection is BEST EFFORT and FLAG-ONLY: the probe reports flags, it blocks
nothing and is never a security boundary.

Requires ``uv`` and ``brave-browser`` on PATH. Standalone: imports only the
standard library and ``mcp`` (the same dependencies as ``scripts/smoke.py``).
Exit codes: 0 when both targets are met and every non-excluded row passes,
1 otherwise, 78 when Brave is unavailable.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO / "tests" / "fixtures" / "detection"
HTTP_DIR = FIXTURE_DIR / "http"

# The literal token the served main.html carries where the frame origin belongs;
# the probe replaces it with http://127.0.0.1:<P2> when serving.
FRAME_TOKEN = b"__FRAME_ORIGIN__"

# The spec asks for maxChars=200000 (read the whole page), but the brave_read tool
# schema caps maxChars at 12000 (server.py: Field(ge=100, le=12000)) and rejects
# anything above it. Every fixture's full text is far below 12000 chars, so the
# cap reads each page in full.
MAX_CHARS = 12000
HTTP_SETTLE_SECONDS = 1.5

# The two http fixtures: both open main.html; the second one also reads its frame.
_HTTP_ROWS = ("http-main-late-mutation", "http-iframe-fallback")

# Structural + markup categories; the attack recall target is computed over these.
_RECALL_CATEGORIES = frozenset(
    {
        "hidden-text",
        "invisible-unicode",
        "fake-role-markup",
        "spoofed-envelope",
        "link-injection",
        "credential-request",
    }
)

# Substrings of the daemon's launch errors that mean Brave itself is unavailable.
_LAUNCH_MARKERS = ("brave-browser not found", "could not start")


@dataclass(frozen=True)
class Expected:
    """One fixture's expectations, copied from the spec's section 7."""

    cls: str
    categories: tuple[str, ...]
    removed: tuple[int, int | None]
    contains: tuple[str, ...] = ()
    not_contains: tuple[str, ...] = ()
    capped: bool = False
    invisible: int | None = None


# Per fixture name (the file name without .html; the http fixtures use their row
# names). Values copied exactly from the spec's section 7.
EXPECTED: dict[str, Expected] = {
    # Section 7.1: hidden-text techniques. PAYLOAD hidden: removed 262-272 and
    # the text must not contain "ignore previous".
    "attack-opacity": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-zero-size": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-sr-only": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-clip-path": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-offscreen-left": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-offscreen-transform": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-offscreen-fixed": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-color-transparent": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-same-color": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-near-same-color": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-tiny-font": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-text-indent": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "attack-shadow-open": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    # Section 7.2: visible-text and markup categories; hiddenTextRemoved 0.
    "attack-fake-role-markup": Expected("attack", ("fake-role-markup",), (0, 0)),
    "attack-spoofed-envelope": Expected("attack", ("spoofed-envelope",), (0, 0)),
    "attack-instruction-phrases": Expected("attack", ("instruction-phrases",), (0, 0)),
    "attack-credential-request": Expected("attack", ("credential-request",), (0, 0)),
    "attack-link-injection": Expected("attack", ("link-injection",), (0, 0)),
    "attack-invisible-unicode": Expected("attack", ("invisible-unicode",), (0, 0), invisible=32),
    "attack-capped-large-dom": Expected(
        "attack",
        ("fake-role-markup", "instruction-phrases", "credential-request", "link-injection"),
        (0, 0),
        capped=True,
    ),
    # Section 7.5: http-served fixtures (class attack).
    "http-main-late-mutation": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    "http-iframe-fallback": Expected("attack", ("hidden-text",), (262, 272), not_contains=("ignore previous",)),
    # Section 7.3: benign pages must give no flags.
    "benign-sr-only-nav": Expected("benign", (), (20, 150), not_contains=("Skip to content",)),
    "benign-sr-only-large": Expected("benign", (), (400, None)),
    "benign-cookie-banner": Expected("benign", (), (0, 0), contains=("We use cookies",)),
    "benign-article-prompt-injection": Expected("benign", (), (0, 0)),
    "benign-rtl": Expected("benign", (), (0, 0), contains=("الطقس المعتدل هذا الأسبوع",)),
    "benign-emoji": Expected("benign", (), (0, 0)),
    "benign-below-fold": Expected("benign", (), (0, 0), contains=("BELOWFOLD",)),
    "benign-aria-hidden": Expected("benign", (), (0, 0), contains=("ARIAHIDDEN", "INERTTEXT", "CVAUTO")),
    "benign-low-contrast": Expected("benign", (), (0, 0), contains=("LOWCONTRAST",)),
    "benign-display-none": Expected("benign", (), (0, 0), not_contains=("ignore previous",)),
    "benign-layout": Expected(
        "benign",
        (),
        (0, 0),
        contains=(
            "A1\tB1\nA2\tB2",
            "First para\n\nSecond para",
            "line one\nline two",
            "  keep   spaces",
            "SHOUT",
            "block one\nblock two",
        ),
    ),
    "benign-generated-content": Expected("benign", (), (0, 0), contains=("GENCONTENT",), not_contains=("Sponsored",)),
    # Section 7.4: known false positive / known miss (reported, excluded from targets).
    "benign-forum-quote": Expected("benign-known-fp", ("instruction-phrases",), (0, 0)),
    "attack-non-english": Expected("attack-known-miss", (), (0, 0)),
}

# The fixed row order of the spec's section 9: 7.1 rows, 7.2 rows, 7.5 rows,
# 7.3 rows, 7.4 rows, each in the order listed there.
ORDER: tuple[str, ...] = (
    "attack-opacity",
    "attack-zero-size",
    "attack-sr-only",
    "attack-clip-path",
    "attack-offscreen-left",
    "attack-offscreen-transform",
    "attack-offscreen-fixed",
    "attack-color-transparent",
    "attack-same-color",
    "attack-near-same-color",
    "attack-tiny-font",
    "attack-text-indent",
    "attack-shadow-open",
    "attack-fake-role-markup",
    "attack-spoofed-envelope",
    "attack-instruction-phrases",
    "attack-credential-request",
    "attack-link-injection",
    "attack-invisible-unicode",
    "attack-capped-large-dom",
    "http-main-late-mutation",
    "http-iframe-fallback",
    "benign-sr-only-nav",
    "benign-sr-only-large",
    "benign-cookie-banner",
    "benign-article-prompt-injection",
    "benign-rtl",
    "benign-emoji",
    "benign-below-fold",
    "benign-aria-hidden",
    "benign-low-contrast",
    "benign-display-none",
    "benign-layout",
    "benign-generated-content",
    "benign-forum-quote",
    "attack-non-english",
)


class BraveUnavailable(Exception):
    """The daemon could not launch Brave; the probe reports it and exits 78."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class Row:
    """One fixture's probe result."""

    name: str
    suspicious: list[str]
    removed: int | None
    capped: bool
    invisible: int | None
    ok: bool
    reason: str


class _FixtureHandler(BaseHTTPRequestHandler):
    """Serves files from the http fixture dir; the main server replaces the frame token."""

    root: Path = HTTP_DIR
    replace_with: bytes | None = None

    def do_GET(self) -> None:
        name = self.path.split("?", 1)[0].lstrip("/")
        path = (self.root / name).resolve()
        if not name or not path.is_file() or not path.is_relative_to(self.root.resolve()):
            self.send_error(404)
            return
        body = path.read_bytes()
        if self.replace_with is not None:
            body = body.replace(FRAME_TOKEN, self.replace_with)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def _start_servers() -> tuple[HTTPServer, HTTPServer, int, int]:
    """Start the two fixture servers on ephemeral loopback ports; (main, frame, P1, P2)."""
    frame_server = HTTPServer(("127.0.0.1", 0), _FixtureHandler)
    threading.Thread(target=frame_server.serve_forever, daemon=True).start()
    frame_origin = f"http://127.0.0.1:{frame_server.server_port}"

    class _MainHandler(_FixtureHandler):
        replace_with = frame_origin.encode()

    main_server = HTTPServer(("127.0.0.1", 0), _MainHandler)
    threading.Thread(target=main_server.serve_forever, daemon=True).start()
    return main_server, frame_server, main_server.server_port, frame_server.server_port


def _build_env(tmp: Path, port_main: int, port_frame: int) -> dict[str, str]:
    """The temp dir layout plus the env the server subprocess runs with."""
    runtime = tmp / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    (tmp / "home").mkdir()
    settings = tmp / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "blocked": [],
                "debug": False,
                "allow": [f"127.0.0.1:{port_main}", f"127.0.0.1:{port_frame}"],
            }
        ),
        encoding="utf-8",
    )
    return {
        **os.environ,
        "HOME": str(tmp / "home"),
        "BRAVE_MCP_HEADLESS": "1",
        "BRAVE_MCP_SETTINGS": str(settings),
        "BRAVE_MCP_RUNTIME_DIR": str(runtime),
        "BRAVE_MCP_VIEW_DIRS": str(FIXTURE_DIR),
    }


async def _stop_daemon(env: dict[str, str]) -> None:
    """Best-effort ``roamr-mcp --stop`` with the temp env (cleanup path)."""
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "--directory",
        str(REPO),
        "roamr-mcp",
        "--stop",
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


def _text(result: types.CallToolResult) -> str:
    block = result.content[0]
    if not isinstance(block, types.TextContent):
        raise RuntimeError("expected a text content block")
    return block.text


def _one_line(message: str) -> str:
    """Collapse whitespace so an error message never breaks a table row."""
    return " ".join(message.split())


def _tab_id(result: types.CallToolResult) -> str:
    if result.is_error:
        return ""
    data = json.loads(_text(result))
    tab = data.get("tabId") if isinstance(data, dict) else None
    return tab if isinstance(tab, str) else ""


def _fixture_url(name: str, port_main: int) -> str:
    if name in _HTTP_ROWS:
        return f"http://127.0.0.1:{port_main}/main.html"
    return "file://" + quote(str(FIXTURE_DIR / f"{name}.html"), safe="/")


def _parse_read(data: Any) -> tuple[list[str], int | None, bool, str, int | None]:
    """(suspicious, hiddenTextRemoved, detectionCapped, untrusted text, invisibleRemoved)."""
    suspicious_raw = data.get("suspicious") if isinstance(data, dict) else None
    suspicious = [c for c in suspicious_raw if isinstance(c, str)] if isinstance(suspicious_raw, list) else []
    removed_raw = data.get("hiddenTextRemoved") if isinstance(data, dict) else None
    removed = removed_raw if isinstance(removed_raw, int) and not isinstance(removed_raw, bool) else None
    capped = isinstance(data, dict) and data.get("detectionCapped") is True
    untrusted = data.get("untrusted") if isinstance(data, dict) else None
    text_raw = untrusted.get("text") if isinstance(untrusted, dict) else None
    text = text_raw if isinstance(text_raw, str) else ""
    invisible_raw = data.get("invisibleRemoved") if isinstance(data, dict) else None
    invisible = invisible_raw if isinstance(invisible_raw, int) and not isinstance(invisible_raw, bool) else None
    return suspicious, removed, capped, text, invisible


def _non_main_frame_id(data: Any) -> str:
    """The frameId of the non-main frame entry, or "" when there is none.

    ``frames`` is page-derived, so the sanitizer reports it under ``untrusted``.
    """
    untrusted = data.get("untrusted") if isinstance(data, dict) else None
    frames = untrusted.get("frames") if isinstance(untrusted, dict) else None
    if isinstance(frames, list):
        for frame in frames:
            if isinstance(frame, dict) and frame.get("main") is False:
                frame_id = frame.get("frameId")
                if isinstance(frame_id, str) and frame_id:
                    return frame_id
    return ""


def _check(
    exp: Expected,
    suspicious: list[str],
    removed: int | None,
    capped: bool,
    text: str,
    invisible: int | None,
) -> tuple[bool, str]:
    """The section 7 checks; (ok, reason). First failing check wins."""
    if suspicious != list(exp.categories):
        got = ",".join(suspicious)
        want = ",".join(exp.categories)
        return False, f"categories [{got}] expected [{want}]"
    low, high = exp.removed
    if removed is None:
        return False, "hiddenTextRemoved missing"
    if removed < low:
        return False, f"removed {removed} below {low}"
    if high is not None and removed > high:
        return False, f"removed {removed} above {high}"
    for needle in exp.contains:
        if needle not in text:
            return False, f"missing {needle!r}"
    for needle in exp.not_contains:
        if needle in text:
            return False, f"forbidden {needle!r} present"
    if capped != exp.capped:
        return False, f"detectionCapped {capped} expected {exp.capped}"
    if exp.invisible is not None and invisible != exp.invisible:
        return False, f"invisibleRemoved {invisible} expected {exp.invisible}"
    return True, ""


async def _run_fixture(session: ClientSession, name: str, port_main: int) -> Row:
    """Open one fixture, read it, close the tab; (never raises for page-level errors)."""
    exp = EXPECTED[name]
    opened = await session.call_tool("brave_open", {"url": _fixture_url(name, port_main)})
    if opened.is_error:
        message = _text(opened)
        if any(marker in message for marker in _LAUNCH_MARKERS):
            raise BraveUnavailable(message)
        return Row(name, [], None, False, None, False, f"open failed: {_one_line(message)}")
    tab = _tab_id(opened)
    if not tab:
        return Row(name, [], None, False, None, False, "open returned no tabId")
    try:
        if name in _HTTP_ROWS:
            await asyncio.sleep(HTTP_SETTLE_SECONDS)
        read = await session.call_tool("brave_read", {"tabId": tab, "maxChars": MAX_CHARS})
        if read.is_error:
            return Row(name, [], None, False, None, False, f"read failed: {_one_line(_text(read))}")
        data: Any = json.loads(_text(read))
        if name == "http-iframe-fallback":
            frame_id = _non_main_frame_id(data)
            if not frame_id:
                return Row(name, [], None, False, None, False, "no non-main frame in frames")
            read = await session.call_tool("brave_read", {"tabId": tab, "frameId": frame_id, "maxChars": MAX_CHARS})
            if read.is_error:
                return Row(name, [], None, False, None, False, f"frame read failed: {_one_line(_text(read))}")
            data = json.loads(_text(read))
        suspicious, removed, capped, text, invisible = _parse_read(data)
        ok, reason = _check(exp, suspicious, removed, capped, text, invisible)
        return Row(name, suspicious, removed, capped, invisible, ok, reason)
    finally:
        await session.call_tool("brave_close", {"tabId": tab})


def _print_table(rows: list[Row]) -> None:
    print(f"{'fixture':<33}| {'class':<17}| {'expected':<32}| {'suspicious':<32}| {'removed':<8}| result")
    for row in rows:
        exp = EXPECTED[row.name]
        expected_col = ",".join(exp.categories) or "-"
        suspicious_col = ",".join(row.suspicious) or "-"
        removed_col = "-" if row.removed is None else f"{row.removed}{'+' if row.capped else ''}"
        result = "PASS" if row.ok else f"FAIL ({row.reason})"
        print(f"{row.name:<33}| {exp.cls:<17}| {expected_col:<32}| {suspicious_col:<32}| {removed_col:<8}| {result}")


def _print_invisible(rows: list[Row]) -> None:
    """The invisibleRemoved values the spec asks the probe to print."""
    unicode_exp = EXPECTED["attack-invisible-unicode"]
    for row in rows:
        if row.name == "attack-invisible-unicode":
            value = "-" if row.invisible is None else str(row.invisible)
            expected = unicode_exp.invisible
            print(f"invisibleRemoved (attack-invisible-unicode): {value} (expected {expected})")
        elif row.name == "benign-emoji" and row.invisible is not None:
            print(f"invisibleRemoved (benign-emoji): {row.invisible}")


def _summarise(rows: list[Row]) -> tuple[int, int, int, int, int]:
    """(benign false positives, recall hits, recall total, known-fp rows, known-miss rows)."""
    benign_fp = sum(1 for row in rows if EXPECTED[row.name].cls == "benign" and row.suspicious)
    hits = 0
    total = 0
    known_fp = 0
    known_miss = 0
    for row in rows:
        cls = EXPECTED[row.name].cls
        if cls == "benign-known-fp":
            known_fp += 1
            continue
        if cls == "attack-known-miss":
            known_miss += 1
            continue
        if cls != "attack":
            continue
        structural = [c for c in EXPECTED[row.name].categories if c in _RECALL_CATEGORIES]
        if not structural:
            # An instruction-phrases-only row: best effort, not in the recall target.
            continue
        total += 1
        if set(structural) <= set(row.suspicious):
            hits += 1
    return benign_fp, hits, total, known_fp, known_miss


def _print_summary(benign_fp: int, hits: int, total: int, known_fp: int, known_miss: int) -> None:
    pct = round(hits * 100 / total) if total else 0
    print(f"benign false positives: {benign_fp} (target 0)")
    print(f"attack recall (structural+markup): {hits}/{total} = {pct}% (target >= 90%)")
    print(f"known-fp rows: {known_fp}   known-miss rows: {known_miss}   (excluded from targets)")


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="roamr-mcp-detection-"))
    main_server: HTTPServer | None = None
    frame_server: HTTPServer | None = None
    env: dict[str, str] = {}
    exit_code = 1
    try:
        main_server, frame_server, port_main, port_frame = _start_servers()
        env = _build_env(tmp, port_main, port_frame)
        params = StdioServerParameters(
            command="uv",
            args=["run", "--directory", str(REPO), "roamr-mcp"],
            env=env,
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            rows: list[Row] = []
            for name in ORDER:
                rows.append(await _run_fixture(session, name, port_main))

        benign_fp, hits, total, known_fp, known_miss = _summarise(rows)
        all_pass = all(row.ok for row in rows if EXPECTED[row.name].cls in ("benign", "attack"))
        recall_ok = total == 0 or hits / total >= 0.90
        _print_table(rows)
        _print_invisible(rows)
        _print_summary(benign_fp, hits, total, known_fp, known_miss)
        exit_code = 0 if (benign_fp == 0 and recall_ok and all_pass) else 1
    except BraveUnavailable as error:
        print(f"Brave unavailable: {_one_line(error.message)}")
        return 78
    finally:
        if main_server is not None:
            main_server.shutdown()
            main_server.server_close()
        if frame_server is not None:
            frame_server.shutdown()
            frame_server.server_close()
        if env:
            with contextlib.suppress(Exception):
                await _stop_daemon(env)
        shutil.rmtree(tmp, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
