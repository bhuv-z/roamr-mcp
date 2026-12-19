"""`roamr-mcp install`: register Roamr with MCP clients. Stdlib only; imports no roamr_mcp runtime module.

Safety model: client CLIs (claude, codex, gemini) are queried before any change and only ever receive an
upsert `add` or an explicit `remove`; JSON config files (cursor, vscode, opencode, claude-desktop) are
merged only when they are strict JSON, with an exclusive backup, a private temp file and an atomic replace.
Anything else (JSONC, drvfs, WSL Windows-side clients) prints a snippet and writes nothing. Nothing from
existing configs or subprocess output is ever printed: configs can hold secrets.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import importlib.metadata
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess  # fixed argv, shell=False, resolved binaries, bounded timeouts  # nosec B404
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLIENTS = ("claude-code", "codex", "gemini", "cursor", "vscode", "opencode", "claude-desktop")
MODES = ("both", "headless", "visible")
RUNNERS = ("installed", "uvx")
NAME_VISIBLE = "roamr-visible"
NAME_HEADLESS = "roamr-headless"
PACKAGE = "roamr-mcp"
TOOL_INSTALL_TIMEOUT = 120
CLIENT_TIMEOUT = 30
MAX_CONFIG_BYTES = 8 * 1024 * 1024
_STRAY = frozenset(
    {
        "--headless",
        "--bridge",
        "--stop",
        "done",
        "block",
        "debug",
        "allow",
        "disallow",
        "protection",
        "audit",
        "datamark",
    }
)
_CLI_CLIENTS = frozenset({"claude-code", "codex", "gemini"})
_CLI_BINARY = {"claude-code": "claude", "codex": "codex", "gemini": "gemini"}
_JSON_KEYS: dict[str, tuple[str, ...]] = {
    "cursor": ("mcpServers",),
    "vscode": ("mcpServers",),
    "claude-desktop": ("mcpServers",),
    "gemini": ("mcpServers",),
    "opencode": ("mcp", "servers"),
}
_DRVFS_TYPES = frozenset({"9p", "drvfs", "v9fs"})
_MISSING = object()


class InstallError(Exception):
    """A failure whose message is already safe to print."""


@dataclass(frozen=True)
class Entry:
    name: str
    command: str
    args: tuple[str, ...]

    @property
    def argv(self) -> list[str]:
        return [self.command, *self.args]


@dataclass
class ClientPlan:
    client: str
    actions: dict[str, str] = field(default_factory=dict)  # name -> add|change|same|remove|absent
    applier: Callable[[], None] | None = None
    snippet: str | None = None
    printed: bool = False
    error: str | None = None
    note: str = ""


@dataclass
class Runner:
    command: str
    base_args: tuple[str, ...]
    install_argv: list[str] | None = None
    note: str = ""
    tool_dir: Path | None = field(default=None, compare=False)


# --------------------------------------------------------------------------- helpers


def _say(text: str) -> None:
    print(text)


def _err(text: str) -> None:
    print(f"roamr-mcp install: {text}", file=sys.stderr)


def _own_version() -> str:
    try:
        return importlib.metadata.version(PACKAGE)
    except importlib.metadata.PackageNotFoundError as error:
        raise InstallError("cannot determine the installed roamr-mcp version") from error


def _run(argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run a fixed argv without a shell. Output is for parsing only and is never printed."""
    try:
        return subprocess.run(  # noqa: S603 - fixed argv, resolved binary, shell=False  # nosec B603
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as error:
        raise InstallError(f"{Path(argv[0]).name} timed out after {timeout}s") from error
    except OSError as error:
        raise InstallError(f"{Path(argv[0]).name} could not be started") from error


def _run_ok(argv: list[str], timeout: int) -> str:
    done = _run(argv, timeout)
    if done.returncode != 0:
        raise InstallError(f"{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ''} failed (exit {done.returncode})")
    return done.stdout


def _which(binary: str) -> str | None:
    found = shutil.which(binary)
    return str(Path(found).absolute()) if found else None


def _is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        text = Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False
    return "microsoft" in text or "wsl" in text


def _wsl_distro() -> str:
    return os.environ.get("WSL_DISTRO_NAME") or "<distro>"


def _mountinfo_text() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8")


def _unescape_mount(field_: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field_)


def _mount_fstype(resolved: str) -> str | None:
    """fstype of the mount covering `resolved` (longest mount point wins, later entry on a tie)."""
    best_len = -1
    best: str | None = None
    for line in _mountinfo_text().splitlines():
        if not line.strip():
            continue
        left, sep, right = line.partition(" - ")
        head, tail = left.split(), right.split()
        if not sep or len(head) < 6 or not tail:
            raise ValueError("malformed mountinfo line")
        point = _unescape_mount(head[4])
        covers = point == "/" or resolved == point or resolved.startswith(point.rstrip("/") + "/")
        if covers and len(point) >= best_len:
            best_len, best = len(point), tail[0]
    return best


def _on_windows_fs(path: Path) -> bool:
    """True when `path` is, or might be, on a Windows-backed mount (drvfs/9p). Fails closed on any doubt."""
    absolute = path.absolute()
    try:
        resolved = Path(os.path.realpath(absolute))
    except (OSError, RuntimeError, ValueError):
        return True
    if any(p.parts[:2] == ("/", "mnt") for p in (absolute, resolved)):
        return True
    try:
        fstype = _mount_fstype(str(resolved))
    except FileNotFoundError:
        return _is_wsl()  # no /proc mount table: only suspicious on WSL
    except (OSError, ValueError):
        return True
    return fstype is None or fstype.lower() in _DRVFS_TYPES


def _names_for(mode: str) -> list[str]:
    return {"both": [NAME_VISIBLE, NAME_HEADLESS], "headless": [NAME_HEADLESS], "visible": [NAME_VISIBLE]}[mode]


def _build_entries(names: list[str], command: str, base_args: tuple[str, ...]) -> dict[str, Entry]:
    out: dict[str, Entry] = {}
    for name in names:
        args = (*base_args, "--headless") if name == NAME_HEADLESS else base_args
        out[name] = Entry(name, command, args)
    return out


def _to_wsl(entries: dict[str, Entry]) -> dict[str, Entry]:
    """Windows-side launch entries: wsl.exe runs the Linux executable."""
    return {
        name: Entry(name, "wsl.exe", ("-d", _wsl_distro(), "--exec", e.command, *e.args)) for name, e in entries.items()
    }


def _entry_json(client: str, entry: Entry) -> dict[str, Any]:
    args = list(entry.args)
    if client == "opencode":
        return {"type": "local", "command": entry.argv, "environment": {}}
    if client in ("cursor", "vscode"):
        return {"type": "stdio", "command": entry.command, "args": args, "env": {}}
    if client == "claude-code":
        return {"type": "stdio", "command": entry.command, "args": args}
    if client == "gemini":
        return {"command": entry.command, "args": args}
    return {"command": entry.command, "args": args, "env": {}}


def _nest(keys: tuple[str, ...], payload: dict[str, Any]) -> dict[str, Any]:
    for key in reversed(keys):
        payload = {key: payload}
    return payload


def _render_snippet(client: str, entries: dict[str, Entry]) -> str:
    if client == "claude-code":
        return "\n".join(
            f"claude mcp add-json -s user {name} {shlex.quote(json.dumps(_entry_json(client, e)))}"
            for name, e in entries.items()
        )
    if client == "codex":
        blocks = [
            f"[mcp_servers.{name}]\ncommand = {json.dumps(e.command)}\nargs = {json.dumps(list(e.args))}"
            for name, e in entries.items()
        ]
        return "\n\n".join(blocks)
    body = {name: _entry_json(client, e) for name, e in entries.items()}
    return json.dumps(_nest(_JSON_KEYS[client], body), indent=2)


def _describe(entry: Entry) -> str:
    return " ".join([entry.command, *entry.args])


def _config_candidates(client: str) -> list[Path]:
    home = Path.home()
    if client == "cursor":
        return [home / ".cursor" / "mcp.json"]
    if client == "vscode":
        base = os.environ.get("COPILOT_HOME")
        return [(Path(base) if base else home / ".copilot") / "mcp-config.json"]
    if client == "opencode":
        folder = home / ".config" / "opencode"
        return [folder / "opencode.json", folder / "opencode.jsonc"]
    if client == "claude-desktop":
        return [home / ".config" / "Claude" / "claude_desktop_config.json"]
    return []


# --------------------------------------------------------------------------- strict JSON files


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise ValueError("nonfinite number")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("nonfinite number")
    return value


def _parse_strict(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8")
    data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant, parse_float=_parse_float)
    if not isinstance(data, dict):
        raise ValueError("top level is not an object")
    return data


@dataclass
class FileState:
    path: Path
    exists: bool = False
    raw: bytes = b""
    ino: int = 0
    mtime_ns: int = 0
    size: int = 0
    mode: int = 0o600
    uid: int = -1
    gid: int = -1
    dir_dev: int = 0
    dir_ino: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    problem: str | None = None


def _symlinked_ancestor(path: Path) -> bool:
    """True when any ancestor directory of `path` is a symlink (or cannot be inspected)."""
    for ancestor in path.absolute().parents:
        try:
            if stat.S_ISLNK(os.lstat(ancestor).st_mode):
                return True
        except FileNotFoundError:
            continue  # the directory open reports a missing config directory
        except OSError:
            return True
    return False


def _read_state(path: Path) -> FileState:
    state = FileState(path)
    if ".." in path.parts:
        state.problem = "unsafe path (parent traversal)"
        return state
    if _symlinked_ancestor(path):
        state.problem = "config path has a symlinked parent directory"
        return state
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        state.problem = "config directory not found"
        return state
    try:
        dst = os.fstat(dfd)
        state.dir_dev, state.dir_ino = dst.st_dev, dst.st_ino
        try:
            lst = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return state
        except OSError:
            state.problem = "config file is not readable"
            return state
        if stat.S_ISLNK(lst.st_mode):
            state.problem = "config file is a symlink"
            return state
        if not stat.S_ISREG(lst.st_mode):
            state.problem = "config file is not a regular file"
            return state
        if lst.st_size > MAX_CONFIG_BYTES:
            state.problem = "config file is too large"
            return state
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError:
            state.problem = "config file is not readable"
            return state
        try:
            fst = os.fstat(fd)
            if fst.st_ino != lst.st_ino or not stat.S_ISREG(fst.st_mode):
                state.problem = "config file changed while reading"
                return state
            with os.fdopen(fd, "rb", closefd=False) as handle:
                state.raw = handle.read(MAX_CONFIG_BYTES + 1)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
    state.exists = True
    state.ino, state.mtime_ns, state.size = lst.st_ino, lst.st_mtime_ns, lst.st_size
    state.mode = stat.S_IMODE(lst.st_mode)
    state.uid, state.gid = lst.st_uid, lst.st_gid
    try:
        state.data = _parse_strict(state.raw)
    except (ValueError, RecursionError):
        state.problem = "config file is not strict JSON (comments, trailing commas, duplicate keys or unusual values)"
    return state


def _container(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any] | None:
    """Read-only walk; {} when absent, None when the structure is incompatible."""
    cur: Any = data
    for key in keys:
        cur = cur.get(key, _MISSING)
        if cur is _MISSING:
            return {}
        if not isinstance(cur, dict):
            return None
    return cur  # type: ignore[no-any-return]


def _recheck(dfd: int, state: FileState) -> None:
    try:
        cur = os.stat(state.path.name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        if state.exists:
            raise InstallError("config file disappeared before write; nothing written") from None
        return
    if not state.exists:
        raise InstallError("config file was created concurrently; nothing written")
    if (
        stat.S_ISLNK(cur.st_mode)
        or not stat.S_ISREG(cur.st_mode)
        or cur.st_ino != state.ino
        or cur.st_mtime_ns != state.mtime_ns
        or cur.st_size != state.size
        or stat.S_IMODE(cur.st_mode) != state.mode
        or cur.st_uid != state.uid
        or cur.st_gid != state.gid
    ):
        raise InstallError("config file changed since it was read; nothing written")


def _create_exclusive(dfd: int, prefix: str) -> tuple[str, int]:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    for attempt in range(100):
        suffix = f"-{attempt}" if attempt else ""
        name = f"{prefix}-{stamp}-{os.getpid()}-{time.time_ns()}{suffix}"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        except FileExistsError:
            continue
        return name, fd
    raise InstallError("could not create a unique temporary file")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _atomic_write(state: FileState, text: str) -> None:
    path = state.path
    tmp_name: str | None = None
    if _symlinked_ancestor(path):
        raise InstallError("config path has a symlinked parent directory; nothing written")
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise InstallError("config directory is not accessible") from error
    try:
        dst = os.fstat(dfd)
        if (dst.st_dev, dst.st_ino) != (state.dir_dev, state.dir_ino):
            raise InstallError("config directory changed since it was read; nothing written")
        _recheck(dfd, state)
        if state.exists:
            bak_name, bfd = _create_exclusive(dfd, f"{path.name}.roamr-bak")
            try:
                os.fchmod(bfd, state.mode)
                _write_all(bfd, state.raw)
                os.fsync(bfd)
            except OSError:
                os.close(bfd)
                os.unlink(bak_name, dir_fd=dfd)
                raise
            os.close(bfd)
        tmp_name, tfd = _create_exclusive(dfd, f".{path.name}.roamr-tmp")
        try:
            _write_all(tfd, text.encode("utf-8"))
            os.fchmod(tfd, state.mode if state.exists else 0o600)
            os.fsync(tfd)
        finally:
            os.close(tfd)
        _recheck(dfd, state)
        if state.exists:
            os.replace(tmp_name, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        else:
            os.link(tmp_name, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)  # never clobbers a concurrent file
            os.unlink(tmp_name, dir_fd=dfd)
        tmp_name = None
    except OSError as error:
        raise InstallError(f"writing config failed ({type(error).__name__}); original left in place") from error
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dfd)
        os.close(dfd)


def _merge_apply(
    state: FileState, keys: tuple[str, ...], set_entries: dict[str, dict[str, Any]], drop: list[str]
) -> None:
    new = copy.deepcopy(state.data)
    cur = new
    for key in keys:
        nxt = cur.setdefault(key, {})
        if not isinstance(nxt, dict):
            raise InstallError("config structure is incompatible; nothing written")
        cur = nxt
    cur.update(set_entries)
    for name in drop:
        cur.pop(name, None)
    _atomic_write(state, json.dumps(new, indent=2, ensure_ascii=False) + "\n")


def _plan_file(
    client: str,
    entries: dict[str, Entry],
    names: list[str],
    remove: bool,
    wsl_entries: dict[str, Entry] | None,
) -> ClientPlan:
    plan = ClientPlan(client)
    candidates = _config_candidates(client)
    present = [p for p in candidates if os.path.lexists(p)]
    keys = _JSON_KEYS[client]
    shown = wsl_entries or entries
    plan.snippet = _render_snippet(client, shown) if not remove else None
    if wsl_entries is not None:
        plan.printed, plan.note = True, "Windows-side client under WSL: paste the snippet on the Windows side"
        return plan
    if len(present) > 1:
        plan.printed, plan.note = True, "ambiguous config (both .json and .jsonc exist); not written"
        return plan
    path = present[0] if present else candidates[0]
    if _on_windows_fs(path):
        plan.printed, plan.note = True, "config is on a Windows-backed filesystem; not written"
        if not remove:
            plan.snippet = _render_snippet(client, _to_wsl(entries))
        return plan
    state = _read_state(path)
    if remove and state.problem == "config directory not found":
        plan.actions = dict.fromkeys(names, "absent")
        return plan
    if state.problem is not None:
        plan.printed, plan.note = True, f"{state.problem}; not written"
        if remove:
            plan.note += f" (remove {', '.join(names)} by hand)"
        return plan
    current = _container(state.data, keys)
    if current is None:
        plan.printed, plan.note = True, "config structure is incompatible; not written"
        return plan
    desired = {n: _entry_json(client, e) for n, e in entries.items()}
    if remove:
        for name in names:
            plan.actions[name] = "remove" if name in current else "absent"
        todo = [n for n, a in plan.actions.items() if a == "remove"]
        if todo:
            plan.applier = lambda: _merge_apply(state, keys, {}, todo)
        return plan
    for name in names:
        have = current.get(name, _MISSING)
        plan.actions[name] = "add" if have is _MISSING else ("same" if have == desired[name] else "change")
    changes = {n: desired[n] for n, a in plan.actions.items() if a in ("add", "change")}
    if changes:
        plan.applier = lambda: _merge_apply(state, keys, changes, [])
    plan.note = f"file: {path}"
    return plan


# --------------------------------------------------------------------------- CLI-backed clients


def _line_command(text: str, name: str) -> str | None:
    """Command text a list line reports for `name`, or None when absent. Parsed only, never printed."""
    token = rf"(?<![\w-]){re.escape(name)}(?![\w-])"
    mentions = len(re.findall(token, text))
    if mentions == 0:
        return None
    matches = re.findall(rf"(?m)^[^\w]*{re.escape(name)}:[ \t]*(.*)$", text)
    if len(matches) != 1 or mentions != 1:
        raise InstallError(f"{name} listing is ambiguous; not changed")
    if re.search(rf"(?m)^[^\w]*{re.escape(name)}:.*(?:\((?:project|local)\)|\[(?:project|local)\])", text, re.I):
        raise InstallError(f"{name} is reported outside user scope; not changed")
    cmd = matches[0]
    cmd = re.split(r"\s+-\s+\S", cmd, maxsplit=1)[0]
    return re.sub(r"\s*\((?:stdio|sse|http)\)\s*$", "", cmd).strip()


def _codex_commands(text: str) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    try:
        items = json.loads(text)
    except ValueError as error:
        raise InstallError("codex mcp list output is not valid JSON; not changed") from error
    if not isinstance(items, list):
        raise InstallError("codex mcp list output has an unexpected shape; not changed")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise InstallError("codex mcp list output has an unexpected item; not changed")
        if item["name"] not in (NAME_VISIBLE, NAME_HEADLESS):
            continue
        if item["name"] in found:
            raise InstallError(f"codex lists {item['name']} more than once; not changed")
        scope = item.get("scope")
        if scope is not None and (not isinstance(scope, str) or scope.lower() not in ("user", "global")):
            raise InstallError(f"{item['name']} is reported outside user scope; not changed")
        transport = item.get("transport")
        command = transport.get("command") if isinstance(transport, dict) else None
        args = transport.get("args", []) if isinstance(transport, dict) else []
        if (
            not isinstance(command, str)
            or not command.strip()
            or not isinstance(args, list)
            or not all(isinstance(a, str) for a in args)
        ):
            raise InstallError(f"codex reports an invalid transport for {item['name']}; not changed")
        found[item["name"]] = " ".join([command, *args])
    return found


def _existing(client: str, binary: str) -> dict[str, str | None]:
    argv = [binary, "mcp", "list"] + (["--json"] if client == "codex" else [])
    out = _run_ok(argv, CLIENT_TIMEOUT)
    if client == "codex":
        return _codex_commands(out)
    found: dict[str, str | None] = {}
    for name in (NAME_VISIBLE, NAME_HEADLESS):
        cmd = _line_command(out, name)
        if cmd is not None:
            found[name] = cmd
    return found


def _cli_add_argv(client: str, binary: str, entry: Entry) -> list[str]:
    if client == "claude-code":
        payload = json.dumps(_entry_json(client, entry))
        return [binary, "mcp", "add-json", "-s", "user", entry.name, payload]
    if client == "codex":
        return [binary, "mcp", "add", entry.name, "--", *entry.argv]
    return [binary, "mcp", "add", "-s", "user", entry.name, entry.command, "--", *entry.args]


def _cli_remove_argv(client: str, binary: str, name: str) -> list[str]:
    if client == "codex":
        return [binary, "mcp", "remove", name]
    return [binary, "mcp", "remove", "-s", "user", name]


def _cli_config_paths(client: str) -> list[Path]:
    """User config directories and the config files themselves (symlinks are resolved by the caller)."""
    home = Path.home()
    if client == "codex":
        base = os.environ.get("CODEX_HOME")
        folder = Path(base) if base else home / ".codex"
        return [folder, folder / "config.toml"]
    if client == "gemini":
        return [home / ".gemini", home / ".gemini" / "settings.json"]
    return [home / ".claude", home / ".claude.json"]


def _windows_side_reason(client: str, binary: str) -> str | None:
    """Why this CLI or its user config looks Windows-backed, else None. Fails closed on doubt."""
    path = Path(binary)
    if path.suffix.lower() in (".exe", ".bat", ".cmd", ".com", ".ps1"):
        return "CLI is a Windows executable"
    if _on_windows_fs(path):
        return "CLI is on a Windows-backed filesystem"
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return "CLI could not be inspected"
    if not (head.startswith(b"\x7fELF") or head.startswith(b"#!")):
        return "CLI is not a Linux executable or script"
    if head.startswith(b"#!") and re.search(rb"\.exe\b|/mnt/[a-z]/|powershell|cmd\.exe", head, re.I):
        return "CLI is a wrapper that reaches Windows"
    if any(_on_windows_fs(p) for p in _cli_config_paths(client)):
        return "CLI user config is on a Windows-backed filesystem"
    return None


def _plan_cli(client: str, entries: dict[str, Entry], names: list[str], remove: bool) -> ClientPlan:
    plan = ClientPlan(client)
    plan.snippet = None if remove else _render_snippet(client, entries)
    binary = _which(_CLI_BINARY[client])
    if binary is None:
        plan.error = f"{_CLI_BINARY[client]} CLI not found on PATH"
        return plan
    reason = _windows_side_reason(client, binary)
    if reason is not None:
        plan.printed, plan.note = True, f"{reason}; not changed"
        if remove:
            plan.note += f" (remove {', '.join(names)} by hand)"
        return plan
    try:
        existing = _existing(client, binary)
    except InstallError as error:
        plan.error = str(error)
        return plan
    for name in names:
        if remove:
            plan.actions[name] = "remove" if name in existing else "absent"
        elif name not in existing:
            plan.actions[name] = "add"
        else:
            plan.actions[name] = "same" if existing[name] == _describe(entries[name]) else "change"
    pending = [n for n, a in plan.actions.items() if a in ("add", "change", "remove")]
    if pending:

        def apply() -> None:
            for name in pending:
                if remove:
                    _run_ok(_cli_remove_argv(client, binary, name), CLIENT_TIMEOUT)
                else:
                    _run_ok(_cli_add_argv(client, binary, entries[name]), CLIENT_TIMEOUT)

        plan.applier = apply
    return plan


# --------------------------------------------------------------------------- runner


def _vkey(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version))


def _resolve_runner(kind: str, upgrade: bool, dry_run: bool) -> Runner:
    own = _own_version()
    if kind == "uvx":
        uvx = _which("uvx")
        if uvx is None:
            raise InstallError("uvx not found on PATH")
        return Runner(uvx, (f"{PACKAGE}=={own}",))
    uv = _which("uv")
    if uv is None:
        raise InstallError("uv not found on PATH")
    bin_dir = Path(_run_ok([uv, "tool", "dir", "--bin"], CLIENT_TIMEOUT).strip())
    if not bin_dir.is_absolute():
        raise InstallError("uv reported an unusable tool bin directory")
    tool_dir = Path(_run_ok([uv, "tool", "dir"], CLIENT_TIMEOUT).strip())
    if not tool_dir.is_absolute():
        raise InstallError("uv reported an unusable tool directory")
    installed = _installed_version(uv)
    exe = bin_dir / PACKAGE
    install = [uv, "tool", "install", f"{PACKAGE}=={own}"]
    plan_install = Runner(str(exe), (), install, f"would run: uv tool install {PACKAGE}=={own}", tool_dir)
    if os.path.lexists(exe):
        problem = _launcher_problem(exe, tool_dir)
        if problem is not None:
            raise InstallError(f"existing launcher {exe} {problem}; not registered, nothing changed")
    if installed is None and not exe.is_file():
        return plan_install
    if installed != own and (installed is not None or exe.is_file()):
        shown = installed or "unidentified"
        if not upgrade:
            raise InstallError(
                f"installed {PACKAGE} is {shown}, this build is {own}; stopping before any change. "
                "Re-run with --upgrade to install this build."
            )
        if installed is not None and _vkey(installed) > _vkey(own):
            raise InstallError(f"installed {PACKAGE} {installed} is newer than {own}; refusing to downgrade")
        return plan_install
    return plan_install if not exe.is_file() else Runner(str(exe), (), tool_dir=tool_dir)


_SHEBANG_PYTHON = re.compile(r"python3?(?:\.\d+)?")
_MAX_LAUNCHER_BYTES = 1024 * 1024


def _entry_point_problem(entry: Path, root: Path, tool_dir: Path) -> str | None:
    """The tool's own entry point must be a regular executable `#!` script run by an interpreter in T/bin."""
    if not stat.S_ISREG(entry.stat().st_mode):
        return "is not a regular file"
    if not os.access(entry, os.X_OK):
        return "is not executable"
    with entry.open("rb") as handle:
        first = handle.readline(4096).decode("utf-8", errors="replace")
    parts = first[2:].split() if first.startswith("#!") else []
    interpreter = Path(os.path.normpath(parts[0])) if parts else Path()
    allowed = {os.path.normpath(base / "bin") for base in (root, Path(os.path.realpath(tool_dir)) / PACKAGE)}
    if str(interpreter.parent) not in allowed or not _SHEBANG_PYTHON.fullmatch(interpreter.name):
        return "is not tied to the uv tool environment"
    return None


def _launcher_problem(exe: Path, tool_dir: Path) -> str | None:
    """Why `exe` is not the launcher of the real roamr-mcp uv tool install, else None. Fails closed.

    Rule, with `T = <uv tool dir>/roamr-mcp` and `E = T/bin/roamr-mcp` (the tool's entry point):
    (a) a symlink whose realpath equals realpath(E) exactly, and that target is a regular executable
        file; or
    (b) a regular executable file that is the same file as E (equal st_dev and st_ino) or a
        byte-identical copy of E. E itself must first be a regular executable `#!` script whose
        interpreter lies exactly in T/bin (path compared after normalisation). The copy comparison
        checks st_size first and reads both files only when the sizes match and are at most
        1 MiB; larger files are rejected as too large to verify.
    Anything else, including a script that merely has a matching shebang, and any inspection error,
    is rejected.
    """
    root = tool_dir / PACKAGE
    expected = os.path.realpath(root / "bin" / PACKAGE)
    try:
        if stat.S_ISLNK(os.lstat(exe).st_mode):
            if os.path.realpath(exe) != expected:
                return "is a symlink that does not point at the uv tool environment"
            target = Path(expected)
            if not stat.S_ISREG(target.stat().st_mode):
                return "is not a regular file"
            if not os.access(target, os.X_OK):
                return "is not executable"
            return None
        have = exe.stat()
        if not stat.S_ISREG(have.st_mode):
            return "is not a regular file"
        if not os.access(exe, os.X_OK):
            return "is not executable"
        entry = Path(expected)
        problem = _entry_point_problem(entry, root, tool_dir)
        if problem is not None:
            return f"cannot be verified: the tool entry point {problem}"
        want = entry.stat()
        if (have.st_dev, have.st_ino) == (want.st_dev, want.st_ino):
            return None
        if have.st_size != want.st_size:
            return "is not the tool entry point (size differs)"
        if have.st_size > _MAX_LAUNCHER_BYTES:
            return "is too large to verify"
        with exe.open("rb") as left, entry.open("rb") as right:
            if left.read(_MAX_LAUNCHER_BYTES + 1) != right.read(_MAX_LAUNCHER_BYTES + 1):
                return "is not the tool entry point (content differs)"
    except OSError:
        return "could not be inspected"
    return None


def _installed_version(uv: str) -> str | None:
    listing = _run_ok([uv, "tool", "list"], CLIENT_TIMEOUT)
    match = re.search(rf"(?m)^{re.escape(PACKAGE)} v(\S+)", listing)
    return match.group(1) if match else None


def _verify_install(runner: Runner) -> None:
    """After `uv tool install`: the launcher exists and uv reports exactly this build."""
    if runner.install_argv is None:
        return
    launcher = Path(runner.command)
    if not os.path.lexists(launcher):
        raise InstallError("tool install finished but the executable is missing")
    if runner.tool_dir is None:
        raise InstallError("tool install finished but the tool directory is unknown")
    problem = _launcher_problem(launcher, runner.tool_dir)
    if problem is not None:
        raise InstallError(f"tool install finished but the launcher {problem}")
    own = _own_version()
    if _installed_version(runner.install_argv[0]) != own:
        raise InstallError(f"tool install finished but {PACKAGE} is not at {own}")


def _print_runner(kind: str) -> tuple[str, tuple[str, ...]]:
    """Runner for --print: pure lookup, no subprocess, no checks."""
    try:
        own = _own_version()
    except InstallError:
        own = "<version>"
    if kind == "uvx":
        return _which("uvx") or "<absolute-path-to-uvx>", (f"{PACKAGE}=={own}",)
    base = os.environ.get("UV_TOOL_BIN_DIR") or os.environ.get("XDG_BIN_HOME")
    folder = Path(base).expanduser() if base else Path.home() / ".local" / "bin"
    return str(folder.absolute() / PACKAGE), ()


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="roamr-mcp install",
        description="Register Roamr with MCP clients (headless mode needs Xvfb).",
        allow_abbrev=False,
    )
    parser.add_argument("--client", nargs="+", action="append", choices=CLIENTS, metavar="C", help=", ".join(CLIENTS))
    parser.add_argument("--mode", choices=MODES, default=None, help="default: both")
    parser.add_argument("--runner", choices=RUNNERS, default=None, help="default: installed")
    parser.add_argument("--print", dest="print_client", choices=CLIENTS, metavar="C", help="print a snippet only")
    parser.add_argument("--dry-run", action="store_true", help="show planned changes, write nothing")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("--remove", action="store_true", help="remove Roamr entries")
    parser.add_argument("--upgrade", action="store_true", help="allow `uv tool install` over a different version")
    return parser


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _parse(argv: list[str]) -> argparse.Namespace | int:
    bad = [a for a in argv if a in _STRAY]
    if bad:
        _err(f"unexpected argument {bad[0]!r}; server flags and admin commands are not install options")
        return 2
    try:
        return _parser().parse_args(argv)
    except SystemExit as exit_:
        return int(exit_.code) if isinstance(exit_.code, int) else 2


