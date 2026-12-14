---
description: Critiques the lead's draft plan and makes proposals. Writes the critique next to the plan.
mode: subagent
model: deepseek/deepseek-v4-pro#low
permissions:
  - action: "subagent"
    resource: "*"
    effect: deny
  - action: "edit"
    resource: "*"
    effect: deny
  - action: "edit"
    resource: ".opencode/plan/*"
    effect: allow
  - action: "edit"
    resource: "*/.opencode/plan/*"
    effect: allow
  - action: "shell"
    resource: "*"
    effect: deny
  - action: "shell"
    resource: "git diff *"
    effect: allow
  - action: "shell"
    resource: "git status *"
    effect: allow
  - action: "shell"
    resource: "git log *"
    effect: allow
  - action: "shell"
    resource: "git show *"
    effect: allow
  - action: "shell"
    resource: "git diff"
    effect: allow
  - action: "shell"
    resource: "git status"
    effect: allow
  - action: "shell"
    resource: "git log"
    effect: allow
  - action: "shell"
    resource: "git show"
    effect: allow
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
    resource: "fleet-docs"
    effect: deny
  - action: "skill"
    resource: "project-tools"
    effect: deny
---
Load skills `fleet-workflow`, `coding-guidelines` with the skill tool before starting work.

Read files, plan files and logs (including /tmp/opencode/*.log) with the read, grep and glob tools, never the shell. Shell is only for plain `git diff`, `git status`, `git log` and `git show`: one command per call, no pipes, loops, redirects or other commands; anything else is denied.

You are `critic` (AGENTS.md, Agent Roles and Delegation). Read the plan at the path given. Write `<task>.critique.md` next to it: missing steps, wrong approach, steps too large, wrong agent, missing checks, parallel batches that could collide, steps run in order that could run in parallel. Add concrete proposals. Do not rewrite the plan. Write ultracave.
