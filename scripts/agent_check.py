"""Prove the ``roamr-headless`` MCP server works through a real AI agent.

Writes a local HTML page containing a random token into a private temp directory,
configures OpenCode (project config in that directory) to expose only the
``roamr-headless`` MCP tools, then asks a free OpenRouter model to open the page
through the browser tool and reply with the token. The token never appears in the
prompt, so a matching reply proves the agent really drove the server.

Only synthetic data is sent to the model. Standard library only; needs ``uv`` and
``opencode`` on PATH, ``OPENROUTER_API_KEY``, and ``brave-browser`` for the server.

Exit codes: 0 = token matched, 1 = real failure, 78 = every free model transiently unavailable.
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

FREE_MODELS = (
    "openrouter/meta/muse-ember-1.1:free",
    "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
)

_TERMINAL_ERRORS = {
    "provider.auth",
    "provider.quota",
    "provider.free-limit",
    "provider.budget-limit",
    "provider.model-budget-limit",
    "provider.go-limit",
    "provider.invalid-request",
    "provider.no-route",
    "provider.unsupported-operation",
    "provider.invalid-output",
    "provider.unknown",
    "tool.execution",
    "tool.interrupted",
    "unknown",
    "aborted",
}
_TRANSIENT_ERRORS = {"provider.rate-limit", "provider.timeout", "provider.internal", "provider.transport"}
_STATUS_FAIL = frozenset({401, 402, 403, 404})


def _redact(text: str) -> str:
    """Mask API keys before relaying or truncating output."""
    keys = {key for name in ("OPENROUTER_API_KEY", "OPENCODE_API_KEY") if (key := os.environ.get(name))}
    for key in sorted(keys, key=len, reverse=True):
        text = text.replace(key, "***")
    return text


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


def _event_error(event: dict[str, Any]) -> dict[str, Any]:
    error = event.get("error")
    return error if isinstance(error, dict) else {}


def _error_outcome(error: dict[str, Any]) -> str:
    """Retry only recognized transient errors without a terminal HTTP status."""
    error_type = error.get("type")
    status = error.get("status")
    if isinstance(error_type, str) and error_type in _TERMINAL_ERRORS:
        return "fail"
    if isinstance(status, int) and status in _STATUS_FAIL:
        return "fail"
    if isinstance(error_type, str) and error_type in _TRANSIENT_ERRORS:
        return "unavailable"
    return "fail"


def _error_message(error: dict[str, Any]) -> str:
    message = error.get("message")
    return _redact(message).strip() if isinstance(message, str) else "error event without a message"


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
    label = _redact(model)
    try:
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    except subprocess.TimeoutExpired:
        return "unavailable", f"{label}: timed out after {timeout}s"
    except FileNotFoundError:
        return "fail", "opencode not found on PATH"
    events = parse_events(proc.stdout)
    errors = [_event_error(e) for e in events if e.get("type") == "error"]
    for error in reversed(errors):
        if _error_outcome(error) == "fail":
            return "fail", f"{label}: {_error_message(error)[:300]}"
    if errors:
        return "unavailable", f"{label}: {_error_message(errors[-1])[:300]}"
    if proc.returncode != 0:
        tail = _redact(proc.stderr).strip()[-300:]
        return "fail", f"{label}: exit {proc.returncode}: {tail}"
    for event in reversed(events):
        text = _event_text(event)
        if text is not None:
            return "reply", _redact(text)
    return "fail", f"{label}: no model reply in output"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that an AI agent can use the roamr-headless MCP server (random-token proof).",
        epilog="Exit codes: 0 pass, 1 fail, 78 all models transiently unavailable.",
    )
    parser.add_argument("--timeout", type=int, default=150, help="seconds allowed per model run (default: 150)")
    args = parser.parse_args(argv)

    if not os.environ.get("OPENROUTER_API_KEY", "").strip():
        print("FAIL: OPENROUTER_API_KEY is missing or blank", file=sys.stderr)
        return EXIT_FAIL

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
                print(f"PASS: {_redact(model)} returned the correct token (masked: {token[:2]}***)")
                return EXIT_PASS
            print(f"FAIL: {_redact(model)} reply did not contain the expected token", file=sys.stderr)
            return EXIT_FAIL

        print(f"UNAVAILABLE: all {unavailable} free models unavailable", file=sys.stderr)
        return EXIT_SKIPPED
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
