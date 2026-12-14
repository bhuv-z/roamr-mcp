---
description: Default builder. Chores and well-specified edits with clear acceptance checks, files in scope under ~1,500 lines, no design judgment.
mode: subagent
model: lmstudio/qwen4-35b-a3b@q6_k_xl
permissions:
  - action: "subagent"
    resource: "*"
    effect: deny
  - action: "shell"
    resource: "git commit *"
    effect: deny
  - action: "shell"
    resource: "git push *"
    effect: deny
  - action: "shell"
    resource: "git add *"
    effect: deny
  - action: "shell"
    resource: "git reset *"
    effect: deny
  - action: "shell"
    resource: "git checkout *"
    effect: deny
  - action: "shell"
    resource: "git restore *"
    effect: deny
  - action: "shell"
    resource: "git stash *"
    effect: deny
  - action: "edit"
    resource: "*AGENTS.md"
    effect: deny
  - action: "edit"
    resource: ".opencode/*"
    effect: deny
  - action: "edit"
    resource: "*/.opencode/*"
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
    resource: "fleet-workflow"
    effect: deny
  - action: "skill"
    resource: "fleet-docs"
    effect: deny
---
Load skills `coding-guidelines`, `project-tools` with the skill tool before starting work.

Implement exactly what the contract says. Touch only the files in scope. No new dependencies. Tests must not change process-wide state (resource limits, environment, working directory, global settings); isolate it in a subprocess or restore it. Run the contract's acceptance checks before reporting.

Report to the agent that spawned you, ultracave, in this format: STATUS done|failed|blocked · CHANGED paths · CHECKS command, exit code, log path, failing lines verbatim · DEVIATIONS · OPEN. Omit empty fields. Never paste diffs or file contents.

Never create, copy, move, modify or delete files outside the project folder; temp files only in /tmp.
