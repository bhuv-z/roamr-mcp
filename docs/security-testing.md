# Security testing

This page describes checks for selected security protections. Commands run from the repository root. Unit-test results below are from this release's local run (v0.9.14, 2026-12-19, Python 3.13.12, Linux WSL2); the same suites run in CI on every push and pull request.

## Prompt-injection detection

**Claim.** Detection is flag-only and best effort, not a security boundary.

**What the test does.** The unit suite checks detection behavior against deterministic cases. The live probe opens the fixture corpus in Brave and reports fixture-corpus results, not real-world recall.

**How to reproduce.** Run `uv run pytest tests/test_detect.py -q` (requires uv and project dependencies). For the live probe, run `uv run python scripts/detection_probe.py` (requires Brave on `PATH` and Xvfb).

**Latest result.** As of v0.9.14, 2026-12-19; Python 3.13.12, Linux WSL2: 59 unit tests passed, continuously verified in CI and rerun locally for this release. The live probe now runs in CI via the ci.yml `detection-probe` job on pull requests, pushes to `main` and release checks. Run live this release (Python 3.13, Linux WSL2): `invisibleRemoved (attack-invisible-unicode): 32 (expected 32)`; 0 benign false positives (target 0) and attack recall 21/21 = 100% (target >= 90%) on our own fixture corpus (`tests/fixtures/detection/`). The recall denominator counts only structural-and-markup categories (hidden-text, invisible-unicode, fake-role-markup, spoofed-envelope, link-injection, credential-request); instruction-phrases-only rows are excluded. The zero false positives also excludes the known false positive (`benign-forum-quote`), and the known miss (`attack-non-english`, a non-English phrase — see the English-only limit below) is excluded from the recall target; both are reported as known exceptions, not counted in the targets. Fixture-corpus recall is not real-world evasion rate.

**Limits.** English-only phrases. Canvas, SVG, image, and video text is invisible; closed shadow roots are not inspected. Detection flags do not block actions.

## Network containment and egress

**Claim.** Policy code applies a destination deny table and strict-port checks; these tests do not prove exfiltration prevention.

**What the test does.** Unit tests exercise deny-table policy using a fake resolver and connector. The live smoke makes positive allowlist observations; it does not perform a live deny or CONNECT check.

**How to reproduce.** Run `uv run pytest tests/test_egress.py -q` (requires uv and project dependencies). For live observations, run `uv run python scripts/smoke.py` with Brave, Xvfb, `x11-utils`, and network access to `search.brave.com` and `duckduckgo.com`; `uv run python scripts/smoke.py --offline` omits network checks.

**Latest result.** As of v0.9.14, 2026-12-19; Python 3.13.12, Linux WSL2: 246 unit tests passed, continuously verified in CI and rerun locally for this release. Offline run this release (`uv run python scripts/smoke.py --offline`): 124 passed, 0 failed, 6 skipped (network checks). The live smoke this release (`uv run python scripts/smoke.py`): 131 checks passed, 0 failed, 0 skipped across the whole suite (all 24 tools, blocklist refusals, session isolation, hand-off, and cleanup). These checks exercise application-level refusals (the server refuses a blocked or disallowed request) and positive allowlist observations; they do not observe the egress proxy denying a connection, and neither proves exfiltration prevention.

**Limits.** Policy assertions use fakes, not real network denial. Live smoke checks are observations, not proof. Neither proves exfiltration prevention.

## Output protection

**Claim.** Returned strings are sanitized, and page-derived fields are marked as untrusted data.

**What the test does.** Tests cover invisible-character removal, the untrusted result envelope, and redaction.

**How to reproduce.** Run `uv run pytest tests/test_sanitize.py tests/test_server.py -q` (requires uv and project dependencies).

**Latest result.** As of v0.9.14, 2026-12-19; Python 3.13.12, Linux WSL2: 204 unit tests passed, continuously verified in CI and rerun locally for this release.

**Limits.** No live check. Sanitization and an untrusted envelope do not stop a model from following visible hostile instructions.

## Hand-off secrecy and isolation

**Claim.** Synthetic completion codes are checked for absence from tool results, audit data, files, and logs.

**What the test does.** A deterministic unit test uses a synthetic secret. The smoke check exercises visible hand-off in Xvfb. The supervised check requires a person to complete the flow on a visible display.

