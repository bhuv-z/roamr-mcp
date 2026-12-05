"""Tests for py_brave_mcp.server (the MCP server and the CLI entry point).

The MCP tools are exercised against a fake ``bridge.Session`` (monkeypatched in),
so no real Brave or daemon runs. The CLI tests set ``BRAVE_MCP_SETTINGS``,
``BRAVE_MCP_DATA_DIR`` and ``BRAVE_MCP_RUNTIME_DIR`` to ``tmp_path`` locations; the
real home folders are never touched.
"""

import json
import socket
import sys
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from mcp_types import CallToolResult, ImageContent, TextContent

from py_brave_mcp import admin, bridge
from py_brave_mcp.browser import profile_directory
from py_brave_mcp.server import build_server, main

_EXPECTED_NAMES = [
    "brave_status",
    "brave_tabs",
    "brave_read",
    "brave_click",
    "brave_hover",
    "brave_drag",
    "brave_key",
    "brave_console",
    "brave_network",
    "brave_eval",
    "brave_fill",
    "brave_upload",
    "brave_screenshot",
    "brave_navigate",
    "brave_open",
    "brave_close",
]

_READ_ONLY = {"brave_status", "brave_tabs", "brave_read", "brave_console", "brave_network", "brave_screenshot"}


class FakeSession:
    """Stands in for ``bridge.Session``; records connects, requests and closes."""

    created: ClassVar[list["FakeSession"]] = []
    results: ClassVar[list[Any]] = []
    errors: ClassVar[list[Exception | None]] = []

    def __init__(self, result: Any, error: Exception | None) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.result = result
        self.error = error
        self.closed = False

    @classmethod
    def reset(cls) -> None:
        cls.created = []
        cls.results = []
        cls.errors = []

    @classmethod
    async def connect(
        cls, *, headless: bool, api_version: int, spawn: bool = True, daemon_argv: Any = None
    ) -> "FakeSession":
        result = cls.results.pop(0) if cls.results else None
        error = cls.errors.pop(0) if cls.errors else None
        session = cls(result, error)
        cls.created.append(session)
        return session

    async def request(self, method: str, args: dict[str, Any] | None = None) -> Any:
        self.requests.append((method, args or {}))
        if self.error is not None:
            raise self.error
        return self.result

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_session(monkeypatch: pytest.MonkeyPatch) -> type[FakeSession]:
    FakeSession.reset()
    monkeypatch.setattr(bridge, "Session", FakeSession)
    return FakeSession


