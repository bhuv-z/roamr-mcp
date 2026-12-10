"""Prove the ``roamr-headless`` MCP server works through a real AI agent.

Writes a local HTML page containing a random token into a private temp directory,
configures OpenCode (project config in that directory) to expose only the
``roamr-headless`` MCP tools, then asks a free OpenCode model to open the page
through the browser tool and reply with the token. The token never appears in the
prompt, so a matching reply proves the agent really drove the server.

Only synthetic data is sent to the model. Standard library only; needs ``uv`` and
``opencode`` on PATH, plus ``brave-browser`` for the server.

Exit codes: 0 = token matched, 1 = real failure, 78 = no model available (every free model
unavailable, rate-limited or offline).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO = Path(__file__).resolve().parent.parent

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_SKIPPED = 78

# Must match the models the E2E service account is allowed to use in the OpenCode Console.
FREE_MODELS = (
    "opencode/muse-ember-1.1-free",
    "opencode/nemotron-3.5-lightning-free",
)

# Error type/message fragments meaning "this model cannot be used right now".
_UNAVAILABLE = re.compile(
    r"unavailable|no-route|free.?limit|usage limit|limit reached|rate.?limit|quota|overload"
    r"|too many requests|\b(401|403|429|502|503|529)\b"
    r"|unauthori[sz]ed|forbidden|not authenticated|credential|sign.?in|auth|timed? ?out|network|offline"
    r"|ECONN|ENOTFOUND|EAI_AGAIN|fetch failed|capacity",
    re.IGNORECASE,
)


def _redact(text: str) -> str:
    """Mask the OpenCode API key in relayed output so it never reaches logs."""
    key = os.environ.get("OPENCODE_API_KEY")
    return text.replace(key, "***") if key else text


def build_config() -> dict[str, Any]:
    """OpenCode project config: deny everything, then allow only roamr-headless tools (last match wins)."""
    return {
        "mcp": {
            "servers": {
                "roamr-headless": {
                    "type": "local",
                    "command": ["uv", "run", "--directory", str(REPO), "roamr-mcp", "--headless"],
                }
            }
        },
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "roamr-headless_*", "resource": "*", "effect": "allow"},
        ],
    }


def build_prompt(page_url: str) -> str:
    return (
        f"Use the roamr-headless browser tools to open this page: {page_url} "
        "Read the visible page text. It contains a line of the form 'token:<value>'. "
        'Reply with ONLY this JSON object and nothing else: {"status":"ok","token":"<value>"} '
        "where <value> is the exact text that follows 'token:' on the page."
    )


def _event_text(event: dict[str, Any]) -> str | None:
    """Text of a model text event (OpenCode JSON event stream), or None for other events."""
    if event.get("type") != "text":
        return None
    part = event.get("part")
    for holder in (part if isinstance(part, dict) else None, event):
        if holder is not None and isinstance(holder.get("text"), str):
            return str(holder["text"])
    return None


def parse_events(stdout: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _error_message(event: dict[str, Any]) -> str:
    error = event.get("error")
    if isinstance(error, dict):
        return f"{error.get('type', '')} {error.get('message', '')}"
    return str(error)


def extract_reply(text: str) -> dict[str, Any] | None:
    """The last JSON object in the model's reply (tolerates code fences / surrounding prose)."""
    for match in reversed(re.findall(r"\{[^{}]*\}", text)):
        try:
            obj = json.loads(match)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def run_model(model: str, tmp: Path, prompt: str, timeout: int) -> tuple[str, str]:
    """Run one model. Returns (outcome, detail); outcome is 'reply', 'unavailable' or 'fail'."""
    cmd = ["opencode", "--standalone", "run", "--auto", "--format", "json", "--model", model, "--archived", prompt]
    try:
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    except subprocess.TimeoutExpired:
        return "fail", f"{model}: timed out after {timeout}s"
    except FileNotFoundError:
        return "fail", "opencode not found on PATH"
    events = parse_events(proc.stdout)
    texts = [t for t in (_event_text(e) for e in events) if t is not None]
    errors = [_error_message(e) for e in events if e.get("type") == "error"]
    if texts:
        return "reply", texts[-1]
    if errors:
        kind = "unavailable" if any(_UNAVAILABLE.search(e) for e in errors) else "fail"
        return kind, _redact(f"{model}: {errors[-1].strip()[:300]}")
    if proc.returncode != 0:
        tail = proc.stderr.strip()[-300:]
        kind = "unavailable" if _UNAVAILABLE.search(tail) else "fail"
        return kind, _redact(f"{model}: exit {proc.returncode}: {tail}")
    return "fail", f"{model}: no model reply in output"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that an AI agent can use the roamr-headless MCP server (random-token proof).",
        epilog="Exit codes: 0 pass, 1 fail, 78 no model available (the E2E workflow treats this as a failure).",
    )
    parser.add_argument("--timeout", type=int, default=150, help="seconds allowed per model run (default: 150)")
    args = parser.parse_args(argv)

    token = secrets.token_urlsafe(16)
    tmp = Path(tempfile.mkdtemp(prefix="agent-check-")).resolve()
    try:
        page = tmp / "page.html"
        page.write_text(f"<html><body><p>token:{token}</p></body></html>\n", encoding="utf-8")
        (tmp / "opencode.jsonc").write_text(json.dumps(build_config(), indent=2), encoding="utf-8")
        prompt = build_prompt("file://" + quote(str(page), safe="/"))

        unavailable = 0
        for model in FREE_MODELS:
            outcome, detail = run_model(model, tmp, prompt, args.timeout)
            if outcome == "unavailable":
                unavailable += 1
                print(f"model unavailable, trying next: {detail}", file=sys.stderr)
                continue
            if outcome == "fail":
                print(f"FAIL: {detail}", file=sys.stderr)
                return EXIT_FAIL
            reply = extract_reply(detail)
            if reply is not None and reply.get("status") == "ok" and reply.get("token") == token:
                print(f"PASS: {model} returned the correct token (masked: {token[:2]}***)")
                return EXIT_PASS
            print(f"FAIL: {model} reply did not contain the expected token", file=sys.stderr)
            return EXIT_FAIL

        print(f"UNAVAILABLE: all {unavailable} free models unavailable", file=sys.stderr)
        return EXIT_SKIPPED
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
