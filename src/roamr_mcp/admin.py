"""Admin commands of the CLI: manage the blocklist, the private-destination allowlist, the debug tools, the
protection mode, the audit log and datamark.

There is no "mode" command, no agent profile and no front-tab lookup, so
``block add`` requires a domain argument. Errors go to stderr and yield exit
code 1; normal output goes to stdout with exit code 0.

``allow``/``disallow`` manage the fail-closed allowlist of exact ``ip:port``
entries for private destinations (enforcement lives elsewhere). Hostnames are
resolved once, at command time; ``localhost`` always maps to both
``127.0.0.1:<port>`` and ``[::1]:<port>``, IP literals are stored as given.
"""

import ipaddress
import socket
import sys
from typing import Literal

from roamr_mcp.settings import Settings, endpoint_text, load_settings, normalize_site, parse_endpoint, update_settings

_BLOCK_USAGE = "Usage: block [add <domain> | remove <domain>]"
_ALLOW_USAGE = "Usage: allow [<host:port> | --list]\nUsage: disallow <host:port>"
_DEBUG_USAGE = "Usage: debug [on | off]"
_PROTECTION_USAGE = "Usage: protection [strict | standard]\n"
_AUDIT_USAGE = "Usage: audit [on | off]\n"
_DATAMARK_USAGE = "Usage: datamark [on | off]\n"
_MAIN_USAGE = (
    "Usage: roamr-mcp [block [add <domain> | remove <domain>] | debug [on | off] "
    "| allow [<host:port> | --list] | disallow <host:port> | protection [strict | standard] "
    "| audit [on | off] | datamark [on | off]]"
)


def _debug_message(debug: bool) -> str:
    if not debug:
        return "Debug tools off."
    return (
        "Debug tools ON: agents can read console and network logs and run JavaScript in agent tabs. "
        "Switch off with: roamr-mcp debug off"
    )


def _block(argv: list[str]) -> int:
    if not argv:
        blocked = load_settings().blocked
        print("\n".join(blocked) if blocked else "Nothing blocked.")
        return 0
    command, *rest = argv
    if command == "add" and len(rest) == 1:
        site = normalize_site(rest[0])

        def add(settings: Settings) -> None:
            if site not in settings.blocked:
                settings.blocked.append(site)
            settings.blocked.sort()

        update_settings(add)
        print(f"Blocked for agents: {site}")
        return 0
    if command == "remove" and len(rest) == 1:
        site = normalize_site(rest[0])

        def remove(settings: Settings) -> None:
            settings.blocked = [item for item in settings.blocked if item != site]

        update_settings(remove)
        print(f"No longer blocked: {site}")
        return 0
    print(_BLOCK_USAGE, file=sys.stderr)
    return 1


def _parse_host_port(value: str) -> tuple[str, int]:
    """Split ``host:port`` or ``[addr]:port`` into host and port; ValueError on bad syntax.

    Bracketed hosts must be IP literals; zone ids, schemes and bare IPv6 are rejected.
    """
    invalid = f'"{value}" is not host:port (IPv6 as [addr]:port).'
    if value.startswith("["):
        end = value.find("]")
        if end < 0 or not value[end + 1 :].startswith(":"):
            raise ValueError(invalid)
        host, port_text = value[1:end], value[end + 2 :]
        try:
            ipaddress.ip_address(host)
        except ValueError as error:
            raise ValueError(invalid) from error
    else:
        host, sep, port_text = value.partition(":")
        if not sep or ":" in host or ":" in port_text:
            raise ValueError(invalid)
    if not host or "%" in host:
        raise ValueError(invalid)
    if not (port_text.isascii() and port_text.isdigit()):
        raise ValueError(f'"{value}" does not have a numeric port.')
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f'"{value}" has a port outside 1-65535.')
    return host, port


