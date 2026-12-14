"""Supervised visible hand-off run (release check; a human takes part).

Run by a person on a machine with a real display:

    uv run python scripts/handoff_supervised.py

It starts a private visible Roamr daemon on the person's own ``$DISPLAY`` (private runtime
dir, settings, audit log and HOME under /tmp/opencode), serves a disposable local fixture
through the file view, and starts a hand-off for it. It probes a sibling while waiting, then
prints the hand-off id and the exact command to run in a second terminal. The person reads
the completion code from the hand-off window and types it into that command's hidden prompt
(``roamr-mcp done``).

The script never reads, decodes, prints or stores the completion code, and never types
anything for the person. It then checks, and prints a code-free PASS/FAIL verdict:

* the hand-off was adopted (status done, new tab id) and the adopted tab is usable;
* the fixture's cookie, localStorage, IndexedDB, Cache Storage and popup marker survived adoption;
* sibling agent tabs see none of that state, before and after adoption, with target positive controls;
* the fixture popup was seen open by the target page and its handle reports closed after adoption;
* the sibling's attempt to reach the hand-off page's named window gets its own fresh window.

Nothing is captured: no screenshots, no tool output is printed, no files are kept. Real
accounts must not be used; the fixture is a local page. Times out after ten minutes (FAIL).

Independent of the other smoke scripts; imports only the standard library and ``mcp``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent
# Temporary files live here only.
_TMP_ROOT = Path("/tmp/opencode")  # noqa: S108 - the only temp location this project allows
_HANDOFF_MINUTES = 10
_WAIT_SECONDS = _HANDOFF_MINUTES * 60 - 10  # give up before the hand-off itself expires
_POLL_SECONDS = 2.0
_READ_ATTEMPTS = 5
_READ_RETRY_SECONDS = 1.0

_CHANNELS = (
    ("cookie", "cookie"),
    ("ls", "localStorage"),
    ("idb", "IndexedDB"),
    ("cache", "Cache Storage"),
    ("popup", "popup marker"),
    ("named", "named window"),
)

# The file view serves https://local.roamr-mcp.invalid/<path>: a real https origin, so cookies
# and storage use the same origin on all three fixture pages.
# A popup opened by URL is refused by the file-view initiator gate (its
# initial frame is not on the virtual origin), so the popup is about:blank written by the opener.
_FIXTURE_START = """<!doctype html><meta charset=utf-8><title>Roamr supervised fixture</title>
<body><p id=r>Fixture pending</p><script>
const marker = 'synthetic';
const namedWindow = 'roamr-ho-named';
const attrs = '; Path=/; Max-Age=3600; Secure; SameSite=Lax';
const cacheKey = '/roamr-supervised-cache-entry';
const cookieValue = key => document.cookie.split('; ').find(pair => pair.startsWith(key + '='))
  ?.slice(key.length + 1);
