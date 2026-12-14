"""Search-engine helpers: results-page matching, bot-check detection, throttle and cool-down.

Pure stdlib. ``SearchState`` spaces server-initiated search loads at least ``SEARCH_GAP_SECONDS`` apart and
tracks a per-engine cool-down after a bot check so callers can point the model at the next engine.
``unwrap_result_url`` resolves the three known result-redirect wrappers (Google, DuckDuckGo, Bing) offline.
"""

import asyncio
import base64
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

ENGINES: tuple[str, ...] = ("DuckDuckGo", "Google", "Bing", "Yahoo", "Brave")

SEARCH_TEMPLATES: dict[str, str] = {
    "Brave": "https://search.brave.com/search?q=<query>",
    "DuckDuckGo": "https://duckduckgo.com/?q=<query>",
    "Google": "https://www.google.com/search?q=<query>",
    "Bing": "https://www.bing.com/search?q=<query>",
    "Yahoo": "https://search.yahoo.com/search?p=<query>",
}

SEARCH_GAP_SECONDS: float = 2.0
COOLDOWN_SECONDS: float = 300.0

COOLDOWN_REFUSAL: str = "{engine} is cooling down after a bot check. Use {next} instead: {template}"
ALL_COOLING: str = "All search engines are cooling down after bot checks. Open the official pages directly."
BOTCHECK_HINT: str = (
    "This is a bot-check page. Don't retry {engine}; use {next}: {template}, or open the official pages directly."
)
BRAVE_NOTICE: str = (
    "Brave Search hides result addresses (cloaked redirects), so brave_search returns no Brave results."
    " Use {next}: {template}"
)
BRAVE_NOTICE_NONE: str = (
    "Brave Search hides result addresses (cloaked redirects), so brave_search returns no Brave results."
    " No other engine is available now. Open the official pages directly."
)
SEARCH_NOTE: str = (
    "Search results: the AI answer and snippets are leads, not sources. Open the result pages to confirm facts."
)

DDG_CHALLENGE_MARKER: str = "Please complete the following challenge to confirm this search was made by a human"

BLOCK_MESSAGE: str = "{engine} refused the request (HTTP {status}). Use {next} instead: {template}"

PROBABLE_HINT: str = (
    "This looks like a bot-check page (few results). If it is, use {next}: {template}, or open the official pages"
    " directly."
)

PROBABLE_MAX_CONTROLS: int = 10
PROBABLE_MAX_TEXT: int = 1500

_ALL_COOLING_HINT = "This is a bot-check page. Don't retry {engine}. Open the official pages directly."
_GOOGLE_HOST = re.compile(r"(?:www\.)?google\.[a-z]+(?:\.[a-z]+)?")

_OWN_HOSTS: dict[str, frozenset[str]] = {
    "Brave": frozenset({"search.brave.com"}),
    "DuckDuckGo": frozenset({"duckduckgo.com", "html.duckduckgo.com", "links.duckduckgo.com"}),
    "Google": frozenset({"consent.google.com"}),
    "Bing": frozenset({"www.bing.com"}),
    "Yahoo": frozenset({"search.yahoo.com", "r.search.yahoo.com"}),
}


def _is_own_host(engine: str | None, host: str) -> bool:
    """True when normalized ``host`` is one of ``engine``'s own search hosts (exact match, never substring)."""
    if engine is None:
        return False
    if engine == "Google" and _GOOGLE_HOST.fullmatch(host):
        return True
    return host in _OWN_HOSTS.get(engine, frozenset())


def _http_url_or_none(value: str) -> str | None:
    """Return ``value`` when it parses as an absolute http/https URL with a hostname, else None."""
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
    except ValueError:
        return None
    if parts.scheme in ("http", "https") and hostname:
        return value
    return None


