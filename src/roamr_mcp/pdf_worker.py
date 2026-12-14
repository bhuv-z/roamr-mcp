"""Isolated PDF text-extraction worker: newline-delimited JSON jobs on stdin, results on stdout."""

from __future__ import annotations

import base64
import io
import json
import sys
from typing import Any

_LIMIT = 512 * 1024 * 1024
_PAGE_CAP = 300
_ZLIB_CAP = 25 * 1024 * 1024  # per-stream decompressed output cap


def _reply(obj: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _extract(data: bytes) -> dict[str, Any]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            ok = bool(reader.decrypt(""))
        except Exception:
            ok = False
        if not ok:
            return {"ok": False, "error": "PDF is encrypted"}
    total = len(reader.pages)
    parts: list[str] = []
    for index in range(min(total, _PAGE_CAP)):
        parts.append(reader.pages[index].extract_text() or "")
    meta = reader.metadata
    title = str(meta.title or "") if meta is not None else ""
    text = ""
    for index, part in enumerate(parts):
        if index:
            text += f"\n\n--- page {index + 1} ---\n\n"
        text += part
    return {
        "ok": True,
        "text": text,
        "title": title,
        "pdfPages": total,
        "pdfPagesTruncated": total > _PAGE_CAP,
    }


def _configure() -> bool:
    ok = True
    # RLIMIT_AS (best-effort on Unix; required on Linux)
    try:
        import resource
    except ImportError:
        pass  # non-Unix: no RLIMIT_AS, acceptable
    else:
        try:
            resource.setrlimit(resource.RLIMIT_AS, (_LIMIT, _LIMIT))
        except Exception:
            ok = False
    # pypdf config: bound zlib output, disable jbig2dec shell-out
    try:
        from pypdf import get_configuration, overwrite_configuration

        overwrite_configuration(zlib_maximum_output_length=_ZLIB_CAP, jbig2dec_binary=None)
        cfg = get_configuration()
        if cfg.zlib_maximum_output_length != _ZLIB_CAP or cfg.jbig2dec_binary is not None:
            ok = False
    except Exception:
        ok = False
    return ok


def main() -> None:
    ok = _configure()
    for line in sys.stdin:
        if not line.strip():
            continue
        if not ok:
            _reply({"ok": False, "error": "PDF extraction is misconfigured."})
            continue
        try:
            job = json.loads(line)
            data = base64.b64decode(str(job["data"]), validate=True)
            _reply(_extract(data))
        except MemoryError:
            _reply({"ok": False, "error": "PDF extraction ran out of memory."})
        except Exception as exc:
            _reply({"ok": False, "error": f"PDF extraction failed: {type(exc).__name__}"})


if __name__ == "__main__":
    main()
