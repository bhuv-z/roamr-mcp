"""Egress address policy and the loopback proxy that enforces it.

``classify`` and ``parse_literal_host`` are pure and synchronous: no I/O and no resolver
calls. ``EgressProxy`` is a plain HTTP forwarding / CONNECT proxy (not a TLS MITM). It
resolves a name once, classifies every answer and connects to those checked addresses.

Deny-table rows and the reason ``classify`` reports for each:

- ``unspecified``: 0.0.0.0/8, ::/128
- ``loopback``: 127.0.0.0/8, ::1/128
- ``private``: 10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12, 192.168.0.0/16, fc00::/7, fec0::/10
- ``link-local``: 169.254.0.0/16, fe80::/10
- ``documentation``: 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24, 2001:db8::/32, 3fff::/20
- ``reserved``: 192.0.0.0/24, 192.88.99.0/24, 198.18.0.0/15, 240.0.0.0/4, 255.255.255.255/32,
  5f00::/16
- ``multicast``: 224.0.0.0/4, ff00::/8
- ``discard``: 100::/64
- ``translated``: ::ffff:0:0:0/96
- ``nat64-local-use``: 64:ff9b:1::/48
- ``compat``: ::/96 (``::`` and ``::1`` keep their own reasons)

Other reasons: ``local-interface`` (one of ``local_addrs``), ``non-global`` (in no
row, but not globally reachable), ``embedded-<reason>`` (the IPv4 carried inside an
IPv6 address is itself denied) and ``strict-port`` (strict mode: a global destination
on a port other than 80 or 443, unless its ``(ip, port)`` is allowlisted).

An exact allowlisted ``(ip, port)`` overrides a deny, but the request must also show that
it was meant for that destination: a one-shot navigation token, an allowlisted ``Origin``
or ``Referer``, or ``Sec-Fetch-Site: same-origin`` (CONNECT: token or ``allowed_origins``,
written as ``scheme://ip:port`` with the port always present, IPv6 in brackets).

Residual risks and limits:

- CONNECT hides the request headers. While an origin is in ``allowed_origins``, ANY page in
  the browser can open a tunnel to it (https, wss, and ws, which browsers also tunnel).
- A navigation token is not tied to a requester: the first matching request consumes it.
- Any allowlisted origin may reach any other allowlisted destination.
- Browsers send ``Sec-Fetch-*`` only to potentially trustworthy URLs, so a plain-http
  navigation to a non-loopback private address never satisfies the token rule (refused).
- A connection with no bytes read for ``IDLE_TIMEOUT`` is closed, quiet WebSockets included.
"""

import asyncio
import base64
import hmac
import logging
import re
import secrets
import socket
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from urllib.parse import urlsplit

_V4_RULES = tuple(
    (IPv4Network(network), reason)
    for network, reason in (
        ("0.0.0.0/8", "unspecified"),
        ("10.0.0.0/8", "private"),
        ("100.64.0.0/10", "private"),
        ("127.0.0.0/8", "loopback"),
        ("169.254.0.0/16", "link-local"),
        ("172.16.0.0/12", "private"),
        ("192.0.0.0/24", "reserved"),
        ("192.0.2.0/24", "documentation"),
        ("192.88.99.0/24", "reserved"),
        ("192.168.0.0/16", "private"),
        ("198.18.0.0/15", "reserved"),
        ("198.51.100.0/24", "documentation"),
        ("203.0.113.0/24", "documentation"),
        ("224.0.0.0/4", "multicast"),
        ("240.0.0.0/4", "reserved"),
        ("255.255.255.255/32", "reserved"),
    )
)
_V6_RULES = tuple(
    (IPv6Network(network), reason)
    for network, reason in (
        ("::/128", "unspecified"),
        ("::1/128", "loopback"),
        ("::/96", "compat"),  # after ::/128 and ::1/128, which it contains
        ("::ffff:0:0:0/96", "translated"),
        ("64:ff9b:1::/48", "nat64-local-use"),
        ("100::/64", "discard"),
        ("2001:db8::/32", "documentation"),
        ("3fff::/20", "documentation"),
        ("5f00::/16", "reserved"),
        ("fc00::/7", "private"),
        ("fe80::/10", "link-local"),
        ("fec0::/10", "private"),
        ("ff00::/8", "multicast"),
    )
)

