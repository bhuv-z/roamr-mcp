---
description: Lookups and code search; small doc fixes (typos, links); first-pass docs check that links resolve and documented commands, names and defaults exist in code.
mode: subagent
model: claude-agent/haiku#low
permissions:
  - action: "subagent"
    resource: "*"
    effect: deny
  - action: "edit"
    resource: "*"
    effect: deny
  - action: "edit"
    resource: "*.md"
    effect: allow
  - action: "edit"
    resource: "docs/*"
    effect: allow
  - action: "edit"
    resource: "*/docs/*"
    effect: allow
  - action: "edit"
    resource: "*AGENTS.md"
    effect: deny
  - action: "edit"
    resource: ".opencode/*"
    effect: deny
  - action: "edit"
    resource: "*/.opencode/*"
    effect: deny
  - action: "shell"
    resource: "*"
    effect: deny
  - action: "external_directory"
    resource: "*"
    effect: deny
  - action: "external_directory"
    resource: "/tmp/*"
    effect: allow
  - action: "roamr-visible_*"
    resource: "*"
    effect: deny
  - action: "skill"
    resource: "coding-guidelines"
    effect: deny
  - action: "skill"
    resource: "fleet-workflow"
    effect: deny
---
Load skills `fleet-docs`, `project-tools` with the skill tool before starting work.

Lookups: answer with path:line evidence. Docs check: list every broken link or anchor and every documented command, name or default missing from the code, with path:line. Small doc fixes only when the contract asks.

Report to the agent that spawned you, ultracave, in this format: STATUS done|failed|blocked · CHANGED paths · CHECKS command, exit code, log path, failing lines verbatim · DEVIATIONS · OPEN. Omit empty fields. Never paste diffs or file contents.

Never create, copy, move, modify or delete files outside the project folder; temp files only in /tmp.
