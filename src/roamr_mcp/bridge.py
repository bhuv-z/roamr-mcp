"""Shared local daemon driving one dedicated Brave browser per mode.

A single background daemon per mode (``visible`` or ``headless``) owns the
dedicated browser. Sessions keep a persistent connection open for as long as the
agent needs it; the daemon shuts down shortly after the last session disconnects,
on ``stop``, or on SIGTERM/SIGINT.

Wire protocol (newline-delimited JSON over a Unix stream socket):

* A connection opens with ``{"hello": {"apiVersion": N}}``; the daemon answers
  ``{"ok": true}`` or ``{"error": ...}`` (version mismatch) and closes on error.
* Then any number of requests
  ``{"id": int, "method": str, "args": object, "session": str, "screenshotDirs": [str, ...],
  "cwd": str, "viewDirs": [str, ...]}``,
  each answered by ``{"id": int, "result": ...}`` or ``{"id": int, "error": str}``.
  Requests may be in flight concurrently and are matched by ``id``.
  ``session``, ``screenshotDirs``, ``cwd`` and ``viewDirs`` are optional reserved fields; a client
  that omits ``session`` (a v1 client) gets the fixed default session ``"default"``, a client that
  omits ``screenshotDirs`` or ``viewDirs`` gets an empty list, and a client that omits ``cwd`` gets none.
* ``{"id": int, "method": "stop"}`` shuts the daemon down regardless of sessions.
"""

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import signal
import stat
import subprocess  # only used to spawn our own daemon  # nosec B404
import sys
import time
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any, Protocol

from roamr_mcp.browser import RefusedError

__all__ = [
    "CONNECT_WAIT",
    "DEFAULT_GRACE",
    "LOCK_WAIT",
    "REQUEST_TIMEOUT",
    "BridgeError",
    "BridgeRefusedError",
    "BrowserLike",
    "Session",
    "ensure_runtime_dir",
    "handoff_done",
    "handoff_list",
    "mode_name",
    "runtime_dir",
    "serve",
    "socket_path",
    "stop_daemon",
]

_log = logging.getLogger(__name__)

DEFAULT_GRACE = 30.0
REQUEST_TIMEOUT = 45.0
LOCK_WAIT = 15.0
CONNECT_WAIT = 20.0

_MAX_REQUEST_LINE = 2_000_000
_MAX_RESPONSE_LINE = 32_000_000

_LOST = "Lost the local Brave connection; try again."
_SHUTTING_DOWN = "Brave connection is shutting down."
_TIMED_OUT = "Local browser request timed out."
_NO_DAEMON = "No running Brave connection."
_COULD_NOT_START = "Could not start the local Brave connection."
_UNKNOWN_SOCKET = "Unknown socket file."
_RUNTIME_DIR = "Runtime directory must be owned by your user and have mode 0700."


class BridgeError(Exception):
    """Raised for any bridge-level failure the caller should see."""


class BridgeRefusedError(BridgeError):
    """The daemon refused the call in protection mode (strict)."""


class BrowserLike(Protocol):
    """The injected browser; only these two methods are used."""

    async def call(
        self,
        method: str,
        args: dict[str, Any],
        *,
        session: str = "default",
        screenshot_dirs: list[str] | None = None,
        cwd: str | None = None,
        view_dirs: list[str] | None = None,
    ) -> Any: ...

    async def close(self) -> None: ...


def runtime_dir() -> Path:
    """Runtime directory: ``BRAVE_MCP_RUNTIME_DIR``, else ``/tmp/roamr-mcp-<uid>``."""
    env = os.getenv("BRAVE_MCP_RUNTIME_DIR")
    if env:
        return Path(env)
    return Path(f"/tmp/roamr-mcp-{os.getuid()}")  # noqa: S108 - created 0700, owner-checked, fail-closed  # nosec B108


def ensure_runtime_dir() -> Path:
    """Create the runtime directory (0700) and reject anything insecure."""
    path = runtime_dir()
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.getuid()
        or (info.st_mode & 0o077) != 0
    ):
        raise BridgeError(_RUNTIME_DIR)
    return path


def mode_name(headless: bool) -> str:
    """``"headless"`` or ``"visible"``."""
    return "headless" if headless else "visible"


def socket_path(headless: bool) -> Path:
    """Unix socket path for the mode; siblings are ``<mode>.lock`` and ``<mode>.log``."""
    return runtime_dir() / f"{mode_name(headless)}.sock"


def _lock_path(headless: bool) -> Path:
    return runtime_dir() / f"{mode_name(headless)}.lock"


def _log_path(headless: bool) -> Path:
    return runtime_dir() / f"{mode_name(headless)}.log"


