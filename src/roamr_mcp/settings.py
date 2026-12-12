"""User settings that the CLI changes at runtime; re-read on every access.

Agents deliberately have no tool for this. There is no control page, agent mode
or profile: settings have six keys, ``blocked``, ``debug`` and ``allow`` (the
fail-closed allowlist of exact ``ip:port`` entries for private destinations),
plus ``protection``, ``audit`` and ``datamark``.
Unknown keys are an error (fail closed) instead of being ignored.
"""

import fcntl
import ipaddress
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlparse
from uuid import uuid4

_KNOWN_KEYS = ("blocked", "debug", "allow", "protection", "audit", "datamark")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class SettingsError(ValueError):
    """Raised for any invalid settings file or invalid change; message starts with the path."""


@dataclass
class Settings:
    blocked: list[str] = field(default_factory=list)
    debug: bool = False
    allow: list[str] = field(default_factory=list)
    protection: Literal["strict", "standard"] = "strict"
    audit: bool = False
    datamark: bool = False


def settings_path() -> Path:
    env = os.getenv("BRAVE_MCP_SETTINGS")
    if env:
        return Path(env)
    return Path.home() / ".config" / "roamr-mcp" / "settings.json"


def load_settings(path: Path | None = None) -> Settings:
    target = settings_path() if path is None else path
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings()
    except OSError as error:
        raise SettingsError(f"Settings file {target} is not readable: {error}") from error
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise SettingsError(f"Settings file {target} is not valid JSON: {error}") from error
    # Broken entries abort instead of silently falling back to "everything allowed".
    if not isinstance(data, dict):
        raise SettingsError(f"Settings file {target} must contain a JSON object.")
    unknown = [key for key in data if key not in _KNOWN_KEYS]
    if unknown:
        quoted = ", ".join(f'"{key}"' for key in unknown)
        raise SettingsError(f"Settings file {target}: unknown setting(s): {quoted}.")
    return Settings(
        blocked=_normalize_blocked(data.get("blocked", []), target),
        debug=_validate_debug(data.get("debug", False), target),
        allow=_normalize_allow(data.get("allow", []), target),
        protection=_validate_protection(data.get("protection", "strict"), target),
        audit=_validate_bool(data.get("audit", False), target, "audit"),
        datamark=_validate_bool(data.get("datamark", False), target, "datamark"),
    )


def update_settings(change: Callable[[Settings], None], path: Path | None = None) -> Settings:
    """Load, apply ``change`` in place, re-validate and write atomically.

    Safe across processes (CLI and daemon): an exclusive flock on a sibling lock
    file serialises read-modify-write, then a unique temp file (0600, O_EXCL) is
    moved over the target with os.replace.
    """
    target = settings_path() if path is None else path
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_file = target.with_name(f"{target.name}.lock")
    with lock_file.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        settings = load_settings(target)
        change(settings)
        saved = Settings(
            blocked=_normalize_blocked(settings.blocked, target),
            debug=_validate_debug(settings.debug, target),
            allow=_normalize_allow(settings.allow, target),
            protection=_validate_protection(settings.protection, target),
            audit=_validate_bool(settings.audit, target, "audit"),
            datamark=_validate_bool(settings.datamark, target, "datamark"),
        )
        _write_atomic(saved, target)
    return saved


def normalize_site(value: str) -> str:
    """Accept an address or domain; return the domain, lower-case and without www."""
    site = value.strip().lower()
    if "://" in site:
        try:
            site = urlparse(site).hostname or ""
        except ValueError:
            site = ""
    site = re.split(r"[/?#:]", site)[0].removeprefix("www.").rstrip(".")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", site):
        raise ValueError(f'"{value}" is not a domain like example.com.')
    return site


