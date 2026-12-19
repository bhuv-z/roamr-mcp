---
name: interrogate
description: Adversarial review run by the fleet. Builders on different models try to break a change or design, and only findings that a fresh runner reproduces survive. Reports findings; fixes nothing. Load when the user asks to interrogate, stress test, challenge or tear apart a change or design.
---

# Interrogate

Adversaries try to break a change or a design. A finding survives only when a run proves it. Report the findings. Do not apply fixes.

This is a read-only review, so it skips the planning round (WORKFLOW 1b-1e) and the final `arbiter` review. Everything else in `fleet-workflow` applies.

## 1. Frame (`lead`)

- **Scope:** what the user names. Otherwise, the branch diff from its merge base with the base branch, plus uncommitted changes.
- **Intent:** restate in two to four sentences what the change is for and what problem it solves, from the user's message, the commits and any plan in `.opencode/plan/`. If you cannot state the intent with confidence, ask the user before going on.
- Write both to `.opencode/plan/<task>.interrogate.md`, then hand that path to `coordinator`.

## 2. Fan out (`coordinator`)

Run one parallel batch with one contract per adversary. By default the adversaries are `builder-judgment-claude` and `builder-judgment-gpt`, so two vendors attack the change. Add `visual` when the change has a UI. The user may ask for more or fewer adversaries.

Each contract gives the scope, the intent and this brief:

> Break this change. Prove each finding with a run against the real code, such as a failing test, a repro script, or command output that shows the wrong behavior. For a design or plan, run a prototype or probe the current tree. Report each finding with a title, the exact command, the output it printed, and the output the intent requires. Leave out anything you did not run. That covers style, naming, structure, and risks that need a future change to matter. No findings is a valid result.

Contract rules for adversaries:

- **Files in scope:** only `/tmp/opencode/interrogate/<adversary>/`. Repro scripts and scratch tests go there and run from the project root. Never edit tracked files: the adversaries share one working tree.
- Adversaries that start a server or use a port, browser, display or database run one at a time (rule 11). Give each its own port or data folder where the project allows it.
- Each finding's command must run unchanged from the project root, so a runner can repeat it.

## 3. Verify (`coordinator`)

Give every reported command to a fresh runner, not one an adversary used, and have it rerun the command exactly. Keep a finding when the rerun output shows the failure and the failure breaks the intent. Drop the rest. Merge findings that share a root cause.

Adversaries find different failures, so keep every verified finding, not one adversary's list.

## 4. Report

`coordinator` appends the result to `.opencode/plan/<task>.interrogate.md`. `lead` gives the user:

- **Intent:** the restatement.
- **Findings:** for each verified finding, the command, its output, how it breaks the intent, and which adversaries found it. Say "no verified findings" when none survive.
- **Dropped:** for each adversary, the count of dropped findings and why.

If the user wants fixes, `lead` plans them as a new task through the full workflow. Each finding's command becomes an acceptance check.

---

Adapted for opencode-fleet from `interrogate` in [backnotprop/pstack](https://github.com/backnotprop/pstack) at `6bece8d`. The original runs on pstack's `arena` and `in-your-own-words` skills; this version uses the fleet's agents instead. MIT licence in `LICENSE`.
