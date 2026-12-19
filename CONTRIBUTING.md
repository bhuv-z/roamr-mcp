# Contributing

This guide covers setup, checks, branches, tests, dependencies and releases for `roamr-mcp`. The README is the reference for what the project does. See [SECURITY.md](SECURITY.md) for the security model.

## 1. Setup

1. Install the system packages listed under [Requirements](README.md#requirements) in the README. You need Brave for Linux and Xvfb for smoke tests. Smoke tests also require `xwininfo` (`x11-utils`); install it with `sudo apt install x11-utils`.
2. Install the Python dependencies (uv installs Python 3.13 or newer if needed):

   ```bash
   uv sync
   ```

3. Install the pre-commit hooks once:

   ```bash
   uv tool install pre-commit && pre-commit install
   ```

## 2. Checks before pushing

Run these from the repository root (the same commands CI runs):

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

The pre-commit hooks (`.pre-commit-config.yaml`) run on each commit:

- Basic file checks (YAML/TOML validity, end-of-file newline, trailing whitespace, large files, private-key detection)
- `ruff` (lint and format)
- `gitleaks` (secret scanning)
- `semgrep` (Python and secrets rulesets)
- `bandit` (security lint of `src/`)
- `mypy` (strict mode)
- `pytest`

`main` should be protected: require a pull request and passing CI before merge. **The hooks are still the local enforcement.** Nothing stops a push that skipped them, so do not use `--no-verify`. If a hook fails, fix the cause.

**Mutation testing (optional).** Run it with `uv run --with mutmut mutmut run`. The configuration is in `pyproject.toml` under `[tool.mutmut]`: it mutates `src/roamr_mcp/helpers.py`, `settings.py`, `search_engines.py` and `local_view.py`, selects tests from `tests/`, and copies `src/` along. Results go in `mutants/`, which is git-ignored. mutmut is not a project dependency; `--with` installs it only for that run.

## 3. Branches and merging

- Do the work on a feature branch.
- Merge into `main` through a pull request only.
- CI must be green before merging. CI runs on every push and pull request:
  - `ruff` (lint and format check), `mypy` and `pytest` on Python 3.13 and 3.14;
  - `semgrep` (Python and secrets rulesets), `bandit` (`src/`), `pip-audit`, a license allowlist and `gitleaks`, in a separate security job on Python 3.13.
  - the detection probe (`ci.yml` `detection-probe` job) on a real headless Brave under Xvfb; this job runs on pull requests, pushes to `main`, release checks and manual release runs (`workflow_dispatch`), not on other branch pushes.

The `detection probe` check is a required status check for merges to `main`, enforced by a repository ruleset.

## 4. Tests

- Unit tests use mocks. They **never start a real browser**.
- Three tests (`test_sensitive_probe_*`) run the sensitive-field classifier in Node against a fake DOM and are skipped when `node` is not on `PATH`; Node is an optional test dependency.
- The browser behaviour is verified by the E2E workflow (on push to `main`) and locally.
- Real-browser checks are done locally, against an installed Brave. `scripts/smoke.py` drives a real Brave in headless mode (on Xvfb). It verifies all 24 tools, the daemon lifecycle, upload restrictions, debug gating and cleanup. Run it from the repository root:

  ```bash
  uv run python scripts/smoke.py              # full run, needs search.brave.com and duckduckgo.com
  uv run python scripts/smoke.py --offline    # network-free
  ```

  It needs Brave for Linux on your `PATH` (or `BRAVE_BIN`), Xvfb and network access to `search.brave.com` and `duckduckgo.com`. `--offline` skips the Brave Search open/read, throttle and controlFilter checks and uses a local page instead. Both modes run visible hand-off checks in private Xvfb and require `xwininfo`; missing `xwininfo` fails the hand-off checks.

`scripts/agent_check.py` proves the chain end to end: it writes a page with a random token into a temp dir, configures OpenCode to allow only the `roamr-headless` tools, and asks the OpenRouter free router (`openrouter/openrouter/free`) to read the page and return the token. The router picks a free model at random each run, so results vary run to run. A run can fail with exit 1 when a weak randomly routed model returns a wrong token, even though the router is available. It requires `OPENROUTER_API_KEY`. It exits 0 when the token matches, 1 on a real failure, and 78 when the free router is transiently unavailable (timeout, rate limit, overload).

The E2E workflow reads the GitHub secret `OPENROUTER_API_KEY_E2E` into `OPENROUTER_API_KEY` on the agent-check step only. `scripts/agent_check.py` runs `opencode --standalone` so the key reaches the OpenCode server process, and masks `OPENROUTER_API_KEY` (and legacy `OPENCODE_API_KEY`) as `***` in anything it relays. Only synthetic data is sent to OpenRouter and its model providers.

## 5. Dependency updates

- Dependabot opens weekly pull requests for uv dependencies and GitHub Actions. Minor and patch updates are grouped (see `.github/dependabot.yml`).
- **Before merging any update to `playwright` or `mcp`**, run `uv run python scripts/smoke.py`. Run it also before merging browser-related changes.
- Check that CI passes on the update before merging.

## 6. Adding dependencies or system packages

Before you add a Python package, an MCP server, a plugin, or any external binary:

1. **Check the source and maintenance.** Look at who maintains it, when it was last released, and whether issues are answered.
2. **Check the license.** The CI license allowlist (`.github/workflows/ci.yml`) accepts, for example, MIT, MIT-0, BSD-2-Clause, BSD-3-Clause, Apache-2.0, ISC, MPL-2.0, PSF-2.0 and Unlicense (the full allowlist is in `.github/workflows/ci.yml`). **GPL, LGPL and AGPL are not allowed.** A license outside this list fails CI.
3. **Ask the repository owner first.** Do not add a dependency or server without approval.
4. **Document it.** Every new system package or external binary must be added to the README [Requirements](README.md#requirements) section, with its install command and the feature that needs it. Otherwise the change is not done.
5. **Update the lockfile** with `uv add` or `uv lock`, and commit `uv.lock` with the change. CI installs with `uv sync --locked`.

## 7. README

The README must always match the code. Update it in the same change whenever you change tools or their parameters, CLI commands, environment variables, install or setup steps, configuration examples, security behaviour, or known limits. Check that commands in the README run as written and that names and defaults match the source.

## 8. Releases

Every merge to `main` is a release; there is no manual tag step.

Before release, run the supervised hand-off check locally from the repository root on a real visible display:

```bash
uv run python scripts/handoff_supervised.py
```

Keep the check running in one terminal. Read the completion code in the hand-off window, then run the exact printed command in a second terminal. The command prompts with `getpass`, which hides the code as you type. The check waits up to 590 seconds and prints a code-free `RESULT: PASS` or `RESULT: FAIL`; it does not capture screenshots or tool output. Release is blocked unless the result is `RESULT: PASS`.

This check uses a local fixture, not a real account. Automated smoke checks do not read the completion code from the window. Exact code-leak coverage is synthetic: tests use a forced synthetic code and check that it is absent from tool results, audit logs, and files.

Before release, re-run `uv run python scripts/detection_probe.py` and `uv run python scripts/smoke.py` (which runs Parts A–D, including the visible hand-off smoke). The detection probe also runs automatically in CI (`ci.yml`). Record results in [docs/security-testing.md](docs/security-testing.md) and update its “as of vX.Y.Z” stamps.

1. Bump `version` in `pyproject.toml` in the pull request. Every PR must bump it: CI's `version-bumped` job fails if the version is not greater than the latest `v*` tag (PEP 440 ordering), and passes when there are no tags yet. Dependabot PRs are exempt.
2. Merge with CI green. The release workflow (`.github/workflows/release.yml`) runs on `main`: (1) runs CI checks; (2) calls reusable `build.yml` to build the wheel, sdist, SBOM (`sbom.cdx.json`) and `SHA256SUMS`, then attest the wheel, sdist and SBOM; (3) the `release` job verifies those three subjects with `gh attestation verify`, then drafts and publishes the GitHub release; (4) the main-only `pypi` job generates PEP 740 attestation sidecars for the wheel and sdist, validates them inline, and intends to submit them with both distributions to PyPI. Workflow intent is not proof of successful upload: v0.9.11 wheel and sdist lack PyPI attestations; v0.9.12 and v0.9.13 wheel and sdist PyPI PEP 740 attestations and GitHub SLSA provenance are verified (v0.9.12 2026-12-18; v0.9.13 2026-12-19). GitHub SLSA provenance is separate from PyPI provenance. See [SECURITY.md](SECURITY.md#5-supply-chain) for separate verification examples for wheel, sdist and GitHub SBOM. If the version tag already exists, the run skips and does nothing.
3. Permissions are split by job: the reusable build job has `contents: read` only; signing permissions (`id-token: write` and `attestations: write`) exist only in its separate `attest` job; the GitHub `release` job has `attestations: read` for verification, not signing. The `pypi` job runs in the `pypi` environment, uses Trusted Publishing via OIDC, and has `id-token: write` only. Create the `pypi` environment in GitHub Settings → Environments and limit its deployment branch rule to `main`.

### Draft-only failure

Use this recovery only if `gh release create --draft` succeeded but `gh release edit --draft=false` did not run or failed. The release is still a draft, and its tag has not been consumed by a public release. Remove the draft release and remote tag, then re-run the workflow:

```bash
gh release delete v<version>
git push origin :refs/tags/v<version>
```

### PyPI publish recovery

This scenario applies only after `gh release edit --draft=false` publishes the GitHub release. The release and tag are public and must remain. For retryable artifact failures, use GitHub Actions “Re-run failed jobs” to rerun only the failed `pypi` job. It reuses the original artifact, which has the default 90-day retention. Do not rerun the full workflow or start a new `workflow_dispatch`: either will skip because the tag already exists. Workflow-file failures are not fixed by rerunning; fix forward with a new version. The v0.9.9 release stays GitHub-only, with no PyPI publish.

Do not delete the published GitHub release or its tag to fix a PyPI failure. The release is already public, and its tag must remain; deleting it does not un-publish the PyPI package and destroys the source reference. If the artifact expired or its files mismatch, do not delete or re-upload artifacts and do not publish manually. Stop, reconcile the published hashes on PyPI, and use a fresh version if needed.

The E2E workflow (`.github/workflows/e2e.yml`) runs two parallel jobs (`smoke`, `agent`) followed by a `summary` job on push to `main`, weekly (`0 3 * * 1`) and manually; it never runs on `pull_request`. `smoke` checks out the repository, installs Xvfb and x11-utils, installs Brave (SHA-pinned keyring) and uv, runs `uv sync --locked`, then runs `uv run python scripts/smoke.py --offline`; it uses no secrets or OpenCode. `agent` uses the same setup plus a SHA-pinned OpenCode install, then runs `scripts/agent_check.py` with `continue-on-error: true` and `OPENROUTER_API_KEY` scoped only to that step. The step records its exit code as job output `exit_code` and always exits 0, so setup failures fail the job while the check's own nonzero result is summarized rather than failing the job. `summary` needs both jobs, runs with job-level `if: always()`, has no checkout or secrets, reads both job results and the agent exit-code output through step env, and fails closed. The detection probe runs separately in CI (`ci.yml`) on pull requests, pushes to `main` and release checks, not in the E2E workflow.

Outcomes:

- Smoke result other than `success` → `FAIL — network-free smoke (<result>)`.
- Agent job result `cancelled` → `FAIL — agent check cancelled`; `skipped` → `FAIL — agent check skipped`; `failure` → `FAIL — agent check failed (setup or job failure)`; an unknown non-success result → `FAIL — agent check job result: <result>`. All fail.
- Agent job succeeds but exit code is missing → `FAIL — agent check produced no output (exit code missing)`.
- Agent exit `0` → `PASS — agent check` (the only green outcome).
- Agent exit `78` → `FAIL — agent check: no model available (OpenRouter free models unavailable)`.
- Any other agent exit → `FAIL — agent check (exit <code>)`.

The result is written to the job step summary. Smoke and agent jobs run in parallel, so an agent failure while smoke also failed points to shared infrastructure. The weekly scheduled run can turn red when the free router is unavailable or a randomly routed model returns a wrong token, so the E2E badge reflects inference success by design.
