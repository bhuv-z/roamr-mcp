"""Tests for py_brave_mcp.search_engines (no real sleeping)."""

import pytest

from py_brave_mcp.search_engines import (
    ALL_COOLING,
    BLOCK_MESSAGE,
    BOTCHECK_HINT,
    COOLDOWN_SECONDS,
    DDG_CHALLENGE_MARKER,
    ENGINES,
    PROBABLE_HINT,
    SEARCH_NOTE,
    SEARCH_TEMPLATES,
    SearchState,
    bot_check_engine,
    engine_for,
    is_bot_check,
    probable_challenge,
)


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeSleep:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.t += seconds


def make_state() -> tuple[SearchState, Clock, FakeSleep]:
    clock = Clock()
    sleep = FakeSleep(clock)
    return SearchState(now=clock, sleep=sleep), clock, sleep


def test_constants() -> None:
    assert ENGINES == ("Brave", "DuckDuckGo", "Google", "Bing", "Yahoo")
    assert SEARCH_TEMPLATES == {
        "Brave": "https://search.brave.com/search?q=<query>",
        "DuckDuckGo": "https://duckduckgo.com/?q=<query>",
        "Google": "https://www.google.com/search?q=<query>",
        "Bing": "https://www.bing.com/search?q=<query>",
        "Yahoo": "https://search.yahoo.com/search?p=<query>",
    }
    assert BOTCHECK_HINT == (
        "This is a bot-check page. Don't retry {engine}; use {next}: {template}, or open the official pages directly."
    )
    assert SEARCH_NOTE == (
        "Search results: the AI answer and snippets are leads, not sources. Open the result pages to confirm facts."
    )
    assert BLOCK_MESSAGE == "{engine} refused the request (HTTP {status}). Use {next} instead: {template}"
    assert PROBABLE_HINT == (
        "This looks like a bot-check page (few results). If it is, use {next}: {template}, or open the official pages"
        " directly."
    )


@pytest.mark.parametrize(
    ("url", "engine"),
    [
        ("https://search.brave.com/search?q=cats", "Brave"),
        ("https://duckduckgo.com/?q=cats", "DuckDuckGo"),
        ("https://html.duckduckgo.com/html/?q=cats", "DuckDuckGo"),
        ("https://html.duckduckgo.com/html?q=cats", "DuckDuckGo"),
        ("https://www.google.com/search?q=cats", "Google"),
        ("https://google.co.uk/search?q=cats", "Google"),
        ("https://www.google.co.uk/search?q=cats", "Google"),
        ("https://www.bing.com/search?q=cats", "Bing"),
        ("https://search.yahoo.com/search?p=cats", "Yahoo"),
        ("https://search.brave.com/search/?q=cats", "Brave"),
    ],
)
def test_engine_for_matches(url: str, engine: str) -> None:
    assert engine_for(url) == engine


@pytest.mark.parametrize(
    "url",
    [
        "http://search.brave.com/search?q=cats",
        "https://search.brave.com/search?q=",
        "https://search.brave.com/search",
        "https://search.brave.com/?q=cats",
        "https://search.brave.com/",
        "https://www.bing.com/",
        "https://www.bing.com/search?q=",
        "https://search.yahoo.com/search?q=cats",
        "https://search.yahoo.com/search?p=",
        "https://duckduckgo.com/?q=",
        "https://duckduckgo.com/html/?q=cats",
        "https://consent.google.com/search?q=cats",
        "https://www.google.com/sorry/index?q=cats",
        "https://www.google.com/search",
        "https://example.com/search?q=cats",
        "https://notgoogle.com/search?q=cats",
        "",
    ],
)
def test_engine_for_rejects(url: str) -> None:
    assert engine_for(url) is None


BRAVE = "https://search.brave.com/search?q=cats"
GOOGLE = "https://www.google.com/search?q=cats"
DDG = "https://duckduckgo.com/?q=cats"
BING = "https://www.bing.com/search?q=cats"
YAHOO = "https://search.yahoo.com/search?p=cats"


@pytest.mark.parametrize(
    ("url", "text", "engine"),
    [
        (BRAVE, "Verifying you're not a bot", "Brave"),
        (GOOGLE, "Our systems have detected unusual traffic", "Google"),
        ("https://www.google.com/sorry/index?continue=x", "", "Google"),
        ("https://www.google.co.uk/sorry/index", "", "Google"),
        ("https://consent.google.com/m?continue=x", "", "Google"),
        (DDG, "Unfortunately, bots use DuckDuckGo too.", "DuckDuckGo"),
        (DDG, "Please complete the following challenge to confirm this search was made by a human", "DuckDuckGo"),
        (BING, "One last step. Please solve the challenge below to continue", "Bing"),
        (YAHOO, "Verify you are human", "Yahoo"),
    ],
)
def test_bot_check_positive(url: str, text: str, engine: str) -> None:
    assert is_bot_check(url, text) is True
    assert bot_check_engine(url, text) == engine


