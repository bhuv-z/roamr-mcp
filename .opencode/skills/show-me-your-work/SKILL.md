---
name: show-me-your-work
description: Keep a reviewable decision trail for a long or unattended fleet task. One TSV row per decision (what, why, evidence, result), checked against the fleet's own records and reviewed by arbiter. Load when the user asks for a decision log or for work they will review after stepping away.
---

# Show me your work

Keep one canonical log per task: `.opencode/plan/<task>.decisions.tsv`. The fleet's `.gitignore` block keeps it out of git. Commit it (`git add -f`) only when the user asks, or when a reviewer needs the trail to trust the result.

## The format

A TSV file with one row per decision. Cells stay on one line. Evidence is a pointer, not prose.

Columns, in this order (`references/decision-log-template.tsv` holds the header):

- **ts:** ISO 8601 timestamp in UTC.
- **phase:** the plan step or batch, such as `plan`, `batch-2`, `step-4`, `review`.
- **decision:** what was chosen or done, in one line.
- **why:** the reason in plain words. If a principle drove it, say what it means, not just its name.
- **evidence:** a pointer that proves it: a commit SHA, `file:line`, a plan, contract or packet path, or a runner log path. Never a paragraph.
- **result:** the outcome, such as `tests green`, `reverted`, `escalated`, `INCONCLUSIVE`, `open`.

Example:

```
ts	phase	decision	why	evidence	result
2026-05-24T09:02:00Z	plan	split the migration into 4 batches by package	each batch can pass the full suite on its own	.opencode/plan/migrate.md	arbiter approved
2026-05-24T11:15:00Z	step-3	escalated from builder to builder-judgment-gpt	failed verification twice on the same retry bug	/tmp/opencode/step-3.log	passed on next try
2026-05-24T12:30:00Z	batch-2	rejected a builder's report	its screenshots were blank, so checked the files instead	.opencode/verify/run-7/	reverted, contract tightened
```

## Who logs what

Only `lead` and `coordinator` write rows. Builders and runners report DEVIATIONS as usual, and `coordinator` logs the ones that matter.

- `lead`: plan choices, `arbiter` rounds and their decisions, questions put to the user and the answers.
- `coordinator`: forks chosen, verification results that change course, escalations (2e), plan-change requests (2f), batch gate failures (2g), stuck-problem research (2h), and every deviation the packet will list.

Log decision points and checkpoints, not every action. Skip the trivial and self-evident. Write each row the way you would tell a teammate what you did (`principles`: `unslop.md` applies).

Append rows with the helper, run from the project root:

```
bash .opencode/skills/show-me-your-work/scripts/log.sh .opencode/plan/<task>.decisions.tsv <phase> <decision> <why> <evidence> <result>
```

It stamps `ts`, writes the header on first use, strips tabs and newlines, and prefixes any cell that starts with `=`, `+`, `-` or `@` with a single quote, so the file is safe to open in a spreadsheet.

**Resuming:** a new session that picks up a task with an existing log first reads the log's last rows, then writes a row with phase `start`. Its decision names the `ts` range of the rows this session did not write. Use phase `start` for nothing else.

**Evidence that lasts:** runner logs in `/tmp/opencode/` disappear on reboot. If the log will be committed, cite a commit, a plan file or a copy of the log inside the project instead.

## Rules

- Append only. A wrong call gets a new row that supersedes it. Never edit or delete a row.
- Prefer evidence that committed scripts produce over hand-made one-offs (`principles`: `encode-lessons-in-structure.md`).

## Audit before the packet (`coordinator`)

Before writing the review packet, check that the log tells the truth against the fleet's own records: the plan, the contracts, the runner logs, `git log` and the deviations the packet will list.

- Every row maps to a real decision or action.
- Every row's evidence resolves and shows what the row claims.
- Every deviation in the packet has a row. A fork, pivot or abandoned approach that shaped the work but is missing is a gap: add it.

Correct the log, not the story: add a superseding row; never edit or remove one. Then list the log's path in the packet.

## Review by `arbiter`

`lead` tells `arbiter` the packet includes a decision log. `arbiter` works on a different vendor's model from `coordinator`, so this is the cross-model check. It reads the trail with the packet and flags:

- decisions logged with weak or missing evidence;
- verification claimed with no runner log to back it;
- choices that look risky in hindsight: premature, scope-creeping, or covering a symptom;
- gaps the user would miss on a quick skim.

`lead`'s final reply to the user ends with an **Attention** section: first the line `reviewed by arbiter`, then each flag with the rows it points to, or "No flags".

## Reading the trail

Read top to bottom, follow the evidence pointers and spot-check. `column -s$'\t' -t .opencode/plan/<task>.decisions.tsv` renders it in a terminal. GitHub renders a committed TSV as a table.

---

Adapted for opencode-fleet from `show-me-your-work` in [backnotprop/pstack](https://github.com/backnotprop/pstack) at `6bece8d`. The original audits the session transcript, which fleet permissions place out of reach, and reviews through pstack's `poteto-mode`. This version audits the fleet's plan, contracts and logs, and uses `arbiter` as the cross-model reviewer. MIT licence in `LICENSE`.
