"""Tests for roamr_mcp.helpers.

Covers page controls, icon characters, uploads, frame visibility, URL redaction and
validation, key names, plus contract tests for upload_root and blank control filters.
"""

import concurrent.futures
import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from roamr_mcp.helpers import (
    _SCREENSHOT_DENIED,
    ScreenshotError,
    UploadError,
    embeds_forbidden,
    frame_visible,
    page_controls,
    redact_url,
    screenshot_roots,
    screenshot_target,
    strip_icons,
    upload_paths,
    upload_root,
    valid_key,
    validate_url,
    write_screenshot,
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


def test_page_controls_missing_context_is_empty_not_none() -> None:
    # A missing context must be treated as an empty string, never "None",
    # so filtering on "none" does not match a control that has no context.
    _, total, _ = page_controls([{"label": "Save"}], control_filter="none")
    assert total == 0
    # Same for a context of None, and no placeholder text leaks into the haystack.
    _, total, _ = page_controls([{"label": "Save", "context": None}], control_filter="xxxx")
    assert total == 0


def test_page_controls_filters_on_label_and_missing_label_is_empty() -> None:
    items: list[dict[str, Any]] = [{"label": "Save"}, {"context": "close dialog"}]
    page, total, _ = page_controls(items, control_filter="save")
    assert page == [items[0]] and total == 1
    # A missing label must be an empty string, not "None" or a placeholder.
    for needle in ("none", "xxxx"):
        assert page_controls(items, control_filter=needle)[1] == 0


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
    assert upload_root() == tmp_path / ".local" / "share" / "roamr-mcp" / "uploads"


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


def test_redact_url_keeps_ordinary_fragment_and_redacts_secret_pairs() -> None:
    assert redact_url("https://x.example/p#api").endswith("#api")

    url = redact_url("https://x.example/p#access_token=abc")
    assert url.endswith("#access_token=REDACTED"), url
    assert "abc" not in url, url

    url = redact_url("https://x.example/p#section=top&access_token=abc&page=2")
    assert url.endswith("#section=top&access_token=REDACTED&page=2"), url


def test_redact_url_falls_back_to_truncated_raw_input() -> None:
    assert redact_url("kaputt") == "kaputt"
    assert redact_url("x" * 300) == "x" * 200


def test_redact_url_truncates_malformed_ipv6() -> None:
    malformed = "http://[::1" + "x" * 300
    assert redact_url(malformed) == malformed[:200]


def test_redact_url_redacts_blank_secret_values() -> None:
    assert redact_url("https://x.example/p?token=") == "https://x.example/p?token=REDACTED"
    assert redact_url("https://x.example/p#token=") == "https://x.example/p#token=REDACTED"


def test_redact_url_returns_schemeless_or_hostless_input_verbatim() -> None:
    # Only a fully absolute URL is parsed; either half missing means "leave as is".
    assert redact_url("//host.example/p?token=abc") == "//host.example/p?token=abc"
    assert redact_url("mailto:a@b.example?token=abc") == "mailto:a@b.example?token=abc"


def test_redact_url_keeps_url_without_fragment_unchanged() -> None:
    assert redact_url("https://x.example/p?q=1") == "https://x.example/p?q=1"


# --- validateUrl: only safe absolute http(s)/file URLs ------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://example.com/path?q=1",
        "file:///tmp/x.html",
        "http://example.com:8080/",
    ],
)
def test_validate_url_accepts_and_returns_unchanged(url: str) -> None:
    assert validate_url(url) == url