@pytest.mark.parametrize(
    ("url", "text"),
    [
        (BRAVE, "cats - Brave Search results"),
        (BRAVE, "Please solve this captcha"),
        (GOOGLE, "captcha"),
        (DDG, "captcha"),
        (BING, "captcha"),
        (YAHOO, "captcha"),
        ("https://example.com/page", "captcha"),
        ("https://example.com/page", "unusual traffic"),
        ("https://example.com/page", "Verifying you're not a bot"),
        ("https://example.com/sorry/", "unusual traffic"),
        (BRAVE, "unusual traffic"),
    ],
)
def test_bot_check_negative(url: str, text: str) -> None:
    assert is_bot_check(url, text) is False
    assert bot_check_engine(url, text) is None


def test_ddg_overlay_marker_fires_with_many_result_lines() -> None:
    # DuckDuckGo's challenge OVERLAY sits on top of rendered results (many links still present).
    text = "\n".join(f"result link {i}" for i in range(47)) + "\n" + DDG_CHALLENGE_MARKER
    assert bot_check_engine(DDG, text) == "DuckDuckGo"


def test_ddg_202_without_marker_is_probable_not_confirmed() -> None:
    # HTTP 202 on a DDG results URL is NOT by itself a confirmed bot check (no cool-down);
    # it is caught by the probable check instead.
    assert bot_check_engine(DDG, "some sparse text", 202) is None
    assert probable_challenge(DDG, "some sparse text", 3) is True


@pytest.mark.parametrize("status", [403, 429])
def test_http_block_on_engine_results_url(status: int) -> None:
    for url, engine in [
        (BRAVE, "Brave"),
        (DDG, "DuckDuckGo"),
        (GOOGLE, "Google"),
        (BING, "Bing"),
        (YAHOO, "Yahoo"),
    ]:
        assert bot_check_engine(url, "", status) == engine


@pytest.mark.parametrize("status", [403, 429])
def test_http_block_on_non_engine_url(status: int) -> None:
    assert bot_check_engine("https://example.com/page", "", status) is None
    assert bot_check_engine("https://example.com/page", "unusual traffic", status) is None


def test_probable_challenge_positive() -> None:
    assert probable_challenge(BRAVE, "sparse", 3) is True


def test_probable_challenge_many_controls() -> None:
    assert probable_challenge(BRAVE, "sparse", 10) is False  # threshold is strictly less-than


def test_probable_challenge_long_text() -> None:
    assert probable_challenge(BRAVE, "x" * 1500, 3) is False  # threshold is strictly less-than


def test_probable_challenge_non_engine_url() -> None:
    assert probable_challenge("https://example.com/page", "sparse", 3) is False


def test_probable_challenge_with_exact_marker() -> None:
    assert probable_challenge(BRAVE, "Verifying you're not a bot", 3) is False


def test_block_message_normal() -> None:
    state, _, _ = make_state()
    assert state.block_message("Brave", "error") == (
        "Brave refused the request (HTTP error). Use DuckDuckGo instead: https://duckduckgo.com/?q=<query>"
    )
    assert state.block_message("Brave", "403") == (
        "Brave refused the request (HTTP 403). Use DuckDuckGo instead: https://duckduckgo.com/?q=<query>"
    )


def test_block_message_all_cooling() -> None:
    state, _, _ = make_state()
    for engine in ENGINES:
        state.record_bot_check(engine)
    assert state.block_message("Brave", "error") == ALL_COOLING


def test_probable_hint_normal() -> None:
    state, _, _ = make_state()
    assert state.probable_hint("Brave") == (
        "This looks like a bot-check page (few results). If it is, use DuckDuckGo: "
        "https://duckduckgo.com/?q=<query>, or open the official pages directly."
    )


async def test_wait_gap_first_call_no_sleep() -> None:
    state, _, sleep = make_state()
    await state.wait_gap()
    assert sleep.calls == []


async def test_wait_gap_sleeps_remaining() -> None:
    state, clock, sleep = make_state()
    await state.wait_gap()
    clock.t += 0.5
    await state.wait_gap()
    assert sleep.calls == [pytest.approx(1.5)]
    assert all(0 <= c <= 2.0 for c in sleep.calls)


