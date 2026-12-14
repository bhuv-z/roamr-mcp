---
name: Project tools
description: MCP servers (codebase-memory, serena, semgrep configs, context7, deepwiki, sqz) and web access for this project. Load before using tools for code search, refactors, security scans, library docs or the web.
---

# Project tools

## MCP Server Usage

| Need | Use |
|---|---|
| Architecture, call chains, impact of a change | codebase-memory (run `index_repository` first; re-index after big changes) |
| Exact symbols, references, renames, precise edits | serena (activate the project first) |
| Security scanning | semgrep (always pass a config: `p/default` + `p/owasp-top-ten`, plus `p/python` for Python. Never `auto`: it fails because metrics are off) |
| Current library/API docs | context7 |
| Questions about public GitHub repos | deepwiki |
| Compressing large output to save context | sqz |
| Browser/UI testing | playwright (currently disabled) |
| UI components | shadcn (currently disabled) |

- Unfamiliar repo: index with codebase-memory before reading files broadly.
- Refactor: check impact with codebase-memory, edit with serena, run tests, then semgrep.
- Using a library: check context7 instead of relying on memory.
- If a needed server is unavailable or disabled, say so. Never silently skip a step, especially the security scan.


## Web access

All routes are allowed: websearch, webfetch, curl/shell, and the Roamr MCP servers. Pick the one that fits the task:
- Plain search or static pages/APIs: websearch, webfetch or curl are fine.
- Pages that need JavaScript, clicks, pagination/"load more", forms, logins, screenshots, or that block plain fetching: use the Roamr MCP.
- If the user asks to open, show or watch a browser: use **roamr-visible** (a Brave window). Otherwise use **roamr-headless**.

Roamr MCP tips: there is no search tool. To search, open `https://search.brave.com/search?q=<query>` with brave_open, then brave_read (use controlFilter to find result links). Close tabs when done.

Sources: end every answer that used the web with a `Sources:` line listing every URL the answer relies on, whichever route fetched it.