DENY_V4 = tuple(network for network, _ in _V4_RULES)
DENY_V6 = tuple(network for network, _ in _V6_RULES)

_NAT64_WELL_KNOWN = IPv6Network("64:ff9b::/96")


def _embedded_ipv4(ip: IPv6Address) -> list[IPv4Address]:
    """Return every IPv4 address embedded in ``ip``; one address can carry several."""
    found: list[IPv4Address] = []
    if ip.ipv4_mapped is not None:
        found.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        found.append(ip.sixtofour)
    if ip.teredo is not None:
        found.append(ip.teredo[1])  # the client, already de-obfuscated
    if ip in _NAT64_WELL_KNOWN:
        found.append(IPv4Address(int(ip) & 0xFFFFFFFF))
    value = int(ip)
    # ISATAP interface ID: 0000:5efe or 0200:5efe followed by the IPv4 address.
    if (value >> 48) & 0xFFFF in (0x0000, 0x0200) and (value >> 32) & 0xFFFF == 0x5EFE:
        found.append(IPv4Address(value & 0xFFFFFFFF))
    return found


def classify(
    ip: IPv4Address | IPv6Address, *, local_addrs: Iterable[IPv4Address | IPv6Address] = ()
) -> tuple[bool, str]:
    """Return ``(allowed, reason)``; ``reason`` is empty when allowed."""
    local = tuple(local_addrs)
    for network, reason in _V4_RULES if isinstance(ip, IPv4Address) else _V6_RULES:
        if ip in network:
            return False, reason
    if isinstance(ip, IPv6Address):
        for inner in _embedded_ipv4(ip):
            allowed, reason = classify(inner, local_addrs=local)
            if not allowed:
                return False, f"embedded-{reason}"
    # Compare numerically so that an IPv6 zone id cannot hide a match.
    if any((ip.version, int(ip)) == (own.version, int(own)) for own in local):
        return False, "local-interface"
    # 6to4 and Teredo are never "global" themselves; the embedded IPv4s decide.
    tunnelled = isinstance(ip, IPv6Address) and (ip.sixtofour is not None or ip.teredo is not None)
    if not tunnelled and not ip.is_global:
        return False, "non-global"
    return True, ""


def parse_literal_host(host: str) -> IPv4Address | IPv6Address | None:
    """Return the address if ``host`` is an IP literal, else None (a name to resolve).

    IPv6 brackets must already be stripped. Legacy IPv4 forms are canonicalised.
    Raise ``ValueError`` for a host that must be neither used nor resolved: one with a
    zone id (``%``), whitespace or a control character.
    """
    # inet_aton ignores anything after whitespace, so this must be checked first.
    if any(char == "%" or char.isspace() or char < " " or char == "\x7f" for char in host):
        raise ValueError("invalid host")
    try:
        return ip_address(host)
    except ValueError:
        pass
    try:
        return IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):  # ValueError: embedded null or unencodable character
        return None


MAX_CLIENTS = 64
MAX_REQUEST_LINE = 8192
MAX_HEADER_BYTES = 65536
MAX_HEADER_LINES = 100
MAX_RESPONSE_HEADER_BYTES = 262144
MAX_RESPONSE_HEADER_LINES = 1000
MAX_BODY = 64 * 1024 * 1024
MAX_ANSWERS = 32
MAX_REFUSALS = 256
HEAD_TIMEOUT = 10.0
IDLE_TIMEOUT = 60.0
RESOLVE_TIMEOUT = 5.0
CONNECT_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0
LINGER_TIMEOUT = 1.0
NAVIGATION_TTL = 10.0
_BLOCK = 65536

type _Address = IPv4Address | IPv6Address
type _Headers = list[tuple[str, str]]
type Resolver = Callable[[str, int], Awaitable[list[tuple[_Address, int]]]]
type Connector = Callable[[_Address, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

_LOG = logging.getLogger(__name__)
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authorization", "proxy-connection", "te", "trailer"}
    | {"transfer-encoding", "upgrade"}
)
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_BAD_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_REQUEST_LINE = re.compile(rb"([A-Z]+) ([\x21-\x7e]+) HTTP/1\.1")
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] ([1-9][0-9]{2})((?: [^\x00\r\n]*)?)")
_AUTHORITY = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._\-]+)(?::([0-9]{0,5}))?")
_DIGITS = re.compile(r"[0-9]{1,18}")
_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")
_STATUS_TEXT = {
    400: "Bad Request",
    403: "Forbidden",
    407: "Proxy Authentication Required",
    413: "Content Too Large",
    502: "Bad Gateway",
}


