"""Tests for roamr_mcp.pdf: the Pdf client and pdf_worker subprocess.

Tests drive the real pdf_worker subprocess; no browser or network. Extraction must never open
a socket: one test calls the worker's _extract in-process with socket.socket patched to fail.
"""

import asyncio
import base64
import io
import json
import socket
import sys
import time
import zlib
from typing import Any

import pytest
from pypdf import PdfWriter, get_configuration
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from roamr_mcp import pdf_worker
from roamr_mcp.pdf import MAX_PDF_BYTES, Pdf, PdfError, PdfTooLarge
from roamr_mcp.pdf_worker import _configure
from roamr_mcp.server import _json_result


def _make_one_page_pdf() -> bytes:
    """Build a minimal one-page PDF with known text and title."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject()
    font[NameObject("/Type")] = NameObject("/Font")
    font[NameObject("/Subtype")] = NameObject("/Type1")
    font[NameObject("/BaseFont")] = NameObject("/Helvetica")
    res = DictionaryObject()
    res[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
    page[NameObject("/Resources")] = res
    content = b"BT /F1 12 Tf 100 700 Td (Hello World) Tj ET"
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({NameObject("/Title"): "Test Title"})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_many_page_pdf(count: int) -> bytes:
    """Build a PDF with `count` blank pages."""
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=100, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_rc4_encrypted() -> bytes:
    """Build an RC4-encrypted PDF."""
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("secret")  # default is RC4-128
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_flate_bomb() -> bytes:
    """Build a PDF with a Flate stream that decompresses to 200 MB (exceeds 25 MB cap)."""
    content = b"BT /F1 12 Tf 100 700 Td (AAAA) Tj ET"
    bomb = zlib.compress(content + b"A" * (200 * 1024 * 1024), 9)
    res = b"<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources " + res + b" >>",
        b"<< /Filter /FlateDecode /Length " + str(len(bomb)).encode() + b" >>\nstream\n" + bomb + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, body in enumerate(objs, 1):
        offs.append(len(out))
        out += str(i).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref_off = len(out)
    out += b"xref\n0 5\n0000000000 65535 f \n"
    for off in offs:
        out += f"{off:010d} 00000 n \n".encode()
    out += b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n" + str(xref_off).encode() + b"\n%%EOF\n"
    return bytes(out)


# AES-128 encrypted fixture: generated once with pypdf, base64-encoded.
# No crypto backend needed at test time.
AES_ENCRYPTED_B64 = (
    "JVBERi0xLjMKJeLjz9MKMSAwIG9iago8PAovUHJvZHVjZXIgPDM1MTQ3YzkwZjQ3NjgzMWUwZTY1MjY2ZWIyMzlhNDM5ODg3MjUw"
    "NWUxMGI4NmM0YjUwODBkM2UxYjNiYTQ5YTA+Cj4+CmVuZG9iagoyIDAgb2JqCjw8Ci9UeXBlIC9QYWdlcwovQ291bnQgMQovS2lk"
    "cyBbIDQgMCBSIF0KPj4KZW5kb2JqCjMgMCBvYmoKPDwKL1R5cGUgL0NhdGFsb2cKL1BhZ2VzIDIgMCBSCj4+CmVuZG9iago0IDAg"
    "b2JqCjw8Ci9UeXBlIC9QYWdlCi9SZXNvdXJjZXMgPDwKPj4KL01lZGlhQm94IFsgMC4wIDAuMCAyMDAgMjAwIF0KL1BhcmVudCAy"
    "IDAgUgo+PgplbmRvYmoKNSAwIG9iago8PAovViA0Ci9SIDQKL0xlbmd0aCAxMjgKL1AgNDI5NDk2NzI5MgovRmlsdGVyIC9TdGFu"
    "ZGFyZAovTyA8MGU1MjI5MjVhM2U0ZTg3NGMzY2ZhY2JlZjUxMWE3M2FjNGVjMmJkODY1ZGNkM2Q0NjI3NjE0OTE3YWJmZDdlND4K"
    "L1UgPDgzMDA4Y2YwMGU2MTQ2MDJhZjUwZDIzY2E1NjU1ZDNhMjhiZjRlNWU0ZTc1OGE0MTY0MDA0ZTU2ZmZmYTAxMDg+Ci9DRiA8"
    "PAovU3RkQ0YgPDwKL0F1dGhFdmVudCAvRG9jT3BlbgovQ0ZNIC9BRVNWMgovTGVuZ3RoIDE2Cj4+Cj4+Ci9TdG1GIC9TdGRDRgov"
    "U3RyRiAvU3RkQ0YKPj4KZW5kb2JqCnhyZWYKMCA2CjAwMDAwMDAwMDAgNjU1MzUgZiAKMDAwMDAwMDAxNSAwMDAwMCBuIAowMDAw"
    "MDAwMTEzIDAwMDAwIG4gCjAwMDAwMDAxNzIgMDAwMDAgbiAKMDAwMDAwMDIyMSAwMDAwMCBuIAowMDAwMDAwMzE1IDAwMDAwIG4g"
    "CnRyYWlsZXIKPDwKL1NpemUgNgovUm9vdCAzIDAgUgovSW5mbyAxIDAgUgovSUQgWyA8OGQxNGQ5NTNhYzk4ODE2MWZiYmFlNzJj"
    "OWQxMTc3NGY+IDw4ZDE0ZDk1M2FjOTg4MTYxZmJiYWU3MmM5ZDExNzc0Zj4gXQovRW5jcnlwdCA1IDAgUgo+PgpzdGFydHhyZWYK"
    "NjIyCiUlRU9GCg=="
)


async def test_pdf_extract_normal_roundtrip() -> None:
    """Pdf.extract round-trips a one-page PDF through the real worker."""
    pdf = Pdf()
    await pdf.start()
    try:
        data = _make_one_page_pdf()
        result = await pdf.extract(data)
    finally:
        await pdf.close()
    assert "text" in result
    assert "title" in result
    assert "Hello World" in result["text"]
    assert result["title"] == "Test Title"
    assert result["pdfPages"] == 1
    assert result["pdfPagesTruncated"] is False


async def test_pdf_cancel_mid_job_kills_worker_and_next_returns_own_doc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf = Pdf()
    await pdf.start()
    try:
        proc = pdf._proc
        assert proc is not None and proc.stdout is not None
        started = asyncio.Event()
        blocked = asyncio.Event()

        async def blocked_readline() -> bytes:
            started.set()
            await blocked.wait()
            return b""

        monkeypatch.setattr(proc.stdout, "readline", blocked_readline)

        task = asyncio.create_task(pdf.extract(_make_many_page_pdf(2)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pdf._proc is None

        result = await pdf.extract(_make_one_page_pdf())
        assert result["pdfPages"] == 1
        assert "Hello World" in result["text"]
    finally:
        await pdf.close()


async def test_pdf_400_pages_truncated() -> None:
    """A 400-page PDF truncates text at 300 pages and sets pdfPagesTruncated=True."""
    pdf = Pdf()
    await pdf.start()
    try:
        data = _make_many_page_pdf(400)
        result = await pdf.extract(data)
    finally:
        await pdf.close()
    assert result["pdfPages"] == 400
    assert result["pdfPagesTruncated"] is True
    # Text should have 299 page separators (300 pages joined with "\n\n--- page N ---\n\n")
    assert result["text"].count("--- page") == 299
    assert "\f" not in result["text"]


async def test_pdf_encrypted_rc4_raises_clean_message() -> None:
    """An RC4-encrypted PDF raises PdfError with exactly 'PDF is encrypted'."""
    pdf = Pdf()
    await pdf.start()
    try:
        data = _make_rc4_encrypted()
        with pytest.raises(PdfError) as exc_info:
            await pdf.extract(data)
        assert str(exc_info.value) == "PDF is encrypted"
    finally:
        await pdf.close()


async def test_pdf_encrypted_aes_raises_clean_message() -> None:
    """An AES-encrypted PDF (fixture embedded, no crypto backend at test time) also raises
    exactly 'PDF is encrypted' and never leaks class names like DependencyError."""
    pdf = Pdf()
    await pdf.start()
    try:
        data = base64.b64decode(AES_ENCRYPTED_B64)
        with pytest.raises(PdfError) as exc_info:
            await pdf.extract(data)
        msg = str(exc_info.value)
        assert msg == "PDF is encrypted"
        assert "DependencyError" not in msg
        assert "PdfStreamError" not in msg
        # Any pypdf class name should not appear
        for cls_name in ["PdfReadError", "WrongPasswordError", "LimitReachedError"]:
            assert cls_name not in msg
    finally:
        await pdf.close()


async def test_pdf_broken_xref_raises_and_next_works() -> None:
    """A broken xref raises PdfError (any clean message), and the next job on the SAME client succeeds."""
    pdf = Pdf()
    await pdf.start()
    try:
        valid_data = _make_one_page_pdf()
        # Corrupt the xref by truncating last 50 bytes
        broken = valid_data[:-50]
        with pytest.raises(PdfError):
            await pdf.extract(broken)
        # Same client, next job with valid data should work
        second = await pdf.extract(valid_data)
        assert "text" in second
        assert second["pdfPages"] == 1
    finally:
        await pdf.close()


async def test_pdf_flate_bomb_raises_and_next_works() -> None:
    """A Flate stream decompressing to 200 MB (exceeds 25 MB cap) raises PdfError cleanly,
    does not hang, and the next job still works. The worker's zlib cap guards this."""
    pdf = Pdf()
    await pdf.start()
    try:
        bomb_data = _make_flate_bomb()
        t0 = time.perf_counter()
        with pytest.raises(PdfError):
            await pdf.extract(bomb_data)
        elapsed = time.perf_counter() - t0
        # Should complete quickly (< 10s, not hang)
        assert elapsed < 10.0
        # Next job still works
        valid_data = _make_one_page_pdf()
        second = await pdf.extract(valid_data)
        assert "text" in second
        assert second["pdfPages"] == 1
    finally:
        await pdf.close()


