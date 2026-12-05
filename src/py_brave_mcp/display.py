"""Start a private Xvfb display for headless mode.

In headless mode the server runs a normal headed Brave on a private Xvfb
display instead of a real screen. On WSL2, WSLg mounts /tmp/.X11-unix
read-only, so Xvfb cannot create its socket file there; it still works through
the Linux abstract socket "@/tmp/.X11-unix/X<N>". Xvfb's -displayfd option
hangs in that situation, so the display number is picked here instead, and
readiness is detected by looking for the abstract socket in /proc/net/unix.
"""

import asyncio
import shutil
import time
from pathlib import Path

_POLL_INTERVAL = 0.05
_STOP_TIMEOUT = 5.0
_TIMEOUT_KILL_GRACE = 2.0


class XvfbError(RuntimeError):
    """Xvfb is missing, no display number is free, or a display did not become ready."""


class VirtualDisplay:
    """One Xvfb process on a private display number (":N")."""

    def __init__(
        self,
        *,
        width: int = 1920,
        height: int = 1080,
        first: int = 99,
        attempts: int = 50,
        proc_net_unix: Path = Path("/proc/net/unix"),
        tmp_dir: Path = Path("/tmp"),  # noqa: S108 - the X server socket directory is fixed  # nosec B108
        ready_timeout: float = 5.0,
    ) -> None:
        self.width = width
        self.height = height
        self.first = first
        self.attempts = attempts
        self.proc_net_unix = proc_net_unix
        self.tmp_dir = tmp_dir
        self.ready_timeout = ready_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._display: str | None = None

    @property
    def display(self) -> str | None:
        """The display name while running ("N" prefixed with a colon), else None."""
        return self._display

    async def start(self) -> str:
        """Start Xvfb on the first free display number; return ":N"."""
        if self._display is not None:
            return self._display
        binary = shutil.which("Xvfb")
        if binary is None:
            raise XvfbError(
                "Xvfb not found. Install it with: sudo apt install xvfb "
                "(needed for headless mode, BRAVE_MCP_HEADLESS=1)."
            )
        for number in range(self.first, self.first + self.attempts):
            if self._is_taken(number):
                continue
            process = await asyncio.create_subprocess_exec(
                binary,
                f":{number}",
                "-screen",
                "0",
                f"{self.width}x{self.height}x24",
                "-nolisten",
                "tcp",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            # Another server grabbed the display: try the next one.
            if not await self._wait_ready(number, process):
                continue
            self._process = process
            self._display = f":{number}"
            return self._display
        raise XvfbError("No free X display number for Xvfb.")

    async def stop(self) -> None:
        """Stop Xvfb; idempotent and safe if start() was never called."""
        process, self._process = self._process, None
        self._display = None
        if process is not None:
            await _terminate(process, _STOP_TIMEOUT)

    async def __aenter__(self) -> "VirtualDisplay":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    def _is_taken(self, number: int) -> bool:
        if (self.tmp_dir / f".X{number}-lock").exists():
            return True
        if (self.tmp_dir / ".X11-unix" / f"X{number}").exists():
            return True
        return self._abstract_socket_present(number)

    def _abstract_socket_present(self, number: int) -> bool:
        return f"@/tmp/.X11-unix/X{number}" in self._read_proc_net_unix()

    def _read_proc_net_unix(self) -> str:
        try:
            return self.proc_net_unix.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    async def _wait_ready(self, number: int, process: asyncio.subprocess.Process) -> bool:
        """True once the display is reachable, False if the process exited first."""
        deadline = time.monotonic() + self.ready_timeout
        while True:
            if self._abstract_socket_present(number) or (self.tmp_dir / ".X11-unix" / f"X{number}").exists():
                return True
            if process.returncode is not None:
                return False
            if time.monotonic() >= deadline:
                await _terminate(process, _TIMEOUT_KILL_GRACE)
                raise XvfbError(f"Xvfb did not start on :{number} within {self.ready_timeout} s.")
            await asyncio.sleep(_POLL_INTERVAL)


async def _terminate(process: asyncio.subprocess.Process, grace: float) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), grace)
    except TimeoutError:
        process.kill()
        await process.wait()
