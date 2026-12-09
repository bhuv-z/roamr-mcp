# py-brave-mcp

A local MCP server that gives AI agents token-efficient access to a dedicated Brave browser on Linux or WSL2.

## Status

The project is **working**. The server, its 19 tools, the admin CLI and the shared daemon are implemented and tested: 437 unit tests, plus a local end-to-end smoke test (`scripts/smoke.py`) that drives a real Brave. CI checks the code only and does not run a browser, so browser behaviour is verified locally with `scripts/smoke.py`.

## What it is

`py-brave-mcp` is a Python port of [brave-session-mcp](https://github.com/MacStenk/brave-mcp) by Steven Noack (MIT). It is a local MCP server that uses the stdio transport, so an MCP client (for example Kiro, Claude Code or another agent) starts it as a subprocess.

Its main use is open-web search. It drives a **dedicated** Brave browser that the server manages itself. It does **not** attach to your everyday browser profile.

## Design

- **Browser:** the server starts `brave-browser` itself. Each agent session gets its own isolated browser context, so several agents can share one server without seeing each other's tabs.
- **Sessions are ephemeral.** Nothing session-related is written to disk, and there is no persistent profile. A session is keyed by the OpenCode session id when the client provides one; otherwise a random per-process id is used. Contexts close when the daemon shuts down, after 15 minutes without use, or when a session is evicted (at most 8 contexts at a time). An evicted session's next call fails with "Session expired; its tabs were closed. Open a page again." Each session holds at most 10 tabs.
- **Modes:** visible by default. Set `BRAVE_MCP_HEADLESS=1`, or start the server with `--headless`, for headless mode. Headless mode runs a headed Brave on a private Xvfb display, as described under [Requirements](#requirements).
- **Daemon:** each mode has one shared background daemon. It exits 30 seconds after the last session disconnects.
- **Tools** (19 in total, same names as the original where they existed). See [Tools](#tools).
- **Safety limits:**
  - Uploads are allowed only from one folder (`BRAVE_MCP_UPLOAD_DIR`).
  - Screenshots can be saved only into the screenshot folders (see [Screenshots and saving](#screenshots-and-saving)).
  - Agents can close only the tabs they opened.
  - A blocklist restricts sites.
  - Agents see only http(s) pages.
  - Debug tools are switched on only by the user, never by an agent.
  - Page content, including page titles and text, is treated as untrusted data, not as instructions.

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

## Tools

All 19 tools are named `brave_*`.

- **Status and tabs:** `brave_status` (reports a short hash of the session key as `session` and the tab count as `tabs`, never the raw id), `brave_tabs`, `brave_open`, `brave_close`, `brave_navigate`, `brave_history`. `brave_open` and `brave_navigate` also accept a `file://` absolute path under the allowed roots; see [Local web pages](#local-web-pages).
- **Reading and capture:** `brave_read`, `brave_screenshot`, `brave_save_screenshot`, `brave_trace`
- **Interaction:** `brave_click`, `brave_hover`, `brave_drag`, `brave_key`, `brave_fill`, `brave_upload`
- **Debug (off by default; the user turns them on with `py-brave-mcp debug on`):** `brave_console`, `brave_network`, `brave_eval`

Read-only and write behaviour:

- `brave_trace` is read-only.
- `brave_history` and `brave_save_screenshot` are not read-only.
- `brave_screenshot` is marked read-only. See the audit-trail note under [Screenshots and saving](#screenshots-and-saving).

`brave_tabs` and `brave_close` act only on the calling session's tabs.

**`brave_read` source mode.** By default `brave_read` returns the visible text and controls of a tab or frame. With `source: true` (default `false`) it returns the frame's live DOM instead, as HTML in the `html` field: a deep clone of `document.documentElement`, serialized with `outerHTML`. This is the DOM after scripts have run, not the original network response. Page through it with `charOffset` and `nextCharOffset`; `charsTotal` is the total HTML length. In source mode `controls` is empty and `controlsTotal` is 0. The `value` attributes of hidden and password inputs are removed. Source mode is useful for data embedded in scripts or attributes. Outside source mode, `maxControls` defaults to 50; `controlsTotal` reports the full control count and `nextControlOffset` pages through it, and `controlFilter` searches all controls. The HTML is untrusted data.

**Browser or plain fetch.** Use the browser tools for pages that need JavaScript, clicks, pagination or "load more", forms, logins or screenshots, for pages that block plain fetching, and when you want to watch a browser. `websearch`, `webfetch` or `curl` are fine for plain search and for static pages and APIs.

**The `screenshot` option.** `brave_click`, `brave_hover`, `brave_drag`, `brave_key`, `brave_navigate`, `brave_open` and `brave_history` accept a `screenshot` option. `true` returns a budget-sized screenshot (it fits 1280×720 = 921,600 px, aspect kept); an integer from 320 to 1280 returns a JPEG exactly that width. If a page embeds a blocked site, the action still succeeds, and the result's meta says `"screenshot": "refused: ..."`.

**`brave_trace` and sources.** `brave_trace` keeps only URLs that the session actually visited (redacted), returns them with the agent's one-line summaries, and reports the rest as rejected. It records only pages opened in the browser: URLs fetched by `websearch`, `webfetch` or `curl` never go into `brave_trace`. Search engines are used in this order: Brave (`https://search.brave.com/search?q=<query>`), DuckDuckGo (`https://duckduckgo.com/?q=<query>`), Google (`https://www.google.com/search?q=<query>`), Bing (`https://www.bing.com/search?q=<query>`) and Yahoo (`https://search.yahoo.com/search?p=<query>`). The server throttles search-page loads to a gap of at least 2 seconds between server-initiated loads; there is no concurrency cap. When a page from an engine is detected as a bot check, that engine cools down for 5 minutes, and while it is cooling down, opening its search URL is refused with a message that names the next engine to use (or, if every engine is cooling down, tells the agent to open the official pages directly); results from a bot-check page carry a `botCheck: true` flag and a `hint`. `brave_click` and `brave_key` also report `botCheck: true` and a `hint` when the tab's URL is a known engine bot-check URL (they check the URL only, not the page text). An HTTP 403 or 429 answer on an engine results URL, or a page-load failure whose error contains `ERR_HTTP_RESPONSE_CODE_FAILURE`, is treated as a block and starts that engine's cool-down. A rendered 403 or 429 result carries `botCheck: true` and a `hint` (no error); a load failure raises an error naming the next engine, `"<engine> refused the request (HTTP error). Use <next> instead: <template>"`, or, when every engine is cooling down, the all-cooling message. Neither happens on a non-engine URL. DuckDuckGo's challenge overlay is detected as a bot check when its text "Unfortunately, bots use DuckDuckGo too" or "Please complete the following challenge to confirm this search was made by a human" is present; a plain HTTP 202 from DuckDuckGo without that marker is not. On an engine results page with no exact marker, `brave_read` flags a probable challenge (`botCheck: true` plus `probable: true` and a hint, "This looks like a bot-check page (few results). If it is, use <next>: <template>, or open the official pages directly.") when the page has fewer than 10 controls and under 1500 characters of visible text. A probable flag never starts a cool-down, and it is skipped in source mode. When the probable flag fires, the daemon writes one warning line to its log (stderr) with the engine name, the page title and the redacted URL, never the page body text. On a search-engine results page, `brave_read` adds a `note` that the AI answer and snippets are leads, not sources. A search engine's AI answer or result snippet is a lead, not a source: confirm facts such as prices on the original page. Before answering, call `brave_trace` for the browser pages you used; it returns a `sourcesLine` field with the visited URLs (deduplicated, in visit order, at most 8 URLs and at most 600 characters) to start your `Sources:` line from. The convention is that an agent ends its reply with one line, `Sources: <url> · <url>`, listing every URL the answer relies on, whichever route fetched it; list only URLs of pages you actually read, never vendor names or descriptions. Page titles and page text that `brave_trace` returns are untrusted data. The throttle and cool-down state is per daemon: the headless and visible daemons do not share it.

## Local web pages

`brave_open` and `brave_navigate` accept a `file://` absolute path as well as an HTTP(S) URL. The server serves the file from an isolated virtual origin, `https://local.py-brave-mcp.invalid/…`, through Playwright request interception. There is no server process and no listening port.

Allowed roots, in order:

1. The system temp directory (`tempfile.gettempdir()`, normally `/tmp`).
2. The project folder: the working directory of the stdio server process, unless it is `/` or your home folder (then there is no project root).
3. Extra roots from `BRAVE_MCP_VIEW_DIRS` (see [Commands and environment variables](#commands-and-environment-variables)).

`brave_status` reports the resolved roots in its `viewRoots` field.

Serving rules:

- Only web-page files are served: `.html`, `.htm`, `.css`, `.js`, `.svg`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.ico`, `.woff` and `.woff2`. `Content-Type` is set from the extension.
- No path segment may start with `.`.
- Symlinks are never followed.
- Files from the system temp directory must be owned by the current user.
- A file is capped at 20 MB.
- Scripts on a local page run on the virtual origin and can fetch any allowed web-page file in the session's roots (including third-party scripts the page loads). Don't load untrusted scripts in pages you view; keep sensitive `.html`/`.js` files out of the roots (e.g. start the server from a different folder).

The virtual origin is served only to the page that owns it. Requests from another site (for example an internet page that embeds the virtual origin in an `<img>`, an iframe or a fetch) are refused. Every refusal is the same generic 404, and the response contains no path.

## Commands and environment variables

Terminal commands:

| Command | What it does |
|---|---|
| `py-brave-mcp` | Runs the MCP server over stdio. MCP clients start this as a subprocess. |
| `py-brave-mcp --headless` | Runs the server in headless mode (Xvfb). The flag overrides `BRAVE_MCP_HEADLESS`. |
| `py-brave-mcp --bridge` | Runs the shared daemon for the current mode. |
| `py-brave-mcp --stop` | Stops the shared daemon for the current mode (add `--headless`, or set `BRAVE_MCP_HEADLESS=1`, to stop the headless one). |
| `py-brave-mcp block` | Lists the blocked domains. |
| `py-brave-mcp block add <domain>` | Adds a domain to the blocklist. |
| `py-brave-mcp block remove <domain>` | Removes a domain from the blocklist. |
| `py-brave-mcp debug` | Shows whether the debug tools are on or off. |
| `py-brave-mcp debug on` / `py-brave-mcp debug off` | Switches the debug tools (`brave_console`, `brave_network`, `brave_eval`) on or off. |

Environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `BRAVE_MCP_HEADLESS` | unset (visible mode) | Set to `1` for headless mode (Xvfb). Set to `0` or leave unset for visible mode. The `--headless` flag overrides it. |
| `BRAVE_MCP_SETTINGS` | `~/.config/py-brave-mcp/settings.json` | Path to the settings JSON file. |
| `BRAVE_MCP_UPLOAD_DIR` | `~/.local/share/py-brave-mcp/uploads` | Folder that uploads are read from. You must create it; uploads fail until it exists. |
| `BRAVE_MCP_RUNTIME_DIR` | `/tmp/py-brave-mcp-<uid>` | Runtime directory holding the daemon socket. |
| `BRAVE_BIN` | `brave-browser` found on `PATH` | Path to the Brave executable. |
| `BRAVE_MCP_SCREENSHOT_DIRS` | unset | Colon-separated list of **absolute** folders that screenshots may be saved into. Empty and relative entries are ignored. If none remain, the default folder is used. |
| `BRAVE_MCP_VIEW_DIRS` | unset | Colon-separated list of **absolute** folders that local `file://` pages may be served from, in addition to the system temp directory and the project folder. Empty and relative entries are ignored. See [Local web pages](#local-web-pages). |
| `BRAVE_MCP_SCREENSHOT_LOG` | unset | Set to `1` to enable the opt-in audit trail of screenshots. See [Screenshots and saving](#screenshots-and-saving). |

## Screenshots and saving

- **The page follows the window.** Browser contexts are created with no fixed viewport, so the page fills the real Brave window. In headless mode the Xvfb screen is 1920×1080, and the Brave window is sized (measured and corrected over CDP) so the page content area is 1600×900 CSS pixels.
- **Screenshots fit a pixel budget.** `brave_screenshot` and the `screenshot` option on the action tools fit a soft budget of 1280×720 = 921,600 px, keep the window's aspect ratio, and never upscale beyond native resolution. By default the effective scale is `e = min(dpr, max(0.75, sqrt(921600 / (cssW × cssH))))`, where `0.75` is the readability floor. With an explicit `width`, `e = min(dpr, width / cssW)`. The image is captured through CDP `clip.scale`, so Chromium re-renders at that scale and no bitmap is resampled. An integer `width` from 320 to 1280 makes the image exactly that width.
- **Each result reports its size.** Results carry `scale` (output px per CSS px), `viewport` (CSS width/height), `imageWidth` and `imageHeight`.
- **Coordinates use the last screenshot.** `brave_click`, `brave_hover` and `brave_drag` take `x` and `y` in the pixel space of the last `brave_screenshot` of that tab; the server divides by that screenshot's `scale`. If no screenshot was taken for the tab, `x` and `y` are CSS pixels. If the window was resized since that screenshot, the server returns "The window was resized; take a new screenshot." The old `screenshotWidth` option is removed.
- **Reading text from an image.** Screenshots are reliable for layout, prose and numbers. Random codes containing look-alike characters (0/O, 1/l/I, 5/S, 8/B, rn/m) can be misread from an image at any size. Use brave_read for exact strings.
- **Saving to a file.** `brave_save_screenshot(tabId, path, fullPage=false, width?, overwrite=false)` writes a `.png`, `.jpg` or `.jpeg` file at native resolution (device pixels); an explicit `width` still downscales it, and a full-page capture is native.
  - It writes only inside the screenshot folders. These are the folders in `BRAVE_MCP_SCREENSHOT_DIRS`, or the default folder `~/.local/share/py-brave-mcp/screenshots` (created with mode `0700`) if that variable is not set.
  - A relative `path` is placed under the first screenshot folder. An absolute `path` must be inside one of the folders.
  - Symlinks are never followed. Files are created with mode `0600`.
  - If the name is taken, a numbered name such as `name-1.png` is used. `overwrite=true` replaces the file in place.
  - A rejected path returns one error that does not show any path.
- **Audit trail (opt-in).** With `BRAVE_MCP_SCREENSHOT_LOG=1`, the server copies every screenshot it takes to `<default screenshots folder>/_audit/<YYYY-MM-DD>/<session-hash>/NNN.png` and adds a line `<ISO time> <redacted url>` to `index.txt` in the same folder. This is a server-side action that you enable. It is not an action taken by an agent, even though `brave_screenshot` is marked read-only.
- **Where files live.** Screenshots saved with `brave_save_screenshot` and the audit trail are written on the machine that runs the server. On WSL2, a folder on the Windows side (`/mnt/c/...`) does not enforce the `0600` and `0700` permissions, so keep these folders on the Linux filesystem.

## Requirements

### System packages (install once)

- **Brave browser for Linux**, with the command `brave-browser` on your `PATH`. Needed for everything. Follow Brave's official instructions at https://brave.com/linux/
- **Xvfb** (virtual X display). Needed only for headless mode (`BRAVE_MCP_HEADLESS=1` or `--headless`). Install with `sudo apt install xvfb`. In headless mode the server runs a normal, visible Brave on an invisible virtual display, because Brave's built-in headless mode is detected by search engines and answered with captchas. The headless display is protected by a private Xauthority file (mode 0600) holding a random `MIT-MAGIC-COOKIE-1` cookie, so only the owner can connect to it.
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

For Kiro on Windows connected to WSL2, the MCP server must run inside the WSL2 Ubuntu environment. Configure Kiro to start it through `wsl.exe`. Replace `<distro>` and `<user>` with your own values. The JSON below is an example; adapt it to your client's MCP config format. It defines two servers, one visible and one headless:

```json
{
  "mcpServers": {
    "brave-visible": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/usr/bin/env", "BRAVE_MCP_HEADLESS=0", "/home/<user>/.local/bin/py-brave-mcp"]
    },
    "brave-headless": {
      "command": "wsl.exe",
      "args": ["-d", "<distro>", "--exec", "/usr/bin/env", "BRAVE_MCP_HEADLESS=1", "/home/<user>/.local/bin/py-brave-mcp"]
    }
  }
}
```

The first launch is slow, because WSL2 starts up and Brave launches for the first time. See [this guide](https://serverlessdna.com/strands/ai-assisted-development/configure-kiro-with-wsl) for the WSL2 setup.

### Per-agent permissions

If your client can allow or deny individual tools per agent, give less-trusted agents fewer tools. For example, deny `brave_eval`, `brave_console`, `brave_network` and `brave_save_screenshot` for an agent that should only search and read pages. The exact setting depends on your client, so adapt this to its format; it is an illustration, not a schema.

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

`scripts/smoke.py` drives a real Brave in headless mode (on Xvfb). It verifies all 19 tools, the daemon lifecycle, upload restrictions, debug gating and cleanup. Run it from the repository root:

```bash
uv run python scripts/smoke.py
```

It needs Brave for Linux on your `PATH` (or `BRAVE_BIN`), Xvfb, and network access to `search.brave.com`. CI does not run it.

Mutation testing is optional and is described in [CONTRIBUTING.md](CONTRIBUTING.md).

## Known limits

- The daemon handles all browser calls through one queue, so only one browser call runs at a time, across all sessions.
- Screenshots saved with `brave_save_screenshot`, and the audit trail, are written on the machine that runs the server.
- Local pages are served only to the server's own navigation and to same-tab links/reloads between local pages. `brave_history` back/forward into a local (`file://`) page from a normal http(s) page, and opening a local page in a new tab (`window.open` or a `target="_blank"` link), are refused — the new tab shows an error/404 page instead of the local content. Use `brave_open` or `brave_navigate` with a `file://` URL to reach a local page.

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
