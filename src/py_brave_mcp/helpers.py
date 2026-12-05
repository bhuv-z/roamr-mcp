"""Pure helpers ported from brave-mcp's browser.mjs.

Visibility checks (frame_visible, embeds_forbidden) build on settings.agent_visible
and settings.is_forbidden; page_controls, strip_icons, upload_paths, redact_url and
valid_key keep the semantics of their Node originals. Upload rejections share one
message that never contains a path, so it cannot reveal whether a file exists.
"""

import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from py_brave_mcp.settings import agent_visible, is_forbidden


class UploadError(ValueError):
    """Raised when the upload folder is missing or an upload path is rejected."""


class FrameLike(Protocol):
    """Structural match for playwright.async_api.Frame (url and parent_frame are properties)."""

    @property
    def url(self) -> str: ...

    @property
    def parent_frame(self) -> "FrameLike | None": ...


class PageLike(Protocol):
    """Structural match for playwright.async_api.Page."""

    @property
    def frames(self) -> Sequence[FrameLike]: ...


def frame_visible(frame: FrameLike, blocked: list[str], devtools_port: int | None) -> bool:
    """True only if this frame and every surrounding (ancestor) frame is agent-visible."""
    item: FrameLike | None = frame
    while item is not None:
        if not agent_visible(item.url, blocked, devtools_port):
            return False
        item = item.parent_frame
    return True


def embeds_forbidden(page: PageLike, blocked: list[str], devtools_port: int | None) -> bool:
    """True if any frame of the page is forbidden (child frames count via their own url)."""
    return any(is_forbidden(frame.url, blocked, devtools_port) for frame in page.frames)


def page_controls(
    items: list[dict[str, Any]],
    *,
    control_offset: int = 0,
    max_controls: int = 200,
    control_filter: str | None = None,
) -> tuple[list[dict[str, Any]], int, int | None]:
    """Filter by label or context and cut out one page; knows only described elements.

    The filter is a case-insensitive substring of ``"{label} {context}"``; an empty
    or blank filter means no filter. Returns (page, controls_total, next_control_offset).
    """
    needle = control_filter.strip().lower() if control_filter else ""
    if needle:
        matching = [item for item in items if needle in f"{item.get('label', '')} {item.get('context') or ''}".lower()]
    else:
        matching = list(items)
    page = matching[control_offset : control_offset + max_controls]
    total = len(matching)
    next_offset = control_offset + len(page) if control_offset + len(page) < total else None
    return page, total, next_offset


# Icon characters from webfonts (Unicode Private Use Area) carry no meaning and only cost tokens.
_ICON_CHARS = re.compile(r"[\uE000-\uF8FF\U000F0000-\U000FFFFD\U00100000-\U0010FFFD]")


def strip_icons(text: str) -> str:
    """Remove icon characters; lines that consisted only of icons disappear, real blank lines remain."""
    kept_lines: list[str] = []
    for line in text.split("\n"):
        kept = _ICON_CHARS.sub("", line)
        if kept.strip() or not line.strip():
            kept_lines.append(kept)
    return "\n".join(kept_lines)


def upload_root() -> Path:
    """Upload folder: BRAVE_MCP_UPLOAD_DIR, else ~/.local/share/py-brave-mcp/uploads."""
    env = os.getenv("BRAVE_MCP_UPLOAD_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "share" / "py-brave-mcp" / "uploads"


# One message for missing, outside and folder: reveals neither real paths nor whether a file exists.
_UPLOAD_DENIED = (
    "File not available for upload. Only regular files inside the upload folder (BRAVE_MCP_UPLOAD_DIR) can be uploaded."
)


def _is_inside(base: Path, target: Path) -> bool:
    """True if target lies strictly below base (base itself does not count), lexically."""
    try:
        target.relative_to(base)
    except ValueError:
        return False
    return target != base


def upload_paths(files: list[str], root: Path | None = None) -> list[Path]:
    """Resolve upload file names against the upload folder; only regular files inside it.

    Checks the path text first, then the realpath (resolves symlinks so no link leads
    outside); folders and missing files are rejected like paths outside the root.
    """
    try:
        base = (upload_root() if root is None else root).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise UploadError("Upload folder does not exist (BRAVE_MCP_UPLOAD_DIR).") from error

    results: list[Path] = []
    for file in files:
        # Lexical normalization only (like Node's path.resolve): resolve() would follow
        # symlinks here, but the symlink check must happen after this path-text check.
        wanted = Path(os.path.normpath(base / file))
        if not _is_inside(base, wanted):
            raise UploadError(_UPLOAD_DENIED)
        real = Path(os.path.realpath(wanted))
        if not _is_inside(base, real) or not real.is_file():
            raise UploadError(_UPLOAD_DENIED)
        results.append(real)
    return results


# Values of parameters that look like credentials are removed from addresses (network log for agents).
_SECRET_PARAM = re.compile(r"token|key|secret|auth|session|sig|pass|code|jwt|credential|ticket", re.IGNORECASE)


def redact_url(raw: str) -> str:
    """Drop user/password, blacken secret-looking query values and the fragment.

    Non-secret parameters keep their order; unparsable input is returned truncated.
    """
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw[:200]
    if not parts.scheme or not parts.netloc:
        # new URL() rejects relative addresses; such input stays as it is (truncated).
        return raw[:200]
    netloc = parts.netloc.rpartition("@")[2]  # drop user:password@
    pairs = [
        (name, "REDACTED" if _SECRET_PARAM.search(name) else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    fragment = "REDACTED" if parts.fragment else ""
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs), fragment))


# Key names like Enter, ArrowDown, Control+a, Meta+Shift+P; no free strings.
_KEY_RE = re.compile(
    r"((Control|Shift|Alt|Meta|ControlOrMeta)\+){0,3}"
    r"([A-Za-z0-9]|F[1-9]|F1[0-2]|Enter|Tab|Escape|Backspace|Delete|Space|Home|End|"
    r"PageUp|PageDown|Insert|Arrow(?:Up|Down|Left|Right)|[\-=,.\/;'\[\]`])"
)


def valid_key(key: object) -> bool:
    """True only for named keys and modifier combinations the keyboard API accepts."""
    return isinstance(key, str) and _KEY_RE.fullmatch(key) is not None
