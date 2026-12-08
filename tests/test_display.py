"""Tests for py_brave_mcp.display.

Unit tests stand in tmp_path for /tmp and a fake /proc/net/unix, and replace
the Xvfb binary plus asyncio.create_subprocess_exec with a fake process, so no
X server is needed. One integration test runs a real Xvfb when it is installed.
"""

import asyncio
import re
import shutil
import socket
import stat
import struct
import tempfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from py_brave_mcp.display import VirtualDisplay, XvfbError

_PROC_HEADER = "Num       RefCount Protocol Flags    Type St Inode Path\n"
_INSTALL_HINT = (
    "Xvfb not found. Install it with: sudo apt install xvfb (needed for headless mode, BRAVE_MCP_HEADLESS=1)."
)


class FakeProcess:
    """Just enough of asyncio.subprocess.Process for VirtualDisplay."""

    def __init__(self, *, exit_code: int | None = None) -> None:
        self.returncode = exit_code
        self.terminated = False
        self.killed = False
        self._done = asyncio.Event()
        if exit_code is not None:
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self._exit(-15)

    def kill(self) -> None:
        self.killed = True
        self._exit(-9)

    def _exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
        self._done.set()


def _fake_xvfb(
    monkeypatch: pytest.MonkeyPatch,
    proc_net_unix: Path,
    *,
    exit_codes: Sequence[int | None] = (),
    announce: bool = True,
) -> tuple[list[str], list[FakeProcess]]:
    """Patch Xvfb: record the requested displays and optionally announce them as ready."""
    calls: list[str] = []
    processes: list[FakeProcess] = []

    async def fake_exec(*args: str, **kwargs: object) -> FakeProcess:
        calls.append(args[1])
        index = len(calls) - 1
        code = exit_codes[index] if index < len(exit_codes) else None
        process = FakeProcess(exit_code=code)
        processes.append(process)
        if code is None and announce:
            number = args[1][1:]
            with proc_net_unix.open("a", encoding="utf-8") as handle:
                handle.write(f"0000000000000000: 00000002 00000000 00010000 0001 01 1 @/tmp/.X11-unix/X{number}\n")
        return process

    def fake_which(name: str) -> str:
        return "/usr/bin/Xvfb"

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls, processes


@pytest.fixture
def proc_net_unix(tmp_path: Path) -> Path:
    path = tmp_path / "proc-net-unix"
    path.write_text(_PROC_HEADER, encoding="utf-8")
    return path


# --- Failure to start -------------------------------------------------------


async def test_missing_xvfb_raises_install_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    with pytest.raises(XvfbError) as excinfo:
        await display.start()
    assert str(excinfo.value) == _INSTALL_HINT
    assert display.display is None


async def test_no_free_display_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    (tmp_path / ".X99-lock").write_text("", encoding="utf-8")
    (tmp_path / ".X100-lock").write_text("", encoding="utf-8")
    calls, _ = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix, attempts=2)
    with pytest.raises(XvfbError, match=re.escape("No free X display number for Xvfb.")):
        await display.start()
    assert calls == []


# --- Display numbers that are already in use --------------------------------


async def test_skips_display_with_lock_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    (tmp_path / ".X99-lock").write_text("", encoding="utf-8")
    calls, _ = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":100"
    assert calls == [":100"]
    await display.stop()


async def test_skips_display_with_socket_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    (tmp_path / ".X11-unix").mkdir()
    (tmp_path / ".X11-unix" / "X99").touch()
    calls, _ = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":100"
    assert calls == [":100"]
    await display.stop()


async def test_skips_display_with_abstract_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    with proc_net_unix.open("a", encoding="utf-8") as handle:
        handle.write("0000000000000000: 00000002 00000000 00010000 0001 01 1 @/tmp/.X11-unix/X99\n")
    calls, _ = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":100"
    assert calls == [":100"]
    await display.stop()


async def test_unreadable_proc_net_unix_counts_as_free(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls, _ = _fake_xvfb(monkeypatch, tmp_path / "missing")
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=tmp_path / "missing")
    assert await display.start() == ":99"
    assert calls == [":99"]
    await display.stop()


# --- Readiness --------------------------------------------------------------


