"""Pure helpers for page visibility, controls, uploads and URL redaction.

Visibility checks (frame_visible, embeds_forbidden) build on settings.agent_visible
and settings.is_forbidden; page_controls, strip_icons, upload_paths, redact_url and
valid_key implement those behaviours. Upload rejections share one message that
never contains a path, so it cannot reveal whether a file exists.
"""

import os
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from roamr_mcp.settings import agent_visible, is_forbidden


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


def _migrate_dir(old: Path, new: Path) -> None:
    """Rename one legacy default folder to its new name; warn and leave it alone when that is not safe."""
    try:
        new.lstat()
        return
    except FileNotFoundError:
        pass
    except OSError:
        return
    try:
        info = old.lstat()
    except FileNotFoundError:
        return
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        print(f"roamr-mcp: not migrating {old} (not a plain directory); move it to {new} by hand.", file=sys.stderr)
        return
    if info.st_uid != os.getuid():
        print(f"roamr-mcp: not migrating {old} (owned by another user); move it to {new} by hand.", file=sys.stderr)
        return
    try:
        old.rename(new)
    except OSError:
        print(f"roamr-mcp: could not move {old}; move it to {new} by hand.", file=sys.stderr)


def migrate_legacy_data() -> None:
    """Move the old default py-brave-mcp config and data folders to their roamr-mcp names. Never raises.

    Only the DEFAULT folders move, and only when the new one does not exist (no merge, no overwrite). A custom
    location chosen via BRAVE_MCP_SETTINGS (config) or BRAVE_MCP_UPLOAD_DIR / BRAVE_MCP_SCREENSHOT_DIRS (data)
    belongs to the user, so the matching default folder is left untouched.
    """
    try:
        home = Path.home()
        if not os.getenv("BRAVE_MCP_SETTINGS"):
            _migrate_dir(home / ".config" / "py-brave-mcp", home / ".config" / "roamr-mcp")
        if not (os.getenv("BRAVE_MCP_UPLOAD_DIR") or os.getenv("BRAVE_MCP_SCREENSHOT_DIRS")):
            _migrate_dir(home / ".local" / "share" / "py-brave-mcp", home / ".local" / "share" / "roamr-mcp")
    except Exception:  # never stop startup
        return