function presence(value, missing) {
  return value === missing ? 'absent' : value === marker ? 'present' : 'error';
}
async function probe(operation) {
  try { return await operation(); } catch { return 'error'; }
}
function openDb() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('roamr-supervised', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('markers');
    request.onerror = request.onblocked = reject;
    request.onsuccess = () => resolve(request.result);
  });
}
function dbRecord(db, write) {
  return new Promise((resolve, reject) => {
    const txn = db.transaction('markers', write ? 'readwrite' : 'readonly');
    const store = txn.objectStore('markers');
    const request = write ? store.put(marker, 'target') : store.get('target');
    txn.onabort = txn.onerror = reject;
    txn.oncomplete = () => resolve(request.result);
  });
}
async function storage(write, sibling) {
  const cookie = probe(() => {
    if (write) document.cookie = 'roamr_ho=' + marker + attrs;
    if (sibling) {
      // A disabled cookie setter can fail silently; prove this context can read cookies.
      document.cookie = 'roamr_ho_probe=' + marker + attrs;
      if (cookieValue('roamr_ho_probe') !== marker) return 'error';
    }
    return presence(cookieValue('roamr_ho'), undefined);
  });
  const ls = probe(() => {
    if (write) localStorage.setItem('roamr_ho', marker);
    return presence(localStorage.getItem('roamr_ho'), null);
  });
  const idb = probe(async () => {
    const db = await openDb();
    try {
      if (write) await dbRecord(db, true);
      return presence(await dbRecord(db, false), undefined);
    } finally { db.close(); }
  });
  const cache = probe(async () => {
    if (write) {
      const targetCache = await caches.open('roamr-supervised');
      await targetCache.put(cacheKey, new Response(marker));
    }
    const entry = await caches.match(cacheKey, {cacheName: 'roamr-supervised'});
    return entry === undefined ? 'absent' : presence(await entry.text(), undefined);
  });
  const popup = probe(() => presence(localStorage.getItem('roamr_popup'), null));
  const values = await Promise.all([cookie, ls, idb, cache, popup]);
  return Object.fromEntries(['cookie', 'ls', 'idb', 'cache', 'popup'].map((key, i) => [key, values[i]]));
}
function markNamed() {
  const named = window.open('about:blank', namedWindow);
  if (!named || named.closed) return 'error';
  named.__roamr = marker;
  const reused = window.open('', namedWindow);
  return reused === named && !reused.closed && reused.__roamr === marker ? 'present' : 'error';
}
function render(role, fields) {
  document.getElementById('r').textContent =
    role + ' ' + Object.entries(fields).map(([key, value]) => key + '=' + value).join(' ');
}
"""

_TARGET_HTML = (
    _FIXTURE_START
    + """
(async () => {
  const named = await probe(markNamed);
  let popup = null;
  const opened = await probe(() => {
    popup = window.open('about:blank', '_blank');
    if (!popup || popup.closed) return 'error';
    popup.document.write('<title>Roamr popup fixture</title>POPUP');
    popup.localStorage.setItem('roamr_popup', marker);
    return presence(popup.localStorage.getItem('roamr_popup'), null);
  });
  const fields = await storage(true, false);
  if (opened !== 'present') fields.popup = 'error';
  // Timestamp the completed controls so a sibling read that raced setup cannot pass.
  const ready = Date.now();
  const seen = opened === 'present' && !popup.closed ? 'yes' : 'no';
  const tick = () => render('TARGET', {...fields, named, ready, seen,
    handle: !popup ? 'missing' : popup.closed ? 'closed' : 'open'});
  tick();
  setInterval(tick, 250);
})();
</script></body>
"""
)

_ADOPTED_HTML = (
    _FIXTURE_START
    + """
(async () => {
  // Re-arm the named-window control for the sibling probe after adoption closed the original.
  const named = await probe(markNamed);
  render('ADOPTED', {...await storage(false, false), named});
})();
</script></body>
"""
)

_SIBLING_HTML = (
    _FIXTURE_START
    + """
(async () => {
  const started = Date.now();
  const named = await probe(() => {
    const popup = window.open('', namedWindow);
    if (!popup || popup.closed) return 'error';
    if (popup.__roamr !== undefined || popup.opener !== window) return 'present';
    popup.close();
    return popup.closed ? 'absent' : 'error';
  });
  render('SIBLING', {...await storage(false, true), named, started});
})();
</script></body>
"""
)


def _ordered_controls(target: dict[str, str], sibling: dict[str, str]) -> bool:
    ready, started = target.get("ready", ""), sibling.get("started", "")
    return all(value.isascii() and value.isdecimal() and 0 < len(value) <= 16 for value in (ready, started)) and (
        0 < int(ready) < int(started)
    )


def _flatten(text: str) -> Any:
    """Decode a tool result's JSON, flattening the ``untrusted`` envelope (trusted keys win)."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("untrusted"), dict):
        return data
    untrusted = data.pop("untrusted")
    if isinstance(untrusted.get("tabs"), list):
        return untrusted["tabs"]
    return {**untrusted, **data}


def _failure_kinds(error: BaseException) -> set[str]:
    """Allowlisted leaf labels only, never exception text or traceback."""
    if isinstance(error, BaseExceptionGroup):
        return {kind for child in error.exceptions for kind in _failure_kinds(child)}
    for known in (AttributeError, IndexError, OSError, RuntimeError, TimeoutError, TypeError, ValueError):
        if type(error) is known:
            return {known.__name__}
    return {"other"}


