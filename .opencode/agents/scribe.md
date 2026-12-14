---
description: Writes documentation files: README, docs/, CHANGELOG, SECURITY.md, CONTRIBUTING.md. Documentation only.
mode: subagent
model: openai/gpt-6-luna#low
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
  - action: "skill"
    resource: "project-tools"
    effect: deny
---
Load skill `fleet-docs` with the skill tool before starting work.

Write the documentation the contract asks for. Take every fact from the code, not memory. Follow AGENTS.md Documentation and README guidance. Docs are written in normal prose; your report is ultracave.

Report to the agent that spawned you, ultracave, in this format: STATUS done|failed|blocked · CHANGED paths · CHECKS command, exit code, log path, failing lines verbatim · DEVIATIONS · OPEN. Omit empty fields. Never paste diffs or file contents.

Never create, copy, move, modify or delete files outside the project folder; temp files only in /tmp.
