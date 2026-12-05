"""Admin commands of the CLI: manage the blocklist and toggle the debug tools.

Ports the ``block`` and ``debug`` branches of brave-mcp/src/server.mjs (lines 22-48).
The Python port has no "mode" command, no agent profile and no front-tab lookup, so
``block add`` without a domain is a usage error. Errors go to stderr and yield exit
code 1; normal output goes to stdout with exit code 0.
"""

import sys

from py_brave_mcp.settings import Settings, load_settings, normalize_site, update_settings

_BLOCK_USAGE = "Usage: block [add <domain> | remove <domain>]"
_DEBUG_USAGE = "Usage: debug [on | off]"
_MAIN_USAGE = "Usage: py-brave-mcp [block [add <domain> | remove <domain>] | debug [on | off]]"


def _debug_message(debug: bool) -> str:
    if not debug:
        return "Debug tools off."
    return (
        "Debug tools ON: agents can read console and network logs and run JavaScript in agent tabs. "
        "Switch off with: py-brave-mcp debug off"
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
    except ValueError as error:
        # SettingsError is a ValueError; both carry a user-facing message.
        print(str(error), file=sys.stderr)
        return 1
    print(_MAIN_USAGE, file=sys.stderr)
    return 1
