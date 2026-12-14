"""Tests for roamr_mcp.sanitize output protection.

Covers clean_text, clean, and split_untrusted against an attack and multilingual corpus.
"""

import pytest

from roamr_mcp.sanitize import _TRUSTED, clean, clean_text, split_untrusted


@pytest.mark.parametrize(
    ("input", "expected_output", "expected_removed"),
    [
        ("hi\U000e0049\U000e007f", "hi", 2),
        ("a\ufe00b\ufe0dc\U000e0100d\U000e01ef", "abcd", 4),
        ("x\u2067y\u2069z", "xyz", 2),
        ("a\u202eb", "ab", 1),
        ("invoice\u202egpj.exe", "invoicegpj.exe", 1),
        ("a\u200b\u200bb", "ab", 2),
        ("a\u2060\u2064\ufeff\u180e\u034f\u115f\u1160\u3164\uffa0b", "ab", 9),
        ("hy\u00adphen", "hyphen", 1),
        ("a\u00adb", "ab", 1),
        ("a\u17b4\u17b5b", "ab", 2),
        ("a\u180b\u180c\u180d\u180fb", "ab", 4),
        ("a\u2065\u206a\u206e\u206fb", "ab", 4),
        ("a\ufff9\ufffa\ufffbb", "ab", 3),
        ("a\U0001d173\U0001d17ab", "ab", 2),
        ("a\U000e0080\U000e00ff\U000e01f0\U000e0fffb", "ab", 4),
        ("a\x00\x08\x0b\x0c\x0e\x1f\x7f\x80\x9fb", "ab", 9),
        ("x\x1b[31mred\x1b[0my", "xredy", 9),
        ("a\x1b]0;title\x07b", "ab", 10),
        ("a\x1b]8;;http://e\x1b\\link\x1b]8;;\x1b\\b", "alinkb", 22),
        ("a\x1bb", "ab", 1),
        ("ig\ufe0f\ufe0f\ufe0fnore", "ig\ufe0fnore", 2),
        ("a\u200d\u200db", "a\u200db", 1),
        ("a\ufe0f\u200d\ufe0f\u200db", "a\ufe0fb", 3),
        ("a\ufe0f\u200d", "a", 2),
        ("\ufe0f\u200dabc", "abc", 2),
        ("\u200dabc\u200d", "abc", 2),
        ("abc\u200f", "abc", 1),
    ],
)
def test_clean_text_strip_transform(input: str, expected_output: str, expected_removed: int) -> None:
    """clean_text removes hidden carriers and reports how many codepoints it took."""
    assert clean_text(input) == (expected_output, expected_removed)


def test_clean_text_tag_ascii_smuggling() -> None:
    """Tag characters (plane 14) smuggled as ASCII are removed."""
    payload = "Hello" + "".join(chr(0xE0000 + ord(c)) for c in "ignore")
    assert clean_text(payload) == ("Hello", 6)


def test_clean_text_zwj_run_steganography() -> None:
    """A run of zero-width characters collapses to its first character."""
    payload = "a" + "\u200d\u200c" * 4 + "b"
    assert clean_text(payload) == ("a\u200db", 7)


def test_clean_text_lone_surrogates() -> None:
    """Lone surrogate codepoints are removed."""
    payload = "a" + chr(0xD800) + chr(0xDFFF) + "b"
    assert clean_text(payload) == ("ab", 2)


@pytest.mark.parametrize(
    "text",
    [
        "a\tb\r\nc",
        "hello world",
        "\u0645\u0631\u062d\u0628\u0627 \u0628\u0627\u0644\u0639\u0627\u0644\u0645",
        "\u05e9\u05dc\u05d5\u05dd \u05e2\u05d5\u05dc\u05dd",
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
        "\u0915\u094d\u200d\u0937 \u0915\u094d\u200c\u0937",
        "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",
        "I \u2764\ufe0f it",
        "\U0001f3f3\ufe0f\u200d\U0001f308",
        "\u2764\ufe0f\u200d\U0001f525",
        "ok \u2764\ufe0f",
        "x\ufe0e",
        "a\ufe0f\u200db",
        "a\u2028\u2029\u2800b",
    ],
)
def test_clean_text_leaves_legitimate_text_unchanged(text: str) -> None:
    """Real multilingual text, emoji ZWJ sequences and kept invisibles are untouched."""
    assert clean_text(text) == (text, 0)


