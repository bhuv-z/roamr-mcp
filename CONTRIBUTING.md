# Contributing

This guide covers setup, checks, branches, tests, dependencies and releases for `py-brave-mcp`. The README is the reference for what the project does. See [SECURITY.md](SECURITY.md) for the security model.

## 1. Setup

1. Install the system packages listed under [Requirements](README.md#requirements) in the README. You need Brave for Linux, and Xvfb only for headless work.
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

The repository has no branch protection (GitHub Free, private repository). **The hooks are the enforcement.** Nothing stops a push that skipped them, so do not use `--no-verify`. If a hook fails, fix the cause.

**Mutation testing (optional).** Run it with `uv run --with mutmut mutmut run`. The configuration is in `pyproject.toml` under `[tool.mutmut]`: it mutates `src/py_brave_mcp/helpers.py`, `settings.py`, `search_engines.py` and `local_view.py`, selects tests from `tests/`, and copies `src/` along. Results go in `mutants/`, which is git-ignored. mutmut is not a project dependency; `--with` installs it only for that run.

## 3. Branches and merging

- Do the work on a feature branch. The current development branch is `feat/dev`.
- Merge into `main` through a pull request only.
- CI must be green before merging. CI runs on every push and pull request:
  - `ruff` (lint and format check), `mypy` and `pytest` on Python 3.13 and 3.14;
  - `semgrep` (Python and secrets rulesets), `bandit` (`src/`), `pip-audit`, a license allowlist and `gitleaks`, in a separate security job on Python 3.13.

## 4. Tests

- Unit tests (437 tests) use mocks. They **never start a real browser**.
- CI does **not** run a browser, so it cannot prove that the browser behaviour works.
- Real-browser checks are done locally, against an installed Brave. `scripts/smoke.py` drives a real Brave in headless mode (on Xvfb). It verifies all 19 tools, the daemon lifecycle, upload restrictions, debug gating and cleanup. Run it from the repository root:

  ```bash
  uv run python scripts/smoke.py
  ```

  It needs Brave for Linux on your `PATH` (or `BRAVE_BIN`), Xvfb and network access to `search.brave.com`. CI does not run it.

## 5. Dependency updates

- Dependabot opens weekly pull requests for uv dependencies and GitHub Actions. Minor and patch updates are grouped (see `.github/dependabot.yml`).
- **Before merging any update to `playwright` or `mcp`**, run `uv run python scripts/smoke.py`. Run it also before merging browser-related changes.
- Check that CI passes on the update before merging.

## 6. Adding dependencies or system packages

Before you add a Python package, an MCP server, a plugin, or any external binary:

1. **Check the source and maintenance.** Look at who maintains it, when it was last released, and whether issues are answered.
2. **Check the license.** The CI license allowlist (`.github/workflows/ci.yml`) accepts MIT, MIT-0, BSD-2-Clause, BSD-3-Clause, Apache-2.0, ISC, MPL-2.0, PSF-2.0 and Unlicense. **GPL, LGPL and AGPL are not allowed.** A license outside this list fails CI.
3. **Ask the repository owner first.** Do not add a dependency or server without approval.
4. **Document it.** Every new system package or external binary must be added to the README [Requirements](README.md#requirements) section, with its install command and the feature that needs it. Otherwise the change is not done.
5. **Update the lockfile** with `uv add` or `uv lock`, and commit `uv.lock` with the change. CI installs with `uv sync --locked`.

## 7. README

The README must always match the code. Update it in the same change whenever you change tools or their parameters, CLI commands, environment variables, install or setup steps, configuration examples, security behaviour, or known limits. Check that commands in the README run as written and that names and defaults match the source.

## 8. Releases

1. Bump `version` in `pyproject.toml`.
2. Merge the change into `main` through a pull request, with CI green.
3. Create and push a tag that matches the version, in the form `vX.Y.Z`:

   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

The release workflow (`.github/workflows/release.yml`) runs first. It runs all CI checks, then checks that the tag matches `pyproject.toml`. If the tag does not match, the release stops. Otherwise it builds the wheel and sdist, creates the SBOM (`sbom.cdx.json`) and `SHA256SUMS`, and publishes them to a GitHub Release with generated notes.
