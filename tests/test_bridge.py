"""Tests for roamr_mcp.bridge.

These tests exercise the shared daemon (``serve``) and the persistent client
(``Session``) end to end, using a ``FakeBrowser`` injected into the daemon so no
real Brave or Playwright is needed.
"""

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import roamr_mcp.bridge as bridge_module
from roamr_mcp.bridge import (
    BridgeError,
    BridgeRefusedError,
    Session,
    ensure_runtime_dir,
    serve,
    socket_path,
    stop_daemon,
)
from roamr_mcp.browser import RefusedError


class FakeBrowser:
    """Records calls, can sleep and raise, and records ``close()``."""

    def __init__(
        self,
        *,
        sleep: float = 0.0,
        error: Exception | None = None,
        close_error: Exception | None = None,
        close_sleep: float = 0.0,
    ) -> None:
        self.sleep = sleep
        self.error = error
        self.close_error = close_error
        self.close_sleep = close_sleep
        self.methods: list[str] = []
        self.sessions: list[str] = []
        self.dirs: list[list[str]] = []
        self.cwds: list[str | None] = []
        self.view_dirs_list: list[list[str]] = []
        self.closed = False
        self.active = 0
        self.max_active = 0
        self.started = asyncio.Event()
        self.closing = asyncio.Event()

    async def call(
        self,
        method: str,
        args: dict[str, Any],
        *,
        session: str = "default",
        screenshot_dirs: list[str] | None = None,
        cwd: str | None = None,
        view_dirs: list[str] | None = None,
    ) -> Any:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.methods.append(method)
        self.sessions.append(session)
        self.dirs.append(list(screenshot_dirs) if screenshot_dirs else [])
        self.cwds.append(cwd)
        self.view_dirs_list.append(list(view_dirs) if view_dirs else [])
        self.started.set()
        try:
            if self.sleep:
                await asyncio.sleep(self.sleep)
            if self.error is not None:
                raise self.error
            return {"method": method}
        finally:
            self.active -= 1

    async def close(self) -> None:
        self.closing.set()
        if self.close_sleep:
            await asyncio.sleep(self.close_sleep)
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "runtime"
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    monkeypatch.setenv("BRAVE_MCP_RUNTIME_DIR", str(path))
    return path


async def _start_daemon(
    headless: bool,
    browser: FakeBrowser,
    *,
    api_version: int = 1,
    grace: float = 10.0,
) -> asyncio.Task[None]:
    task = asyncio.create_task(serve(headless=headless, api_version=api_version, browser=browser, grace=grace))
    sock = socket_path(headless)
    for _ in range(200):
        if sock.exists():
            return task
        if task.done():
            task.result()  # surface a startup failure
            return task
        await asyncio.sleep(0.01)
    return task


async def _stop_daemon(task: asyncio.Task[None], headless: bool = False) -> None:
    await stop_daemon(headless=headless)
    await asyncio.wait_for(task, timeout=5)


def _pid_running(pid: int) -> bool:
    """True only if the process exists and is not a zombie/exiting."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return False
    state = text.split(") ", 1)[1][0]
    return state not in ("Z", "X")


def _dir_names(path: Path) -> list[str]:
    return sorted(entry.name for entry in path.iterdir())


async def _connect_ready(headless: bool, *, wait: float = 5.0) -> Session:
    """Connect to a healthy daemon, retrying while a predecessor is still shutting down."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return await Session.connect(headless=headless, api_version=1, spawn=False)
        except BridgeError:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.01)


# --- Runtime directory -------------------------------------------------------


def test_runtime_dir_wrong_mode_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bad"
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    monkeypatch.setenv("BRAVE_MCP_RUNTIME_DIR", str(path))
    with pytest.raises(BridgeError, match="Runtime directory"):
        ensure_runtime_dir()


def test_runtime_dir_symlink_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("BRAVE_MCP_RUNTIME_DIR", str(link))
    with pytest.raises(BridgeError, match="Runtime directory"):
        ensure_runtime_dir()


# --- Request/response --------------------------------------------------------