class _Verdict:
    """Code-free PASS/FAIL lines; every label is a fixed string."""

    def __init__(self) -> None:
        self.failed = False
        self.phase = "preflight"

    def check(self, label: str, ok: bool) -> bool:
        print(f"{'PASS' if ok else 'FAIL'}: {label}", flush=True)
        if not ok:
            self.failed = True
        return ok


def _pid_alive(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    after = raw.decode("utf-8", "replace").rsplit(")", 1)
    state = after[1].split() if len(after) > 1 else []
    return bool(state) and state[0] not in ("Z", "X")


def _is_our_daemon(pid: int) -> bool:
    """True if /proc/<pid>/cmdline identifies a roamr_mcp bridge daemon."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    parts = [part for part in raw.split(b"\0") if part]
    return any(b"roamr_mcp" in part for part in parts) and any(b"--bridge" in part for part in parts)


def _descendants(root_pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (Path(entry, "stat").read_bytes().decode("utf-8", "replace").rsplit(")", 1)[1]).split()
            children.setdefault(int(fields[1]), []).append(int(entry.name))
        except (OSError, IndexError, ValueError):
            continue
    found: set[int] = set()
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


async def _stop_daemon(pid: int) -> bool:
    """Stop the private daemon and everything under it; True when nothing is left running."""
    if not _is_our_daemon(pid):
        return True
    below = _descendants(pid)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGTERM)
    for _ in range(50):
        if not _pid_alive(pid):
            break
        await asyncio.sleep(0.1)
    if _pid_alive(pid) and _is_our_daemon(pid):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
    await asyncio.sleep(1.0)
    left = [p for p in below if _pid_alive(p)]
    for p in left:
        with contextlib.suppress(ProcessLookupError):
            os.kill(p, signal.SIGKILL)
    return not left and not _pid_alive(pid)


async def _run_cli(env: dict[str, str], *args: str) -> int:
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "--directory",
        str(REPO),
        "roamr-mcp",
        *args,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait()


def _make_tmp() -> Path:
    """A private temp tree under /tmp/opencode (0700)."""
    _TMP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="roamr-handoff-supervised-", dir=_TMP_ROOT))


def _open_devnull() -> TextIO:
    return Path(os.devnull).open("w", encoding="utf-8")


def _build_env(tmp: Path, view: Path, real_home: Path) -> dict[str, str]:
    """Private daemon environment: everything it writes goes under ``tmp``; the display is the person's own."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("BRAVE_MCP_")}
    env.update(
        HOME=str(tmp / "home"),
        BRAVE_MCP_HEADLESS="0",
        BRAVE_MCP_SETTINGS=str(tmp / "settings.json"),
        BRAVE_MCP_RUNTIME_DIR=str(tmp / "runtime"),
        BRAVE_MCP_AUDIT=str(tmp / "audit.log"),
        BRAVE_MCP_SCREENSHOT_DIRS=str(tmp / "screenshots"),
        BRAVE_MCP_UPLOAD_DIR=str(tmp / "uploads"),
        BRAVE_MCP_VIEW_DIRS=str(view),
    )
    # A private HOME hides ~/.Xauthority; point at the real file (read by the X client only).
    if "XAUTHORITY" not in env and (real_home / ".Xauthority").is_file():
        env["XAUTHORITY"] = str(real_home / ".Xauthority")
    return env


async def _run(verdict: _Verdict) -> None:
    real_home = Path.home()
    if not os.environ.get("DISPLAY"):
        verdict.check("a real display is available ($DISPLAY is set)", False)
        return
    if shutil.which("uv") is None or (shutil.which("brave-browser") is None and not os.environ.get("BRAVE_BIN")):
        verdict.check("uv and brave-browser are available", False)
        return
    tmp = _make_tmp()
    daemon_pid: int | None = None
    try:
        view = tmp / "view"
        for name in ("home", "view", "screenshots", "uploads"):
            (tmp / name).mkdir(mode=0o700)
        (tmp / "runtime").mkdir(mode=0o700)
        (tmp / "settings.json").write_text(
            json.dumps({"blocked": [], "debug": False, "protection": "standard"}), encoding="utf-8"
        )
        (view / "target.html").write_text(_TARGET_HTML, encoding="utf-8")
        (view / "adopted.html").write_text(_ADOPTED_HTML, encoding="utf-8")
        (view / "sibling.html").write_text(_SIBLING_HTML, encoding="utf-8")
        target_url = "file://" + quote(str(view / "target.html"), safe="/")
        adopted_url = "file://" + quote(str(view / "adopted.html"), safe="/")
        sibling_url = "file://" + quote(str(view / "sibling.html"), safe="/")
        env = _build_env(tmp, view, real_home)

        verdict.phase = "enable audit"
        verdict.check("private audit log enabled", await _run_cli(env, "audit", "on") == 0)

        verdict.phase = "start private visible daemon"
        params = StdioServerParameters(command="uv", args=["run", "--directory", str(REPO), "roamr-mcp"], env=env)
        with _open_devnull() as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                await session.initialize()

                async def call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
                    result = await session.call_tool(name, args)
                    block = result.content[0] if result.content else None
                    return bool(result.is_error), block.text if isinstance(block, types.TextContent) else ""

                def obj(text: str) -> dict[str, Any]:
                    try:
                        data = _flatten(text)
                    except ValueError:
                        return {}
                    return data if isinstance(data, dict) else {}

                async def tab_count() -> int:
                    error, text = await call("brave_tabs", {})
                    try:
                        data = _flatten(text)
                    except ValueError:
                        return -1
                    return len(data) if not error and isinstance(data, list) else -1

                async def open_tab(url: str) -> str:
                    error, text = await call("brave_open", {"url": url})
                    tab = obj(text).get("tabId")
                    return tab if not error and isinstance(tab, str) else ""

                async def read_marker(tab_id: str, role: str, *, closed: bool = False) -> dict[str, str]:
                    """Read only the expected fixture's completed status line."""
                    fields: dict[str, str] = {}
                    for _ in range(_READ_ATTEMPTS):
                        error, raw = await call("brave_read", {"tabId": tab_id})
                        text = None if error else obj(raw).get("text")
                        if isinstance(text, str):
                            prefix, _, line = text.strip().partition(" ")
                            parts = line.split()
                            if prefix == role and all(part.count("=") == 1 for part in parts):
                                candidate = {key: value for key, _, value in (part.partition("=") for part in parts)}
                                if len(candidate) == len(parts) and all(key in candidate for key, _ in _CHANNELS):
                                    fields = candidate
                                    if not closed or fields.get("handle") == "closed":
                                        break
                        await asyncio.sleep(_READ_RETRY_SECONDS)
                    return fields

                async def probe_sibling() -> dict[str, str]:
                    tab = await open_tab(sibling_url)
                    if not tab:
                        return {}
                    fields = await read_marker(tab, "SIBLING")
                    error, _ = await call("brave_close", {"tabId": tab})
                    return {} if error else fields

                async def status(handoff_id: str) -> dict[str, Any]:
                    error, text = await call("brave_handoff", {"action": "status", "handoffId": handoff_id})
                    return {} if error else obj(text)

                _, text = await call("brave_status", {})
                raw_pid = obj(text).get("daemonPid")
                daemon_pid = raw_pid if isinstance(raw_pid, int) else None
                baseline = await tab_count()

                verdict.phase = "start hand-off"
                error, text = await call(
                    "brave_handoff",
                    {
                        "action": "start",
                        "reason": "supervised fixture check",
                        "url": target_url,
                        "timeoutMinutes": _HANDOFF_MINUTES,
                    },
                )
                started = obj(text)
                handoff_id = started.get("handoffId")
                if error or started.get("status") != "waiting" or not isinstance(handoff_id, str):
                    verdict.check("hand-off started and is waiting", False)
                    return
                verdict.check("hand-off started and is waiting", True)
                deadline = time.monotonic() + _WAIT_SECONDS

                verdict.phase = "probe sibling before adoption"
                await asyncio.sleep(2.0)  # let the fixture finish its target write/read controls
                before = await probe_sibling()
                # Do not accept an absence until the hidden target's controls can be read after adoption.
                probe_ok = verdict.check("pre-adoption sibling probe completed", bool(before))
                hidden_ok = verdict.check(
                    "hand-off pages are hidden from tools while waiting",
                    baseline >= 0 and await tab_count() == baseline,
                )
                for key, label in _CHANNELS:
                    if before.get(key) != "absent":
                        verdict.check(f"pre-adoption sibling probe: {label}", False)
                        probe_ok = False
                waiting = (await status(handoff_id)).get("status") == "waiting"
                waiting_ok = verdict.check(
                    "hand-off still waiting after the sibling probe", waiting and time.monotonic() < deadline
                )
                if not (probe_ok and waiting_ok and hidden_ok):
                    await call("brave_handoff", {"action": "cancel", "handoffId": handoff_id})
                    return

                command = (
                    f"BRAVE_MCP_RUNTIME_DIR={shlex.quote(str(tmp / 'runtime'))} "
                    f"uv run --directory {shlex.quote(str(REPO))} roamr-mcp done {shlex.quote(handoff_id)}"
                )
                print(f"handoffId: {handoff_id}", flush=True)
                print(f"command: {command}", flush=True)
                print("Waiting for the person to complete the hand-off in the second terminal.", flush=True)

                verdict.phase = "wait for the person"
                current: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    current = await status(handoff_id)
                    if current.get("status") != "waiting":
                        break
                    await asyncio.sleep(_POLL_SECONDS)
                adopted = current.get("tabId")
                if current.get("status") != "done" or not isinstance(adopted, str):
                    verdict.check(
                        "hand-off completed by the person in time",
                        False,
                    )
                    await call("brave_handoff", {"action": "cancel", "handoffId": handoff_id})
                    return
                verdict.check("hand-off completed by the person in time", True)
                verdict.check("status done returns a tab id", True)

                verdict.phase = "verify adopted tab"
                target = await read_marker(adopted, "TARGET", closed=True)
                verdict.check("adopted target tab is usable", bool(target))
                seen = verdict.check("popup was open before adoption", target.get("seen") == "yes")
                verdict.check(
                    "popup handle reports closed after adoption (w.closed)", seen and target.get("handle") == "closed"
                )
                ordered = verdict.check(
                    "target controls completed before the sibling probe", _ordered_controls(target, before)
                )
                for key, label in _CHANNELS:
                    control = verdict.check(f"target write/read control: {label}", target.get(key) == "present")
                    verdict.check(
                        f"pre-adoption sibling isolation: {label}", ordered and control and before.get(key) == "absent"
                    )
                verdict.check(
                    "extra: tab list holds only the adopted tab",
                    baseline >= 0 and await tab_count() == baseline + 1,
                )
                error, _ = await call("brave_navigate", {"tabId": adopted, "url": adopted_url})
                moved = await read_marker(adopted, "ADOPTED") if not error else {}

                verdict.phase = "probe sibling after adoption"
                after = await probe_sibling()
                for key, label in _CHANNELS:
                    control_label = "adopted write/read control" if key == "named" else "adopted state retained"
                    control = verdict.check(f"{control_label}: {label}", moved.get(key) == "present")
                    verdict.check(
                        f"post-adoption sibling reuse isolation: {label}",
                        target.get(key) == "present" and control and after.get(key) == "absent",
                    )
                await call("brave_close", {"tabId": adopted})
    finally:  # the daemon outlives the MCP client: stop it here
        if daemon_pid is not None:
            verdict.check("private daemon and browser stopped cleanly", await _stop_daemon(daemon_pid))
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    verdict = _Verdict()
    try:
        asyncio.run(_run(verdict))
    except KeyboardInterrupt:
        verdict.check("run was not interrupted", False)
    except Exception as error:
        verdict.check(
            f"run finished without an error ({verdict.phase}: {', '.join(sorted(_failure_kinds(error)))})", False
        )
    print("RESULT: FAIL" if verdict.failed else "RESULT: PASS", flush=True)
    return 1 if verdict.failed else 0


if __name__ == "__main__":
    sys.exit(main())
