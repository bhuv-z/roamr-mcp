import asyncio
import base64
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address

import pytest

from roamr_mcp import egress
from roamr_mcp.egress import DENY_V4, DENY_V6, EgressProxy, classify, parse_literal_host

DENIED = [
    ("0.1.2.3", "unspecified"),
    ("10.1.2.3", "private"),
    ("100.64.0.1", "private"),
    ("127.0.0.1", "loopback"),
    ("169.254.169.254", "link-local"),
    ("172.16.0.1", "private"),
    ("192.0.0.9", "reserved"),
    ("192.0.2.1", "documentation"),
    ("192.88.99.1", "reserved"),
    ("192.168.1.5", "private"),
    ("198.18.0.1", "reserved"),
    ("198.51.100.1", "documentation"),
    ("203.0.113.1", "documentation"),
    ("224.0.0.1", "multicast"),
    ("240.0.0.1", "reserved"),
    ("255.255.255.255", "reserved"),
    ("::", "unspecified"),
    ("::1", "loopback"),
    ("100::1", "discard"),
    ("2001:db8::1", "documentation"),
    ("fc00::1", "private"),
    ("fd00:ec2::254", "private"),
    ("fe80::1", "link-local"),
    ("fe80::1%eth0", "link-local"),
    ("fec0::1", "private"),
    ("ff02::1", "multicast"),
    ("3fff::1", "documentation"),
    ("5f00::1", "reserved"),
    ("::ffff:0:a00:1", "translated"),
    ("64:ff9b:1:7f00:0:100::", "nat64-local-use"),
    ("64:ff9b:1:a00:0:100::", "nat64-local-use"),
    ("64:ff9b:1:808:8:800::", "nat64-local-use"),
    ("::7f00:1", "compat"),
    ("::a00:1", "compat"),
    ("::808:808", "compat"),
    # ISATAP in a non-global prefix, public embedded IPv4
    ("2001:2::5efe:808:808", "non-global"),
]

EMBEDDED_DENIED = [
    # mapped
    ("::ffff:7f00:1", "embedded-loopback"),
    ("::ffff:a00:1", "embedded-private"),
    # 6to4
    ("2002:7f00:1::", "embedded-loopback"),
    ("2002:a00:1::", "embedded-private"),
    # Teredo (client bits are stored inverted)
    ("2001:0:4136:e378:8000:63bf:80ff:fffe", "embedded-loopback"),
    ("2001:0:4136:e378:8000:63bf:f5ff:fffe", "embedded-private"),
    # NAT64 well-known prefix
    ("64:ff9b::7f00:1", "embedded-loopback"),
    ("64:ff9b::a00:1", "embedded-private"),
    # ISATAP, both interface ID forms
    ("2001:470::5efe:a00:1", "embedded-private"),
    ("2001:470::200:5efe:a00:1", "embedded-private"),
    # 6to4 and ISATAP together: every embedded address is checked
    ("2002:808:808::5efe:a00:1", "embedded-private"),
]

EMBEDDED_PUBLIC = [
    "::ffff:808:808",
    "2002:808:808::",
    "2001:0:4136:e378:8000:63bf:f7f7:f7f7",
    "64:ff9b::808:808",
    "2001:470::5efe:808:808",
    "2002:808:808::1",
]


@pytest.mark.parametrize(("address", "reason"), DENIED)
def test_denied(address: str, reason: str) -> None:
    assert classify(ip_address(address)) == (False, reason)


def test_every_deny_row_is_exercised() -> None:
    addresses = [ip_address(address) for address, _ in DENIED]
    networks: list[IPv4Network | IPv6Network] = [*DENY_V4, *DENY_V6]
    for network in networks:
        assert any(address in network for address in addresses), network


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111"])
def test_public_is_allowed(address: str) -> None:
    assert classify(ip_address(address)) == (True, "")


@pytest.mark.parametrize(("address", "reason"), EMBEDDED_DENIED)
def test_embedded_denied(address: str, reason: str) -> None:
    assert classify(IPv6Address(address)) == (False, reason)


@pytest.mark.parametrize("address", EMBEDDED_PUBLIC)
def test_embedded_public_is_allowed(address: str) -> None:
    assert classify(IPv6Address(address)) == (True, "")


def test_local_addrs() -> None:
    public = IPv4Address("8.8.8.8")
    assert classify(IPv4Address("192.168.1.5")) == (False, "private")
    assert classify(public, local_addrs=[public]) == (False, "local-interface")
    assert classify(IPv4Address("8.8.4.4"), local_addrs=[public]) == (True, "")


def test_local_addrs_v6_ignores_zone_id() -> None:
    own = IPv6Address("2606:4700:4700::1111")
    assert classify(own, local_addrs=[own]) == (False, "local-interface")
    assert classify(IPv6Address(f"{own}%eth0"), local_addrs=[own]) == (False, "local-interface")


