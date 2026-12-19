# Configuration reference

Reference material for `roamr-mcp`: the daemon and session model, settings, local web pages, commands, environment variables, Windows MCP clients with WSL2 setup and per-agent permissions. See [../README.md](../README.md) for the overview and install steps.

## Daemon and session model

- **Dedicated browser.** The server starts `brave-browser` itself. It does not attach to your everyday browser profile.
- **Isolated contexts.** Each agent session gets its own isolated browser context, so several agents can share one server without seeing each other's tabs.
- **Sessions are ephemeral.** Nothing session-related is written to disk, and there is no persistent profile. A session is keyed by the OpenCode session id when the client provides one; otherwise a random per-process id is used. Contexts close when the daemon shuts down, after 15 minutes without use, or when a session is evicted (at most 8 contexts at a time). An evicted session's next call fails with "Session expired; its tabs were closed. Open a page again." Each session holds at most 10 tabs.
- **Modes.** Visible by default. Set `BRAVE_MCP_HEADLESS=1`, or start the server with `--headless`, for headless mode. Headless mode runs a headed Brave on a private Xvfb display (see [Requirements](../README.md#requirements)).
- **One shared daemon per mode.** Each mode has one shared background daemon. It exits 30 seconds after the last session disconnects.
- **One call at a time.** The daemon handles all browser calls through one queue, so only one browser call runs at a time, across all sessions.
- **Human hand-off.** `brave_handoff` works only in visible mode. The user completes the step with `roamr-mcp done`; see [tool reference](tools.md#brave_handoff-visible-mode-only) for isolation, session limits and outcomes.
- **API version.** The daemon and client speak API version 3. If the running daemon is outdated, the client reports `Shared Brave connection is outdated (API <n>, client expects <n>). Restart with: roamr-mcp --stop`.

## Settings

The settings file is JSON. It is read from `~/.config/roamr-mcp/settings.json`, or from the path in the environment variable `BRAVE_MCP_SETTINGS` if that is set.

On first start, `roamr-mcp` moves any legacy `~/.config/py-brave-mcp/` and `~/.local/share/py-brave-mcp/` folders to the `roamr-mcp` names (a rename, never a copy or merge); if the new folder already exists or the old one cannot be moved, it is left in place and a warning is printed.

It has six keys:

- `blocked`: a list of domains. A domain also blocks its subdomains, so `google.com` blocks `mail.google.com`. Entries are normalised, so `https://www.Bank.de/login` is stored as `bank.de`.
- `debug`: `true` or `false`. The default is `false`.
- `allow`: a list of exact `ip:port` destinations that the browser's network guard may reach even though they are private or reserved, such as a local dev server. IPv6 entries use `[addr]:port`. Hostnames, ranges, schemes and zone ids are rejected, and the port must be 1–65535. The default is empty. See [Containment](../SECURITY.md#containment).
- `protection`: `"strict"` or `"standard"`. The default is `"strict"`, which refuses `brave_upload`, the debug tools and sensitive-field typing even with debug on, and refuses public destinations on ports other than 80 and 443. Set it with `roamr-mcp protection strict` or `roamr-mcp protection standard`. See [SECURITY.md](../SECURITY.md).
- `audit`: `true` or `false`. The default is `false`. When on, one JSON line per tool call is appended to the audit log: origin only, never page content. Set it with `roamr-mcp audit on` or `roamr-mcp audit off`; the path is in [Commands and environment variables](#commands-and-environment-variables).
- `datamark`: `true` or `false`. The default is `false`. When on, `brave_read` text replaces each run of spaces and tabs with `ˆ` and adds a top-level `datamark` field. Set it with `roamr-mcp datamark on` or `roamr-mcp datamark off`.

Example:

```json
{
  "blocked": ["bank.de", "example.com"],
  "debug": false,
  "allow": ["127.0.0.1:3000"],
  "protection": "strict",
  "audit": false,
  "datamark": false
}
```

Rules:

- Settings are re-read on every action, so a change takes effect without restarting.
- An invalid file (bad JSON, an unknown key, a wrong type, an entry that is not a domain, or an `allow` entry that is not an exact `ip:port`) is rejected with an error. It never falls back to allowing everything, so every tool will fail until it is fixed.
- Agents see only http(s) pages. Other URLs (such as `about:`, `blob:`, `data:` and `brave://`) stay hidden, because the blocklist cannot cover them.
- Agents have no tool for the settings. Change them with the commands below, or by editing the file.

## Local web pages

`brave_open` and `brave_navigate` accept a `file://` absolute path as well as an HTTP(S) URL. The server serves the file from an isolated virtual origin, `https://local.roamr-mcp.invalid/…`, through Playwright request interception. There is no file server and no port opened for these pages (the browser's egress proxy is a separate, authenticated loopback listener; see [Containment](../SECURITY.md#containment)).

Allowed roots, in order:

1. The system temp directory (`tempfile.gettempdir()`, normally `/tmp`).
2. The project folder: the working directory of the stdio server process, unless it is `/` or your home folder (then there is no project root).
3. Extra roots from `BRAVE_MCP_VIEW_DIRS` (see [Commands and environment variables](#commands-and-environment-variables)).

`brave_status` reports the resolved roots in its `viewRoots` field.

Serving rules:

- Only web-page files are served: `.html`, `.htm`, `.css`, `.js`, `.svg`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.ico`, `.woff`, `.woff2` and `.pdf`. `Content-Type` is set from the extension.
- No path segment may start with `.`.
- Symlinks are never followed.
- Files from the system temp directory must be owned by the current user.
- A file is capped at 20 MB.
- Scripts on a local page run on the virtual origin and can fetch any allowed web-page file in the session's roots (including third-party scripts the page loads). Don't load untrusted scripts in pages you view; keep sensitive `.html`/`.js` files out of the roots (e.g. start the server from a different folder).

Links and reloads between local pages in the same tab are allowed, so a multi-page local site works. The virtual origin is served only to the page that owns it. Requests from another site (for example an internet page that embeds the virtual origin in an `<img>`, an iframe or a fetch) are refused. Every refusal is the same generic 404, and the response contains no path.

For the WSL2 `/mnt/c` caveats (ownership, permissions and reparse points on a Windows mount), see [SECURITY.md](../SECURITY.md).

## Manual setup

Install with uv:

```bash
uv tool install roamr-mcp
```

Pinned verified release:

```bash
uv tool install roamr-mcp==0.9.13
```

Git install:

```bash
uv tool install git+https://github.com/bhuv-z/roamr-mcp@<tag>
```

Replace `<tag>` with a release tag from the [Releases page](https://github.com/bhuv-z/roamr-mcp/releases).

For OpenCode (`~/.config/opencode/opencode.jsonc`); replace `<user>`. Pick one launch option — not both.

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

Windows MCP clients with WSL2 run the server inside WSL2 through `wsl.exe`; see [Windows MCP clients with WSL2](#windows-mcp-clients-with-wsl2).

## Commands and environment variables

### Install and register with MCP clients

`roamr-mcp install [--client C ...] [--mode both|headless|visible] [--runner installed|uvx] [--dry-run] [--yes] [--remove] [--upgrade]` registers `roamr-visible` and `roamr-headless`; headless runs `--headless` and needs Xvfb. `--mode` defaults to `both`. Repeat `--client` to select clients: `claude-code`, `codex`, `gemini`, `cursor`, `vscode`, `opencode`, or `claude-desktop`. Repeated values are deduplicated. `roamr-mcp install --print C` prints a snippet for client `C`.

`--client` is required; there is no interactive client picker, and omitting it exits with a usage error. Pending writes require confirmation; use `--yes` to skip the prompt. Without `--yes`, a non-TTY stdin causes the command to fail before any write.

The installer queries and updates Claude Code, Codex and Gemini through their CLIs. It merges strict-JSON config files for Cursor, VS Code, OpenCode and Claude Desktop. If a file contains non-strict JSON (comments, trailing commas, duplicate keys or unusual values), a symlink, or ambiguous content, install prints a snippet and writes nothing to that file; `--remove` writes nothing, reports the issue, and prints no snippet.

The installer does not create client config directories; when a config directory is absent, it prints a snippet instead of writing. `--print C` accepts no other options (`--client`, `--mode`, `--runner`, `--dry-run`, `--remove`, `--yes` or `--upgrade`), never runs a subprocess and never writes. Exit codes are 0 for success, 1 for an error (including a failed requested write), and 2 for a usage error.

The default `--runner installed` runs `uv tool install roamr-mcp==<own version>`, skips installation when that version matches, and stops on a different version unless `--upgrade` is set. `--runner uvx` registers a pinned `uvx roamr-mcp==<own version>` entry. On WSL2, Windows-side clients and configs under `/mnt/` are print-only; see [Windows MCP clients with WSL2](#windows-mcp-clients-with-wsl2).

Terminal commands:

| Command | What it does |
|---|---|
| `roamr-mcp install [--client C ...] [--mode both\|headless\|visible] [--runner installed\|uvx] [--dry-run] [--yes] [--remove] [--upgrade]` | Registers the server with MCP clients. |
| `roamr-mcp install --print C` | Prints a configuration snippet for client `C`. |
| `roamr-mcp` | Runs the MCP server over stdio. MCP clients start this as a subprocess. |
| `roamr-mcp --headless` | Runs the server in headless mode (Xvfb). The flag overrides `BRAVE_MCP_HEADLESS`. |
| `roamr-mcp --bridge` | Runs the shared daemon for the current mode. |
| `roamr-mcp --stop` | Stops the shared daemon for the current mode (add `--headless`, or set `BRAVE_MCP_HEADLESS=1`, to stop the headless one). |
| `roamr-mcp block` | Lists the blocked domains. |
| `roamr-mcp block add <domain>` | Adds a domain to the blocklist. |
| `roamr-mcp block remove <domain>` | Removes a domain from the blocklist. |
| `roamr-mcp allow` / `roamr-mcp allow --list` | Lists the allowlisted `ip:port` destinations. |
| `roamr-mcp allow <host:port>` | Adds an exact private destination (IPv6 as `[addr]:port`). `localhost` adds both `127.0.0.1` and `[::1]`; a hostname is resolved once, now. |
| `roamr-mcp disallow <host:port>` | Removes that destination from the allowlist. |
| `roamr-mcp debug` | Shows whether the debug tools are on or off. |
| `roamr-mcp debug on` / `roamr-mcp debug off` | Switches the debug tools (`brave_console`, `brave_network`, `brave_eval`) on or off. |
| `roamr-mcp protection` | Prints the current protection mode. |
| `roamr-mcp protection strict` / `roamr-mcp protection standard` | Sets strict protection (the default) or standard protection. |
| `roamr-mcp audit` / `roamr-mcp audit on` / `roamr-mcp audit off` | Prints the audit log state, or switches the audit log on or off. |
| `roamr-mcp datamark` / `roamr-mcp datamark on` / `roamr-mcp datamark off` | Prints the datamark state, or switches datamark on or off. |

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `BRAVE_MCP_HEADLESS` | unset (visible mode) | Set to `1` for headless mode (Xvfb). Set to `0` or leave unset for visible mode. The `--headless` flag overrides it. |
| `BRAVE_MCP_SETTINGS` | `~/.config/roamr-mcp/settings.json` | Path to the settings JSON file. |
| `BRAVE_MCP_UPLOAD_DIR` | `~/.local/share/roamr-mcp/uploads` | Folder that uploads are read from. You must create it; uploads fail until it exists. |
| `BRAVE_MCP_RUNTIME_DIR` | `/tmp/roamr-mcp-<uid>` | Runtime directory holding the daemon socket. |
| `BRAVE_BIN` | `brave-browser` found on `PATH` | Path to the Brave executable. |
| `BRAVE_MCP_SCREENSHOT_DIRS` | unset | Colon-separated list of **absolute** folders that screenshots may be saved into. Empty and relative entries are ignored. If none remain, the default folder is used. |
| `BRAVE_MCP_VIEW_DIRS` | unset | Colon-separated list of **absolute** folders that local `file://` pages may be served from, in addition to the system temp directory and the project folder. Empty and relative entries are ignored. See [Local web pages](#local-web-pages). |
| `BRAVE_MCP_SCREENSHOT_LOG` | unset | Set to `1` to enable the opt-in audit trail of screenshots. |
| `BRAVE_MCP_AUDIT` | `$XDG_STATE_HOME/roamr-mcp/audit.log` (`~/.local/state/roamr-mcp/audit.log` when `XDG_STATE_HOME` is unset) | Path to the audit log file. Overrides the path used when the `audit` setting is on. |

`BRAVE_MCP_ZOOM` is **removed and ignored**. If it is set, the daemon prints `BRAVE_MCP_ZOOM is ignored (removed); the page now follows the window.` and warns once at launch, then continues normally.

## Windows MCP clients with WSL2

The MCP server runs inside WSL2. Configure your Windows MCP client to start it through `wsl.exe`. Replace `<distro>` and `<user>` with your values. Use the absolute executable path; no login shell or `PATH` lookup is needed. This example shows the separate `command` + `args` shape; OpenCode passes a single `command` array.

```json
{
  "mcpServers": {
    "roamr-visible": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/home/<user>/.local/bin/roamr-mcp"]
    },
    "roamr-headless": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/home/<user>/.local/bin/roamr-mcp", "--headless"]
    }
  }
}
```

Visible mode runs only when `BRAVE_MCP_HEADLESS` is unset or not `1`; leave it unset for the visible server. Use `--headless` for the headless server.

The first launch is slow, because WSL2 starts up and Brave launches for the first time.

For a pinned uvx launch, use a verified release (`0.9.13`):

```json
{
  "mcpServers": {
    "roamr-visible": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/home/<user>/.local/bin/uvx", "roamr-mcp==0.9.13"]
    },
    "roamr-headless": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/home/<user>/.local/bin/uvx", "roamr-mcp==0.9.13", "--headless"]
    }
  }
}
```

The first uvx launch may take longer while it downloads the package. The installed-binary configuration above remains an alternative.

## Per-agent permissions

If your client can allow or deny individual tools per agent, give less-trusted agents fewer tools. For example, deny `brave_eval`, `brave_console`, `brave_network` and `brave_save_screenshot` for an agent that should only search and read pages. The exact setting depends on your client, so adapt this to its format; it is an illustration, not a schema.