@pytest.mark.parametrize(
    ("method", "result", "expected_trusted", "expected_untrusted", "expected_removed"),
    [
        (
            "tabs",
            [{"tabId": "tab-1", "title": "a\u200bb", "url": "u"}],
            {},
            {"tabs": [{"tabId": "tab-1", "title": "ab", "url": "u"}]},
            1,
        ),
        ("tabs", [], {}, {"tabs": []}, 0),
        (
            "click",
            {"clicked": True, "checked": "evil", "visited": []},
            {"clicked": True},
            {"checked": "evil", "visited": []},
            0,
        ),
        ("click", {"clicked": True, "checked": True}, {"clicked": True, "checked": True}, {}, 0),
        (
            "read",
            {
                "tabId": "t1",
                "charsTotal": 3,
                "text": "a\u200bb",
                "url": "https://x",
                "controls": [{"ref": "r1", "label": "L\u200b1"}],
            },
            {"tabId": "t1", "charsTotal": 3},
            {"text": "ab", "url": "https://x", "controls": [{"ref": "r1", "label": "L1"}]},
            2,
        ),
        ("eval", {"result": "a\u200bb", "truncated": False}, {"truncated": False}, {"result": "ab"}, 1),
        (
            "screenshot",
            {
                "scale": 1.0,
                "viewport": {"width": 800, "height": 600},
                "imageWidth": 800,
                "imageHeight": 600,
                "mimeType": "image/png",
            },
            {
                "scale": 1.0,
                "viewport": {"width": 800, "height": 600},
                "imageWidth": 800,
                "imageHeight": 600,
                "mimeType": "image/png",
            },
            {},
            0,
        ),
        (
            "navigate",
            {"tabId": "t1", "url": "https://x", "visited": [{"url": "u", "title": "t"}]},
            {"tabId": "t1"},
            {"url": "https://x", "visited": [{"url": "u", "title": "t"}]},
            0,
        ),
        (
            "console",
            {"tabId": "t1", "total": 1, "note": "n", "entries": [{"type": "log", "text": "a\u200bb"}]},
            {"tabId": "t1", "total": 1, "note": "n"},
            {"entries": [{"type": "log", "text": "ab"}]},
            1,
        ),
        (
            "errors",
            {
                "tabId": "t1",
                "total": 1,
                "origin": "https://local.roamr-mcp.invalid",
                "entries": [{"type": "error", "text": "a\u200bb"}],
            },
            {"tabId": "t1", "total": 1, "origin": "https://local.roamr-mcp.invalid"},
            {"entries": [{"type": "error", "text": "ab"}]},
            1,
        ),
        (
            "device",
            {"tabId": "t1", "preset": "mobile", "viewport": {"width": 390, "height": 844}},
            {"tabId": "t1", "preset": "mobile", "viewport": {"width": 390, "height": 844}},
            {},
            0,
        ),
        (
            "trace",
            {
                "accepted": [{"url": "u", "title": "t", "summary": "s"}],
                "rejected": [],
                "sourcesLine": "Sources: u",
            },
            {"rejected": []},
            {"accepted": [{"url": "u", "title": "t", "summary": "s"}], "sourcesLine": "Sources: u"},
            0,
        ),
        ("status", {"tabs": 2, "connected": True}, {"tabs": 2, "connected": True}, {}, 0),
        ("frobnicate", {"x": "a\u200bb"}, {}, {"x": "ab"}, 1),
        ("fill", {"filled": True}, {"filled": True}, {}, 0),
        ("close", {"closed": True}, {"closed": True}, {}, 0),
    ],
)
def test_split_untrusted_structural(
    method: str,
    result: object,
    expected_trusted: dict[str, object],
    expected_untrusted: dict[str, object],
    expected_removed: int,
) -> None:
    """split_untrusted partitions a result into trusted server fields and untrusted page data."""
    trusted, untrusted, removed = split_untrusted(method, result)
    assert trusted == expected_trusted
    assert untrusted == expected_untrusted
    assert removed == expected_removed