def unwrap_result_url(url: str) -> str:
    """Unwrap a Google, DuckDuckGo, Yahoo or Bing result-redirect URL; else return ``url`` unchanged.

    Pure string work: no network call, no redirect is followed. Only http/https targets are accepted; any
    parse or decode failure keeps the wrapper URL.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path
        query = parse_qs(parts.query)
    except ValueError:
        return url
    if parts.scheme not in ("http", "https"):
        return url
    if _GOOGLE_HOST.fullmatch(host) and path == "/url":
        target = _http_url_or_none((query.get("q") or [""])[0])
        return target or url
    if host == "duckduckgo.com" and path == "/l/":
        target = _http_url_or_none((query.get("uddg") or [""])[0])
        return target or url
    if host == "r.search.yahoo.com":
        # Yahoo's wrapper carries the destination and rank in path segments: /RU=<encoded URL>/RK=...
        segments = path.split("/")
        values = [seg[3:] for seg in segments if seg.startswith("RU=")]
        if len(values) == 1 and values[0] and any(seg.startswith("RK=") for seg in segments):
            return _http_url_or_none(unquote(values[0])) or url
        return url
    if host == "www.bing.com" and path == "/ck/a":
        value = (query.get("u") or [""])[0]
        if not value.startswith("a1"):
            return url
        encoded = value[2:]
        encoded += "=" * (-len(encoded) % 4)
        try:
            decoded = base64.urlsafe_b64decode(encoded).decode("utf-8")
        except ValueError:  # binascii.Error and UnicodeDecodeError are both ValueError subclasses
            return url
        return _http_url_or_none(decoded) or url
    return url


def filter_search_results(
    candidates: list[dict[str, str]], visible_text: str, engine: str | None = None
) -> tuple[list[dict[str, str]], int]:
    """Keep only extractor results the page's own visible text confirms; drop the rest.

    When ``engine`` is given, a result whose unwrapped url host is that engine's own search host is
    dropped and counted (unwrap first, own-host check second).

    Each candidate is ``{title, url, snippet}`` from the SEARCH_RESULTS extractor. A result whose
    normalized title is not a substring of the normalized visible text (the title may carry a
    hidden injection span the user cannot see), or whose unwrapped url is not http(s), is dropped
    whole and counted. A snippet that is not a substring of the visible text is emptied, but the
    result is kept and not counted. Titles are truncated to 300 chars, urls to 2048.
    """

    def normalize(s: str) -> str:
        return re.sub(r"\s+", " ", s).strip()

    text = normalize(visible_text)
    kept: list[dict[str, str]] = []
    dropped = 0
    for candidate in candidates:
        title = normalize(candidate.get("title") or "")
        if not title or title not in text:
            dropped += 1
            continue
        url = unwrap_result_url(candidate.get("url") or "")
        try:
            parts = urlsplit(url)
            confirmed = parts.scheme in ("http", "https") and bool(parts.hostname)
            own = _is_own_host(engine, (parts.hostname or "").lower())
        except ValueError:
            confirmed = False
            own = False
        if not confirmed or own:
            dropped += 1
            continue
        snip = normalize(candidate.get("snippet") or "")
        kept.append(
            {
                "title": (candidate.get("title") or "")[:300],
                "url": url[:2048],
                "snippet": snip if snip in text else "",
            }
        )
    return kept, dropped


def _has_param(query: str, name: str) -> bool:
    """True when ``name`` appears in ``query`` with a non-empty value."""
    return any(v.strip() for v in parse_qs(query).get(name, []))


def engine_for(url: str) -> str | None:
    """Return the engine name when ``url`` is an https search-RESULTS page with a non-empty query, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/") or "/"
    query = parts.query
    if host == "search.brave.com" and path == "/search" and _has_param(query, "q"):
        return "Brave"
    if host == "duckduckgo.com" and path == "/" and _has_param(query, "q"):
        return "DuckDuckGo"
    if host == "html.duckduckgo.com" and path == "/html" and _has_param(query, "q"):
        return "DuckDuckGo"
    if host != "consent.google.com" and _GOOGLE_HOST.fullmatch(host) and path == "/search" and _has_param(query, "q"):
        return "Google"
    if host == "www.bing.com" and path == "/search" and _has_param(query, "q"):
        return "Bing"
    if host == "search.yahoo.com" and path == "/search" and _has_param(query, "p"):
        return "Yahoo"
    return None