async def test_pdf_oversize_raises_before_spawning() -> None:
    """PDF > 20 MB raises PdfTooLarge before any worker is spawned (fast, no subprocess)."""
    pdf = Pdf()
    try:
        big = b"x" * (MAX_PDF_BYTES + 1)
        t0 = time.perf_counter()
        with pytest.raises(PdfTooLarge) as exc_info:
            await pdf.extract(big)
        elapsed = time.perf_counter() - t0
        # Should raise quickly (< 0.1s, no spawn)
        assert elapsed < 0.1
        assert str(exc_info.value) == "PDF too large to read (over 20 MB)."
        # Verify no subprocess was spawned
        assert pdf._proc is None
    finally:
        await pdf.close()


async def test_pdf_never_opens_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    from roamr_mcp.pdf_worker import _extract

    def _fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("socket.socket() must not be called during extraction")

    monkeypatch.setattr(socket.socket, "__init__", _fail)
    result = _extract(_make_one_page_pdf())
    assert result["ok"] is True
    assert "Hello World" in result["text"]


def test_pdf_page_separators_survive_json_result() -> None:
    """Page separators survive the server's sanitize and JSON serialisation of a read result."""
    result = pdf_worker._extract(_make_many_page_pdf(3))
    result_dict = {
        "tabId": "t",
        "text": result["text"],
        "title": result["title"],
        "pdfPages": 3,
        "pdfPagesTruncated": False,
        "charOffset": 0,
        "charsTotal": len(result["text"]),
        "nextCharOffset": None,
        "url": "https://example.com/doc.pdf",
    }
    body, _ = _json_result("read", result_dict)
    assert "--- page 2 ---" in body
    assert "--- page 3 ---" in body
    assert "\f" not in body


