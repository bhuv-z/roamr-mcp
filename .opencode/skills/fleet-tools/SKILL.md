---
name: fleet-tools
description: MCP servers every fleet project has (codebase-memory, serena, semgrep, context7, deepwiki, sqz, drawio, shadcn, roamr) and web access. Load before code search, refactors, security scans, library docs, diagrams, browser work or the web.
---

# Fleet tools

Project-specific commands (tests, lint, types, services) are in `project-tools`.

## MCP Server Usage

| Need | Use |
|---|---|
| Architecture, call chains, impact of a change | codebase-memory (run `index_repository` first; re-index after big changes) |
| Exact symbols, references, renames, precise edits | serena (activate the project first) |
| Security scanning | semgrep (always pass a config: `p/default` + `p/owasp-top-ten`, plus each language config `project-tools` lists, e.g. `p/python`. Never `auto`: it fails because metrics are off) |
| Current library/API docs | context7 |
| Questions about public GitHub repos | deepwiki |
| Compressing large output to save context | sqz |
| Diagrams | drawio |
| UI components | shadcn (off unless the project turns it on) |
| Browsing, search, screenshots and UI checks (local apps once the user runs `roamr-mcp allow localhost:<port>`) | roamr-headless; roamr-visible only when the user asks to see the browser |

- Unfamiliar repo: index with codebase-memory before reading files broadly.
- Refactor: check impact with codebase-memory, edit with serena, run tests, then semgrep.
- Using a library: check context7 instead of relying on memory.
- If a needed server is unavailable or disabled, say so. Never silently skip a step, especially the security scan.

## Web access

All routes are allowed: websearch, webfetch, curl/shell, and the Roamr MCP servers. Pick the one that fits the task:
- Plain search or static pages/APIs: websearch, webfetch or curl are fine.
- Pages that need JavaScript, clicks, pagination/"load more", forms, logins, screenshots, or that block plain fetching: use the Roamr MCP.
- If the user asks to open, show or watch a browser: use **roamr-visible** (a Brave window). Otherwise use **roamr-headless**.

Roamr MCP tips: to search, use brave_search (`query`; optional `engine`, default DuckDuckGo, and `maxResults`). Open a result with brave_open, then brave_read. Close tabs when done.

Sources: end every answer that used the web with a `Sources:` line listing every URL the answer relies on, whichever route fetched it.
