"""Browser layer: a dedicated Brave browser driven over Playwright.

The server owns a dedicated Brave, launched lazily on the first call that needs
it, rather than attaching to the user's running browser. There is no gate, no
agent mode, no profile scope and no control page; the debugging port is always
``None``.
"""

import asyncio
import base64
import contextlib
import hashlib
import html
import ipaddress
import json
import logging
import math
import os
import secrets
import shutil
import socket
import sys
import time
import weakref
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

from playwright._impl.errors import TargetClosedError
from playwright.async_api import (
    Browser,
    BrowserContext,
    CDPSession,
    ConsoleMessage,
    Dialog,
    Download,
    ElementHandle,
    Error,
    FloatRect,
    Frame,
    Page,
    Playwright,
    Request,
    Response,
    Route,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from roamr_mcp import audit_log
from roamr_mcp.display import VirtualDisplay
from roamr_mcp.egress import MAX_REFUSALS, EgressProxy, classify, parse_literal_host
from roamr_mcp.helpers import (
    embeds_forbidden,
    frame_visible,
    page_controls,
    redact_url,
    screenshot_roots,
    screenshot_target,
    strip_icons,
    upload_paths,
    valid_key,
    validate_url,
    write_screenshot,
)
from roamr_mcp.local_view import (
    MAX_BODY_BYTES,
    VIRTUAL_HOST,
    VIRTUAL_ORIGIN,
    ViewError,
    file_url,
    file_url_to_path,
    is_virtual_origin,
    resolve_and_open,
    view_roots,
    virtual_path,
    virtual_url,
)
from roamr_mcp.page_scripts import COLLECT, DESCRIBE, SEARCH_RESULTS, SENSITIVE_FOCUS, SOURCE, VISIBLE_TEXT
from roamr_mcp.pdf import MAX_PDF_BYTES, Pdf, PdfError, PdfTooLarge
from roamr_mcp.reader import ArticleError, Reader
from roamr_mcp.sanitize import clean_text
from roamr_mcp.search_engines import (
    ENGINES,
    SEARCH_NOTE,
    SEARCH_TEMPLATES,
    SearchState,
    bot_check_engine,
    engine_for,
    filter_search_results,
    probable_challenge,
)
from roamr_mcp.settings import Settings, agent_visible, allow_entries, load_settings

_log = logging.getLogger(__name__)

API_VERSION = 3

HIDDEN = "This page is not available to agents (blocked by the user or not an http(s) page)."
CHANGED = "The page changed while it was being read; call brave_tabs and brave_read again."
DEBUG_OFF = "Debug tools are switched off. Only the user can switch them on: roamr-mcp debug on"
STRICT_DISABLED = "This tool is disabled in protection mode. Switch to standard: roamr-mcp protection standard"
STRICT_SENSITIVE = (
    "This field is sensitive and protection mode refuses it. Switch to standard: roamr-mcp protection standard"
)

_ERRORS_LOCAL_ONLY = (
    "brave_errors works only on local pages: file views and addresses the user allowed with `roamr-mcp allow`."
)

_RING = 300
_ERR_REQUESTS_CAP = 1000  # in-flight requests remembered per tab for brave_errors
_ERR_TEXT_MAX = 2000
_REF_TTL_MS = 600000
_REF_CAP = 2000
_DIALOG_CAP = 20  # dialogs recorded per tab before the oldest is dropped

_IDLE_SECONDS = 900.0  # 15 minutes
_IDLE_SWEEP_SECONDS = 60.0
_MAX_CONTEXTS = 8
_TAB_CAP = 10
_VISITED_CAP = 40
_SESSION_EXPIRED = "Session expired; its tabs were closed. Open a page again."
_HANDOFF_VISIBLE = "Hand-off needs the visible browser (roamr-visible)."
_HANDOFF_NOT_FOUND = "Hand-off not found."
_HANDOFF_WINDOW = "Could not open the hand-off window; no hand-off was started."
_HANDOFF_FAILED = "The hand-off could not be completed; its tab was closed."
_HANDOFF_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O/1/I/L
_HANDOFF_CODE_LEN = 8
_HANDOFF_WINDOW_BOUNDS = {"left": 0, "top": 0, "width": 520, "height": 300}  # outer window, screen px, top-left
_HANDOFF_ATTEMPTS = 5
_HANDOFF_DEFAULT_MINUTES = 10
_HANDOFF_MAX_MINUTES = 30
_HANDOFF_REASON_MAX = 200
_HANDOFF_MAX_ACTIVE = 3  # hand-off contexts open at once, daemon-wide
_HANDOFF_KEEP = 50  # finished records kept for status polls
_ADOPTED_CAP = 4  # adopted and reserved hand-off slots per session
_SOURCES_MAX_URLS = 8
_SOURCES_MAX_CHARS = 600
_READ_HARD_CAP = 200_000  # chars one read call can return, whatever maxChars says
_FULL_PAGE_MAX_HEIGHT = 16384  # CSS px captured by a full-page screenshot
_FULL_PAGE_MAX_BYTES = 50 * 1024 * 1024
_FULL_PAGE_SHOT_MAX_HEIGHT = 4096  # output px cap for full-page screenshots
_FULL_PAGE_SHOT_MAX_BYTES = 4 * 1024 * 1024
_NO_BACK = "No page to go back to."
_NO_FORWARD = "No page to go forward to."

_WAIT_POLL_MS = 500  # how often a text wait re-reads the visible text
_WAIT_MIN_MS = 100  # smallest accepted timeout
_WAIT_MAX_MS = 30000  # largest accepted timeout
_WAIT_DEFAULT_MS = 10000
# Playwright selector engines that `selector` must never reach: the css= prefix is forced (see wait()).
_SELECTOR_ENGINES = (
    "text=",
    "text-is=",
    "xpath=",
    "id=",
    "data-testid=",
    "data-test-id=",
    "data-test=",
    "nth=",
    "first=",
    "last=",
    "visible=",
    "aria=",
    "role=",
    "internal:",
)

_RESOLVE_SECONDS = 5.0
# Statuses the egress proxy answers with itself: such a document never counts as a loaded private origin.
_PROXY_STATUSES = (400, 403, 407, 413, 502)
# Proxy refusal reasons that `roamr-mcp allow` cannot lift; every other reason is an address rule.
_GUARD_REASONS = ("proxy-self", "private-gate", "unsupported-upgrade", "body-too-large")
# Playwright 1.65's own --disable-features list (disabledFeatures in its chromiumSwitches.ts). Hardcoded:
# re-copy it when upgrading Playwright. Chromium honours one --disable-features, so ours must carry theirs.
_PLAYWRIGHT_DISABLED_FEATURES = (
    "AvoidUnnecessaryBeforeUnloadCheckSync,DestroyProfileOnBrowserClose,HttpsUpgrades,"
    "HttpsFirstBalancedModeAutoEnable,LensOverlay,MediaRouter,PaintHolding,ThirdPartyStoragePartitioning,"
    "AvoidCorsURLLoaderRestartOnRedirect,TcpPortRandomizationWin,OptimizationHints,NetworkTimeServiceQuerying,"
    "AimEnabled,PreconnectToSearch,msForceBrowserSignIn,msEdgeUpdateLaunchServicesPreferredVersion"
)
_LAUNCH_GUARDS = (
    # Intentionally duplicates Playwright's bypass="" injection: defence in depth if a future version drops it.
    "--proxy-bypass-list=<-loopback>",
    # W1: no WebRTC UDP outside the proxy. Brave ignores the "--force-" spelling of this switch.
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    # W1: every hostname maps to NOTFOUND, so the browser does no DNS itself; 127.0.0.1 (the proxy) is excluded.
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
    # W1: no mDNS traffic to hide WebRTC local IPs. Must stay the only --disable-features (see _launch).
    f"--disable-features={_PLAYWRIGHT_DISABLED_FEATURES},WebRtcHideLocalIpsWithMdns",
    "--disable-quic",
    "--dns-prefetch-disable",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--metrics-recording-only",
)

_PIXEL_BUDGET = 1280 * 720  # soft target for returned screenshots (used by the capture step)
MIN_SCALE = 0.75  # readability floor: output px per CSS px

_HEADLESS_CSS_WIDTH = 1600  # headless page content area, CSS px
_HEADLESS_CSS_HEIGHT = 900
_ZOOM_REMOVED = "BRAVE_MCP_ZOOM is ignored (removed); the page now follows the window."
_MEASURE_VIEWPORT = """() => {
  const vv = window.visualViewport;
  return {
    width: document.documentElement.clientWidth,
    height: document.documentElement.clientHeight,
    dpr: window.devicePixelRatio,
    x: vv ? vv.pageLeft : window.scrollX,
    y: vv ? vv.pageTop : window.scrollY,
  };
}"""

# Isolated-world fetch of the current document for PDF reading: the page's own world can override fetch,
# so this only ever runs in a CDP isolated world. CAP is MAX_PDF_BYTES, interpolated at import; the
# streamed read cancels the reader as soon as the cumulative size passes the cap.
_PDF_FETCH_JS = """(async () => {
  const CAP = __CAP__;
  let res;
  try {
    res = await fetch(location.href, {credentials: "same-origin", cache: "force-cache"});
  } catch (e) {
    return {error: "fetch-failed"};
  }
  if (!res.ok) return {error: "fetch-failed"};
  const declared = Number(res.headers.get("Content-Length"));
  if (Number.isFinite(declared) && declared > CAP) return {error: "too-large"};
  const chunks = [];
  let total = 0;
  try {
    if (res.body) {
      const reader = res.body.getReader();
      for (;;) {
        const part = await reader.read();
        if (part.done) break;
        chunks.push(part.value);
        total += part.value.length;
        if (total > CAP) {
          await reader.cancel().catch(() => {});
          return {error: "too-large"};
        }
      }
    } else {
      const buffer = new Uint8Array(await res.arrayBuffer());
      if (buffer.byteLength > CAP) return {error: "too-large"};
      chunks.push(buffer);
      total = buffer.byteLength;
    }
  } catch (e) {
    return {error: "fetch-failed"};
  }
  const data = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    data.set(chunk, offset);
    offset += chunk.length;
  }
  let binary = "";
  for (let i = 0; i < data.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, data.subarray(i, i + 0x8000));
  }
  return {base64: btoa(binary)};
})()""".replace("__CAP__", str(MAX_PDF_BYTES))

# seconds; bounds the in-page PDF fetch (CDP awaitPromise is not bounded by the evaluate timeout)
_PDF_FETCH_TIMEOUT = 35.0


def _effective_scale(width: int | None, css_width: float, css_height: float, dpr: float) -> float:
    """Output px per CSS px for a returned screenshot (soft budget; readability floor wins)."""
    if width is not None:
        return min(dpr, width / css_width)
    return min(dpr, max(MIN_SCALE, math.sqrt(_PIXEL_BUDGET / (css_width * css_height))))


def _device_uas(default_ua: str) -> tuple[str, str, str]:
    """``(desktop, mobile, tablet)`` UA strings derived from the running build's UA.

    The platform token between the first ``(`` and ``)`` is swapped for the Android
    token; the mobile variant additionally inserts `` Mobile`` before `` Safari/``.
    The version always comes from ``default_ua``, so nothing is hardcoded.
    """
    start = default_ua.find("(")
    end = default_ua.find(")", start + 1) if start != -1 else -1
    platform = default_ua[start : end + 1] if 0 <= start < end else ""
    android = "(Linux; Android 10; K)"
    base = default_ua.replace(platform, android, 1) if platform else default_ua
    mobile = base.replace(" Safari/", " Mobile Safari/", 1)
    return default_ua, mobile, base


class BrowserError(Exception):
    """User-facing error raised for every rejected browser operation."""


class RefusedError(BrowserError):
    """Raised when protection mode (strict) refuses a call."""


class _SettlablePage(Protocol):
    """Structural match for the wait methods settle() uses (a real Page or a test fake)."""

    async def wait_for_load_state(self, state: Any, *, timeout: Any = None) -> None: ...  # noqa: ASYNC109
    async def wait_for_timeout(self, timeout: Any) -> None: ...  # noqa: ASYNC109


def _visit_key(url: str) -> str:
    """Visited-map key: redacted URL with the fragment stripped."""
    url = redact_url(url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.fragment:
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _local_addresses() -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """This machine's own interface addresses, best effort (loopback is in the deny table anyway)."""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(ipaddress.ip_address(str(info[4][0])) for info in infos))
    except (OSError, ValueError):
        return []


def _endpoint(url: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of an http(s) URL; the host has no brackets, an IP literal is canonical."""
    try:
        parts = urlsplit(url)
        port = parts.port
        scheme = parts.scheme.lower()
        host = parts.hostname
        if scheme not in ("http", "https") or not host:
            return None
        literal = parse_literal_host(host)
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host if literal is None else str(literal), port


def _bracketed(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _session_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def _next_audit_number(directory: Path) -> int:
    """Next zero-padded audit screenshot number in ``directory`` (000, 001, ...)."""
    numbers = [int(path.stem) for path in directory.glob("*.png") if path.stem.isdigit()]
    return max(numbers, default=-1) + 1


@dataclass
class _ErrState:
    """Per-tab CDP error watcher state; entries are tagged so only the current document's are returned."""

    cdp: CDPSession | None = None
    task: asyncio.Future[None] | None = None
    main_frame_id: str | None = None
    loader_id: str | None = None  # loader of the main frame's current document
    contexts: dict[int, tuple[str | None, bool]] = field(default_factory=dict)  # ctx id -> (frameId, isDefault)
    requests: dict[str, tuple[str | None, str | None, str, str, str]] = field(default_factory=dict)
    ring: list[dict[str, Any]] = field(default_factory=list)

    def current_ctx(self) -> int | None:
        """Execution context id of the main frame's current default world, or None when unknown."""
        if self.main_frame_id is None:
            return None
        for ctx_id, (frame_id, is_default) in self.contexts.items():
            if is_default and frame_id == self.main_frame_id:
                return ctx_id
        return None

    def main_ctx(self, ctx_id: Any) -> bool:
        return (
            self.main_frame_id is not None
            and _plain_int(ctx_id)
            and self.contexts.get(ctx_id, (None, False))[0] == self.main_frame_id
        )

    def push(self, entry: dict[str, Any]) -> None:
        self.ring.append({"at": datetime.now(UTC).isoformat(), **entry})
        if len(self.ring) > _RING:
            del self.ring[0]


@dataclass
class _Session:
    context: BrowserContext
    pages: dict[str, Page] = field(default_factory=dict)  # tabId -> Page
    frames: dict[str, Frame] = field(default_factory=dict)  # frameId -> Frame
    refs: dict[str, dict[str, Any]] = field(default_factory=dict)  # ref -> element/handle entry
    opened: set[Page] = field(default_factory=set)
    logs: WeakKeyDictionary[Page, dict[str, list[dict[str, Any]]]] = field(default_factory=WeakKeyDictionary)
    dialogs: WeakKeyDictionary[Page, list[dict[str, Any]]] = field(default_factory=WeakKeyDictionary)
    first_navigation: bool = True
    last_used: float = 0.0  # time.monotonic()
    tab_use: dict[Page, float] = field(default_factory=dict)  # Page -> last-used monotonic ts (plain dict)
    visited: dict[str, dict[str, str]] = field(default_factory=dict)  # redacted url -> {"url", "title"}
    cwd: str | None = None
    view_dirs: list[str] = field(default_factory=list)
    adopted: list[BrowserContext] = field(default_factory=list)  # hand-off contexts handed over by a human


@dataclass
class _Handoff:
    """One human hand-off: a dedicated target context, its single-use code (daemon memory only) and its state."""

    session: str
    context: BrowserContext  # fresh context holding the hand-off page; in no session until adopted
    page: Page
    code: str  # cleared on every terminal path
    reason: str
    origin: str
    expires_at: float  # time.monotonic() deadline
    expires_iso: str
    attempts: int = 0
    status: str = "waiting"  # waiting | adopting | done | cancelled | expired
    window: Page | None = None
    task: asyncio.Task[None] | None = None
    tab_id: str | None = None  # the adopted tab, set only once adoption succeeded
    source_tab_id: str | None = None
    evicted_tab_id: str | None = None


@dataclass
class _TextRead:
    data: dict[str, Any]  # the extractor's 7 keys, coerced
    cdp: CDPSession | None  # None on fallback
    context_id: int | None
    entry_id: int | None  # navigation entry id captured before extraction


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _coerce(value: Any) -> dict[str, Any]:
    """Validate the extractor result (a page can influence it in the main-world fallback)."""
    if not isinstance(value, dict) or not isinstance(value.get("href"), str) or not isinstance(value.get("text"), str):
        raise BrowserError(CHANGED)
    doc_id: Any = value.get("docId")
    raw_removed: Any = value.get("hiddenTextRemoved")
    removed: int = raw_removed if _plain_int(raw_removed) and raw_removed >= 0 else 0
    sr_only: Any = value.get("hiddenSrOnly")
    sample = value.get("hiddenSample")
    return {
        "href": value["href"],
        "docId": doc_id if isinstance(doc_id, int | float) and not isinstance(doc_id, bool) else 0,
        "text": value["text"],
        "hiddenTextRemoved": removed,
        "hiddenSrOnly": min(max(int(sr_only), 0), removed) if _plain_int(sr_only) else 0,
        "hiddenSample": sample[:50000] if isinstance(sample, str) else "",
        "detectionCapped": value.get("detectionCapped") is True,
    }


async def _pdf_identity(cdp: CDPSession, context_id: Any) -> Any:
    """Read ``{href, docId}`` of the current document in the given isolated world (same probe as _text_stable)."""
    res = await cdp.send(
        "Runtime.evaluate",
        {
            "expression": "({href: location.href, docId: performance.timeOrigin})",
            "contextId": context_id,
            "returnByValue": True,
        },
    )
    return res.get("result", {}).get("value")


async def _settle_dialog(dialog: Dialog, accept: bool) -> None:
    """Accept or dismiss a dialog, swallowing the error when the page closed first."""
    with contextlib.suppress(Exception):
        if accept:
            await dialog.accept()
        else:
            await dialog.dismiss()


class Brave:
    def __init__(self, *, headless: bool) -> None:
        self.headless = headless
        self._screenshot_log: bool = os.environ.get("BRAVE_MCP_SCREENSHOT_LOG") == "1"
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.display: VirtualDisplay | None = None
        self.launches = 0
        self.contexts: dict[str, _Session] = {}
        self._expired: set[str] = set()
        self._zoom_warned = False
        self._idle_task: asyncio.Task[None] | None = None
        self._pending_nav: WeakKeyDictionary[Page, str] = WeakKeyDictionary()
        # Last returned screenshot per tab: {"scale", "cssWidth", "cssHeight"}; drives x/y conversion.
        self._shot_scale: WeakKeyDictionary[Page, dict[str, float]] = WeakKeyDictionary()
        # Per tab: the last applied device preset (re-applied after a renderer swap).
        self._device: WeakKeyDictionary[Page, dict[str, Any]] = WeakKeyDictionary()
        self._device_hooked: set[Page] = set()
        self._device_hooks: WeakKeyDictionary[Page, list[tuple[str, Any]]] = WeakKeyDictionary()
        self._handoffs: dict[str, _Handoff] = {}
        self._handoff_starting: Counter[str] = Counter()  # reservations before registration
        # Dedicated context for hand-off windows: never in self.contexts, never in a _Session.
        self._handoff_context: BrowserContext | None = None
        self._window_lock = asyncio.Lock()  # one creator of the code-window context at a time
        self._search = SearchState()  # daemon-wide search throttle and bot-check cool-down
        self._proxy: EgressProxy | None = None
        self._reader: Reader | None = None  # shared article-extraction worker, started lazily on first use
        self._pdf: Pdf | None = None  # shared PDF worker, started lazily on first use
        self._local_addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        # Hostnames the server itself navigated to that resolved to allowlisted private addresses.
        self._private_hosts: dict[tuple[str, int], set[str]] = {}
        # Per open tab: the allowlisted origins it contributes to the proxy's allowed_origins.
        self._page_origins: dict[Page, set[str]] = {}
        self._origin_watched: weakref.WeakSet[Page] = weakref.WeakSet()
        # Per tab: (scheme, host, port) of the last main-frame document the proxy did not answer itself.
        self._loaded: WeakKeyDictionary[Page, tuple[str, str, int] | None] = WeakKeyDictionary()
        # Per tab: the CDP error watcher behind brave_errors (weak-keyed so closed pages are released).
        self._err_watch: WeakKeyDictionary[Page, _ErrState] = WeakKeyDictionary()
        # Per tab: True when the main-frame document was served as application/pdf. Overwritten on every
        # main-frame navigation, so a non-PDF navigation clears it.
        self._pdf_doc: WeakKeyDictionary[Page, bool] = WeakKeyDictionary()

    def _bot_check_fields(self, url: str, text: str = "", status: int | None = None) -> dict[str, Any]:
        """Result fields flagging a bot check (and recording the cool-down), or ``{}``."""
        engine = bot_check_engine(url, text, status)
        if engine is None:
            return {}
        self._search.record_bot_check(engine)
        return {"botCheck": True, "hint": self._search.botcheck_hint(engine)}

    def _goto_failure(self, href: str, error: BaseException) -> BaseException:
        """A goto error on an engine results page becomes a block ``BrowserError``; otherwise it re-raises unchanged."""
        engine = engine_for(href)
        if engine is not None and "ERR_HTTP_RESPONSE_CODE_FAILURE" in str(error):
            self._search.record_bot_check(engine)
            return BrowserError(self._search.block_message(engine, "error"))
        return error

    def _probable_fields(self, url: str, text: str, controls_total: int) -> dict[str, Any]:
        """Probable-challenge fields (flag only, never a cool-down) when a page only *looks* like a bot check."""
        if not probable_challenge(url, text, controls_total):
            return {}
        engine = engine_for(url)
        if engine is None:
            return {}
        return {"botCheck": True, "probable": True, "hint": self._search.probable_hint(engine)}

    async def _log_probable(self, page: Page, href: str) -> None:
        """Log one warning (stderr) when the probable check fires: engine, title, redacted URL — no body text."""
        engine = engine_for(href)
        if engine is None:
            return
        try:
            title = (await page.title())[:120]
        except Exception:
            title = ""
        _log.warning("probable bot check on %s (%r): %s", engine, title, redact_url(page.url))

    @staticmethod
    def _sources_line(sess: _Session, accepted: list[dict[str, str]]) -> str:
        """``Sources: a · b`` of accepted URLs in visit order: deduplicated, at most 8, at most 600 chars."""
        wanted = {item["url"] for item in accepted}
        line = "Sources: "
        count = 0
        for url in sess.visited:
            if url not in wanted:
                continue
            candidate = line + (" · " if count else "") + url
            if count >= _SOURCES_MAX_URLS or len(candidate) > _SOURCES_MAX_CHARS:
                break
            line = candidate
            count += 1
        return line

    async def _route_local(self, sess: _Session, route: Route) -> None:
        abs_path = virtual_path(route.request.url)
        if abs_path is None or not await self._allow_local_request(route.request):
            await route.fulfill(status=404, body=b"", content_type="text/plain")
            return
        try:
            fd, content_type = resolve_and_open(abs_path, view_roots(sess.cwd, sess.view_dirs))
        except ViewError:
            await route.fulfill(status=404, body=b"", content_type="text/plain")
            return
        body = bytearray()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    await route.fulfill(status=404, body=b"", content_type="text/plain")
                    return
        finally:
            os.close(fd)
        await route.fulfill(status=200, body=bytes(body), content_type=content_type)

    async def _allow_local_request(self, request: Request) -> bool:
        """Initiator gate: serve only requests the virtual origin itself makes.

        Playwright's route interception does not expose the browser's Sec-Fetch-Site
        header, so the gate relies on the request's frame origin and on a per-page
        navigation token that the server sets just before its own page.goto.
        """
        is_nav = request.is_navigation_request()
        try:
            frame = request.frame
        except Exception:
            return False  # request.frame may throw (service workers / early navigations)
        if frame is None:
            return False
        if is_nav:
            parent = frame.parent_frame
            if parent is None:
                # Top-level navigation: file->file links and reloads (the frame is
                # already on the virtual origin), or the server's own goto (token).
                if is_virtual_origin(frame.url):
                    return True
                try:
                    page = frame.page
                except Exception:
                    return False
                return self._pending_nav.get(page) == request.url
            while parent is not None:
                if not is_virtual_origin(parent.url):
                    return False  # iframe navigation with a foreign ancestor
                parent = parent.parent_frame
            return True
        return is_virtual_origin(frame.url)  # subresource: requesting frame must be virtual

    async def _register_private_navigation(self, url: str) -> None:
        """Give the proxy a one-shot token when a server navigation targets an allowlisted private address."""
        endpoint = _endpoint(url)
        if self._proxy is None or endpoint is None or is_virtual_origin(url):
            return
        _, host, port = endpoint
        literal = parse_literal_host(host)
        if literal is not None:
            addresses = [literal]
        else:
            try:
                loop = asyncio.get_running_loop()
                infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), _RESOLVE_SECONDS)
                addresses = list(dict.fromkeys(ipaddress.ip_address(str(info[4][0])) for info in infos))
            except (OSError, TimeoutError, ValueError):
                return
        allowed = allow_entries(load_settings())
        private = {
            str(ip)
            for ip in addresses
            if not classify(ip, local_addrs=self._local_addrs)[0] and (str(ip), port) in allowed
        }
        for ip in private:
            self._proxy.register_navigation(ip, port)
        if literal is None:
            if private:
                self._private_hosts[(host, port)] = private
            else:
                self._private_hosts.pop((host, port), None)

    def _origins_of(self, page: Page, url: str) -> set[str]:
        """Allowlisted ``scheme://ip:port`` origins of a committed main-frame URL; empty when in doubt.

        Names are never resolved here (a rebinding name could point anywhere by now): only IP
        literals and names recorded by ``_register_private_navigation`` count. The document must
        also have been served, not refused: a refusal page commits the private URL too.
        """
        endpoint = _endpoint(url)
        if endpoint is None or self._loaded.get(page) != endpoint:
            return set()
        scheme, host, port = endpoint
        addresses = {host} if parse_literal_host(host) is not None else self._private_hosts.get((host, port), set())
        if not addresses:
            return set()
        allowed = allow_entries(load_settings())
        return {f"{scheme}://{_bracketed(ip)}:{port}" for ip in addresses if (ip, port) in allowed}

    def _track_origin(self, page: Page, url: str | None) -> None:
        """Replace this tab's contribution to ``allowed_origins``; ``url=None`` removes it."""
        if self._proxy is None:
            return
        origins: set[str] = set()
        if url is not None:
            try:
                origins = self._origins_of(page, url)
            except ValueError:  # unreadable settings: fail closed
                origins = set()
        if origins:
            self._page_origins[page] = origins
        else:
            self._page_origins.pop(page, None)
        self._proxy.allowed_origins.clear()
        self._proxy.allowed_origins.update(*self._page_origins.values())

    def _drop_origin_watch(self, page: Page) -> None:
        self._origin_watched.discard(page)
        self._loaded.pop(page, None)
        self._track_origin(page, None)

    def _watch_origin(self, page: Page) -> None:
        """Keep proxy origin bookkeeping independent of agent logs and visit history."""
        if page in self._origin_watched:
            return
        self._origin_watched.add(page)

        def on_response(response: Response) -> None:
            if page not in self._origin_watched:
                return
            with contextlib.suppress(Exception):  # request.frame can throw
                request = response.request
                if request.is_navigation_request() and request.frame is page.main_frame:
                    served = response.status not in _PROXY_STATUSES and not 300 <= response.status < 400
                    self._loaded[page] = _endpoint(request.url) if served else None

        def on_framenavigated(frame: Frame) -> None:
            if page in self._origin_watched and frame is page.main_frame:
                self._track_origin(page, frame.url)

        page.on("response", on_response)
        page.on("framenavigated", on_framenavigated)
        page.on("close", lambda _page: self._drop_origin_watch(page))

    def _refusal(self, url: str, since: float) -> BrowserError | None:
        """A fixed, helpful error if the proxy refused this URL's host and port since ``since``, else None."""
        endpoint = _endpoint(url)
        if self._proxy is None or endpoint is None:
            return None
        _, host, port = endpoint
        reason = self._proxy.recent_refusal(host, port, since)
        if reason is None:
            return None
        target = f"{_bracketed(host)}:{port}"
        if reason == "strict-port":
            return RefusedError(
                f"Port {port} is blocked in strict protection mode. The user can switch with "
                "`roamr-mcp protection standard`."
            )
        if reason in _GUARD_REASONS:
            return BrowserError(f"{target} was blocked by the network guard ({reason}).")
        return BrowserError(f"{target} is a private address. The user can allow it with `roamr-mcp allow {target}`.")

    def _refused_page(self, url: str, status: int | None, refusals_before: int, since: float) -> BrowserError | None:
        """A plain-http refusal does not fail goto: it loads the proxy's own 403 page."""
        if self._proxy is None or status != 403:
            return None
        count = self._proxy.refusal_count
        if count <= refusals_before and count < MAX_REFUSALS:  # nothing new was refused: the site's own 403
            return None
        return self._refusal(url, since)

    async def _goto(self, page: Page, href: str) -> int | None:
        await self._register_private_navigation(href)
        self._pending_nav[page] = href
        response: Response | None = None
        try:
            response = await page.goto(href, wait_until="domcontentloaded", timeout=15000)
        finally:
            self._pending_nav.pop(page, None)
            self._shot_scale.pop(page, None)
        return response.status if response is not None else None

    def _open_target(self, url: str, *, cwd: str | None, view_dirs: list[str]) -> str:
        """Map a file:// URL to the virtual URL (pre-checking it), else validate http(s)."""
        path = file_url_to_path(url)
        if path is None:
            try:
                valid = validate_url(url)
            except ValueError:
                raise BrowserError("Invalid URL.") from None
            if urlsplit(valid).scheme.lower() == "file":  # a file URL that names no local path
                raise BrowserError("Invalid URL.")
            return valid
        try:
            fd, _ = resolve_and_open(path, view_roots(cwd, view_dirs))
        except ViewError as error:
            raise BrowserError(str(error)) from None  # VIEW_DENIED: path-free
        os.close(fd)
        return virtual_url(path)

    async def _launch(self) -> Browser:
        if self.browser is not None:
            return self.browser
        binary = os.environ.get("BRAVE_BIN") or shutil.which("brave-browser")
        if binary is None:
            raise BrowserError("brave-browser not found. Install Brave for Linux: https://brave.com/linux/")
        # A previous instance may have ended (the user closed the window); tear it down.
        await self._stop_proxy()
        playwright, self.playwright = self.playwright, None
        if playwright is not None:
            await playwright.stop()
        display, self.display = self.display, None
        if display is not None:
            await display.stop()
        env = None
        args = [f"--window-size={_HEADLESS_CSS_WIDTH},{_HEADLESS_CSS_HEIGHT}", "--no-first-run", *_LAUNCH_GUARDS]
        if self.headless:
            self.display = VirtualDisplay()
            display_name = await self.display.start()
            xauthority = cast(str, self.display.xauthority)
            env = cast(
                dict[str, str | float | bool],
                {**os.environ, "DISPLAY": display_name, "XAUTHORITY": xauthority},
            )
        if os.environ.get("BRAVE_MCP_ZOOM") is not None and not self._zoom_warned:
            self._zoom_warned = True
            sys.stderr.write(f"{_ZOOM_REMOVED}\n")
        self.playwright = await async_playwright().start()
        self._local_addrs = _local_addresses()
        proxy = EgressProxy(
            allowlist=lambda: allow_entries(load_settings()), local_addrs=self._local_addrs, strict=self._strict
        )
        await proxy.start()
        self._proxy = proxy
        try:
            browser = await self.playwright.chromium.launch(
                executable_path=binary,
                headless=False,
                chromium_sandbox=True,
                # Playwright matches these exactly, so its --disable-features needs the whole value.
                ignore_default_args=["--enable-automation", f"--disable-features={_PLAYWRIGHT_DISABLED_FEATURES}"],
                args=args,
                env=env,
                proxy={
                    "server": f"http://127.0.0.1:{proxy.port}",
                    "username": proxy.username,
                    "password": proxy.password,
                    "bypass": "",
                },
            )
        except Exception as error:
            await self._stop_proxy()
            cause = str(error).split("\n", 1)[0][:300]
            raise BrowserError(
                f"Brave could not start with the sandbox enabled: {cause}. "
                "If it is a sandbox error, allow unprivileged user namespaces (AppArmor) or install the setuid sandbox."
            ) from error
        self.browser = browser
        browser.on("disconnected", self._on_browser_disconnected)
        self.launches += 1
        if self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_sweeper())
        return browser

    async def _stop_proxy(self) -> None:
        proxy, self._proxy = self._proxy, None
        self._page_origins.clear()
        self._private_hosts.clear()
        if proxy is not None:
            await proxy.stop()

    async def _size_headless_window(self, context: BrowserContext) -> None:
        """Size this context's own window so its content area is 1600x900 CSS px (headless only).

        The blank page it opens is kept as the session's anchor tab so later tabs inherit the size.
        """
        page = await context.new_page()
        cdp = await context.new_cdp_session(page)
        try:
            for _ in range(4):
                view = await self._measure_viewport(page)
                dw = _HEADLESS_CSS_WIDTH - round(view["width"])
                dh = _HEADLESS_CSS_HEIGHT - round(view["height"])
                if abs(dw) <= 1 and abs(dh) <= 1:
                    return
                target = await cdp.send("Target.getTargetInfo")
                window = await cdp.send("Browser.getWindowForTarget", {"targetId": target["targetInfo"]["targetId"]})
                bounds = window["bounds"]
                await cdp.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": window["windowId"],
                        "bounds": {"width": bounds["width"] + dw, "height": bounds["height"] + dh},
                    },
                )
                await page.wait_for_timeout(100)
        finally:
            with contextlib.suppress(Exception):
                await cdp.detach()

    def _on_browser_disconnected(self, _browser: Browser) -> None:
        self.browser = None
        self.contexts = {}
        self._expired = set()
        self._page_origins.clear()
        self._device.clear()
        self._device_hooked.clear()
        self._device_hooks.clear()
        if self._proxy is not None:
            self._proxy.allowed_origins.clear()

    def _watch(self, sess: _Session, page: Page) -> None:
        if page in sess.logs:
            return
        self._watch_origin(page)
        log: dict[str, list[dict[str, Any]]] = {"console": [], "network": []}
        sess.logs[page] = log
        sess.dialogs[page] = []

        def push(list_: list[dict[str, Any]], entry: dict[str, Any]) -> None:
            list_.append({"at": datetime.now(UTC).isoformat(), **entry})
            if len(list_) > _RING:
                del list_[0]

        def on_console(message: ConsoleMessage) -> None:
            push(log["console"], {"type": message.type, "text": message.text[:2000]})

        def on_pageerror(error: Error) -> None:
            push(log["console"], {"type": "pageerror", "text": error.message[:2000]})

        def on_response(response: Response) -> None:
            request = response.request
            with contextlib.suppress(Exception):  # request.frame can throw
                if request.is_navigation_request() and request.frame is page.main_frame:
                    served = response.status not in _PROXY_STATUSES and not 300 <= response.status < 400
                    content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    self._pdf_doc[page] = served and content_type == "application/pdf"
            push(
                log["network"],
                {
                    "method": request.method,
                    "url": redact_url(request.url),
                    "status": response.status,
                    "type": request.resource_type,
                },
            )

        def on_requestfailed(request: Request) -> None:
            push(
                log["network"],
                {
                    "method": request.method,
                    "url": redact_url(request.url),
                    "failed": request.failure or "failed",
                    "type": request.resource_type,
                },
            )

        def on_framenavigated(frame: Frame) -> None:
            if frame is page.main_frame:
                url = frame.url
                path = virtual_path(url)
                if path is not None:
                    url = file_url(path)
                self._record_visit(sess, page, url)

        def on_dialog(dialog: Dialog) -> None:
            list_ = sess.dialogs[page]
            list_.append({"type": dialog.type, "message": dialog.message[:500], "at": datetime.now(UTC).isoformat()})
            if len(list_) > _DIALOG_CAP:
                del list_[0]
            # never type into a prompt; only alert and beforeunload are accepted
            asyncio.create_task(_settle_dialog(dialog, dialog.type in ("alert", "beforeunload")))  # noqa: RUF006

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("requestfailed", on_requestfailed)
        page.on("framenavigated", on_framenavigated)
        page.on("dialog", on_dialog)

    async def _watch_errors_quiet(self, sess: _Session, page: Page) -> None:
        with contextlib.suppress(Exception):
            await self._watch_errors(sess, page)

    async def _watch_errors(self, sess: _Session, page: Page) -> None:
        """Attach the per-page CDP error watcher once; later calls wait for the first attach."""
        state = self._err_watch.get(page)
        if state is None:
            state = _ErrState()
            self._err_watch[page] = state
            state.task = asyncio.ensure_future(self._attach_errors(page, state))
        try:
            await asyncio.shield(cast("asyncio.Future[None]", state.task))
        except Exception:
            if self._err_watch.get(page) is state:
                del self._err_watch[page]
            raise

    async def _attach_errors(self, page: Page, state: _ErrState) -> None:
        cdp = await page.context.new_cdp_session(page)
        state.cdp = cdp
        page_ref = weakref.ref(page)

        def guarded(handler: Any) -> Any:
            def run(params: Any) -> None:
                with contextlib.suppress(Exception):  # a malformed event is dropped, never fatal
                    handler(params)

            return run

        def on_ctx_created(params: Any) -> None:
            context = params["context"]
            aux = context.get("auxData") or {}
            frame_id = aux.get("frameId")
            state.contexts[context["id"]] = (
                frame_id if isinstance(frame_id, str) else None,
                aux.get("isDefault") is True,
            )

        def on_ctx_cleared(_params: Any) -> None:
            state.contexts.clear()

        def on_exception(params: Any) -> None:
            details = params["exceptionDetails"]
            if not state.main_ctx(details.get("executionContextId")):
                return
            exc = details.get("exception") or {}
            desc = exc.get("description") or exc.get("value") or "<exception>"
            state.push(
                {"_k": "c", "_d": details["executionContextId"], "type": "pageerror", "text": str(desc)[:_ERR_TEXT_MAX]}
            )

        def on_console(params: Any) -> None:
            if params.get("type") != "error" or not state.main_ctx(params.get("executionContextId")):
                return
            parts: list[str] = []
            for arg in params.get("args") or []:
                value = arg.get("value")
                if isinstance(value, str | int | float | bool):
                    parts.append(str(value))
                else:
                    parts.append(str(arg.get("unserializableValue") or arg.get("description") or "[object]"))
            state.push(
                {
                    "_k": "c",
                    "_d": params["executionContextId"],
                    "type": "error",
                    "text": " ".join(parts)[:_ERR_TEXT_MAX],
                }
            )

        def on_request(params: Any) -> None:
            frame_id, loader_id = params.get("frameId"), params.get("loaderId")
            request = params.get("request") or {}
            state.requests[params["requestId"]] = (
                frame_id if isinstance(frame_id, str) else None,
                loader_id if isinstance(loader_id, str) else None,
                str(request.get("method", "")),
                redact_url(str(request.get("url", ""))),
                str(params.get("type", "")),
            )
            while len(state.requests) > _ERR_REQUESTS_CAP:
                del state.requests[next(iter(state.requests))]

        def network_entry(request_id: str) -> dict[str, Any] | None:
            known = state.requests.get(request_id)
            if known is None:
                return None
            frame_id, loader_id, method, url, kind = known
            if loader_id is None or frame_id is None or frame_id != state.main_frame_id:
                return None
            return {"_k": "n", "_d": loader_id, "method": method, "url": url, "type": kind}

        def origin_now() -> str | None:
            page_now = page_ref()
            return None if page_now is None else self._doc_origin(page_now)

        def on_response(params: Any) -> None:
            status = params["response"]["status"]
            entry = network_entry(params["requestId"]) if _plain_int(status) and status >= 400 else None
            if entry is not None:
                entry["_o"] = origin_now()
                state.push({**entry, "status": status})

        def on_failed(params: Any) -> None:
            entry = network_entry(params["requestId"])
            if entry is not None:
                entry["_o"] = origin_now()
                state.push({**entry, "failed": str(params.get("errorText") or "failed")})
            state.requests.pop(params["requestId"], None)

        def on_navigated(params: Any) -> None:
            frame = params["frame"]
            if not frame.get("parentId"):
                state.main_frame_id = frame["id"]
                state.loader_id = frame.get("loaderId")

        cdp.on("Runtime.executionContextCreated", guarded(on_ctx_created))
        cdp.on("Runtime.executionContextsCleared", guarded(on_ctx_cleared))
        cdp.on("Runtime.exceptionThrown", guarded(on_exception))
        cdp.on("Runtime.consoleAPICalled", guarded(on_console))
        cdp.on("Network.requestWillBeSent", guarded(on_request))
        cdp.on("Network.responseReceived", guarded(on_response))
        cdp.on("Network.loadingFailed", guarded(on_failed))
        cdp.on("Page.frameNavigated", guarded(on_navigated))
        try:
            await cdp.send("Page.enable")
            tree = await cdp.send("Page.getFrameTree")
            frame = tree["frameTree"]["frame"]
            state.main_frame_id = frame["id"]
            state.loader_id = frame.get("loaderId")
            await cdp.send("Network.enable")
            await cdp.send("Runtime.enable")
        except Exception:
            with contextlib.suppress(Exception):
                await cdp.detach()
            raise

    def _doc_origin(self, page: Page) -> str | None:
        """Origin of the current local document (virtual view or allowlisted address), else None."""
        if is_virtual_origin(page.url):
            return VIRTUAL_ORIGIN
        origins = self._origins_of(page, page.url)
        return sorted(origins)[0] if origins else None

    @staticmethod
    def _doc_ids(state: _ErrState) -> tuple[int | None, str | None]:
        return state.current_ctx(), state.loader_id

    async def _send_device(self, cdp: CDPSession, cfg: dict[str, Any]) -> None:
        """Send the CDP override commands described by ``cfg`` (kind + params)."""
        kind = cfg["kind"]
        if kind == "desktop":
            await cdp.send("Emulation.clearDeviceMetricsOverride")
            await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": False})
            await cdp.send("Emulation.setUserAgentOverride", {"userAgent": cfg["ua"]})
            return
        await cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": cfg["width"],
                "height": cfg["height"],
                "deviceScaleFactor": cfg["dpr"],
                "mobile": cfg["mobile"],
                "screenWidth": cfg["screenWidth"],
                "screenHeight": cfg["screenHeight"],
            },
        )
        if cfg["touch"]:
            await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        else:
            await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": False})
        await cdp.send("Emulation.setUserAgentOverride", {"userAgent": cfg["ua"]})

    async def device(self, sess: _Session, args: dict[str, Any]) -> dict[str, Any]:
        page = await self.page(sess, args["tabId"])
        preset = str(args["preset"])
        width = args.get("width")
        height = args.get("height")
        if preset == "custom" and (not isinstance(width, int) or not isinstance(height, int)):
            raise BrowserError("custom preset requires width and height between 200 and 3840.")
        entry = self._device.get(page)
        cdp = entry["cdp"] if entry is not None else await page.context.new_cdp_session(page)
        try:
            default_ua = cast(str, (await cdp.send("Browser.getVersion"))["userAgent"])
            desktop_ua, mobile_ua, tablet_ua = _device_uas(default_ua)
            cfg: dict[str, Any]
            if preset == "desktop":
                cfg = {"kind": "desktop", "ua": desktop_ua}
            elif preset == "mobile":
                cfg = {
                    "kind": "mobile",
                    "width": 390,
                    "height": 844,
                    "dpr": 3,
                    "mobile": True,
                    "touch": True,
                    "screenWidth": 390,
                    "screenHeight": 844,
                    "ua": mobile_ua,
                }
            elif preset == "tablet":
                cfg = {
                    "kind": "tablet",
                    "width": 820,
                    "height": 1180,
                    "dpr": 2,
                    "mobile": True,
                    "touch": True,
                    "screenWidth": 820,
                    "screenHeight": 1180,
                    "ua": tablet_ua,
                }
            else:
                cfg = {
                    "kind": "custom",
                    "width": width,
                    "height": height,
                    "dpr": 1,
                    "mobile": False,
                    "touch": False,
                    "screenWidth": width,
                    "screenHeight": height,
                    "ua": desktop_ua,
                }
            await self._send_device(cdp, cfg)
        except BaseException:
            if entry is None:
                with contextlib.suppress(Exception):
                    await cdp.detach()
            raise
        if preset == "desktop":
            # Detaching the session that owns the overrides clears them all.
            self._unhook_device(page)
            self._device.pop(page, None)
            with contextlib.suppress(Exception):
                await cdp.detach()
            await page.wait_for_timeout(100)  # let the cleared override re-layout before measuring
        elif entry is None:
            self._device[page] = {"cdp": cdp, "cfg": cfg}
            self._hook_device(page)
        else:
            entry["cfg"] = cfg
        view = await self._measure_viewport(page)
        return {
            "tabId": args["tabId"],
            "preset": preset,
            "viewport": {"width": round(view["width"]), "height": round(view["height"])},
        }

    def _hook_device(self, page: Page) -> None:
        if page in self._device_hooked:
            return
        self._device_hooked.add(page)

        def on_navigated(frame: Frame) -> None:
            if frame is page.main_frame:
                asyncio.create_task(self._reapply_device(page, wait=True))  # noqa: RUF006 - best-effort

        def on_load(_page: Page) -> None:
            asyncio.create_task(self._reapply_device(page, wait=False))  # noqa: RUF006 - best-effort

        self._device_hooks[page] = [("framenavigated", on_navigated), ("load", on_load)]
        page.on("framenavigated", on_navigated)
        page.on("load", on_load)

    def _unhook_device(self, page: Page) -> None:
        self._device_hooked.discard(page)
        for event, handler in self._device_hooks.pop(page, []):
            with contextlib.suppress(Exception):
                page.remove_listener(event, handler)

    async def _reapply_device(self, page: Page, *, wait: bool) -> None:
        """Best-effort: re-send the stored preset after a navigation commit; never raises."""
        entry = self._device.get(page)
        if entry is None or page.is_closed():
            return
        if wait:
            # Chromium resets the metrics override at commit; defer past it.
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            entry = self._device.get(page)
            if entry is None or page.is_closed():
                return
        with contextlib.suppress(Exception):
            try:
                await self._send_device(entry["cdp"], entry["cfg"])
            except Exception:
                # Session died (renderer swap): recreate it and re-send.
                with contextlib.suppress(Exception):
                    await entry["cdp"].detach()
                cdp = await page.context.new_cdp_session(page)
                entry["cdp"] = cdp
                await self._send_device(cdp, entry["cfg"])

    async def errors(self, sess: _Session, args: dict[str, Any]) -> dict[str, Any]:
        page = await self.page(sess, args["tabId"])
        origin = self._doc_origin(page)
        if origin is None:
            raise BrowserError(_ERRORS_LOCAL_ONLY)
        try:
            await self._watch_errors(sess, page)
        except Exception:
            raise BrowserError(CHANGED) from None
        state = self._err_watch[page]
        ids = self._doc_ids(state)
        ctx_id, loader_id = ids
        kept = [
            entry
            for entry in state.ring
            if entry.get("_o") in (None, origin)
            and (
                (entry["_k"] == "c" and ctx_id is not None and entry["_d"] == ctx_id)
                or (entry["_k"] == "n" and loader_id is not None and entry["_d"] == loader_id)
            )
        ]
        limit = min(max(int(args.get("limit") or 50), 1), 100)
        entries = [{k: v for k, v in e.items() if not k.startswith("_")} for e in kept[-limit:]]
        if page.is_closed() or self._doc_origin(page) != origin or self._doc_ids(state) != ids:
            raise BrowserError(CHANGED)
        return {"tabId": args["tabId"], "total": len(kept), "origin": origin, "entries": entries}

    def _record_visit(self, sess: _Session, page: Page, url: str) -> None:
        url = _visit_key(url)
        sess.visited[url] = {"url": url, "title": ""}
        while len(sess.visited) > _VISITED_CAP:
            del sess.visited[next(iter(sess.visited))]
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.create_task(self._backfill_title(sess, page, url))  # noqa: RUF006 - best-effort, the loop keeps it alive

    async def _backfill_title(self, sess: _Session, page: Page, url: str) -> None:
        try:
            title = (await page.title())[:120]
        except Exception:
            title = ""
        if url in sess.visited:
            sess.visited[url]["title"] = title

    def _new_visits(self, sess: _Session, before: set[str]) -> list[dict[str, str]]:
        return [sess.visited[k] for k in sess.visited if k not in before]

    def _active(self, handoff: _Handoff) -> bool:
        return handoff.status in ("waiting", "adopting")

    def _pinned(self, session: str) -> bool:
        return any(self._active(h) and h.session == session for h in self._handoffs.values())

    @staticmethod
    def _url_origin(url: str) -> str:
        found = _endpoint(url)
        return "unknown" if found is None else f"{found[0]}://{_bracketed(found[1])}:{found[2]}"

    def _handoff_audit(self, handoff: _Handoff, outcome: str) -> None:
        """Audit line for a hand-off event: origin only, never the code or the reason."""
        try:
            if load_settings().audit:
                audit_log.write_audit(
                    tool="handoff",
                    session=handoff.session,
                    origin=handoff.origin,
                    search=False,
                    outcome=outcome,
                    suspicious=[],
                )
        except Exception:
            _log.debug("hand-off audit failed")

    @staticmethod
    async def _fix_code_window(context: BrowserContext, window: Page) -> None:
        """Put the code window at fixed bounds (normal state, top-left) and verify them; raises if not applied.

        Only the constant bounds go over CDP, never the code or any hand-off text.
        """
        cdp = await context.new_cdp_session(window)
        try:
            found = await cdp.send("Browser.getWindowForTarget")
            window_id = found["windowId"]
            await cdp.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}})
            await cdp.send(
                "Browser.setWindowBounds",
                {"windowId": window_id, "bounds": {"windowState": "normal", **_HANDOFF_WINDOW_BOUNDS}},
            )
            bounds = (await cdp.send("Browser.getWindowForTarget"))["bounds"]
            if bounds.get("windowState", "normal") != "normal" or any(
                bounds.get(key) != value for key, value in _HANDOFF_WINDOW_BOUNDS.items()
            ):
                raise BrowserError("code window bounds not applied")
        finally:
            with contextlib.suppress(Exception):
                await cdp.detach()

    async def _close_window_context(self) -> None:
        """Close the code-window context once no active hand-off needs it."""
        context = self._handoff_context
        # open pages are code windows of starts still in flight: they keep the context alive
        if context is not None and not context.pages and not any(self._active(h) for h in self._handoffs.values()):
            self._handoff_context = None
            with contextlib.suppress(Exception):
                await context.close()

    async def _end_handoff(self, handoff: _Handoff, status: str) -> None:
        """Terminal path for everything except a correct code: the whole target context is closed, never adopted."""
        if handoff.status != "waiting":
            return
        handoff.status = status
        handoff.code = ""
        if handoff.task is not None and handoff.task is not asyncio.current_task():
            handoff.task.cancel()
        self._drop_origin_watch(handoff.page)
        self._handoff_audit(handoff, {"cancelled": "cancel", "expired": "expire"}.get(status, status))
        with contextlib.suppress(Exception):
            await handoff.context.close()
        window, handoff.window = handoff.window, None
        if window is not None:
            with contextlib.suppress(Exception):
                await window.close()
        await self._close_window_context()

    async def _expire_handoff(self, handoff: _Handoff) -> None:
        await asyncio.sleep(max(0.0, handoff.expires_at - time.monotonic()))
        await self._end_handoff(handoff, "expired")

    def _handoff_gone(self, handoff: _Handoff) -> None:
        # best-effort, the loop keeps it alive; losing the page, window or context cancels the hand-off
        asyncio.create_task(self._end_handoff(handoff, "cancelled"))  # noqa: RUF006

    @staticmethod
    def _handoff_html(handoff_id: str, code: str, reason: str, title: str, origin: str) -> str:
        e = html.escape
        return (
            "<!doctype html><meta charset=utf-8>"
            "<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            "<title>Roamr hand-off</title>"
            "<body style='font:14px sans-serif;margin:8px 12px;background:#fff;color:#000'>"
            "<p style='margin:0'>Completion code (type it when <code>roamr-mcp done</code> asks):</p>"
            "<pre style=\"margin:4px 0 8px;font:bold 48px/64px 'DejaVu Sans Mono',monospace;"
            f'letter-spacing:.25em;white-space:nowrap;color:#000;background:#fff">{e(code)}</pre>'
            f"<p style='margin:0 0 6px'>Run in a terminal: <code>roamr-mcp done {e(handoff_id)}</code></p>"
            "<p style='margin:0 0 6px'>Do what the agent asked in the separate hand-off tab.</p>"
            "<p style='margin:0 0 6px'><b>From the agent (untrusted text):</b> "
            f"<span style='overflow-wrap:anywhere'>{e(reason)}</span></p>"
            "<p style='margin:0'><b>Page opened for you (untrusted page data):</b> "
            f"<span style='overflow-wrap:anywhere'>{e(title)} {e(origin)}</span></p>"
            "</body>"
        )

    async def _wire_context(self, sess: _Session, context: BrowserContext) -> None:
        """Virtual-host route and refused downloads: the guards every agent context has."""

        async def route_local(route: Route) -> None:
            await self._route_local(sess, route)

        await context.route(f"https://{VIRTUAL_HOST}/**", route_local)

        async def on_download(download: Download) -> None:
            sys.stderr.write(f"Download refused: {redact_url(download.url)}\n")
            with contextlib.suppress(Exception):
                await download.cancel()

        context.on("download", on_download)

    def _prune_handoffs(self, sess: _Session) -> None:
        """Bound hand-off state: drop old finished records and close adopted contexts that hold no tabs."""
        finished = [key for key, h in self._handoffs.items() if not self._active(h)]
        for key in finished[:-_HANDOFF_KEEP]:
            del self._handoffs[key]
        for context in [c for c in sess.adopted if not c.pages]:
            sess.adopted.remove(context)
            asyncio.create_task(context.close())  # noqa: RUF006 - best-effort

    async def _handoff_target(self, sess: _Session, href: str) -> tuple[BrowserContext, Page, asyncio.Event]:
        """A fresh context (own cookies, no siblings, no opener) with the page loaded under the normal guards."""
        browser = await self._launch()
        context = await browser.new_context(no_viewport=True, accept_downloads=False)
        lost = asyncio.Event()  # set if the context closes before the hand-off record has its own handlers
        page: Page | None = None

        def on_close(_context: BrowserContext) -> None:
            lost.set()
            if page is not None:
                self._drop_origin_watch(page)

        context.on("close", on_close)
        try:
            await self._wire_context(sess, context)
            page = await context.new_page()
            self._watch_origin(page)
            refusals_before = self._proxy.refusal_count if self._proxy is not None else 0
            started = time.time()
            try:
                status = await self._goto(page, href)
            except Exception as error:
                raise self._refusal(href, started) or self._goto_failure(href, error) from None
            refused = self._refused_page(page.url, status, refusals_before, started)
            if refused is not None:
                raise refused
            if not self._visible(page.url, load_settings()):
                raise BrowserError(HIDDEN)
        except BaseException:
            if page is not None:
                self._drop_origin_watch(page)
            with contextlib.suppress(Exception):
                await context.close()
            raise
        return context, page, lost

    async def _handoff_start(self, sess: _Session, session: str, args: dict[str, Any]) -> dict[str, Any]:
        reason = args.get("reason")
        minutes = args.get("timeoutMinutes", _HANDOFF_DEFAULT_MINUTES)
        if not isinstance(reason, str) or not 1 <= len(reason) <= _HANDOFF_REASON_MAX:
            raise BrowserError(f"Give a reason of 1 to {_HANDOFF_REASON_MAX} characters.")
        if not _plain_int(minutes) or not 1 <= minutes <= _HANDOFF_MAX_MINUTES:
            raise BrowserError(f"timeoutMinutes must be 1 to {_HANDOFF_MAX_MINUTES}.")
        url, tab_id = args.get("url"), args.get("tabId")
        title = ""
        if url is None and tab_id is not None:
            source = await self.page(sess, tab_id)  # read only: the source tab is never touched
            url = source.url
            with contextlib.suppress(Exception):
                title = clean_text((await source.title())[:120])[0]
        if not isinstance(url, str):
            raise BrowserError("Give a url or the tabId of the page to hand over.")
        href = self._open_target(url, cwd=sess.cwd, view_dirs=sess.view_dirs)
        if not agent_visible(href, load_settings().blocked, None):
            raise BrowserError(HIDDEN)
        owner = self.contexts.get(session, sess)
        self._prune_handoffs(owner)
        if sum(1 for h in self._handoffs.values() if self._active(h)) >= _HANDOFF_MAX_ACTIVE:
            raise BrowserError("Too many hand-offs in progress.")
        pending = sum(1 for h in self._handoffs.values() if h.session == session and self._active(h))
        if len(owner.adopted) + pending + self._handoff_starting[session] >= _ADOPTED_CAP:
            raise BrowserError("Too many hand-off tabs are still open; close some first.")
        self._handoff_starting[session] += 1
        try:
            return await self._open_handoff(
                sess, session, href, title, reason, minutes, source_tab_id=tab_id if isinstance(tab_id, str) else None
            )
        finally:
            self._handoff_starting[session] -= 1
            if not self._handoff_starting[session]:
                del self._handoff_starting[session]

    async def _open_handoff(
        self,
        sess: _Session,
        session: str,
        href: str,
        title: str,
        reason: str,
        minutes: int,
        *,
        source_tab_id: str | None,
    ) -> dict[str, Any]:
        origin = self._url_origin(href)
        handoff_id = uuid4().hex[:12]
        code = "".join(secrets.choice(_HANDOFF_ALPHABET) for _ in range(_HANDOFF_CODE_LEN))
        clean_reason = clean_text(reason)[0]
        window: Page | None = None
        context: BrowserContext | None = None
        try:
            # The code window first: if it cannot open, nothing else was started.
            async with self._window_lock:
                if self._handoff_context is None:
                    browser = await self._launch()
                    self._handoff_context = await browser.new_context(no_viewport=True, accept_downloads=False)
                window = await self._handoff_context.new_page()
            await self._fix_code_window(self._handoff_context, window)  # bounds first: no code drawn before this
            await window.set_content(self._handoff_html(handoff_id, code, clean_reason, title, origin))
        except Exception:
            if window is not None:
                with contextlib.suppress(Exception):
                    await window.close()
            await self._close_window_context()
            raise BrowserError(_HANDOFF_WINDOW) from None
        try:
            context, page, lost = await self._handoff_target(sess, href)
        except BaseException:
            with contextlib.suppress(Exception):
                await window.close()
            await self._close_window_context()
            raise
        handoff = _Handoff(
            session=session,
            context=context,
            page=page,
            code=code,
            reason=clean_reason,
            origin=origin,
            expires_at=time.monotonic() + minutes * 60,
            expires_iso=(datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(),
            window=window,
            source_tab_id=source_tab_id,
        )
        self._handoffs[handoff_id] = handoff
        page.on("close", lambda _page: self._handoff_gone(handoff))
        window.on("close", lambda _page: self._handoff_gone(handoff))
        context.on("close", lambda _context: self._handoff_gone(handoff))
        if (
            lost.is_set() or window.is_closed() or page.is_closed()
        ):  # lost while the target loaded: before the handlers existed
            await self._end_handoff(handoff, "cancelled")
            raise BrowserError(_HANDOFF_WINDOW)
        handoff.task = asyncio.create_task(self._expire_handoff(handoff))
        self._handoff_audit(handoff, "start")
        return {"handoffId": handoff_id, "status": "waiting", "expiresAt": handoff.expires_iso}

    def _own_handoff(self, session: str, args: dict[str, Any]) -> tuple[str, _Handoff]:
        handoff_id = args.get("handoffId")
        handoff = self._handoffs.get(handoff_id) if isinstance(handoff_id, str) else None
        if handoff is None or handoff.session != session or not isinstance(handoff_id, str):
            raise BrowserError(_HANDOFF_NOT_FOUND)
        return handoff_id, handoff

    async def handoff(self, sess: _Session, session: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.headless:
            raise BrowserError(_HANDOFF_VISIBLE)
        action = args.get("action")
        if action == "start":
            return await self._handoff_start(sess, session, args)
        if action not in ("status", "cancel"):
            raise BrowserError("Unknown hand-off action.")
        handoff_id, handoff = self._own_handoff(session, args)
        if action == "cancel":
            await self._end_handoff(handoff, "cancelled")
        result: dict[str, Any] = {
            "handoffId": handoff_id,
            "status": "waiting" if handoff.status == "adopting" else handoff.status,
            "expiresAt": handoff.expires_iso,
        }
        if handoff.status == "done" and handoff.tab_id is not None:
            result["tabId"] = handoff.tab_id
            if handoff.evicted_tab_id is not None:
                result["evictedTabId"] = handoff.evicted_tab_id
        return result

    def handoff_list(self) -> list[dict[str, str]]:
        return [
            {"handoffId": key, "origin": h.origin, "expiresAt": h.expires_iso}
            for key, h in self._handoffs.items()
            if h.status == "waiting"
        ]

    async def _adopt(self, handoff: _Handoff) -> None:
        """Hand the target context to its owning session; nothing is published unless every step succeeded."""
        owner = self.contexts.get(handoff.session)
        context, page = handoff.context, handoff.page
        if owner is None or page.is_closed():
            raise BrowserError(_HANDOFF_FAILED)
        for popup in [p for p in context.pages if p is not page]:  # the human's leftovers are never handed over
            await popup.close()  # a failure fails the adoption: no popup is ever handed over

        def ready() -> bool:
            return (
                self.contexts.get(handoff.session) is owner
                and not page.is_closed()
                and all(p is page for p in context.pages)
                and self._visible(page.url, load_settings())
            )

        if not ready():
            raise BrowserError(_HANDOFF_FAILED)
        # The target is not in the session yet; protect the source from eviction.
        source = owner.pages.get(handoff.source_tab_id) if handoff.source_tab_id is not None else None
        evicted = await self._enforce_tab_cap(owner, exclude=source, reserve=1)
        if not ready():
            raise BrowserError(_HANDOFF_FAILED)
        self._watch(owner, page)
        await self._watch_errors_quiet(owner, page)
        if not ready() or len(self._visible_tab_pages(owner)) >= _TAB_CAP:
            await self._forget_page(owner, page, None)
            raise BrowserError(_HANDOFF_FAILED)
        # publish (no await from here on)
        self._watch_context(owner, context)
        owner.adopted.append(context)
        owner.opened.add(page)
        owner.last_used = time.monotonic()
        owner.tab_use[page] = owner.last_used
        handoff.tab_id = self._id(owner.pages, page, "tab")
        handoff.evicted_tab_id = evicted["tabId"] if evicted is not None else None
        handoff.status = "done"

    async def handoff_done(self, args: dict[str, Any]) -> dict[str, str]:
        """Human completion (CLI, no session): the only path that gives the agent the tab."""
        handoff_id, code = args.get("handoffId"), args.get("code")
        handoff = self._handoffs.get(handoff_id) if isinstance(handoff_id, str) else None
        if handoff is None or handoff.status != "waiting" or not isinstance(code, str):
            raise BrowserError(_HANDOFF_NOT_FOUND)
        if time.monotonic() >= handoff.expires_at:
            await self._end_handoff(handoff, "expired")
            raise BrowserError(_HANDOFF_NOT_FOUND)
        if not handoff.code or not secrets.compare_digest(code.strip().upper().encode(), handoff.code.encode()):
            handoff.attempts += 1
            if handoff.attempts >= _HANDOFF_ATTEMPTS:
                await self._end_handoff(handoff, "cancelled")
                raise BrowserError("Wrong code. Too many attempts: the hand-off was cancelled and its tab closed.")
            raise BrowserError(f"Wrong code. {_HANDOFF_ATTEMPTS - handoff.attempts} attempts left.")
        handoff.status = "adopting"  # no await since the check: expiry, cancel and window loss cannot interleave
        handoff.code = ""
        if handoff.task is not None:
            handoff.task.cancel()
        try:
            await self._adopt(handoff)
        except BaseException as error:
            handoff.status = "cancelled"
            self._drop_origin_watch(handoff.page)
            self._handoff_audit(handoff, "cancel")
            with contextlib.suppress(Exception):
                await handoff.context.close()
            window, handoff.window = handoff.window, None
            if window is not None:
                with contextlib.suppress(Exception):
                    await window.close()
            await self._close_window_context()
            if isinstance(error, BrowserError) or not isinstance(error, Exception):
                raise
            raise BrowserError(_HANDOFF_FAILED) from None
        self._handoff_audit(handoff, "done")
        window, handoff.window = handoff.window, None
        if window is not None:
            with contextlib.suppress(Exception):
                await window.close()
        await self._close_window_context()
        return {"status": "done"}

    async def close(self) -> None:
        task, self._idle_task = self._idle_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for handoff in list(self._handoffs.values()):
            await self._end_handoff(handoff, "cancelled")
        context, self._handoff_context = self._handoff_context, None
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        browser, self.browser = self.browser, None
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        self.contexts = {}
        for entry in list(self._device.values()):
            with contextlib.suppress(Exception):
                await entry["cdp"].detach()
        self._device.clear()
        self._device_hooked.clear()
        self._device_hooks.clear()
        self._expired = set()
        playwright, self.playwright = self.playwright, None
        if playwright is not None:
            await playwright.stop()
        display, self.display = self.display, None
        if display is not None:
            await display.stop()
        await self._stop_proxy()
        reader, self._reader = self._reader, None
        if reader is not None:
            await reader.close()
        pdf, self._pdf = self._pdf, None
        if pdf is not None:
            await pdf.close()

    def _idle_sessions(self) -> list[str]:
        now = time.monotonic()
        return [
            key
            for key, sess in self.contexts.items()
            if now - sess.last_used >= _IDLE_SECONDS and not self._pinned(key)
        ]

    def _lru_session(self) -> str | None:
        free = [key for key in self.contexts if not self._pinned(key)]
        if not free:
            return None
        return min(free, key=lambda key: self.contexts[key].last_used)

    async def _evict(self, session: str, *, expired: bool) -> None:
        if self._pinned(session):
            return
        sess = self.contexts.pop(session, None)
        if sess is None:
            return
        for context in [sess.context, *sess.adopted]:
            with contextlib.suppress(Exception):
                await context.close()
        if expired:
            self._expired.add(session)

    async def _idle_sweeper(self) -> None:
        while True:
            await asyncio.sleep(_IDLE_SWEEP_SECONDS)
            for key in self._idle_sessions():
                await self._evict(key, expired=False)

    def _session_pages(self, sess: _Session) -> list[Page]:
        return [*sess.context.pages, *(page for context in sess.adopted for page in context.pages)]

    def _watch_context(self, sess: _Session, context: BrowserContext) -> None:
        def on_page(page: Page) -> None:
            self._watch(sess, page)
            # best-effort, the loop keeps it alive; errors() re-attaches if this fails
            asyncio.create_task(self._watch_errors_quiet(sess, page))  # noqa: RUF006

        context.on("page", on_page)

    async def _create_session(self, session: str) -> _Session:
        browser = await self._launch()
        context = await browser.new_context(no_viewport=True, accept_downloads=False)
        sess = _Session(context=context, last_used=time.monotonic())

        await self._wire_context(sess, context)
        self._watch_context(sess, context)
        for page in context.pages:
            self._watch(sess, page)
            with contextlib.suppress(Exception):
                await self._watch_errors(sess, page)
        if self.headless:
            try:
                await self._size_headless_window(context)
            except Exception:
                _log.exception("headless window sizing failed")
        return sess

    async def _session_context(self, session: str) -> _Session:
        if session in self.contexts:
            sess = self.contexts[session]
            sess.last_used = time.monotonic()
            return sess
        if session in self._expired:
            self._expired.discard(session)
            raise BrowserError(_SESSION_EXPIRED)
        for key in self._idle_sessions():
            await self._evict(key, expired=False)
        if len(self.contexts) >= _MAX_CONTEXTS:
            lru = self._lru_session()
            if lru is not None:
                await self._evict(lru, expired=True)
        sess = await self._create_session(session)
        self.contexts[session] = sess
        return sess

    def _visible(self, url: str, settings: Settings) -> bool:
        return agent_visible(url, settings.blocked, None)

    @staticmethod
    def _now_ms() -> int:
        return time.time_ns() // 1_000_000

    def _id(self, mapping: dict[str, Any], obj: Any, prefix: str) -> str:
        for key, item in mapping.items():
            if item is obj:
                return key
        key = f"{prefix}-{uuid4().hex[:12]}"
        mapping[key] = obj
        return key

    async def tabs(self, sess: _Session) -> list[dict[str, str]]:
        settings = load_settings()
        found = [page for page in self._session_pages(sess) if agent_visible(page.url, settings.blocked, None)]
        for tab_id, page in list(sess.pages.items()):
            if page.is_closed():
                del sess.pages[tab_id]
        result: list[dict[str, str]] = []
        for page in found:
            result.append(
                {
                    "tabId": self._id(sess.pages, page, "tab"),
                    "title": await page.title(),
                    "url": page.url,
                }
            )
        return result

    async def page(self, sess: _Session, tab_id: str) -> Page:
        await self.tabs(sess)
        page = sess.pages.get(tab_id)
        if page is None or page.is_closed():
            raise BrowserError("Tab no longer available; call brave_tabs again.")
        sess.tab_use[page] = time.monotonic()
        return page

    async def frame(self, sess: _Session, tab_id: str, frame_id: str | None) -> tuple[Page, Frame, Settings]:
        page = await self.page(sess, tab_id)
        settings = load_settings()
        frame = sess.frames.get(frame_id) if frame_id else page.main_frame
        if frame is None or frame not in page.frames:
            raise BrowserError("Frame does not belong to this tab or was reloaded.")
        if not frame_visible(frame, settings.blocked, None):
            raise BrowserError(HIDDEN)
        return page, frame, settings

    def unchanged(self, page: Page, frame: Frame, settings: Settings) -> bool:
        return (
            not page.is_closed()
            and frame in page.frames
            and frame_visible(frame, settings.blocked, None)
            and self._visible(page.url, settings)
        )

    async def _read_text(self, page: Page, frame: Frame) -> _TextRead:
        """Run VISIBLE_TEXT in an isolated world (main frame) or the main world (fallback)."""
        cdp: CDPSession | None = None
        context_id = entry_id = None
        if frame is page.main_frame:
            try:
                cdp = await page.context.new_cdp_session(page)
                tree = await cdp.send("Page.getFrameTree")
                frame_id = tree["frameTree"]["frame"]["id"]
                world = await cdp.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": "roamr-detect"})
                context_id = world["executionContextId"]
                history = await cdp.send("Page.getNavigationHistory")
                entry_id = history["entries"][history["currentIndex"]]["id"]
            except Exception:
                if cdp is not None:
                    with contextlib.suppress(Exception):
                        await cdp.detach()
                cdp = None
        if cdp is None:
            try:
                value = await frame.evaluate(VISIBLE_TEXT)
            except Exception:
                raise BrowserError(CHANGED) from None
            return _TextRead(_coerce(value), None, None, None)
        try:
            res = await cdp.send(
                "Runtime.evaluate",
                {
                    "expression": VISIBLE_TEXT,
                    "contextId": context_id,
                    "returnByValue": True,
                    "awaitPromise": False,
                    "timeout": 5000,
                },
            )
            value = res.get("result", {}).get("value")
            if "exceptionDetails" in res or not isinstance(value, dict):
                raise BrowserError(CHANGED)
            return _TextRead(_coerce(value), cdp, context_id, entry_id)
        except Exception:
            with contextlib.suppress(Exception):
                await cdp.detach()
            raise BrowserError(CHANGED) from None

    async def _sensitive(self, page: Page, frame: Frame, element: ElementHandle | None) -> bool:
        """Fresh best-effort check: is the given element (or the focused one) a sensitive field?"""
        probe = uuid4().hex if element is not None else None
        if element is not None:
            try:
                await element.evaluate("(e, t) => e.setAttribute('data-roamr-probe', t)", probe)
            except Exception:
                raise BrowserError(CHANGED) from None
        try:
            return await self._sensitive_eval(page, frame, SENSITIVE_FOCUS.replace("__LOCATOR__", json.dumps(probe)))
        finally:
            if element is not None:
                with contextlib.suppress(Exception):
                    await element.evaluate("e => e.removeAttribute('data-roamr-probe')")

    async def _sensitive_eval(self, page: Page, frame: Frame, expression: str) -> bool:
        cdp: CDPSession | None = None
        context_id = None
        if frame is page.main_frame:
            try:
                cdp = await page.context.new_cdp_session(page)
                tree = await cdp.send("Page.getFrameTree")
                frame_id = tree["frameTree"]["frame"]["id"]
                world = await cdp.send(
                    "Page.createIsolatedWorld", {"frameId": frame_id, "worldName": "roamr-sensitive"}
                )
                context_id = world["executionContextId"]
            except Exception:
                if cdp is not None:
                    with contextlib.suppress(Exception):
                        await cdp.detach()
                cdp = None
        if cdp is None:
            try:
                return bool(await frame.evaluate(expression))
            except Exception:
                raise BrowserError(CHANGED) from None
        try:
            res = await cdp.send(
                "Runtime.evaluate",
                {"expression": expression, "contextId": context_id, "returnByValue": True, "timeout": 5000},
            )
            value = res.get("result", {}).get("value")
            if "exceptionDetails" in res or not isinstance(value, bool):
                raise BrowserError(CHANGED)
            return value
        except Exception:
            raise BrowserError(CHANGED) from None
        finally:
            with contextlib.suppress(Exception):
                await cdp.detach()

    async def _text_stable(self, page: Page, frame: Frame, tread: _TextRead) -> bool:
        """True when the document identity (and navigation entry) is unchanged since extraction."""
        probe = "({href: location.href, docId: performance.timeOrigin})"
        try:
            if tread.cdp is None:
                now = await frame.evaluate(probe)
            else:
                res = await tread.cdp.send(
                    "Runtime.evaluate", {"expression": probe, "contextId": tread.context_id, "returnByValue": True}
                )
                now = res.get("result", {}).get("value")
                history = await tread.cdp.send("Page.getNavigationHistory")
                if history["entries"][history["currentIndex"]]["id"] != tread.entry_id:
                    return False
            return (
                isinstance(now, dict)
                and now.get("href") == tread.data["href"]
                and now.get("docId") == tread.data["docId"]
            )
        except Exception:
            return False

    async def _article_reader(self) -> Reader:
        """The shared article worker, started lazily on first use."""
        if self._reader is None:
            self._reader = Reader()
            await self._reader.start()
        return self._reader

    async def _pdf_client(self) -> Pdf:
        """The shared PDF worker, started lazily on first use."""
        if self._pdf is None:
            self._pdf = Pdf()
            await self._pdf.start()
        return self._pdf

    async def _read_article(
        self, sess: _Session, page: Page, frame: Frame, settings: Settings, args: dict[str, Any], tab_id: str
    ) -> dict[str, Any]:
        """Article mode: the frame's HTML through the article worker. No controls, no frames."""
        try:
            extracted = await frame.evaluate(SOURCE)
        except Exception:
            raise BrowserError(CHANGED) from None
        source_href: str = extracted["href"]
        html: str = extracted["html"]
        if not isinstance(source_href, str) or not isinstance(html, str):
            raise BrowserError(CHANGED)
        tread = await self._read_text(page, frame)
        try:
            if not self._visible(source_href, settings):
                raise BrowserError(CHANGED)
            if not self._visible(tread.data["href"], settings):
                raise BrowserError(CHANGED)
            if tread.data["href"] != source_href:
                raise BrowserError(CHANGED)
            reader = await self._article_reader()
            try:
                article = await reader.extract(html, tread.data["text"])
            except ArticleError as error:
                raise BrowserError(str(error)) from None
            body: str = article["body"]
            limit = min(args.get("maxChars", 6000), _READ_HARD_CAP)
            char_offset = args.get("charOffset", 0)
            text = body[char_offset : char_offset + limit]
            next_char_offset = char_offset + len(text) if char_offset + len(text) < len(body) else None
            if not await self._text_stable(page, frame, tread):
                raise BrowserError(CHANGED)
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            result: dict[str, Any] = {
                "tabId": tab_id,
                "frameId": self._id(sess.frames, frame, "frame"),
                "url": source_href,
                "charOffset": char_offset,
                "charsTotal": len(body),
                "nextCharOffset": next_char_offset,
                "text": text,
                "title": str(article.get("title") or ""),
                "author": str(article.get("author") or ""),
                "date": str(article.get("date") or ""),
                "articleHiddenRemoved": article.get("articleHiddenRemoved", 0),
                **self._bot_check_fields(source_href, html),
            }
            if engine_for(source_href) is not None:
                result["note"] = SEARCH_NOTE
            return result
        finally:
            if tread.cdp is not None:
                with contextlib.suppress(Exception):
                    await tread.cdp.detach()

    async def _read_pdf(
        self,
        sess: _Session,
        page: Page,
        frame: Frame,
        settings: Settings,
        args: dict[str, Any],
        tab_id: str,
        char_offset: int,
        limit: int,
    ) -> dict[str, Any]:
        """PDF mode: fetch the document bytes in an isolated world, extract text with the PDF worker.

        No controls, no frames: only the paged text plus the page-count fields.
        """
        cdp: CDPSession | None = None
        try:
            try:
                cdp = await page.context.new_cdp_session(page)
                tree = await cdp.send("Page.getFrameTree")
                frame_id = tree["frameTree"]["frame"]["id"]
                world = await cdp.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": "roamr-pdf"})
                context_id = world["executionContextId"]
                before = await _pdf_identity(cdp, context_id)
                res = await asyncio.wait_for(
                    cdp.send(
                        "Runtime.evaluate",
                        {
                            "expression": _PDF_FETCH_JS,
                            "contextId": context_id,
                            "returnByValue": True,
                            "awaitPromise": True,
                        },
                    ),
                    timeout=_PDF_FETCH_TIMEOUT,
                )
                value = res.get("result", {}).get("value")
                after = await _pdf_identity(cdp, context_id)
            except TimeoutError:
                raise BrowserError("Reading the PDF timed out.") from None
            except Exception:
                raise BrowserError(CHANGED) from None
            if before != after:
                raise BrowserError(CHANGED)
            if not isinstance(value, dict):
                raise BrowserError(CHANGED)
            error = value.get("error")
            if error == "too-large":
                raise BrowserError("PDF too large to read (over 20 MB).")
            if error is not None:
                raise BrowserError(CHANGED)  # a hostile page returned junk
            encoded = value.get("base64")
            if not isinstance(encoded, str):
                raise BrowserError(CHANGED)
            try:
                data = base64.b64decode(encoded)
            except Exception:
                raise BrowserError(CHANGED) from None
            if len(data) > MAX_PDF_BYTES:
                raise BrowserError("PDF too large to read (over 20 MB).")  # defense in depth
            pdf = await self._pdf_client()
            try:
                article = await pdf.extract(data)
            except PdfTooLarge:
                raise BrowserError("PDF too large to read (over 20 MB).") from None
            except PdfError as error:
                raise BrowserError(str(error)) from None
            try:
                final = await _pdf_identity(cdp, context_id)
            except Exception:
                raise BrowserError(CHANGED) from None
            if final != after:
                raise BrowserError(CHANGED)
            full: str = article["text"]
            text = full[char_offset : char_offset + limit]
            next_char_offset = char_offset + len(text) if char_offset + len(text) < len(full) else None
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            return {
                "tabId": tab_id,
                "frameId": self._id(sess.frames, frame, "frame"),
                "url": page.url,
                "charOffset": char_offset,
                "charsTotal": len(full),
                "nextCharOffset": next_char_offset,
                "pdfPages": int(article["pdfPages"]),
                "pdfPagesTruncated": bool(article["pdfPagesTruncated"]),
                "text": text,
                "title": str(article["title"]),
            }
        finally:
            if cdp is not None:
                with contextlib.suppress(Exception):
                    await cdp.detach()

    def _drain_dialogs(self, sess: _Session, page: Page, result: dict[str, Any]) -> dict[str, Any]:
        """Move the tab's pending dialogs into the result as ``dialogs`` (omitted when empty), then clear them."""
        pending = sess.dialogs.get(page)
        if pending:
            result["dialogs"] = list(pending)
            pending.clear()
        return result

    async def read(self, sess: _Session, args: dict[str, Any]) -> dict[str, Any]:
        tab_id: str = args["tabId"]
        frame_id: str | None = args.get("frameId")
        limit: int = min(args.get("maxChars", 6000), _READ_HARD_CAP)
        char_offset: int = args.get("charOffset", 0)
        control_offset: int = args.get("controlOffset", 0)
        max_controls: int = args.get("maxControls", 50)
        control_filter: str | None = args.get("controlFilter")
        source: bool = args.get("source", False)
        page, frame, settings = await self.frame(sess, tab_id, frame_id)
        mode = args.get("mode", "text")
        is_pdf = frame is page.main_frame and bool(self._pdf_doc.get(page, False))
        if is_pdf:
            if mode == "article" or source:
                raise BrowserError("This page is a PDF; use mode text (article and source are not supported for PDFs).")
            pdf_result = await self._read_pdf(sess, page, frame, settings, args, tab_id, char_offset, limit)
            return self._drain_dialogs(sess, page, pdf_result)
        if mode == "article":
            if source:
                raise BrowserError("mode article is incompatible with source:true; use mode text.")
            article_result = await self._read_article(sess, page, frame, settings, args, tab_id)
            return self._drain_dialogs(sess, page, article_result)
        if source:
            try:
                extracted = await frame.evaluate(SOURCE)
            except Exception:
                raise BrowserError(CHANGED) from None
            source_href: str = extracted["href"]
            html: str = extracted["html"]
            if not self._visible(source_href, settings):
                raise BrowserError(CHANGED)
            text = html[char_offset : char_offset + limit]
            next_char_offset = char_offset + len(text) if char_offset + len(text) < len(html) else None
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            frames = [
                {
                    "frameId": self._id(sess.frames, f, "frame"),
                    "url": f.url,
                    "main": f is page.main_frame,
                }
                for f in page.frames
                if frame_visible(f, settings.blocked, None)
            ]
            source_result: dict[str, Any] = {
                "tabId": tab_id,
                "frameId": self._id(sess.frames, frame, "frame"),
                "url": source_href,
                "charOffset": char_offset,
                "charsTotal": len(html),
                "nextCharOffset": next_char_offset,
                "html": text,
                "controlOffset": 0,
                "controlsTotal": 0,
                "nextControlOffset": None,
                "controls": [],
                "frames": frames,
                **self._bot_check_fields(source_href, html),
            }
            if engine_for(source_href) is not None:
                source_result["note"] = SEARCH_NOTE
            return self._drain_dialogs(sess, page, source_result)
        tread: _TextRead | None = None
        tread = await self._read_text(page, frame)
        try:
            result = await frame.evaluate_handle(COLLECT)
        except Exception:
            if tread.cdp is not None:
                with contextlib.suppress(Exception):
                    await tread.cdp.detach()
            raise BrowserError(CHANGED) from None
        controls: list[dict[str, Any]] = []
        try:
            try:
                extracted = await result.evaluate("r => ({href: r.href, text: r.text, items: r.items})")
            except Exception:
                raise BrowserError(CHANGED) from None
            href: str = extracted["href"]
            raw: str = extracted["text"]
            items: list[dict[str, Any]] = extracted["items"]
            if not self._visible(href, settings):
                raise BrowserError(CHANGED)
            if not self._visible(tread.data["href"], settings):
                raise BrowserError(CHANGED)
            if tread.data["href"] != href:
                raise BrowserError(CHANGED)
            full = strip_icons(tread.data["text"])
            text = full[char_offset : char_offset + limit]
            next_char_offset = char_offset + len(text) if char_offset + len(text) < len(full) else None
            chosen, controls_total, next_control_offset = page_controls(
                [{"index": index, **item} for index, item in enumerate(items)],
                control_offset=control_offset,
                max_controls=max_controls,
                control_filter=control_filter,
            )
            elements_handle = await result.get_property("elements")
            handles = await elements_handle.get_properties()
            chosen_indices = {str(item["index"]) for item in chosen}
            for key, handle in handles.items():
                if key not in chosen_indices:
                    await handle.dispose()
            for chosen_item in chosen:
                element = handles[str(chosen_item["index"])].as_element()
                if element is None:
                    raise BrowserError(CHANGED)
                item = {key: value for key, value in chosen_item.items() if key != "index"}
                controls.append({"element": element, "item": item})
            if not await self._text_stable(page, frame, tread):
                raise BrowserError(CHANGED)
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            frames = [
                {
                    "frameId": self._id(sess.frames, f, "frame"),
                    "url": f.url,
                    "main": f is page.main_frame,
                }
                for f in page.frames
                if frame_visible(f, settings.blocked, None)
            ]
            listed: list[dict[str, Any]] = []
            for control in controls:
                ref = f"ref-{uuid4()}"
                sess.refs[ref] = {
                    "element": control["element"],
                    "tabId": tab_id,
                    "frame": frame,
                    "description": control["item"],
                    "created": self._now_ms(),
                }
                listed.append({"ref": ref, **control["item"]})
            controls.clear()
            now = self._now_ms()
            for ref, item in list(sess.refs.items()):
                if now - item["created"] > _REF_TTL_MS or len(sess.refs) > _REF_CAP:
                    del sess.refs[ref]
                    with contextlib.suppress(Exception):
                        await item["element"].dispose()
            read_result: dict[str, Any] = {
                "tabId": tab_id,
                "frameId": self._id(sess.frames, frame, "frame"),
                "url": href,
                "charOffset": char_offset,
                "charsTotal": len(full),
                "nextCharOffset": next_char_offset,
                "text": text,
                "controlOffset": control_offset,
                "controlsTotal": controls_total,
                "nextControlOffset": next_control_offset,
                "controls": listed,
                "frames": frames,
                "hiddenTextRemoved": tread.data["hiddenTextRemoved"],
                "hiddenSample": tread.data["hiddenSample"],
                "hiddenSrOnly": tread.data["hiddenSrOnly"],
                **self._bot_check_fields(href, raw),
            }
            if tread.data["detectionCapped"]:
                read_result["detectionCapped"] = True
            if "botCheck" not in read_result:
                probable = self._probable_fields(href, strip_icons(raw), len(items))
                if probable:
                    read_result.update(probable)
                    await self._log_probable(page, href)
            if engine_for(href) is not None:
                read_result["note"] = SEARCH_NOTE
            return self._drain_dialogs(sess, page, read_result)
        finally:
            for control in controls:
                with contextlib.suppress(Exception):
                    await control["element"].dispose()
            with contextlib.suppress(Exception):
                await result.dispose()
            if tread is not None and tread.cdp is not None:
                with contextlib.suppress(Exception):
                    await tread.cdp.detach()

    async def wait(self, sess: _Session, args: dict[str, Any]) -> dict[str, Any]:
        """Wait for visible text (isolated world), a CSS-only selector or network idle; never returns page data."""
        tab_id: str = args["tabId"]
        frame_id: str | None = args.get("frameId")
        text: str | None = args.get("text")
        selector: str | None = args.get("selector")
        network_idle: bool = args.get("networkIdle") is True
        timeout: int = min(max(int(args.get("timeout") or _WAIT_DEFAULT_MS), _WAIT_MIN_MS), _WAIT_MAX_MS)
        if selector is not None and (selector.startswith(_SELECTOR_ENGINES) or ">>" in selector):
            raise BrowserError("selector must be plain CSS; engines such as text= and xpath= are not allowed.")
        page, frame, settings = await self.frame(sess, tab_id, frame_id)
        started = time.monotonic()
        met = False
        if text is not None:
            deadline = started + timeout / 1000
            while True:
                tread = await self._read_text(page, frame)
                try:
                    if text in strip_icons(tread.data["text"]):
                        met = True
                        break
                    if not await self._text_stable(page, frame, tread):
                        raise BrowserError(CHANGED)
                finally:
                    if tread.cdp is not None:
                        with contextlib.suppress(Exception):
                            await tread.cdp.detach()
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                await asyncio.sleep(min(_WAIT_POLL_MS / 1000, left))
        elif selector is not None:
            handle: ElementHandle | None = None
            try:
                handle = await frame.wait_for_selector(f"css={selector}", state="visible", timeout=timeout)
                met = handle is not None
            except PlaywrightTimeoutError:
                met = False
            finally:
                if handle is not None:
                    with contextlib.suppress(Exception):
                        await handle.dispose()
        elif network_idle:
            try:
                await frame.wait_for_load_state("networkidle", timeout=timeout)
                met = True
            except PlaywrightTimeoutError:
                met = False
        if not self.unchanged(page, frame, settings):
            raise BrowserError(CHANGED)
        return self._drain_dialogs(sess, page, {"met": met, "waitedMs": int((time.monotonic() - started) * 1000)})

    async def _settle_search_document(self, page: Page) -> None:
        """Wait for a quiet URL and document before starting the guarded search read."""
        previous: tuple[str, int | float] | None = None
        quiet_since = 0.0
        try:
            async with asyncio.timeout(2.5):
                while not page.is_closed():
                    url = page.url
                    identity = None
                    try:
                        probe = await page.main_frame.evaluate("({href: location.href, docId: performance.timeOrigin})")
                        if isinstance(probe, dict) and probe.get("href") == url == page.url:
                            doc_id = probe.get("docId")
                            if isinstance(doc_id, int | float) and not isinstance(doc_id, bool):
                                identity = (url, doc_id)
                    except Error:
                        pass  # A navigation can destroy the execution context between polls.
                    now = time.monotonic()
                    if identity != previous:
                        previous, quiet_since = identity, now
                    elif identity is not None and now - quiet_since >= 0.4:
                        return
                    await asyncio.sleep(0.05)
        except TimeoutError:
            pass
        raise BrowserError(CHANGED)

    async def _search_extract(self, page: Any, engine: str | None = None) -> dict[str, Any]:
        """Run SEARCH_RESULTS (isolated world when possible) and keep only results the visible text confirms.

        ``engine`` is the engine that actually responded; its own-host results are dropped.
        """
        frame = page.main_frame
        settings = load_settings()
        if not frame_visible(frame, settings.blocked, None):
            raise BrowserError(CHANGED)
        tread = await self._read_text(page, frame)
        try:
            if tread.cdp is not None:
                res = await tread.cdp.send(
                    "Runtime.evaluate",
                    {"expression": SEARCH_RESULTS, "contextId": tread.context_id, "returnByValue": True},
                )
                value = res.get("result", {}).get("value")
                if "exceptionDetails" in res or not isinstance(value, dict):
                    raise BrowserError(CHANGED)
            else:
                try:
                    value = await frame.evaluate(SEARCH_RESULTS)
                except Exception:
                    raise BrowserError(CHANGED) from None
                if not isinstance(value, dict):
                    raise BrowserError(CHANGED)
            results_raw = value.get("results")
            items: list[Any] = results_raw if isinstance(results_raw, list) else []
            candidates: list[dict[str, str]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                candidates.append(
                    {
                        "title": item["title"] if isinstance(item.get("title"), str) else "",
                        "url": item["url"] if isinstance(item.get("url"), str) else "",
                        "snippet": item["snippet"] if isinstance(item.get("snippet"), str) else "",
                    }
                )
            if not await self._text_stable(page, frame, tread):
                raise BrowserError(CHANGED)
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
        finally:
            if tread.cdp is not None:
                with contextlib.suppress(Exception):
                    await tread.cdp.detach()
        kept, dropped = filter_search_results(candidates, tread.data["text"], engine)
        return {"results": kept, "hiddenResultsRemoved": dropped}

    def _brave_notice_result(self, query: str, tried: list[str]) -> dict[str, Any]:
        """Zero-result shape carrying the Brave notice; no navigation and no cool-down change."""
        return {
            "tabId": "",
            "engine": "Brave",
            "tried": tried,
            "count": 0,
            "url": SEARCH_TEMPLATES["Brave"].replace("<query>", quote(query)),
            "note": self._search.brave_notice([t for t in tried if t != "Brave"]),
            "hiddenResultsRemoved": 0,
            "results": [],
        }

    async def search(
        self,
        sess: Any,
        args: dict[str, Any],
        *,
        session: str,
        screenshot_dirs: list[str],
        cwd: str | None,
        view_dirs: list[str],
    ) -> dict[str, Any]:
        """Open engine results pages in turn (at most 3 engines) and return the first page with results."""
        query = str(args["query"])
        max_results = int(args.get("maxResults", 8))
        requested = args.get("engine")
        first = requested if requested in ENGINES else ENGINES[0]
        if first == "Brave":
            return self._brave_notice_result(query, ["Brave"])
        cur = first if not self._search.cooling(first) else self._search.next_engine(first)
        engines: list[str] = []
        while cur is not None and len(engines) < 3:
            engines.append(cur)
            cur = self._search.next_engine(cur)
        tried: list[str] = []
        last_url = ""
        for engine in engines:
            if engine == "Brave":
                return self._brave_notice_result(query, [*tried, "Brave"])
            tried.append(engine)
            href = SEARCH_TEMPLATES[engine].replace("<query>", quote(query))
            last_url = href
            try:
                nav = await self.call(
                    "open",
                    {"url": href},
                    session=session,
                    screenshot_dirs=screenshot_dirs,
                    cwd=cwd,
                    view_dirs=view_dirs,
                )
            except BrowserError:
                continue  # the open path already recorded the cool-down and raised the block/refusal message
            tab_id = nav.get("tabId")
            page = await self.page(sess, tab_id)
            await self._settle_search_document(page)
            extracted = await self._search_extract(page, engine)
            results = extracted["results"]
            if results:
                results = results[:max_results]
                return {
                    "tabId": tab_id,
                    "engine": engine,
                    "tried": tried,
                    "count": len(results),
                    "url": href,
                    "note": SEARCH_NOTE,
                    "hiddenResultsRemoved": extracted["hiddenResultsRemoved"],
                    **self._bot_check_fields(page.url, ""),
                    "results": results,
                }
            if nav.get("botCheck"):
                self._search.record_bot_check(engine)
            with contextlib.suppress(Exception):
                await self.call(
                    "close",
                    {"tabId": tab_id},
                    session=session,
                    screenshot_dirs=screenshot_dirs,
                    cwd=cwd,
                    view_dirs=view_dirs,
                )
        return {
            "tabId": "",
            "engine": "",
            "tried": tried,
            "count": 0,
            "url": last_url,
            "note": SEARCH_NOTE,
            "hiddenResultsRemoved": 0,
            "results": [],
        }

    async def settle(self, page: _SettlablePage, ms: int = 0) -> None:
        if not ms:
            return
        until = time.monotonic() * 1000 + ms
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=ms)
        left = until - time.monotonic() * 1000
        if left > 0:
            with contextlib.suppress(Exception):
                await page.wait_for_timeout(left)

    async def _capture(
        self, page: Page, session: CDPSession, view: dict[str, float], e: float, *, fmt: str = "png"
    ) -> str:
        # `view` is a measured viewport; `e` is the effective scale (output px per CSS px).
        # Visible viewport (scrollbar excluded) at the visual-viewport offset. CDP output
        # width = clip.width * clip.scale * dpr, so clip.scale = e / dpr.
        clip = {
            "x": view["x"],
            "y": view["y"],
            "width": view["width"],
            "height": view["height"],
            "scale": e / view["dpr"],
        }
        if fmt == "jpeg":
            result = await session.send("Page.captureScreenshot", {"format": "jpeg", "quality": 85, "clip": clip})
        else:
            result = await session.send("Page.captureScreenshot", {"format": "png", "clip": clip})
        return cast(str, result["data"])

    async def _capture_timed(
        self, page: Page, session: CDPSession, view: dict[str, float], e: float, *, fmt: str = "png"
    ) -> str:
        try:
            return await asyncio.wait_for(self._capture(page, session, view, e, fmt=fmt), timeout=8)
        except TimeoutError:
            raise BrowserError("Screenshot timed out.") from None
        finally:
            with contextlib.suppress(Exception):
                await session.detach()

    async def _capture_full_page(
        self, cdp: CDPSession, width: float, height: float, e: float, dpr: float, quality: int
    ) -> str:
        """One full-page JPEG capture: top-left origin, ``height`` CSS px tall, scaled ``e``."""
        clip = {"x": 0, "y": 0, "width": width, "height": height, "scale": e / dpr}
        result = await cdp.send(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": quality, "clip": clip, "captureBeyondViewport": True},
        )
        return cast(str, result["data"])

    async def _capture_full_page_timed(
        self, cdp: CDPSession, width: float, height: float, e: float, dpr: float, quality: int
    ) -> str:
        # The caller owns the session and detaches it; this only adds the timeout.
        try:
            return await asyncio.wait_for(self._capture_full_page(cdp, width, height, e, dpr, quality), timeout=8)
        except TimeoutError:
            raise BrowserError("Screenshot timed out.") from None

    def _audit_screenshot(self, session: str, page: Page, data: bytes) -> None:
        """Best-effort audit copy of a screenshot; a write failure is logged, never raised."""
        try:
            now = datetime.now(UTC)
            root = screenshot_roots([])[0]  # the DEFAULT screenshot folder (not the request dirs)
            directory = root / "_audit" / now.strftime("%Y-%m-%d") / _session_hash(session)
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            number = _next_audit_number(directory)
            write_screenshot(directory, [], f"{number:03d}.png", data, overwrite=False)
            line = f"{now.isoformat()} {redact_url(page.url)}\n"
            fd = os.open(directory / "index.txt", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except Exception:
            _log.exception("audit screenshot write failed")

    async def shot(self, page: Page, width: int | None, *, session: str, full_page: bool = False) -> dict[str, Any]:
        settings = load_settings()
        if embeds_forbidden(page, settings.blocked, None):
            raise BrowserError("This page embeds a site blocked for agents; screenshots are disabled on it.")
        if full_page:
            return await self._shot_full_page(page, width, session)
        view = await self._measure_viewport(page)
        css_width, css_height = view["width"], view["height"]
        e = _effective_scale(width, css_width, css_height, view["dpr"])
        cdp = await page.context.new_cdp_session(page)
        data = await self._capture_timed(page, cdp, view, e, fmt="jpeg" if width else "png")
        if page.is_closed() or not self._visible(page.url, settings) or embeds_forbidden(page, settings.blocked, None):
            raise BrowserError(CHANGED)
        buffer = base64.b64decode(data)
        if self._screenshot_log:
            self._audit_screenshot(session, page, buffer)
        self._shot_scale[page] = {"scale": e, "cssWidth": round(css_width), "cssHeight": round(css_height)}
        return {
            "buffer": buffer,
            "mimeType": "image/jpeg" if width else "image/png",
            "scale": e,
            "viewport": {"width": round(css_width), "height": round(css_height)},
            "imageWidth": round(css_width * e),
            "imageHeight": round(css_height * e),
        }

    async def _shot_full_page(self, page: Page, width: int | None, session: str) -> dict[str, Any]:
        """Full-page JPEG for reading: whole scrollable page from the top, output height capped at 4096 px."""
        settings = load_settings()
        view = await self._measure_viewport(page)
        css_w, css_h, dpr = view["width"], view["height"], view["dpr"]
        doc = cast(dict[str, Any], await page.evaluate("() => ({h: document.documentElement.scrollHeight})"))
        page_h = float(doc["h"])
        out_w = width if width is not None else min(1280, round(css_w * dpr))
        e = out_w / css_w
        clip_h = min(page_h, _FULL_PAGE_SHOT_MAX_HEIGHT / e)
        clipped = page_h > clip_h
        cdp = await page.context.new_cdp_session(page)
        try:
            raw = await self._capture_full_page_timed(cdp, css_w, clip_h, e, dpr, 80)
            buffer = base64.b64decode(raw)
            if len(buffer) > _FULL_PAGE_SHOT_MAX_BYTES:
                raw = await self._capture_full_page_timed(cdp, css_w, clip_h, e, dpr, 60)
                buffer = base64.b64decode(raw)
            if len(buffer) > _FULL_PAGE_SHOT_MAX_BYTES:
                raise BrowserError("Full-page screenshot too large.")
        finally:
            with contextlib.suppress(Exception):
                await cdp.detach()
        if page.is_closed() or not self._visible(page.url, settings) or embeds_forbidden(page, settings.blocked, None):
            raise BrowserError(CHANGED)
        if self._screenshot_log:
            self._audit_screenshot(session, page, buffer)
        return {
            "buffer": buffer,
            "mimeType": "image/jpeg",
            "scale": e,
            "viewport": {"width": round(css_w), "height": round(css_h)},
            "imageWidth": out_w,
            "imageHeight": round(clip_h * e),
            "clipped": clipped,
            "pageHeight": round(page_h),
        }

    async def _attach_screenshot(
        self, page: Page, result: dict[str, Any], screenshot: object, *, session: str
    ) -> dict[str, Any]:
        """Attach a screenshot to an action result, or mark it refused. Returns `result`."""
        if screenshot is None or screenshot is False:
            return result
        if screenshot is True:
            width: int | None = None
        elif isinstance(screenshot, int) and not isinstance(screenshot, bool):
            if not 320 <= screenshot <= 1280:
                raise BrowserError("Screenshot width must be between 320 and 1280.")
            width = screenshot
        else:
            return result
        try:
            shot = await self.shot(page, width, session=session)
            result["image"] = base64.b64encode(shot["buffer"]).decode("ascii")
            result["mimeType"] = shot["mimeType"]
            result["scale"] = shot["scale"]
            result["viewport"] = shot["viewport"]
            result["imageWidth"] = shot["imageWidth"]
            result["imageHeight"] = shot["imageHeight"]
        except BrowserError as error:
            result["screenshot"] = f"refused: {error}"
        return result

    async def _save_shot(self, page: Page, *, full_page: bool, width: int | None, fmt: str) -> tuple[bytes, int, int]:
        settings = load_settings()
        if embeds_forbidden(page, settings.blocked, None):
            raise BrowserError("This page embeds a site blocked for agents; screenshots are disabled on it.")
        if full_page:
            dims = await page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight})"
            )
            height = min(dims["h"], _FULL_PAGE_MAX_HEIGHT)
            kind = cast(Literal["jpeg", "png", "webp"], fmt)
            if dims["h"] > _FULL_PAGE_MAX_HEIGHT:
                # full_page stays on: without it Playwright trims the clip to the viewport.
                clip: FloatRect = {"x": 0, "y": 0, "width": dims["w"], "height": height}
                data = await page.screenshot(type=kind, full_page=True, clip=clip)
            else:
                data = await page.screenshot(type=kind, full_page=True)
            if len(data) > _FULL_PAGE_MAX_BYTES:
                raise BrowserError("Screenshot too large.")
            dpr = (await self._measure_viewport(page))["dpr"]
            return data, round(dims["w"] * dpr), round(height * dpr)
        view = await self._measure_viewport(page)
        # Native resolution by default (e = dpr); an explicit width never upscales past native.
        e = view["dpr"] if width is None else min(view["dpr"], width / view["width"])
        session = await page.context.new_cdp_session(page)
        try:
            raw = await asyncio.wait_for(self._capture(page, session, view, e, fmt=fmt), timeout=8)
        except TimeoutError:
            raise BrowserError("Screenshot timed out.") from None
        finally:
            with contextlib.suppress(Exception):
                await session.detach()
        return base64.b64decode(raw), round(view["width"] * e), round(view["height"] * e)

    async def element(self, sess: _Session, tab_id: str, ref: str, upload: bool = False) -> ElementHandle:
        await self.page(sess, tab_id)
        item = sess.refs.get(ref)
        if item is None or item["tabId"] != tab_id or self._now_ms() - item["created"] > _REF_TTL_MS:
            raise BrowserError("Stale reference or reference from another tab; call brave_read again.")
        frame = cast(Frame, item["frame"])
        element = cast(ElementHandle, item["element"])
        if frame not in frame.page.frames or (
            not await element.is_visible() and not (upload and item["description"].get("type") == "file")
        ):
            raise BrowserError("Element is no longer visible.")
        settings = load_settings()
        if not frame_visible(frame, settings.blocked, None):
            raise BrowserError(HIDDEN)
        current = await element.evaluate(DESCRIBE)
        if current["tag"] != item["description"]["tag"] or current["label"] != item["description"]["label"]:
            raise BrowserError("Element has changed; call brave_read again.")
        return element

    async def _measure_viewport(self, page: Page) -> dict[str, float]:
        """Measured page viewport: CSS width/height (scrollbar excluded), dpr, visual-viewport x/y."""
        return cast(dict[str, float], await page.evaluate(_MEASURE_VIEWPORT))

    async def viewport(self, page: Page) -> dict[str, int]:
        """Measured CSS viewport size of the page."""
        view = await self._measure_viewport(page)
        return {"width": round(view["width"]), "height": round(view["height"])}

    async def point(self, sess: _Session, tab_id: str, args: dict[str, Any]) -> dict[str, Any]:
        page = await self.page(sess, tab_id)
        ref = args.get("ref")
        if ref:
            element = await self.element(sess, tab_id, ref)
            with contextlib.suppress(Exception):
                await element.scroll_into_view_if_needed(timeout=5000)
            box = await element.bounding_box()
            if box is None:
                raise BrowserError("Element has no visible area.")
            return {
                "page": page,
                "element": element,
                "x": box["x"] + box["width"] / 2,
                "y": box["y"] + box["height"] / 2,
            }
        x = args.get("x")
        y = args.get("y")
        if not (isinstance(x, (int, float)) and isinstance(y, (int, float)) and math.isfinite(x) and math.isfinite(y)):
            raise BrowserError("Give either ref or both x and y.")
        settings = load_settings()
        if embeds_forbidden(page, settings.blocked, None):
            raise BrowserError(
                "This page embeds a site blocked for agents; use element references instead of coordinates."
            )
        view = await self.viewport(page)
        stored = self._shot_scale.get(page)
        if stored is None:
            px, py = float(x), float(y)
        else:
            if stored["cssWidth"] != view["width"] or stored["cssHeight"] != view["height"]:
                raise BrowserError("The window was resized; take a new screenshot.")
            px, py = float(x) / stored["scale"], float(y) / stored["scale"]
        if px < 0 or py < 0 or px > view["width"] or py > view["height"]:
            raise BrowserError(
                f"Point outside the visible area ({view['width']}×{view['height']} CSS pixels)."  # noqa: RUF001
            )
        return {"page": page, "x": px, "y": py}

    def _strict(self) -> bool:
        """True in strict protection mode; any settings error fails closed (strict)."""
        try:
            return load_settings().protection == "strict"
        except Exception:
            return True

    async def debug_on(self) -> None:
        if not load_settings().debug:
            raise BrowserError(DEBUG_OFF)

    async def _describe(self, element: ElementHandle) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], await element.evaluate(DESCRIBE))
        except Exception:
            return None

    async def _history_url(self, page: Page, direction: str) -> str | None:
        """The URL of the history entry one step ``back`` or ``forward``, or None if there is none."""
        session = await page.context.new_cdp_session(page)
        try:
            nav = await session.send("Page.getNavigationHistory")
        finally:
            with contextlib.suppress(Exception):
                await session.detach()
        current = int(nav.get("currentIndex", 0))
        entries = nav.get("entries") or []
        index = current - 1 if direction == "back" else current + 1
        if not 0 <= index < len(entries):
            return None
        return str(entries[index].get("url") or "")

    async def _forget_page(self, sess: _Session, page: Page, tab_id: str | None) -> None:
        sess.opened.discard(page)
        sess.tab_use.pop(page, None)
        self._shot_scale.pop(page, None)
        entry = self._device.pop(page, None)
        if entry is not None:
            with contextlib.suppress(Exception):
                await entry["cdp"].detach()
        self._unhook_device(page)
        self._track_origin(page, None)
        for key, candidate in list(sess.pages.items()):
            if candidate is page:
                del sess.pages[key]
        for key, frame in list(sess.frames.items()):
            if frame.page is page:
                del sess.frames[key]
        for ref, item in list(sess.refs.items()):
            if item["tabId"] == tab_id or item["frame"].page is page:
                del sess.refs[ref]
                with contextlib.suppress(Exception):
                    await item["element"].dispose()

    def _visible_tab_pages(self, sess: _Session) -> list[Page]:
        settings = load_settings()
        return [page for page in self._session_pages(sess) if agent_visible(page.url, settings.blocked, None)]

    async def _enforce_tab_cap(
        self, sess: _Session, *, exclude: Page | None, reserve: int = 0
    ) -> dict[str, str] | None:
        visible = self._visible_tab_pages(sess)
        if len(visible) + reserve <= _TAB_CAP:
            return None
        candidates = [page for page in visible if page is not exclude]
        if not candidates:
            return None
        lru = min(candidates, key=lambda p: sess.tab_use.get(p, float("-inf")))
        tab_id = self._id(sess.pages, lru, "tab")
        url = redact_url(lru.url)
        try:
            title = (await lru.title())[:120]
        except Exception:
            title = ""
        await lru.close()
        await self._forget_page(sess, lru, tab_id)
        return {"tabId": tab_id, "url": url, "title": title}

    async def call(
        self,
        method: str,
        args: dict[str, Any] | None = None,
        *,
        session: str = "default",
        screenshot_dirs: list[str] | None = None,
        cwd: str | None = None,
        view_dirs: list[str] | None = None,
    ) -> Any:
        args = args or {}
        view_dirs = view_dirs or []
        if method in ("upload", "eval", "console", "network") and self._strict():
            raise RefusedError(STRICT_DISABLED)
        if method == "status":
            try:
                settings = load_settings()
                debug = settings.debug
                blocked = settings.blocked
            except Exception:
                debug = False
                blocked = []
            sess = self.contexts.get(session)
            tabs = (
                sum(1 for p in self._session_pages(sess) if agent_visible(p.url, blocked, None))
                if sess is not None
                else 0
            )
            return {
                "connected": self.browser is not None,
                "launches": self.launches,
                "daemonPid": os.getpid(),
                "apiVersion": API_VERSION,
                "mode": "headless" if self.headless else "visible",
                "display": self.display.display if self.display is not None else None,
                "debugTools": debug,
                "session": _session_hash(session),
                "tabs": tabs,
                "viewRoots": [str(root) for root in view_roots(cwd, view_dirs)],
                "networkGuard": {
                    "running": self._proxy is not None,
                    "refusals": self._proxy.refusal_count if self._proxy is not None else 0,
                },
            }
        # CLI-only (roamr-mcp done): no session and no browser launch.
        if method == "handoff_list":
            return self.handoff_list()
        if method == "handoff_done":
            return await self.handoff_done(args)
        # navigate/open reject bad or blocked URLs before any session (and launch) is needed.
        href: str | None = None
        if method in ("navigate", "open"):
            href = self._open_target(args["url"], cwd=cwd, view_dirs=view_dirs)
            if not agent_visible(href, load_settings().blocked, None):
                raise BrowserError(HIDDEN)
            engine = engine_for(href)
            if engine is not None and self._search.cooling(engine):
                raise BrowserError(self._search.refusal(engine))
        sess = await self._session_context(session)
        sess.cwd = cwd
        sess.view_dirs = view_dirs
        if method == "handoff":
            return await self.handoff(sess, session, args)
        if method == "tabs":
            return await self.tabs(sess)
        if method == "read":
            return await self.read(sess, args)
        if method == "wait":
            modes = [args.get("text") is not None, args.get("selector") is not None, args.get("networkIdle") is True]
            if sum(modes) != 1:
                raise BrowserError("Give exactly one of text, selector or networkIdle.")
            return await self.wait(sess, args)
        if method == "search":
            return await self.search(
                sess, args, session=session, screenshot_dirs=screenshot_dirs or [], cwd=cwd, view_dirs=view_dirs
            )
        if method == "click" and not args.get("ref"):
            before = set(sess.visited)
            tab_id = args["tabId"]
            target = await self.point(sess, tab_id, args)
            await target["page"].mouse.click(
                target["x"],
                target["y"],
                button=args.get("button") or "left",
                click_count=args.get("clickCount") or 1,
            )
            await self.settle(target["page"], args.get("wait") or 0)
            coord_result = await self._attach_screenshot(
                target["page"],
                {
                    "clicked": True,
                    "x": math.floor(target["x"] + 0.5),
                    "y": math.floor(target["y"] + 0.5),
                    "visited": self._new_visits(sess, before),
                    **self._bot_check_fields(target["page"].url),
                },
                args.get("screenshot"),
                session=session,
            )
            return self._drain_dialogs(sess, target["page"], coord_result)
        if method == "click":
            before = set(sess.visited)
            tab_id = args["tabId"]
            element = await self.element(sess, tab_id, args["ref"])
            page = await self.page(sess, tab_id)
            before_state = await element.evaluate(DESCRIBE)
            if "checked" in before_state:
                settings = load_settings()
                force = not embeds_forbidden(page, settings.blocked, None)
                try:
                    await element.click(timeout=2000)
                except Exception:
                    await element.click(force=force, timeout=6000)
                await self.settle(page, args.get("wait") or 300)
                after = await self._describe(element)
                if after is not None and after.get("checked") == before_state.get("checked"):
                    holder = (
                        await element.evaluate_handle("e => e.labels?.[0] || e.closest('label') || e.parentElement")
                    ).as_element()
                    if holder is not None:
                        await holder.click(force=force, timeout=6000)
                        await self.settle(page, args.get("wait") or 300)
                    after = await self._describe(element)
                    if holder is not None:
                        with contextlib.suppress(Exception):
                            await holder.dispose()
                result: dict[str, Any] = {"clicked": True}
                if after is not None and "checked" in after:
                    result["checked"] = after["checked"]
                result["visited"] = self._new_visits(sess, before)
                result.update(self._bot_check_fields(page.url))
                settled = await self._attach_screenshot(page, result, args.get("screenshot"), session=session)
                return self._drain_dialogs(sess, page, settled)
            await element.click(
                timeout=8000,
                button=args.get("button") or "left",
                click_count=args.get("clickCount") or 1,
            )
            await self.settle(page, args.get("wait") or 0)
            result = await self._attach_screenshot(
                page,
                {"clicked": True, "visited": self._new_visits(sess, before), **self._bot_check_fields(page.url)},
                args.get("screenshot"),
                session=session,
            )
            return self._drain_dialogs(sess, page, result)
        if method == "hover":
            tab_id = args["tabId"]
            target = await self.point(sess, tab_id, args)
            if "element" in target:
                await target["element"].hover(timeout=8000)
            else:
                await target["page"].mouse.move(target["x"], target["y"])
            await self.settle(target["page"], args.get("wait") or 300)
            result = await self._attach_screenshot(
                target["page"], {"hovered": True}, args.get("screenshot"), session=session
            )
            return self._drain_dialogs(sess, target["page"], result)
        if method == "drag":
            tab_id = args["tabId"]
            from_target = await self.point(
                sess,
                tab_id,
                {
                    "ref": args.get("fromRef"),
                    "x": args.get("fromX"),
                    "y": args.get("fromY"),
                },
            )
            to_target = await self.point(
                sess,
                tab_id,
                {
                    "ref": args.get("toRef"),
                    "x": args.get("toX"),
                    "y": args.get("toY"),
                },
            )
            mouse = from_target["page"].mouse
            await mouse.move(from_target["x"], from_target["y"])
            await mouse.down()
            await mouse.move(to_target["x"], to_target["y"], steps=15)
            await mouse.up()
            await self.settle(from_target["page"], args.get("wait") or 300)
            result = await self._attach_screenshot(
                from_target["page"], {"dragged": True}, args.get("screenshot"), session=session
            )
            return self._drain_dialogs(sess, from_target["page"], result)
        if method == "key":
            keys = args.get("keys") or []
            text = args.get("text")
            if not keys and not text:
                raise BrowserError("Give keys or text.")
            for key in keys:
                if not valid_key(key):
                    raise BrowserError(
                        f'Unknown key "{str(key)[:40]}". Examples: Enter, Tab, ArrowDown, Control+a, Meta+k.'
                    )
            before = set(sess.visited)
            tab_id = args["tabId"]
            page = await self.page(sess, tab_id)
            key_element: ElementHandle | None = None
            if args.get("ref"):
                key_element = await self.element(sess, tab_id, args["ref"])
            if self._strict():
                key_frame = cast("Frame", sess.refs[args["ref"]]["frame"]) if key_element else page.main_frame
                if await self._sensitive(page, key_frame, key_element):
                    raise RefusedError(STRICT_SENSITIVE)
            if key_element is not None:
                await key_element.focus()
            if text:
                await page.keyboard.type(text)
            for key in keys:
                await page.keyboard.press(key)
            await self.settle(page, args.get("wait") or 0)
            result = await self._attach_screenshot(
                page,
                {
                    "pressed": len(keys),
                    "typed": len(text or ""),
                    "visited": self._new_visits(sess, before),
                    **self._bot_check_fields(page.url),
                },
                args.get("screenshot"),
                session=session,
            )
            return self._drain_dialogs(sess, page, result)
        if method == "errors":
            return await self.errors(sess, args)
        if method == "device":
            return await self.device(sess, args)
        if method in ("console", "network"):
            await self.debug_on()
            tab_id = args["tabId"]
            page = await self.page(sess, tab_id)
            log = sess.logs.get(page)
            entries = log[method] if log else []
            filter_ = args.get("filter")
            needle = filter_.lower() if filter_ else None
            matching: list[dict[str, Any]] = []
            for entry in entries:
                if args.get("onlyErrors"):
                    if method == "console":
                        if entry.get("type") not in ("error", "pageerror"):
                            continue
                    elif not (entry.get("failed") or entry.get("status", 0) >= 400):
                        continue
                if needle is not None and needle not in json.dumps(entry).lower():
                    continue
                matching.append(entry)
            return {
                "tabId": tab_id,
                "total": len(matching),
                "entries": matching[-(args.get("limit") or 50) :],
                "note": "Recorded since the server attached to this tab; reload the page to capture its start.",
            }
        if method == "eval":
            await self.debug_on()
            tab_id = args["tabId"]
            page, frame, settings = await self.frame(sess, tab_id, args.get("frameId"))
            try:
                value = await asyncio.wait_for(frame.evaluate(args["expression"]), timeout=10)
            except TimeoutError:
                raise BrowserError("Evaluation timed out after 10 seconds.") from None
            if not self.unchanged(page, frame, settings):
                raise BrowserError(CHANGED)
            try:
                text = json.dumps(value)
            except (TypeError, ValueError):
                text = str(value)
            return {
                "result": text[:12000] if len(text) > 12000 else text,
                "truncated": len(text) > 12000,
            }
        if method == "fill":
            tab_id = args["tabId"]
            page = await self.page(sess, tab_id)
            element = await self.element(sess, tab_id, args["ref"])
            if self._strict() and await self._sensitive(page, cast("Frame", sess.refs[args["ref"]]["frame"]), element):
                raise RefusedError(STRICT_SENSITIVE)
            await element.fill(args["text"], timeout=8000)
            return self._drain_dialogs(sess, page, {"filled": True})
        if method == "upload":
            element = await self.element(sess, args["tabId"], args["ref"], True)
            if not await element.evaluate("e => e.matches('input[type=file]')"):
                raise BrowserError("Reference is not a file upload field.")
            await element.set_input_files(upload_paths(args["files"]), timeout=10000)
            return {"uploaded": len(args["files"])}
        if method == "screenshot":
            page = await self.page(sess, args["tabId"])
            full_page = bool(args.get("fullPage", False))
            shot = await self.shot(page, args.get("width"), session=session, full_page=full_page)
            result = {
                "image": base64.b64encode(shot["buffer"]).decode("ascii"),
                "mimeType": shot["mimeType"],
                "scale": shot["scale"],
                "viewport": shot["viewport"],
                "imageWidth": shot["imageWidth"],
                "imageHeight": shot["imageHeight"],
            }
            if full_page:
                result["clipped"] = shot["clipped"]
                result["pageHeight"] = shot["pageHeight"]
            return result
        if method == "save_screenshot":
            page = await self.page(sess, args["tabId"])
            path = args["path"]
            full_page = bool(args.get("fullPage", False))
            width = args.get("width")
            overwrite = bool(args.get("overwrite", False))
            roots = screenshot_roots(screenshot_dirs or [])
            root, parts, filename, fmt = screenshot_target(path, roots)
            data, image_w, image_h = await self._save_shot(page, full_page=full_page, width=width, fmt=fmt)
            final = write_screenshot(root, parts, filename, data, overwrite=overwrite)
            return {"saved": str(final), "bytes": len(data), "width": image_w, "height": image_h}
        if method in ("navigate", "open"):
            if href is None:  # unreachable: computed above for these methods
                raise BrowserError(HIDDEN)
            settings = load_settings()
            before = set(sess.visited)
            failed: BaseException | None = None
            status: int | None = None
            if engine_for(href) is not None:
                await self._search.wait_gap()
            refusals_before = self._proxy.refusal_count if self._proxy is not None else 0
            nav_started = time.time()
            if method == "open":
                page = await sess.context.new_page()
                sess.opened.add(page)
                with contextlib.suppress(Exception):
                    await self._watch_errors(sess, page)
                first = sess.first_navigation
                sess.first_navigation = False
                try:
                    status = await self._goto(page, href)
                except TargetClosedError as error:
                    if first:
                        sess.opened.discard(page)
                        page = await sess.context.new_page()
                        sess.opened.add(page)
                        with contextlib.suppress(Exception):
                            await self._watch_errors(sess, page)
                        try:
                            status = await self._goto(page, href)
                        except Exception as retry_error:
                            failed = retry_error
                    else:
                        failed = error
                except Exception as error:
                    failed = error
            else:
                page = await self.page(sess, args["tabId"])
                try:
                    status = await self._goto(page, href)
                except Exception as error:
                    failed = error
            refused: BrowserError | None = None
            if failed is None:
                refused = self._refused_page(page.url, status, refusals_before, nav_started)
                if refused is None:
                    await self.settle(page, args.get("wait") or 0)
            if failed is not None or refused is not None or not self._visible(page.url, settings):
                if method == "open":
                    sess.opened.discard(page)
                    with contextlib.suppress(Exception):
                        await page.close()
                if failed is not None:
                    raise self._refusal(href, nav_started) or self._goto_failure(href, failed)
                raise refused or BrowserError(HIDDEN)
            closed: dict[str, str] | None = None
            if method == "open":
                sess.tab_use[page] = time.monotonic()
                closed = await self._enforce_tab_cap(sess, exclude=page)
            nav_result: dict[str, Any] = {
                "tabId": self._id(sess.pages, page, "tab"),
                "url": page.url,
                "visited": self._new_visits(sess, before),
                **self._bot_check_fields(page.url, "", status),
            }
            if closed is not None:
                nav_result["closedTab"] = closed
            result = await self._attach_screenshot(page, nav_result, args.get("screenshot"), session=session)
            return self._drain_dialogs(sess, page, result)
        if method == "close":
            page = await self.page(sess, args["tabId"])
            if page not in sess.opened:
                raise BrowserError("Only tabs opened with brave_open can be closed.")
            await page.close()
            await self._forget_page(sess, page, args["tabId"])
            return {"closed": True}
        if method == "history":
            tab_id = args["tabId"]
            action = args.get("action")
            if action not in ("back", "forward", "reload"):
                raise BrowserError("Unknown history action.")
            page = await self.page(sess, tab_id)
            before = set(sess.visited)
            refusals_before = self._proxy.refusal_count if self._proxy is not None else 0
            nav_started = time.time()
            target_url = page.url if action == "reload" else await self._history_url(page, action)
            if target_url is None:
                raise BrowserError(_NO_BACK if action == "back" else _NO_FORWARD)
            await self._register_private_navigation(target_url)
            navigate = {"back": page.go_back, "forward": page.go_forward, "reload": page.reload}[action]
            try:
                response = await navigate(wait_until="domcontentloaded", timeout=15000)
            except Exception as error:
                refused = self._refusal(target_url, nav_started)
                if refused is None:
                    raise
                raise refused from error
            status = response.status if response is not None else None
            self._shot_scale.pop(page, None)
            await self.settle(page, args.get("wait") or 0)
            refused = self._refused_page(page.url, status, refusals_before, nav_started)
            if refused is not None:
                raise refused
            result = await self._attach_screenshot(
                page,
                {
                    "tabId": tab_id,
                    "url": page.url,
                    "visited": self._new_visits(sess, before),
                    **self._bot_check_fields(page.url),
                },
                args.get("screenshot"),
                session=session,
            )
            return self._drain_dialogs(sess, page, result)
        if method == "trace":
            entries = args.get("entries") or []
            accepted: list[dict[str, str]] = []
            rejected: list[str] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = _visit_key(str(entry.get("url") or ""))
                if url in sess.visited:
                    accepted.append(
                        {
                            "url": url,
                            "title": sess.visited[url]["title"],
                            "summary": str(entry.get("summary") or "")[:200],
                        }
                    )
                else:
                    rejected.append(url)
            return {"accepted": accepted, "rejected": rejected, "sourcesLine": self._sources_line(sess, accepted)}
        raise BrowserError("Unknown browser function.")