def upload_root() -> Path:
    """Upload folder: BRAVE_MCP_UPLOAD_DIR, else ~/.local/share/roamr-mcp/uploads."""
    env = os.getenv("BRAVE_MCP_UPLOAD_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "share" / "roamr-mcp" / "uploads"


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
    """Drop user/password, blacken secret-looking query values and secret-looking fragment pairs.

    Non-secret parameters keep their order; ordinary fragments stay verbatim; unparsable input is returned truncated.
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
    if not parts.fragment:
        fragment = ""
    elif "=" in parts.fragment:
        frag_pairs = [
            (name, "REDACTED" if _SECRET_PARAM.search(name) else value)
            for name, value in parse_qsl(parts.fragment, keep_blank_values=True)
        ]
        fragment = urlencode(frag_pairs)
    else:
        fragment = parts.fragment  # ordinary fragment like "#api": no key=value, keep verbatim
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs), fragment))


def validate_url(url: str) -> str:
    """Return ``url`` unchanged when valid; otherwise raise ValueError with the fixed message "Invalid URL.".

    Valid means: at most 8192 characters, no control character or whitespace anywhere, scheme http,
    https or file (file may have an empty netloc but needs a path), port within 1..65535 when given,
    and no embedded credentials. The message never contains the rejected value.
    """
    if len(url) > 8192:
        raise ValueError("Invalid URL.")
    for char in url:
        if ord(char) < 0x20 or ord(char) == 0x7F or char.isspace():
            raise ValueError("Invalid URL.")
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError on malformed or out-of-range ports
    except ValueError:
        raise ValueError("Invalid URL.") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https", "file"):
        raise ValueError("Invalid URL.")
    if parts.username or parts.password:
        raise ValueError("Invalid URL.")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid URL.")
    if scheme == "file":
        # file:///path has an empty netloc; any file URL still needs a path.
        if not parts.path:
            raise ValueError("Invalid URL.")
    elif not parts.netloc:
        raise ValueError("Invalid URL.")
    return url


# Key names like Enter, ArrowDown, Control+a, Meta+Shift+P; no free strings.
_KEY_RE = re.compile(
    r"((Control|Shift|Alt|Meta|ControlOrMeta)\+){0,3}"
    r"([A-Za-z0-9]|F[1-9]|F1[0-2]|Enter|Tab|Escape|Backspace|Delete|Space|Home|End|"
    r"PageUp|PageDown|Insert|Arrow(?:Up|Down|Left|Right)|[\-=,.\/;'\[\]`])"
)


def valid_key(key: object) -> bool:
    """True only for named keys and modifier combinations the keyboard API accepts."""
    return isinstance(key, str) and _KEY_RE.fullmatch(key) is not None


# One message for every rejected screenshot save: never reveals a real path or whether a file exists.
_SCREENSHOT_DENIED = (
    "Screenshot not saved. Only .png/.jpg files inside the screenshot folders "
    "(BRAVE_MCP_SCREENSHOT_DIRS) can be written."
)


class ScreenshotError(ValueError):
    """Raised for any rejected screenshot save; the message never reveals a path."""


_MAX_CLASH_ATTEMPTS = 1000


def screenshot_roots(dirs: list[str]) -> list[Path]:
    """The screenshot folders: absolute entries only, each realpath-resolved once.

    Empty and relative entries are dropped; with no absolute entry the default folder
    (``~/.local/share/roamr-mcp/screenshots``) is created 0700 and used.
    """
    kept = [Path(d).resolve() for d in dirs if d and Path(d).is_absolute()]
    if kept:
        return kept
    root = Path.home() / ".local" / "share" / "roamr-mcp" / "screenshots"
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return [root.resolve()]


def screenshot_target(path: str, roots: list[Path]) -> tuple[Path, list[str], str, str]:
    """Resolve a screenshot path against the folders; only .png/.jpg inside one root.

    Returns (root, parts, filename, fmt): the root folder, the relative directory
    components and the final name. Purely lexical — nothing is created and no
    component is followed; the directory walk happens at write time.
    """
    ext = Path(path).suffix.lower()
    if ext == ".png":
        fmt = "png"
    elif ext in (".jpg", ".jpeg"):
        fmt = "jpeg"
    else:
        raise ScreenshotError(_SCREENSHOT_DENIED)
    if Path(path).is_absolute():
        wanted = Path(os.path.normpath(str(Path(path))))
        root = next((root for root in roots if _is_inside(root, wanted)), None)
        if root is None:
            raise ScreenshotError(_SCREENSHOT_DENIED)
    else:
        root = roots[0]
        wanted = Path(os.path.normpath(str(root / Path(path))))
        if not _is_inside(root, wanted):
            raise ScreenshotError(_SCREENSHOT_DENIED)
    rel = wanted.relative_to(root)
    return root, list(rel.parts[:-1]), rel.name, fmt


def _open_dir(name: str, dir_fd: int) -> int:
    """Open ``name`` as a directory under ``dir_fd``; a symlink or non-directory is denied."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        raise ScreenshotError(_SCREENSHOT_DENIED) from None


def write_screenshot(root: Path, parts: list[str], filename: str, data: bytes, *, overwrite: bool) -> Path:
    """Write screenshot bytes under ``root`` without ever following a symlink.

    Each relative directory component is opened by its own directory fd, so a
    symlinked or non-directory intermediate is rejected at write time rather than
    checked (and raced) earlier. ``overwrite=True`` truncates an existing regular
    file in place; otherwise a numbered name is chosen. The final absolute path is
    returned; every rejection raises ``ScreenshotError`` with a path-free message.
    """
    fds: list[int] = []
    try:
        try:
            dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise ScreenshotError(_SCREENSHOT_DENIED) from None
        fds.append(dir_fd)
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=dir_fd)
            except FileExistsError:
                pass
            except OSError:
                raise ScreenshotError(_SCREENSHOT_DENIED) from None
            dir_fd = _open_dir(part, dir_fd)
            fds.append(dir_fd)
        final_name = _write_file(dir_fd, filename, data, overwrite=overwrite)
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return root.joinpath(*parts, final_name)


def _write_file(dir_fd: int, filename: str, data: bytes, *, overwrite: bool) -> str:
    """Open the final file relative to ``dir_fd``, write every byte, return the name written."""
    if overwrite:
        try:
            fd = os.open(filename, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
        except FileNotFoundError:
            pass  # missing file: fall through to the numbered create loop below
        except OSError:
            raise ScreenshotError(_SCREENSHOT_DENIED) from None
        else:
            try:
                info = os.fstat(fd)
            except OSError:
                os.close(fd)
                raise ScreenshotError(_SCREENSHOT_DENIED) from None
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                raise ScreenshotError(_SCREENSHOT_DENIED)
            os.ftruncate(fd, 0)
            with os.fdopen(fd, "wb", closefd=True) as handle:
                handle.write(data)
            return filename
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    for number in range(_MAX_CLASH_ATTEMPTS + 1):
        candidate = filename if number == 0 else f"{stem}-{number}{suffix}"
        try:
            fd = os.open(
                candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd
            )
        except FileExistsError:
            continue
        except OSError:
            raise ScreenshotError(_SCREENSHOT_DENIED) from None
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(data)
        return candidate
    raise ScreenshotError(_SCREENSHOT_DENIED)