def _resolve_entries(value: str) -> list[str]:
    """Turn a ``host:port`` argument into canonical allowlist entries, resolving hostnames now."""
    host, port = _parse_host_port(value)
    if host == "localhost":
        # Deterministic order; do not rely on getaddrinfo.
        return [f"127.0.0.1:{port}", f"[::1]:{port}"]
    try:
        addr, port = parse_endpoint(value)
    except ValueError:
        pass
    else:
        return [endpoint_text(addr, port)]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise ValueError(f"Cannot resolve {host}: {error.strerror or error}") from error
    entries: list[str] = []
    for info in infos:
        try:
            addr = ipaddress.ip_address(str(info[4][0]))
        except ValueError:
            continue  # fail closed on anything unparseable
        entry = endpoint_text(addr, port)
        if entry not in entries:
            entries.append(entry)
    if not entries:
        raise ValueError(f"Cannot resolve {host}: no addresses found.")
    return entries


def _allow(argv: list[str]) -> int:
    command, *rest = argv
    if command == "disallow":
        if len(rest) != 1:
            print(_ALLOW_USAGE, file=sys.stderr)
            return 1
        return _remove_allow(rest[0])
    # allow: no argument or --list lists; exactly one argument adds.
    if not rest or (len(rest) == 1 and rest[0] == "--list"):
        allowed = load_settings().allow
        print("\n".join(allowed) if allowed else "Nothing allowed.")
        return 0
    if len(rest) != 1:
        print(_ALLOW_USAGE, file=sys.stderr)
        return 1
    entries = _resolve_entries(rest[0])

    def add(settings: Settings) -> None:
        for entry in entries:
            if entry not in settings.allow:
                settings.allow.append(entry)

    update_settings(add)
    print("\n".join(entries))
    return 0


def _remove_allow(value: str) -> int:
    targets = set(_resolve_entries(value))
    removed: list[str] = []

    def remove(settings: Settings) -> None:
        removed.extend(entry for entry in settings.allow if entry in targets)
        settings.allow = [entry for entry in settings.allow if entry not in targets]

    update_settings(remove)
    if removed:
        print("\n".join(f"No longer allowed: {entry}" for entry in removed))
    else:
        print(f"Not in allowlist: {value}")
    return 0


def _debug(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0] not in ("on", "off")):
        print(_DEBUG_USAGE, file=sys.stderr)
        return 1
    if argv:

        def toggle(settings: Settings) -> None:
            settings.debug = argv[0] == "on"

        debug = update_settings(toggle).debug
    else:
        debug = load_settings().debug
    print(_debug_message(debug))
    return 0


def _protection(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0] not in ("strict", "standard")):
        print(_PROTECTION_USAGE, file=sys.stderr, end="")
        return 1
    if argv:
        mode: Literal["strict", "standard"] = "strict" if argv[0] == "strict" else "standard"

        def set_mode(settings: Settings) -> None:
            settings.protection = mode

        protection = update_settings(set_mode).protection
    else:
        protection = load_settings().protection
    print(f"Protection: {protection}.")
    return 0


def _audit(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0] not in ("on", "off")):
        print(_AUDIT_USAGE, file=sys.stderr, end="")
        return 1
    if argv:

        def toggle(settings: Settings) -> None:
            settings.audit = argv[0] == "on"

        audit = update_settings(toggle).audit
    else:
        audit = load_settings().audit
    print("Audit log on." if audit else "Audit log off.")
    return 0


def _datamark(argv: list[str]) -> int:
    if len(argv) > 1 or (argv and argv[0] not in ("on", "off")):
        print(_DATAMARK_USAGE, file=sys.stderr, end="")
        return 1
    if argv:

        def toggle(settings: Settings) -> None:
            settings.datamark = argv[0] == "on"

        datamark = update_settings(toggle).datamark
    else:
        datamark = load_settings().datamark
    print("Datamark on." if datamark else "Datamark off.")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(_MAIN_USAGE, file=sys.stderr)
        return 1
    command, *rest = argv
    try:
        if command == "block":
            return _block(rest)
        if command == "debug":
            return _debug(rest)
        if command in ("allow", "disallow"):
            return _allow([command, *rest])
        if command == "protection":
            return _protection(rest)
        if command == "audit":
            return _audit(rest)
        if command == "datamark":
            return _datamark(rest)
    except ValueError as error:
        # SettingsError is a ValueError; both carry a user-facing message.
        print(str(error), file=sys.stderr)
        return 1
    print(_MAIN_USAGE, file=sys.stderr)
    return 1
