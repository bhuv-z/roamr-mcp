"""Tests for roamr_mcp.audit_log (the opt-in tool-call audit log).

``BRAVE_MCP_AUDIT`` always points at a ``tmp_path`` location; the real state folder
is never touched.
"""

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from roamr_mcp import audit_log


@pytest.fixture
def audit_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "audit.log"
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(path))
    return path


# --- audit_path ----------------------------------------------------------------


def test_audit_path_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "custom" / "audit.log"
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(path))
    assert audit_log.audit_path() == path


def test_audit_path_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRAVE_MCP_AUDIT", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    assert audit_log.audit_path() == state / "roamr-mcp" / "audit.log"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert audit_log.audit_path() == home / ".local" / "state" / "roamr-mcp" / "audit.log"


# --- write_audit ----------------------------------------------------------------


def test_write_audit_appends_one_json_line(audit_file: Path) -> None:
    audit_log.write_audit(
        tool="read",
        session="ses-1",
        origin="https://example.com:443",
        search=True,
        outcome="ok",
        suspicious=["hidden-text"],
    )
    lines = audit_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert list(entry) == ["time", "session", "tool", "outcome", "origin", "search", "suspicious"]
    assert isinstance(entry["time"], str) and entry["time"]
    assert entry["session"] == "ses-1"
    assert entry["tool"] == "read"
    assert entry["outcome"] == "ok"
    assert entry["origin"] == "https://example.com:443"
    assert entry["search"] is True
    assert entry["suspicious"] == ["hidden-text"]


def test_write_audit_omits_optional_fields(audit_file: Path) -> None:
    audit_log.write_audit(tool="tabs", session="ses-2", origin=None, search=False, outcome="refused", suspicious=[])
    entry = json.loads(audit_file.read_text(encoding="utf-8"))
    assert set(entry) == {"time", "session", "tool", "outcome"}
    assert entry["session"] == "ses-2"
    assert entry["tool"] == "tabs"
    assert entry["outcome"] == "refused"


def test_write_audit_private_perms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A fresh parent directory: write_audit creates it with mode 0700.
    path = tmp_path / "state" / "audit.log"
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(path))
    audit_log.write_audit(tool="read", session="s", origin=None, search=False, outcome="ok", suspicious=[])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_write_audit_rotates_at_limit(audit_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_log, "_MAX_BYTES", 50)
    audit_file.write_text("x" * 100, encoding="utf-8")
    audit_log.write_audit(tool="read", session="s", origin=None, search=False, outcome="ok", suspicious=[])
    backup = audit_file.with_name("audit.log.1")
    assert backup.read_text(encoding="utf-8") == "x" * 100
    lines = audit_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # the fresh file holds only the new line
    assert json.loads(lines[0])["tool"] == "read"


def test_write_audit_refuses_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    target.touch()
    link = tmp_path / "audit.log"
    link.symlink_to(target)
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(link))
    audit_log.write_audit(tool="read", session="s", origin=None, search=False, outcome="ok", suspicious=[])
    assert target.read_text(encoding="utf-8") == ""  # O_NOFOLLOW refused the symlink; nothing was written


def test_write_audit_failure_is_non_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BRAVE_MCP_AUDIT", str(tmp_path / "audit.log"))
    monkeypatch.setattr(audit_log, "_WARNED", False)

    def blocked_open(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "open", blocked_open)
    audit_log.write_audit(tool="read", session="s", origin=None, search=False, outcome="ok", suspicious=[])
    assert "roamr-mcp: audit log write failed" in capsys.readouterr().err


def test_write_audit_value_error_is_non_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(audit_log, "_WARNED", False)
    monkeypatch.setattr(audit_log, "audit_path", lambda: Path("bad\x00name"))
    audit_log.write_audit(tool="read", session="s", origin=None, search=False, outcome="ok", suspicious=[])
    assert "roamr-mcp: audit log write failed" in capsys.readouterr().err


def test_write_audit_handoff_line_has_origin_and_outcome_only(audit_file: Path) -> None:
    for outcome in ("start", "done", "cancel", "expire"):
        audit_log.write_audit(
            tool="handoff",
            session="ses-h",
            origin="https://example.com:443",
            search=False,
            outcome=outcome,
            suspicious=[],
        )
    entries = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    assert [e["outcome"] for e in entries] == ["start", "done", "cancel", "expire"]
    for entry in entries:
        assert set(entry) == {"time", "session", "tool", "outcome", "origin"}
        assert entry["tool"] == "handoff"
        assert entry["origin"] == "https://example.com:443"
