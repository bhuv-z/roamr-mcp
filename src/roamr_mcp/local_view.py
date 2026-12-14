"""Path rules, file <-> virtual-URL mapping and the secure file walk for local page viewing.

Local web pages are served through a Playwright virtual origin. Every refusal raises ViewError
with one path-free message, so a refusal never reveals whether a file exists. Files are opened
with a dir-fd walk using O_NOFOLLOW, so symlinks are never followed.
"""

import os
import stat
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

VIRTUAL_HOST = "local.roamr-mcp.invalid"
VIRTUAL_ORIGIN = "https://local.roamr-mcp.invalid"
TEMP_ROOT: Path = Path(tempfile.gettempdir()).resolve()
MAX_BODY_BYTES = 20 * 1024 * 1024
WEB_EXTENSIONS = (
    ".html",
    ".htm",
    ".css",
    ".js",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".woff",
    ".woff2",
    ".pdf",
)

VIEW_DENIED = "File not available for viewing."

_CONTENT_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".pdf": "application/pdf",
}

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK  # NONBLOCK: a fifo must not hang open()


class ViewError(ValueError):
    """Raised for every refused view; the message never contains a path."""


def is_web_page_file(name: str) -> bool:
    return name.lower().endswith(WEB_EXTENSIONS)


def content_type_for(name: str) -> str:
    return _CONTENT_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def view_roots(cwd: str | None, view_dirs: list[str]) -> list[Path]:
    roots: list[Path] = [TEMP_ROOT]
    if cwd and os.path.isabs(cwd):  # noqa: PTH117
        resolved = Path(cwd).resolve()
        if resolved != Path("/") and resolved != Path.home().resolve():
            roots.append(resolved)
    roots.extend(Path(d).resolve() for d in view_dirs if d and os.path.isabs(d))  # noqa: PTH117
    seen: set[Path] = set()
    unique: list[Path] = []
    for root in roots:
        if root not in seen:
            seen.add(root)
            unique.append(root)
    return unique


def file_url_to_path(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() != "file" or parts.netloc or not parts.path:
            return None
        path = unquote(parts.path)
    except ValueError:
        return None
    return path if os.path.isabs(path) else None  # noqa: PTH117


def file_url(abs_path: str) -> str:
    return "file://" + quote(abs_path, safe="/")


def virtual_url(abs_path: str) -> str:
    return VIRTUAL_ORIGIN + quote(abs_path, safe="/")


def virtual_path(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or parts.hostname != VIRTUAL_HOST or not parts.path.startswith("/"):
            return None
        return unquote(parts.path)
    except ValueError:
        return None


def is_virtual_origin(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() == "https" and parts.hostname == VIRTUAL_HOST
    except ValueError:
        return False


def _is_inside(base: Path, target: Path) -> bool:
    """True when target is strictly below base (lexical)."""
    if target == base:
        return False
    try:
        target.relative_to(base)
    except ValueError:
        return False
    return True


def resolve_and_open(abs_path: str, roots: list[Path]) -> tuple[int, str]:
    """Open a viewable file read-only without following symlinks; the caller owns the returned fd."""
    if not os.path.isabs(abs_path):  # noqa: PTH117
        raise ViewError(VIEW_DENIED)
    wanted = Path(os.path.normpath(abs_path))
    root = next((r for r in roots if _is_inside(r, wanted)), None)
    if root is None:
        raise ViewError(VIEW_DENIED)
    if not _is_inside(root, Path(os.path.realpath(wanted))):
        raise ViewError(VIEW_DENIED)
    parts = wanted.relative_to(root).parts
    if not parts or any(p.startswith(".") for p in parts) or not is_web_page_file(parts[-1]):
        raise ViewError(VIEW_DENIED)

    current = -1
    try:
        try:
            current = os.open(root, _DIR_FLAGS)
            for part in parts[:-1]:
                child = os.open(part, _DIR_FLAGS, dir_fd=current)
                os.close(current)
                current = child
            fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=current)
        except OSError:
            raise ViewError(VIEW_DENIED) from None
    finally:
        if current >= 0:
            os.close(current)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > MAX_BODY_BYTES
            or (root == TEMP_ROOT and info.st_uid != os.getuid())
        ):
            raise ViewError(VIEW_DENIED)
    except BaseException:
        os.close(fd)
        raise
    return fd, content_type_for(parts[-1])
