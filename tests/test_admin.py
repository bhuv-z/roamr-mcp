"""Tests for py_brave_mcp.admin (the block and debug CLI commands).

Ports the ``block`` and ``debug`` branches of brave-mcp/src/server.mjs (lines 22-48).
The Python port has no "mode" command, no agent profile and no front-tab lookup, so
``block add`` without a domain is a usage error. Every test points BRAVE_MCP_SETTINGS
at tmp_path via monkeypatch; the real ~/.config is never touched.
"""

import json
from pathlib import Path

import pytest

from py_brave_mcp.admin import main

_BLOCK_USAGE = "Usage: block [add <domain> | remove <domain>]\n"
_DEBUG_USAGE = "Usage: debug [on | off]\n"
_MAIN_USAGE = "Usage: py-brave-mcp [block [add <domain> | remove <domain>] | debug [on | off]]\n"
_DEBUG_ON = (
    "Debug tools ON: agents can read console and network logs and run JavaScript in agent tabs. "
    "Switch off with: py-brave-mcp debug off\n"
)


@pytest.fixture
def settings_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point BRAVE_MCP_SETTINGS at a fresh file so tests never touch ~/.config."""
    path = tmp_path / "settings.json"
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(path))
    return path


def _write_settings(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _read_settings(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# --- block: listing -----------------------------------------------------------


def test_block_without_arguments_lists_nothing_blocked(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["block"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Nothing blocked.\n"
    assert captured.err == ""
    assert not settings_file.exists(), "listing must not create or write the file"


def test_block_prints_one_domain_per_line(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de", "mail.google.com"]})
    assert main(["block"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "bank.de\nmail.google.com\n"
    assert captured.err == ""


# --- block add -----------------------------------------------------------------


def test_block_add_normalizes_url_to_domain(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["block", "add", "https://www.Bank.de/login"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Blocked for agents: bank.de\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["blocked"] == ["bank.de"]


def test_block_add_twice_keeps_one_entry(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["block", "add", "bank.de"]) == 0
    assert main(["block", "add", "https://www.bank.de/x"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Blocked for agents: bank.de\nBlocked for agents: bank.de\n"
    assert _read_settings(settings_file)["blocked"] == ["bank.de"]


def test_block_add_keeps_list_sorted(settings_file: Path) -> None:
    _write_settings(settings_file, {"blocked": ["zed.example", "alpha.example"]})
    assert main(["block", "add", "middle.example"]) == 0
    blocked = _read_settings(settings_file)["blocked"]
    assert blocked == ["alpha.example", "middle.example", "zed.example"]


# --- block remove ---------------------------------------------------------------


def test_block_remove_drops_domain(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de", "mail.google.com"]})
    assert main(["block", "remove", "https://www.Bank.de/login"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "No longer blocked: bank.de\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["blocked"] == ["mail.google.com"]


def test_block_remove_absent_domain_still_prints_and_keeps_file_valid(
    settings_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de"]})
    assert main(["block", "remove", "other.example"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "No longer blocked: other.example\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["blocked"] == ["bank.de"]


# --- usage errors ---------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["block", "frobnicate"],  # unknown subcommand
        ["block", "add"],  # add without a domain (no front-tab lookup in the port)
        ["block", "remove"],  # remove without a domain
        ["block", "add", "bank.de", "extra"],  # extra arguments
        ["block", "remove", "bank.de", "extra"],  # extra arguments
    ],
)
def test_block_usage_errors(settings_file: Path, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err == _BLOCK_USAGE
    assert captured.out == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["debug", "maybe"],  # unknown argument
        ["debug", "on", "extra"],  # extra arguments
        ["debug", "off", "x"],  # extra arguments
    ],
)
def test_debug_usage_errors(settings_file: Path, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err == _DEBUG_USAGE
    assert captured.out == ""


@pytest.mark.parametrize("argv", [[], ["frobnicate"], ["blockx"]])
def test_unknown_command_or_empty_argv(
    settings_file: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err == _MAIN_USAGE
    assert captured.out == ""


# --- debug ----------------------------------------------------------------------


def test_debug_without_arguments_reports_off(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["debug"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Debug tools off.\n"
    assert captured.err == ""


def test_debug_on_then_status_and_off(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["debug", "on"]) == 0
    captured = capsys.readouterr()
    assert captured.out == _DEBUG_ON
    assert captured.err == ""
    assert _read_settings(settings_file)["debug"] is True

    assert main(["debug"]) == 0
    assert capsys.readouterr().out == _DEBUG_ON

    assert main(["debug", "off"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Debug tools off.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["debug"] is False


# --- error handling -------------------------------------------------------------


def test_invalid_settings_file_makes_block_fail(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"blocklist": []})  # typo of "blocked" -> unknown key
    assert main(["block"]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Settings file")
    assert captured.out == ""


def test_invalid_domain_fails_without_touching_file(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de"]})
    before = settings_file.read_text(encoding="utf-8")
    assert main(["block", "add", "not a domain"]) == 1
    captured = capsys.readouterr()
    assert "not a domain" in captured.err
    assert captured.out == ""
    assert settings_file.read_text(encoding="utf-8") == before


def test_invalid_domain_on_remove_fails_without_touching_file(
    settings_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de"]})
    before = settings_file.read_text(encoding="utf-8")
    assert main(["block", "remove", "kein domain!"]) == 1
    captured = capsys.readouterr()
    assert "kein domain!" in captured.err
    assert captured.out == ""
    assert settings_file.read_text(encoding="utf-8") == before
