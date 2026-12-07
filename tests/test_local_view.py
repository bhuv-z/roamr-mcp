# ruff: noqa: S108 - "/tmp/..." are string literals for URL mapping, never opened
import os
from pathlib import Path

import pytest

from py_brave_mcp import local_view
from py_brave_mcp.local_view import (
    MAX_BODY_BYTES,
    TEMP_ROOT,
    VIEW_DENIED,
    VIRTUAL_ORIGIN,
    ViewError,
    content_type_for,
    file_url,
    file_url_to_path,
    is_virtual_origin,
    is_web_page_file,
    resolve_and_open,
    view_roots,
    virtual_path,
    virtual_url,
)


def _denied(path: str | Path, roots: list[Path]) -> None:
    with pytest.raises(ViewError) as exc:
        resolve_and_open(str(path), roots)
    assert str(exc.value) == VIEW_DENIED
    assert str(path) not in str(exc.value)


def test_view_roots_temp_first_and_cwd(tmp_path: Path) -> None:
    roots = view_roots(str(tmp_path), [])
    assert roots == [TEMP_ROOT, tmp_path.resolve()] or roots[0] == TEMP_ROOT
    assert roots[0] == TEMP_ROOT
    assert tmp_path.resolve() in roots


def test_view_roots_excludes_root_and_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert view_roots("/", []) == [TEMP_ROOT]
    assert view_roots(str(tmp_path), []) == [TEMP_ROOT]
    assert view_roots(None, []) == [TEMP_ROOT]
    assert view_roots("relative", []) == [TEMP_ROOT]


def test_view_roots_view_dirs_and_dedupe(tmp_path: Path) -> None:
    a = tmp_path / "a"
    a.mkdir()
    roots = view_roots(str(a), ["", "rel/dir", str(a), str(TEMP_ROOT)])
    assert roots == [TEMP_ROOT, a.resolve()] if a.resolve() != TEMP_ROOT else [TEMP_ROOT]
    b = tmp_path / "b"
    b.mkdir()
    assert view_roots(str(a), [str(b)])[-1] == b.resolve()


def test_file_url_to_path() -> None:
    assert file_url_to_path("file:///tmp/x.html") == "/tmp/x.html"
    assert file_url_to_path("FILE:///tmp/x.html") == "/tmp/x.html"
    assert file_url_to_path("file:///tmp/a%20b.html") == "/tmp/a b.html"
    assert file_url_to_path("file:///tmp/a%2520b.html") == "/tmp/a%20b.html"
    assert file_url_to_path("file://host/x.html") is None
    assert file_url_to_path("file://localhost/x.html") is None
    assert file_url_to_path("http://x") is None
    assert file_url_to_path("file://") is None
    assert file_url_to_path("file:relative") is None


@pytest.mark.parametrize(
    "path",
    [
        "/tmp/a b.html",
        "/tmp/50%.html",
        "/tmp/a%2Fb.html",
        "/tmp/%2e%2e/x.html",
        "/tmp/ümlaut.html",
        "/mnt/c/Users/x/p.html",
    ],
)
def test_virtual_round_trip(path: str) -> None:
    url = virtual_url(path)
    assert url.startswith(VIRTUAL_ORIGIN + "/")
    assert not url.startswith(VIRTUAL_ORIGIN + "//")
    assert virtual_path(url) == path
    assert is_virtual_origin(url)


def test_virtual_path_unquotes_once() -> None:
    assert virtual_path(VIRTUAL_ORIGIN + "/tmp/a%2Fb.html") == "/tmp/a/b.html"
    assert virtual_path(VIRTUAL_ORIGIN + "/tmp/%2e%2e/x.html") == "/tmp/../x.html"


def test_virtual_path_rejects_others() -> None:
    assert virtual_path("http://local.py-brave-mcp.invalid/x") is None
    assert virtual_path("https://example.com/x") is None
    assert virtual_path(VIRTUAL_ORIGIN) is None
    assert not is_virtual_origin("https://example.com/")
    assert not is_virtual_origin("http://local.py-brave-mcp.invalid/")
    assert not is_virtual_origin("https://[bad/")
    assert virtual_path("https://[bad/") is None
    assert file_url_to_path("file://[bad/x") is None