async def test_process_that_exits_early_tries_next_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    calls, processes = _fake_xvfb(monkeypatch, proc_net_unix, exit_codes=(1,))
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":100"
    assert calls == [":99", ":100"]
    assert processes[0].returncode == 1
    await display.stop()


async def test_ready_once_abstract_socket_appears(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    calls, processes = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":99"
    assert display.display == ":99"
    assert len(calls) == 1
    assert processes[0].returncode is None
    await display.stop()


async def test_ready_via_socket_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    (tmp_path / ".X11-unix").mkdir()

    async def fake_exec(*args: str, **kwargs: object) -> FakeProcess:
        (tmp_path / ".X11-unix" / f"X{args[1][1:]}").touch()
        return FakeProcess()

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/Xvfb")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":99"
    await display.stop()


async def test_timeout_terminates_and_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    _, processes = _fake_xvfb(monkeypatch, proc_net_unix, announce=False)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix, ready_timeout=0.1)
    with pytest.raises(XvfbError) as excinfo:
        await display.start()
    assert str(excinfo.value) == "Xvfb did not start on :99 within 0.1 s."
    assert processes[0].terminated is True
    assert processes[0].returncode == -15
    assert display.display is None


# --- Xauthority -------------------------------------------------------------


def _parse_xauthority(data: bytes) -> tuple[int, bytes, bytes, bytes, bytes]:
    """Parse a single-entry Xauthority file into (family, address, number, name, data)."""
    offset = 0
    (family,) = struct.unpack(">H", data[offset : offset + 2])
    offset += 2

    def field(buf: bytes, pos: int) -> tuple[bytes, int]:
        (length,) = struct.unpack(">H", buf[pos : pos + 2])
        pos += 2
        return buf[pos : pos + length], pos + length

    address, offset = field(data, offset)
    number, offset = field(data, offset)
    name, offset = field(data, offset)
    cookie, offset = field(data, offset)
    return family, address, number, name, cookie


def _file_mode(path: str) -> int:
    return Path(path).stat().st_mode


def _read_xauthority(path: str) -> tuple[int, bytes, bytes, bytes, bytes]:
    return _parse_xauthority(Path(path).read_bytes())


def _path_exists(path: str) -> bool:
    return Path(path).exists()


def _xauth_files() -> list[Path]:
    return list(Path(tempfile.gettempdir()).glob("py-brave-mcp-xauth-*"))


async def test_xauthority_file_mode_0600(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    await display.start()
    xauthority = display.xauthority
    assert xauthority is not None
    assert stat.S_IMODE(_file_mode(xauthority)) == 0o600
    await display.stop()


async def test_xauthority_exact_byte_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":99"
    xauthority = display.xauthority
    assert xauthority is not None
    family, address, number, name, cookie = _read_xauthority(xauthority)
    assert family == 0xFFFF
    assert address == b""
    assert number == b"99"
    assert name == b"MIT-MAGIC-COOKIE-1"
    assert len(cookie) == 16
    await display.stop()


async def test_xvfb_argv_contains_auth(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    full_argv: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: object) -> FakeProcess:
        full_argv.append(args)
        number = args[1][1:]
        with proc_net_unix.open("a", encoding="utf-8") as handle:
            handle.write(f"0000000000000000: 00000002 00000000 00010000 0001 01 1 @/tmp/.X11-unix/X{number}\n")
        return FakeProcess()

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/Xvfb")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":99"
    assert len(full_argv) == 1
    argv = full_argv[0]
    assert argv[1] == ":99"
    assert "-auth" in argv
    xauthority = display.xauthority
    assert xauthority is not None
    assert argv[argv.index("-auth") + 1] == xauthority
    await display.stop()


async def test_xauthority_removed_on_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    await display.start()
    xauthority = display.xauthority
    assert xauthority is not None
    assert _path_exists(xauthority)
    await display.stop()
    assert not _path_exists(xauthority)
    assert display.xauthority is None


async def test_xauthority_removed_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    _fake_xvfb(monkeypatch, proc_net_unix, announce=False)
    before = set(_xauth_files())
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix, ready_timeout=0.1)
    with pytest.raises(XvfbError):
        await display.start()
    assert display.xauthority is None
    assert set(_xauth_files()) == before