class _BadMessage(Exception):
    """Malformed or over-limit HTTP framing."""


class _TooLarge(Exception):
    """A request body above ``MAX_BODY``."""


class _Reject(Exception):
    """Answer the client with an error status and close."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def _ignore() -> None:
    pass


class _Stream:
    """A buffered reader that reports every successful read (for the idle timeout)."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self._buffer = bytearray()
        self.received = False
        self.on_read: Callable[[], None] = _ignore

    async def _fill(self) -> bool:
        data = await self._reader.read(_BLOCK)
        if data:
            self._buffer += data
            self.received = True
            self.on_read()
        return bool(data)

    async def read(self, size: int = _BLOCK) -> bytes:
        """Up to ``size`` bytes; empty at end of stream."""
        if not self._buffer and not await self._fill():
            return b""
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    async def line(self, limit: int) -> bytes:
        """One CRLF-terminated line of at most ``limit`` bytes, without the CRLF."""
        while (end := self._buffer.find(b"\r\n")) < 0:
            if len(self._buffer) > limit + 1:  # + 1: the CR may have arrived without its LF
                raise _BadMessage
            if not await self._fill():
                raise EOFError
        if end > limit:
            raise _BadMessage
        data = bytes(self._buffer[:end])
        del self._buffer[: end + 2]
        return data


async def _read_head(stream: _Stream, max_bytes: int, max_lines: int) -> tuple[bytes, list[bytes]]:
    first = await stream.line(MAX_REQUEST_LINE)
    lines: list[bytes] = []
    size = 0
    while line := await stream.line(max(max_bytes - size, 0)):
        size += len(line) + 2
        if size > max_bytes or len(lines) >= max_lines:
            raise _BadMessage
        lines.append(line)
    return first, lines


def _parse_headers(lines: list[bytes]) -> _Headers:
    headers: _Headers = []
    for raw in lines:
        # An obs-fold line starts with a space or tab, which no header name may contain.
        name, colon, value = raw.decode("latin-1").partition(":")
        if not colon or not _HEADER_NAME.fullmatch(name) or _BAD_VALUE.search(value):
            raise _BadMessage
        headers.append((name, value.strip(" \t")))
    return headers


def _values(headers: _Headers, name: str) -> list[str]:
    return [value for key, value in headers if key.lower() == name]


def _single(headers: _Headers, name: str) -> str | None:
    """The value of a header that appears exactly once, else None."""
    values = _values(headers, name)
    return values[0] if len(values) == 1 else None


def _end_to_end(headers: _Headers, *, drop: tuple[str, ...] = ()) -> _Headers:
    return [
        (name, value)
        for name, value in headers
        if (key := name.lower()) not in _HOP_BY_HOP and not key.startswith("proxy-") and key not in drop
    ]


def _serialise(first: str, headers: _Headers) -> bytes:
    return "".join([f"{first}\r\n", *(f"{name}: {value}\r\n" for name, value in headers), "\r\n"]).encode("latin-1")