def test_content_types() -> None:
    assert content_type_for("A.HTML") == "text/html"
    assert content_type_for("x.js") == "text/javascript"
    assert content_type_for("x.woff2") == "font/woff2"
    assert content_type_for("x.bin") == "application/octet-stream"
    assert is_web_page_file("x.PNG")
    assert not is_web_page_file(".env")


@pytest.mark.parametrize(
    ("name", "ctype"), [("p.html", "text/html"), ("i.png", "image/png"), ("s.js", "text/javascript")]
)
def test_open_success(tmp_path: Path, name: str, ctype: str) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / name).write_bytes(b"hello")
    fd, got = resolve_and_open(str(sub / name), [tmp_path.resolve()])
    try:
        assert os.read(fd, 5) == b"hello"
    finally:
        os.close(fd)
    assert got == ctype


def test_open_normalizes_dotdot(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "p.html").write_bytes(b"x")
    fd, _ = resolve_and_open(str(tmp_path / "a" / ".." / "p.html"), [tmp_path.resolve()])
    os.close(fd)


def test_refuse_relative_and_outside(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "out.html").write_bytes(b"x")
    _denied("rel.html", [root])
    _denied(tmp_path / "out.html", [root])
    _denied(root / ".." / "out.html", [root])
    _denied(root, [root])
    _denied(tmp_path / "out.html", [])


def test_refuse_hidden(tmp_path: Path) -> None:
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "a.html").write_bytes(b"x")
    (tmp_path / ".hidden.html").write_bytes(b"x")
    (tmp_path / "..foo.html").write_bytes(b"x")
    for p in (tmp_path / ".hidden" / "a.html", tmp_path / ".hidden.html", tmp_path / "..foo.html"):
        _denied(p, [tmp_path.resolve()])


@pytest.mark.parametrize("name", ["x.env", "x.json", "x.txt", "noext"])
def test_refuse_extension(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_bytes(b"x")
    _denied(tmp_path / name, [tmp_path.resolve()])


def test_refuse_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.html").write_bytes(b"x")
    (root / "real.html").write_bytes(b"x")
    (root / "escape.html").symlink_to(outside / "s.html")
    (root / "inside.html").symlink_to(root / "real.html")
    (root / "dirlink").symlink_to(outside)
    (root / "indir").mkdir()
    (root / "indir" / "f.html").write_bytes(b"x")
    (root / "dirlink2").symlink_to(root / "indir")
    for p in (root / "escape.html", root / "inside.html", root / "dirlink" / "s.html", root / "dirlink2" / "f.html"):
        _denied(p, [root.resolve()])


def test_refuse_symlinked_root(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.html").write_bytes(b"x")
    link = tmp_path / "link"
    link.symlink_to(real)
    _denied(link / "a.html", [link])


def test_refuse_directory_and_fifo(tmp_path: Path) -> None:
    (tmp_path / "d.html").mkdir()
    os.mkfifo(tmp_path / "f.html")
    _denied(tmp_path / "d.html", [tmp_path.resolve()])
    _denied(tmp_path / "f.html", [tmp_path.resolve()])


def test_refuse_missing(tmp_path: Path) -> None:
    _denied(tmp_path / "nope.html", [tmp_path.resolve()])
    _denied(tmp_path / "nodir" / "a.html", [tmp_path.resolve()])


def test_size_cap(tmp_path: Path) -> None:
    ok = tmp_path / "ok.html"
    with ok.open("wb") as f:
        f.truncate(MAX_BODY_BYTES)
    big = tmp_path / "big.html"
    with big.open("wb") as f:
        f.truncate(MAX_BODY_BYTES + 1)
    fd, _ = resolve_and_open(str(ok), [tmp_path.resolve()])
    os.close(fd)
    _denied(big, [tmp_path.resolve()])


def test_other_uid_in_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setattr(local_view, "TEMP_ROOT", root)
    (root / "a.html").write_bytes(b"x")
    fd, _ = resolve_and_open(str(root / "a.html"), [root])
    os.close(fd)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    _denied(root / "a.html", [root])


def test_uid_check_only_for_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    (root / "a.html").write_bytes(b"x")
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    fd, _ = resolve_and_open(str(root / "a.html"), [root])
    os.close(fd)


def test_file_url_is_inverse_of_file_url_to_path() -> None:
    assert file_url("/tmp/a b.html") == "file:///tmp/a%20b.html"
    assert file_url_to_path(file_url("/tmp/x.html")) == "/tmp/x.html"