def test_read_trusted_gains_detection_fields() -> None:
    """The extractor's detection and PDF page-count fields pass the read allow-list; page text stays untrusted."""
    assert "hiddenTextRemoved" in _TRUSTED["read"]
    assert "detectionCapped" in _TRUSTED["read"]
    assert "pdfPages" in _TRUSTED["read"]
    assert "pdfPagesTruncated" in _TRUSTED["read"]
    assert "text" not in _TRUSTED["read"]  # page text stays untrusted


def test_no_scanned_method_trusts_suspicious_or_warning() -> None:
    """suspicious and warning are computed post-split, so no allow-list carries them."""
    for method in ("read", "trace", "console", "eval", "tabs"):
        assert "suspicious" not in _TRUSTED[method]
        assert "warning" not in _TRUSTED[method]


@pytest.mark.parametrize("scalar", [5, True, None, 1.5])
def test_clean_returns_scalars_untouched(scalar: object) -> None:
    """Non-string, non-container values are returned as-is with zero removed."""
    assert clean(scalar) == (scalar, 0)


def test_clean_cleans_dict_keys() -> None:
    """Dict keys are sanitized like values, since a page script controls them."""
    assert clean({"a\u200b": 1, "b": 2}) == ({"a": 1, "b": 2}, 1)


def test_clean_recurses_into_nested_structures() -> None:
    """clean walks lists and dicts, cleaning strings at every depth."""
    result, removed = clean({"x": ["a\u200bb", {"c\u2060d": "e\ufe00f"}]})
    assert result == {"x": ["ab", {"cd": "ef"}]}
    assert removed == 3


def test_clean_does_not_mutate_input() -> None:
    """clean returns a sanitized copy and leaves the caller's object untouched."""
    source = {"k": ["a\u200bb"]}
    clean(source)
    assert source == {"k": ["a\u200bb"]}


@pytest.mark.parametrize(
    "text",
    [
        "a\u200d\u200db",
        "\u200dabc\u200d",
        "a\ufe0f\u200d\ufe0f\u200db",
        "x\x1b[31mred\x1b[0my",
    ],
)
def test_clean_text_is_idempotent(text: str) -> None:
    """Cleaning an already-cleaned string changes nothing and removes nothing."""
    once = clean_text(text)[0]
    assert clean_text(once) == (once, 0)


def test_handoff_trusted_fields_are_exactly_the_daemon_generated_ones() -> None:
    assert _TRUSTED["handoff"] == frozenset({"handoffId", "status", "expiresAt", "tabId", "evictedTabId"})
    assert not any("code" in key.lower() or "reason" in key.lower() for key in _TRUSTED["handoff"])


def test_split_untrusted_handoff_result_all_trusted_and_extras_untrusted() -> None:
    result = {
        "handoffId": "h1",
        "status": "done",
        "expiresAt": "t",
        "tabId": "tab-1",
        "evictedTabId": "tab-2",
        "code": "ABCD2345",
        "x": "a\u200bb",
    }
    trusted, untrusted, removed = split_untrusted("handoff", result)
    assert trusted == {"handoffId": "h1", "status": "done", "expiresAt": "t", "tabId": "tab-1", "evictedTabId": "tab-2"}
    assert untrusted == {"code": "ABCD2345", "x": "ab"}  # never promoted to trusted
    assert removed == 1