async def test_wait_gap_immediate_repeat_sleeps_at_most_two() -> None:
    state, _, sleep = make_state()
    await state.wait_gap()
    await state.wait_gap()
    assert sleep.calls == [2.0]
    await state.wait_gap()
    assert sleep.calls == [2.0, 2.0]
    assert sum(sleep.calls[:1]) <= 2.0


async def test_wait_gap_no_sleep_when_gap_elapsed() -> None:
    state, clock, sleep = make_state()
    await state.wait_gap()
    clock.t += 2.0
    await state.wait_gap()
    clock.t += 10
    await state.wait_gap()
    assert sleep.calls == []


def test_cooldown_window() -> None:
    state, clock, _ = make_state()
    assert not state.cooling("Brave")
    state.record_bot_check("Brave")
    assert state.cooling("Brave")
    assert not state.cooling("Google")
    clock.t += COOLDOWN_SECONDS - 1
    assert state.cooling("Brave")
    clock.t += 1
    assert not state.cooling("Brave")


def test_next_engine_order_and_wrap() -> None:
    state, _, _ = make_state()
    assert state.next_engine("Brave") == "DuckDuckGo"
    assert state.next_engine("Yahoo") == "Brave"


def test_next_engine_skips_cooling() -> None:
    state, _, _ = make_state()
    state.record_bot_check("DuckDuckGo")
    state.record_bot_check("Google")
    assert state.next_engine("Brave") == "Bing"
    state.record_bot_check("Bing")
    state.record_bot_check("Yahoo")
    assert state.next_engine("Brave") == "Brave"


def test_next_engine_all_cooling_none() -> None:
    state, _, _ = make_state()
    for e in ENGINES:
        state.record_bot_check(e)
    for e in ENGINES:
        assert state.next_engine(e) is None


def test_refusal_normal() -> None:
    state, _, _ = make_state()
    state.record_bot_check("Brave")
    assert state.refusal("Brave") == (
        "Brave is cooling down after a bot check. Use DuckDuckGo instead: https://duckduckgo.com/?q=<query>"
    )


def test_refusal_points_to_engine_after_the_refused_one() -> None:
    state, _, _ = make_state()
    state.record_bot_check("Google")
    assert state.refusal("Google") == (
        "Google is cooling down after a bot check. Use Bing instead: https://www.bing.com/search?q=<query>"
    )


def test_refusal_all_cooling() -> None:
    state, _, _ = make_state()
    for e in ENGINES:
        state.record_bot_check(e)
    assert state.refusal("Brave") == ALL_COOLING


def test_botcheck_hint_normal() -> None:
    state, _, _ = make_state()
    state.record_bot_check("Google")
    assert state.botcheck_hint("Google") == (
        "This is a bot-check page. Don't retry Google; use Bing: https://www.bing.com/search?q=<query>, "
        "or open the official pages directly."
    )


def test_botcheck_hint_all_cooling() -> None:
    state, _, _ = make_state()
    for e in ENGINES:
        state.record_bot_check(e)
    assert state.botcheck_hint("Yahoo") == (
        "This is a bot-check page. Don't retry Yahoo. Open the official pages directly."
    )
    assert ALL_COOLING.endswith("Open the official pages directly.")


async def test_wait_gap_fractional_remaining_sleeps() -> None:
    state, clock, sleep = make_state()
    await state.wait_gap()
    clock.t += 1.5
    await state.wait_gap()
    assert sleep.calls == [pytest.approx(0.5)]


def test_next_engine_unknown_engine_wraps_to_brave() -> None:
    state, _, _ = make_state()
    assert state.next_engine("Unknown") == "Brave"


def test_engine_for_path_must_match_exactly() -> None:
    # Only a trailing slash is ignored; other trailing characters make it a different page.
    assert engine_for("https://search.brave.com/search/?q=a") == "Brave"
    assert engine_for("https://search.brave.com/searchX?q=a") is None
    assert engine_for("https://search.brave.com/search//?q=a") == "Brave"


def test_google_redirect_requires_https_and_valid_url() -> None:
    assert bot_check_engine("https://www.google.com/sorry/index") == "Google"
    assert bot_check_engine("http://www.google.com/sorry/index") is None
    assert bot_check_engine("http://consent.google.com/m?continue=x") is None
    assert bot_check_engine("https://[::1/sorry/") is None
    assert not is_bot_check("https://[::1/sorry/")


def test_ddg_anomaly_modal_alone_is_a_bot_check() -> None:
    url = "https://duckduckgo.com/?q=cats"
    assert bot_check_engine(url, '<div class="anomaly-modal">') == "DuckDuckGo"
    assert bot_check_engine(url, "ANOMALY-MODAL") is None
