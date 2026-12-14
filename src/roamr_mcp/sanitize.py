"""Output protection: sanitize every string a tool returns and set page data apart.

Threat model: a hostile page puts text in its content, titles, URLs, console messages
or error texts that the user cannot see but the model reads: Unicode tag characters
("ASCII smuggling"), variation selectors, zero-width and filler characters, bidi
reordering, control characters, ANSI terminal sequences, and steganography in runs of
zero-width characters. It may also try to pass its own data off as a server signal
(``botCheck``, ``hint``), so page-derived fields are reported under a separate
``untrusted`` key.

This removes hidden payload carriers only. It does not detect instructions written in
visible text. PUA icon characters are handled by ``helpers.strip_icons``; nothing is
normalized (no NFKC).
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["clean_text", "clean", "split_untrusted"]  # noqa: RUF022 - public order, not alphabetical

# Whole CSI (ESC [ parameters intermediates final) and OSC (ESC ] ... BEL or ESC \) sequences.
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")

# Always removed.
_STRIP = re.compile(
    r"["
    r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"  # C0 except \t \n \r, DEL, C1
    r"\xad\u034f\u17b4\u17b5\u180b-\u180f\u200b\ufeff"  # soft hyphen and other invisibles
    r"\u202a-\u202e"  # bidi embeddings and overrides
    r"\u2060-\u206f"  # word joiner, invisible operators, bidi isolates, deprecated format
    r"\u115f\u1160\u3164\uffa0"  # Hangul fillers
    r"\ufff9-\ufffb\U0001d173-\U0001d17a"  # interlinear annotation, musical format controls
    r"\ud800-\udfff"  # lone surrogates
    r"\ufe00-\ufe0d\U000e0100-\U000e01ef"  # variation selectors except VS15/VS16
    r"\U000e0000-\U000e007f"  # tag characters
    r"\U000e0080-\U000e00ff\U000e01f0-\U000e0fff"  # rest of the plane 14 ignorable block
    r"]"
)

# Invisible but needed by real text: ALM, ZWNJ, ZWJ, LRM, RLM, VS15, VS16.
_KEPT = "\u061c\u200c\u200d\u200e\u200f\ufe0e\ufe0f"
_KEPT_RUN = re.compile(f"[{_KEPT}]+")
_KEPT_PAIR = "\ufe0f\u200d"  # VS16 + ZWJ: the one run kept whole (emoji such as the rainbow flag)

_BOT = ("botCheck", "probable", "hint")
_SHOT = ("scale", "viewport", "imageWidth", "imageHeight", "mimeType")
_NAV = frozenset(("tabId", *_BOT, *_SHOT))
_LOG = frozenset(("tabId", "total", "note"))

# Server-generated top-level fields per method. Everything else is untrusted, so a new
# field or an unknown method fails closed.
_TRUSTED: dict[str, frozenset[str]] = {
    "status": frozenset(
        (
            "connected",
            "launches",
            "daemonPid",
            "apiVersion",
            "mode",
            "display",
            "debugTools",
            "session",
            "tabs",
            "viewRoots",
            "networkGuard",
        )
    ),
    "tabs": frozenset(),
    "read": frozenset(
        (
            "tabId",
            "frameId",
            "charOffset",
            "charsTotal",
            "nextCharOffset",
            "controlOffset",
            "controlsTotal",
            "nextControlOffset",
            "note",
            *_BOT,
            "hiddenTextRemoved",
            "articleHiddenRemoved",
            "detectionCapped",
            "pdfPages",
            "pdfPagesTruncated",
        )
    ),
    "click": frozenset(("clicked", "x", "y", "checked", *_BOT, *_SHOT)),
    "hover": frozenset(("hovered", *_SHOT)),
    "drag": frozenset(("dragged", *_SHOT)),
    "key": frozenset(("pressed", "typed", *_BOT, *_SHOT)),
    "console": _LOG,
    "network": _LOG,
    "errors": frozenset(("tabId", "total", "origin")),
    "device": frozenset(("tabId", "preset", "viewport")),
    "eval": frozenset(("truncated",)),
    "fill": frozenset(("filled",)),
    "upload": frozenset(("uploaded",)),
    "screenshot": frozenset((*_SHOT, "clipped", "pageHeight")),
    "navigate": _NAV,
    "open": _NAV,
    "close": frozenset(("closed",)),
    "history": _NAV,
    "trace": frozenset(("rejected",)),
    "wait": frozenset(("met", "waitedMs")),
    "search": frozenset(("tabId", "engine", "tried", "count", "note", "url", "hiddenResultsRemoved", *_BOT)),
    "save_screenshot": frozenset(("saved", "bytes", "width", "height")),
    # daemon-generated, never page-derived
    "handoff": frozenset(("handoffId", "status", "expiresAt", "tabId", "evictedTabId")),
}


def clean_text(s: str) -> tuple[str, int]:
    """Return ``(cleaned, removed)``; ``removed`` counts the codepoints taken out.

    The steps, in this order:

    1. Remove whole ANSI CSI and OSC sequences.
    2. Remove every ``_STRIP`` codepoint (this includes a lone or unterminated ESC).
    3. Collapse each maximal run of kept-invisible characters (any mix of ALM, ZWNJ,
       ZWJ, LRM, RLM, VS15, VS16) to its first character. The one exception: a run
       that is exactly VS16 then ZWJ is kept whole.
    4. Drop the whole run of kept-invisible characters at the start of the string, and
       the whole run at the end, except that a final VS15/VS16 survives (alone) when a
       visible character precedes that run ("visible" = neither stripped nor kept;
       spaces and newlines count).

    Known cost of steps 3 and 4: a direction mark, ZWJ or ZWNJ at either end of the
    string is dropped (so is a VS15/VS16 at the start), a VS16 + ZWJ pair at either
    end is dropped whole, and any other run of two or more loses all but its first.
    """
    cleaned = _STRIP.sub("", _ANSI.sub("", s))
    cleaned = _KEPT_RUN.sub(lambda m: m[0] if m[0] == _KEPT_PAIR else m[0][0], cleaned)
    cleaned = cleaned.lstrip(_KEPT)
    body = cleaned.rstrip(_KEPT)
    if body and cleaned.endswith(("\ufe0e", "\ufe0f")):
        body += cleaned[-1]
    return body, len(s) - len(body)


def clean(obj: Any) -> tuple[Any, int]:
    """Return a sanitized copy of ``obj`` and the total number of codepoints removed.

    Recurses through dicts and lists and applies ``clean_text`` to every str, including
    dict keys (page scripts run in the page's own JavaScript world, so a key can be
    page-controlled). If two keys become equal, the first one wins. Other values are
    returned unchanged. Not for image data: the caller keeps that out.
    """
    if isinstance(obj, str):
        return clean_text(obj)
    total = 0
    if isinstance(obj, dict):
        mapping: dict[Any, Any] = {}
        for key, value in obj.items():
            new_key, key_removed = clean(key)
            new_value, value_removed = clean(value)
            mapping.setdefault(new_key, new_value)
            total += key_removed + value_removed
        return mapping, total
    if isinstance(obj, list):
        items: list[Any] = []
        for value in obj:
            new_value, value_removed = clean(value)
            items.append(new_value)
            total += value_removed
        return items, total
    return obj, 0


def split_untrusted(method: str, result: Any) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Sanitize a tool result and partition it into ``(trusted, untrusted, removed)``.

    A dict is split by top-level key only: a key listed for ``method`` in ``_TRUSTED``
    is trusted, any other is untrusted. Nested values move as a whole, so handles stay
    with their page data (``controls[].ref``, ``frames[].frameId``, ``closedTab.tabId``).
    ``checked`` is trusted only when it is a real bool, because page script can
    override the property it is read from.

    A result that is not a dict is untrusted as a whole, under ``"tabs"`` for the
    ``tabs`` method and ``"result"`` otherwise. ``untrusted`` is ``{}`` when no field
    is page-derived. The caller must remove ``image`` before calling.
    """
    cleaned, removed = clean(result)
    if not isinstance(cleaned, dict):
        return {}, {"tabs" if method == "tabs" else "result": cleaned}, removed
    allowed = _TRUSTED.get(method, frozenset())
    trusted: dict[str, Any] = {}
    untrusted: dict[str, Any] = {}
    for key, value in cleaned.items():
        safe = key in allowed and (key != "checked" or isinstance(value, bool))
        (trusted if safe else untrusted)[key] = value
    return trusted, untrusted, removed