def test_local_addrs_apply_to_embedded_and_outer() -> None:
    public = IPv4Address("8.8.8.8")
    wrapped = IPv6Address("2002:808:808::")
    # A one-shot iterable must still be honoured for both checks.
    assert classify(wrapped, local_addrs=iter([public])) == (False, "embedded-local-interface")
    assert classify(wrapped, local_addrs=iter([wrapped])) == (False, "local-interface")


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("2130706433", IPv4Address("127.0.0.1")),
        ("0x7f000001", IPv4Address("127.0.0.1")),
        ("127.1", IPv4Address("127.0.0.1")),
        ("0177.0.0.1", IPv4Address("127.0.0.1")),
        ("127.0.0.1", IPv4Address("127.0.0.1")),
        ("::1", IPv6Address("::1")),
        ("example.com", None),
        ("[::1]", None),
        ("not.an.ip.", None),
        ("", None),
    ],
)
def test_parse_literal_host(host: str, expected: IPv4Address | IPv6Address | None) -> None:
    assert parse_literal_host(host) == expected


@pytest.mark.parametrize(
    "host",
    ["fe80::1%eth0", "127.0.0.1 example.com", "8.8.8.8\n", "127.0.0.1\x00", "a\x01b", "example.com\x7f"],
)
def test_parse_literal_host_rejects(host: str) -> None:
    with pytest.raises(ValueError):
        parse_literal_host(host)


def test_parse_literal_host_never_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("resolver called")

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, name, fail)
    assert parse_literal_host("localhost") is None


# --- EgressProxy -----------------------------------------------------------------------------

