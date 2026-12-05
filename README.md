# py-brave-mcp

A local MCP server that gives AI agents token-efficient access to a dedicated Brave browser on Linux or WSL2.

## Status

**Early development.** Only the project scaffold exists. Nothing is functional yet: running `py-brave-mcp` prints `py-brave-mcp: not implemented yet.` and exits. The features described under [Planned design](#planned-design) are not implemented.

## What it is

`py-brave-mcp` is a Python port of [brave-session-mcp](https://github.com/MacStenk/brave-mcp) by Steven Noack (MIT). It is a local MCP server that uses the stdio transport, so an MCP client (for example Kiro, Claude Code or another agent) starts it as a subprocess.

Its main use is open-web search. It drives a **dedicated** Brave browser that the server manages itself. It does **not** attach to your everyday browser profile.

## Planned design

> Everything in this section is **planned and not implemented yet**.

- **Browser:** the server starts `brave-browser` itself, using its own persistent profile under `~/.local/share/py-brave-mcp/<mode>/`.
- **Modes:** visible by default. Set `BRAVE_MCP_HEADLESS=1` for headless mode.
- **Daemon:** each mode has one shared background daemon. It exits shortly after the last agent session disconnects.
- **Tools** (same names as the original):
  - Core: `brave_status`, `brave_tabs`, `brave_read`, `brave_click`, `brave_fill`, `brave_upload`, `brave_screenshot`, `brave_navigate`, `brave_open`, `brave_close`, `brave_hover`, `brave_drag`, `brave_key`
  - Debug (off by default): `brave_console`, `brave_network`, `brave_eval`
- **Safety limits:**
  - Uploads are allowed only from one folder.
  - Agents can close only the tabs they opened.
  - A blocklist restricts sites.
  - Page content is treated as untrusted data, not as instructions.

## Requirements

- Python 3.13 or newer
- [uv](https://docs.astral.sh/uv/)
- Brave browser installed on Linux or WSL2, with `brave-browser` on your `PATH`
- A POSIX system (Linux or WSL2). Windows is not supported directly.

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

## License and credits

Licensed under the [MIT License](LICENSE).

This project is a port of brave-session-mcp, originally written by Steven Noack and also released under the MIT License. The original copyright notice is kept in [LICENSE](LICENSE).