def _first_line(message: str) -> str:
    # Playwright appends a call log that can contain addresses of intermediate pages.
    return message.split("\n", 1)[0]


def _outdated(daemon_version: int, client_version: int) -> str:
    return (
        f"Shared Brave connection is outdated (API {daemon_version}, "
        f"client expects {client_version}). Restart with: roamr-mcp --stop"
    )


async def _acquire_lock(headless: bool, lock_wait: float) -> int | None:
    fd = os.open(_lock_path(headless), os.O_RDWR | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    deadline = time.monotonic() + lock_wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            await asyncio.sleep(0.1)
        else:
            return fd


def _release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


async def serve(
    *,
    headless: bool,
    api_version: int,
    browser: BrowserLike,
    grace: float = DEFAULT_GRACE,
    lock_wait: float = LOCK_WAIT,
) -> None:
    """Run the daemon until the last session ends, ``stop``, or a signal arrives."""
    ensure_runtime_dir()
    lock_fd = await _acquire_lock(headless, lock_wait)
    if lock_fd is None:
        return  # another daemon for this mode is already running
    daemon = _Daemon(headless=headless, api_version=api_version, browser=browser, grace=grace)
    try:
        await daemon.run()
    finally:
        _release_lock(lock_fd)


class _Daemon:
    def __init__(self, *, headless: bool, api_version: int, browser: BrowserLike, grace: float) -> None:
        self.headless = headless
        self.api_version = api_version
        self.browser = browser
        self.grace = grace
        self.sock = socket_path(headless)
        self.call_lock = asyncio.Lock()
        self.connections: set[asyncio.StreamWriter] = set()
        self.tasks: set[asyncio.Task[None]] = set()
        self.sessions = 0
        self.grace_task: asyncio.Task[None] | None = None
        self.server: asyncio.Server | None = None
        self._closing = False
        self._shutdown_event = asyncio.Event()
        self._signals: set[int] = set()

    async def run(self) -> None:
        self._prepare_socket()
        self.server = await asyncio.start_unix_server(self._handle, path=str(self.sock), limit=_MAX_REQUEST_LINE)
        self.sock.chmod(0o600)
        self._install_signals()
        self._arm_grace()
        try:
            await self._shutdown_event.wait()
        finally:
            await self._shutdown()

    def _prepare_socket(self) -> None:
        try:
            info = self.sock.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
            self.sock.unlink()
            return
        raise BridgeError(_UNKNOWN_SOCKET)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections.add(writer)
        counted = False
        try:
            line = await self._read_line(reader)
            if line is None:
                return
            try:
                message = json.loads(line)
            except ValueError:
                writer.close()
                return
            if not isinstance(message, dict) or not isinstance(message.get("hello"), dict):
                writer.close()
                return
            hello = message["hello"]
            if "apiVersion" not in hello:
                writer.close()
                return
            client_version = hello["apiVersion"]
            if isinstance(client_version, int) and client_version > self.api_version:
                await self._reply(writer, {"error": _outdated(self.api_version, client_version)})
                return
            await self._reply(writer, {"ok": True})
            counted = True
            self._session_up()
            while True:
                line = await self._read_line(reader)
                if line is None:
                    return
                try:
                    message = json.loads(line)
                except ValueError:
                    writer.close()
                    return
                if not isinstance(message, dict):
                    writer.close()
                    return
                request_id = message.get("id")
                if not isinstance(request_id, int):
                    writer.close()
                    return
                method = message.get("method")
                if not isinstance(method, str):
                    await self._reply(writer, {"id": request_id, "error": "Invalid request."})
                    continue
                args = message.get("args")
                if not isinstance(args, dict):
                    args = {}
                session = message.get("session")
                if not isinstance(session, str):
                    session = "default"
                screenshot_dirs = message.get("screenshotDirs")
                if not isinstance(screenshot_dirs, list):
                    screenshot_dirs = []
                cwd = message.get("cwd")
                if not isinstance(cwd, str):
                    cwd = None
                view_dirs = message.get("viewDirs")
                if not isinstance(view_dirs, list):
                    view_dirs = []
                if method == "stop":
                    await self._reply(writer, {"id": request_id, "result": {"stopped": True}})
                    self.request_shutdown()
                    return
                self._spawn(self._dispatch(writer, request_id, method, args, session, screenshot_dirs, cwd, view_dirs))
        finally:
            if counted:
                self._session_down()
            self.connections.discard(writer)
            writer.close()

    async def _dispatch(
        self,
        writer: asyncio.StreamWriter,
        request_id: int,
        method: str,
        args: dict[str, Any],
        session: str,
        screenshot_dirs: list[str],
        cwd: str | None,
        view_dirs: list[str],
    ) -> None:
        async with self.call_lock:
            if self._closing:
                await self._reply(writer, {"id": request_id, "error": _SHUTTING_DOWN})
                return
            try:
                result = await self.browser.call(
                    method, args, session=session, screenshot_dirs=screenshot_dirs, cwd=cwd, view_dirs=view_dirs
                )
            except RefusedError as error:
                await self._reply(writer, {"id": request_id, "error": _first_line(str(error)), "refused": True})
                return
            except Exception as error:
                await self._reply(writer, {"id": request_id, "error": _first_line(str(error))})
                return
            await self._reply(writer, {"id": request_id, "result": result})

    @staticmethod
    async def _read_line(reader: asyncio.StreamReader) -> bytes | None:
        try:
            line = await reader.readline()
        except (asyncio.LimitOverrunError, ValueError):
            return None
        if not line or len(line) > _MAX_REQUEST_LINE:
            return None
        return line

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, payload: object) -> None:
        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
        except (ConnectionError, RuntimeError):
            # The client disconnected; there is nothing left to send to.
            _log.debug("dropping a reply: the client disconnected")

    def _session_up(self) -> None:
        self.sessions += 1
        if self.grace_task is not None:
            self.grace_task.cancel()
            self.grace_task = None

    def _session_down(self) -> None:
        self.sessions -= 1
        if self.sessions == 0 and not self._closing:
            self._arm_grace()

    def _arm_grace(self) -> None:
        if self.grace_task is not None or self._closing:
            return
        self.grace_task = asyncio.create_task(self._grace_timer())

    async def _grace_timer(self) -> None:
        try:
            await asyncio.sleep(self.grace)
        except asyncio.CancelledError:
            return
        self.grace_task = None
        self.request_shutdown()

    def request_shutdown(self) -> None:
        if not self._closing:
            self._closing = True
            self._shutdown_event.set()

    def _install_signals(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except (NotImplementedError, RuntimeError, ValueError):
                continue
            self._signals.add(sig)

    def _remove_signals(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in self._signals:
            with contextlib.suppress(ValueError):
                loop.remove_signal_handler(sig)
        self._signals.clear()

    async def _shutdown(self) -> None:
        self._closing = True
        self._remove_signals()
        if self.grace_task is not None:
            self.grace_task.cancel()
            self.grace_task = None
        if self.server is not None:
            self.server.close()
        # Let the in-flight browser call finish; queued calls see ``_closing`` and
        # reply "shutting down" without starting a new one.
        async with self.call_lock:
            pass
        try:
            await self.browser.close()
        except Exception:
            _log.exception("closing the browser failed")
        for writer in list(self.connections):
            writer.close()
        self.connections.clear()
        if self.server is not None:
            await self.server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            self.sock.unlink()


class Session:
    """A persistent client connection to the daemon."""

    def __init__(self, *, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, api_version: int) -> None:
        self._reader = reader
        self._writer = writer
        self._api_version = api_version
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._lost = False
        self._lost_reason = _LOST
        self._closed = False

    @classmethod
    async def connect(
        cls,
        *,
        headless: bool,
        api_version: int,
        spawn: bool = True,
        daemon_argv: Sequence[str] | None = None,
    ) -> "Session":
        ensure_runtime_dir()
        sock = socket_path(headless)
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock), limit=_MAX_RESPONSE_LINE)
        except FileNotFoundError:
            if not spawn:
                raise BridgeError(_NO_DAEMON) from None
            cls._spawn(headless, daemon_argv)
            reader, writer = await cls._wait_for_daemon(headless)
        except ConnectionRefusedError:
            if not spawn:
                raise BridgeError(_NO_DAEMON) from None
            cls._check_socket_file(sock)
            cls._spawn(headless, daemon_argv)
            reader, writer = await cls._wait_for_daemon(headless)
        session = cls(reader=reader, writer=writer, api_version=api_version)
        try:
            await session._hello()
        except BaseException:
            await session.close()
            raise
        return session

    @staticmethod
    def _spawn(headless: bool, daemon_argv: Sequence[str] | None) -> None:
        argv = list(daemon_argv) if daemon_argv is not None else [sys.executable, "-m", "roamr_mcp", "--bridge"]
        env = dict(os.environ)
        env["BRAVE_MCP_HEADLESS"] = "1" if headless else "0"
        log_fd = os.open(_log_path(headless), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(log_fd, 0o600)
            subprocess.Popen(  # noqa: S603 - spawns our own daemon, never untrusted input  # nosec B603
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                start_new_session=True,
                env=env,
            )
        finally:
            os.close(log_fd)

    @classmethod
    async def _wait_for_daemon(cls, headless: bool) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        sock = socket_path(headless)
        deadline = time.monotonic() + CONNECT_WAIT
        while True:
            try:
                return await asyncio.open_unix_connection(str(sock), limit=_MAX_RESPONSE_LINE)
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.1)
        raise BridgeError(_COULD_NOT_START)

    @staticmethod
    def _check_socket_file(sock: Path) -> None:
        try:
            info = sock.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise BridgeError(_UNKNOWN_SOCKET)

    async def _hello(self) -> None:
        self._writer.write((json.dumps({"hello": {"apiVersion": self._api_version}}) + "\n").encode("utf-8"))
        await self._writer.drain()
        line = await self._reader.readline()
        if not line:
            raise BridgeError(_LOST)
        try:
            reply = json.loads(line)
        except ValueError:
            raise BridgeError(_LOST) from None
        if not isinstance(reply, dict):
            raise BridgeError(_LOST)
        if reply.get("ok") is True:
            self._reader_task = asyncio.create_task(self._read_loop())
            return
        error = reply.get("error")
        if isinstance(error, str):
            raise BridgeError(error)
        raise BridgeError(_LOST)

    async def _read_loop(self) -> None:
        try:
            while True:
                try:
                    line = await self._reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    self._lost_reason = "Local browser response was too large."
                    break
                if not line:
                    break
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(reply, dict):
                    continue
                request_id = reply.get("id")
                if not isinstance(request_id, int):
                    continue
                future = self._pending.pop(request_id, None)
                if future is None or future.done():
                    continue
                error = reply.get("error")
                if isinstance(error, str):
                    refused = reply.get("refused") is True
                    future.set_exception(BridgeRefusedError(error) if refused else BridgeError(error))
                else:
                    future.set_result(reply.get("result"))
        finally:
            self._fail_all()

    def _fail_all(self) -> None:
        self._lost = True
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(BridgeError(self._lost_reason))

    async def request(
        self,
        method: str,
        args: dict[str, Any] | None = None,
        timeout: float = REQUEST_TIMEOUT,  # noqa: ASYNC109
        *,
        session: str | None = None,
        screenshot_dirs: list[str] | None = None,
        cwd: str | None = None,
        view_dirs: list[str] | None = None,
    ) -> Any:
        if self._lost:
            raise BridgeError(self._lost_reason)
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload_dict: dict[str, Any] = {"id": request_id, "method": method, "args": args or {}}
        if session is not None:
            payload_dict["session"] = session
        if screenshot_dirs is not None:
            payload_dict["screenshotDirs"] = screenshot_dirs
        if cwd is not None:
            payload_dict["cwd"] = cwd
        if view_dirs is not None:
            payload_dict["viewDirs"] = view_dirs
        payload = json.dumps(payload_dict).encode("utf-8") + b"\n"
        try:
            self._writer.write(payload)
            await self._writer.drain()
        except Exception:
            self._pending.pop(request_id, None)
            self._fail_all()
            raise BridgeError(self._lost_reason) from None
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            self._pending.pop(request_id, None)
            raise BridgeError(_TIMED_OUT) from None

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        task = self._reader_task
        self._reader_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._writer.close()