def _host_of(url: str) -> str | None:
    """Hostname without trailing dots ("bank.de." = "bank.de"); blob:/filesystem: count as their origin."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme in ("blob", "filesystem"):
        inner = url[len(scheme) + 1 :]
        return _host_of(inner) if inner else None
    host = parsed.hostname
    if not host:
        return None
    return host.rstrip(".") or None


def is_blocked(url: str, blocked: list[str]) -> bool:
    """A domain blocks all its subdomains too: google.com blocks mail.google.com."""
    host = _host_of(url)
    if not host:
        return False
    return any(host == site or host.endswith(f".{site}") for site in blocked)


def is_local_port(url: str, port: int) -> bool:
    """Local address on the given port (e.g. the debugging interface)."""
    try:
        if urlparse(url).port != port:
            return False
    except ValueError:
        return False
    return _host_of(url) in _LOCAL_HOSTS


def agent_visible(url: str, blocked: list[str], devtools_port: int | None) -> bool:
    """Only http(s) pages that are neither blocked nor the debugging interface are visible to agents.

    Everything else (about:, blob:, data:, brave://, extensions) stays hidden
    because the blocklist cannot capture it.
    """
    try:
        scheme = urlparse(url).scheme.lower()
    except ValueError:
        return False
    if scheme not in ("http", "https"):
        return False
    if is_blocked(url, blocked):
        return False
    return not (devtools_port is not None and is_local_port(url, devtools_port))


def is_forbidden(url: str, blocked: list[str], devtools_port: int | None) -> bool:
    """Blocked in the narrower sense: blocked domain or debugging interface."""
    if is_blocked(url, blocked):
        return True
    return devtools_port is not None and is_local_port(url, devtools_port)


def allow_entries(settings: Settings) -> set[tuple[str, int]]:
    """The parsed allowlist as ``(canonical ip string, port)`` tuples.

    The proxy/daemon re-reads this; entries come from a validated settings file,
    so the canonical IP is ``str(ipaddress.ip_address(...))`` (IPv6 without brackets).
    """
    entries: set[tuple[str, int]] = set()
    for entry in settings.allow:
        addr, port = parse_endpoint(entry)
        entries.add((str(addr), port))
    return entries


def _normalize_blocked(entries: object, path: Path) -> list[str]:
    if not isinstance(entries, list):
        raise SettingsError(f'Settings file {path}: "blocked" must be a list of domains.')
    sites: list[str] = []
    for entry in entries:
        if not isinstance(entry, str):
            raise SettingsError(f'Settings file {path}: "blocked" must contain only domain strings.')
        try:
            site = normalize_site(entry)
        except ValueError as error:
            raise SettingsError(f"Settings file {path}: {error}") from error
        if site not in sites:
            sites.append(site)
    return sites


def _validate_debug(value: object, path: Path) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f'Settings file {path}: "debug" must be true or false.')
    return value


def _validate_protection(value: object, path: Path) -> Literal["strict", "standard"]:
    if not isinstance(value, str) or value not in ("strict", "standard"):
        raise SettingsError(f'Settings file {path}: "protection" must be "strict" or "standard".')
    return cast(Literal["strict", "standard"], value)


def _validate_bool(value: object, path: Path, name: str) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f'Settings file {path}: "{name}" must be true or false.')
    return value


def _normalize_allow(entries: object, path: Path) -> list[str]:
    """Fail-closed validation of the allowlist; returns canonical ``ip:port`` strings, deduplicated."""
    if not isinstance(entries, list):
        raise SettingsError(f'Settings file {path}: "allow" must be a list of ip:port entries.')
    result: list[str] = []
    for entry in entries:
        if not isinstance(entry, str):
            raise SettingsError(f'Settings file {path}: "allow" must contain only ip:port strings.')
        try:
            addr, port = parse_endpoint(entry)
        except ValueError as error:
            raise SettingsError(f"Settings file {path}: {error}") from error
        canonical = endpoint_text(addr, port)
        if canonical not in result:
            result.append(canonical)
    return result


def parse_endpoint(entry: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    """Parse an exact ``ip:port`` (IPv6 as ``[addr]:port``); ValueError on anything else.

    No hostnames, ranges, zone ids or schemes; the port must be 1..65535.
    """
    invalid = f'"{entry}" is not an exact ip:port (IPv6 as [addr]:port; no hostnames, ranges or zone ids).'
    if entry.startswith("["):
        end = entry.find("]")
        if end < 0 or not entry[end + 1 :].startswith(":"):
            raise ValueError(invalid)
        addr_text, port_text = entry[1:end], entry[end + 2 :]
    else:
        addr_text, sep, port_text = entry.partition(":")
        if not sep or ":" in addr_text or ":" in port_text:
            raise ValueError(invalid)
    if not addr_text or "%" in addr_text:
        raise ValueError(invalid)
    if not (port_text.isascii() and port_text.isdigit()):
        raise ValueError(f'"{entry}" does not have a numeric port.')
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f'"{entry}" has a port outside 1-65535.')
    try:
        addr = ipaddress.ip_address(addr_text)
    except ValueError as error:
        raise ValueError(invalid) from error
    return addr, port


def endpoint_text(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int) -> str:
    """Canonical stored form: ``ip:port`` for IPv4, ``[addr]:port`` for IPv6."""
    if isinstance(addr, ipaddress.IPv6Address):
        return f"[{addr}]:{port}"
    return f"{addr}:{port}"


def _write_atomic(settings: Settings, target: Path) -> None:
    temp = target.with_name(f"{target.name}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(
                json.dumps(
                    {
                        "blocked": settings.blocked,
                        "debug": settings.debug,
                        "allow": settings.allow,
                        "protection": settings.protection,
                        "audit": settings.audit,
                        "datamark": settings.datamark,
                    },
                    indent=2,
                )
            )
            handle.write("\n")
        temp.replace(target)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
