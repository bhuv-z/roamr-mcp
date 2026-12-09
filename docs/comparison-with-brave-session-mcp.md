# Comparison: py-brave-mcp and brave-session-mcp

This document compares the Python port (`py-brave-mcp`) with the original Node.js server (`brave-session-mcp`, repository `brave-mcp`). It is based on reading the source, READMEs and CI files of both projects as they were on disk on 2026-12-05. The Python side was updated afterwards to match the current code: 19 tools, per-session isolated and ephemeral browser contexts, and 437 unit test cases. The 25-check live smoke result and the 158-test figure below come from an earlier run on an earlier revision; they are not re-verified for the current code. The Node project was not run; its side of the comparison is source-reading only. Where a point depends on runtime behaviour, the text says so. Citations are listed in [Sources](#9-sources).

## 1. Summary

- **Use py-brave-mcp** if agents should browse the open web on Linux or WSL2 in a separate browser, not your everyday one. Each agent session gets its own isolated, ephemeral browser context, and nothing session-related is written to disk. By design it cannot reach your logged-in sessions, opens no network listener of its own, rejects unknown settings keys, and runs more supply-chain checks.
- **Use brave-session-mcp** if agents must use your logged-in accounts and open tabs, or if you use macOS. It is the more mature project: more features, a written security review, and live testing on macOS.
- **Behaviour change in py-brave-mcp.** It still drives its own dedicated Brave, not your running one. Earlier revisions kept one persistent profile under the data directory and had a `wipe-profile` command. Both are gone: the server uses no persistent profile, and sessions are ephemeral. Multiple agents on one server are kept apart by per-session contexts.
- The Python port has a live smoke test, `scripts/smoke.py`, which drives a real Brave. Its README no longer says it is not functional. It still has no release tag.
- "The Python port is more secure" holds for attack surface and supply-chain tooling. It is only partly established for runtime behaviour: the smoke test checks a real browser on one local machine, and it does not cover every case.
- Python is not heavier by lock-file count. `uv.lock` lists 47 third-party packages (dev tools included); `pnpm-lock.yaml` lists 93 packages.

## 2. At a glance

| Topic | brave-session-mcp (Node) | py-brave-mcp (Python) | Better / verdict |
|---|---|---|---|
| Browser it drives | Your running Brave, with your profile and logins | A dedicated Brave the server launches. No persistent profile; each agent session gets an isolated, ephemeral browser context | Python for limiting damage from hostile pages; Node if you need your logins |
| Isolation between agents | Agent mode: one Brave profile for agents (macOS tested; Linux untested) | Per-session contexts: agents on one server cannot see each other's tabs. The session id is a label, not authentication | Python for isolation between agents; Node for your real logins |
| Data written to disk for sessions | Your own Brave profile (logins, cookies) | Nothing session-related. Screenshots saved on request, and an opt-in audit trail, are the only files written for sessions | Python |
| How it connects | Reads `DevToolsActivePort` and connects over CDP to `127.0.0.1`; you enable this at `brave://inspect` | Playwright launches Brave with `--remote-debugging-pipe`; the code adds no debugging port flag | Python (pipe, not a port, in the launch arguments; runtime behaviour not verified) |
| Extra local listener | HTTP control page on `127.0.0.1` (default port 47821) | None in the source; Xvfb runs with `-nolisten tcp` | Python |
| Headless operation | None | Optional, through Xvfb (`BRAVE_MCP_HEADLESS=1` or `--headless`) | Python (feature) |
| Unknown settings keys | Silently ignored | Rejected (fail closed) | Python |
| Invalid settings values | Rejected; browser tools fail | Rejected; browser tools fail | Tie |
| Concurrent settings writes | Queue inside one process only; CLI and daemon are not locked against each other | `flock` across processes, then atomic replace | Python |
| Upload folder default | `~/Downloads` | `~/.local/share/py-brave-mcp/uploads` (not created automatically) | Python |
| Upload checks | Text check, then realpath; regular files only; one generic error | Same design; one generic error | Tie |
| Screenshots | Not compared in this document | The page follows the window (no fixed viewport); images fit a 1280×720 = 921,600 px budget, aspect kept, with a `0.75` readability floor and never upscaled; results report `scale`, `viewport`, `imageWidth` and `imageHeight`; `width` option (320 to 1280); `screenshot` option on action tools; `screenshotWidth` removed; `brave_save_screenshot` writes at native resolution only into allowed folders (files `0600`, symlinks not followed); opt-in audit trail | Python feature (not compared with Node) |
| Zoom | Not compared in this document | `BRAVE_MCP_ZOOM` removed (warns once at launch and is ignored) | Python feature (not compared with Node) |
| Source tracking | Not compared in this document | `brave_trace` keeps only URLs the session visited (redacted), returns a `sourcesLine` of the visited URLs (deduplicated, capped at 8 URLs and 600 characters) to start the reply's Sources line from, and treats page text as untrusted | Python feature (not compared with Node) |
| Local pages | Not compared in this document | `brave_open` and `brave_navigate` open a `file://` absolute path under the allowed roots from an isolated virtual origin, with an initiator gate; no server process and no listening port | Python feature (not compared with Node) |
| Debug tools (`console`, `network`, `eval`) | Off by default; when on, JavaScript runs in your logged-in profile | Off by default; when on, JavaScript runs in the dedicated browser | Python (smaller blast radius) |
| Daemon lifetime | Runs until `--stop` or SIGTERM/SIGINT; no idle exit | Exits 30 s after the last session disconnects | Depends on taste |
| Browser when the daemon stops | Your Brave stays open; only the CDP link is closed | The session contexts and the dedicated browser are closed | Depends |
| Listing tabs | Reads target list without attaching to tabs (gate) | Not needed; the server owns its browser; `brave_tabs` shows only the caller's session | Node (for your own browser) |
| Agent mode / profile scoping | Yes; macOS tested, Linux agent mode untested | No agent mode on your profile; per-session contexts instead | Node |
| Control page | Yes, protected by a key file | No; CLI only (`block`, `debug`) | Node for convenience; Python has less surface |
| Platform | macOS tested with Brave Nightly; Linux agent mode untested; Windows not tested | Linux and WSL2 per README; POSIX only in code | Depends on your OS |
| CI and scanning | No CI workflows; Dependabot only | CI: ruff, mypy, pytest (3.13 and 3.14); semgrep, bandit, pip-audit, license allowlist, gitleaks; actions pinned to commit SHAs | Python |
| Release artifacts | Git tag and GitHub release | Release workflow adds an SBOM and `SHA256SUMS`; no tag exists yet | Python (workflow not yet exercised) |
| Security review | Written review dated 2026-11-18; findings fixed in 0.4.0 | None in the repository | Node |
| Direct runtime dependencies | 3 (`@modelcontextprotocol/sdk`, `playwright-core`, `zod`) | 2 (`mcp`, `playwright`) | Python (small) |
| Locked packages | `pnpm-lock.yaml`: 93 package entries | `uv.lock`: 47 third-party packages, including dev tools | Neither is heavier by this count |
| Tools exposed | 16 `brave_*` tools | 19 `brave_*` tools, including `brave_history`, `brave_trace` and `brave_save_screenshot`. Names are not compared one by one here | Python has more tools (Node count from its README) |
| Maturity | Version 0.5.0; 43 commits; 5 tags; README calls it early | Version 0.1.0; 9 commits; no tags; README no longer says it is not functional | Node |
| Distribution | Declared as npm package `brave-session-mcp` (registry not checked) | Not published; README says the repository is private | Node |
| Live testing | README reports a live test on macOS with Brave Nightly (2026-11-18) | `scripts/smoke.py` drives a real Brave (headless via Xvfb) and verifies all 19 tools; the 25-check run was on an earlier revision | Node |

## 3. Security differences in detail

Only points verified in the source are listed here. Each point cites the code in [Sources](#9-sources).

### 3.1 What an agent can reach

- **Node:** the agent attaches to your running Brave. Without agent mode, it sees every http(s) tab, including mail and banking tabs, and anything logged in there. The mitigations are the blocklist, agent mode and debug tools being off.
- **Python:** the server launches its own Brave and never reads your profile directory. Each agent session gets an isolated browser context, and `brave_tabs` and `brave_close` act only on that session's tabs. Contexts are ephemeral: nothing session-related is written to disk, and they close on daemon shutdown, after 15 minutes unused, or when evicted (at most 8 contexts). An agent can reach only what its session's context holds while it lasts. Session ids are labels that isolate contexts; they are not authentication. If a hostile page steers an agent, the damage is limited to that session's context and to files in the upload folder. This protection depends on keeping logins out of the dedicated browser. `SECURITY.md` asks the user to do this; no code prevents a user from signing in there.

### 3.2 Debugging endpoints

- **Node:** the server connects to `ws://127.0.0.1:<port>/devtools/browser/<id>`, taken from Brave's `DevToolsActivePort` file. The port is hidden from agents (`agentVisible`, `isControl`). Whether other programs running as your user can use that endpoint is a general Chromium property and is **not verified** in this repository.
- **Python:** Playwright's Chromium launch path adds `--remote-debugging-pipe`, and `browser.py` adds no `--remote-debugging-port` argument. The pipe is not a TCP port. I did not start Brave, so whether Brave opens any TCP debugging port anyway is **not verified**. For that reason this document does not claim that "no debugging port is exposed".

### 3.3 Listeners the server itself opens

- **Node:** an HTTP server on `127.0.0.1` for the control page. Its checks are: a key file with mode 0600, a per-start HttpOnly SameSite=Strict cookie, a Host check against DNS rebinding, an Origin check, a Sec-Fetch-Site check, a form token, and a strict CSP. The checks are thorough, but the listener exists.
- **Python:** no HTTP or TCP listener appears in the source. The only server socket is an asyncio Unix socket in a 0700 directory, and the socket file is chmod 0600. Xvfb runs with `-nolisten tcp`.

### 3.4 Headless display (Python)

On WSL2 the X server is reached through the abstract socket `@/tmp/.X11-unix/X<N>`, because WSLg makes the socket directory read-only (`display.py` docstring). Abstract Unix sockets are not protected by file permissions on Linux, so other local users on the same machine could previously reach the virtual display. Xvfb is now started with `-auth` and a private Xauthority file (mode 0600) that holds a random `MIT-MAGIC-COOKIE-1` cookie (`display.py`), so other local users can no longer connect to the display. Access by another local user is **not tested** here.

### 3.5 Settings handling

- **Unknown keys:** Node ignores them. Python raises an error, which is the fail-closed behaviour the README describes.
- **Invalid values:** both reject them. Node's `loadSettings` throws and every browser tool fails; Python's `load_settings` raises `SettingsError` and the daemon returns the error to the caller. `brave_status` still answers in both.
- **Concurrent writes:** Node's write queue is a module-level promise (`writes`), so it only serialises writes within one process. The CLI and the daemon are separate processes, and Node's own review (finding L4) says they are not locked against each other. Python takes `fcntl.flock` on `settings.json.lock`, writes a unique temp file and replaces the target. In Python the daemon only reads settings; writes come from the CLI.
- **Compatibility:** a Node `settings.json` that contains `mode` or `profile` will not load in Python, because those keys are unknown there.

### 3.6 Uploads

- Node's default upload folder is `~/Downloads`. Node's own README and review (finding L6) say this is a weaker default, because bank statements and similar files also land there.
- Python's default is `~/.local/share/py-brave-mcp/uploads`. The code never creates it, so uploads fail until the user creates the folder.
- In both, only regular files inside the folder can be uploaded, symlinks are resolved before the check, and rejections share one message that contains no path.

### 3.7 Debug tools

Both implementations keep `console`, `network` and `eval` off unless the user enables them, and agents have no tool to switch them on. Node enables them through `npx brave-session-mcp debug on` or the control page. Python enables them through `py-brave-mcp debug on`. The difference is where JavaScript runs: in your logged-in profile for Node, in the dedicated browser for Python.

### 3.8 Redaction and key validation

Both redact the same set of secret-looking URL parameter names (`token`, `key`, `secret`, `auth`, `session`, `sig`, `pass`, `code`, `jwt`, `credential`, `ticket`). Both validate key names against a whitelist of named keys and modifier combinations. Python also uses the redacted form of URLs in its opt-in screenshot audit index.

### 3.9 Daemon and browser lifetime

- **Node:** the daemon ends on `--stop` or on SIGTERM/SIGINT. It has no idle timer. Stopping it closes only the CDP link (the code comment says "Prozessende schließt nur die CDP-Verbindung, nicht den Browser des Nutzers").
- **Python:** the daemon ends 30 seconds after the last session disconnects (`DEFAULT_GRACE`). Its shutdown closes the session contexts and the dedicated browser, and stops Xvfb.

### 3.10 Supply chain and release checks

- **Node:** Dependabot for npm and GitHub Actions. There are no CI workflows in `.github/`. The review document records a scan with an external tool; the document gives the command to re-run it, but no CI job runs it.
- **Python:** CI runs on every push and pull request: ruff, mypy and pytest on Python 3.13 and 3.14; in a separate job, semgrep, bandit, pip-audit with hashes required, a license allowlist and gitleaks, on Python 3.13. All actions are pinned to commit SHAs. The release workflow runs the same checks on a tag, checks that the tag matches `pyproject.toml`, and attaches an SBOM and `SHA256SUMS`. Dependabot covers uv and GitHub Actions. The pre-commit hooks mirror these checks, with pinned revisions. No tag exists yet, so the release path has not run. I did not check the CI run history.

### 3.11 Independent review

- **Node:** a written review dated 2026-11-18 (`docs/security-review-2026-11-18.md`) lists findings H1 to L13 with status. Most are marked fixed in 0.4.0. L4 (settings writes) is fixed only within one process; L6 (default upload folder) and L8 to L11 are documented limits.
- **Python:** no review document in the repository.

## 4. Where brave-session-mcp (Node) is better

- **Your real logins and tabs.** It is the only one of the two that can act inside your existing Brave session.
- **Agent mode.** Agents see only one Brave profile, and `brave_open` opens tabs there. The README says this is tested on macOS; Linux agent mode is untested.
- **Control page.** A local page lets you change mode, block sites and see open sites, protected by a key file and browser checks.
- **Tab listing without attaching.** The gate (`gate.mjs`) attaches only to tabs an agent uses, so listing tabs does not wake the others.
- **Tested platform.** The README reports live tests on macOS with Brave Nightly. The Python README states no such testing.
- **Written review and fixes.** A documented review with findings and fixes (section 3.11).
- **Longer history.** Version 0.5.0 with a dated changelog from 0.2.0 (2026-11-18) to 0.5.0 (2026-11-27); 5 git tags; 43 commits. Python has 9 commits and no tags.
- **Distribution.** `package.json` declares the npm name and a `bin` entry, and the README gives an `npx` command. I did not check the npm registry.
- **Node-only commands.** `block add` without a domain reads the front tab on macOS (`frontTabUrl`).

## 5. Where py-brave-mcp (Python) is better

- **Separate browser by design.** Agents cannot reach your logins unless you put them into the dedicated browser.
- **Per-agent isolation.** Several agents on one server get separate, ephemeral browser contexts; each sees only its own tabs.
- **Nothing persisted for sessions.** No persistent profile; the only files written for sessions are screenshots an agent saves to the allowed folders, and the audit trail if the user turns it on.
- **Opt-in audit trail.** `BRAVE_MCP_SCREENSHOT_LOG=1` keeps a copy of every screenshot with an index of redacted URLs. It is off by default.
- **No network listener of its own.** The control page does not exist, and Xvfb is started with `-nolisten tcp`.
- **Local page viewing.** `brave_open` and `brave_navigate` also accept a `file://` absolute path under the allowed roots (the system temp directory, the project folder and `BRAVE_MCP_VIEW_DIRS`). The file is served from an isolated virtual origin by intercepting Playwright requests, so the server opens no port and runs no file server, and requests to that origin from another site are refused. This is not compared with Node.
- **Stricter settings.** Unknown keys fail closed; cross-process writes are locked.
- **Safer upload default.** A folder you create, not `~/Downloads`.
- **Headless option.** Optional Xvfb mode, for which the README gives a reason: Brave's own headless mode is detected by search engines and answered with captchas. The captcha claim is a README statement, not verified here.
- **Self-cleaning daemon.** The daemon exits 30 seconds after the last session and closes its own browser.
- **Supply-chain tooling.** CI with several scanners, SHA-pinned actions, a locked dependency set (`uv sync --locked`), an SBOM and checksums in the release workflow, and pinned pre-commit hooks.
- **Fewer direct dependencies.** Two runtime dependencies against Node's three.

## 6. Current status and limits of the Python port

- **The README status is fixed.** The earlier `README.md` (Status) said running `py-brave-mcp` prints `py-brave-mcp: not implemented yet.` and exits; that text is gone. `server.py: main` starts the MCP server, and `build_server` registers the 19 tools.
- **Unit tests.** The unit suite has 437 test cases. They use fakes; no real Brave or daemon runs in them.
- **A live test exists, but it is local only.** `scripts/smoke.py` drives a real Brave and verifies all 19 tools. It was run locally on an earlier revision. CI does not run a browser, so end-to-end behaviour is verified only on the machine where the script was run.
- **Behaviour change.** Earlier revisions used one persistent dedicated profile under `BRAVE_MCP_DATA_DIR` and had a `wipe-profile` command. Both are removed. Sessions are now ephemeral, and `BRAVE_MCP_DATA_DIR` is no longer read.
- **No release.** Version 0.1.0, no git tags. The README describes installation from a tag and says that the repository is private.
- **Documentation drift fixed.** `README.md` now lists the settings commands that `admin.py` implements (`block` and `debug`). `SECURITY.md` lists under "Implemented now" the items it previously called "Planned": agents close only their own tabs, debug tools gated by settings (`debug_on`), and socket permissions (`ensure_runtime_dir`, `_Daemon.run`). The former dedicated-profile item now describes isolated, ephemeral session contexts.
- **Platform.** The README says Linux or WSL2. The code uses `fcntl` and `os.getuid`, so it is POSIX-only. Native Windows is not supported.
- **Missing compared with Node.** Agent mode on your own profile, the control page, reading your existing logins and tabs, the `mode` command, the front-tab lookup, and any macOS testing. Per-session contexts are not the same as agent mode.
- **Setup requirements.** Brave for Linux on `PATH` (or `BRAVE_BIN`), uv, and Xvfb for headless mode. The upload folder must be created by the user.

## 7. Recommendation by use case

- **Open-web search agents on Linux or WSL2, no personal logins needed:** use py-brave-mcp. Its design fits this case. Run `scripts/smoke.py` against a real Brave before depending on it, because CI does not run a browser.
- **Agents that must use your logged-in accounts (mail, banking, work tools):** use brave-session-mcp on macOS, where agent mode and the blocklist are tested. py-brave-mcp cannot reach these sessions by design.
- **Linux users who need your logins:** brave-session-mcp works in principle, but its agent mode is untested on Linux. Plan to test it yourself and treat the blocklist and upload folder as your main protections.
- **macOS users:** use brave-session-mcp. py-brave-mcp is not documented or tested for macOS.
- **Users who want the most features and the longest track record:** brave-session-mcp.
- **Users who prioritise supply-chain checks:** py-brave-mcp has the more complete CI and release setup. Check that its workflows actually pass in the repository before relying on them.
- **Either project:** keep logins out of the browser the agent uses unless you accept that a hostile page could act with them. Keep debug tools off unless you are debugging.

## 8. Claims not verified or dropped

- Whether Brave opens any TCP debugging port in pipe mode (no Brave run).
- Whether other programs running as the same user can use Brave's debugging endpoint (general Chromium property, not tested here).
- Whether other local users can reach the Xvfb display through the abstract socket: addressed. Xvfb now uses a private Xauthority cookie (`-auth`). Access by another local user is not tested here.
- Whether either CI pipeline passes or has a run history (not checked).
- Node's npm publication and download numbers (the registry was not checked).
- Node's live-test and macOS results as reported in its README (taken as README claims, not reproduced).
- Node's `pnpm audit` result and the external scanner score, both from the review document (not reproduced).
- Python's captcha and headless-detection rationale (README claim, not verified here).
- The token-usage figures in the Node README (not reproduced).
- Native Windows support for either project (Node's README says not tested; Python code is POSIX-only).
- Dependency counts for runtime-only installs: the counts above include dev tooling for Python and were not split by runtime versus dev.
- The brief's premise that Python is heavier by dependency count: not supported by the lock files.
- Python's current smoke-test check count and current unit-test pass status: not re-run for this revision.

## 9. Sources

Paths are relative to the `my-mcps` folder. Line numbers are approximate where a function name is given.

**brave-session-mcp (Node), `brave-mcp/`**

- `README.md`: Status line; "Running the server" (DevToolsActivePort and `brave://inspect`); "Keeping agents away from sensitive tabs" (blocklist, agent mode, control page); "Limits"; "Stopping the shared connection" (CDP gate, no HTTP server for MCP); "Verification" (live test, 2026-11-18).
- `SECURITY.md`: scope note.
- `RELEASES.md`: "Runtime support" (macOS tested, Linux untested, Windows not tested); "Supported versions" (lists 0.4 as current while `package.json` is 0.5.0).
- `CHANGELOG.md`: `## [0.5.0] - 2026-11-27`, `## [0.4.0] - 2026-11-18`.
- `package.json`: `name`, `version` 0.5.0, `bin`, `engines.node` ">=22", `dependencies` (three packages).
- `pnpm-lock.yaml`: `lockfileVersion: '9.0'`; 93 package entries in the `packages:` section.
- `src/settings.mjs`: `settingsPath`, `controlKeyPath`, `controlKey`, `loadSettings` (throws on invalid values, ignores unknown keys), `updateSettings` (module-level `writes` queue), `normalizeSite`, `isBlocked`, `isControl`, `agentVisible`, `isForbidden`.
- `src/browser.mjs`: `localEndpoint`, `BRAVE_VARIANTS`, `detectBrave`, `uploadRoot` (default `~/Downloads`), `uploadPaths`, `profileScope`, `launchInProfile`, `Brave.connect` (reads `DevToolsActivePort`, uses `Gate`, `chromium.connectOverCDP`), `Brave.targets` and `Brave.tabs` (list without attaching), `Brave.debugOn`, `Brave.call` (navigate and open branch: `contexts()[0].newPage()` without agent mode; close branch: only tabs opened by an agent), `API_VERSION` 10.
- `src/browser.mjs`: `SECRET_PARAM` (line 173) and `redactUrl`; `validKey` (line 184).
- `src/gate.mjs`: header comment and `Gate.start`, `Gate.fromPlaywright`, `Gate.allow` (attaches only to allowed targets; `Target.setAutoAttach` is not forwarded).
- `src/bridge.mjs`: `directory` (requires a POSIX uid), `serveBridge` (stop on `stop` method and on SIGTERM/SIGINT; socket timeout 45 s; no idle timer), `request` (spawns the daemon detached), the comment on process exit that closes only the CDP link.
- `src/control.mjs`: `startControl` (`http.createServer`, listens on `127.0.0.1`; Host, Origin, Sec-Fetch-Site and form-token checks; CSP; cookie), `applyAction`, `render`.
- `src/server.mjs`: top-level CLI branches (`--bridge`, `--stop`, `block`, `mode`, `debug`, `control`); the 16 `tool(` registrations; `frontTabUrl` (macOS, AppleScript).
- `.github/`: contains only `dependabot.yml` (npm and github-actions, weekly) and `ISSUE_TEMPLATE/`. No workflow files.
- `docs/security-review-2026-11-18.md`: findings table (H1, M1 to M5, L1 to L13), "Dependency audit", "External scan" section.
- `test/`: `browser.test.mjs`, `control.test.mjs` (`node:test`), `smoke.mjs`, `edge.mjs`, `interact.mjs`, `tokens.mjs` (live scripts that need Brave).

**py-brave-mcp (Python), `py-brave-mcp/`**

- `README.md`: Status (the project is working; 19 tools; 437 unit tests); Design (per-session contexts, ephemeral sessions); Tools; Local web pages (allowed `file://` roots, virtual origin); Commands and environment variables (including `--headless`, `BRAVE_MCP_SCREENSHOT_DIRS`, `BRAVE_MCP_SCREENSHOT_LOG`, `BRAVE_MCP_VIEW_DIRS`); Screenshots and saving (the page follows the window; 921,600 px budget with a `0.75` readability floor, `clip.scale`); Requirements (POSIX, Linux or WSL2; Xvfb for headless, with the Xauthority cookie; Brave on `PATH`); Installation (tag install, Kiro on WSL2 example with two servers; private repository); Known limits; CI and releases; Development (pre-commit hooks, smoke test).
- `SECURITY.md`: section 3 "Implemented now" (ephemeral sessions, local-page virtual origin and residual risk, screenshot save confinement, opt-in audit trail, WSL2 permissions note, untrusted trace data); section 5 "Supply chain"; section 6 "private repository".
- `CONTRIBUTING.md`: setup and checks; tests (437 unit tests; `scripts/smoke.py` drives 19 tools); "no branch protection"; branch name `feat/dev`.
- `pyproject.toml`: `requires-python` ">=3.13"; `[project] dependencies` (`mcp>=2.3,<3`, `playwright>=1.65,<2`); tool configuration (ruff, mypy strict, pytest).
- `uv.lock`: 48 `[[package]]` blocks, including the project itself (47 third-party).
- `.pre-commit-config.yaml`: check-yaml/toml, ruff, gitleaks, semgrep, bandit (`src/`), local mypy and pytest; revisions pinned to commit SHAs.
- `.github/workflows/ci.yml`: `test` job (Python 3.13 and 3.14; ruff, mypy, pytest with coverage) and `security` job (semgrep, bandit, `uv export` plus pip-audit `--require-hashes`, license allowlist, gitleaks); action pins by SHA.
- `.github/workflows/release.yml`: runs CI as a reusable workflow; tag-to-version check; `uv build`; SBOM via cyclonedx-py; `SHA256SUMS`; `gh release create`.
- `.github/dependabot.yml`: uv and github-actions, weekly, minor and patch grouped.
- `src/py_brave_mcp/settings.py`: `settings_path`, `load_settings` (unknown keys rejected, `_KNOWN_KEYS`), `update_settings` (`fcntl.flock` on `settings.json.lock`), `_write_atomic`, `_normalize_blocked`, `_validate_debug`, `agent_visible`, `is_blocked`, `is_local_port`, `normalize_site`.
- `src/py_brave_mcp/browser.py`: `Brave._launch` (`chromium.launch` with `executable_path` from `BRAVE_BIN` or `PATH`, `headless=False`, Xvfb through `VirtualDisplay`); session constants `_IDLE_SECONDS`, `_MAX_CONTEXTS`; screenshot scaling (`_effective_scale`, `MIN_SCALE` = 0.75, CDP `clip.scale`); context creation (`new_context` with `no_viewport=True`); headless window sizing (measured and corrected over CDP to a 1600×900 CSS content area); `_audit_screenshot` (`BRAVE_MCP_SCREENSHOT_LOG`, `_audit/` folder, `index.txt`); `Brave.close`, `Brave.tabs`, `Brave.debug_on`, `Brave.call` (close branch: only tabs the calling session opened). The former `profile_directory` and the persistent-profile launch are removed.
- `src/py_brave_mcp/bridge.py`: `DEFAULT_GRACE = 30.0`, `runtime_dir` (`/tmp/py-brave-mcp-<uid>` or `BRAVE_MCP_RUNTIME_DIR`), `ensure_runtime_dir` (mode 0700, owner check), `_Daemon.run` (`asyncio.start_unix_server`, `chmod(0o600)`), `_session_down`, `_arm_grace`, `_grace_timer`, `_shutdown` (calls `browser.close()`), `serve`, `Session.connect`, `stop_daemon`.
- `src/py_brave_mcp/display.py`: `VirtualDisplay.start` (argument list includes `"-nolisten", "tcp"`, and `-auth` with a private Xauthority file, mode 0600, holding a random `MIT-MAGIC-COOKIE-1` cookie); module docstring on WSL2 and the abstract socket.
- `src/py_brave_mcp/helpers.py`: `upload_root` (default `~/.local/share/py-brave-mcp/uploads`), `upload_paths`, `_UPLOAD_DENIED`, `screenshot_roots` (`BRAVE_MCP_SCREENSHOT_DIRS`, default `~/.local/share/py-brave-mcp/screenshots`), `_SCREENSHOT_DENIED` (one path-free message), `redact_url`, `_SECRET_PARAM`, `valid_key`.
- `src/py_brave_mcp/server.py`: `build_server` (19 `tool(` registrations, `MCPServer`), `_annotations` (read-only hints), `_Client`, `main` (default branch runs the MCP server over stdio; `--headless`, `--bridge`, `--stop`, `block`/`debug`).
- `src/py_brave_mcp/admin.py`: `main`, `_block`, `_debug`.
- `src/py_brave_mcp/page_scripts.py`: JavaScript copied from the Node source (module docstring).
- Search of `src/` for Brave user-data paths (`BraveSoftware`, `DevToolsActivePort`): no matches. This supports the claim in 3.1 that the Python server never reads your profile directory.
- `tests/test_bridge.py` and `tests/test_server.py`: module docstrings (fakes only; no real Brave).
- `py-brave-mcp/.venv/lib/python3.13/site-packages/playwright/driver/package/lib/coreBundle.js`: `Chromium.defaultArgs` (pushes `--remote-debugging-pipe`); the Selenium-hub path (`--remote-debugging-port=0`) is not used by this server; `BidiChromium.defaultArgs` is a separate class.
- Git history: `git -C py-brave-mcp log`; `git -C py-brave-mcp tag --list` (no tags).