async def test_round_trip(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            assert await session.request("tabs") == {"method": "tabs"}
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


async def test_error_reply_carries_first_line(runtime: Path) -> None:
    browser = FakeBrowser(error=RuntimeError("first line\nsecond line\nthird line"))
    task = await _start_daemon(False, browser)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            with pytest.raises(BridgeError) as excinfo:
                await session.request("boom")
            assert str(excinfo.value) == "first line"
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


async def test_daemon_marks_refused_error(runtime: Path) -> None:
    browser = FakeBrowser(error=RefusedError("refused text"))
    task = await _start_daemon(False, browser)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            with pytest.raises(BridgeRefusedError) as excinfo:
                await session.request("eval")
            assert str(excinfo.value) == "refused text"
            assert isinstance(excinfo.value, BridgeError)
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


async def test_generic_error_is_not_refused(runtime: Path) -> None:
    browser = FakeBrowser(error=RuntimeError("boom"))
    task = await _start_daemon(False, browser)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            with pytest.raises(BridgeError) as excinfo:
                await session.request("eval")
            assert not isinstance(excinfo.value, BridgeRefusedError)
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


# --- Session fields ----------------------------------------------------------


async def test_missing_session_field_maps_to_default(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, api_version=2)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            assert await session.request("tabs") == {"method": "tabs"}
            assert browser.sessions == ["default"]
            assert browser.dirs == [[]]
            assert browser.cwds == [None]
            assert browser.view_dirs_list == [[]]
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


async def test_session_and_screenshot_dirs_pass_through(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, api_version=2)
    try:
        session = await Session.connect(headless=False, api_version=2, spawn=False)
        try:
            result = await session.request(
                "tabs", session="sess-abc", screenshot_dirs=["/a", "/b"], cwd="/w", view_dirs=["/v"]
            )
            assert result == {"method": "tabs"}
            assert browser.sessions == ["sess-abc"]
            assert browser.dirs == [["/a", "/b"]]
            assert browser.cwds == ["/w"]
            assert browser.view_dirs_list == [["/v"]]
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


# --- Serialization and id matching ------------------------------------------


async def test_calls_are_serialized_in_arrival_order(runtime: Path) -> None:
    browser = FakeBrowser(sleep=0.05)
    task = await _start_daemon(False, browser)
    try:
        first = await Session.connect(headless=False, api_version=1, spawn=False)
        second = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            browser.started.clear()
            first_result = asyncio.create_task(first.request("one"))
            await browser.started.wait()
            browser.started.clear()
            second_result = asyncio.create_task(second.request("two"))
            await asyncio.sleep(0.01)
            assert browser.methods == ["one"]
            assert browser.active == 1
            await browser.started.wait()
            assert browser.methods == ["one", "two"]
            assert browser.max_active == 1
            await asyncio.gather(first_result, second_result)
        finally:
            await first.close()
            await second.close()
    finally:
        await _stop_daemon(task)


# --- Version negotiation -----------------------------------------------------


async def test_version_too_new_is_rejected(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, api_version=2)
    try:
        with pytest.raises(BridgeError, match="outdated") as excinfo:
            await Session.connect(headless=False, api_version=3, spawn=False)
        assert "API 2" in str(excinfo.value)
        assert "client expects 3" in str(excinfo.value)
        for version in (2, 1):
            session = await Session.connect(headless=False, api_version=version, spawn=False)
            assert await session.request("tabs") == {"method": "tabs"}
            await session.close()
    finally:
        await _stop_daemon(task)


# --- Grace -------------------------------------------------------------------


async def test_daemon_exits_after_last_session_closes(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, grace=0.3)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        await session.close()
        await asyncio.wait_for(task, timeout=5)
        assert browser.closed
        assert not socket_path(False).exists()
    finally:
        await _stop_daemon(task)


async def test_session_during_grace_cancels_it(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, grace=0.3)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        await asyncio.sleep(0.5)  # longer than the grace period
        assert not task.done()
        assert not browser.closed
        await session.close()
        await asyncio.wait_for(task, timeout=5)
        assert browser.closed
    finally:
        await _stop_daemon(task)


async def test_daemon_with_no_session_exits_after_grace(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, grace=0.3)
    await asyncio.wait_for(task, timeout=5)
    assert browser.closed
    assert not socket_path(False).exists()


# --- Stop --------------------------------------------------------------------


async def test_stop_shuts_down_with_other_session_connected(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, grace=10.0)
    try:
        first = await Session.connect(headless=False, api_version=1, spawn=False)
        second = await Session.connect(headless=False, api_version=1, spawn=False)
        assert await first.request("stop") == {"stopped": True}
        await asyncio.wait_for(task, timeout=5)
        assert browser.closed
        with pytest.raises(BridgeError, match="Lost the local Brave connection"):
            await second.request("tabs")
        await first.close()
        await second.close()
    finally:
        await _stop_daemon(task)


async def test_stop_daemon_stops_running_daemon(runtime: Path) -> None:
    browser = FakeBrowser()
    task = await _start_daemon(False, browser, grace=10.0)
    try:
        assert await stop_daemon(headless=False) == {"stopped": True}
        await asyncio.wait_for(task, timeout=5)
        assert browser.closed
        assert not socket_path(False).exists()
    finally:
        await _stop_daemon(task)


async def test_stop_daemon_when_nothing_runs(runtime: Path) -> None:
    assert await stop_daemon(headless=False) == {"stopped": True}
    assert not socket_path(False).exists()
    assert _dir_names(runtime) == []


# --- Singleton / lock handover ------------------------------------------------


async def test_second_serve_does_not_take_over(runtime: Path) -> None:
    first_browser = FakeBrowser()
    task = await _start_daemon(False, first_browser, grace=10.0)
    try:
        second_browser = FakeBrowser()
        await serve(headless=False, api_version=1, browser=second_browser, grace=10.0, lock_wait=0.2)
        assert not second_browser.closed
        assert not task.done()
    finally:
        await _stop_daemon(task)
    assert first_browser.closed


async def test_handover_while_old_daemon_shuts_down(runtime: Path) -> None:
    first_browser = FakeBrowser(close_sleep=0.5)
    first_task = await _start_daemon(False, first_browser, grace=0.3)
    second_task: asyncio.Task[None] | None = None
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        await session.close()
        # A is now inside browser.close() and still holds the lock.
        await first_browser.closing.wait()
        second_browser = FakeBrowser()
        second_task = asyncio.create_task(
            serve(headless=False, api_version=1, browser=second_browser, grace=10.0, lock_wait=5.0)
        )
        # B acquires the lock after A releases it, then serves the new session.
        session = await _connect_ready(False)
        try:
            assert await session.request("tabs") == {"method": "tabs"}
        finally:
            await session.close()
        await asyncio.wait_for(first_task, timeout=5)
        await stop_daemon(headless=False)
        await asyncio.wait_for(second_task, timeout=5)
        assert second_browser.closed
    finally:
        await stop_daemon(headless=False)
        await asyncio.wait_for(first_task, timeout=5)
        if second_task is not None:
            await asyncio.wait_for(second_task, timeout=5)


# --- Request timeout ---------------------------------------------------------


async def test_request_timeout(runtime: Path) -> None:
    browser = FakeBrowser(sleep=0.5)
    task = await _start_daemon(False, browser)
    try:
        session = await Session.connect(headless=False, api_version=1, spawn=False)
        try:
            with pytest.raises(BridgeError, match="timed out"):
                await session.request("slow", timeout=0.1)
        finally:
            await session.close()
    finally:
        await _stop_daemon(task)


# --- Browser close errors are swallowed --------------------------------------


async def test_browser_close_error_is_swallowed(runtime: Path) -> None:
    browser = FakeBrowser(close_error=RuntimeError("close failed"))
    task = await _start_daemon(False, browser, grace=0.3)
    await asyncio.wait_for(task, timeout=5)
    assert not socket_path(False).exists()


# --- Spawn integration -------------------------------------------------------


_DAEMON_SCRIPT = """
import asyncio
import os
from roamr_mcp import bridge

class Fake:
    async def call(self, method, args, *, session=None, screenshot_dirs=None, cwd=None, view_dirs=None):
        return {"pid": os.getpid(), "method": method}
    async def close(self):
        pass

async def main():
    headless = os.environ.get("BRAVE_MCP_HEADLESS") == "1"
    await bridge.serve(headless=headless, api_version=1, browser=Fake(), grace=1.0)

asyncio.run(main())
"""


async def test_spawn_detached_daemon_and_it_exits(runtime: Path) -> None:
    session = await Session.connect(
        headless=False,
        api_version=1,
        spawn=True,
        daemon_argv=[sys.executable, "-c", _DAEMON_SCRIPT],
    )
    try:
        result = await session.request("ping")
        pid = result["pid"]
        assert result["method"] == "ping"
        assert _pid_running(pid)
    finally:
        await session.close()
    for _ in range(50):  # up to 5 seconds
        if not socket_path(False).exists():
            break
        await asyncio.sleep(0.1)
    assert not socket_path(False).exists()
    for _ in range(50):  # the process exits shortly after unlinking the socket
        if not _pid_running(pid):
            break
        await asyncio.sleep(0.1)
    assert not _pid_running(pid)


# --- hand-off CLI helpers ------------------------------------------------------


class _CliSession:
    """Stands in for ``Session`` in the hand-off CLI helpers; records connects and requests."""

    connects: list[dict[str, Any]] = []  # noqa: RUF012
    result: Any = None
    error: Exception | None = None
    instances: list["_CliSession"] = []  # noqa: RUF012

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    @classmethod
    async def connect(cls, **kwargs: Any) -> "_CliSession":
        cls.connects.append(kwargs)
        inst = cls()
        cls.instances.append(inst)
        return inst

    async def request(self, method: str, args: dict[str, Any] | None = None, **_kw: Any) -> Any:
        self.requests.append((method, args or {}))
        if type(self).error is not None:
            raise type(self).error  # type: ignore[misc]
        return type(self).result

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def cli_session(monkeypatch: pytest.MonkeyPatch) -> type[_CliSession]:
    _CliSession.connects = []
    _CliSession.instances = []
    _CliSession.result = None
    _CliSession.error = None
    monkeypatch.setattr(bridge_module, "Session", _CliSession)
    return _CliSession


async def test_handoff_list_sends_method_without_spawning(cli_session: type[_CliSession]) -> None:
    cli_session.result = [{"handoffId": "abc", "origin": "https://x:443", "expiresAt": "t"}, "junk", 5]
    out = await bridge_module.handoff_list()
    assert out == [{"handoffId": "abc", "origin": "https://x:443", "expiresAt": "t"}]
    assert cli_session.connects == [{"headless": False, "api_version": 0, "spawn": False}]
    assert cli_session.instances[0].requests == [("handoff_list", {})]
    assert cli_session.instances[0].closed


async def test_handoff_list_non_list_result_is_empty(cli_session: type[_CliSession]) -> None:
    cli_session.result = {"oops": 1}
    assert await bridge_module.handoff_list(headless=True) == []
    assert cli_session.connects[0]["headless"] is True


async def test_handoff_done_sends_id_and_code_without_spawning(cli_session: type[_CliSession]) -> None:
    cli_session.result = {"status": "done"}
    out = await bridge_module.handoff_done(handoff_id="hid", code="ABCD2345")
    assert out == {"status": "done"}
    assert cli_session.connects == [{"headless": False, "api_version": 0, "spawn": False}]
    assert cli_session.instances[0].requests == [("handoff_done", {"handoffId": "hid", "code": "ABCD2345"})]
    assert cli_session.instances[0].closed


async def test_handoff_done_non_dict_result_is_empty(cli_session: type[_CliSession]) -> None:
    cli_session.result = "weird"
    assert await bridge_module.handoff_done(handoff_id="h", code="c") == {}


async def test_handoff_done_error_propagates_and_closes(cli_session: type[_CliSession]) -> None:
    cli_session.error = BridgeError("Wrong code. 4 attempts left.")
    with pytest.raises(BridgeError, match="Wrong code"):
        await bridge_module.handoff_done(handoff_id="h", code="c")
    assert cli_session.instances[0].closed


async def test_handoff_helpers_never_spawn_a_daemon_when_none_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRAVE_MCP_RUNTIME_DIR", str(tmp_path / "rt"))
    ensure_runtime_dir()
    with pytest.raises(BridgeError):
        await bridge_module.handoff_list()
