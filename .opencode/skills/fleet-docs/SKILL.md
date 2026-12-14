---
name: Documentation rules
description: Documentation rules and README guidance: what to update, who writes it, how it is checked. Load before writing, fixing or checking docs.
---

# Documentation rules

## Documentation (always up to date)

The docs (README, docs/, SECURITY.md, CONTRIBUTING.md) must always match the current code. A change is not done until the docs reflect it.

- Update the right doc in the same change whenever any of these change: tools or their parameters, CLI commands, environment variables, install or setup steps, configuration examples, security behaviour, or known limits. Reference detail goes in docs/, not the README (see README guidance).
- Every external binary or system package the project needs (e.g. browsers, Xvfb, CLIs called via subprocess) must be listed in the README's requirements with its install command and which feature needs it. Adding such a requirement without that entry means the change is not done.
- `scribe` writes documentation updates; `scout` makes small doc fixes. Its contract gives: the diff or changed files, which doc and sections to update, the facts to state (taken from code, not memory), and sections that must not change.
- `scribe` and `scout` write only documentation files; never code, tests or config.
- `scout` runs a first-pass check of every doc change, then `coordinator` verifies it against the code (rule 5): commands run as written, names and defaults match the source, nothing describes removed behaviour, relative links and anchors resolve. `arbiter` sees the docs diff in the review packet.
- No secrets, tokens or real personal paths in any doc (rule 6 applies; neither `scribe` nor `scout` is local). Use placeholders such as `<owner>`, `<user>`, `<distro>`.

## README guidance

The README is the front page, not the manual. Keep only what a new user needs to decide, install and get a first result.

- First screen: title, a one-sentence pitch saying what it is and who it's for, then install and configure snippets. No wall of prose before the first command.
- Show, don't tell: prefer a short command, config block or example over explanation.
- Keep reference material out: full tool lists, parameters, environment variables, settings and design details go in docs/ and are linked.
- Requirements stay in the README as a compact list: each system package, its install command, and the feature that needs it.
- Known limits: a few short bullets that affect a user's decision; details go in docs/.
- No numbers that go stale (test counts, coverage), no marketing claims nobody has measured, and no badges that don't work for readers (for example CI badges on a private repo).
- Contributor material (development setup, tests, CI, releases) goes in CONTRIBUTING.md; the security model and residual risks go in SECURITY.md. The README links to them.
- License and credits: one line.
- Target length: about 600–800 words. If a section grows past a few lines, move the detail to docs/ and link it.