def test_worker_configure_fail_closed_replies_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """When _configure() fails, every job gets an error reply and _extract never runs."""
    monkeypatch.setattr(pdf_worker, "_configure", lambda: False)

    def _no_extract(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("_extract must not run when configuration failed")

    monkeypatch.setattr(pdf_worker, "_extract", _no_extract)

    job = json.dumps({"data": base64.b64encode(_make_one_page_pdf()).decode()})
    monkeypatch.setattr(sys, "stdin", io.StringIO(job + "\n" + job + "\n"))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    pdf_worker.main()

    lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    for line in lines:
        reply = json.loads(line)
        assert reply["ok"] is False
        assert isinstance(reply["error"], str) and reply["error"]


def test_worker_configure_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """_configure() verifies the effective pypdf settings; it must not lower the test
    process's own RLIMIT_AS hard limit (which cannot be raised back)."""
    import resource

    before = resource.getrlimit(resource.RLIMIT_AS)
    monkeypatch.setattr(resource, "setrlimit", lambda *args: None)  # no real limit change here
    assert _configure() is True
    cfg = get_configuration()
    assert cfg.zlib_maximum_output_length == 25 * 1024 * 1024
    assert cfg.jbig2dec_binary is None
    assert resource.getrlimit(resource.RLIMIT_AS) == before
