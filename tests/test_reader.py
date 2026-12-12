"""Tests for roamr_mcp.reader: the pure extract_article filter and the Reader worker client.

The Reader tests drive the real reader_worker subprocess through the Reader client; no browser,
network or daemon runs. Extraction must never fetch: one test monkeypatches socket.socket so any
attempt to open a socket fails the test.
"""

import socket
from typing import Any

import pytest

from roamr_mcp.reader import MAX_HTML_BYTES, ArticleError, ArticleTooLarge, Reader, extract_article

NORMAL_HTML = (
    "<html><head><title>Title</title></head>"
    "<body><article><h1>Title</h1><p>Hello visible world</p></article></body></html>"
)
NORMAL_VISIBLE = "Title Hello visible world"

HIDDEN_PARA_HTML = (
    "<html><head><title>Title</title></head>"
    "<body><article><h1>Title</h1><p>Hello visible world</p>"
    "<p>hidden evil text</p></article></body></html>"
)

SPAN_HTML = (
    "<html><head><title>Title</title></head>"
    "<body><article><h1>Title</h1>"
    '<p>Hello <span style="display:none">SECRET</span> world</p></article></body></html>'
)
SPAN_VISIBLE = "Hello world"

META_HTML = (
    "<html><head><title>Meta Title</title>"
    '<meta name="author" content="Jane Doe">'
    '<meta name="date" content="2024-01-15"></head>'
    "<body><article><h1>Meta Title</h1><p>Body text here</p></article></body></html>"
)
META_VISIBLE = "Meta Title Body text here"

NO_ARTICLE_HTML = "<html><body></body></html>"

TITLE_PARA_HTML = (
    "<html><head><title>Title</title></head>"
    "<body><article><h1>Title</h1><p>Title</p><p>Real body</p></article></body></html>"
)
TITLE_PARA_VISIBLE = "Title Real body"

OVERSIZE_HTML = "<html><body>" + "a" * MAX_HTML_BYTES + "</body></html>"


def test_extract_article_normal() -> None:
    """A clean article keeps every paragraph and removes nothing."""
    result = extract_article(NORMAL_HTML, NORMAL_VISIBLE)
    assert result is not None
    assert result["title"] == "Title"
    assert "Hello visible world" in result["body"]
    assert result["articleHiddenRemoved"] == 0


def test_extract_article_drops_paragraph_absent_from_visible_text() -> None:
    """A paragraph not present in the rendered visible text is dropped and counted."""
    result = extract_article(HIDDEN_PARA_HTML, NORMAL_VISIBLE)
    assert result is not None
    assert "hidden evil text" not in result["body"]
    assert result["articleHiddenRemoved"] == len("hidden evil text")


def test_extract_article_drops_leading_paragraph_repeating_title() -> None:
    """A leading body paragraph equal to the title is dropped without counting as hidden."""
    result = extract_article(TITLE_PARA_HTML, TITLE_PARA_VISIBLE)
    assert result is not None
    assert "Real body" in result["body"]
    assert result["body"].split("\n\n")[0] == "Real body"
    assert not result["body"].startswith("Title")
    assert result["articleHiddenRemoved"] == 0


def test_extract_article_drops_paragraph_with_hidden_span() -> None:
    """Text hidden inside a paragraph via display:none never reaches the body."""
    result = extract_article(SPAN_HTML, SPAN_VISIBLE)
    assert result is not None
    assert "SECRET" not in result["body"]
    assert result["articleHiddenRemoved"] > 0


def test_extract_article_returns_none_without_article() -> None:
    """A page with no extractable article returns None."""
    assert extract_article(NO_ARTICLE_HTML, "") is None


def test_extract_article_oversize_raises() -> None:
    """HTML larger than MAX_HTML_BYTES raises ArticleTooLarge before parsing."""
    with pytest.raises(ArticleTooLarge):
        extract_article(OVERSIZE_HTML, "")


def test_extract_article_metadata() -> None:
    """Title, author and date come back as strings when the page carries them."""
    result = extract_article(META_HTML, META_VISIBLE)
    assert result is not None
    assert result["title"]
    assert isinstance(result["author"], str)
    assert isinstance(result["date"], str)


def test_extract_article_never_opens_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Extraction is pure parsing: it must not open a single socket."""

    def _fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("socket.socket() must not be called during extraction")

    monkeypatch.setattr(socket.socket, "__init__", _fail)
    result = extract_article(NORMAL_HTML, NORMAL_VISIBLE)
    assert result is not None
    assert result["title"] == "Title"


async def test_reader_extract_roundtrip() -> None:
    """Reader.extract round-trips a job through the real worker subprocess."""
    reader = Reader()
    await reader.start()
    try:
        result = await reader.extract(NORMAL_HTML, NORMAL_VISIBLE)
    finally:
        await reader.close()
    assert "title" in result
    assert "body" in result


async def test_reader_extract_oversize_raises_without_spawning() -> None:
    """Oversize HTML raises ArticleTooLarge before any worker is spawned."""
    reader = Reader()
    try:
        with pytest.raises(ArticleTooLarge):
            await reader.extract(OVERSIZE_HTML, "")
    finally:
        await reader.close()


async def test_reader_extract_no_article_raises() -> None:
    """A page with no article makes the worker reply article null and the client raises."""
    reader = Reader()
    await reader.start()
    try:
        with pytest.raises(ArticleError, match="No article found"):
            await reader.extract(NO_ARTICLE_HTML, "")
    finally:
        await reader.close()


async def test_reader_start_and_close_are_idempotent() -> None:
    """Calling start() twice and close() twice raises nothing."""
    reader = Reader()
    await reader.start()
    await reader.start()
    await reader.close()
    await reader.close()


async def test_reader_extract_large_body_roundtrip() -> None:
    """A reply larger than the 64 KiB StreamReader default round-trips intact."""
    words = "word " * 21000  # ~105 KB (the leading title paragraph is dropped, so keep it over 100 KB)
    html = "<html><body><article><h1>T</h1><p>" + words + "</p></article></body></html>"
    visible = "T " + words
    reader = Reader()
    await reader.start()
    try:
        result = await reader.extract(html, visible)
    finally:
        await reader.close()
    assert len(result["body"]) > 100_000
    assert "word" in result["body"]
