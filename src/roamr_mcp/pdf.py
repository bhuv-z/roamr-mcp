"""PDF text extraction: client for an isolated pypdf worker subprocess."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
from typing import Any

MAX_PDF_BYTES = 20 * 1024 * 1024  # equals local_view.MAX_BODY_BYTES
JOB_TIMEOUT = 20.0

_FAILED_MSG = "PDF extraction failed."
_TOO_LARGE_MSG = "PDF too large to read (over 20 MB)."


class PdfError(Exception):
    """PDF extraction failed."""


class PdfTooLarge(PdfError):
    """Input PDF exceeds MAX_PDF_BYTES."""


class Pdf:
    """Manages a persistent isolated worker subprocess running pypdf extraction."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _spawn(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "roamr_mcp.pdf_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()

    async def _restart(self) -> None:
        await self._kill()
        await self._spawn()

    async def start(self) -> None:
        async with self._lock:
            if not self._alive():
                await self._spawn()

    async def close(self) -> None:
        async with self._lock:
            await self._kill()

    async def extract(self, data: bytes) -> dict[str, Any]:
        if len(data) > MAX_PDF_BYTES:
            raise PdfTooLarge(_TOO_LARGE_MSG)
        async with self._lock:
            if not self._alive():
                await self._restart()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise PdfError(_FAILED_MSG)
            stdin, stdout = proc.stdin, proc.stdout
            line = json.dumps({"data": base64.b64encode(data).decode("ascii")}) + "\n"

            async def _send_and_read() -> bytes:
                stdin.write(line.encode("ascii"))
                await stdin.drain()
                return await stdout.readline()

            try:
                raw = await asyncio.wait_for(_send_and_read(), timeout=JOB_TIMEOUT)
            except asyncio.CancelledError:
                # The worker may still emit a reply that the next job would misread.
                await self._kill()
                raise
            except TimeoutError:
                await self._restart()
                raise PdfError("PDF extraction timed out.") from None
            except Exception:
                await self._restart()
                raise PdfError(_FAILED_MSG) from None
            reply: Any = None
            if raw:
                with contextlib.suppress(ValueError):
                    reply = json.loads(raw.decode("utf-8"))
            if not isinstance(reply, dict):
                await self._restart()
                raise PdfError(_FAILED_MSG)
            if not reply.get("ok"):
                # Worker may be wedged after a failure (e.g. memory); start clean for the next job.
                await self._restart()
                raise PdfError(str(reply.get("error") or _FAILED_MSG)[:200])
        return {
            "text": str(reply.get("text", "")),
            "title": str(reply.get("title", "")),
            "pdfPages": int(reply.get("pdfPages", 0)),
            "pdfPagesTruncated": bool(reply.get("pdfPagesTruncated", False)),
        }
