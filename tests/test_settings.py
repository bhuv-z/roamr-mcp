"""Tests for py_brave_mcp.settings.

Ports the first five tests of brave-mcp/test/control.test.mjs; the control page,
agent mode and profile do not exist in the Python port, so isControl cases use
is_local_port with a devtools port (9222) instead of the control port 47821.
"""

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from py_brave_mcp.settings import (
    Settings,
    SettingsError,
    agent_visible,
    is_blocked,
    is_forbidden,
    is_local_port,
    load_settings,
    normalize_site,
    settings_path,
    update_settings,
)


def _write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


# --- Test 1: blocklist blocks subdomains but not look-alikes ----------------


def test_normalize_site_accepts_urls_and_domains() -> None:
    assert normalize_site("https://www.Sparkasse.de/login?x=1") == "sparkasse.de"
    assert normalize_site("mail.google.com/") == "mail.google.com"


def test_normalize_site_rejects_non_domains() -> None:
    with pytest.raises(ValueError, match="not a domain"):
        normalize_site("javascript:alert(1)")


def test_blocklist_blocks_subdomains_but_not_lookalikes() -> None:
    assert is_blocked("https://mail.google.com/u/0", ["google.com"])
    assert not is_blocked("https://notgoogle.com/", ["google.com"])
    assert not is_blocked("https://google.com/", ["mail.google.com"])


# --- Test 2: trailing dots bypass neither blocklist nor local port ----------


def test_trailing_dot_neither_bypasses_blocklist_nor_local_port() -> None:
    assert is_blocked("https://bank.de./konto", ["bank.de"])
    assert is_blocked("https://login.bank.de../", ["bank.de"])
    assert is_local_port("http://localhost.:9222/", 9222)
    assert is_local_port("http://127.0.0.1:9222/", 9222)
    assert normalize_site("bank.de.") == "bank.de"


def test_is_local_port_accepts_localhost_variants_only() -> None:
    assert is_local_port("http://[::1]:9222/", 9222)
    assert not is_local_port("https://example.org:9222/", 9222)
    assert not is_local_port("http://localhost:8080/", 9222)


# --- Test 3: agent-visible pages are plain unblocked http(s) ----------------


def test_agent_visible_accepts_plain_http_https() -> None:
    for url in ["https://example.org/", "http://intranet.example/x"]:
        assert agent_visible(url, ["bank.de"], 9222), url


@pytest.mark.parametrize(
    "url",
    [
        "about:blank",
        "about:srcdoc",
        "blob:https://example.org/1234",
        "data:text/html,x",
        "brave://history",
        "chrome-extension://abc/vault.html",
        "view-source:https://example.org/",
        "filesystem:https://example.org/temporary/x",
        "file:///etc/passwd",
        "https://bank.de/",
        "https://bank.de./",
        "http://127.0.0.1:9222/json/list",
        "http://localhost:9222/",
        "kaputt",
    ],
)
def test_agent_visible_hides_everything_else(url: str) -> None:
    assert not agent_visible(url, ["bank.de"], 9222), url


def test_blob_url_belongs_to_inner_origin() -> None:
    assert is_blocked("blob:https://bank.de/1234", ["bank.de"])


def test_is_forbidden_covers_blocked_and_devtools() -> None:
    assert is_forbidden("https://bank.de/", ["bank.de"], 9222)
    assert is_forbidden("http://127.0.0.1:9222/json", [], 9222)
    assert not is_forbidden("https://example.org/", ["bank.de"], 9222)
    # No control page any more: the old control port is just an ordinary port.
    assert not is_forbidden("http://127.0.0.1:47821/", [], None)


# --- Test 4: invalid settings fail closed ------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "agent"},  # removed setting -> unknown key
        {"profile": ""},  # removed setting -> unknown key
        {"blocklist": ["bank.de"]},  # typo of "blocked" -> unknown key
        {"blocked": "bank.de"},
        {"blocked": [42]},
        {"blocked": ["kein domain"]},
        {"debug": "yes"},
        {"debug": 1},
        [],
        None,
    ],
)
def test_invalid_settings_raise(tmp_path: Path, bad: object) -> None:
    path = tmp_path / "settings.json"
    _write(path, bad)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path)
    assert str(excinfo.value).startswith(f"Settings file {path}")


def test_invalid_json_raises(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SettingsError, match="Settings file"):
        load_settings(path)


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    assert load_settings(path) == Settings()
    assert load_settings(path).debug is False


def test_valid_settings_are_normalized_and_deduplicated(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"blocked": ["https://www.Bank.de/login", "bank.de", "Mail.Google.com."]})
    assert load_settings(path).blocked == ["bank.de", "mail.google.com"]


def test_debug_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    def turn_on(settings: Settings) -> None:
        settings.debug = True

    saved = update_settings(turn_on, path)
    assert saved == Settings(blocked=[], debug=True)
    _write(path, {"debug": True})
    assert load_settings(path).debug is True


# --- Test 5: concurrent updates are not lost ---------------------------------


def test_concurrent_updates_all_land_and_leave_no_temp_files(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    sites = [f"site{i}.example" for i in range(20)]

    def add(site: str) -> Settings:
        return update_settings(lambda settings: settings.blocked.append(site), path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(add, sites))

    assert sorted(load_settings(path).blocked) == sorted(sites)
    leftovers = [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".tmp")]
    assert leftovers == []


# --- Additional contract tests -----------------------------------------------


def test_written_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    update_settings(lambda settings: settings.blocked.append("bank.de"), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_update_creates_parent_directory_private(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "settings.json"

    def turn_on(settings: Settings) -> None:
        settings.debug = True

    update_settings(turn_on, path)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_written_file_is_indented_json_with_trailing_newline(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    update_settings(lambda settings: settings.blocked.append("bank.de"), path)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    assert '\n  "blocked": [' in text


def test_update_renormalises_blocked(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"blocked": ["Bank.DE"]})
    update_settings(lambda settings: settings.blocked.append("https://www.bank.de/x"), path)
    assert load_settings(path).blocked == ["bank.de"]


def test_update_rejects_invalid_change_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    def bad(settings: Settings) -> None:
        settings.blocked.append("kein domain")

    with pytest.raises(SettingsError, match="Settings file"):
        update_settings(bad, path)
    assert not path.exists()
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".tmp")] == []


def test_settings_path_honours_env_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "custom" / "settings.json"
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(custom))
    assert settings_path() == custom


def test_settings_path_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BRAVE_MCP_SETTINGS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert settings_path() == tmp_path / ".config" / "py-brave-mcp" / "settings.json"
