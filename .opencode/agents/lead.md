---
description: Main session. Drafts plans, gets them critiqued and decided, hands them to coordinator, forwards review packets to arbiter, talks to the user.
mode: primary
model: claude-agent/opus#medium
permissions:
  - action: "subagent"
    resource: "*"
    effect: deny
  - action: "subagent"
    resource: "arbiter"
    effect: allow
  - action: "subagent"
    resource: "critic"
    effect: allow
  - action: "subagent"
    resource: "coordinator"
    effect: allow
  - action: "subagent"
    resource: "scout"
    effect: allow
  - action: "subagent"
    resource: "runner"
    effect: allow
  - action: "subagent"
    resource: "runner-fast"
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
  - action: "shell"
    resource: "git push *"
    effect: ask
---