# --- Lifecycle --------------------------------------------------------------


async def test_start_twice_returns_running_display(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    calls, _ = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await display.start() == ":99"
    assert await display.start() == ":99"
    assert calls == [":99"]
    await display.stop()


async def test_stop_before_start_is_safe(tmp_path: Path, proc_net_unix: Path) -> None:
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    await display.stop()
    assert display.display is None


async def test_stop_is_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path) -> None:
    _, processes = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    await display.start()
    await display.stop()
    assert display.display is None
    assert processes[0].terminated is True
    await display.stop()
    assert display.display is None


async def test_context_manager_starts_and_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    _, processes = _fake_xvfb(monkeypatch, proc_net_unix)
    display = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    async with display as running:
        assert running is display
        assert display.display == ":99"
        assert processes[0].returncode is None
    assert display.display is None
    assert processes[0].returncode == -15


# --- Default screen size ----------------------------------------------------


async def test_virtual_display_default_screen_is_1920x1080(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_net_unix: Path
) -> None:
    display = VirtualDisplay()
    assert display.width == 1920
    assert display.height == 1080

    full_argv: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: object) -> FakeProcess:
        full_argv.append(args)
        number = args[1][1:]
        with proc_net_unix.open("a", encoding="utf-8") as handle:
            handle.write(f"0000000000000000: 00000002 00000000 00010000 0001 01 1 @/tmp/.X11-unix/X{number}\n")
        return FakeProcess()

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/Xvfb")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    started = VirtualDisplay(tmp_dir=tmp_path, proc_net_unix=proc_net_unix)
    assert await started.start() == ":99"
    assert len(full_argv) == 1
    argv = full_argv[0]
    assert "-screen" in argv
    assert "0" in argv
    assert "1920x1080x24" in argv
    await started.stop()


# --- Real Xvfb --------------------------------------------------------------


def _abstract_sockets() -> str:
    return Path("/proc/net/unix").read_text(encoding="utf-8")


def _pid_alive(pid: str) -> bool:
    return Path("/proc", pid).exists()


def _xvfb_pids(display: str) -> list[str]:
    pids: list[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parts = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if parts and parts[0].endswith(b"Xvfb") and display.encode() in parts:
            pids.append(entry.name)
    return pids


@pytest.mark.skipif(shutil.which("Xvfb") is None, reason="Xvfb is not installed")
async def test_real_xvfb_starts_on_private_display_and_stops() -> None:
    virtual = VirtualDisplay(first=150)
    pids: list[str] = []
    name = await virtual.start()
    try:
        assert name.startswith(":")
        assert f"@/tmp/.X11-unix/X{name[1:]}" in _abstract_sockets()
        pids = _xvfb_pids(name)
        assert pids, f"Xvfb for {name} not visible in /proc"
    finally:
        await virtual.stop()
    assert virtual.display is None
    for pid in pids:
        assert not _pid_alive(pid)
    assert _xvfb_pids(name) == []


def _setup_request(name: bytes, data: bytes) -> bytes:
    """Build the X11 connection setup request (client prefix) for the given auth name/data."""
    header = struct.pack("<BBHHHHH", 0x6C, 0, 11, 0, len(name), len(data), 0)  # 0x6C = 'l'

    def _pad(b: bytes) -> bytes:
        return b + b"\x00" * ((-len(b)) % 4)

    return header + _pad(name) + _pad(data)


@pytest.mark.skipif(shutil.which("Xvfb") is None, reason="Xvfb is not installed")
async def test_real_xvfb_rejects_connection_without_cookie() -> None:
    virtual = VirtualDisplay(first=160)
    name = await virtual.start()
    try:
        xauthority = virtual.xauthority
        assert xauthority is not None
        _, _, _, _, cookie = _read_xauthority(xauthority)
        assert len(cookie) == 16
        sock_path = "\0/tmp/.X11-unix/X" + name[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(sock_path)
            s.sendall(_setup_request(b"", b""))
            reply = s.recv(1)
            assert reply[0] == 0
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(sock_path)
            s.sendall(_setup_request(b"MIT-MAGIC-COOKIE-1", cookie))
            reply = s.recv(1)
            assert reply[0] == 1
    finally:
        await virtual.stop()