@pytest.fixture
def tmp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point settings, data and runtime dirs at tmp_path; never touch the real home."""
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    monkeypatch.setenv("BRAVE_MCP_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setenv("BRAVE_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BRAVE_MCP_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("BRAVE_MCP_HEADLESS", raising=False)
    return tmp_path


def _call_result(result: Any) -> CallToolResult:
    """The tools always return a ``CallToolResult`` (never an ``InputRequiredResult``)."""
    assert isinstance(result, CallToolResult)
    return result


# --- list_tools ---------------------------------------------------------------


async def test_list_tools_registers_exactly_sixteen_tools(fake_session: type[FakeSession]) -> None:
    tools = await build_server(headless=True).list_tools()
    assert len(tools) == 16
    assert [tool.name for tool in tools] == _EXPECTED_NAMES


async def test_read_only_hints_match_server_mjs(fake_session: type[FakeSession]) -> None:
    tools = await build_server(headless=True).list_tools()
    for tool in tools:
        assert tool.annotations is not None
        read_only = tool.name in _READ_ONLY
        assert tool.annotations.read_only_hint is read_only, tool.name
        assert tool.annotations.destructive_hint is (not read_only), tool.name
        assert tool.annotations.open_world_hint is True, tool.name


async def test_brave_read_schema(fake_session: type[FakeSession]) -> None:
    tools = await build_server(headless=True).list_tools()
    read = next(tool for tool in tools if tool.name == "brave_read")
    schema = read.input_schema
    assert "tabId" in schema["required"]
    assert schema["properties"]["maxChars"]["default"] == 6000
    assert schema["properties"]["maxChars"]["minimum"] == 100
    assert schema["properties"]["maxChars"]["maximum"] == 12000


async def test_brave_screenshot_width_limits(fake_session: type[FakeSession]) -> None:
    tools = await build_server(headless=True).list_tools()
    shot = next(tool for tool in tools if tool.name == "brave_screenshot")
    width = shot.input_schema["properties"]["width"]
    integer = next(arm for arm in width["anyOf"] if arm.get("type") == "integer")
    assert integer["minimum"] == 320
    assert integer["maximum"] == 1280


# --- call_tool -----------------------------------------------------------------


async def test_call_tool_forwards_and_drops_none(fake_session: type[FakeSession]) -> None:
    FakeSession.results = [{"charsTotal": 3, "text": "abc"}]
    server = build_server(headless=False)
    result = _call_result(await server.call_tool("brave_read", {"tabId": "t1", "frameId": None, "charOffset": 5}))
    session = FakeSession.created[0]
    assert session.requests == [
        ("read", {"tabId": "t1", "maxChars": 6000, "charOffset": 5, "controlOffset": 0, "maxControls": 200})
    ]
    assert result.is_error is False
    assert cast(TextContent, result.content[0]).text == json.dumps({"charsTotal": 3, "text": "abc"})


async def test_screenshot_returns_image_then_meta_text(fake_session: type[FakeSession]) -> None:
    FakeSession.results = [{"image": "aGVsbG8=", "mimeType": "image/jpeg", "viewport": {"width": 800, "height": 600}}]
    server = build_server(headless=False)
    result = _call_result(await server.call_tool("brave_screenshot", {"tabId": "t1"}))
    assert len(result.content) == 2
    image = cast(ImageContent, result.content[0])
    meta = cast(TextContent, result.content[1])
    assert image.type == "image"
    assert image.data == "aGVsbG8="
    assert image.mime_type == "image/jpeg"
    assert meta.type == "text"
    assert json.loads(meta.text) == {"viewport": {"width": 800, "height": 600}}


async def test_error_result_carries_only_the_first_line(fake_session: type[FakeSession]) -> None:
    FakeSession.errors = [RuntimeError("first\nsecond")]
    server = build_server(headless=False)
    result = _call_result(await server.call_tool("brave_tabs", {}))
    assert result.is_error is True
    assert cast(TextContent, result.content[0]).text == "first"


async def test_lost_connection_reconnects_on_next_call(fake_session: type[FakeSession]) -> None:
    FakeSession.results = [None, {"method": "tabs"}]
    FakeSession.errors = [bridge.BridgeError("Lost the local Brave connection; try again."), None]
    server = build_server(headless=False)

    first = _call_result(await server.call_tool("brave_tabs", {}))
    assert first.is_error is True
    assert cast(TextContent, first.content[0]).text == "Lost the local Brave connection; try again."
    assert len(FakeSession.created) == 1
    assert FakeSession.created[0].closed is True

    second = _call_result(await server.call_tool("brave_tabs", {}))
    assert second.is_error is False
    assert cast(TextContent, second.content[0]).text == json.dumps({"method": "tabs"})
    assert len(FakeSession.created) == 2

    # The failed request was not resent: each session saw exactly one request.
    assert FakeSession.created[0].requests == [("tabs", {})]
    assert FakeSession.created[1].requests == [("tabs", {})]


# --- CLI -----------------------------------------------------------------------


def test_cli_no_args_runs_mcp_server(monkeypatch: pytest.MonkeyPatch, tmp_env: Path) -> None:
    transports: list[str] = []
    headless_seen: list[bool] = []

    class FakeServer:
        def run(self, transport: str) -> None:
            transports.append(transport)

    def fake_build(headless: bool) -> FakeServer:
        headless_seen.append(headless)
        return FakeServer()

    monkeypatch.setattr(sys, "argv", ["py-brave-mcp"])
    monkeypatch.setattr("py_brave_mcp.server.build_server", fake_build)
    main()
    assert headless_seen == [False]
    assert transports == ["stdio"]


def test_cli_stop_prints_stopped_json(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "--stop"])
    main()
    captured = capsys.readouterr()
    assert captured.out == '{"stopped": true}\n'
    assert captured.err == ""


def test_cli_block_and_debug_delegate_to_admin(monkeypatch: pytest.MonkeyPatch, tmp_env: Path) -> None:
    calls: list[list[str]] = []

    def fake_admin_main(argv: list[str]) -> int:
        calls.append(argv)
        return 3

    monkeypatch.setattr(admin, "main", fake_admin_main)
    for argv in (["block", "add", "bank.de"], ["debug", "on"]):
        monkeypatch.setattr(sys, "argv", ["py-brave-mcp", *argv])
        with pytest.raises(SystemExit) as excinfo:
            main()
        assert excinfo.value.code == 3
    assert calls == [["block", "add", "bank.de"], ["debug", "on"]]


def test_cli_block_lists_through_real_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "block"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 0
    assert capsys.readouterr().out == "Nothing blocked.\n"


def test_cli_unknown_argument_prints_usage_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "frobnicate"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Usage: py-brave-mcp" in captured.err
    assert captured.out == ""


# --- wipe-profile ---------------------------------------------------------------


def test_wipe_profile_deletes_existing_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = profile_directory(False)
    profile.mkdir(parents=True)
    (profile / "cache").write_text("x", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "wipe-profile"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 0
    assert not profile.exists()
    assert f"Deleted {profile}" in capsys.readouterr().out


def test_wipe_profile_says_nothing_to_wipe_when_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "wipe-profile"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 0
    assert capsys.readouterr().out == "Nothing to wipe.\n"


def test_wipe_profile_refuses_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = profile_directory(False)
    profile.parent.mkdir(parents=True)
    target = tmp_env / "real-profile"
    target.mkdir()
    profile.symlink_to(target)
    monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "wipe-profile"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 1
    assert "symlink" in capsys.readouterr().err
    assert profile.is_symlink()
    assert target.exists()


def test_wipe_profile_refuses_while_daemon_running(
    monkeypatch: pytest.MonkeyPatch, tmp_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = profile_directory(False)
    profile.mkdir(parents=True)
    sock_path = bridge.socket_path(False)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(sock_path))
    sock.listen(1)
    try:
        monkeypatch.setattr(sys, "argv", ["py-brave-mcp", "wipe-profile"])
        with pytest.raises(SystemExit) as excinfo:
            main()
        assert excinfo.value.code == 1
        assert "py-brave-mcp --stop" in capsys.readouterr().err
        assert profile.exists()
    finally:
        sock.close()
        sock_path.unlink(missing_ok=True)