@dataclass(frozen=True)
class _Request:
    method: str
    host: str  # without IPv6 brackets
    port: int
    path: str  # origin-form; empty for CONNECT
    headers: _Headers
    content_length: int | None
    chunked: bool
    websocket: bool

    @property
    def authority(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == 80 else f"{host}:{self.port}"


def _parse_authority(authority: str, default_port: int | None) -> tuple[str, int]:
    """Split ``host[:port]``. Userinfo, zone ids and backslashes never match."""
    match = _AUTHORITY.fullmatch(authority)
    if not match:
        raise _BadMessage
    host, port_text = match.groups()
    if host.startswith("["):
        host = host[1:-1]
        try:
            IPv6Address(host)
        except ValueError:
            raise _BadMessage from None
    port = default_port if port_text is None else int(port_text or 0)
    if port is None or not 1 <= port <= 65535:
        raise _BadMessage
    return host, port


def _parse_request(first: bytes, headers: _Headers) -> _Request:
    match = _REQUEST_LINE.fullmatch(first)
    if not match:
        raise _BadMessage
    method, target = (part.decode("ascii") for part in match.groups())

    lengths = _values(headers, "content-length")
    encodings = _values(headers, "transfer-encoding")
    if len(lengths) > 1 or (lengths and encodings) or (encodings and encodings != ["chunked"]):
        raise _BadMessage
    if lengths and not _DIGITS.fullmatch(lengths[0]):
        raise _BadMessage
    content_length = int(lengths[0]) if lengths else None

    if method == "CONNECT":
        host, port = _parse_authority(target, None)
        return _Request(method, host, port, "", headers, None, False, False)

    if method not in _METHODS or target[:7].lower() != "http://" or "#" in target:
        raise _BadMessage
    authority, separator, rest = target[7:].partition("/")
    path = separator + rest
    if "?" in authority:
        authority, _, query = authority.partition("?")
        path = f"/?{query}{path}"
    host, port = _parse_authority(authority, 80)

    websocket = bool(_values(headers, "upgrade"))
    return _Request(method, host, port, path or "/", headers, content_length, bool(encodings), websocket)


def _origin_pair(value: str) -> tuple[str, int] | None:
    """``(ip, port)`` of an Origin or Referer value whose host is an IP literal."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or not parts.hostname:
        return None
    try:
        address = parse_literal_host(parts.hostname)
    except ValueError:
        return None
    if address is None:
        return None
    if port is None:
        port = 80 if parts.scheme == "http" else 443
    return str(address), port


def _unsupported_upgrade(request: _Request) -> bool:
    """Only a bodiless ``GET`` with exactly ``Upgrade: websocket`` may upgrade."""
    return (
        [value.lower() for value in _values(request.headers, "upgrade")] != ["websocket"]
        or request.method != "GET"
        or bool(request.content_length)
        or request.chunked
    )


async def _default_resolver(host: str, port: int) -> list[tuple[_Address, int]]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), RESOLVE_TIMEOUT)
    return list(dict.fromkeys((ip_address(str(info[4][0])), port) for info in infos))[:MAX_ANSWERS]


async def _default_connector(ip: _Address, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(str(ip), port)  # numeric address: no DNS lookup


async def _relay_exact(source: _Stream, sink: asyncio.StreamWriter, size: int) -> None:
    while size:
        data = await source.read(min(size, _BLOCK))
        if not data:
            raise EOFError
        sink.write(data)
        await sink.drain()
        size -= len(data)


async def _relay_chunked(source: _Stream, sink: asyncio.StreamWriter, limit: int | None) -> None:
    """Decode and re-encode a chunked body, dropping chunk extensions and trailers."""
    total = 0
    while True:
        size_text = (await source.line(MAX_REQUEST_LINE)).partition(b";")[0].strip(b" \t")
        if not _CHUNK_SIZE.fullmatch(size_text):
            raise _BadMessage
        size = int(size_text, 16)
        if not size:
            break
        total += size
        if limit is not None and total > limit:
            raise _TooLarge
        sink.write(b"%x\r\n" % size)
        await _relay_exact(source, sink, size)
        await source.line(0)
        sink.write(b"\r\n")
    trailers = 0
    while await source.line(MAX_REQUEST_LINE):
        trailers += 1
        if trailers > MAX_HEADER_LINES:
            raise _BadMessage
    sink.write(b"0\r\n\r\n")
    await sink.drain()


async def _pump(source: _Stream, sink: asyncio.StreamWriter) -> None:
    while data := await source.read():
        sink.write(data)
        await sink.drain()
    if sink.can_write_eof():
        sink.write_eof()


async def _tunnel(
    client: _Stream, client_writer: asyncio.StreamWriter, upstream: _Stream, upstream_writer: asyncio.StreamWriter
) -> None:
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(_pump(client, upstream_writer))
            group.create_task(_pump(upstream, client_writer))
    except* OSError:
        pass


@dataclass
class _Progress:
    body_done: bool = False
    responded: bool = False  # a final (or 101) response head went to the client


async def _upload(client: _Stream, sink: asyncio.StreamWriter, request: _Request, progress: _Progress) -> None:
    """Send the request body, then half-close upstream once the client half-closes."""
    try:
        if request.chunked:
            await _relay_chunked(client, sink, MAX_BODY)
        elif request.content_length:
            await _relay_exact(client, sink, request.content_length)
        progress.body_done = True
        while await client.read():
            pass  # one request per connection: anything after the body is dropped
    except EOFError:
        pass
    except OSError:
        return  # a peer went away; the response may still be readable
    with suppress(OSError):
        if sink.can_write_eof():
            sink.write_eof()


async def _download(upstream: _Stream, sink: asyncio.StreamWriter, request: _Request, progress: _Progress) -> bool:
    """Relay the response. Returns True after a 101, when the caller must tunnel."""
    while True:
        try:
            first, lines = await _read_head(upstream, MAX_RESPONSE_HEADER_BYTES, MAX_RESPONSE_HEADER_LINES)
            headers = _parse_headers(lines)
        except (_BadMessage, EOFError, OSError):
            raise _Reject(502) from None
        match = _STATUS_LINE.fullmatch(first)
        if not match:
            raise _Reject(502)
        status = int(match[1])
        status_line = f"HTTP/1.1 {status}{match[2].decode('latin-1')}"
        if status == 101:
            if not request.websocket or [v.lower() for v in _values(headers, "upgrade")] != ["websocket"]:
                raise _Reject(502)
            progress.responded = True
            upgrade = [("Connection", "Upgrade"), ("Upgrade", "websocket")]
            sink.write(_serialise(status_line, _end_to_end(headers) + upgrade))
            await sink.drain()
            return True
        if status == 407:  # only this proxy may challenge for proxy credentials
            raise _Reject(502)
        if status >= 200:
            break
        sink.write(_serialise(status_line, _end_to_end(headers)))
        await sink.drain()

    has_body = request.method != "HEAD" and status not in (204, 304)
    encodings = [value.lower() for value in _values(headers, "transfer-encoding")]
    lengths = set(_values(headers, "content-length"))
    chunked = has_body and bool(encodings)
    length: int | None = None
    if chunked and encodings != ["chunked"]:
        raise _Reject(502)
    if has_body and not chunked and lengths:
        text = lengths.pop()
        if lengths or not _DIGITS.fullmatch(text):
            raise _Reject(502)
        length = int(text)
    forwarded = _end_to_end(headers, drop=("content-length",) if has_body else ())
    if chunked:
        forwarded.append(("Transfer-Encoding", "chunked"))
    if length is not None:
        forwarded.append(("Content-Length", str(length)))
    progress.responded = True
    sink.write(_serialise(status_line, [*forwarded, ("Connection", "close")]))
    await sink.drain()
    if chunked:
        await _relay_chunked(upstream, sink, None)
    elif length is not None:
        await _relay_exact(upstream, sink, length)
    elif has_body:
        while data := await upstream.read():
            sink.write(data)
            await sink.drain()
    return False


async def _exchange(
    client: _Stream,
    client_writer: asyncio.StreamWriter,
    upstream: _Stream,
    upstream_writer: asyncio.StreamWriter,
    request: _Request,
    progress: _Progress,
) -> None:
    """Forward one absolute-form request and its response."""
    headers = [("Host", request.authority), *_end_to_end(request.headers, drop=("host", "content-length"))]
    if request.content_length is not None:
        headers.append(("Content-Length", str(request.content_length)))
    if request.chunked:
        headers.append(("Transfer-Encoding", "chunked"))
    if request.websocket:
        headers += [("Connection", "Upgrade"), ("Upgrade", "websocket")]
    else:
        headers.append(("Connection", "close"))
    upstream_writer.write(_serialise(f"{request.method} {request.path} HTTP/1.1", headers))

    download = asyncio.create_task(_download(upstream, client_writer, request, progress))
    tasks: list[asyncio.Task[object]] = [download]
    try:
        if not request.websocket:  # a handshake has no body; its later bytes belong to the tunnel
            upload = asyncio.create_task(_upload(client, upstream_writer, request, progress))
            tasks.append(upload)
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if upload.done():
                upload.result()
        upgraded = await download
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if upgraded:
        await _tunnel(client, client_writer, upstream, upstream_writer)


def _error_response(status: int) -> bytes:
    text = f"{status} {_STATUS_TEXT[status]}"
    body = f"{text} (Roamr egress proxy)\n"
    headers = [("Content-Type", "text/plain"), ("Content-Length", str(len(body))), ("Connection", "close")]
    if status == 407:
        headers.append(("Proxy-Authenticate", "Basic"))
    return _serialise(f"HTTP/1.1 {text}", headers) + body.encode("ascii")


async def _linger(client: _Stream, writer: asyncio.StreamWriter) -> None:
    """Half-close and discard input briefly, so unread bytes do not reset away the error response."""
    client.on_read = _ignore
    with suppress(OSError, TimeoutError):
        async with asyncio.timeout(LINGER_TIMEOUT):
            await writer.drain()
            if writer.can_write_eof():
                writer.write_eof()
            while await client.read():
                pass


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), CLOSE_TIMEOUT)
    except (OSError, TimeoutError):
        writer.transport.abort()  # a peer that stops reading must not pin the connection


class EgressProxy:
    """Authenticated HTTP proxy on 127.0.0.1 that only connects where the policy allows."""

    def __init__(
        self,
        *,
        allowlist: Callable[[], set[tuple[str, int]]],
        local_addrs: Iterable[_Address] = (),
        resolver: Resolver | None = None,
        connector: Connector | None = None,
        strict: Callable[[], bool] = lambda: False,
    ) -> None:
        self._allowlist = allowlist
        self._local_addrs = tuple(local_addrs)
        self._resolver = resolver or _default_resolver
        self._connector = connector or _default_connector
        self._strict = strict
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._navigations: dict[tuple[str, int], float] = {}
        self._refusals: deque[tuple[float, str, int, str]] = deque(maxlen=MAX_REFUSALS)
        self.allowed_origins: set[str] = set()
        self.port = 0
        self.username = ""
        self.password = ""  # nosec B105  # placeholder; set in start()

    async def start(self) -> None:
        self.username = secrets.token_urlsafe(32)
        self.password = secrets.token_urlsafe(32)
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await server.wait_closed()

    @property
    def refusal_count(self) -> int:
        return len(self._refusals)

    def recent_refusal(self, host: str, port: int, since: float = 0.0) -> str | None:
        """The latest reason ``host:port`` was refused at or after ``since`` (``time.time()``), else None."""
        wanted = (host.lower(), port)
        return next((r for ts, h, p, r in reversed(self._refusals) if ts >= since and (h.lower(), p) == wanted), None)

    def register_navigation(self, ip: str, port: int) -> None:
        """Let the next matching request through the allowlisted-private gate."""
        self._navigations[(str(ip_address(ip)), port)] = time.monotonic() + NAVIGATION_TTL

    def _consume_navigation(self, key: tuple[str, int]) -> bool:
        expires = self._navigations.pop(key, None)
        return expires is not None and time.monotonic() < expires

    def _refuse(self, request: _Request, reason: str, status: int = 403) -> _Reject:
        # Host and port only: paths, headers and bodies are never recorded or logged.
        self._refusals.append((time.time(), request.host, request.port, reason))
        _LOG.warning("egress refused %s:%d: %s", request.host, request.port, reason)
        return _Reject(status)

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Synchronous, so the cap is checked and the task tracked before anything else can run.
        if self._server is None or len(self._tasks) >= MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _Stream(reader)
        try:
            try:
                await self._serve(client, writer)
            except _Reject as rejection:
                writer.write(_error_response(rejection.status))
                await _linger(client, writer)
        except (OSError, TimeoutError):
            pass
        finally:
            await _close(writer)

    def _authorised(self, headers: _Headers) -> bool:
        scheme, _, token = (_single(headers, "proxy-authorization") or "").partition(" ")
        expected = base64.b64encode(f"{self.username}:{self.password}".encode())
        return hmac.compare_digest(token.encode("latin-1"), expected) and scheme.lower() == "basic"

    async def _serve(self, client: _Stream, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(HEAD_TIMEOUT):
                first, lines = await _read_head(client, MAX_HEADER_BYTES, MAX_HEADER_LINES)
            headers = _parse_headers(lines)
            if not self._authorised(headers):
                raise _Reject(407)
            request = _parse_request(first, headers)
        except _BadMessage:
            raise _Reject(400) from None
        except EOFError:
            return
        except TimeoutError:
            if client.received:
                raise _Reject(400) from None
            return  # an unused preconnect: close without an unsolicited response

        if request.websocket and _unsupported_upgrade(request):
            raise self._refuse(request, "unsupported-upgrade", 400)
        if request.content_length is not None and request.content_length > MAX_BODY:
            raise self._refuse(request, "body-too-large", 413)
        addresses = await self._destinations(request)
        upstream_reader, upstream_writer = await self._connect(addresses, request.port)
        upstream = _Stream(upstream_reader)
        progress = _Progress()
        try:
            async with asyncio.timeout(IDLE_TIMEOUT) as idle:
                loop = asyncio.get_running_loop()

                def touch() -> None:
                    if not idle.expired():
                        idle.reschedule(loop.time() + IDLE_TIMEOUT)

                client.on_read = upstream.on_read = touch
                if request.method == "CONNECT":
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await _tunnel(client, writer, upstream, upstream_writer)
                    return
                await _exchange(client, writer, upstream, upstream_writer, request, progress)
            if (request.chunked or request.content_length) and not progress.body_done:
                await _linger(client, writer)
        except _TooLarge:
            rejection = self._refuse(request, "body-too-large", 413)
            if not progress.responded:
                raise rejection from None
        except _BadMessage:
            if not progress.responded:
                raise _Reject(400) from None
        except _Reject:
            if not progress.responded:
                raise
        except EOFError:
            pass  # truncated body: closing tells the client
        finally:
            client.on_read = _ignore
            await _close(upstream_writer)

    async def _resolve(self, host: str, port: int) -> list[_Address]:
        try:
            literal = parse_literal_host(host)
        except ValueError:
            raise _Reject(400) from None  # never resolve such a host
        if literal is not None:
            return [literal]
        try:
            async with asyncio.timeout(RESOLVE_TIMEOUT):
                answers = await self._resolver(host, port)
        except (OSError, TimeoutError, ValueError):
            raise _Reject(502) from None
        if not answers:
            raise _Reject(502)
        return list(dict.fromkeys(ip for ip, _ in answers))[:MAX_ANSWERS]

    def _strict_port(self) -> bool:
        """True when strict mode blocks non-standard global ports; a broken strict() fails closed."""
        try:
            return self._strict()
        except Exception:
            return True

    async def _destinations(self, request: _Request) -> list[_Address]:
        """The checked addresses that may be tried, or raise the refusal."""
        addresses = await self._resolve(request.host, request.port)
        allowlist = self._allowlist()
        strict = self._strict_port()
        private: list[_Address] = []
        for ip in addresses:
            allowed, reason = classify(ip, local_addrs=self._local_addrs)
            if allowed:
                if strict and request.port not in (80, 443) and (str(ip), request.port) not in allowlist:
                    raise self._refuse(request, "strict-port")
                continue
            if request.port == self.port and reason.removeprefix("embedded-") in ("loopback", "unspecified"):
                raise self._refuse(request, "proxy-self")
            if (str(ip), request.port) not in allowlist:
                raise self._refuse(request, reason)
            private.append(ip)
        if not private:
            return addresses
        passed = [ip for ip in private if self._passes_gate(ip, request, allowlist)]
        if not passed:
            raise self._refuse(request, "private-gate")
        return [ip for ip in addresses if ip not in private or ip in passed]

    def _passes_gate(self, ip: _Address, request: _Request, allowlist: set[tuple[str, int]]) -> bool:
        """Whether this request may reach an allowlisted non-global address."""
        key = (str(ip), request.port)
        if request.method == "CONNECT":
            if self._consume_navigation(key):
                return True
            host = f"[{ip}]" if ip.version == 6 else str(ip)
            return any(f"{scheme}://{host}:{request.port}" in self.allowed_origins for scheme in ("https", "http"))
        headers = request.headers
        navigating = (
            _single(headers, "sec-fetch-mode") == "navigate" and _single(headers, "sec-fetch-dest") == "document"
        )
        if navigating and self._consume_navigation(key):
            return True
        source = "origin" if _values(headers, "origin") else "referer"
        value = _single(headers, source)
        if value is not None and _origin_pair(value) in allowlist:
            return True
        return _single(headers, "sec-fetch-site") == "same-origin"

    async def _connect(self, addresses: list[_Address], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        for ip in addresses:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    return await self._connector(ip, port)
            except (OSError, TimeoutError):
                continue
        raise _Reject(502)
