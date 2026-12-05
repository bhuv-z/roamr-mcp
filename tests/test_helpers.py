"""Tests for py_brave_mcp.helpers.

Ports the browser helper tests of brave-mcp/test/browser.test.mjs (page controls,
icon characters, uploads, frame visibility, URL redaction, key names) and adds
contract tests for upload_root and blank control filters.
"""

import re
from pathlib import Path
from typing import Any

import pytest

from py_brave_mcp.helpers import (
    UploadError,
    embeds_forbidden,
    frame_visible,
    page_controls,
    redact_url,
    strip_icons,
    upload_paths,
    upload_root,
    valid_key,
)


class FakeFrame:
    """Minimal stand-in for playwright.async_api.Frame (url and parent_frame properties)."""

    def __init__(self, url: str, parent: "FakeFrame | None" = None) -> None:
        self._url = url
        self._parent = parent

    @property
    def url(self) -> str:
        return self._url

    @property
    def parent_frame(self) -> "FakeFrame | None":
        return self._parent


class FakePage:
    """Minimal stand-in for playwright.async_api.Page (frames property)."""

    def __init__(self, frames: list[FakeFrame]) -> None:
        self._frames = frames

    @property
    def frames(self) -> list[FakeFrame]:
        return self._frames


# --- pageControls: controls behind many navigation links stay reachable ------


def test_page_controls_reachable_via_filter_and_paging() -> None:
    nav: list[dict[str, Any]] = [{"label": f"Menü {i}"} for i in range(250)]
    items: list[dict[str, Any]] = [
        *nav,
        {
            "label": "",
            "context": '"Bot Fight"-Modus Erkennen und fordern Sie Bot-Traffic heraus.',
            "role": "switch",
            "checked": True,
        },
    ]

    page, controls_total, next_offset = page_controls(items)
    assert len(page) == 200
    assert controls_total == 251
    assert next_offset is not None and next_offset == 200, "truncation is reported"

    rest_page, _, rest_next = page_controls(items, control_offset=next_offset)
    assert rest_page[-1]["role"] == "switch"
    assert rest_next is None

    filtered_page, filtered_total, _ = page_controls(items, control_filter="bot fight")
    assert [item["role"] for item in filtered_page] == ["switch"], (
        "filter also searches the context of unlabeled switches"
    )
    assert filtered_total == 1

    upper_page, _, _ = page_controls(items, control_filter="BOT FIGHT")
    assert [item["role"] for item in upper_page] == ["switch"], "filter is case-insensitive"


def test_page_controls_blank_filter_behaves_like_no_filter() -> None:
    items: list[dict[str, Any]] = [{"label": "Save"}, {"label": "", "context": "close dialog"}]
    plain = page_controls(items)
    for blank in ["", "   ", "\t"]:
        assert page_controls(items, control_filter=blank) == plain


# --- stripIcons: icon characters from webfonts -------------------------------


def test_strip_icons_removes_icon_characters_and_their_lines() -> None:
    assert (
        strip_icons("\ue774\ncodeback.de/\n\ue70d\n\ue80f\nHome\nKI \U000f0001fragen")
        == "codeback.de/\nHome\nKI fragen"
    )
    # Lines that consisted only of icons disappear; real blank lines remain.
    assert strip_icons("a\n\n\ue774\nb") == "a\n\nb"


# --- uploadPaths: single files from the upload folder only -------------------


def test_upload_paths_only_single_files_from_the_upload_folder(tmp_path: Path) -> None:
    root = tmp_path / "erlaubt"
    root.mkdir()
    (root / "unterordner").mkdir()
    (root / "bild.png").write_text("x", encoding="utf-8")
    (tmp_path / "geheim.txt").write_text("x", encoding="utf-8")
    (root / "link.txt").symlink_to(tmp_path / "geheim.txt")

    [ok] = upload_paths(["bild.png"], root)
    assert ok == (root / "bild.png").resolve()

    for file in [
        str(tmp_path / "geheim.txt"),
        "../geheim.txt",
        "link.txt",
        "unterordner",
        "fehlt.txt",
        "/etc/passwd",
    ]:
        # One message for everything, without a real path: it must not reveal whether a file exists.
        with pytest.raises(UploadError) as excinfo:
            upload_paths([file], root)
        message = str(excinfo.value)
        assert message.startswith("File not available for upload."), f"rejected: {file}"
        assert str(tmp_path) not in message and file not in message, "no path in the message"


def test_upload_paths_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(UploadError) as excinfo:
        upload_paths(["bild.png"], tmp_path / "fehlt")
    assert str(excinfo.value) == "Upload folder does not exist (BRAVE_MCP_UPLOAD_DIR)."


def test_upload_paths_uses_upload_root_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "uploads"
    root.mkdir()
    (root / "bild.png").write_text("x", encoding="utf-8")
    monkeypatch.setenv("BRAVE_MCP_UPLOAD_DIR", str(root))
    [ok] = upload_paths(["bild.png"])
    assert ok == (root / "bild.png").resolve()


def test_upload_root_honours_env_var(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "uploads"
    monkeypatch.setenv("BRAVE_MCP_UPLOAD_DIR", str(custom))
    assert upload_root() == custom


def test_upload_root_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BRAVE_MCP_UPLOAD_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert upload_root() == tmp_path / ".local" / "share" / "py-brave-mcp" / "uploads"


# --- frameVisible / embedsForbidden: only http(s) is visible -----------------


def test_frames_only_http_visible_and_nothing_below_a_blocked_frame() -> None:
    main = FakeFrame("https://wiki.example/")
    bank = FakeFrame("https://bank.example/", main)
    inside_bank = FakeFrame("https://other.example/", bank)
    blank = FakeFrame("about:blank", main)
    devtools = FakeFrame("http://127.0.0.1:9222/json/list", main)

    assert frame_visible(main, ["bank.example"], 9222)
    assert frame_visible(FakeFrame("https://other.example/", main), ["bank.example"], 9222)
    for hidden in [bank, inside_bank, blank, devtools]:
        assert not frame_visible(hidden, ["bank.example"], 9222), hidden.url

    assert embeds_forbidden(FakePage([main, bank, inside_bank]), ["bank.example"], 9222)
    assert embeds_forbidden(FakePage([main, devtools]), [], 9222)
    assert not embeds_forbidden(FakePage([main, blank]), ["bank.example"], 9222), (
        "about:blank alone does not block screenshots"
    )


# --- redactUrl: the network log blackens credentials -------------------------


def test_redact_url_strips_credentials_and_secret_params() -> None:
    url = redact_url("https://user:pw@api.example/v1?q=hallo&access_token=abc&sessionId=1&page=2#id_token=xyz")
    assert not re.search(r"abc|xyz|user|pw@", url), url
    assert "q=hallo" in url
    assert "page=2" in url
    assert "access_token=REDACTED" in url


def test_redact_url_falls_back_to_truncated_raw_input() -> None:
    assert redact_url("kaputt") == "kaputt"
    assert redact_url("x" * 300) == "x" * 200


# --- validKey: only named keys and combinations ------------------------------


def test_valid_key_only_named_keys_and_combinations() -> None:
    for key in ["Enter", "Tab", "ArrowDown", "Control+a", "Meta+Shift+P", "F5", "Escape", "a", "/"]:
        assert valid_key(key), key
    for key in [
        "rm -rf",
        "Enter Enter",
        "Super+L",
        "",
        "Control+Alt+Shift+Meta+x",
        "javascript:alert(1)",
    ]:
        assert not valid_key(key), key
    assert not valid_key(42)
