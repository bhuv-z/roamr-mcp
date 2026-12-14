"""The opt-in tool-call audit log: one JSON line per call, never page content.

This is NOT the screenshot ``_audit`` PNG folder; it records call metadata when
``Settings.audit`` is on: time, session, tool, origin (scheme://host:port only),
outcome (``ok``/``error``/``refused``) and detection categories. Argument values,
typed text, expressions and page content never reach the log. Human hand-offs log
tool ``handoff`` with outcome ``start``/``done``/``cancel``/``expire`` and the origin only.
"""

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Rotate at 10 MiB; a single backup (``.1``) is kept and overwritten.
_MAX_BYTES = 10 * 1024 * 1024

_WARNED = False


def audit_path() -> Path:
    """The audit log file: ``BRAVE_MCP_AUDIT`` when set, else the XDG state home."""
    env = os.environ.get("BRAVE_MCP_AUDIT")
    if env:
        return Path(env)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "roamr-mcp" / "audit.log"


def _warn_once() -> None:
    """One stderr warning per process; audit failures never interrupt a tool call."""
    global _WARNED
    if _WARNED:
        return
    _WARNED = True
    print("roamr-mcp: audit log write failed", file=sys.stderr)


def write_audit(
    *, tool: str, session: str, origin: str | None, search: bool, outcome: str, suspicious: list[str]
) -> None:
    """Append one JSON line; never raises (any exception prints one stderr warning)."""
    entry: dict[str, Any] = {
        "time": datetime.now(UTC).isoformat(),
        "session": str(session),
        "tool": str(tool),
        "outcome": outcome,
    }
    if origin:
        entry["origin"] = origin
    if search:
        entry["search"] = True
    if suspicious:
        entry["suspicious"] = suspicious
    line = json.dumps(entry) + "\n"
    try:
        path = audit_path()
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if path.exists() and path.lstat().st_size >= _MAX_BYTES:
            path.replace(path.with_name(path.name + ".1"))
        # O_NOFOLLOW refuses a symlink at the path; Path.open() cannot express it.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        _warn_once()
