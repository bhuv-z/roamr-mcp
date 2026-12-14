"""Isolated article-extraction worker: newline-delimited JSON jobs on stdin, results on stdout."""

from __future__ import annotations

import contextlib
import json
import sys

from roamr_mcp.reader import ArticleError, extract_article

_LIMIT = 512 * 1024 * 1024
_VISIBLE_CAP = 8 * 1024 * 1024


def _reply(obj: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> None:
    with contextlib.suppress(Exception):  # limit unsupported on some platforms
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_LIMIT, _LIMIT))
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            job = json.loads(line)
            visible = str(job.get("visible_text", ""))[:_VISIBLE_CAP]
            article = extract_article(str(job["html"]), visible)
            _reply({"ok": True, "article": article})
        except ArticleError as exc:
            _reply({"ok": False, "error": str(exc)[:200]})
        except MemoryError:
            _reply({"ok": False, "error": "Article extraction ran out of memory."})
        except Exception as exc:
            _reply({"ok": False, "error": f"Article extraction failed: {type(exc).__name__}"})


if __name__ == "__main__":
    main()
