"""Article extraction: pure trafilatura wrapper plus an isolated worker client."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
from typing import Any

MAX_HTML_BYTES = 2 * 1024 * 1024
JOB_TIMEOUT = 10.0

_WS = re.compile(r"[ \t\r\n\f]+")
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_PARAGRAPH_SPLIT = re.compile(r"\n+")
_TOO_LARGE_MSG = "Page too large for article mode (over 2 MB); use mode text."


class ArticleError(Exception):
    """Article extraction failed."""


class ArticleTooLarge(ArticleError):
    """Input HTML exceeds MAX_HTML_BYTES."""


def _too_large(html: str) -> bool:
    return len(html.encode("utf-8", errors="replace")) > MAX_HTML_BYTES


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


def extract_article(html: str, visible_text: str) -> dict[str, Any] | None:
    """Extract the main article; drop paragraphs absent from the rendered visible text."""
    if _too_large(html):
        raise ArticleTooLarge(_TOO_LARGE_MSG)
    try:
        from trafilatura import extract_with_metadata

        doc = extract_with_metadata(
            html,
            output_format="txt",
            include_links=False,
            include_tables=True,
            include_comments=False,
        )
    except Exception as exc:
        raise ArticleError(f"Article extraction failed: {type(exc).__name__}") from exc
    if doc is None:
        return None
    text = _FRONT_MATTER.sub("", doc.text or "", count=1)
    visible = _norm(visible_text)
    kept: list[str] = []
    removed = 0
    for para in _PARAGRAPH_SPLIT.split(text):
        norm = _norm(para)
        if not norm:
            continue
        if norm in visible:
            kept.append(norm)
        else:
            removed += len(norm)
    title = str(doc.title or "")
    while kept and title and kept[0] == _norm(title):
        kept.pop(0)
    return {
        "title": title,
        "author": str(doc.author or ""),
        "date": str(doc.date or ""),
        "body": "\n\n".join(kept),
        "articleHiddenRemoved": removed,
    }


class Reader:
    """Manages a persistent isolated worker subprocess running extract_article."""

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
            "roamr_mcp.reader_worker",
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

    async def extract(self, html: str, visible_text: str) -> dict[str, Any]:
        if _too_large(html):
            raise ArticleTooLarge(_TOO_LARGE_MSG)
        async with self._lock:
            if not self._alive():
                await self._restart()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise ArticleError("Article extraction failed.")
            line = json.dumps({"html": html, "visible_text": visible_text}) + "\n"
            try:
                proc.stdin.write(line.encode("utf-8"))
                await proc.stdin.drain()
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=JOB_TIMEOUT)
            except TimeoutError:
                await self._restart()
                raise ArticleError("Article extraction timed out.") from None
            except Exception:
                await self._restart()
                raise ArticleError("Article extraction failed.") from None
            reply: Any = None
            if raw:
                with contextlib.suppress(ValueError):
                    reply = json.loads(raw.decode("utf-8"))
            if not isinstance(reply, dict):
                await self._restart()
                raise ArticleError("Article extraction failed.")
        if not reply.get("ok"):
            raise ArticleError(str(reply.get("error") or "Article extraction failed.")[:200])
        article = reply.get("article")
        if not isinstance(article, dict):
            raise ArticleError("No article found; use mode text.")
        return article
