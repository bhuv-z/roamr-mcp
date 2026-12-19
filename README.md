# Roamr MCP
*Watch your agent roam, or let it roam in the dark.*
<img src="https://raw.githubusercontent.com/bhuv-z/roamr-mcp/main/assets/logo.png" alt="Roamr logo" width="140" align="right">

Roamr gives AI agents a dedicated Brave browser. Visible mode opens a window you can watch. Headless mode runs the same browser with no window on your screen.

[![CI](https://github.com/bhuv-z/roamr-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/bhuv-z/roamr-mcp/actions/workflows/ci.yml)
[![E2E](https://github.com/bhuv-z/roamr-mcp/actions/workflows/e2e.yml/badge.svg)](https://github.com/bhuv-z/roamr-mcp/actions/workflows/e2e.yml)
[![Release](https://img.shields.io/github/v/release/bhuv-z/roamr-mcp)](https://github.com/bhuv-z/roamr-mcp/releases)
[![PyPI version](https://img.shields.io/pypi/v/roamr-mcp)](https://pypi.org/project/roamr-mcp/)
[![SLSA Build Level 3](https://slsa.dev/images/gh-badge-level3.svg)](https://github.com/bhuv-z/roamr-mcp/blob/main/SECURITY.md#5-supply-chain)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fbhuv-z%2Froamr-mcp%2Fmain%2Fpyproject.toml)](https://github.com/bhuv-z/roamr-mcp/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/github/license/bhuv-z/roamr-mcp)](https://github.com/bhuv-z/roamr-mcp/blob/main/LICENSE)
![platform: Linux | WSL2](https://img.shields.io/badge/platform-Linux%20%7C%20WSL2-blue)
![MCP: stdio](https://img.shields.io/badge/MCP-stdio-blue)

## Install

```bash
uv tool install roamr-mcp
```

Pinned version (verified release):

```bash
uv tool install roamr-mcp==0.9.13
```

Run without installing:

```bash
uvx roamr-mcp
```

The first run downloads the package and a fresh Python if needed. Without a pin, newer releases can change the version used; pin for repeatable use:

```bash
uvx roamr-mcp==0.9.13
```

Git install alternative:

```bash
uv tool install git+https://github.com/bhuv-z/roamr-mcp@<tag>
```

Replace `<tag>` with a release tag from the [Releases page](https://github.com/bhuv-z/roamr-mcp/releases).

Needs `brave-browser` on your `PATH`, Xvfb only for headless mode, and [uv](https://docs.astral.sh/uv/), which installs Python 3.13 or newer. The command lands in `~/.local/bin`.

## Configure

Register Roamr with OpenCode:

```bash
uvx roamr-mcp install --client opencode
```

For other clients, use `--client` with their name; use `roamr-mcp install --print C` to print a configuration snippet instead. Headless mode needs Xvfb.

### Manual (reference)

For OpenCode (`.opencode/opencode.jsonc`); replace `<user>`. Pick one launch option — not both.

Option A — installed binary (after `uv tool install roamr-mcp`, the command is in `~/.local/bin`):

```json
{
  "mcp": {
    "servers": {
      "roamr-visible": { "type": "local", "command": ["/home/<user>/.local/bin/roamr-mcp"] },
      "roamr-headless": { "type": "local", "command": ["/home/<user>/.local/bin/roamr-mcp", "--headless"] }
    }
  }
}
```

Option B — run with uvx, no install (needs `uvx` on `PATH`; the first run downloads the package). Pin a verified release (`0.9.13`):

```json
{
  "mcp": {
    "servers": {
      "roamr-visible": { "type": "local", "command": ["/home/<user>/.local/bin/uvx", "roamr-mcp==0.9.13"] },
      "roamr-headless": { "type": "local", "command": ["/home/<user>/.local/bin/uvx", "roamr-mcp==0.9.13", "--headless"] }
    }
  }
}
```

Windows MCP clients with WSL2 run the server inside WSL2 through `wsl.exe`; see [docs/configuration.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/configuration.md) for the example and full configuration, including per-agent permissions, and [docs/tools.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/tools.md) for the tools.

## Use it

1. Search with `brave_search`, for example with query text "…".
2. Read the results, then open one.
3. Open a local page with a `file://` URL under an allowed root.

Use `brave_search` to search: it opens the engine's results page in a new tab, defaults to DuckDuckGo, and falls back across engines; asking for Brave returns a notice (no results) because Brave hides result addresses. `brave_read` adds an `article` mode to extract a page's main article. Use the browser for pages that need JavaScript, clicks, pagination or forms; `webfetch` or `curl` is fine for static pages and APIs. The full tool reference is in [docs/tools.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/tools.md); settings, commands and environment variables are in [docs/configuration.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/configuration.md).

## Key properties

- Drives a dedicated Brave that the server launches itself; it never attaches to your everyday browser profile.
- Each agent session gets its own isolated, ephemeral browser context, and nothing session-related is written to disk.
- Visible mode by default; headless mode runs a normal Brave on a private Xvfb display.
- Safety defaults: a domain blocklist, uploads read only from one folder, screenshot saves confined to allowed folders, and debug tools off. See [SECURITY.md](https://github.com/bhuv-z/roamr-mcp/blob/main/SECURITY.md).
- Visible mode supports a human hand-off for login, CAPTCHA or 2FA without exposing hand-off page contents to the agent. See [tools reference](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/tools.md).

## Requirements

| Package | Install | Needed for |
|---|---|---|
| **Brave** | install from https://brave.com/linux/ so `brave-browser` is on `PATH` | everything |
| **Xvfb** | `sudo apt install xvfb` | headless mode (`--headless` / `BRAVE_MCP_HEADLESS=1`); also the developer smoke tests ([CONTRIBUTING.md](https://github.com/bhuv-z/roamr-mcp/blob/main/CONTRIBUTING.md)) |
| **x11-utils** | `sudo apt install x11-utils` | contributor visible hand-off smoke only (provides `xwininfo`); not needed to run the server |
| **uv** | https://docs.astral.sh/uv/ | everything (installs Python 3.13+ and dependencies) |
| **Linux or WSL2** | a POSIX system | running the server; on WSL2 visible mode shows the window via WSLg; Windows is not supported directly |

For `roamr-mcp install --client claude-code`, `codex` or `gemini`, install the matching CLI (optional; file-merge clients need no CLI): Claude Code: `npm install -g @anthropic-ai/claude-code`; Codex CLI: `npm install -g @openai/codex`; Gemini CLI: `npm install -g @google/gemini-cli`.

The Python dependencies (`mcp`, `playwright`, `trafilatura`, `pypdf`) are installed by uv from the lockfile, and `playwright install` is not needed because no bundled browser is used. Headless mode runs a normal Brave on a private Xvfb display, because Brave's built-in headless mode is detected by search engines and answered with captchas. On WSL2, keep the upload and screenshot folders on the Linux filesystem: a `/mnt/c` mount does not enforce the `0600` and `0700` permissions.

## Known limits

- Only one browser call runs at a time per mode; visible and headless modes run independently.
- Each session holds at most 10 tabs; opening another closes the least-recently-used tab. Context closes after 15 minutes without use.
- `roamr-mcp --stop` stops the daemon for the current mode; add `--headless` to stop the headless daemon.
- Local pages are reached with `brave_open` (new tab) or `brave_navigate` (current tab) and a `file://` URL. `brave_history` back/forward from an http(s) page into a local page, page-initiated navigations that open a new tab (`target=_blank`, `window.open`), and navigations from non-local origins return a blank 404 instead of the page.
- A local dev server must be allowlisted by the user, e.g. `roamr-mcp allow localhost:5173`; loopback works over http, other LAN addresses need https. See [SECURITY.md](https://github.com/bhuv-z/roamr-mcp/blob/main/SECURITY.md#containment).
- Brave must be able to start its sandbox (the setuid helper installed with the `brave-browser` package, or unprivileged user namespaces); Roamr refuses to run without it and never starts Brave with `--no-sandbox`.
- Headless and visible modes keep separate search-engine cool-down state.
- Brave only, on Linux or WSL2; see [Requirements](https://github.com/bhuv-z/roamr-mcp/blob/main/README.md#requirements).
- Detection is flag-only, English-only and best effort.
- `brave_search` asked to use Brave returns a notice because Brave hides result addresses; use `brave_open` instead.
- CI runs lint, type, unit and security checks on every push and pull request. Detection probe runs on pull requests, pushes to `main` and release checks; E2E runs on pushes to `main`, weekly, on demand and locally (network-free smoke plus a real-model agent check; see [CONTRIBUTING.md](https://github.com/bhuv-z/roamr-mcp/blob/main/CONTRIBUTING.md)).

## Links

- [docs/tools.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/tools.md) — tools and screenshots
- [docs/configuration.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/configuration.md) — settings, commands, environment variables
- [docs/security-testing.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/security-testing.md) — what is tested and the results
- [docs/comparison-with-brave-session-mcp.md](https://github.com/bhuv-z/roamr-mcp/blob/main/docs/comparison-with-brave-session-mcp.md) — comparison with the original
- [CONTRIBUTING.md](https://github.com/bhuv-z/roamr-mcp/blob/main/CONTRIBUTING.md) — development, tests, releases
- [SECURITY.md](https://github.com/bhuv-z/roamr-mcp/blob/main/SECURITY.md) — security model

## License and credits

MIT License (see [LICENSE](https://github.com/bhuv-z/roamr-mcp/blob/main/LICENSE)). Originally derived from brave-session-mcp by Steven Noack (MIT); the original notice is kept in [LICENSE](https://github.com/bhuv-z/roamr-mcp/blob/main/LICENSE).