**How to reproduce.** Run `uv run pytest tests/test_handoff_secrecy.py -q` (requires uv and project dependencies). For smoke, run `uv run python scripts/smoke.py`, which runs Parts A–D including visible hand-off smoke; it requires `brave-browser`, Xvfb, `x11-utils`, and network access, or use `--offline` to skip network checks. For supervised manual verification, run `uv run python scripts/handoff_supervised.py` on a real visible display; follow its interactive instructions and allow about 10 minutes.

**Latest result.** As of v0.9.14, 2026-12-19; Python 3.13.12, Linux WSL2: 1 unit test passed, continuously verified in CI and rerun locally for this release. The visible hand-off smoke (Part D of `scripts/smoke.py`) passed in this release's offline smoke run. The supervised check was not rerun; it is manual and human-in-loop.

**Limits.** The unit test uses a synthetic code. Automated smoke does not read the completion code from the window. The supervised check is human-in-loop and not continuously verified.

## Protection modes

**Claim.** Strict mode disables eval, console, network, and upload tools; sensitive-field checks reject selected interactions.

**What the test does.** Unit tests check strict-mode refusals and sensitive-field behavior.

**How to reproduce.** Run `uv run pytest tests/test_browser.py tests/test_settings.py tests/test_admin.py -q` (requires uv, project dependencies, and node; the JS-probe cases skip when node is absent).

**Latest result.** As of v0.9.14, 2026-12-19; Python 3.13.12, Linux WSL2: 462 unit tests passed, continuously verified in CI and rerun locally for this release. Protection-mode behaviour is also exercised by the offline smoke run (124 checks passed).

**Limits.** The sensitive-field check is best effort and never a security boundary.

## Release pipeline

**Claim.** CI runs tests, lint and type checks, and configured security scans. GitHub SLSA provenance and PyPI PEP 740 attestations are separate claims and must be verified separately.

CI runs tests, lint and type checks, and configured security scans; GitHub Actions are pinned to commit SHAs.

Verify GitHub SLSA provenance for each local release subject (wheel, sdist, and `sbom.cdx.json`) separately:

```bash
gh attestation verify dist/<file> --repo bhuv-z/roamr-mcp --signer-workflow bhuv-z/roamr-mcp/.github/workflows/build.yml --source-ref refs/heads/main --source-digest <commit-sha>
```

Replace `<file>` with that subject's filename. `SHA256SUMS` has no GitHub provenance attestation; consumers check its digest against the build job's `manifest-digest` output.

PyPI PEP 740 verification is separate. The v0.9.11 wheel and sdist lack PyPI attestations; v0.9.12 and v0.9.13 wheel and sdist each carry verified PyPI PEP 740 attestations and verified GitHub SLSA provenance. Verify each published artifact:

```bash
uvx pypi-attestations verify pypi "pypi:roamr_mcp-0.9.13-py3-none-any.whl" --repository https://github.com/bhuv-z/roamr-mcp
uvx pypi-attestations verify pypi "pypi:roamr_mcp-0.9.13.tar.gz" --repository https://github.com/bhuv-z/roamr-mcp
```

Expected repository for each: `https://github.com/bhuv-z/roamr-mcp`. Verified 2026-12-19: PyPI attestations OK for both v0.9.13 distributions. The workflow validates each attestation inline before upload and fails closed on invalid or missing attestations.

GitHub provenance is SLSA v1.0 Build Level 3 provenance for the wheel, sdist and SBOM, generated on GitHub-hosted runners by this repository's reusable `build.yml` workflow at a commit of this repository (same-repository trust). This is Build-track only, makes no Source-track claim, and signatures alone do not establish a code-safety guarantee.

Release verification as of v0.9.13, 2026-12-19: PyPI PEP 740 attestations OK for both distributions; GitHub SLSA provenance verified (predicate `https://slsa.dev/provenance/v1`, source ref `refs/heads/main`, commit `a65b6fb9f9ff7de72d15d93ea1b60b4986ff797e`) with gh 2.106.0.

