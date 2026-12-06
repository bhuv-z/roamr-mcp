# py-brave-mcp

A local MCP server that gives AI agents token-efficient access to a dedicated Brave browser on Linux or WSL2.

## Status

The project is **working**. The server, its 16 tools, the admin CLI and the shared daemon are implemented and tested: 158 unit tests, plus a local end-to-end smoke test (`scripts/smoke.py`) that drives a real Brave. CI checks the code only and does not run a browser, so browser behaviour is verified locally with `scripts/smoke.py`.

## What it is

`py-brave-mcp` is a Python port of [brave-session-mcp](https://github.com/MacStenk/brave-mcp) by Steven Noack (MIT). It is a local MCP server that uses the stdio transport, so an MCP client (for example Kiro, Claude Code or another agent) starts it as a subprocess.

Its main use is open-web search. It drives a **dedicated** Brave browser that the server manages itself. It does **not** attach to your everyday browser profile.

## Design

- **Browser:** the server starts `brave-browser` itself, using its own persistent profile under the data directory (`~/.local/share/py-brave-mcp/<mode>/profile` by default).
- **Modes:** visible by default. Set `BRAVE_MCP_HEADLESS=1` for headless mode, which runs a headed Brave on a private Xvfb display, as described under [Requirements](#requirements).
- **Daemon:** each mode has one shared background daemon. It exits 30 seconds after the last session disconnects.
- **Tools** (same names as the original):
  - Core: `brave_status`, `brave_tabs`, `brave_read`, `brave_click`, `brave_fill`, `brave_upload`, `brave_screenshot`, `brave_navigate`, `brave_open`, `brave_close`, `brave_hover`, `brave_drag`, `brave_key`
  - Debug (off by default): `brave_console`, `brave_network`, `brave_eval`
- **Safety limits:**
  - Uploads are allowed only from one folder (`BRAVE_MCP_UPLOAD_DIR`).
  - Agents can close only the tabs they opened.
  - A blocklist restricts sites.
  - Agents see only http(s) pages.
  - Debug tools are switched on only by the user, never by an agent.
  - Page content is treated as untrusted data, not as instructions.

## Settings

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

Rules:

- Settings are re-read on every action, so a change takes effect without restarting.
- An invalid file (bad JSON, an unknown key, a wrong type, or an entry that is not a domain) is rejected with an error. It never falls back to allowing everything, so every tool will fail until it is fixed.
- Agents see only http(s) pages. Other URLs (such as `about:`, `blob:`, `data:` and `brave://`) stay hidden, because the blocklist cannot cover them.

## Commands and environment variables

Terminal commands:

| Command | What it does |
|---|---|
| `py-brave-mcp` | Runs the MCP server over stdio. MCP clients start this as a subprocess. |
| `py-brave-mcp --stop` | Stops the shared daemon for the current mode (set `BRAVE_MCP_HEADLESS=1` to stop the headless one). |
| `py-brave-mcp block` | Lists the blocked domains. |
| `py-brave-mcp block add <domain>` | Adds a domain to the blocklist. |
| `py-brave-mcp block remove <domain>` | Removes a domain from the blocklist. |
| `py-brave-mcp debug` | Shows whether the debug tools are on or off. |
| `py-brave-mcp debug on` / `py-brave-mcp debug off` | Switches the debug tools (`brave_console`, `brave_network`, `brave_eval`) on or off. |
| `py-brave-mcp wipe-profile` | Deletes the dedicated profile for the current mode, including any logins in it. |

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `BRAVE_MCP_HEADLESS` | unset (visible mode) | Set to `1` for headless mode (Xvfb). |
| `BRAVE_MCP_SETTINGS` | `~/.config/py-brave-mcp/settings.json` | Path to the settings JSON file. |
| `BRAVE_MCP_UPLOAD_DIR` | `~/.local/share/py-brave-mcp/uploads` | Folder that uploads are read from. You must create it; uploads fail until it exists. |
| `BRAVE_MCP_DATA_DIR` | `~/.local/share/py-brave-mcp` | Data directory. The dedicated profile lives at `<dir>/<mode>/profile`. |
| `BRAVE_MCP_RUNTIME_DIR` | `/tmp/py-brave-mcp-<uid>` | Runtime directory holding the daemon socket. |
| `BRAVE_BIN` | `brave-browser` found on `PATH` | Path to the Brave executable. |

## Requirements

### System packages (install once)

- **Brave browser for Linux**, with the command `brave-browser` on your `PATH`. Needed for everything. Follow Brave's official instructions at https://brave.com/linux/
- **Xvfb** (virtual X display). Needed only for headless mode (`BRAVE_MCP_HEADLESS=1`). Install with `sudo apt install xvfb`. In headless mode the server runs a normal, visible Brave on an invisible virtual display, because Brave's built-in headless mode is detected by search engines and answered with captchas. The headless display is protected by a private Xauthority file (mode 0600) holding a random `MIT-MAGIC-COOKIE-1` cookie, so only the owner can connect to it.
- **[uv](https://docs.astral.sh/uv/)**. It installs the right Python (3.13 or newer) automatically.
- **A POSIX system**: Linux or WSL2. On WSL2, visible mode shows the Brave window through WSLg. Windows is not supported directly.

### Python dependencies

uv installs these automatically from the lockfile: `uv sync` for development, or `uv tool install ...` for use (see [Installation](#installation) and [Development](#development)).

- `mcp`: the official MCP Python SDK.
- `playwright`: used only to drive the installed Brave. `playwright install` is **not** needed, because no bundled browser is used.

## Installation

Install a release tag. The repository is private, so the install needs GitHub access to it. Replace `<owner>` and `<tag>` with the repository owner and the tag you want:

```bash
uv tool install git+https://github.com/<owner>/py-brave-mcp@<tag>
```

By default the `py-brave-mcp` command is installed to `~/.local/bin`.

### Kiro on Windows with WSL2

For Kiro on Windows connected to WSL2, the MCP server must run inside the WSL2 Ubuntu environment. Configure Kiro to start it through `wsl.exe`. Replace `<distro>` and `<user>` with your own values. The JSON below is an example; adapt it to your client's MCP config format:

```json
{
  "mcpServers": {
    "py-brave-mcp": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/usr/bin/env", "BRAVE_MCP_HEADLESS=0", "/home/<user>/.local/bin/py-brave-mcp"]
    }
  }
}
```

The first launch is slow, because WSL2 starts up and Brave launches for the first time. See [this guide](https://serverlessdna.com/strands/ai-assisted-development/configure-kiro-with-wsl) for the WSL2 setup.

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
- `bandit` (security lint of `src/`)
- `mypy` (strict mode)
- `pytest`

### Smoke test

`scripts/smoke.py` drives a real Brave in headless mode (on Xvfb). It verifies the 16 tools, the daemon lifecycle, upload restrictions, debug gating and cleanup. Run it from the repository root:

```bash
uv run python scripts/smoke.py
```

It needs Brave for Linux on your `PATH` (or `BRAVE_BIN`), Xvfb, and network access to `search.brave.com`. CI does not run it.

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
