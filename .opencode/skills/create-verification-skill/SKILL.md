---
name: create-verification-skill
description: Generate a project-owned skill, .opencode/skills/verify-<app>/, that drives the real app the way a user does (web UI, CLI, TUI, service) and captures evidence. Runs through the fleet workflow. Load when the user asks for a verification or control skill, or when a project has no scripted way to prove UI, CLI or service behavior.
---

# Create a verification skill

Every serious project needs a scripted way to drive the real app and prove behavior: launch it, use a feature the way a user would, and capture evidence. This skill produces that as a project-owned skill at `.opencode/skills/verify-<app>/`. `install.py` never overwrites or removes it, because it only manages the skills the kit ships.

The generated skill is for the next agent, not a human. That agent reads it cold, mid-task, and has never seen the app.

This is a normal fleet task: `lead` plans it, and `critic` and `arbiter` review the plan. Suggested split: `scout` answers the interview, a judgment builder (usually `builder-judgment-claude`) writes the skill and its helpers, and a runner (plus `visual` for a UI) proves it.

## 1. Interview the repo, not the user

`scout` answers these from the codebase with path:line evidence. Ask the user only what the code cannot show.

- **Surface:** what does a user actually touch? A web UI, a CLI or TUI, a desktop app, an API, a library? Pick the primary surface and note the rest.
- **Run:** how does the app start locally? Prefer the repo's own dev command (package scripts, Makefile, README). Note ports, env vars, seed data and auth. Check `project-tools` first: it may already list the service commands.
- **Drive:** how can an agent use it programmatically? Existing harnesses first: Playwright or Cypress specs, expect scripts, PTY helpers, endpoints `curl` can call. Then the fleet defaults:
  - Web and Electron UIs: roamr-headless, driven by `visual`. The user must first run `roamr-mcp allow localhost:<port>` themselves; never run it for them.
  - CLI and TUI: a tmux or PTY script.
  - Services: plain HTTP with `curl`.
- **Observe:** what evidence can be captured? Screenshots, terminal transcripts, response bodies, logs, exit codes, database state.
- **Isolate:** can two instances run side by side (ports, data folders, profiles)? If not, the generated skill says so: refusing to drive a shared instance beats corrupting the user's session. Rule 11 applies either way.

If the checkout does not build or start as it is, report that precisely before going on. A skill written against a broken base teaches wrong steps. When an irrelevant missing asset blocks startup, such as a sample config, the generated skill may create it, clearly marked as verification scaffolding, and remove it in cleanup.

## 2. Generate the skill

Write `.opencode/skills/verify-<app>/SKILL.md`. Its frontmatter `name` must be `verify-<app>`: lowercase letters, digits and single hyphens, matching the folder name, or OpenCode will not load it. Its `description` names the app, the surface and when to use it. Ground every section in what the interview found, with no placeholders left:

- **Launch:** the exact command that starts the app for verification, and how to tell it is ready (a log line, a prompt). Launch must reach a usable state from an empty data folder, including migrations and seed data. Ready means usable, not just that a process answers. Include teardown. For a short-lived CLI or TUI there is no server: launch means build once, then start each drive in its own PTY or tmux session.
- **Doctor:** one read-only check that answers "is this instance worth driving?": process up, right build, port owned by this run, auth valid. Agents run it first whenever anything looks off.
- **Drive:** the recipe with real selectors and commands from this repo, not examples. Prefer stable handles (ARIA roles and names, data attributes, prompt strings, route paths) over coordinates and tab order. For a UI, say which steps `visual` does through roamr-headless.
- **Evidence:** what to capture and where: `.opencode/verify/<run-id>/` inside the project, which the fleet's `.gitignore` block keeps out of git. Proof standards:
  - Use the real user path, not internal setters or test-only endpoints.
  - Capture the action and the resulting state, not just the final screen.
  - Check side effects (files written, rows inserted, messages sent) as well as what is visible.
  - Mock only where a production boundary already isolates the external system.
  - When the safe path is a dry run or test mode, observe what it really skips (files, network, git refs) instead of trusting its name.
- **Cleanup:** how to tear down what the run created. Never kill by process name: stop only the PIDs this run started. Cleanup removes instances and scratch state, never the evidence.
- **Helpers:** each helper script lives in the skill folder, runs from the project root, and its exact invocation is in the skill body. Repeated runs go in a script, not a model-driven loop (rule 13). Nothing writes outside the project folder except `/tmp`.

Then add a line to `.opencode/skills/project-tools/SKILL.md` that names `verify-<app>` and its launch, doctor and cleanup commands. Every agent that loads `project-tools` then knows it exists.

## 3. Seed the feature map

Create `.opencode/skills/verify-<app>/features/README.md` plus one file per user-facing feature you can identify. Start with the top 3 to 5, taken from routes, commands, menus or docs. Follow the shape in [`references/feature-map-example/`](references/feature-map-example/): a README index and one file per feature. Each file answers, from the user's point of view: what the feature is, how to reach it, how to drive it, and what observable end state proves it works. The four H2s are `Sub-features`, `How to get to it (user POV)`, `Driving it with <harness>` and `Gotchas`.

If the seed data lacks a precondition that a journey needs, the journey reports a failure and the reason goes in that feature's `Gotchas`. Never weaken the journey to make it pass. The map is the project's maintained verification source: a proof that drives one convenient entry point is incomplete when the map lists others.

## 4. Prove it before handing it over

These are the plan's acceptance checks. A runner, plus `visual` for a UI, follows the generated skill end to end once: launch, doctor, drive one mapped feature, capture evidence, clean up. `coordinator` then confirms the evidence still exists at the named location. A cleanup that deletes the proof fails this step.

After every failed attempt, run the generated cleanup too, so broken attempts do not leave processes and ports behind. A generated skill that was never run is a draft, not a deliverable. If the proof ran in a stand-in for the real target (a container instead of a fresh VM, a local stack instead of a remote one), list every setup step the stand-in did that the target will not. Those steps stay unverified.

## 5. Keep it current

When a plan changes a mapped feature, it includes a step that updates that feature's file and reruns its journey. To widen coverage later, the user asks `lead` to run this skill again on the features not yet mapped.

---

Adapted for opencode-fleet from `create-verification-skill` in [backnotprop/pstack](https://github.com/backnotprop/pstack) at `6bece8d`. Changes: it writes to `.opencode/skills/`, drives web UIs through roamr and `visual`, runs through the fleet workflow, and replaces pstack's `/maintain-verification-skill` with plan steps. MIT licence in `LICENSE`. The feature-map example is unmodified.