@pytest.mark.parametrize(
    "bad",
    [
        "",  # empty
        "https://exa mple.com/",  # whitespace anywhere is rejected
        "https://example.com/\x00",  # control character
        "https://example.com/\n",  # newline (urlsplit would strip it; the scan rejects first)
        "javascript:alert(1)",  # scheme outside http/https/file
        "ftp://x",
        "http://x:0/",  # port must be within 1..65535
        "http://x:65536/",
        "http://user:pass@host/",  # embedded credentials
        "http://[::1",  # malformed IPv6 literal (urlsplit raises)
        "https://example.com/" + "y" * 8200,  # longer than 8192 characters
    ],
)
def test_validate_url_rejects_with_fixed_message(bad: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        validate_url(bad)
    message = str(excinfo.value)
    assert message == "Invalid URL."
    if bad:  # the empty string is a substring of everything; there is nothing to leak
        assert bad not in message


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


# --- screenshot save: only .png/.jpg inside the screenshot folders -----------


def _shot_roots(tmp_path: Path) -> tuple[Path, list[Path]]:
    root = tmp_path / "shots"
    root.mkdir()
    roots = screenshot_roots([str(root)])
    return roots[0], roots


def test_screenshot_target_relative_joins_first_root(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    assert screenshot_target("a/b.png", roots) == (root, ["a"], "b.png", "png")


def test_screenshot_target_absolute_inside_root(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    assert screenshot_target(str(root / "x.jpg"), roots) == (root, [], "x.jpg", "jpeg")


def test_screenshot_target_absolute_outside_rejected(tmp_path: Path) -> None:
    _, roots = _shot_roots(tmp_path)
    with pytest.raises(ScreenshotError) as excinfo:
        screenshot_target("/etc/passwd.png", roots)
    assert str(excinfo.value) == _SCREENSHOT_DENIED
    assert "/etc/passwd.png" not in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


def test_screenshot_target_dotdot_rejected(tmp_path: Path) -> None:
    _, roots = _shot_roots(tmp_path)
    with pytest.raises(ScreenshotError):
        screenshot_target("../outside.png", roots)


def test_screenshot_target_wrong_extension_rejected(tmp_path: Path) -> None:
    _, roots = _shot_roots(tmp_path)
    with pytest.raises(ScreenshotError):
        screenshot_target("a.gif", roots)


def test_screenshot_target_jpeg_extension(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    assert screenshot_target("a.jpeg", roots) == (root, [], "a.jpeg", "jpeg")


def test_write_screenshot_new_file_mode_0600(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    root, parts, name, _fmt = screenshot_target("a.png", roots)
    written = write_screenshot(root, parts, name, b"x", overwrite=False)
    assert written == root / "a.png"
    assert stat.S_IMODE((root / "a.png").stat().st_mode) == 0o600


def test_write_screenshot_creates_private_subdirectory_and_returns_nested_path(tmp_path: Path) -> None:
    root = tmp_path / "shots"
    root.mkdir()
    written = write_screenshot(root, ["sub"], "a.png", b"x", overwrite=False)
    assert written == root / "sub" / "a.png"
    assert (root / "sub" / "a.png").read_bytes() == b"x"
    assert stat.S_IMODE((root / "sub").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "sub" / "a.png").stat().st_mode) == 0o600


def test_write_screenshot_clash_numbering(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    root, parts, name, _fmt = screenshot_target("a.png", roots)
    first = write_screenshot(root, parts, name, b"1", overwrite=False)
    second = write_screenshot(root, parts, name, b"2", overwrite=False)
    third = write_screenshot(root, parts, name, b"3", overwrite=False)
    assert first == root / "a.png"
    assert second == root / "a-1.png"
    assert third == root / "a-2.png"
    assert (root / "a.png").read_bytes() == b"1"
    assert (root / "a-1.png").read_bytes() == b"2"
    assert (root / "a-2.png").read_bytes() == b"3"


def test_write_screenshot_overwrite_replaces_existing(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    root, parts, name, _fmt = screenshot_target("a.png", roots)
    write_screenshot(root, parts, name, b"one", overwrite=False)
    written = write_screenshot(root, parts, name, b"two", overwrite=True)
    assert written == root / "a.png"
    assert (root / "a.png").read_bytes() == b"two"
    assert [p.name for p in root.iterdir()] == ["a.png"]


def test_write_screenshot_symlinked_final_file(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    real = outside / "real.png"
    real.write_bytes(b"secret")
    link = root / "a.png"
    link.symlink_to(real)
    root, parts, name, _fmt = screenshot_target("a.png", roots)

    # overwrite=False: the symlink is never followed; a numbered name is written instead.
    written = write_screenshot(root, parts, name, b"x", overwrite=False)
    assert written == root / "a-1.png"
    assert link.is_symlink()
    assert real.read_bytes() == b"secret"
    assert (root / "a-1.png").read_bytes() == b"x"

    # overwrite=True: O_NOFOLLOW rejects the symlink (ELOOP); the target is untouched.
    with pytest.raises(ScreenshotError):
        write_screenshot(root, parts, name, b"y", overwrite=True)
    assert real.read_bytes() == b"secret"


def test_screenshot_roots_default_folder_created(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = screenshot_roots([])
    default = tmp_path / ".local" / "share" / "roamr-mcp" / "screenshots"
    assert roots == [default.resolve()]
    assert default.is_dir()


def test_screenshot_roots_default_folder_mode_0700(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = screenshot_roots([])
    default = tmp_path / ".local" / "share" / "roamr-mcp" / "screenshots"
    assert roots == [default.resolve()]
    assert stat.S_IMODE(default.stat().st_mode) == 0o700


def test_screenshot_roots_default_folder_may_already_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert screenshot_roots([]) == screenshot_roots([])


def test_screenshot_roots_ignores_empty_and_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "shots"
    root.mkdir()
    assert screenshot_roots(["", "relative", str(root)]) == [Path(root).resolve()]
    monkeypatch.setenv("HOME", str(tmp_path))
    assert screenshot_roots(["", "relative"]) == [
        (tmp_path / ".local" / "share" / "roamr-mcp" / "screenshots").resolve()
    ]


def test_write_screenshot_rejects_symlinked_intermediate_dir(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_bytes(b"sentinel")
    (root / "link").symlink_to(outside)
    root, parts, name, _fmt = screenshot_target("link/x.png", roots)
    with pytest.raises(ScreenshotError):
        write_screenshot(root, parts, name, b"x", overwrite=False)
    assert sentinel.read_bytes() == b"sentinel"
    assert list(outside.iterdir()) == [sentinel]


def test_write_screenshot_refuses_symlinked_root(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ScreenshotError):
        write_screenshot(link, [], "a.png", b"x", overwrite=False)
    assert not (real / "a.png").exists()


def test_write_screenshot_overwrite_fifo_refused_promptly(tmp_path: Path) -> None:
    root, _ = _shot_roots(tmp_path)
    os.mkfifo(root / "fifo.png")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(write_screenshot, root, [], "fifo.png", b"x", overwrite=True)
        with pytest.raises(ScreenshotError):
            future.result(timeout=5)


def test_write_screenshot_writes_large_buffer(tmp_path: Path) -> None:
    root, roots = _shot_roots(tmp_path)
    root, parts, name, _fmt = screenshot_target("a.png", roots)
    data = b"x" * 200_000
    written = write_screenshot(root, parts, name, data, overwrite=False)
    assert written == root / "a.png"
    assert (root / "a.png").read_bytes() == data


def test_write_screenshot_caps_numbered_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _shot_roots(tmp_path)
    monkeypatch.setattr("roamr_mcp.helpers._MAX_CLASH_ATTEMPTS", 1)
    (root / "a.png").write_bytes(b"x")
    (root / "a-1.png").write_bytes(b"x")
    with pytest.raises(ScreenshotError):
        write_screenshot(root, [], "a.png", b"x", overwrite=False)


def test_write_screenshot_numbering_uses_every_allowed_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _shot_roots(tmp_path)
    monkeypatch.setattr("roamr_mcp.helpers._MAX_CLASH_ATTEMPTS", 1)
    (root / "a.png").write_bytes(b"x")
    assert write_screenshot(root, [], "a.png", b"y", overwrite=False) == root / "a-1.png"


def test_write_screenshot_overwrite_with_empty_data_truncates_to_zero(tmp_path: Path) -> None:
    root, _ = _shot_roots(tmp_path)
    (root / "a.png").write_bytes(b"abcdef")
    write_screenshot(root, [], "a.png", b"", overwrite=True)
    assert (root / "a.png").read_bytes() == b""


@pytest.mark.parametrize("overwrite", [False, True])
def test_write_screenshot_leaks_no_file_descriptors(tmp_path: Path, overwrite: bool) -> None:
    root, _ = _shot_roots(tmp_path)
    (root / "a.png").write_bytes(b"x")
    before = len(list(Path("/proc/self/fd").iterdir()))
    write_screenshot(root, ["sub"], "a.png", b"y", overwrite=overwrite)
    write_screenshot(root, [], "a.png", b"z", overwrite=overwrite)
    assert len(list(Path("/proc/self/fd").iterdir())) == before


def test_write_screenshot_every_open_is_nofollow_cloexec_and_dirs_are_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _shot_roots(tmp_path)
    (root / "exists.png").write_bytes(b"x")
    calls: list[tuple[Any, int]] = []
    real_open = os.open

    def spy(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        calls.append((path, flags))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    write_screenshot(root, ["sub"], "new.png", b"x", overwrite=False)
    write_screenshot(root, [], "exists.png", b"y", overwrite=True)
    monkeypatch.undo()

    mine = [(p, f) for p, f in calls if p in (root, "sub", "new.png", "exists.png")]
    assert len(mine) == 5  # root, sub dir, created file; root, overwritten file
    for path, flags in mine:
        assert flags & os.O_NOFOLLOW and flags & os.O_CLOEXEC, path
        if not flags & os.O_WRONLY:
            assert flags & os.O_DIRECTORY, path


def test_write_screenshot_overwrite_missing_file_creates(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    final = write_screenshot(root, [], "a.png", b"hello", overwrite=True)
    assert final == root / "a.png"
    assert (root / "a.png").read_bytes() == b"hello"
    assert [p.name for p in root.iterdir()] == ["a.png"]


def test_write_screenshot_mkdir_permission_denied(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("permission checks are bypassed as root")
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o500)
    try:
        with pytest.raises(ScreenshotError) as excinfo:
            write_screenshot(root, ["sub"], "a.png", b"x", overwrite=False)
        assert str(excinfo.value) == _SCREENSHOT_DENIED
    finally:
        root.chmod(0o700)
