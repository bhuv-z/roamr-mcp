"""Tests for roamr_mcp.install (the `roamr-mcp install` CLI command).

Every test runs against a temporary HOME/XDG/COPILOT_HOME/PATH under tmp_path and
patches ``install.subprocess.run``; no real client CLI, uv tool install or real
config is ever executed or touched.
"""

from __future__ import annotations

import ast
import builtins
import importlib.metadata
import json
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import roamr_mcp.install as install
from roamr_mcp.install import (
    NAME_HEADLESS,
    NAME_VISIBLE,
    ClientPlan,
    Entry,
    InstallError,
    Runner,
)

SENTINEL = "SENTINEL_SECRET_123"
_REAL_IS_WSL = install._is_wsl
_FIXED_OWN = "1.2.3"


# --------------------------------------------------------------------------- fakes and fixtures


@dataclass
class FakeProc:
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    exc: BaseException | None = None


class FakeSubprocess:
    """Records argv and returns canned output; never executes anything."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.kwargs_list: list[dict[str, Any]] = []
        self.routes: list[tuple[Callable[[list[str]], bool], Callable[[list[str]], FakeProc]]] = []
        self.fallback: Callable[[list[str]], FakeProc] | None = None

    def reset(self) -> None:
        self.calls.clear()
        self.kwargs_list.clear()
        self.routes.clear()
        self.fallback = None

    def on(
        self,
        predicate: Callable[[list[str]], bool],
        response: FakeProc | Callable[[list[str]], FakeProc],
    ) -> None:
        responder = response if callable(response) else (lambda _argv: response)
        self.routes.append((predicate, responder))

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.kwargs_list.append(dict(kwargs))
        for predicate, responder in self.routes:
            if predicate(list(argv)):
                return self._complete(argv, responder(list(argv)))
        if self.fallback is not None:
            return self._complete(argv, self.fallback(list(argv)))
        raise AssertionError(f"unexpected subprocess call: {argv!r}")

    @staticmethod
    def _complete(argv: list[str], proc: FakeProc) -> subprocess.CompletedProcess[str]:
        if proc.exc is not None:
            raise proc.exc
        result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            list(argv), proc.returncode, proc.stdout, proc.stderr
        )
        return result


@dataclass
class Env:
    tmp: Path
    home: Path
    xdg: Path
    copilot: Path
    bin_dir: Path
    tool_bin: Path
    fake: FakeSubprocess

    def make_bin(self, name: str) -> Path:
        path = self.bin_dir / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
        return path


class FakeStdin:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Env:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    copilot = tmp_path / "copilot"
    bin_dir = tmp_path / "bin"
    tool_bin = tmp_path / "toolbin"
    for folder in (home, xdg, copilot, bin_dir, tool_bin):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(tool_bin))
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.setattr(install, "_is_wsl", lambda: False)
    fake = FakeSubprocess()
    monkeypatch.setattr(install.subprocess, "run", fake.run)  # type: ignore[attr-defined]
    result = Env(tmp_path, home, xdg, copilot, bin_dir, tool_bin, fake)
    result.make_bin("Xvfb")  # silence the headless warning unless a test removes it
    return result


def _own() -> str:
    return install._own_version()


def _route_dirs(env: Env, uv: Path) -> None:
    env.fake.on(lambda argv: argv == [str(uv), "tool", "dir", "--bin"], FakeProc(stdout=f"{env.tool_bin}\n"))
    env.fake.on(lambda argv: argv == [str(uv), "tool", "dir"], FakeProc(stdout=f"{env.tmp / 'tools'}\n"))


def _link_launcher(env: Env) -> None:
    """Install a uv-style launcher: `<bin>/roamr-mcp` -> `<tool dir>/roamr-mcp/bin/roamr-mcp`."""
    exe = env.tool_bin / install.PACKAGE
    exe.unlink(missing_ok=True)
    exe.symlink_to(_tool_launcher(env))


def _tool_launcher(env: Env) -> Path:
    """The real `<tool dir>/roamr-mcp/bin/roamr-mcp` target of a uv-style launcher symlink."""
    target = env.tmp / "tools" / install.PACKAGE / "bin" / install.PACKAGE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    return target


def _setup_installed(
    env: Env,
    *,
    version: str | None = None,
    exe_present: bool = True,
) -> tuple[Path, Path, Path]:
    """Create fake uv + executable; route `uv tool dir/list`; return (uv, exe, tool_bin)."""
    uv = env.make_bin("uv")
    exe = env.tool_bin / install.PACKAGE
    if exe_present:
        _link_launcher(env)
    shown = _own() if version is None else version
    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], FakeProc(stdout=f"{install.PACKAGE} v{shown}\n"))
    return uv, exe, env.tool_bin


def _route_uv(env: Env, uv: Path, *, shown: list[str], after_install: str | None, make_exe: bool = True) -> None:
    """Route `uv tool dir/list/install`; `list` shows `shown[0]` until install ran, then `after_install`."""
    state = {"installed": False}

    def do_install(_argv: list[str]) -> FakeProc:
        state["installed"] = True
        if make_exe:
            _link_launcher(env)
        return FakeProc()

    def listing(_argv: list[str]) -> FakeProc:
        version = after_install if state["installed"] else shown[0]
        return FakeProc(stdout=f"{install.PACKAGE} v{version}\n" if version else "")

    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], listing)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "install"], do_install)


def _json_file(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _entry_for(client: str, name: str, command: str, args: tuple[str, ...]) -> dict[str, Any]:
    return install._entry_json(client, Entry(name, command, args))


def _expected_print_snippet(client: str, exe: str) -> str:
    if client == "claude-code":
        visible = json.dumps({"type": "stdio", "command": exe, "args": []})
        headless = json.dumps({"type": "stdio", "command": exe, "args": ["--headless"]})
        return "\n".join(
            [
                f"claude mcp add-json -s user {NAME_VISIBLE} {shlex.quote(visible)}",
                f"claude mcp add-json -s user {NAME_HEADLESS} {shlex.quote(headless)}",
            ]
        )
    if client == "codex":
        return (
            f"[mcp_servers.{NAME_VISIBLE}]\ncommand = {json.dumps(exe)}\nargs = []\n\n"
            f'[mcp_servers.{NAME_HEADLESS}]\ncommand = {json.dumps(exe)}\nargs = ["--headless"]'
        )
    if client == "gemini":
        body: dict[str, Any] = {
            NAME_VISIBLE: {"command": exe, "args": []},
            NAME_HEADLESS: {"command": exe, "args": ["--headless"]},
        }
        return json.dumps({"mcpServers": body}, indent=2)
    if client == "cursor" or client == "vscode":
        body = {
            NAME_VISIBLE: {"type": "stdio", "command": exe, "args": [], "env": {}},
            NAME_HEADLESS: {"type": "stdio", "command": exe, "args": ["--headless"], "env": {}},
        }
        return json.dumps({"mcpServers": body}, indent=2)
    if client == "opencode":
        body = {
            NAME_VISIBLE: {"type": "local", "command": [exe], "environment": {}},
            NAME_HEADLESS: {"type": "local", "command": [exe, "--headless"], "environment": {}},
        }
        return json.dumps({"mcp": {"servers": body}}, indent=2)
    if client == "claude-desktop":
        body = {
            NAME_VISIBLE: {"command": exe, "args": [], "env": {}},
            NAME_HEADLESS: {"command": exe, "args": ["--headless"], "env": {}},
        }
        return json.dumps({"mcpServers": body}, indent=2)
    raise AssertionError(f"unexpected client {client!r}")


def _wsl_snippet(exe: str, distro: str) -> str:
    body: dict[str, Any] = {
        NAME_VISIBLE: {"command": "wsl.exe", "args": ["-d", distro, "--exec", exe], "env": {}},
        NAME_HEADLESS: {
            "command": "wsl.exe",
            "args": ["-d", distro, "--exec", exe, "--headless"],
            "env": {},
        },
    }
    return json.dumps({"mcpServers": body}, indent=2)


def _cursor_snippet(command: str, args: list[str], names: tuple[str, ...]) -> str:
    body: dict[str, Any] = {}
    for name in names:
        entry_args = [*args, "--headless"] if name == NAME_HEADLESS else list(args)
        body[name] = {"type": "stdio", "command": command, "args": entry_args, "env": {}}
    return json.dumps({"mcpServers": body}, indent=2)


# --------------------------------------------------------------------------- 1: --print golden snippets


@pytest.mark.parametrize(
    "client",
    ["claude-code", "codex", "gemini", "cursor", "vscode", "opencode", "claude-desktop"],
)
def test_01_print_golden_snippet_per_client(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    exe = str(env.tool_bin / install.PACKAGE)
    assert install.main(["--print", client]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == _expected_print_snippet(client, exe) + "\n"
    assert "roamr-visible" in captured.out
    assert "roamr-headless" in captured.out
    assert env.fake.calls == []
    assert list(env.home.rglob("*")) == []


# --------------------------------------------------------------------------- 2: --print rejects other options


@pytest.mark.parametrize(
    ("client", "extra"),
    [
        ("claude-code", ["--client", "cursor"]),
        ("claude-code", ["--mode", "headless"]),
        ("claude-code", ["--remove"]),
        ("claude-code", ["--yes"]),
        ("claude-code", ["--dry-run"]),
        ("claude-code", ["--runner", "uvx"]),
        ("claude-code", ["--upgrade"]),
        ("cursor", ["--mode", "visible"]),
    ],
)
def test_02_print_rejects_other_options(
    env: Env, capsys: pytest.CaptureFixture[str], client: str, extra: list[str]
) -> None:
    assert install.main(["--print", client, *extra]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "roamr-mcp install: --print cannot be combined with other options\n"
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 3: WSL


def test_03_wsl_golden_snippet(env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "_is_wsl", lambda: True)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    exe = str(env.tool_bin / install.PACKAGE)
    assert install.main(["--print", "claude-desktop"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == _wsl_snippet(exe, "Ubuntu-24.04") + "\n"
    assert install._wsl_distro() == "Ubuntu-24.04"
    monkeypatch.delenv("WSL_DISTRO_NAME")
    assert install._wsl_distro() == "<distro>"
    assert install.main(["--print", "claude-desktop"]) == 0
    captured = capsys.readouterr()
    assert captured.out == _wsl_snippet(exe, "<distro>") + "\n"


def test_03_wsl_seams(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert install._on_windows_fs(Path("/mnt/c/Users/name/mcp.json")) is True
    assert install._on_windows_fs(env.home / "mcp.json") is False

    monkeypatch.setattr(install, "_is_wsl", _REAL_IS_WSL)
    monkeypatch.setenv("WSL_DISTRO_NAME", "Debian")
    assert install._is_wsl() is True

    monkeypatch.delenv("WSL_DISTRO_NAME")

    class _WslProcPath:
        def __init__(self, _path: object) -> None:
            pass

        def read_text(self, **_kwargs: object) -> str:
            return "Linux version 5.15 microsoft-standard-WSL2"

    monkeypatch.setattr(install, "Path", _WslProcPath)
    assert _REAL_IS_WSL() is True

    class _NoProcPath:
        def __init__(self, _path: object) -> None:
            pass

        def read_text(self, **_kwargs: object) -> str:
            raise OSError("missing")

    monkeypatch.setattr(install, "Path", _NoProcPath)
    assert _REAL_IS_WSL() is False


# --------------------------------------------------------------------------- 4: parsing


def test_04_parse_client_groups_dedup_and_mode(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    claude = env.make_bin("claude")
    env.fake.on(
        lambda argv: argv == [str(claude), "mcp", "list"],
        FakeProc(stdout=""),
    )
    assert install.main(["--client", "claude-code", "cursor", "--mode", "headless", "--remove", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "claude-code: absent roamr-headless\ncursor: absent roamr-headless\n"

    env.fake.reset()
    env.fake.on(lambda argv: argv == [str(claude), "mcp", "list"], FakeProc(stdout=""))
    rc = install.main(
        [
            "--client",
            "claude-code",
            "cursor",
            "--client",
            "cursor",
            "vscode",
            "--mode",
            "visible",
            "--remove",
            "--yes",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "claude-code: absent roamr-visible\ncursor: absent roamr-visible\nvscode: absent roamr-visible\n"
    )
    assert len(env.fake.calls) == 1


def test_04_parse_unknown_client_is_usage_error(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert install.main(["--client", "bogus", "--remove"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid choice: 'bogus'" in captured.err
    assert env.fake.calls == []


@pytest.mark.parametrize("stray", ["--headless", "--bridge", "--stop", "done"])
def test_04_parse_stray_arguments(env: Env, capsys: pytest.CaptureFixture[str], stray: str) -> None:
    assert install.main(["--client", "cursor", stray]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"roamr-mcp install: unexpected argument {stray!r}; server flags and admin commands are not install options\n"
    )
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 5: no --client


def test_05_no_client_tty_and_non_tty_exit_2(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_err = (
        "roamr-mcp install: no client selected; pass --client C [C ...] "
        "(choices: claude-code, codex, gemini, cursor, vscode, opencode, claude-desktop)\n"
    )
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    assert install.main([]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", expected_err)

    monkeypatch.setattr(sys, "stdin", FakeStdin(True))
    assert install.main([]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", expected_err)
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 6: runner installed


def test_06_runner_installed_seams(env: Env) -> None:
    own = _own()
    assert install._own_version() == importlib.metadata.version(install.PACKAGE)

    with pytest.raises(InstallError, match="uv not found on PATH"):
        install._resolve_runner("installed", False, False)

    uv = env.make_bin("uv")
    exe = env.tool_bin / install.PACKAGE
    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], FakeProc(stdout=""))
    runner = install._resolve_runner("installed", False, False)
    assert runner == Runner(
        str(exe),
        (),
        [str(uv), "tool", "install", f"{install.PACKAGE}=={own}"],
        f"would run: uv tool install {install.PACKAGE}=={own}",
    )
    assert env.fake.calls == [
        [str(uv), "tool", "dir", "--bin"],
        [str(uv), "tool", "dir"],
        [str(uv), "tool", "list"],
    ]

    _link_launcher(env)
    env.fake.reset()
    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], FakeProc(stdout=f"{install.PACKAGE} v{own}\n"))
    same = install._resolve_runner("installed", False, False)
    assert same == Runner(str(exe), ())
    assert same.install_argv is None

    env.fake.reset()
    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], FakeProc(stdout=f"{install.PACKAGE} v0.0.1\n"))
    with pytest.raises(InstallError) as mismatch:
        install._resolve_runner("installed", False, False)
    assert str(mismatch.value) == (
        f"installed {install.PACKAGE} is 0.0.1, this build is {own}; stopping before any change. "
        "Re-run with --upgrade to install this build."
    )

    upgrade = install._resolve_runner("installed", True, False)
    assert upgrade.install_argv == [str(uv), "tool", "install", f"{install.PACKAGE}=={own}"]

    env.fake.reset()
    _route_dirs(env, uv)
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "list"], FakeProc(stdout=f"{install.PACKAGE} v99.0.0\n"))
    with pytest.raises(InstallError) as downgrade:
        install._resolve_runner("installed", True, False)
    assert str(downgrade.value) == (f"installed {install.PACKAGE} 99.0.0 is newer than {own}; refusing to downgrade")

    env.fake.reset()
    env.fake.on(lambda argv: argv[:3] == [str(uv), "tool", "dir"], FakeProc(stdout="relative/bin\n"))
    with pytest.raises(InstallError, match="uv reported an unusable tool bin directory"):
        install._resolve_runner("installed", False, False)


def test_06_runner_missing_exe_installs_then_rechecks(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    own = _own()
    uv, exe, _tool_bin = _setup_installed(env, exe_present=False)
    exe.unlink(missing_ok=True)
    install_argv = [str(uv), "tool", "install", f"{install.PACKAGE}=={own}"]

    def do_install(_argv: list[str]) -> FakeProc:
        _link_launcher(env)
        return FakeProc()

    env.fake.on(lambda argv: argv == install_argv, do_install)
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert env.fake.calls == [
        [str(uv), "tool", "dir", "--bin"],
        [str(uv), "tool", "dir"],
        [str(uv), "tool", "list"],
        install_argv,
        [str(uv), "tool", "list"],
    ]
    assert config.is_file()
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data == {"mcpServers": {NAME_VISIBLE: _entry_for("cursor", NAME_VISIBLE, str(exe), ())}}


def test_06_runner_same_version_skips_install(env: Env) -> None:
    uv, _exe, _ = _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert env.fake.calls == [
        [str(uv), "tool", "dir", "--bin"],
        [str(uv), "tool", "dir"],
        [str(uv), "tool", "list"],
    ]
    assert config.is_file()


def test_06_runner_mismatch_stops_even_with_yes(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    own = _own()
    uv, _exe, _ = _setup_installed(env, version="0.0.1")
    config = env.home / ".cursor" / "mcp.json"
    assert install.main(["--client", "cursor", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"roamr-mcp install: installed {install.PACKAGE} is 0.0.1, this build is {own}; "
        "stopping before any change. Re-run with --upgrade to install this build.\n"
    )
    assert not config.exists()
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)


def test_06_runner_upgrade_installs(env: Env) -> None:
    own = _own()
    uv, _exe, _ = _setup_installed(env, version="0.0.1")
    env.fake.routes.clear()
    _route_uv(env, uv, shown=["0.0.1"], after_install=own)
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 0
    assert [str(uv), "tool", "install", f"{install.PACKAGE}=={own}"] in env.fake.calls
    assert config.is_file()


def test_06_runner_newer_refuses_downgrade(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    own = _own()
    _uv, _exe, _ = _setup_installed(env, version="99.0.0")
    config = env.home / ".cursor" / "mcp.json"
    assert install.main(["--client", "cursor", "--upgrade", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"roamr-mcp install: installed {install.PACKAGE} 99.0.0 is newer than {own}; refusing to downgrade\n"
    )
    assert not config.exists()
    uv_path = str(env.bin_dir / "uv")
    assert env.fake.calls == [
        [uv_path, "tool", "dir", "--bin"],
        [uv_path, "tool", "dir"],
        [uv_path, "tool", "list"],
    ]


# --------------------------------------------------------------------------- 7: runner uvx


def test_07_runner_uvx_and_missing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    own = _own()
    with pytest.raises(InstallError, match="uvx not found on PATH"):
        install._resolve_runner("uvx", False, False)
    assert install.main(["--client", "cursor", "--runner", "uvx", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "roamr-mcp install: uvx not found on PATH\n"

    uvx = env.make_bin("uvx")
    runner = install._resolve_runner("uvx", False, False)
    assert runner == Runner(str(uvx), (f"{install.PACKAGE}=={own}",))
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    assert (
        config.read_text(encoding="utf-8")
        == _cursor_snippet(str(uvx), [f"{install.PACKAGE}=={own}"], (NAME_VISIBLE,)) + "\n"
    )
    assert env.fake.calls == []


def test_07_print_runner_pure_lookup(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    own = _own()
    assert install._print_runner("installed") == (str(env.tool_bin / install.PACKAGE), ())
    assert install._print_runner("uvx") == ("<absolute-path-to-uvx>", (f"{install.PACKAGE}=={own}",))
    uvx = env.make_bin("uvx")
    assert install._print_runner("uvx") == (str(uvx), (f"{install.PACKAGE}=={own}",))

    monkeypatch.delenv("UV_TOOL_BIN_DIR")
    monkeypatch.setenv("XDG_BIN_HOME", str(env.tmp / "xdgbin"))
    assert install._print_runner("installed") == (str((env.tmp / "xdgbin" / install.PACKAGE).absolute()), ())
    monkeypatch.delenv("XDG_BIN_HOME")
    assert install._print_runner("installed") == (
        str((env.home / ".local" / "bin" / install.PACKAGE).absolute()),
        (),
    )
    assert env.fake.calls == []
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------- 8: CLI-backed add


def test_08_cli_add_argv_golden(env: Env) -> None:
    entries = install._build_entries([NAME_VISIBLE, NAME_HEADLESS], "/opt/exe", ())
    assert install._cli_add_argv("claude-code", "/usr/bin/claude", entries[NAME_VISIBLE]) == [
        "/usr/bin/claude",
        "mcp",
        "add-json",
        "-s",
        "user",
        NAME_VISIBLE,
        json.dumps(_entry_for("claude-code", NAME_VISIBLE, "/opt/exe", ())),
    ]
    assert install._cli_add_argv("codex", "/usr/bin/codex", entries[NAME_VISIBLE]) == [
        "/usr/bin/codex",
        "mcp",
        "add",
        NAME_VISIBLE,
        "--",
        "/opt/exe",
    ]
    assert install._cli_add_argv("codex", "/usr/bin/codex", entries[NAME_HEADLESS]) == [
        "/usr/bin/codex",
        "mcp",
        "add",
        NAME_HEADLESS,
        "--",
        "/opt/exe",
        "--headless",
    ]
    assert install._cli_add_argv("gemini", "/usr/bin/gemini", entries[NAME_VISIBLE]) == [
        "/usr/bin/gemini",
        "mcp",
        "add",
        "-s",
        "user",
        NAME_VISIBLE,
        "/opt/exe",
        "--",
    ]
    assert install._cli_add_argv("gemini", "/usr/bin/gemini", entries[NAME_HEADLESS]) == [
        "/usr/bin/gemini",
        "mcp",
        "add",
        "-s",
        "user",
        NAME_HEADLESS,
        "/opt/exe",
        "--",
        "--headless",
    ]


def test_08_cli_query_before_add_and_identical_skip(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    entries = install._build_entries([NAME_VISIBLE, NAME_HEADLESS], "/opt/exe", ())
    names = [NAME_VISIBLE, NAME_HEADLESS]
    for client, binary_name in (
        ("claude-code", "claude"),
        ("codex", "codex"),
        ("gemini", "gemini"),
    ):
        env.fake.reset()
        binary = env.make_bin(binary_name)
        list_argv = [str(binary), "mcp", "list"] + (["--json"] if client == "codex" else [])

        def matches(argv: list[str], expected: list[str] = list_argv) -> bool:
            return argv == expected

        env.fake.on(matches, FakeProc(stdout="[]" if client == "codex" else ""))

        def is_write(argv: list[str], b: str = str(binary)) -> bool:
            return argv[:2] == [b, "mcp"] and argv[2] in ("add", "add-json", "remove")

        env.fake.on(is_write, FakeProc())
        plan = install._plan_cli(client, entries, names, False)
        assert plan.actions == {NAME_VISIBLE: "add", NAME_HEADLESS: "add"}
        assert plan.snippet is not None
        assert plan.error is None
        applier = plan.applier
        assert applier is not None
        applier()
        assert env.fake.calls[0] == list_argv
        assert len(env.fake.calls) == 3
        assert env.fake.calls[1] == install._cli_add_argv(client, str(binary), entries[NAME_VISIBLE])
        assert env.fake.calls[2] == install._cli_add_argv(client, str(binary), entries[NAME_HEADLESS])


def test_08_cli_identical_and_changed(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    entries = install._build_entries([NAME_VISIBLE, NAME_HEADLESS], "/opt/exe", ())
    names = [NAME_VISIBLE, NAME_HEADLESS]
    claude = env.make_bin("claude")
    list_argv = [str(claude), "mcp", "list"]
    same_out = f"{NAME_VISIBLE}: /opt/exe (stdio)\n{NAME_HEADLESS}: /opt/exe --headless (stdio)\n"
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=same_out))
    same = install._plan_cli("claude-code", entries, names, False)
    assert same.actions == {NAME_VISIBLE: "same", NAME_HEADLESS: "same"}
    assert same.applier is None
    assert env.fake.calls == [list_argv]

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=f"{NAME_VISIBLE}: /old/exe (stdio)\n"))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "add-json"], FakeProc())
    changed = install._plan_cli("claude-code", entries, names, False)
    assert changed.actions == {NAME_VISIBLE: "change", NAME_HEADLESS: "add"}
    applier = changed.applier
    assert applier is not None
    applier()
    assert env.fake.calls == [
        list_argv,
        install._cli_add_argv("claude-code", str(claude), entries[NAME_VISIBLE]),
        install._cli_add_argv("claude-code", str(claude), entries[NAME_HEADLESS]),
    ]

    codex = env.make_bin("codex")
    env.fake.reset()
    codex_list = [str(codex), "mcp", "list", "--json"]
    codex_same = json.dumps(
        [
            {"name": NAME_VISIBLE, "transport": {"command": "/opt/exe", "args": []}},
            {"name": NAME_HEADLESS, "transport": {"command": "/opt/exe", "args": ["--headless"]}},
        ]
    )
    env.fake.on(lambda argv: argv == codex_list, FakeProc(stdout=codex_same))
    plan = install._plan_cli("codex", entries, names, False)
    assert plan.actions == {NAME_VISIBLE: "same", NAME_HEADLESS: "same"}
    assert plan.applier is None

    env.fake.reset()
    env.fake.on(lambda argv: argv == codex_list, FakeProc(stdout="[]"))
    env.fake.on(lambda argv: argv[:3] == [str(codex), "mcp", "add"], FakeProc())
    codex_add = install._plan_cli("codex", entries, [NAME_VISIBLE], False)
    applier = codex_add.applier
    assert applier is not None
    applier()
    assert env.fake.calls[1] == [
        str(codex),
        "mcp",
        "add",
        NAME_VISIBLE,
        "--",
        "/opt/exe",
    ]

    gemini = env.make_bin("gemini")
    env.fake.reset()
    gemini_list = [str(gemini), "mcp", "list"]
    env.fake.on(lambda argv: argv == gemini_list, FakeProc(stdout=f"{NAME_VISIBLE}: /old/exe (stdio)\n"))
    env.fake.on(lambda argv: argv[:3] == [str(gemini), "mcp", "add"], FakeProc())
    gemini_plan = install._plan_cli("gemini", entries, [NAME_VISIBLE], False)
    assert gemini_plan.actions == {NAME_VISIBLE: "change"}
    applier = gemini_plan.applier
    assert applier is not None
    applier()
    assert env.fake.calls[1] == [
        str(gemini),
        "mcp",
        "add",
        "-s",
        "user",
        NAME_VISIBLE,
        "/opt/exe",
        "--",
    ]
    assert capsys.readouterr().out == ""


def test_08_cli_main_add_and_confirm(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uvx = env.make_bin("uvx")
    claude = env.make_bin("claude")
    list_argv = [str(claude), "mcp", "list"]
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=""))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "add-json"], FakeProc())
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "claude-code: added roamr-visible\n" in captured.out
    assert env.fake.calls[0] == list_argv
    assert env.fake.calls[1] == install._cli_add_argv(
        "claude-code", str(claude), Entry(NAME_VISIBLE, str(uvx), (f"{install.PACKAGE}=={_own()}",))
    )

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=f"{NAME_VISIBLE}: /old/exe (stdio)\n"))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "add-json"], FakeProc())
    monkeypatch.setattr(sys, "stdin", FakeStdin(True))
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr(builtins, "input", answer)
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx"]) == 0
    assert prompts == ["Apply these changes? [y/N] "]
    assert env.fake.calls[0] == list_argv
    assert env.fake.calls[1][:3] == [str(claude), "mcp", "add-json"]
    assert capsys.readouterr().err == ""

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=""))
    monkeypatch.setattr(builtins, "input", lambda _p: "n")
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "roamr-mcp install: aborted; nothing written\n"
    assert env.fake.calls == [list_argv]


# --------------------------------------------------------------------------- 9: CLI-backed remove


def test_09_cli_remove_argv_golden(env: Env) -> None:
    assert install._cli_remove_argv("claude-code", "/usr/bin/claude", NAME_VISIBLE) == [
        "/usr/bin/claude",
        "mcp",
        "remove",
        "-s",
        "user",
        NAME_VISIBLE,
    ]
    assert install._cli_remove_argv("codex", "/usr/bin/codex", NAME_VISIBLE) == [
        "/usr/bin/codex",
        "mcp",
        "remove",
        NAME_VISIBLE,
    ]
    assert install._cli_remove_argv("gemini", "/usr/bin/gemini", NAME_HEADLESS) == [
        "/usr/bin/gemini",
        "mcp",
        "remove",
        "-s",
        "user",
        NAME_HEADLESS,
    ]


def test_09_cli_remove_present_absent_and_unrelated(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    names = [NAME_VISIBLE, NAME_HEADLESS]
    claude = env.make_bin("claude")
    list_argv = [str(claude), "mcp", "list"]
    listing = (
        f"{NAME_VISIBLE}: /opt/exe (stdio)\n"
        "other-server: /opt/other (stdio)\n"
        f"{NAME_HEADLESS}: /opt/exe --headless (stdio)\n"
    )
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=listing))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "remove"], FakeProc())
    entries = {name: Entry(name, "", ()) for name in names}
    plan = install._plan_cli("claude-code", entries, names, True)
    assert plan.snippet is None
    assert plan.actions == {NAME_VISIBLE: "remove", NAME_HEADLESS: "remove"}
    applier = plan.applier
    assert applier is not None
    applier()
    assert env.fake.calls == [
        list_argv,
        install._cli_remove_argv("claude-code", str(claude), NAME_VISIBLE),
        install._cli_remove_argv("claude-code", str(claude), NAME_HEADLESS),
    ]
    assert all("other-server" not in argv for call in env.fake.calls for argv in call)
    assert "other-server" not in capsys.readouterr().out

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout="other-server: /opt/other (stdio)\n"))
    absent = install._plan_cli("claude-code", entries, names, True)
    assert absent.actions == {NAME_VISIBLE: "absent", NAME_HEADLESS: "absent"}
    assert absent.applier is None

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=listing))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "remove"], FakeProc())
    assert install.main(["--remove", "--yes", "--client", "claude-code", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "claude-code: remove roamr-visible\n"
        "claude-code: remove roamr-headless\n"
        "claude-code: removed roamr-visible, roamr-headless\n"
    )
    assert env.fake.calls[1][:3] == [str(claude), "mcp", "remove"]

    env.fake.reset()
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout="other-server: /opt/other (stdio)\n"))
    assert install.main(["--remove", "--yes", "--client", "claude-code", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "claude-code: absent roamr-visible, roamr-headless\n"
    assert len(env.fake.calls) == 1


# --------------------------------------------------------------------------- 10: CLI binary missing


@pytest.mark.parametrize(
    ("client", "binary"),
    [("claude-code", "claude"), ("codex", "codex"), ("gemini", "gemini")],
)
def test_10_cli_binary_missing_fails(env: Env, capsys: pytest.CaptureFixture[str], client: str, binary: str) -> None:
    entries = install._build_entries([NAME_VISIBLE], "/opt/exe", ())
    plan = install._plan_cli(client, entries, [NAME_VISIBLE], False)
    assert plan.error == f"{binary} CLI not found on PATH"
    assert plan.actions == {}
    assert plan.applier is None

    env.make_bin("uvx")
    assert install.main(["--client", client, "--mode", "visible", "--runner", "uvx", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == f"{client}: failed ({binary} CLI not found on PATH)\n"
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 11: file merge strict JSON


def test_11_file_merge_existing_preserves_unrelated(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    exe = env.tool_bin / install.PACKAGE
    _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    initial = {
        "mcpServers": {
            "unrelated": {"command": "keep", "args": ["--x"], "env": {"K": "V"}},
        },
        "top": {"nested": [1, 2, {"a": True}]},
    }
    _json_file(config, initial)
    before = config.read_bytes()
    assert install.main(["--client", "cursor", "--mode", "both", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        f"cursor: add roamr-visible -> {exe}\n"
        f"cursor: add roamr-headless -> {exe} --headless\n"
        "cursor: added roamr-visible, roamr-headless\n"
        "Note: headless mode requires Xvfb.\n"
    )
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data == {
        "mcpServers": {
            "unrelated": {"command": "keep", "args": ["--x"], "env": {"K": "V"}},
            NAME_VISIBLE: _entry_for("cursor", NAME_VISIBLE, str(exe), ()),
            NAME_HEADLESS: _entry_for("cursor", NAME_HEADLESS, str(exe), ("--headless",)),
        },
        "top": {"nested": [1, 2, {"a": True}]},
    }
    backups = list(config.parent.glob(f"{config.name}.roamr-bak-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == before


def test_11_file_merge_identical_skipped_no_write(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    exe = env.tool_bin / install.PACKAGE
    _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    desired = {
        "mcpServers": {
            "unrelated": {"command": "keep"},
            NAME_VISIBLE: _entry_for("cursor", NAME_VISIBLE, str(exe), ()),
            NAME_HEADLESS: _entry_for("cursor", NAME_HEADLESS, str(exe), ("--headless",)),
        }
    }
    _json_file(config, desired)
    before = config.read_bytes()
    assert install.main(["--client", "cursor", "--mode", "both", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "cursor: skipped roamr-visible, roamr-headless (already up to date)\nNote: headless mode requires Xvfb.\n"
    )
    assert config.read_bytes() == before
    assert list(config.parent.glob("*.roamr-bak-*")) == []
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


def test_11_file_merge_changed_prompts(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = env.tool_bin / install.PACKAGE
    _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    initial = {
        "mcpServers": {
            "unrelated": {"command": "keep"},
            NAME_VISIBLE: {
                "type": "stdio",
                "command": "/old/exe",
                "args": [],
                "env": {},
            },
        }
    }
    _json_file(config, initial)
    monkeypatch.setattr(sys, "stdin", FakeStdin(True))
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "yes"

    monkeypatch.setattr(builtins, "input", answer)
    assert install.main(["--client", "cursor", "--mode", "visible"]) == 0
    assert prompts == ["Apply these changes? [y/N] "]
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["mcpServers"]["unrelated"] == {"command": "keep"}
    assert data["mcpServers"][NAME_VISIBLE] == _entry_for("cursor", NAME_VISIBLE, str(exe), ())
    assert list(config.parent.glob("*.roamr-bak-*"))
    assert capsys.readouterr().err == ""


def test_11_file_clients_paths_and_nesting(env: Env) -> None:
    exe = env.tool_bin / install.PACKAGE
    _setup_installed(env)

    vscode_cfg = env.copilot / "mcp-config.json"
    assert install.main(["--client", "vscode", "--mode", "visible", "--yes"]) == 0
    assert json.loads(vscode_cfg.read_text(encoding="utf-8")) == {
        "mcpServers": {NAME_VISIBLE: _entry_for("vscode", NAME_VISIBLE, str(exe), ())}
    }

    opencode_cfg = env.home / ".config" / "opencode" / "opencode.json"
    opencode_cfg.parent.mkdir(parents=True, exist_ok=True)
    _json_file(opencode_cfg, {"mcp": {"servers": {"keep": {"type": "local", "command": ["x"]}}}, "other": 1})
    assert install.main(["--client", "opencode", "--mode", "headless", "--yes"]) == 0
    assert json.loads(opencode_cfg.read_text(encoding="utf-8")) == {
        "mcp": {
            "servers": {
                "keep": {"type": "local", "command": ["x"]},
                NAME_HEADLESS: _entry_for("opencode", NAME_HEADLESS, str(exe), ("--headless",)),
            }
        },
        "other": 1,
    }

    desktop_cfg = env.home / ".config" / "Claude" / "claude_desktop_config.json"
    desktop_cfg.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "claude-desktop", "--mode", "visible", "--yes"]) == 0
    assert json.loads(desktop_cfg.read_text(encoding="utf-8")) == {
        "mcpServers": {NAME_VISIBLE: _entry_for("claude-desktop", NAME_VISIBLE, str(exe), ())}
    }


# --------------------------------------------------------------------------- 12: new file 0600


def test_12_new_file_mode_0600_no_backup(env: Env) -> None:
    exe = env.tool_bin / install.PACKAGE
    _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "headless", "--yes"]) == 0
    assert config.is_file()
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert config.read_text(encoding="utf-8") == _cursor_snippet(str(exe), [], (NAME_HEADLESS,)) + "\n"
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


# --------------------------------------------------------------------------- 13/14: JSONC / duplicate / nonfinite


@pytest.mark.parametrize(
    "raw",
    [
        '{\n  // comment\n  "mcpServers": {}\n}\n',
        '{"mcpServers": {"a": 1,},}\n',
        '{"mcpServers": {}, "mcpServers": {}}\n',
        '{"mcpServers": {"x": NaN}}\n',
        '{"mcpServers": {"x": Infinity}}\n',
        '{"mcpServers": {"x": -Infinity}}\n',
        '{"mcpServers": {"x": 1e999}}\n',
    ],
)
def test_13_14_non_strict_json_refused_printed_no_write(env: Env, capsys: pytest.CaptureFixture[str], raw: str) -> None:
    _setup_installed(env)
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(raw, encoding="utf-8")
    before = config.read_bytes()
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    note = "config file is not strict JSON (comments, trailing commas, duplicate keys or unusual values)"
    assert captured.out.startswith(f"cursor: printed ({note}; not written)\n")
    assert captured.out.endswith(_cursor_snippet(str(env.tool_bin / install.PACKAGE), [], (NAME_VISIBLE,)) + "\n")
    assert config.read_bytes() == before
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


# --------------------------------------------------------------------------- 15/16: symlink / non-regular


def test_15_symlink_refused_target_untouched(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    _setup_installed(env)
    target = env.tmp / "real-config.json"
    target.write_text('{"mcpServers": {"other": {}}}\n', encoding="utf-8")
    before = target.read_bytes()
    link = env.home / ".cursor" / "mcp.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    assert install._read_state(link).problem == "config file is a symlink"
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.startswith("cursor: printed (config file is a symlink; not written)\n")
    assert link.is_symlink()
    assert target.read_bytes() == before
    assert sorted(p.name for p in link.parent.iterdir()) == ["mcp.json"]


def test_16_non_regular_fifo_refused(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    _setup_installed(env)
    fifo = env.home / ".cursor" / "mcp.json"
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo)
    assert install._read_state(fifo).problem == "config file is not a regular file"
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.startswith("cursor: printed (config file is not a regular file; not written)\n")
    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert sorted(p.name for p in fifo.parent.iterdir()) == ["mcp.json"]


# --------------------------------------------------------------------------- 17: atomic write


def test_17_atomic_write_temp_cleaned_mode_preserved_backup_distinct(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    atomic_dir = env.tmp / "atomic"
    atomic_dir.mkdir()
    path = atomic_dir / "config.json"
    path.write_bytes(b'{"a": 1}\n')
    path.chmod(0o640)
    state = install._read_state(path)
    assert state.exists is True
    assert state.problem is None
    assert state.mode == 0o640
    assert state.data == {"a": 1}

    install._atomic_write(state, '{"a": 2}\n')
    assert path.read_bytes() == b'{"a": 2}\n'
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    entries = sorted(p.name for p in path.parent.iterdir())
    backups = [name for name in entries if name.startswith(f"{path.name}.roamr-bak-")]
    assert len(backups) == 1
    assert sorted(entries) == sorted([path.name, backups[0]])
    backup = path.parent / backups[0]
    assert backup.read_bytes() == b'{"a": 1}\n'
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640
    assert not any(".roamr-tmp" in name for name in entries)

    monkeypatch.setattr(install.time, "time_ns", lambda: 123456789)  # type: ignore[attr-defined]
    state2 = install._read_state(path)
    install._atomic_write(state2, '{"a": 3}\n')
    assert path.read_bytes() == b'{"a": 3}\n'
    backups = sorted(p.name for p in path.parent.glob(f"{path.name}.roamr-bak-*"))
    assert len(backups) == 2
    assert len(set(backups)) == 2
    assert {p.read_bytes() for p in path.parent.glob(f"{path.name}.roamr-bak-*")} == {
        b'{"a": 1}\n',
        b'{"a": 2}\n',
    }
    assert sorted(p.name for p in path.parent.iterdir()) == sorted([path.name, *backups])

    new_dir = env.tmp / "fresh"
    new_dir.mkdir()
    new_path = new_dir / "new.json"
    new_state = install._read_state(new_path)
    assert new_state.exists is False
    assert new_state.problem is None
    install._atomic_write(new_state, "fresh\n")
    assert new_path.read_text(encoding="utf-8") == "fresh\n"
    assert stat.S_IMODE(new_path.stat().st_mode) == 0o600
    assert sorted(p.name for p in new_dir.iterdir()) == ["new.json"]


# --------------------------------------------------------------------------- 18: concurrent edit


def test_18_concurrent_edit_between_plan_and_apply(env: Env) -> None:
    entries = install._build_entries([NAME_VISIBLE], str(env.tool_bin / install.PACKAGE), ())
    config = env.home / ".cursor" / "mcp.json"
    _json_file(config, {"mcpServers": {}})
    plan = install._plan_file("cursor", entries, [NAME_VISIBLE], False, None)
    assert plan.actions == {NAME_VISIBLE: "add"}
    applier = plan.applier
    assert applier is not None
    concurrent = b'{"mcpServers": {}, "concurrent": true}\n'
    config.write_bytes(concurrent)
    with pytest.raises(InstallError) as excinfo:
        applier()
    assert "config file changed since it was read; nothing written" in str(excinfo.value)
    assert config.read_bytes() == concurrent
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


def test_18_concurrent_creation_aborts_new_file(
    env: Env,
) -> None:
    entries = install._build_entries([NAME_VISIBLE], str(env.tool_bin / install.PACKAGE), ())
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    plan = install._plan_file("cursor", entries, [NAME_VISIBLE], False, None)
    applier = plan.applier
    assert applier is not None
    created = b'{"mcpServers": {}, "created": true}\n'
    config.write_bytes(created)
    with pytest.raises(InstallError) as excinfo:
        applier()
    assert "config file was created concurrently; nothing written" in str(excinfo.value)
    assert config.read_bytes() == created
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


# --------------------------------------------------------------------------- 19: --remove file client


def test_19_remove_file_client(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    config = env.home / ".cursor" / "mcp.json"
    initial = {
        "mcpServers": {
            "unrelated": {"command": "keep"},
            NAME_VISIBLE: {"type": "stdio", "command": "/old", "args": [], "env": {}},
            NAME_HEADLESS: {"type": "stdio", "command": "/old", "args": ["--headless"], "env": {}},
        },
        "top": [1, 2],
    }
    _json_file(config, initial)
    assert install.main(["--remove", "--yes", "--client", "cursor", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "cursor: remove roamr-visible\ncursor: remove roamr-headless\ncursor: removed roamr-visible, roamr-headless\n"
    )
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "mcpServers": {"unrelated": {"command": "keep"}},
        "top": [1, 2],
    }
    assert len(list(config.parent.glob(f"{config.name}.roamr-bak-*"))) == 1
    assert env.fake.calls == []

    _json_file(config, {"mcpServers": {"unrelated": {"command": "keep"}}})
    before = config.read_bytes()
    assert install.main(["--remove", "--yes", "--client", "cursor", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "cursor: absent roamr-visible, roamr-headless\n"
    assert config.read_bytes() == before
    assert len(list(config.parent.glob(f"{config.name}.roamr-bak-*"))) == 1

    config.unlink()
    assert install.main(["--remove", "--yes", "--client", "cursor", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "cursor: absent roamr-visible, roamr-headless\n"
    assert not config.exists()

    desktop_dir = env.home / ".config" / "Claude"
    desktop_dir.mkdir(parents=True)
    desktop_cfg = desktop_dir / "claude_desktop_config.json"
    assert install.main(["--remove", "--yes", "--client", "claude-desktop"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "claude-desktop: absent roamr-visible, roamr-headless\n"
    assert not desktop_cfg.exists()


def test_19_remove_file_when_dir_missing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    config_dir = env.home / ".cursor"
    assert not config_dir.exists()
    assert install.main(["--remove", "--yes", "--client", "cursor", "--mode", "both"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == "cursor: absent roamr-visible, roamr-headless\n"
    assert not config_dir.exists()
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 20: non-TTY confirmation


def test_20_non_tty_confirm_exit_1_before_write_and_subprocess(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uvx = env.make_bin("uvx")
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    assert install.main(["--client", "cursor", "--mode", "visible", "--runner", "uvx"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ("roamr-mcp install: confirmation required but stdin is not a terminal; re-run with --yes\n")
    assert captured.out == (f"cursor: add roamr-visible -> {uvx} {install.PACKAGE}=={_own()}\n")
    assert not config.exists()
    assert env.fake.calls == []
    assert sorted(p.name for p in config.parent.iterdir()) == []


def test_20_confirm_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr(builtins, "input", answer)
    assert install._confirm("Q? ") is True
    assert prompts == ["Q? "]
    assert install._confirm("Q? ") is True

    for reply in ("n", "", "no", "maybe"):
        monkeypatch.setattr(builtins, "input", lambda _p, reply=reply: reply)
        assert install._confirm("Q? ") is False

    def eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr(builtins, "input", eof)
    assert install._confirm("Q? ") is False


# --------------------------------------------------------------------------- 21: --dry-run


def test_21_dry_run_prints_no_write_no_prompt(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uvx = env.make_bin("uvx")
    own = _own()
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    assert install.main(["--dry-run", "--client", "cursor", "--mode", "visible", "--runner", "uvx"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    snippet = _cursor_snippet(str(uvx), [f"{install.PACKAGE}=={own}"], (NAME_VISIBLE,))
    assert captured.out == (
        f"cursor: add roamr-visible -> {uvx} {install.PACKAGE}=={own}\n"
        f"cursor: snippet (file: {config})\n"
        f"{snippet}\n"
        "dry run: nothing written\n"
    )
    assert not config.exists()
    assert env.fake.calls == []
    assert sorted(p.name for p in config.parent.iterdir()) == []


def test_21_dry_run_client_error_exit_1(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.make_bin("uvx")
    assert install.main(["--dry-run", "--client", "claude-code", "--mode", "headless", "--runner", "uvx"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == ("claude-code: failed (claude CLI not found on PATH)\ndry run: nothing written\n")
    assert env.fake.calls == []


# --------------------------------------------------------------------------- 22: sanitization


def test_22_file_config_secret_never_printed(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.make_bin("uvx")
    config = env.home / ".cursor" / "mcp.json"
    secret_entry = {"command": "x", "env": {"TOKEN": SENTINEL}}
    scenarios: list[tuple[list[str], dict[str, Any]]] = [
        (
            ["--client", "cursor", "--mode", "visible", "--runner", "uvx", "--yes"],
            {"mcpServers": {"other": secret_entry}, "note": SENTINEL},
        ),
        (
            ["--client", "cursor", "--mode", "visible", "--runner", "uvx", "--yes"],
            {
                "mcpServers": {
                    NAME_VISIBLE: {
                        "type": "stdio",
                        "command": f"/old/{SENTINEL}",
                        "args": [],
                        "env": {"TOKEN": SENTINEL},
                    },
                    "other": secret_entry,
                }
            },
        ),
        (
            ["--remove", "--yes", "--client", "cursor", "--mode", "both"],
            {
                "mcpServers": {
                    NAME_VISIBLE: {"type": "stdio", "command": "/x", "args": [], "env": {}},
                    NAME_HEADLESS: {"type": "stdio", "command": "/x", "args": ["--headless"], "env": {}},
                    "other": secret_entry,
                }
            },
        ),
        (
            ["--dry-run", "--client", "cursor", "--mode", "visible", "--runner", "uvx"],
            {"mcpServers": {"other": secret_entry}},
        ),
        (
            ["--print", "cursor"],
            {"mcpServers": {"other": secret_entry}},
        ),
    ]
    for argv, fixture in scenarios:
        _json_file(config, fixture)
        rc = install.main(argv)
        captured = capsys.readouterr()
        assert SENTINEL not in captured.out
        assert SENTINEL not in captured.err
        if "--dry-run" not in argv and "--print" not in argv:
            assert rc == 0
    # invalid JSON with secret also must not leak
    config.write_text(f'{{"mcpServers": {{"x": {SENTINEL}}}}}\n', encoding="utf-8")
    assert install.main(["--client", "cursor", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err


def test_22_cli_list_secret_never_printed(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.make_bin("uvx")
    claude = env.make_bin("claude")
    list_argv = [str(claude), "mcp", "list"]
    add_argv_prefix = [str(claude), "mcp", "add-json"]
    remove_argv_prefix = [str(claude), "mcp", "remove"]

    def setup_listing(output: str, returncode: int = 0) -> None:
        env.fake.reset()
        env.fake.on(
            lambda argv: argv == list_argv,
            FakeProc(stdout=output, returncode=returncode, stderr=f"stderr {SENTINEL}"),
        )
        env.fake.on(lambda argv: argv[:3] == add_argv_prefix, FakeProc())
        env.fake.on(lambda argv: argv[:3] == remove_argv_prefix, FakeProc())

    scenarios: list[tuple[list[str], str, int]] = [
        (["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"], f"other: {SENTINEL}\n", 0),
        (
            ["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"],
            f"{NAME_VISIBLE}: /old/{SENTINEL} (stdio)\n",
            0,
        ),
        (
            ["--dry-run", "--client", "claude-code", "--mode", "visible", "--runner", "uvx"],
            f"{NAME_VISIBLE}: /old/{SENTINEL} (stdio)\n",
            0,
        ),
        (
            ["--remove", "--yes", "--client", "claude-code", "--mode", "visible"],
            f"{NAME_VISIBLE}: /old/{SENTINEL} (stdio)\n",
            0,
        ),
        (
            ["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"],
            "",
            1,
        ),
        (["--print", "claude-code"], "", 0),
    ]
    for argv, listing, returncode in scenarios:
        setup_listing(listing, returncode)
        install.main(argv)
        captured = capsys.readouterr()
        assert SENTINEL not in captured.out
        assert SENTINEL not in captured.err


# --------------------------------------------------------------------------- 23: exit codes


def test_23_exit_codes_success_failure_usage(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uvx = env.make_bin("uvx")
    (env.home / ".cursor").mkdir(parents=True, exist_ok=True)
    assert install.main(["--client", "cursor", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    capsys.readouterr()

    claude = env.make_bin("claude")
    env.fake.reset()
    env.fake.on(lambda argv: argv == [str(claude), "mcp", "list"], FakeProc(stdout=""))
    env.fake.on(lambda argv: argv[:3] == [str(claude), "mcp", "add-json"], FakeProc(returncode=1))
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.out == (
        f"claude-code: add roamr-visible -> {uvx} {install.PACKAGE}=={_own()}\n"
        "claude-code: failed (claude mcp failed (exit 1))\n"
    )

    env.fake.reset()
    uv, exe, _ = _setup_installed(env, exe_present=False)
    exe.unlink(missing_ok=True)
    (env.home / ".cursor").mkdir(parents=True, exist_ok=True)
    env.fake.on(
        lambda argv: argv[:3] == [str(uv), "tool", "install"],
        FakeProc(returncode=1, stderr=SENTINEL),
    )
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "roamr-mcp install: uv tool failed (exit 1)\n"
    assert SENTINEL not in captured.out + captured.err

    assert install.main(["--client", "nope"]) == 2
    capsys.readouterr()
    assert install.main([]) == 2
    capsys.readouterr()
    assert install.main(["--print", "cursor", "--yes"]) == 2
    capsys.readouterr()
    assert install.main(["--client", "cursor", "--headless"]) == 2
    capsys.readouterr()


# --------------------------------------------------------------------------- 24: no roamr_mcp runtime import


def test_24_install_imports_no_roamr_mcp_runtime_module() -> None:
    source = Path(install.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                imported.append(module)
    assert imported, "expected stdlib imports in install.py"
    assert [name for name in imported if name == "roamr_mcp" or name.startswith("roamr_mcp.")] == []
    assert all(name.split(".")[0] in sys.stdlib_module_names for name in imported)


# --------------------------------------------------------------------------- direct seam coverage


def test_seams_own_version_error_and_run(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real_version = importlib.metadata.version

    def missing(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(install.PACKAGE)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    with pytest.raises(InstallError, match="cannot determine the installed roamr-mcp version"):
        install._own_version()
    monkeypatch.setattr(importlib.metadata, "version", real_version)
    assert install._own_version() == importlib.metadata.version(install.PACKAGE)

    env.fake.on(lambda argv: argv == ["/bin/tool", "x"], FakeProc(stdout="ok"))
    done = install._run(["/bin/tool", "x"], 7)
    assert done.returncode == 0
    assert done.stdout == "ok"
    kwargs = env.fake.kwargs_list[0]
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 7
    assert kwargs["check"] is False
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL

    env.fake.reset()
    env.fake.on(
        lambda argv: argv == ["/bin/tool", "slow"],
        FakeProc(exc=subprocess.TimeoutExpired(["tool", "slow"], 5)),
    )
    with pytest.raises(InstallError, match="tool timed out after 5s"):
        install._run(["/bin/tool", "slow"], 5)

    env.fake.reset()
    env.fake.on(
        lambda argv: argv == ["/bin/tool", "gone"],
        FakeProc(exc=FileNotFoundError("nope")),
    )
    with pytest.raises(InstallError, match="tool could not be started"):
        install._run(["/bin/tool", "gone"], 5)


def test_seams_parse_strict() -> None:
    assert install._parse_strict(b'{"a": 1, "b": [true, null, 1.5]}') == {"a": 1, "b": [True, None, 1.5]}
    for raw in (
        b'{"a": 1, "a": 2}',
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b'{"a": 1e999}',
        b'{"a": 1,}',
        b'{"a": 1 // c\n}',
        b'// c\n{"a": 1}',
        b"[]",
        b'"text"',
        b"not json",
    ):
        with pytest.raises(ValueError):
            install._parse_strict(raw)


def test_seams_read_state_problems(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    missing_dir = env.home / "absent" / "config.json"
    state = install._read_state(missing_dir)
    assert state.problem == "config directory not found"
    assert state.exists is False

    traversal = env.home / ".." / "x.json"
    assert install._read_state(traversal).problem == "unsafe path (parent traversal)"

    absent = env.home / ".cursor" / "mcp.json"
    assert install._read_state(absent).problem == "config directory not found"

    folder = env.home / ".cursor"
    folder.mkdir(parents=True)
    state = install._read_state(absent)
    assert state.problem is None
    assert state.exists is False

    big = folder / "big.json"
    with big.open("wb") as handle:
        handle.truncate(install.MAX_CONFIG_BYTES + 1)
    assert install._read_state(big).problem == "config file is too large"

    good = folder / "good.json"
    good.write_bytes(b'{"a": 1}\n')
    good.chmod(0o600)
    checked = install._read_state(good)
    assert checked.problem is None
    assert checked.exists is True
    assert checked.data == {"a": 1}
    assert checked.ino != 0
    assert checked.mtime_ns != 0
    assert checked.size == len(b'{"a": 1}\n')
    assert checked.mode == 0o600

    real_fstat = os.fstat

    def changed_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        return os.stat_result(
            (
                st.st_mode,
                st.st_ino + 1,
                st.st_dev,
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(os, "fstat", changed_fstat)
    assert install._read_state(good).problem == "config file changed while reading"


def test_seams_entry_json_golden(env: Env) -> None:
    visible = Entry(NAME_VISIBLE, "/opt/exe", ())
    headless = Entry(NAME_HEADLESS, "/opt/exe", ("--headless",))
    assert install._entry_json("claude-code", visible) == {
        "type": "stdio",
        "command": "/opt/exe",
        "args": [],
    }
    assert install._entry_json("codex", visible) == {
        "command": "/opt/exe",
        "args": [],
        "env": {},
    }
    assert install._entry_json("gemini", headless) == {
        "command": "/opt/exe",
        "args": ["--headless"],
    }
    assert install._entry_json("cursor", headless) == {
        "type": "stdio",
        "command": "/opt/exe",
        "args": ["--headless"],
        "env": {},
    }
    assert install._entry_json("vscode", visible) == {
        "type": "stdio",
        "command": "/opt/exe",
        "args": [],
        "env": {},
    }
    assert install._entry_json("opencode", headless) == {
        "type": "local",
        "command": ["/opt/exe", "--headless"],
        "environment": {},
    }
    assert install._entry_json("claude-desktop", visible) == {
        "command": "/opt/exe",
        "args": [],
        "env": {},
    }

    entries = {NAME_VISIBLE: visible, NAME_HEADLESS: headless}
    assert install._render_snippet("cursor", entries) == _expected_print_snippet("cursor", "/opt/exe")
    assert install._render_snippet("codex", entries) == _expected_print_snippet("codex", "/opt/exe")
    assert install._render_snippet("gemini", entries) == _expected_print_snippet("gemini", "/opt/exe")
    assert install._render_snippet("claude-code", entries) == _expected_print_snippet("claude-code", "/opt/exe")


def test_seams_existing_parsing(env: Env) -> None:
    claude = "/usr/bin/claude"
    env.fake.on(
        lambda argv: argv == [claude, "mcp", "list"],
        FakeProc(
            stdout=(
                f"{NAME_VISIBLE}: /opt/exe (stdio)\n"
                f"{NAME_HEADLESS}: /opt/exe --headless - ✓ Connected\n"
                "unrelated: /other (stdio)\n"
            )
        ),
    )
    assert install._existing("claude-code", claude) == {
        NAME_VISIBLE: "/opt/exe",
        NAME_HEADLESS: "/opt/exe --headless",
    }

    gemini = "/usr/bin/gemini"
    env.fake.on(
        lambda argv: argv == [gemini, "mcp", "list"],
        FakeProc(stdout=f"{NAME_VISIBLE}: /opt/exe (stdio)\n"),
    )
    assert install._existing("gemini", gemini) == {NAME_VISIBLE: "/opt/exe"}

    codex = "/usr/bin/codex"
    env.fake.on(
        lambda argv: argv == [codex, "mcp", "list", "--json"],
        FakeProc(
            stdout=json.dumps(
                [
                    {"name": NAME_VISIBLE, "transport": {"command": "/opt/exe", "args": []}},
                    {
                        "name": NAME_HEADLESS,
                        "transport": {"command": "/opt/exe", "args": ["--headless"]},
                    },
                    {"name": "other", "transport": {"command": "/other", "args": []}},
                ]
            )
        ),
    )
    assert install._existing("codex", codex) == {
        NAME_VISIBLE: "/opt/exe",
        NAME_HEADLESS: "/opt/exe --headless",
    }
    assert any(call == [codex, "mcp", "list", "--json"] for call in env.fake.calls)


def test_seams_plan_file_remove_and_absent(env: Env) -> None:
    entries = install._build_entries([NAME_VISIBLE], str(env.tool_bin / install.PACKAGE), ())
    config = env.home / ".cursor" / "mcp.json"
    _json_file(config, {"mcpServers": {NAME_VISIBLE: {"old": True}}, "other": 1})
    plan = install._plan_file("cursor", entries, [NAME_VISIBLE], True, None)
    assert isinstance(plan, ClientPlan)
    assert plan.actions == {NAME_VISIBLE: "remove"}
    assert plan.snippet is None
    assert plan.printed is False
    assert plan.error is None
    applier = plan.applier
    assert applier is not None
    applier()
    assert json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": {}, "other": 1}


# --------------------------------------------------------------------------- arbiter fixes (round 1)


def _patch_mounts(monkeypatch: pytest.MonkeyPatch, *mounts: tuple[Path, str]) -> None:
    lines = ["1 0 0:1 / / rw - ext4 /dev/root rw"]
    for point, fstype in mounts:
        number = len(lines) + 1
        lines.append(f"{number} 1 0:{number} / {os.path.realpath(point)} rw - {fstype} src rw")
    text = "\n".join(lines) + "\n"
    monkeypatch.setattr(install, "_mountinfo_text", lambda: text)


def _cursor_plan(env: Env) -> tuple[Path, ClientPlan]:
    entries = install._build_entries([NAME_VISIBLE], str(env.tool_bin / install.PACKAGE), ())
    config = env.home / ".cursor" / "mcp.json"
    _json_file(config, {"mcpServers": {}})
    config.chmod(0o600)
    return config, install._plan_file("cursor", entries, [NAME_VISIBLE], False, None)


# finding 1: symlinked ancestors and parent-directory identity


def test_f1_parent_swapped_for_symlink_between_plan_and_apply(env: Env) -> None:
    config, plan = _cursor_plan(env)
    applier = plan.applier
    assert applier is not None
    original = config.read_bytes()
    real = env.home / ".cursor-real"
    config.parent.rename(real)
    config.parent.symlink_to(real)
    with pytest.raises(InstallError, match="symlinked parent directory"):
        applier()
    assert (real / "mcp.json").read_bytes() == original
    assert sorted(p.name for p in real.iterdir()) == ["mcp.json"]


def test_f1_parent_replaced_by_other_directory_between_plan_and_apply(env: Env) -> None:
    config, plan = _cursor_plan(env)
    applier = plan.applier
    assert applier is not None
    original = config.read_bytes()
    old = env.home / ".cursor-old"
    config.parent.rename(old)
    config.parent.mkdir()
    config.write_bytes(original)
    with pytest.raises(InstallError, match="directory changed since it was read"):
        applier()
    assert config.read_bytes() == original
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]
    assert sorted(p.name for p in old.iterdir()) == ["mcp.json"]


def test_f1_symlinked_ancestor_refused_at_plan_time(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    _setup_installed(env)
    real = env.tmp / "elsewhere"
    real.mkdir()
    (real / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
    before = (real / "mcp.json").read_bytes()
    (env.home / ".cursor").symlink_to(real)
    assert install._read_state(env.home / ".cursor" / "mcp.json").problem == (
        "config path has a symlinked parent directory"
    )
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert "symlinked parent directory; not written" in capsys.readouterr().out
    assert (real / "mcp.json").read_bytes() == before
    assert sorted(p.name for p in real.iterdir()) == ["mcp.json"]


# finding 2: backing-filesystem check instead of a /mnt prefix


def test_f2_drvfs_mount_outside_mnt_prints_snippet_only(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mounts(monkeypatch, (env.home, "9p"))
    entries = install._build_entries([NAME_VISIBLE], "/opt/exe", ())
    config = env.home / ".cursor" / "mcp.json"
    _json_file(config, {"mcpServers": {}})
    before = config.read_bytes()
    plan = install._plan_file("cursor", entries, [NAME_VISIBLE], False, None)
    assert plan.printed is True
    assert plan.applier is None
    assert "Windows-backed filesystem" in plan.note
    assert config.read_bytes() == before
    for fstype in ("drvfs", "v9fs"):
        _patch_mounts(monkeypatch, (env.home, fstype))
        assert install._on_windows_fs(config) is True
    _patch_mounts(monkeypatch, (env.home, "ext4"))
    assert install._on_windows_fs(config) is False


def test_f2_longest_mount_wins(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mounts(monkeypatch, (env.home, "9p"), (env.home / ".cursor", "ext4"))
    assert install._on_windows_fs(env.home / ".cursor" / "mcp.json") is False
    assert install._on_windows_fs(env.home / "other.json") is True


@pytest.mark.parametrize("bad", ["garbage line without separator\n", "1 0 0:1 / / rw - \n", ""])
def test_f2_uncertain_mount_table_fails_closed(env: Env, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setattr(install, "_mountinfo_text", lambda: bad)
    assert install._on_windows_fs(env.home / ".cursor" / "mcp.json") is True


def test_f2_unreadable_mount_table_fails_closed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied() -> str:
        raise PermissionError("no")

    monkeypatch.setattr(install, "_mountinfo_text", denied)
    assert install._on_windows_fs(env.home / "x.json") is True

    def absent() -> str:
        raise FileNotFoundError("no")

    monkeypatch.setattr(install, "_mountinfo_text", absent)
    assert install._on_windows_fs(env.home / "x.json") is False
    monkeypatch.setattr(install, "_is_wsl", lambda: True)
    assert install._on_windows_fs(env.home / "x.json") is True


# finding 3: vendor CLI binary and user config must not be Windows-backed


def test_f3_drvfs_cli_binary_prints_snippet_no_subprocess(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.make_bin("uvx")
    env.make_bin("claude")
    _patch_mounts(monkeypatch, (env.bin_dir, "9p"))
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "claude-code: printed" in out
    assert "Windows-backed filesystem; not changed" in out
    assert "claude mcp add-json -s user roamr-visible" in out
    assert env.fake.calls == []


def test_f3_drvfs_codex_home_prints_snippet_no_subprocess(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.make_bin("uvx")
    env.make_bin("codex")
    codex_home = env.tmp / "codexhome"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _patch_mounts(monkeypatch, (codex_home, "drvfs"))
    assert install.main(["--client", "codex", "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "codex: printed (CLI user config is on a Windows-backed filesystem; not changed)" in out
    assert "[mcp_servers.roamr-visible]" in out
    assert env.fake.calls == []


@pytest.mark.parametrize("client", ["claude-code", "gemini"])
def test_f3_drvfs_config_dir_blocks_cli(env: Env, monkeypatch: pytest.MonkeyPatch, client: str) -> None:
    env.make_bin(install._CLI_BINARY[client])
    _patch_mounts(monkeypatch, (env.home, "9p"))
    entries = install._build_entries([NAME_VISIBLE], "/opt/exe", ())
    plan = install._plan_cli(client, entries, [NAME_VISIBLE], False)
    assert plan.printed is True
    assert plan.applier is None
    assert plan.error is None
    assert env.fake.calls == []


def test_f3_windows_wrapper_and_exe_suffix_refused(env: Env) -> None:
    claude = env.make_bin("claude")
    claude.write_text('#!/bin/sh\nexec /mnt/c/Windows/System32/cmd.exe /c claude "$@"\n', encoding="utf-8")
    entries = install._build_entries([NAME_VISIBLE], "/opt/exe", ())
    plan = install._plan_cli("claude-code", entries, [NAME_VISIBLE], False)
    assert plan.printed is True
    assert "wrapper that reaches Windows" in plan.note
    assert install._windows_side_reason("codex", "/x/codex.EXE") == "CLI is a Windows executable"
    claude.write_bytes(b"MZ\x90\x00binary")
    assert install._plan_cli("claude-code", entries, [NAME_VISIBLE], True).printed is True
    assert env.fake.calls == []


# finding 4: CLI listings fail closed


@pytest.mark.parametrize(
    "stdout",
    [
        "not json at all",
        "",
        '{"name": "roamr-visible"}',
        '[{"transport": {"command": "/x"}}]',
        "[1, 2]",
        f'[{{"name": 5}}, {{"name": "{NAME_VISIBLE}"}}]',
        f'[{{"name": "{NAME_VISIBLE}"}}, {{"name": "{NAME_VISIBLE}"}}]',
        f'[{{"name": "{NAME_VISIBLE}", "scope": "project", "transport": {{"command": "/x"}}}}]',
    ],
)
def test_f4_malformed_codex_listing_no_mutation(env: Env, capsys: pytest.CaptureFixture[str], stdout: str) -> None:
    env.make_bin("uvx")
    codex = env.make_bin("codex")
    env.fake.on(lambda argv: argv == [str(codex), "mcp", "list", "--json"], FakeProc(stdout=stdout))
    assert install.main(["--client", "codex", "--mode", "visible", "--runner", "uvx", "--yes"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("codex: failed (")
    assert env.fake.calls == [[str(codex), "mcp", "list", "--json"]]
    assert install.main(["--remove", "--yes", "--client", "codex", "--mode", "visible"]) == 1
    assert env.fake.calls[1:] == [[str(codex), "mcp", "list", "--json"]]


@pytest.mark.parametrize(
    "stdout",
    [
        f"{NAME_VISIBLE}: /a (stdio)\n{NAME_VISIBLE}: /b (stdio)\n",
        f"{NAME_VISIBLE}: /a (project)\n",
        f"{NAME_VISIBLE}: /a [local]\n",
        f"{NAME_VISIBLE}: /a (stdio)\nnote: also see {NAME_VISIBLE} here\n",
        f"no colon line for {NAME_VISIBLE}\n",
    ],
)
def test_f4_ambiguous_line_listing_no_mutation(env: Env, capsys: pytest.CaptureFixture[str], stdout: str) -> None:
    env.make_bin("uvx")
    claude = env.make_bin("claude")
    list_argv = [str(claude), "mcp", "list"]
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=stdout))
    assert install.main(["--client", "claude-code", "--mode", "visible", "--runner", "uvx", "--yes"]) == 1
    assert capsys.readouterr().out.startswith("claude-code: failed (")
    assert env.fake.calls == [list_argv]


def test_f4_similar_names_are_not_collisions() -> None:
    assert install._line_command("roamr-visible-old: /a (stdio)\n", NAME_VISIBLE) is None
    assert install._line_command(f"{NAME_VISIBLE}: /a (stdio)\nroamr-visible-old: /b\n", NAME_VISIBLE) == "/a"


# finding 5: version guard runs before the missing-launcher branch


def test_f5_newer_installed_missing_launcher_refuses_downgrade(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    own = _own()
    uv, exe, _ = _setup_installed(env, version="99.0.0", exe_present=False)
    assert not exe.exists()
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 1
    assert capsys.readouterr().err == (
        f"roamr-mcp install: installed {install.PACKAGE} 99.0.0 is newer than {own}; refusing to downgrade\n"
    )
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "stopping before any change" in capsys.readouterr().err
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)


def test_f5_missing_launcher_after_install_fails(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own(), make_exe=False)
    (env.home / ".cursor").mkdir()
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert capsys.readouterr().err == "roamr-mcp install: tool install finished but the executable is missing\n"
    assert not (env.home / ".cursor" / "mcp.json").exists()


def test_f5_wrong_version_after_install_fails(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env, version="0.0.1")
    env.fake.routes.clear()
    _route_uv(env, uv, shown=["0.0.1"], after_install="0.0.1")
    (env.home / ".cursor").mkdir()
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 1
    assert (
        capsys.readouterr().err
        == f"roamr-mcp install: tool install finished but {install.PACKAGE} is not at {_own()}\n"
    )
    assert not (env.home / ".cursor" / "mcp.json").exists()


# finding 6: runner install does not depend on pending config changes


def _write_desired(env: Env, exe: Path) -> tuple[Path, bytes]:
    config = env.home / ".cursor" / "mcp.json"
    _json_file(config, {"mcpServers": {NAME_VISIBLE: _entry_for("cursor", NAME_VISIBLE, str(exe), ())}})
    return config, config.read_bytes()


def test_f6_unchanged_config_missing_exe_still_installs(env: Env) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own())
    config, before = _write_desired(env, env.tool_bin / install.PACKAGE)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert [str(uv), "tool", "install", f"{install.PACKAGE}=={_own()}"] in env.fake.calls
    assert config.read_bytes() == before


def test_f6_older_version_unchanged_config_upgrade_installs(env: Env) -> None:
    uv, exe, _ = _setup_installed(env, version="0.0.1")
    env.fake.routes.clear()
    _route_uv(env, uv, shown=["0.0.1"], after_install=_own())
    config, before = _write_desired(env, exe)
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 0
    assert [str(uv), "tool", "install", f"{install.PACKAGE}=={_own()}"] in env.fake.calls
    assert config.read_bytes() == before


def test_f6_install_still_gated_by_dry_run_and_confirmation(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own())
    _write_desired(env, env.tool_bin / install.PACKAGE)
    install_argv = [str(uv), "tool", "install", f"{install.PACKAGE}=={_own()}"]
    assert install.main(["--client", "cursor", "--mode", "visible", "--dry-run"]) == 0
    assert install_argv not in env.fake.calls
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    assert install.main(["--client", "cursor", "--mode", "visible"]) == 1
    assert "confirmation required" in capsys.readouterr().err
    assert install_argv not in env.fake.calls


# finding 7: permission and ownership changes abort the write


def test_f7_chmod_between_plan_and_apply_refused(env: Env) -> None:
    config, plan = _cursor_plan(env)
    applier = plan.applier
    assert applier is not None
    before = config.read_bytes()
    config.chmod(0o666)
    with pytest.raises(InstallError, match="changed since it was read"):
        applier()
    assert config.read_bytes() == before
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


def test_f7_ownership_change_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    config, plan = _cursor_plan(env)
    applier = plan.applier
    assert applier is not None
    real = os.stat

    def other_owner(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        st = real(path, *args, **kwargs)
        if path == "mcp.json":
            values = list(st)
            values[4] += 1
            return os.stat_result(tuple(values))
        return st

    monkeypatch.setattr(os, "stat", other_owner)
    with pytest.raises(InstallError, match="changed since it was read"):
        applier()
    monkeypatch.undo()
    assert sorted(p.name for p in config.parent.iterdir()) == ["mcp.json"]


# finding 8: Xvfb warning follows the selected entry names


@pytest.mark.parametrize(
    ("extra", "warns"),
    [([], True), (["--mode", "both"], True), (["--mode", "headless"], True), (["--mode", "visible"], False)],
)
def test_f8_xvfb_warning_follows_selected_names(
    env: Env, capsys: pytest.CaptureFixture[str], extra: list[str], warns: bool
) -> None:
    (env.bin_dir / "Xvfb").unlink()
    env.make_bin("uvx")
    (env.home / ".cursor").mkdir()
    assert install.main(["--client", "cursor", "--runner", "uvx", "--yes", *extra]) == 0
    captured = capsys.readouterr()
    assert ("warning: headless mode needs Xvfb" in captured.err) is warns
    assert ("Note: headless mode requires Xvfb." in captured.out) is warns


# --------------------------------------------------------------------------- arbiter fixes (round 2)


@pytest.mark.parametrize("client", ["claude-code", "codex", "gemini"])
def test_g1_config_file_symlinked_to_drvfs_blocks_cli(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    env.make_bin("uvx")
    env.make_bin(install._CLI_BINARY[client])
    win = env.tmp / "winmount"
    win.mkdir()
    _patch_mounts(monkeypatch, (win, "9p"))
    if client == "codex":
        codex_home = env.tmp / "codexhome"
        codex_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        link = codex_home / "config.toml"
    elif client == "gemini":
        (env.home / ".gemini").mkdir()
        link = env.home / ".gemini" / "settings.json"
    else:
        link = env.home / ".claude.json"
    link.symlink_to(win / "config")
    assert install.main(["--client", client, "--mode", "visible", "--runner", "uvx", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"{client}: printed (CLI user config is on a Windows-backed filesystem; not changed)" in out
    assert env.fake.calls == []


def test_g1_config_paths_follow_overrides(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert install._cli_config_paths("codex")[1] == env.home / ".codex" / "config.toml"
    monkeypatch.setenv("CODEX_HOME", str(env.tmp / "ch"))
    assert install._cli_config_paths("codex")[1] == env.tmp / "ch" / "config.toml"
    assert install._cli_config_paths("gemini")[1] == env.home / ".gemini" / "settings.json"
    assert install._cli_config_paths("claude-code")[1] == env.home / ".claude.json"


@pytest.mark.parametrize(
    "entry",
    [
        {"name": NAME_VISIBLE},
        {"name": NAME_VISIBLE, "transport": "stdio"},
        {"name": NAME_VISIBLE, "transport": {}},
        {"name": NAME_VISIBLE, "transport": {"command": ""}},
        {"name": NAME_VISIBLE, "transport": {"command": "  "}},
        {"name": NAME_VISIBLE, "transport": {"command": 5}},
        {"name": NAME_VISIBLE, "transport": {"command": "/x", "args": "--headless"}},
        {"name": NAME_VISIBLE, "transport": {"command": "/x", "args": ["ok", 3]}},
        {"name": NAME_HEADLESS, "transport": {"args": []}},
    ],
)
def test_g2_malformed_codex_transport_no_mutation(
    env: Env, capsys: pytest.CaptureFixture[str], entry: dict[str, Any]
) -> None:
    env.make_bin("uvx")
    codex = env.make_bin("codex")
    list_argv = [str(codex), "mcp", "list", "--json"]
    env.fake.on(lambda argv: argv == list_argv, FakeProc(stdout=json.dumps([entry])))
    assert install.main(["--client", "codex", "--runner", "uvx", "--yes"]) == 1
    assert "invalid transport" in capsys.readouterr().out
    assert env.fake.calls == [list_argv]
    with pytest.raises(InstallError, match="invalid transport"):
        install._codex_commands(json.dumps([entry]))


def test_g2_unselected_valid_codex_entries_still_ok() -> None:
    text = json.dumps([{"name": "other"}, {"name": NAME_VISIBLE, "transport": {"command": "/x", "args": ["a"]}}])
    assert install._codex_commands(text) == {NAME_VISIBLE: "/x a"}


def _installed_cursor(env: Env) -> Path:
    config = env.home / ".cursor" / "mcp.json"
    config.parent.mkdir(exist_ok=True)
    return config


def test_g3_non_executable_launcher_not_registered(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, exe, _ = _setup_installed(env)
    exe.chmod(0o644)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 1
    assert "is not executable; not registered" in capsys.readouterr().err
    assert not config.exists()
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)


def test_g3_symlink_outside_tool_env_not_registered(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, exe, _ = _setup_installed(env)
    evil = env.tmp / "other" / "evil"
    evil.parent.mkdir()
    evil.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    evil.chmod(0o755)
    exe.unlink()
    exe.symlink_to(evil)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--upgrade", "--yes"]) == 1
    assert "does not point at the uv tool environment" in capsys.readouterr().err
    assert not config.exists()
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)


def test_g3_dangling_symlink_not_registered(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    _uv, exe, _ = _setup_installed(env)
    (env.tmp / "tools" / install.PACKAGE / "bin" / install.PACKAGE).unlink()
    assert exe.is_symlink()
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "not registered" in capsys.readouterr().err
    assert not config.exists()


def test_g3_symlink_into_tool_env_is_accepted(env: Env) -> None:
    _uv, exe, _ = _setup_installed(env)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert json.loads(config.read_text(encoding="utf-8"))["mcpServers"][NAME_VISIBLE]["command"] == str(exe)


def test_g3_unrelated_launcher_unidentified_by_uv_stops(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=None)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "unidentified" in capsys.readouterr().err
    assert not config.exists()
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)


def test_g3_installed_launcher_not_executable_after_install_fails(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    exe = env.tool_bin / install.PACKAGE
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own(), make_exe=False)

    def broken_install(_argv: list[str]) -> FakeProc:
        exe.write_text("data", encoding="utf-8")
        exe.chmod(0o644)
        return FakeProc()

    env.fake.routes.insert(0, (lambda argv: argv[:3] == [str(uv), "tool", "install"], broken_install))
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "tool install finished but the launcher is not executable" in capsys.readouterr().err
    assert not config.exists()


def test_g4_print_only_and_error_clients_do_not_install(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    # claude-code: CLI missing (error); cursor: config directory absent (print-only)
    assert install.main(["--client", "claude-code", "cursor", "--mode", "visible", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "claude-code: failed" in out
    assert "cursor: printed" in out
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)
    assert not (env.home / ".cursor").exists()


def test_g4_one_usable_client_still_installs(env: Env) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own())
    _installed_cursor(env)
    assert install.main(["--client", "claude-code", "cursor", "--mode", "visible", "--yes"]) == 1  # claude errors
    assert [str(uv), "tool", "install", f"{install.PACKAGE}=={_own()}"] in env.fake.calls


# --------------------------------------------------------------------------- arbiter fixes (round 3)


def _mutation_free(env: Env, uv: Path) -> None:
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)
    assert all(argv[:2] != [str(env.bin_dir / "claude"), "mcp"] for argv in env.fake.calls)
    assert not (env.home / ".cursor" / "mcp.json").exists()


def test_h1_unrelated_executable_with_matching_version_rejected(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, exe, _ = _setup_installed(env)
    exe.unlink()
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "is not tied to the uv tool environment; not registered" in capsys.readouterr().err
    _mutation_free(env, uv)


@pytest.mark.parametrize("leaf", ["roamr-mcp", "anything"])
def test_h1_lookalike_tool_dir_symlink_rejected(env: Env, capsys: pytest.CaptureFixture[str], leaf: str) -> None:
    uv, exe, _ = _setup_installed(env)
    fake = env.tmp / "other" / install.PACKAGE / "bin" / leaf
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    exe.unlink()
    exe.symlink_to(fake)
    _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "does not point at the uv tool environment" in capsys.readouterr().err
    _mutation_free(env, uv)


def test_h1_symlink_to_other_file_inside_tool_env_rejected(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, exe, _ = _setup_installed(env)
    sibling = env.tmp / "tools" / install.PACKAGE / "bin" / "anything"
    sibling.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sibling.chmod(0o755)
    exe.unlink()
    exe.symlink_to(sibling)
    _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    _mutation_free(env, uv)


def test_h1_valid_symlink_accepted_and_tool_dir_is_queried(env: Env) -> None:
    uv, exe, _ = _setup_installed(env)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert [str(uv), "tool", "dir"] in env.fake.calls
    assert json.loads(config.read_text(encoding="utf-8"))["mcpServers"][NAME_VISIBLE]["command"] == str(exe)


def test_h1_relative_tool_dir_rejected(env: Env) -> None:
    uv = env.make_bin("uv")
    env.fake.on(lambda argv: argv == [str(uv), "tool", "dir", "--bin"], FakeProc(stdout=f"{env.tool_bin}\n"))
    env.fake.on(lambda argv: argv == [str(uv), "tool", "dir"], FakeProc(stdout="rel/tools\n"))
    with pytest.raises(InstallError, match="unusable tool directory"):
        install._resolve_runner("installed", False, False)


def _entry_point(env: Env, body: str = "print('roamr')\n") -> tuple[Path, bytes]:
    """A real-looking entry point `<tool dir>/roamr-mcp/bin/roamr-mcp` with a valid interpreter shebang."""
    entry = env.tmp / "tools" / install.PACKAGE / "bin" / install.PACKAGE
    entry.parent.mkdir(parents=True, exist_ok=True)
    data = f"#!{entry.parent}/python3\n{body}".encode()
    entry.write_bytes(data)
    entry.chmod(0o755)
    return entry, data


def _plain_launcher(env: Env, data: bytes) -> Path:
    exe = env.tool_bin / install.PACKAGE
    exe.unlink(missing_ok=True)
    exe.write_bytes(data)
    exe.chmod(0o755)
    return exe


def test_h2_unrelated_script_with_valid_shebang_rejected(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env)
    entry, _data = _entry_point(env)
    _plain_launcher(env, f"#!{entry.parent}/python3\nprint(1)\n".encode())
    _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "is not the tool entry point" in capsys.readouterr().err
    _mutation_free(env, uv)


def test_h2_byte_identical_copy_accepted(env: Env) -> None:
    uv, exe, _ = _setup_installed(env)
    _entry, data = _entry_point(env)
    _plain_launcher(env, data)
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert all(argv[:3] != [str(uv), "tool", "install"] for argv in env.fake.calls)
    assert json.loads(config.read_text(encoding="utf-8"))["mcpServers"][NAME_VISIBLE]["command"] == str(exe)


def test_h2_hardlink_to_entry_point_accepted(env: Env) -> None:
    _uv, exe, _ = _setup_installed(env)
    entry, _data = _entry_point(env)
    exe.unlink()
    os.link(entry, exe)
    assert not exe.is_symlink()
    assert install._launcher_problem(exe, env.tmp / "tools") is None
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 0
    assert config.is_file()


@pytest.mark.parametrize("change", ["flip", "append"])
def test_h2_copy_differing_rejected(env: Env, capsys: pytest.CaptureFixture[str], change: str) -> None:
    uv, _exe, _ = _setup_installed(env)
    _entry, data = _entry_point(env)
    other = data[:-2] + b"X\n" if change == "flip" else data + b"#\n"
    assert len(other) == len(data) or change == "append"
    _plain_launcher(env, other)
    _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "is not the tool entry point" in capsys.readouterr().err
    _mutation_free(env, uv)


def test_h2_entry_point_must_be_valid(env: Env) -> None:
    tools = env.tmp / "tools"
    for shebang in (
        "#!/bin/sh\n",
        f"#!{env.tmp}/other/{install.PACKAGE}/bin/python3\n",
        f"#!{tools}/{install.PACKAGE}/bin/sh\n",
        f"#!{tools}/{install.PACKAGE}-evil/bin/python3\n",
        "no shebang\n",
    ):
        entry, _ = _entry_point(env)
        entry.write_text(shebang + "x\n", encoding="utf-8")
        copy = _plain_launcher(env, entry.read_bytes())
        problem = install._launcher_problem(copy, tools)
        assert problem is not None
        assert "cannot be verified" in problem, shebang
    entry, data = _entry_point(env)
    entry.chmod(0o644)
    copy = _plain_launcher(env, data)
    assert "cannot be verified" in str(install._launcher_problem(copy, tools))
    entry.unlink()
    assert install._launcher_problem(copy, tools) == "could not be inspected"


def test_h2_bounded_read_and_non_executable(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = env.tmp / "tools"
    _entry, data = _entry_point(env)
    copy = _plain_launcher(env, data)
    with monkeypatch.context() as local:
        local.setattr(install, "_MAX_LAUNCHER_BYTES", len(data) - 1)
        assert install._launcher_problem(copy, tools) == "is too large to verify"
    assert install._launcher_problem(copy, tools) is None
    copy.chmod(0o644)
    assert install._launcher_problem(copy, tools) == "is not executable"


def test_h1_post_install_launcher_must_match_tool_env(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    uv, _exe, _ = _setup_installed(env, exe_present=False)
    env.fake.routes.clear()
    _route_uv(env, uv, shown=[""], after_install=_own(), make_exe=False)
    exe = env.tool_bin / install.PACKAGE

    def lookalike_install(_argv: list[str]) -> FakeProc:
        fake = env.tmp / "other" / install.PACKAGE / "bin" / install.PACKAGE
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake.chmod(0o755)
        exe.symlink_to(fake)
        return FakeProc()

    env.fake.routes.insert(0, (lambda argv: argv[:3] == [str(uv), "tool", "install"], lookalike_install))
    config = _installed_cursor(env)
    assert install.main(["--client", "cursor", "--mode", "visible", "--yes"]) == 1
    assert "tool install finished but the launcher is a symlink that does not point" in capsys.readouterr().err
    assert not config.exists()