async def _cli_request(headless: bool, method: str, args: dict[str, Any]) -> Any:
    """One request to a RUNNING daemon (never spawns one); the client counts as a session while it lasts."""
    session = await Session.connect(headless=headless, api_version=0, spawn=False)
    try:
        return await session.request(method, args)
    finally:
        await session.close()


async def handoff_list(*, headless: bool = False) -> list[dict[str, Any]]:
    """Active hand-offs (id, origin, expiry); never codes."""
    result = await _cli_request(headless, "handoff_list", {})
    return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []


async def handoff_done(*, headless: bool = False, handoff_id: str, code: str) -> dict[str, Any]:
    """Complete a hand-off with the human's code; raises ``BridgeError`` on a wrong code or id."""
    result = await _cli_request(headless, "handoff_done", {"handoffId": handoff_id, "code": code})
    return result if isinstance(result, dict) else {}


async def stop_daemon(*, headless: bool) -> dict[str, Any]:
    """Ask the daemon to stop; returns ``{"stopped": True}`` and never spawns."""
    ensure_runtime_dir()
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path(headless)), limit=_MAX_RESPONSE_LINE)
    except (FileNotFoundError, ConnectionRefusedError):
        return {"stopped": True}
    try:
        # apiVersion 0 is never newer than the daemon, so stop works against any version.
        writer.write(b'{"hello": {"apiVersion": 0}}\n')
        writer.write(b'{"id": 1, "method": "stop"}\n')
        await writer.drain()
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get("id") != 1:
                continue
            error = reply.get("error")
            if isinstance(error, str):
                raise BridgeError(error)
            result = reply.get("result")
            return result if isinstance(result, dict) else {"stopped": True}
    finally:
        writer.close()
    return {"stopped": True}