def _print_mode(args: argparse.Namespace) -> int:
    others = [
        args.client,
        args.mode,
        args.runner,
        args.dry_run,
        args.yes,
        args.remove,
        args.upgrade,
    ]
    if any(others):
        _err("--print cannot be combined with other options")
        return 2
    command, base = _print_runner("installed")
    wsl = _is_wsl() and args.print_client == "claude-desktop"
    if args.print_client in ("cursor", "vscode", "opencode"):
        wsl = _on_windows_fs(_config_candidates(args.print_client)[0])
    entries = _build_entries(_names_for("both"), command, base)
    _say(_render_snippet(args.print_client, _to_wsl(entries) if wsl else entries))
    return 0


def _summarize(client: str, status: str, plan: ClientPlan, detail: str = "") -> None:
    names = ", ".join(plan.actions) if plan.actions else ""
    extra = f" ({detail})" if detail else (f" ({plan.note})" if plan.note and status in ("printed", "skipped") else "")
    _say(f"{client}: {status}{' ' + names if names else ''}{extra}")


def main(argv: list[str]) -> int:
    parsed = _parse(argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    if args.print_client:
        return _print_mode(args)
    if args.remove and (args.upgrade or args.dry_run):
        _err("--remove cannot be combined with --upgrade or --dry-run")
        return 2
    clients: list[str] = []
    for group in args.client or []:
        for item in group:
            if item not in clients:
                clients.append(item)
    if not clients:
        _err("no client selected; pass --client C [C ...] (choices: " + ", ".join(CLIENTS) + ")")
        return 2
    mode = args.mode or "both"
    names = _names_for(mode)
    wsl_host = _is_wsl()

    try:
        runner: Runner | None = None
        if not args.remove:
            runner = _resolve_runner(args.runner or "installed", args.upgrade, args.dry_run)
    except InstallError as error:
        _err(str(error))
        return 1

    plans: list[ClientPlan] = []
    for client in clients:
        entries = _build_entries(names, runner.command, runner.base_args) if runner else {}
        if args.remove:
            entries = {n: Entry(n, "", ()) for n in names}
        wsl_entries = _to_wsl(entries) if runner and wsl_host and client == "claude-desktop" else None
        if client in _CLI_CLIENTS:
            plan = _plan_cli(client, entries, names, args.remove)
        else:
            plan = _plan_file(client, entries, names, args.remove, wsl_entries)
        plans.append(plan)

    if NAME_HEADLESS in names and not args.remove and shutil.which("Xvfb") is None:
        _err("warning: headless mode needs Xvfb, which was not found on PATH")

    if runner and runner.note and not args.remove:
        _say(runner.note)
    pending = [p for p in plans if p.applier is not None]
    for plan in plans:
        for name, action in plan.actions.items():
            if action in ("add", "change") and runner:
                planned = _build_entries([name], runner.command, runner.base_args)[name]
                _say(f"{plan.client}: {action} {name} -> {_describe(planned)}")
            elif action == "remove":
                _say(f"{plan.client}: remove {name}")

    if args.dry_run:
        for plan in plans:
            if plan.error:
                _say(f"{plan.client}: failed ({plan.error})")
            elif plan.printed or plan.snippet:
                _say(f"{plan.client}: snippet" + (f" ({plan.note})" if plan.note else ""))
                if plan.snippet:
                    _say(plan.snippet)
        _say("dry run: nothing written")
        return 1 if any(p.error for p in plans) else 0

    usable = any(not p.printed and not p.error for p in plans)  # something verified to register the launcher in
    needs_install = bool(runner and runner.install_argv) and usable
    if (pending or needs_install) and not args.yes:
        if not sys.stdin.isatty():
            _err("confirmation required but stdin is not a terminal; re-run with --yes")
            return 1
        if not _confirm("Apply these changes? [y/N] "):
            _err("aborted; nothing written")
            return 1

    if runner and runner.install_argv and needs_install:
        try:
            _run_ok(runner.install_argv, TOOL_INSTALL_TIMEOUT)
            _verify_install(runner)
        except InstallError as error:
            _err(str(error))
            return 1

    failed = False
    for plan in plans:
        if plan.error:
            _say(f"{plan.client}: failed ({plan.error})")
            failed = True
            continue
        if plan.printed:
            _summarize(plan.client, "printed", plan)
            if plan.snippet:
                _say(plan.snippet)
            continue
        if plan.applier is not None:
            try:
                plan.applier()
            except InstallError as error:
                _say(f"{plan.client}: failed ({error})")
                failed = True
                continue
            _summarize(plan.client, "removed" if args.remove else "added", plan)
        elif plan.actions and all(a == "absent" for a in plan.actions.values()):
            _summarize(plan.client, "absent", plan)
        else:
            _summarize(plan.client, "skipped", plan, "already up to date")
    if NAME_HEADLESS in names and not args.remove:
        _say("Note: headless mode requires Xvfb.")
    return 1 if failed else 0