PUBLIC = "93.184.216.34"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
type Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
type Serve = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class Net:
    """Fake DNS, connector and allowlist; every connection lands on one local upstream."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {"example.test": [PUBLIC]}
        self.allowlist: set[tuple[str, int]] = set()
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []
        self.heads: list[bytes] = []
        self.serve: Serve = self.respond
        self.response = OK
        self.upstream_port = 0

    async def resolve(self, host: str, port: int) -> list[tuple[IPv4Address | IPv6Address, int]]:
        self.resolved.append(host)
        return [(ip_address(answer), port) for answer in self.answers[host]]

    async def connect(self, ip: IPv4Address | IPv6Address, port: int) -> Streams:
        self.connected.append((str(ip), port))
        return await asyncio.open_connection("127.0.0.1", self.upstream_port)

    async def respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.heads.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(self.response)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            with suppress(OSError, asyncio.IncompleteReadError):
                await self.serve(reader, writer)
                await writer.drain()
        finally:
            writer.close()


async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(1024):
        writer.write(data)
        await writer.drain()


@pytest.fixture
async def net() -> AsyncIterator[Net]:
    fake = Net()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.upstream_port = server.sockets[0].getsockname()[1]
    yield fake
    server.close()
    server.close_clients()
    await server.wait_closed()


@pytest.fixture
async def proxy(net: Net, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[EgressProxy]:
    monkeypatch.setattr(egress, "LINGER_TIMEOUT", 0.1)
    instance = EgressProxy(allowlist=lambda: net.allowlist, resolver=net.resolve, connector=net.connect)
    await instance.start()
    yield instance
    await instance.stop()


def auth(proxy: EgressProxy, username: str | None = None, password: str | None = None) -> str:
    pair = f"{username or proxy.username}:{password or proxy.password}"
    return f"Proxy-Authorization: Basic {base64.b64encode(pair.encode()).decode()}"


def head(proxy: EgressProxy, line: str, *headers: str) -> bytes:
    return "\r\n".join([line, auth(proxy), *headers, "", ""]).encode("latin-1")


async def dial(proxy: EgressProxy, data: bytes) -> Streams:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    writer.write(data)
    return reader, writer


async def send(proxy: EgressProxy, data: bytes) -> bytes:
    reader, writer = await dial(proxy, data)
    try:
        async with asyncio.timeout(5):
            return await reader.read()
    finally:
        writer.close()


def status(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


async def get(proxy: EgressProxy, url: str, *headers: str) -> int:
    return status(await send(proxy, head(proxy, f"GET {url} HTTP/1.1", *headers)))


async def tunnel_status(proxy: EgressProxy, authority: str) -> int:
    reader, writer = await dial(proxy, head(proxy, f"CONNECT {authority} HTTP/1.1"))
    try:
        async with asyncio.timeout(5):
            return status(await reader.readuntil(b"\r\n\r\n"))
    finally:
        writer.close()


async def test_credentials_are_random(proxy: EgressProxy) -> None:
    assert len(proxy.username) >= 43
    assert len(proxy.password) >= 43
    assert proxy.username != proxy.password


async def test_auth(proxy: EgressProxy, net: Net) -> None:
    line = "GET http://example.test/ HTTP/1.1"
    wrong = [
        [],
        [auth(proxy, password="wrong")],  # noqa: S106
        [auth(proxy, username="wrong")],
        [auth(proxy).replace("Basic", "Bearer")],
        ["Proxy-Authorization: Basic \xff\xfe"],
        [auth(proxy), auth(proxy)],
    ]
    for headers in wrong:
        response = await send(proxy, "\r\n".join([line, *headers, "", ""]).encode("latin-1"))
        assert status(response) == 407, headers
        assert b"Proxy-Authenticate: Basic\r\n" in response
        assert b"Connection: close\r\n" in response
    assert net.resolved == []
    assert net.connected == []
    assert await get(proxy, "http://example.test/") == 200


async def test_connect_tunnels_bytes(proxy: EgressProxy, net: Net) -> None:
    net.serve = echo
    # Bytes sent along with the head must reach the upstream too.
    reader, writer = await dial(proxy, head(proxy, "CONNECT example.test:443 HTTP/1.1") + b"early")
    async with asyncio.timeout(5):
        assert status(await reader.readuntil(b"\r\n\r\n")) == 200
        assert await reader.readexactly(5) == b"early"
        writer.write(b"later")
        writer.write_eof()
        assert await reader.read() == b"later"
    writer.close()
    assert net.connected == [(PUBLIC, 443)]


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def test_allowed_methods(proxy: EgressProxy, net: Net, method: str) -> None:
    assert status(await send(proxy, head(proxy, f"{method} http://example.test/ HTTP/1.1"))) == 200
    assert net.heads[0].startswith(f"{method} / HTTP/1.1\r\n".encode())


@pytest.mark.parametrize(
    "line",
    [
        "TRACE http://example.test/ HTTP/1.1",
        "BREW http://example.test/ HTTP/1.1",
        "OPTIONS * HTTP/1.1",
        "GET / HTTP/1.1",
        "GET https://example.test/ HTTP/1.1",
        "GET ftp://example.test/ HTTP/1.1",
        "GET http://example.test/#frag HTTP/1.1",
        "GET http://example.test/ HTTP/1.0",
        "GET  http://example.test/ HTTP/1.1",
        "GET http://example.test/\x01 HTTP/1.1",
        "CONNECT example.test HTTP/1.1",
        "CONNECT example.test: HTTP/1.1",
        "CONNECT example.test:0 HTTP/1.1",
        "CONNECT example.test:65536 HTTP/1.1",
        "CONNECT :443 HTTP/1.1",
        "CONNECT user@example.test:443 HTTP/1.1",
        "CONNECT [fe80::1%25eth0]:443 HTTP/1.1",
        "CONNECT [example.test]:443 HTTP/1.1",
        "CONNECT example.test:443/path HTTP/1.1",
        "GET http:// HTTP/1.1",
        "GET http:///path HTTP/1.1",
        "GET http://user:pass@example.test/ HTTP/1.1",
        "GET http://@example.test/ HTTP/1.1",
        "GET http://example.test:/ HTTP/1.1",
        "GET http://example.test:0/ HTTP/1.1",
        "GET http://example.test:99999/ HTTP/1.1",
        "GET http://example.test:8a/ HTTP/1.1",
        "GET http://[fe80::1%25eth0]/ HTTP/1.1",
        "GET http://[::1/ HTTP/1.1",
        "GET http://example.test\\@evil.test/ HTTP/1.1",
    ],
)
async def test_bad_request_line(proxy: EgressProxy, net: Net, line: str) -> None:
    assert status(await send(proxy, head(proxy, line))) == 400
    assert net.resolved == []
    assert net.connected == []


@pytest.mark.parametrize(
    "headers",
    [
        ["Content-Length: 1", "Transfer-Encoding: chunked"],
        ["Content-Length: 1", "Content-Length: 1"],
        ["Content-Length: +1"],
        ["Content-Length: 1, 1"],
        ["Transfer-Encoding: gzip"],
        ["Transfer-Encoding: gzip, chunked"],
        ["Transfer-Encoding: Chunked"],
        ["Transfer-Encoding: chunked", "Transfer-Encoding: chunked"],
        ["X-A: 1", " folded"],
        ["X-A: 1", "\tfolded"],
        ["X-A: a\rb"],
        ["X-A: a\nContent-Length: 5"],
        ["X-A: a\x00b"],
        ["X-\xe9: 1"],
        ["Bad Name: 1"],
        ["Content-Length : 1"],
        ["no-colon"],
    ],
)
async def test_smuggling_headers(proxy: EgressProxy, net: Net, headers: list[str]) -> None:
    assert await get(proxy, "http://example.test/", *headers) == 400
    assert net.connected == []


async def test_request_line_limit(proxy: EgressProxy) -> None:
    assert await get(proxy, "http://example.test/" + "a" * 8192) == 400


@pytest.mark.parametrize(
    "headers",
    [["X-A: " + "a" * 66000], [f"X-{n}: " + "a" * 1000 for n in range(70)], [f"X-{n}: 1" for n in range(100)]],
    ids=["one-huge", "many-large", "too-many-lines"],
)
async def test_header_limits(proxy: EgressProxy, net: Net, headers: list[str]) -> None:
    assert await get(proxy, "http://example.test/", *headers) == 400
    assert net.connected == []


async def test_exactly_100_header_lines_is_accepted(proxy: EgressProxy) -> None:
    # head() adds the authorisation line.
    assert await get(proxy, "http://example.test/", *[f"X-{n}: 1" for n in range(99)]) == 200


async def test_declared_body_too_large(proxy: EgressProxy, net: Net) -> None:
    line = "POST http://example.test/ HTTP/1.1"
    assert status(await send(proxy, head(proxy, line, f"Content-Length: {64 * 1024 * 1024 + 1}"))) == 413
    assert net.connected == []
    assert proxy.recent_refusal("example.test", 80) == "body-too-large"


async def test_chunked_body_over_64_mib(proxy: EgressProxy, net: Net) -> None:
    net.serve = echo_nothing
    request = head(proxy, "POST http://example.test/ HTTP/1.1", "Transfer-Encoding: chunked")
    assert status(await send(proxy, request + b"4000001\r\n")) == 413


async def echo_nothing(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read()


async def test_chunked_cap_is_cumulative(proxy: EgressProxy, net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "MAX_BODY", 8)
    net.serve = echo_nothing
    request = head(proxy, "POST http://example.test/ HTTP/1.1", "Transfer-Encoding: chunked")
    assert status(await send(proxy, request + b"5\r\nabcde\r\n5\r\nfghij\r\n0\r\n\r\n")) == 413


async def test_bad_chunk_size(proxy: EgressProxy, net: Net) -> None:
    net.serve = echo_nothing
    request = head(proxy, "POST http://example.test/ HTTP/1.1", "Transfer-Encoding: chunked")
    assert status(await send(proxy, request + b"-1\r\n")) == 400


async def test_chunked_request_is_reencoded(proxy: EgressProxy, net: Net) -> None:
    received = bytearray()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.extend(await reader.readuntil(b"0\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;x=y\r\nok\r\n0\r\nX-T: 1\r\n\r\n")
        await reader.read()  # stay open: the proxy must find the end of the response itself

    net.serve = serve
    request = head(proxy, "POST http://example.test/ HTTP/1.1", "Transfer-Encoding: chunked")
    response = await send(proxy, request + b"3;ext=1\r\nabc\r\n0\r\nX-Trailer: 1\r\n\r\n")
    assert b"Transfer-Encoding: chunked\r\n" in received
    assert received.endswith(b"\r\n\r\n3\r\nabc\r\n0\r\n\r\n")
    assert response.endswith(b"\r\n\r\n2\r\nok\r\n0\r\n\r\n")


async def test_head_timeout(proxy: EgressProxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "HEAD_TIMEOUT", 0.2)
    assert status(await send(proxy, b"GET http://exam")) == 400
    assert await send(proxy, b"") == b""  # unused preconnect: closed silently


async def test_idle_timeout(proxy: EgressProxy, net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "IDLE_TIMEOUT", 0.2)
    net.serve = echo
    response = await send(proxy, head(proxy, "CONNECT example.test:443 HTTP/1.1"))
    assert response == b"HTTP/1.1 200 Connection Established\r\n\r\n"


async def test_connection_cap(proxy: EgressProxy, monkeypatch: pytest.MonkeyPatch) -> None:
    assert egress.MAX_CLIENTS == 64
    monkeypatch.setattr(egress, "MAX_CLIENTS", 2)
    held = [await dial(proxy, b"") for _ in range(2)]
    reader, writer = await dial(proxy, b"")
    async with asyncio.timeout(2):
        assert await reader.read() == b""
    for _, held_writer in held:
        assert not held_writer.is_closing()
        held_writer.close()
    writer.close()
    async with asyncio.timeout(2):
        while proxy._tasks:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    assert await get(proxy, "http://example.test/") == 200


async def test_stop_closes_open_connections(proxy: EgressProxy) -> None:
    reader, writer = await dial(proxy, b"GET ")
    await asyncio.sleep(0.05)
    async with asyncio.timeout(2):
        await proxy.stop()
        with suppress(ConnectionResetError):
            assert await reader.read() == b""
    writer.close()


DENIED_ANSWERS = [
    "127.0.0.1",
    "10.0.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "192.0.2.1",
    "224.0.0.1",
    "::1",
    "fd00::1",
    "fe80::1",
    "2001:db8::1",
    "ff02::1",
    "::7f00:1",
    "::a00:1",
    "64:ff9b:1:7f00:0:100::",
    "64:ff9b:1:a00:0:100::",
    *[address for address, _ in EMBEDDED_DENIED],
]


@pytest.mark.parametrize("address", DENIED_ANSWERS)
async def test_denied_answers(proxy: EgressProxy, net: Net, address: str) -> None:
    net.answers["bad.test"] = [address]
    response = await send(proxy, head(proxy, "GET http://bad.test/secret?token=hunter2 HTTP/1.1"))
    assert status(response) == 403
    assert b"hunter2" not in response
    assert await tunnel_status(proxy, "bad.test:443") == 403
    assert net.connected == []


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "127.1", "0177.0.0.1", "[::1]", "[::ffff:127.0.0.1]"])
async def test_odd_literals_never_resolve(net: Net, host: str) -> None:
    async def fail(_host: str, _port: int) -> list[tuple[IPv4Address | IPv6Address, int]]:
        raise AssertionError("resolver called")

    proxy = EgressProxy(allowlist=set, resolver=fail, connector=net.connect)
    await proxy.start()
    try:
        assert await tunnel_status(proxy, f"{host}:80") == 403
        assert await get(proxy, f"http://{host}/") == 403
    finally:
        await proxy.stop()
    assert net.connected == []


async def test_mixed_answers_refuse_everything(proxy: EgressProxy, net: Net) -> None:
    net.answers["mixed.test"] = [PUBLIC, "10.0.0.1"]
    assert await get(proxy, "http://mixed.test/") == 403
    assert await tunnel_status(proxy, "mixed.test:443") == 403
    assert net.connected == []


async def test_rebinding_resolves_once(net: Net) -> None:
    calls = 0

    async def rebind(_host: str, port: int) -> list[tuple[IPv4Address | IPv6Address, int]]:
        nonlocal calls
        calls += 1
        return [(ip_address(PUBLIC if calls == 1 else "127.0.0.1"), port)]

    proxy = EgressProxy(allowlist=set, resolver=rebind, connector=net.connect)
    await proxy.start()
    try:
        assert await get(proxy, "http://rebind.test/") == 200
    finally:
        await proxy.stop()
    assert calls == 1
    assert net.connected == [(PUBLIC, 80)]


async def test_local_addrs_are_refused(net: Net) -> None:
    proxy = EgressProxy(allowlist=set, local_addrs=[IPv4Address(PUBLIC)], resolver=net.resolve, connector=net.connect)
    await proxy.start()
    try:
        assert await get(proxy, "http://example.test/") == 403
    finally:
        await proxy.stop()


async def test_connect_failures_try_next_checked_answer(net: Net) -> None:
    tried: list[str] = []

    async def flaky(ip: IPv4Address | IPv6Address, port: int) -> Streams:
        tried.append(str(ip))
        if len(tried) == 1:
            raise ConnectionRefusedError
        return await net.connect(ip, port)

    net.answers["two.test"] = ["8.8.8.8", "8.8.4.4"]
    proxy = EgressProxy(allowlist=set, resolver=net.resolve, connector=flaky)
    await proxy.start()
    try:
        assert await get(proxy, "http://two.test/") == 200
    finally:
        await proxy.stop()
    assert tried == ["8.8.8.8", "8.8.4.4"]
    assert net.resolved == ["two.test"]


@pytest.mark.parametrize("answers", [[], None])
async def test_resolution_failure(proxy: EgressProxy, net: Net, answers: list[str] | None) -> None:
    async def broken(_host: str, _port: int) -> list[tuple[IPv4Address | IPv6Address, int]]:
        if answers is None:
            raise socket.gaierror
        return []

    proxy._resolver = broken
    assert await get(proxy, "http://gone.test/") == 502
    assert net.connected == []


async def test_forwarding_rewrites_request_and_response(proxy: EgressProxy, net: Net) -> None:
    net.response = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nKeep-Alive: timeout=5\r\nConnection: keep-alive\r\n"
        b"Proxy-Authenticate: Basic\r\nX-Kept: yes\r\n\r\nok"
    )
    response = await send(
        proxy,
        head(
            proxy,
            "GET http://example.test:8080?q=1&r=/x HTTP/1.1",
            "Host: evil.test",
            "Connection: keep-alive",
            "Keep-Alive: 300",
            "Proxy-Connection: keep-alive",
            "Proxy-Other: 1",
            "TE: trailers",
            "Trailer: X-A",
            "Accept: */*",
        ),
    )
    assert net.heads == [
        b"GET /?q=1&r=/x HTTP/1.1\r\nHost: example.test:8080\r\nAccept: */*\r\nConnection: close\r\n\r\n"
    ]
    assert response == b"HTTP/1.1 200 OK\r\nX-Kept: yes\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    assert net.connected == [(PUBLIC, 8080)]


async def test_ipv6_literal_host_header(proxy: EgressProxy, net: Net) -> None:
    assert await get(proxy, "http://[2606:4700:4700::1111]/a") == 200
    assert net.heads[0].startswith(b"GET /a HTTP/1.1\r\nHost: [2606:4700:4700::1111]\r\n")


async def test_close_delimited_response(proxy: EgressProxy, net: Net) -> None:
    net.response = b"HTTP/1.1 200 OK\r\n\r\nuntil close"
    response = await send(proxy, head(proxy, "GET http://example.test/ HTTP/1.1"))
    assert response.endswith(b"Connection: close\r\n\r\nuntil close")


@pytest.mark.parametrize(
    "response",
    [
        b"garbage\r\n\r\n",
        b"HTTP/1.1 407 No\r\n\r\n",
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nab",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\n",
        b"",
    ],
)
async def test_bad_upstream_response(proxy: EgressProxy, net: Net, response: bytes) -> None:
    net.response = response
    assert await get(proxy, "http://example.test/") == 502


async def test_expect_continue(proxy: EgressProxy, net: Net) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        net.heads.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        assert await reader.readexactly(4) == b"body"
        writer.write(OK)

    net.serve = serve
    line = "PUT http://example.test/ HTTP/1.1"
    reader, writer = await dial(proxy, head(proxy, line, "Content-Length: 4", "Expect: 100-continue"))
    async with asyncio.timeout(5):
        assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 100 Continue\r\n\r\n"
        writer.write(b"body")
        assert (await reader.read()).endswith(b"\r\n\r\nok")
    writer.close()
    assert b"Expect: 100-continue\r\n" in net.heads[0]


async def test_half_close(proxy: EgressProxy, net: Net) -> None:
    upstream: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream.append(await reader.read())  # returns only after the write side is shut down
        writer.write(b"HTTP/1.1 200 OK\r\n\r\nfull response")

    net.serve = serve
    request = head(proxy, "POST http://example.test/ HTTP/1.1", "Content-Length: 4")
    reader, writer = await dial(proxy, request + b"body")
    writer.write_eof()
    async with asyncio.timeout(5):
        assert (await reader.read()).endswith(b"\r\n\r\nfull response")
    writer.close()
    assert upstream[0].endswith(b"\r\n\r\nbody")


async def test_pipelined_request_is_not_forwarded(proxy: EgressProxy, net: Net) -> None:
    upstream: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(OK)
        await writer.drain()
        upstream.append(await reader.read())

    net.serve = serve
    request = head(proxy, "GET http://example.test/ HTTP/1.1")
    response = await send(proxy, request + head(proxy, "GET http://example.test/second HTTP/1.1"))
    assert response.count(b"HTTP/1.1 200") == 1
    async with asyncio.timeout(2):
        while len(upstream) < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    assert upstream[1] == b""


# --- allowlisted private destinations ---------------------------------------------------------

PRIVATE_URL = "http://127.0.0.1:3000/"
NAVIGATE = ("Sec-Fetch-Mode: navigate", "Sec-Fetch-Dest: document")


@pytest.fixture
def private(net: Net) -> Net:
    net.allowlist = {("127.0.0.1", 3000), ("192.168.1.5", 80), ("::1", 3000)}
    return net


async def test_allowlist_needs_proof(proxy: EgressProxy, private: Net) -> None:
    assert await get(proxy, PRIVATE_URL) == 403
    assert private.connected == []
    assert proxy.recent_refusal("127.0.0.1", 3000) == "private-gate"


async def test_allowlist_is_exact(proxy: EgressProxy, private: Net) -> None:
    for url in ("http://127.0.0.1:3001/", "http://127.0.0.2:3000/", "http://192.168.1.6/"):
        assert await get(proxy, url, "Sec-Fetch-Site: same-origin") == 403
    assert private.connected == []


async def test_navigation_token_is_one_shot(proxy: EgressProxy, private: Net) -> None:
    proxy.register_navigation("127.0.0.1", 3000)
    assert await get(proxy, PRIVATE_URL, *NAVIGATE) == 200
    assert await get(proxy, PRIVATE_URL, *NAVIGATE) == 403
    assert private.connected == [("127.0.0.1", 3000)]


async def test_navigation_token_needs_navigation_headers(proxy: EgressProxy, private: Net) -> None:
    proxy.register_navigation("127.0.0.1", 3000)
    assert await get(proxy, PRIVATE_URL) == 403
    assert await get(proxy, PRIVATE_URL, "Sec-Fetch-Mode: navigate", "Sec-Fetch-Dest: iframe") == 403
    assert await get(proxy, PRIVATE_URL, "Sec-Fetch-Mode: no-cors", "Sec-Fetch-Dest: document") == 403
    assert await get(proxy, PRIVATE_URL, *NAVIGATE) == 200  # not consumed by the failures


async def test_navigation_token_is_exact_and_expires(
    proxy: EgressProxy, private: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy.register_navigation("192.168.1.5", 80)
    assert await get(proxy, PRIVATE_URL, *NAVIGATE) == 403
    assert egress.NAVIGATION_TTL == 10
    monkeypatch.setattr(egress, "NAVIGATION_TTL", -1.0)
    proxy.register_navigation("127.0.0.1", 3000)
    assert await get(proxy, PRIVATE_URL, *NAVIGATE) == 403
    assert private.connected == []


@pytest.mark.parametrize(
    "headers",
    [
        ["Origin: http://127.0.0.1:3000"],
        ["Origin: http://192.168.1.5"],
        ["Origin: http://[::1]:3000"],
        ["Referer: http://127.0.0.1:3000/page?q=1"],
        ["Sec-Fetch-Site: same-origin"],
    ],
)
async def test_same_origin_proof(proxy: EgressProxy, private: Net, headers: list[str]) -> None:
    assert await get(proxy, PRIVATE_URL, *headers) == 200
    assert private.connected == [("127.0.0.1", 3000)]


@pytest.mark.parametrize(
    "headers",
    [
        ["Origin: http://evil.test", "Sec-Fetch-Site: cross-site"],
        ["Origin: http://127.0.0.1:3001"],
        ["Origin: null", "Referer: http://127.0.0.1:3000/"],
        ["Origin: http://evil.test", "Referer: http://127.0.0.1:3000/"],
        ["Origin: http://127.0.0.1:3000", "Origin: http://evil.test"],
        ["Origin: http://127.0.0.1:3000@evil.test"],
        ["Origin: file://127.0.0.1:3000"],
        ["Referer: http://evil.test/"],
        ["Sec-Fetch-Site: cross-site", *NAVIGATE],  # noopener popup
        ["Sec-Fetch-Site: none", *NAVIGATE],
        ["Sec-Fetch-Site: same-site"],
    ],
)
async def test_foreign_requests_to_private(proxy: EgressProxy, private: Net, headers: list[str]) -> None:
    assert await get(proxy, PRIVATE_URL, *headers) == 403
    assert private.connected == []


async def test_name_resolving_to_allowlisted_private_is_gated(proxy: EgressProxy, private: Net) -> None:
    private.answers["rebound.test"] = ["127.0.0.1"]
    assert await get(proxy, "http://rebound.test:3000/", "Origin: http://rebound.test:3000") == 403
    assert private.connected == []


async def test_proxy_never_connects_to_itself(proxy: EgressProxy, net: Net) -> None:
    hosts = ["127.0.0.1", "[::ffff:127.0.0.1]", "0.0.0.0"]  # noqa: S104
    net.allowlist = {("127.0.0.1", proxy.port), ("::ffff:127.0.0.1", proxy.port), ("0.0.0.0", proxy.port)}  # noqa: S104
    for host in hosts:
        proxy.register_navigation(host.strip("[]"), proxy.port)
        proxy.allowed_origins.add(f"http://{host}:{proxy.port}")
        assert await get(proxy, f"http://{host}:{proxy.port}/", "Sec-Fetch-Site: same-origin", *NAVIGATE) == 403
        assert await tunnel_status(proxy, f"{host}:{proxy.port}") == 403
    assert proxy.recent_refusal("127.0.0.1", proxy.port) == "proxy-self"
    assert net.connected == []


async def test_connect_to_private_with_token(proxy: EgressProxy, private: Net) -> None:
    private.serve = echo
    assert await tunnel_status(proxy, "127.0.0.1:3000") == 403
    proxy.register_navigation("127.0.0.1", 3000)
    assert await tunnel_status(proxy, "127.0.0.1:3000") == 200
    assert await tunnel_status(proxy, "127.0.0.1:3000") == 403


@pytest.mark.parametrize(
    ("origin", "authority"),
    [
        ("https://127.0.0.1:3000", "127.0.0.1:3000"),
        ("http://127.0.0.1:3000", "127.0.0.1:3000"),
        ("https://[::1]:3000", "[::1]:3000"),
    ],
)
async def test_connect_to_private_with_active_origin(
    proxy: EgressProxy, private: Net, origin: str, authority: str
) -> None:
    private.serve = echo
    proxy.allowed_origins.add(origin)
    assert await tunnel_status(proxy, authority) == 200
    proxy.allowed_origins.clear()
    assert await tunnel_status(proxy, authority) == 403


async def test_active_origin_does_not_override_allowlist(proxy: EgressProxy, net: Net) -> None:
    proxy.allowed_origins.add("http://127.0.0.1:3000")
    assert await tunnel_status(proxy, "127.0.0.1:3000") == 403


async def test_defaults_resolve_and_connect_locally(net: Net) -> None:
    proxy = EgressProxy(allowlist=lambda: net.allowlist)
    await proxy.start()
    try:
        assert await get(proxy, f"http://localhost:{net.upstream_port}/") == 403
        net.allowlist = {("127.0.0.1", net.upstream_port)}
        assert await get(proxy, f"http://127.0.0.1:{net.upstream_port}/", "Sec-Fetch-Site: same-origin") == 200
    finally:
        await proxy.stop()


# --- strict port mode ----------------------------------------------------------------------------


@pytest.fixture
async def strict_proxy(net: Net, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[EgressProxy]:
    monkeypatch.setattr(egress, "LINGER_TIMEOUT", 0.1)
    instance = EgressProxy(
        allowlist=lambda: net.allowlist, resolver=net.resolve, connector=net.connect, strict=lambda: True
    )
    await instance.start()
    yield instance
    await instance.stop()


async def test_strict_refuses_global_nonstandard_port(strict_proxy: EgressProxy, net: Net) -> None:
    assert await get(strict_proxy, "http://example.test:8080/") == 403
    assert strict_proxy.recent_refusal("example.test", 8080) == "strict-port"
    assert net.connected == []


async def test_strict_allows_global_standard_ports(strict_proxy: EgressProxy, net: Net) -> None:
    assert await get(strict_proxy, "http://example.test/") == 200  # port 80
    net.serve = echo
    assert await tunnel_status(strict_proxy, "example.test:443") == 200


async def test_strict_allowlist_overrides(strict_proxy: EgressProxy, net: Net) -> None:
    net.allowlist = {(PUBLIC, 8080)}
    assert await get(strict_proxy, "http://example.test:8080/") == 200


async def test_standard_allows_nonstandard_port(proxy: EgressProxy, net: Net) -> None:
    assert await get(proxy, "http://example.test:8080/") == 200


async def test_strict_callable_exception_fails_closed(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "LINGER_TIMEOUT", 0.1)
    proxy = EgressProxy(
        allowlist=lambda: net.allowlist,
        resolver=net.resolve,
        connector=net.connect,
        strict=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    await proxy.start()
    try:
        assert await get(proxy, "http://example.test:8080/") == 403
        assert proxy.recent_refusal("example.test", 8080) == "strict-port"
    finally:
        await proxy.stop()
    assert net.connected == []


# --- websockets -------------------------------------------------------------------------------

HANDSHAKE = ("Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Key: a2V5", "Sec-WebSocket-Version: 13")


async def websocket_upstream(net: Net, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    net.heads.append(await reader.readuntil(b"\r\n\r\n"))
    writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
    await echo(reader, writer)


async def websocket(proxy: EgressProxy, url: str, *headers: str) -> int:
    reader, writer = await dial(proxy, head(proxy, f"GET {url} HTTP/1.1", *HANDSHAKE, *headers))
    try:
        async with asyncio.timeout(5):
            response = await reader.readuntil(b"\r\n\r\n")
            if status(response) == 101:
                assert b"Upgrade: websocket\r\n" in response
                assert b"Connection: Upgrade\r\n" in response
                writer.write(b"frame")
                assert await reader.readexactly(5) == b"frame"
            return status(response)
    finally:
        writer.close()


async def test_public_websocket(proxy: EgressProxy, net: Net) -> None:
    net.serve = lambda reader, writer: websocket_upstream(net, reader, writer)
    assert await websocket(proxy, "http://example.test/ws", "Origin: http://example.test") == 101
    assert b"Connection: Upgrade\r\nUpgrade: websocket\r\n" in net.heads[0]
    assert b"Sec-WebSocket-Key: a2V5\r\n" in net.heads[0]
    assert b"Proxy-Authorization" not in net.heads[0]


async def test_private_websocket_gate(proxy: EgressProxy, private: Net) -> None:
    private.serve = lambda reader, writer: websocket_upstream(private, reader, writer)
    url = "http://127.0.0.1:3000/ws"
    assert await websocket(proxy, url, "Origin: http://evil.test") == 403
    assert private.connected == []
    assert await websocket(proxy, url, "Origin: http://127.0.0.1:3000") == 101


@pytest.mark.parametrize(
    "line_and_headers",
    [
        ("GET", ["Upgrade: h2c"]),
        ("GET", ["Upgrade: websocket, h2c"]),
        ("GET", ["Upgrade: websocket", "Upgrade: h2c"]),
        ("POST", ["Upgrade: websocket"]),
        ("GET", ["Upgrade: websocket", "Content-Length: 4"]),
    ],
)
async def test_other_upgrades(proxy: EgressProxy, net: Net, line_and_headers: tuple[str, list[str]]) -> None:
    method, headers = line_and_headers
    request = head(proxy, f"{method} http://example.test/ HTTP/1.1", *headers)
    assert status(await send(proxy, request)) == 400
    assert proxy.recent_refusal("example.test", 80) == "unsupported-upgrade"
    assert net.connected == []


# --- refusal records --------------------------------------------------------------------------


async def test_refusal_record_and_log(proxy: EgressProxy, net: Net, caplog: pytest.LogCaptureFixture) -> None:
    net.answers["Bad.test"] = ["10.0.0.1"]
    assert proxy.recent_refusal("bad.test", 80) is None
    with caplog.at_level(logging.WARNING, logger="roamr_mcp.egress"):
        assert await get(proxy, "http://Bad.test/path?token=hunter2", "Cookie: sid=abc") == 403
    assert proxy.recent_refusal("bad.test", 80) == "private"
    assert proxy.recent_refusal("bad.test", 443) is None
    assert [record.getMessage() for record in caplog.records] == ["egress refused Bad.test:80: private"]


async def test_refusal_ring_is_bounded(proxy: EgressProxy) -> None:
    for port in range(1, egress.MAX_REFUSALS + 2):
        proxy._refuse(egress._Request("GET", "h.test", port, "/", [], None, False, False), "private")
    assert len(proxy._refusals) == 256
    assert proxy.recent_refusal("h.test", 1) is None
    assert proxy.recent_refusal("h.test", 257) == "private"


async def test_recent_refusal_ignores_refusals_before_since(proxy: EgressProxy) -> None:
    proxy._refuse(egress._Request("GET", "h.test", 80, "/", [], None, False, False), "private")
    recorded = proxy._refusals[-1][0]
    assert proxy.recent_refusal("h.test", 80) == "private"
    assert proxy.recent_refusal("h.test", 80, since=recorded) == "private"
    assert proxy.recent_refusal("h.test", 80, since=recorded + 1) is None


# --- hosts that must never reach the resolver --------------------------------------------------


async def _must_not_resolve(_host: str, _port: int) -> list[tuple[IPv4Address | IPv6Address, int]]:
    raise AssertionError("resolver called")


@pytest.mark.parametrize(
    "line",
    [
        "CONNECT [fe80::1%25eth0]:80 HTTP/1.1",
        "CONNECT exa mple.com:80 HTTP/1.1",
        "GET http://exa mple.com/ HTTP/1.1",
    ],
)
async def test_zone_id_and_space_hosts(proxy: EgressProxy, net: Net, line: str) -> None:
    proxy._resolver = _must_not_resolve
    assert status(await send(proxy, head(proxy, line))) == 400
    assert net.connected == []


def _reject_literal(_host: str) -> None:
    raise ValueError("invalid host")


async def test_literal_parser_error_is_400(proxy: EgressProxy, net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "parse_literal_host", _reject_literal)
    proxy._resolver = _must_not_resolve
    assert await get(proxy, "http://example.test/") == 400
    assert await tunnel_status(proxy, "example.test:443") == 400
    assert net.connected == []


async def test_literal_parser_error_in_origin_is_refused(
    proxy: EgressProxy, private: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    def parse(host: str) -> IPv4Address | IPv6Address | None:
        if " " in host or "%" in host:
            raise ValueError("invalid host")
        return parse_literal_host(host)

    monkeypatch.setattr(egress, "parse_literal_host", parse)
    for origin in ("http://a b:3000", "http://[fe80::1%25eth0]:3000"):
        assert await get(proxy, PRIVATE_URL, f"Origin: {origin}") == 403
    assert private.connected == []