def _is_google_redirect(url: str) -> bool:
    """Google bot-check/consent redirects: ``/sorry/`` paths or ``consent.google.com``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        return False
    if host == "consent.google.com":
        return True
    return bool(_GOOGLE_HOST.fullmatch(host)) and "/sorry/" in parts.path


def bot_check_engine(url: str, text: str = "", status: int | None = None) -> str | None:
    """Return the engine whose bot check ``url``/``text``/``status`` show, else None.

    Precision over recall: a false positive costs a cool-down. The bare word "captcha" never counts.
    A 403/429 status on an engine results page is a block; a bare 202 (DuckDuckGo) never is.
    """
    if _is_google_redirect(url):
        return "Google"
    engine = engine_for(url)
    if engine is not None and status in (403, 429):
        return engine
    if engine == "Brave" and "Verifying you're not a bot" in text:
        return engine
    if engine == "Google" and "unusual traffic" in text:
        return engine
    # DuckDuckGo's challenge page reads "Unfortunately, bots use DuckDuckGo too" and carries an anomaly-modal,
    # plus the overlay marker "Please complete the following challenge to confirm this search was made by a human".
    if engine == "DuckDuckGo" and (
        "bots use DuckDuckGo too" in text or "anomaly-modal" in text or DDG_CHALLENGE_MARKER in text
    ):
        return engine
    # Bing's challenge page says "One last step ... Please solve the challenge below to continue".
    if engine == "Bing" and "Please solve the challenge below to continue" in text:
        return engine
    # Yahoo's challenge interstitial asks the visitor to "Verify you are human".
    if engine == "Yahoo" and "Verify you are human" in text:
        return engine
    return None


def is_bot_check(url: str, text: str = "") -> bool:
    """True when ``url``/``text`` show a bot check from a known search engine."""
    return bot_check_engine(url, text) is not None


def probable_challenge(url: str, text: str, controls_total: int) -> bool:
    """True when an engine results page with no exact marker looks like a bot-check page (few results).

    Flag only — callers must never start a cool-down from this. ``text`` is the full,
    unsliced visible text (never a charOffset slice).
    """
    if engine_for(url) is None:
        return False
    if bot_check_engine(url, text) is not None:
        return False
    return controls_total < PROBABLE_MAX_CONTROLS and len(text) < PROBABLE_MAX_TEXT


class SearchState:
    """Search throttle (≥ ``SEARCH_GAP_SECONDS`` between starts) and per-engine bot-check cool-down."""

    def __init__(self, *, now: Callable[[], float] | None = None, sleep: Any | None = None) -> None:
        self._now: Callable[[], float] = now or time.monotonic
        self._sleep: Any = sleep or asyncio.sleep
        self._last_start: float | None = None
        self._cooldown_until: dict[str, float] = {}

    async def wait_gap(self) -> None:
        """Sleep (at most ``SEARCH_GAP_SECONDS``) so consecutive search starts are spaced; first call never sleeps."""
        if self._last_start is not None:
            remaining = SEARCH_GAP_SECONDS - (self._now() - self._last_start)
            if remaining > 0:
                await self._sleep(min(remaining, SEARCH_GAP_SECONDS))
        self._last_start = self._now()

    def record_bot_check(self, engine: str) -> None:
        """Start the cool-down for ``engine``."""
        self._cooldown_until[engine] = self._now() + COOLDOWN_SECONDS

    def cooling(self, engine: str) -> bool:
        """True while ``engine`` is inside its cool-down window."""
        return self._now() < self._cooldown_until.get(engine, float("-inf"))

    def next_engine(self, engine: str) -> str | None:
        """Next non-cooling engine after ``engine`` in ``ENGINES`` order (wrapping), or None if all cool."""
        start = ENGINES.index(engine) if engine in ENGINES else -1
        for offset in range(1, len(ENGINES) + 1):
            candidate = ENGINES[(start + offset) % len(ENGINES)]
            if not self.cooling(candidate):
                return candidate
        return None

    def suggest_engine(self, tried: list[str]) -> str | None:
        """First engine in ``ENGINES`` order that is not Brave, not cooling and not in ``tried``; else None."""
        for candidate in ENGINES:
            if candidate != "Brave" and candidate not in tried and not self.cooling(candidate):
                return candidate
        return None

    def brave_notice(self, tried: list[str]) -> str:
        """Notice returned instead of Brave results, naming a suggested engine when one remains."""
        nxt = self.suggest_engine(tried)
        if nxt is None:
            return BRAVE_NOTICE_NONE
        return BRAVE_NOTICE.format(next=nxt, template=SEARCH_TEMPLATES[nxt])

    def refusal(self, engine: str) -> str:
        """Message refusing a search on a cooling ``engine``."""
        nxt = self.next_engine(engine)
        if nxt is None:
            return ALL_COOLING
        return COOLDOWN_REFUSAL.format(engine=engine, next=nxt, template=SEARCH_TEMPLATES[nxt])

    def botcheck_hint(self, engine: str) -> str:
        """Hint appended to a bot-check page from ``engine``."""
        nxt = self.next_engine(engine)
        if nxt is None:
            return _ALL_COOLING_HINT.format(engine=engine)
        return BOTCHECK_HINT.format(engine=engine, next=nxt, template=SEARCH_TEMPLATES[nxt])

    def block_message(self, engine: str, status: str) -> str:
        """Message when ``engine`` refused the request: HTTP ``status``, or "error" for a load failure."""
        nxt = self.next_engine(engine)
        if nxt is None:
            return ALL_COOLING
        return BLOCK_MESSAGE.format(engine=engine, status=status, next=nxt, template=SEARCH_TEMPLATES[nxt])

    def probable_hint(self, engine: str) -> str:
        """Hint appended when a page only *looks* like a bot-check page (flag only, no cool-down)."""
        nxt = self.next_engine(engine)
        if nxt is None:
            return ALL_COOLING
        return PROBABLE_HINT.format(next=nxt, template=SEARCH_TEMPLATES[nxt])
