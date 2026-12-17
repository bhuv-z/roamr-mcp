import json
import subprocess
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest

OPENROUTER_KEY = "sk-test-openrouter-1234"
OPENCODE_KEY = "sk-test-opencode-5678"


@pytest.fixture
def agent_check(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("OPENROUTER_API_KEY", OPENROUTER_KEY)
    monkeypatch.setenv("OPENCODE_API_KEY", OPENCODE_KEY)
    return import_module("scripts.agent_check")


@pytest.fixture
def workdir(agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    monkeypatch.setattr(agent_check.tempfile, "mkdtemp", lambda **kwargs: str(path))
    return path


def _error(error_type: str, message: str = "provider error", *, status: int | None = None) -> dict[str, object]:
    error: dict[str, object] = {"type": error_type, "message": message, "response": {"body": "must not be relayed"}}
    if status is not None:
        error["status"] = status
    return {"type": "error", "error": error}


def _text(text: str) -> dict[str, object]:
    return {"type": "text", "part": {"type": "text", "text": text}}


def _mock_process(
    monkeypatch: pytest.MonkeyPatch, *events: dict[str, object], returncode: int = 0, stderr: str = ""
) -> None:
    stdout = "\n".join(json.dumps(event) for event in events)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], returncode, stdout, stderr)
    )


def test_free_models(agent_check: ModuleType) -> None:
    assert agent_check.FREE_MODELS == ("openrouter/openrouter/free",)


@pytest.mark.parametrize("key", [None, "", " \t"])
def test_missing_key(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], key: str | None
) -> None:
    if key is None:
        monkeypatch.delenv("OPENROUTER_API_KEY")
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", key)

    def unexpected_run(*args: object, **kwargs: object) -> None:
        pytest.fail("subprocess ran without an OpenRouter key")

    monkeypatch.setattr(subprocess, "run", unexpected_run)
    assert agent_check.main([]) == 1
    assert "OPENROUTER_API_KEY is missing or blank" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error_type", "message", "outcome"),
    [
        ("provider.quota", "requires credits", "fail"),
        ("provider.auth", "rate limit reached", "fail"),
        ("provider.rate-limit", "provider error", "unavailable"),
        ("provider.timeout", "provider error", "unavailable"),
    ],
)
def test_structured_errors_beat_text(
    agent_check: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_type: str,
    message: str,
    outcome: str,
) -> None:
    _mock_process(monkeypatch, _text("reply"), _error(error_type, message), returncode=1)
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == (outcome, f"model: {message}")