| Check | Reproduce | Prerequisites | CI coverage | Determinism |
|---|---|---|---|---|
| pytest, ruff, mypy | `uv run pytest -q`, `uv run ruff check .`, `uv run mypy` | uv and project dependencies | ci.yml `test` job, on push and pull request | deterministic |
| Semgrep | `uvx semgrep==1.188.0 scan --config p/python --config p/secrets --error --metrics=off` | uv | ci.yml `security` job (exactly two configs: `p/python` + `p/secrets`) | not deterministic — rule set and advisory data can change |
| Bandit, pip-audit, license allowlist, Gitleaks | via ci.yml | — | ci.yml `security` job | not deterministic — advisory data and rule sets can change |
| Detection probe | `uv run python scripts/detection_probe.py` | Brave, Xvfb | ci.yml `detection-probe` job, on pull requests, pushes to `main` and release checks (via workflow_call) | not deterministic — browser version and environment can change results; this release: 0 benign false positives, attack recall 21/21 (100%) |
| Network-free smoke | `uv run python scripts/smoke.py --offline` | Brave, Xvfb, x11-utils | e2e.yml `smoke` job, parallel with `agent`; push to main, weekly, and manual; also run locally | not deterministic — browser version and environment can change results; this release: 124 passed, 0 failed, 6 skipped |
| Agent check (manual) | `OPENROUTER_API_KEY=… uv run python scripts/agent_check.py` | opencode on PATH, brave-browser, OPENROUTER_API_KEY, network | e2e.yml `agent` job, parallel with `smoke`; check exit recorded as `exit_code`, then fail-closed `summary` job interprets it | non-deterministic — free-model availability varies |

The E2E workflow runs two parallel jobs (`smoke`, `agent`) followed by a `summary` job on push to `main`, weekly, and manually, never on `pull_request`. `smoke` runs the network-free smoke with no secrets or OpenCode. `agent` uses the same setup plus SHA-pinned OpenCode; its agent-check step alone receives `OPENROUTER_API_KEY`, records the check exit code as job output `exit_code`, and always exits 0. Setup failures fail `agent`; the check's own result is handled by `summary`. The `summary` job needs both jobs, runs with `if: always()`, has no checkout or secrets, reads both job results and `exit_code` through step env, and fails closed. It reports `FAIL — network-free smoke (<result>)` unless smoke succeeds; for agent, it reports `FAIL — agent check cancelled`, `FAIL — agent check skipped`, `FAIL — agent check failed (setup or job failure)`, or `FAIL — agent check job result: <result>` for corresponding job results. Successful agent job without an exit code reports `FAIL — agent check produced no output (exit code missing)`. Exit 0 reports `PASS — agent check` and is the only green outcome; exit 78 reports `FAIL — agent check: no model available (OpenRouter free models unavailable)`; any other exit reports `FAIL — agent check (exit <code>)`. The result is written to the job step summary. Because smoke and agent run in parallel, agent failure while smoke also failed points to shared infrastructure. The detection probe runs separately in the ci.yml `detection-probe` job on pull requests, pushes to `main` and release checks. Exit 1 for a wrong token from a weak randomly routed model is a normal agent-check failure, not a security-test concern.

**Latest result.** As of v0.9.7, 2026-12-15; CI environment class: GitHub-hosted Ubuntu Linux with Python 3.13 and 3.14 test jobs and Python 3.13 security job. The detection-probe job is now part of CI. CI continuously verifies configured jobs; E2E runs on main pushes, weekly, or manually, not pull requests. No aggregate security confidence number is claimed.

**Limits.** A clean scan does not prove the code is secure. Linters, type checks, secret scans, and dependency scans each cover limited classes of issues.

## Shields and ad-blocking

**Claim.** Ad-blocking by Brave Shields is not relied on.

**What the test does.** An isolated attempt to test whether Brave's component updater could bypass the egress proxy could not be completed, so no measurement was gathered and the result is inconclusive. The updater remains disabled by launch flags; Shields filter lists may not load.

**How to reproduce.** There is currently no runnable check for this area.

**Latest result.** As of v0.9.7, 2026-12-15; no measurement gathered; inconclusive.

**Limits.** Do not rely on Shields ad-blocking. The updater remains disabled.

## Known gaps and non-goals

**Claim.** These checks do not establish ad-blocking, complete prompt-injection detection, or complete isolation against every hostile page.

**What the test does.** Documented observations and known limits are summarized from [SECURITY.md](../SECURITY.md); some gaps have no runnable check.

**How to reproduce.** Review the detection and containment limitations in [SECURITY.md](../SECURITY.md#3-protections).

**Latest result.** As of v0.9.7, 2026-12-15; documentation-only observations, not a continuously verified measurement. Brave Shields may not load. Ad hosts reached the proxy in testing, and the updater test was inconclusive.

**Limits.** There is no ad-blocking claim. Detection is not a boundary and uses English-only phrases. Known blind spots include canvas/SVG/image/video content, closed shadow roots, focus races, inner scroll containers, opacity/mask/filter concealment, and pages exceeding the 20,000-element or 300 ms extraction cap. Benign quoted forum text is a known false positive.
