# py-brave-mcp

A local MCP server that gives AI agents token-efficient access to a dedicated Brave browser on Linux or WSL2.

## Status

**Early development.** Only the project scaffold exists. Nothing is functional yet: running `py-brave-mcp` prints `py-brave-mcp: not implemented yet.` and exits. The features described under [Planned design](#planned-design) are not implemented. The settings module (blocklist and debug switch) is implemented and tested, but no command uses it yet.

## What it is

`py-brave-mcp` is a Python port of [brave-session-mcp](https://github.com/MacStenk/brave-mcp) by Steven Noack (MIT). It is a local MCP server that uses the stdio transport, so an MCP client (for example Kiro, Claude Code or another agent) starts it as a subprocess.

Its main use is open-web search. It drives a **dedicated** Brave browser that the server manages itself. It does **not** attach to your everyday browser profile.

## Planned design

> Everything in this section is **planned and not implemented yet**.

- **Browser:** the server starts `brave-browser` itself, using its own persistent profile under `~/.local/share/py-brave-mcp/<mode>/`.
- **Modes:** visible by default. Set `BRAVE_MCP_HEADLESS=1` for headless mode, which uses Xvfb as described under [Requirements](#requirements).
- **Daemon:** each mode has one shared background daemon. It exits shortly after the last agent session disconnects.
- **Tools** (same names as the original):
  - Core: `brave_status`, `brave_tabs`, `brave_read`, `brave_click`, `brave_fill`, `brave_upload`, `brave_screenshot`, `brave_navigate`, `brave_open`, `brave_close`, `brave_hover`, `brave_drag`, `brave_key`
  - Debug (off by default): `brave_console`, `brave_network`, `brave_eval`
- **Safety limits:**
  - Uploads are allowed only from one folder.
  - Agents can close only the tabs they opened.
  - A blocklist restricts sites.
  - Page content is treated as untrusted data, not as instructions.

## Settings

> The settings file is implemented. The terminal commands to change it are planned and not available yet.

The settings file is JSON. It is read from `~/.config/py-brave-mcp/settings.json`, or from the path in the environment variable `BRAVE_MCP_SETTINGS` if that is set.

It has exactly two keys:

- `blocked`: a list of domains. A domain also blocks its subdomains, so `google.com` blocks `mail.google.com`. Entries are normalised, so `https://www.Bank.de/login` is stored as `bank.de`.
- `debug`: `true` or `false`. The default is `false`.

Example:

```json
{
  "blocked": ["bank.de", "example.com"],
  "debug": false
}
```

Rules (the settings module implements these; the tools that apply them are planned):

- Settings will be re-read on every action, so a change takes effect without restarting.
- An invalid file (bad JSON, an unknown key, a wrong type, or an entry that is not a domain) is rejected with an error. It never falls back to allowing everything, so every tool will fail until it is fixed.
- Agents will only ever see http(s) pages. Other URLs (such as `about:`, `blob:`, `data:` and `brave://`) stay hidden, because the blocklist cannot cover them.

## Requirements

### System packages (install once)

- **Brave browser for Linux**, with the command `brave-browser` on your `PATH`. Needed for everything. Follow Brave's official instructions at https://brave.com/linux/
- **Xvfb** (virtual X display). Needed only for headless mode (`BRAVE_MCP_HEADLESS=1`). Install with `sudo apt install xvfb`. In headless mode the server runs a normal, visible Brave on an invisible virtual display, because Brave's built-in headless mode is detected by search engines and answered with captchas.
- **[uv](https://docs.astral.sh/uv/)**. It installs the right Python (3.13 or newer) automatically.
- **A POSIX system**: Linux or WSL2. On WSL2, visible mode shows the Brave window through WSLg. Windows is not supported directly.

### Python dependencies

uv installs these automatically from the lockfile: `uv sync` for development, or `uv tool install ...` for use (see [Installation](#installation) and [Development](#development)).

- `mcp`: the official MCP Python SDK.
- `playwright`: used only to drive the installed Brave. `playwright install` is **not** needed, because no bundled browser is used.

## Installation

> Planned. The package is not usable yet, and the repository is private.

```bash
uv tool install git+https://github.com/bhuv-z/py-brave-mcp@<tag>
```

For Kiro on Windows connected to WSL2, the MCP server must run inside the WSL2 Ubuntu environment. See [this guide](https://serverlessdna.com/strands/ai-assisted-development/configure-kiro-with-wsl).

## Development

Clone the repository, then run:

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Install the pre-commit hooks once:

```bash
uv tool install pre-commit && pre-commit install
```

The pre-commit hooks are the local enforcement for code quality and security. The repository has no branch protection (GitHub Free, private repo), so nothing stops a commit that skips the checks. The hooks run:

- Basic file checks (YAML/TOML validity, trailing whitespace, end-of-file newline, large files, private-key detection)
- `ruff` (lint and format)
- `gitleaks` (secret scanning)
- `semgrep` (Python and secrets rulesets)
- `mypy` (strict mode)
- `pytest`

## CI and releases

Every push and pull request runs these checks:

- `ruff` (lint and format check), `mypy` and `pytest`, on Python 3.13 and 3.14
- `semgrep`, `bandit`, `pip-audit`, a license allowlist and `gitleaks`, on Python 3.13

Pushing a tag `vX.Y.Z` runs the same checks. If the tag does not match the version in `pyproject.toml`, the release stops. Otherwise the workflow builds the wheel and sdist and publishes a GitHub Release with an SBOM (`sbom.cdx.json`) and `SHA256SUMS`.

Dependabot proposes weekly updates for uv dependencies and GitHub Actions. Minor and patch updates are grouped.

## License and credits

Licensed under the [MIT License](LICENSE).

See [SECURITY.md](SECURITY.md) for the security model and [CONTRIBUTING.md](CONTRIBUTING.md) for development rules.

This project is a port of brave-session-mcp, originally written by Steven Noack and also released under the MIT License. The original copyright notice is kept in [LICENSE](LICENSE).
