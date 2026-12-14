"""Tests for roamr_mcp.admin (the block, allow/disallow, debug, protection, audit and datamark CLI commands).

There is no "mode" command, no agent profile and no front-tab lookup, so
``block add`` without a domain is a usage error. Every test points BRAVE_MCP_SETTINGS
at tmp_path via monkeypatch; the real ~/.config is never touched.
"""

import json
from pathlib import Path

import pytest

from roamr_mcp.admin import main

_BLOCK_USAGE = "Usage: block [add <domain> | remove <domain>]\n"
_ALLOW_USAGE = "Usage: allow [<host:port> | --list]\nUsage: disallow <host:port>\n"
_DEBUG_USAGE = "Usage: debug [on | off]\n"
_PROTECTION_USAGE = "Usage: protection [strict | standard]\n"
_AUDIT_USAGE = "Usage: audit [on | off]\n"
_DATAMARK_USAGE = "Usage: datamark [on | off]\n"
_MAIN_USAGE = (
    "Usage: roamr-mcp [block [add <domain> | remove <domain>] | debug [on | off] "
    "| allow [<host:port> | --list] | disallow <host:port> | protection [strict | standard] "
    "| audit [on | off] | datamark [on | off]]\n"
)
_DEBUG_ON = (
    "Debug tools ON: agents can read console and network logs and run JavaScript in agent tabs. "
    "Switch off with: roamr-mcp debug off\n"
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


# --- allow/disallow: listing ----------------------------------------------------


def test_allow_without_arguments_lists_nothing_allowed(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["allow"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Nothing allowed.\n"
    assert captured.err == ""
    assert not settings_file.exists(), "listing must not create or write the file"


def test_allow_list_flag_matches_no_argument(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"allow": ["127.0.0.1:8080"]})
    assert main(["allow", "--list"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "127.0.0.1:8080\n"
    assert captured.err == ""


# --- allow ------------------------------------------------------------------------


def test_allow_ip_literal_stores_and_prints(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["allow", "127.0.0.1:8080"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "127.0.0.1:8080\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["allow"] == ["127.0.0.1:8080"]


def test_allow_localhost_stores_both_stack_entries_deterministically(
    settings_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["allow", "localhost:8080"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "127.0.0.1:8080\n[::1]:8080\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["allow"] == ["127.0.0.1:8080", "[::1]:8080"]


def test_allow_ipv6_literal_stores_bracketed_entry(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["allow", "[::1]:8080"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "[::1]:8080\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["allow"] == ["[::1]:8080"]


def test_allow_twice_keeps_one_entry(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["allow", "127.0.0.1:8080"]) == 0
    assert main(["allow", "127.0.0.1:8080"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "127.0.0.1:8080\n127.0.0.1:8080\n"
    assert _read_settings(settings_file)["allow"] == ["127.0.0.1:8080"]


def test_allow_then_list_prints_one_per_line(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["allow", "127.0.0.1:8080"]) == 0
    capsys.readouterr()
    assert main(["allow", "[::1]:9090"]) == 0
    capsys.readouterr()
    assert main(["allow"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "127.0.0.1:8080\n[::1]:9090\n"
    assert captured.err == ""


# --- disallow -----------------------------------------------------------------------


def test_disallow_localhost_removes_both_stack_entries(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"allow": ["127.0.0.1:8080", "[::1]:8080"]})
    assert main(["disallow", "localhost:8080"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "No longer allowed: 127.0.0.1:8080\nNo longer allowed: [::1]:8080\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["allow"] == []


def test_disallow_absent_entry_prints_note_and_keeps_file_valid(
    settings_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(settings_file, {"allow": ["127.0.0.1:8080"]})
    assert main(["disallow", "127.0.0.1:9999"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Not in allowlist: 127.0.0.1:9999\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["allow"] == ["127.0.0.1:8080"]


# --- allow/disallow: errors -----------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["allow", "127.0.0.1"],  # missing port
        ["allow", "127.0.0.1:"],  # empty port
        ["allow", "127.0.0.1:0"],  # port 0
        ["allow", "127.0.0.1:65536"],  # port too large
        ["allow", "::1:8080"],  # bare IPv6 without brackets
        ["allow", "http://x:80"],  # scheme
        ["allow", "[fe80::1%eth0]:80"],  # zone id
        ["disallow", "127.0.0.1"],  # missing port
    ],
)
def test_allow_bad_target_fails_without_writing(
    settings_file: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(settings_file, {"allow": ["127.0.0.1:9"]})
    before = settings_file.read_text(encoding="utf-8")
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err != ""
    assert captured.out == ""
    assert settings_file.read_text(encoding="utf-8") == before


def test_allow_unresolvable_host_fails_without_writing(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"allow": ["127.0.0.1:9"]})
    before = settings_file.read_text(encoding="utf-8")
    assert main(["allow", "badhost:80"]) == 1
    captured = capsys.readouterr()
    assert "badhost" in captured.err
    assert captured.out == ""
    assert settings_file.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "argv",
    [
        ["allow", "--list", "extra"],  # --list takes no argument
        ["allow", "127.0.0.1:80", "extra"],  # extra arguments
        ["disallow"],  # missing target
        ["disallow", "a:1", "b:2"],  # extra arguments
    ],
)
def test_allow_usage_errors(settings_file: Path, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err == _ALLOW_USAGE
    assert captured.out == ""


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


# --- protection -----------------------------------------------------------------


def test_protection_lists_default_strict(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["protection"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Protection: strict.\n"
    assert captured.err == ""
    assert not settings_file.exists(), "listing must not create or write the file"


def test_protection_set_standard(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["protection", "standard"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Protection: standard.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["protection"] == "standard"

    assert main(["protection", "strict"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Protection: strict.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["protection"] == "strict"


def test_protection_usage_error(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["protection", "locked"], ["protection", "strict", "extra"]):
        assert main(argv) == 1
        captured = capsys.readouterr()
        assert captured.err == _PROTECTION_USAGE
        assert captured.out == ""


# --- audit / datamark -------------------------------------------------------------


def test_audit_on_off(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["audit"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Audit log off.\n"
    assert captured.err == ""

    assert main(["audit", "on"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Audit log on.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["audit"] is True

    assert main(["audit"]) == 0
    assert capsys.readouterr().out == "Audit log on.\n"

    assert main(["audit", "off"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Audit log off.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["audit"] is False


def test_datamark_on_off(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["datamark"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Datamark off.\n"
    assert captured.err == ""

    assert main(["datamark", "on"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Datamark on.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["datamark"] is True

    assert main(["datamark"]) == 0
    assert capsys.readouterr().out == "Datamark on.\n"

    assert main(["datamark", "off"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Datamark off.\n"
    assert captured.err == ""
    assert _read_settings(settings_file)["datamark"] is False


@pytest.mark.parametrize(
    ("argv", "usage"),
    [
        (["audit", "maybe"], _AUDIT_USAGE),
        (["audit", "on", "extra"], _AUDIT_USAGE),
        (["datamark", "maybe"], _DATAMARK_USAGE),
        (["datamark", "off", "x"], _DATAMARK_USAGE),
    ],
)
def test_audit_and_datamark_usage_errors(
    settings_file: Path, argv: list[str], usage: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err == usage
    assert captured.out == ""


# --- error handling -------------------------------------------------------------


def test_invalid_settings_file_makes_block_fail(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_settings(settings_file, {"blocklist": []})  # typo of "blocked" -> unknown key
    assert main(["block"]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Settings file")
    assert captured.out == ""


@pytest.mark.parametrize(("command", "bad"), [("add", "not a domain"), ("remove", "kein domain!")])
def test_invalid_domain_fails_without_touching_file(
    settings_file: Path, command: str, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_settings(settings_file, {"blocked": ["bank.de"]})
    before = settings_file.read_text(encoding="utf-8")
    assert main(["block", command, bad]) == 1
    captured = capsys.readouterr()
    assert bad in captured.err
    assert captured.out == ""
    assert settings_file.read_text(encoding="utf-8") == before
