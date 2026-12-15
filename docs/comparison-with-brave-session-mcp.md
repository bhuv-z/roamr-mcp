# Comparison: roamr-mcp and brave-session-mcp

Both are local MCP servers that give an AI agent a Brave browser. `roamr-mcp` is derived from `brave-session-mcp` (MIT, by Steven Noack) and has diverged in the browser it drives, how sessions are isolated, and its file and network checks. The tool reference is in [tools.md](tools.md).

## Feature comparison

| Topic | brave-session-mcp | roamr-mcp |
|---|---|---|
| Browser and profile | Attaches to your running Brave via `DevToolsActivePort`/CDP, with your profile and logins | Launches its own dedicated Brave and never reads your profile; no persistent profile |
| Visible vs headless | Runs in your Brave window; no headless mode | Visible by default; optional headless on a private Xvfb display — still a real headed Brave, not Brave's own headless mode |
| Sessions per agent | Agent mode gives agents one Brave profile (macOS tested, Linux untested) | Own isolated, ephemeral context per session; closed on shutdown, after 15 minutes idle, or when evicted |
| Tools | Search means opening a search page; read, click, screenshots, debug tools | Same core set; `brave_read` `source` mode, model-sized screenshots, `file://` local pages, `brave_trace` for a Sources line |
| Search fallback | Not documented in the earlier review | DuckDuckGo → Google → Bing → Yahoo → Brave (Brave returns a notice), with a per-engine cool-down on a bot check |
| Extra local listener | HTTP control page on `127.0.0.1:47821` | No control page; one authenticated loopback egress proxy port, plus a local Unix socket |
| Platform | macOS tested; Linux agent mode untested | Linux and WSL2; POSIX only |

## Security

- **What an agent can reach.** roamr-mcp exposes only http(s) pages. The domain blocklist also covers subdomains, and `about:`, `blob:`, `data:`, `brave://` and extension pages stay hidden, as do frames inside a blocked frame. brave-session-mcp attaches to your running Brave, so it can reach whatever that profile has open, including logged-in tabs; its blocklist, agent mode and off-by-default debug tools are the limits.
- **Local pages.** roamr-mcp serves a `file://` path from an isolated virtual origin, with no file server and no port. Allowed roots are the temp directory, the server's working directory and `BRAVE_MCP_VIEW_DIRS`; only web-page file types are served, no path segment may start with `.`, symlinks are never followed, and files are capped at 20 MB. brave-session-mcp has no local-page viewing, so there is nothing to compare.
- **Listeners.** roamr-mcp opens exactly one network port: the browser's HTTP forward/`CONNECT` proxy on `127.0.0.1` at a random port, with credentials regenerated on every launch and compared in constant time. The browser sends every request through it, and private or reserved addresses are refused unless the user allowlists the exact `ip:port` and the request proves it was meant for that destination. Its daemon socket is a Unix socket in a `0700` directory, with the socket file at `0600`, and Xvfb runs `-nolisten tcp`. The Brave connection uses a debugging pipe rather than a port flag; Brave may still open a debugging port, not verified. brave-session-mcp runs an HTTP control page on `127.0.0.1:47821`, protected by a key file and browser checks, but the listener exists.
- **Headless display.** In headless mode, Xvfb starts with `-auth` and a private Xauthority file (`0600`) holding a random cookie, so another local user cannot connect to the display in the normal way. Access by another local user is not tested.
- **Uploads and saved screenshots.** Both check a path as text and again after resolving symlinks, and reject with one path-free message. roamr-mcp confines uploads to one folder you create (`~/.local/share/roamr-mcp/uploads` by default) and screenshot saves to the screenshot folders, writing files `0600`; brave-session-mcp defaults its upload folder to `~/Downloads`.
- **Debug tools.** `brave_console`, `brave_network` and `brave_eval` are off by default in both, and only the user can switch them on. In roamr-mcp the JavaScript runs in the dedicated browser; in brave-session-mcp it runs in your logged-in profile.
- **Redaction and keys.** Both redact the same secret-looking URL parameter names and accept only named keys and modifier combinations.
- **Daemon and session isolation.** roamr-mcp keeps nothing session-related on disk, and its daemon exits 30 seconds after the last session. brave-session-mcp has no idle exit; stopping it closes only the CDP link and leaves your Brave open.
- **Settings.** brave-session-mcp silently ignores unknown settings keys. roamr-mcp rejects them, so a mistake fails closed instead of quietly allowing more.
- **Supply chain.** roamr-mcp runs semgrep, bandit, pip-audit, a license allowlist and gitleaks in CI, pins Actions to commit SHAs, and attaches an SBOM and `SHA256SUMS` to each release so downloads can be checked. brave-session-mcp has Dependabot only and no CI workflows.

None of this makes roamr-mcp "more secure" in every case. Its advantage is a narrower blast radius: a hostile page can steer an agent only inside a separate, throwaway browser — unless you sign in inside that browser, which nothing prevents.

## Where brave-session-mcp may suit you better

- It can act inside your existing logged-in Brave profile and the tabs you already have open, which roamr-mcp cannot do by design.
- A control page for changing mode, blocking sites and seeing open sites.
- macOS is a tested platform for it; roamr-mcp targets Linux and WSL2 only.
- It carries a written security review dated 2026-11-18, with most findings fixed in 0.4.0.

## How to read these claims

brave-session-mcp claims come from an earlier reading of its source and README, not from running it; anything that depended on runtime behaviour is marked "not verified". roamr-mcp claims follow its code, `SECURITY.md` and the docs in this folder. Where they differ, this page says what each one does rather than ranking them.

## Sources

- brave-session-mcp: https://github.com/MacStenk/brave-mcp
- roamr-mcp: [SECURITY.md](../SECURITY.md), [configuration.md](configuration.md), [tools.md](tools.md)