def test_terminal_error_beats_later_transient_error(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _mock_process(monkeypatch, _error("provider.quota", "requires credits"), _error("provider.rate-limit"))
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("fail", "model: requires credits")


@pytest.mark.parametrize("status", [401, 402, 403, 404])
def test_terminal_status_beats_transient_type(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    _mock_process(
        monkeypatch, _error("provider.rate-limit", "terminal status", status=status), _error("provider.rate-limit")
    )
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("fail", "model: terminal status")


@pytest.mark.parametrize(
    ("event", "message"),
    [
        (_error("provider.weird", "unknown error type", status=429), "unknown error type"),
        ({"type": "error", "error": []}, "error event without a message"),
    ],
)
def test_unrecognized_error_blocks_retry(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: dict[str, object], message: str
) -> None:
    _mock_process(monkeypatch, event, _error("provider.rate-limit", status=429))
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("fail", f"model: {message}")


def test_all_transient_errors_allow_retry(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _mock_process(
        monkeypatch,
        _error("provider.rate-limit", "first", status=429),
        _error("provider.rate-limit", "last", status=429),
        returncode=1,
    )
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("unavailable", "model: last")


def test_error_redacted_before_truncation(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    padding = "x" * 291
    message = f"{OPENCODE_KEY} {padding} {OPENROUTER_KEY} end"
    _mock_process(monkeypatch, _error("provider.auth", message))
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("fail", f"model: *** {padding} *** ")


def test_nonzero_without_error_is_terminal(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    padding = "x" * 273
    stderr = f"discard {OPENROUTER_KEY} {padding} rate limit {OPENCODE_KEY}"
    _mock_process(monkeypatch, _text("reply"), returncode=1, stderr=stderr)
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == (
        "fail",
        f"model: exit 1: discard *** {padding} rate limit ***",
    )


def test_last_reply_is_redacted(agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mock_process(monkeypatch, _text("first"), _text(f"rate limit {OPENROUTER_KEY} {OPENCODE_KEY}"))
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("reply", "rate limit *** ***")


def test_no_reply_is_terminal(agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mock_process(monkeypatch)
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == ("fail", "model: no model reply in output")


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (subprocess.TimeoutExpired("opencode", 10), ("unavailable", "model: timed out after 10s")),
        (FileNotFoundError(), ("fail", "opencode not found on PATH")),
    ],
)
def test_subprocess_exceptions(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception, outcome: tuple[str, str]
) -> None:
    def raise_error(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(subprocess, "run", raise_error)
    assert agent_check.run_model("model", tmp_path, "prompt", 10) == outcome


@pytest.mark.parametrize(("outcomes", "exit_code"), [(["unavailable"], 78), (["fail"], 1)])
def test_main_stops_on_terminal_failure(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, workdir: Path, outcomes: list[str], exit_code: int
) -> None:
    attempts = iter(outcomes)
    monkeypatch.setattr(agent_check, "run_model", lambda *args: (next(attempts), "detail"))
    assert agent_check.main([]) == exit_code
    assert next(attempts, None) is None
    assert not workdir.exists()


def test_main_retries_timeout_and_passes(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, workdir: Path
) -> None:
    page_value = "fixedtoken123"
    monkeypatch.setattr(agent_check.secrets, "token_urlsafe", lambda size: page_value)
    models: list[str] = []
    monkeypatch.setattr(agent_check, "FREE_MODELS", ["synthetic/model-a", "synthetic/model-b"])

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        models.append(cmd[cmd.index("--model") + 1])
        if len(models) == 1:
            raise subprocess.TimeoutExpired("opencode", 10)
        stdout = json.dumps(_text(json.dumps({"status": "ok", "token": page_value})))
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert agent_check.main([]) == 0
    assert models == ["synthetic/model-a", "synthetic/model-b"]
    assert not workdir.exists()


def test_main_singleton_success(agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    page_value = "pagetoken123"
    monkeypatch.setattr(agent_check.secrets, "token_urlsafe", lambda size: page_value)
    models: list[str] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        models.append(cmd[cmd.index("--model") + 1])
        stdout = json.dumps(_text(json.dumps({"status": "ok", "token": page_value})))
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert agent_check.main([]) == 0
    assert models == ["openrouter/openrouter/free"]
    assert not workdir.exists()


def test_singleton_transient_no_retry_message(
    agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(agent_check, "run_model", lambda *args: ("unavailable", "detail"))
    assert agent_check.main([]) == 78
    captured = capsys.readouterr()
    assert "trying next" not in captured.err


def test_main_wrong_token_fails(agent_check: ModuleType, monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    monkeypatch.setattr(agent_check.secrets, "token_urlsafe", lambda size: "pagetoken123")
    stdout = json.dumps(_text(json.dumps({"status": "ok", "token": "wrong-token"})))
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
    )
    assert agent_check.main([]) == 1
    assert not workdir.exists()


@pytest.mark.parametrize(("cutoff_key", "other_key"), [(OPENROUTER_KEY, OPENCODE_KEY), (OPENCODE_KEY, OPENROUTER_KEY)])
@pytest.mark.parametrize("structured", [True, False], ids=["error-event", "stderr-fallback"])
def test_main_redacts_keys_at_cutoff(
    agent_check: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    workdir: Path,
    capsys: pytest.CaptureFixture[str],
    cutoff_key: str,
    other_key: str,
    structured: bool,
) -> None:
    # The unredacted input is 304 chars. Slicing first would clip four chars off one key.
    padding = "x" * (302 - len(cutoff_key) - len(other_key))
    if structured:
        _mock_process(monkeypatch, _error("provider.auth", f"{other_key} {padding} {cutoff_key}"))
    else:
        _mock_process(monkeypatch, returncode=1, stderr=f"{cutoff_key} {padding} {other_key}")

    assert agent_check.main([]) == 1
    assert not workdir.exists()
    captured = capsys.readouterr()
    for output in (captured.out, captured.err):
        for key in (OPENROUTER_KEY, OPENCODE_KEY):
            assert key not in output
            assert key[:-4] not in output
            assert key[-8:] not in output
    assert captured.err.count("***") == 2
