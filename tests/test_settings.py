"""Tests for roamr_mcp.settings.

The control page, agent mode and profile do not exist here, so isControl cases use
is_local_port with a devtools port (9222) instead of the control port 47821.
"""

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal, cast

import pytest

from roamr_mcp.settings import (
    Settings,
    SettingsError,
    agent_visible,
    allow_entries,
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


def test_normalize_site_unparsable_url_is_not_a_domain() -> None:
    # urlparse raises ValueError for the bad IPv6 host; that must surface as "not a domain".
    with pytest.raises(ValueError, match="not a domain"):
        normalize_site("http://[bad")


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
    # No control page any more: the old control port (47821) is just an ordinary
    # local debugging port — forbidden when it is configured as the devtools port.
    assert is_forbidden("http://127.0.0.1:47821/", [], 47821)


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
        {"protection": "locked"},
        {"audit": 1},
        {"datamark": "yes"},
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


def test_protection_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"protection": "standard"})
    assert load_settings(path).protection == "standard"

    def back_to_strict(settings: Settings) -> None:
        settings.protection = "strict"

    saved = update_settings(back_to_strict, path)
    assert saved.protection == "strict"
    assert load_settings(path).protection == "strict"


def test_audit_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"audit": True})
    assert load_settings(path).audit is True

    def turn_off(settings: Settings) -> None:
        settings.audit = False

    saved = update_settings(turn_off, path)
    assert saved.audit is False
    assert load_settings(path).audit is False


def test_datamark_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"datamark": True})
    assert load_settings(path).datamark is True

    def turn_off(settings: Settings) -> None:
        settings.datamark = False

    saved = update_settings(turn_off, path)
    assert saved.datamark is False
    assert load_settings(path).datamark is False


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


def test_update_creates_nested_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "settings.json"
    update_settings(lambda settings: settings.blocked.append("bank.de"), path)
    assert load_settings(path).blocked == ["bank.de"]
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_written_file_format_is_indented_json_with_newline(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    update_settings(lambda settings: settings.blocked.append("bank.de"), path)
    assert (
        path.read_text(encoding="utf-8")
        == '{\n  "blocked": [\n    "bank.de"\n  ],\n  "debug": false,\n  "allow": [],\n'
        '  "protection": "strict",\n  "audit": false,\n  "datamark": false\n}\n'
    )


def test_failed_write_reraises_original_error_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> int:
        raise PermissionError("denied")

    monkeypatch.setattr("roamr_mcp.settings.os.open", boom)
    # The temp file was never created: cleanup must tolerate that and not mask the real error.
    with pytest.raises(PermissionError, match="denied"):
        update_settings(lambda settings: None, tmp_path / "settings.json")
    monkeypatch.undo()
    assert not list(tmp_path.glob("*.tmp"))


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
    assert settings_path() == tmp_path / ".config" / "roamr-mcp" / "settings.json"


def test_agent_visible_malformed_url_fails_closed() -> None:
    # urlparse raises ValueError on an invalid IPv6 host; must be hidden, not visible.
    assert not agent_visible("http://[::1", ["bank.de"], 9222)


def test_is_local_port_malformed_url_fails_closed() -> None:
    assert not is_local_port("http://[::1", 9222)


def test_filesystem_url_belongs_to_inner_origin() -> None:
    assert is_blocked("filesystem:https://bank.de/1234", ["bank.de"])
    assert not is_blocked("filesystem:https://example.org/x", ["bank.de"])


@pytest.mark.parametrize("scheme", ["blob", "filesystem"])
def test_blob_and_filesystem_inner_origin_without_scheme_prefix(scheme: str) -> None:
    # Inner part starts right after "scheme:" - a "//host" inner must keep both slashes.
    assert is_blocked(f"{scheme}://bank.de/x", ["bank.de"])


def test_blob_without_inner_is_not_blocked() -> None:
    assert not is_blocked("blob:", ["bank.de"])


# --- Test 6: the allow list holds exact ip:port entries ------------------------


def test_allow_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"allow": ["127.0.0.1:8080", "[::1]:8080"]})
    assert load_settings(path).allow == ["127.0.0.1:8080", "[::1]:8080"]


def test_allow_deduplicates_preserving_order(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"allow": ["[::1]:8080", "127.0.0.1:8080", "[::1]:8080"]})
    assert load_settings(path).allow == ["[::1]:8080", "127.0.0.1:8080"]


def test_allow_stores_canonical_form(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"allow": ["[0:0:0:0:0:0:0:1]:80", "127.0.0.1:080"]})
    assert load_settings(path).allow == ["[::1]:80", "127.0.0.1:80"]


def test_allow_survives_unrelated_updates(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write(path, {"allow": ["127.0.0.1:8080"]})

    def toggle(settings: Settings) -> None:
        settings.debug = True

    saved = update_settings(toggle, path)
    assert saved.allow == ["127.0.0.1:8080"]
    assert load_settings(path).allow == ["127.0.0.1:8080"]


def test_update_writes_allow_key(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    def add(settings: Settings) -> None:
        settings.allow.append("127.0.0.1:8080")

    saved = update_settings(add, path)
    assert saved.allow == ["127.0.0.1:8080"]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["allow"] == ["127.0.0.1:8080"]


def test_allow_entries_parses_to_ip_port_tuples() -> None:
    settings = Settings(allow=["127.0.0.1:8080", "[::1]:8080"])
    assert allow_entries(settings) == {("127.0.0.1", 8080), ("::1", 8080)}


@pytest.mark.parametrize(
    "bad",
    [
        {"allow": "x"},
        {"allow": [42]},
        {"allow": ["127.0.0.1"]},  # no port
        {"allow": ["127.0.0.1:0"]},  # port 0
        {"allow": ["127.0.0.1:65536"]},  # port too large
        {"allow": ["example.com:80"]},  # hostname
        {"allow": ["10.0.0.0/8:80"]},  # range
        {"allow": ["fe80::1%eth0:80"]},  # zone id
        {"allow": ["http://x:80"]},  # scheme
        {"allow": ["::1:8080"]},  # bare IPv6 without brackets
    ],
)
def test_invalid_allow_raises(tmp_path: Path, bad: object) -> None:
    path = tmp_path / "settings.json"
    _write(path, bad)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path)
    assert str(excinfo.value).startswith(f"Settings file {path}")


def test_update_rejects_invalid_allow_change_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    def bad(settings: Settings) -> None:
        settings.allow.append("example.com:80")

    with pytest.raises(SettingsError, match="Settings file"):
        update_settings(bad, path)
    assert not path.exists()
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".tmp")] == []


def test_update_rejects_invalid_protection_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"

    def bad(settings: Settings) -> None:
        # cast bypasses the Literal type to simulate a corrupted in-memory value.
        settings.protection = cast(Literal["strict", "standard"], "locked")

    with pytest.raises(SettingsError, match="Settings file"):
        update_settings(bad, path)
    assert not path.exists()
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".tmp")] == []
