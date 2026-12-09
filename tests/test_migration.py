import errno
import os
from pathlib import Path

import pytest

from roamr_mcp.helpers import migrate_legacy_data

ENVS = ("BRAVE_MCP_SETTINGS", "BRAVE_MCP_UPLOAD_DIR", "BRAVE_MCP_SCREENSHOT_DIRS")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake = tmp_path / "home"
    fake.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    for name in ENVS:
        monkeypatch.delenv(name, raising=False)
    return fake


def _pairs(home: Path) -> list[tuple[Path, Path]]:
    return [
        (home / ".config" / "py-brave-mcp", home / ".config" / "roamr-mcp"),
        (home / ".local" / "share" / "py-brave-mcp", home / ".local" / "share" / "roamr-mcp"),
    ]


def _make_old(home: Path) -> None:
    for old, _ in _pairs(home):
        old.mkdir(parents=True)
        (old / "f.txt").write_text(old.parent.name)


def test_moves_when_only_old_exists(home: Path) -> None:
    _make_old(home)
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert not old.exists()
        assert (new / "f.txt").is_file()


def test_noop_when_new_exists(home: Path) -> None:
    _make_old(home)
    for _, new in _pairs(home):
        new.mkdir(parents=True)
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert (old / "f.txt").is_file()
        assert list(new.iterdir()) == []


def test_refuses_symlink(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = home / "elsewhere"
    target.mkdir()
    for old, _ in _pairs(home):
        old.parent.mkdir(parents=True, exist_ok=True)
        old.symlink_to(target, target_is_directory=True)
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert old.is_symlink()
        assert not new.exists()
    err = capsys.readouterr().err
    assert err.count("py-brave-mcp") == 2


def test_refuses_regular_file(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for old, _ in _pairs(home):
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("x")
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert old.is_file()
        assert not new.exists()
    assert capsys.readouterr().err.count("py-brave-mcp") == 2


def test_refuses_other_uid(home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _make_old(home)
    monkeypatch.setattr(os, "getuid", lambda: home.stat().st_uid + 1)
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert old.is_dir()
        assert not new.exists()
    assert capsys.readouterr().err.count("py-brave-mcp") == 2


def test_exdev_warns_without_raising(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_old(home)

    def boom(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "rename", boom)
    migrate_legacy_data()
    for old, new in _pairs(home):
        assert old.is_dir()
        assert not new.exists()
    assert capsys.readouterr().err.count("py-brave-mcp") == 2


def test_one_failure_does_not_abort_other(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_old(home)
    real = os.rename

    def flaky(src: str | Path, dst: str | Path) -> None:
        if ".config" in str(src):
            raise OSError(errno.EXDEV, "cross-device")
        real(src, dst)

    monkeypatch.setattr(os, "rename", flaky)
    migrate_legacy_data()
    config_old, _ = _pairs(home)[0]
    _, data_new = _pairs(home)[1]
    assert config_old.is_dir()
    assert data_new.is_dir()


def test_idempotent(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _make_old(home)
    migrate_legacy_data()
    capsys.readouterr()
    migrate_legacy_data()
    assert capsys.readouterr().err == ""
    for old, new in _pairs(home):
        assert not old.exists()
        assert (new / "f.txt").is_file()


@pytest.mark.parametrize(
    ("env", "kept"),
    [
        ("BRAVE_MCP_SETTINGS", [0]),
        ("BRAVE_MCP_UPLOAD_DIR", [1]),
        ("BRAVE_MCP_SCREENSHOT_DIRS", [1]),
    ],
)
def test_env_override_skips(home: Path, monkeypatch: pytest.MonkeyPatch, env: str, kept: list[int]) -> None:
    _make_old(home)
    monkeypatch.setenv(env, str(home / "custom"))
    migrate_legacy_data()
    for i, (old, new) in enumerate(_pairs(home)):
        if i in kept:
            assert old.is_dir()
            assert not new.exists()
        else:
            assert not old.exists()
            assert new.is_dir()


def test_never_raises_when_home_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad(cls: type[Path]) -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", classmethod(bad))
    migrate_legacy_data()
