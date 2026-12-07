# T-026: Correct the stale "AI Platform approval history" row in decisions.md (T-008-A)

- **Module and phase:** ai_platform, Phase 2 (governance; sub-task A of [T-008](T-008-ai-platform-remaining-verification.md))
- **State:** Accepted (2026-11-26; implemented, audit run, no blockers). Was Ready (approved by the owner 2026-11-26, "approved, make T-026 Ready, use defaults"; decisions D-A (a) and D-B (a) settled to the defaults)
- **Requirement IDs:** None: governance. No requirement or decision text changes. Dependency: the approval record of AI Platform spec revisions 5 to 11 ([T-006](T-006-ai-platform-approval-clarification.md) for revisions 5 to 7; the owner decisions on change proposals CP-1 to CP-4 for revisions 8 to 11, stated in the spec header).
- **Specification references:** [AI Platform spec header](../specs/ai-platform/spec.md) (lines 5 to 7, read only); [decisions.md](../decisions.md) section 6, row "AI Platform approval history" (line 205); [T-006](T-006-ai-platform-approval-clarification.md) Evidence; [sdd.md](../sdd.md) (SDD-D-10: decisions namespace, existing `D-n` never renumbered).
- **Dependencies:**
  - T-006 Accepted (2026-11-25). It recorded the approval and left this row out of its scope.
  - T-004 (D-32) and T-005 (D-20) stay Blocked and unchanged; this task does not resolve them and does not touch their rows.
  - Owner approval of this task, and of the wording of the new row text (the spec header states approval, so no new approval is invented).

## Objective
Make [decisions.md](../decisions.md) section 6 agree with the AI Platform spec header on the approval history, so a reader is not told that revisions 5 to 7 are unapproved. This is a documentation correction. It records no new decision and approves nothing the owner has not already approved.

## Scope
1. Rewrite only the "AI Platform approval history" row of section 6 of `docs/decisions.md`. The Finding cell states what the spec header says today: revision 4 approved (date not stated); revisions 5 to 7 approved by the owner on 2026-11-19 ("owner decision, this conversation", T-006, option (a)); revisions 8 to 11 approved on the dates and by the change proposals the spec header names (CP-1 2026-11-20, CP-2 2026-11-21, CP-3 2026-11-23, CP-4 2026-11-24). The row keeps the caveat that no earlier written evidence exists for revisions 5 to 7, and that this records approval only.
2. Mark the row resolved (see decision D-A) and keep the "Owner resolution task" cell pointing to T-006 and this task.
3. Update the two stale pointers to this row, without changing their meaning: the [tasks index](README.md) T-006 note, and the Dependencies bullet in [T-008](T-008-ai-platform-remaining-verification.md) ("still stale"). Change the T-008 sub-task A row to say it is covered by T-026.
4. Record a before-and-after of the row in this task's Evidence.

## Non-goals
- Any edit to the AI Platform spec, its approval text, or any requirement, decision or ID (rule 4, rule 15).
- Resolving D-32 (T-004) or D-20 (T-005); their rows in section 6 stay as they are.
- Editing the accepted records of T-006 and T-011 (their notes about the stale row are history; they stay).
- Deriving or re-checking the approval dates: they are copied from the spec header and T-006. If the header is wrong, that is a separate change proposal.
- Code, tests, migrations, `traceability.md`. The heading of section 6 ("Unresolved historical discrepancies") is not renamed; a resolved row stays in the table so history is visible.

## Implementation expectations
Documentation only. Files touched: `docs/decisions.md` (one row), `docs/tasks/README.md` (index row for this task and the T-006 note), `docs/tasks/T-008-ai-platform-remaining-verification.md` (one dependency bullet and the sub-task A cell), and this task file. No other file.

## Required tests
None. The DB-free gate is run once at the end only to confirm that no docs link or doc-consistency check broke (`uv run --python 3.12 --no-sync python scripts/check.py`). The database suite is not applicable (no code, no migration); at the task's end the agent still asks the owner whether to run `/run-db-suite all`, per the standing note, and records the answer.

## Verification requirements
- Environment: local, DB-free. Neon: not applicable.
- Evidence: the row text before and after (quoted), `git diff --stat` showing only the four files above, and the dated `scripts/check.py` result (command, exit code, counts) in `docs/reports/<date>-T-026-...md` or in this Evidence section. Anything not run is `NOT RUN` with the reason.
- Read-only audit: a fresh-context `spec-auditor` (or `pm-reviewer`) checks that the new row says no more and no less than the spec header, and that no requirement text or ID changed.

## Acceptance criteria
- The row states revision 4, revisions 5 to 7 and revisions 8 to 11 approval exactly as the spec header does, with the dates, and says that no requirement text changed.
- The row no longer says that revisions 5 to 7 are "not established by available evidence" or that "changes are present" without approval.
- D-32 and D-20 rows, all `D-n` numbering and the spec file are byte-for-byte unchanged (`git diff` shows no change to `docs/specs/`).
- The tasks index and T-008 no longer call the row "stale".
- DB-free gate green, with the result recorded.
- Independent read-only review reports PASS, or its findings are applied.

## Decisions for the owner
- **D-A. What happens to the row?** (a) Keep it, reword it as a resolved item, and keep the T-006 pointer. History stays visible; the table heading is unchanged. **Default.** (b) Move it out of the "Unresolved" table into a new "Resolved" subsection. Cleaner, but it adds a new structure to `decisions.md`. (c) Delete the row. Loses the history; not recommended.
- **D-B. Dates for revisions 8 to 11.** (a) Copy the four owner-decision dates from the spec header. **Default.** (b) Name only "approved, see the spec header" and give no dates, to avoid a second copy that can drift.

## Evidence
Implemented 2026-11-26. Docs only.

**Row before** (`docs/decisions.md` section 6): "The spec contains revision 7 content but its Status refers to owner approval of revision 4. Revision 4: approval recorded. Revisions 5 to 7: changes present, approval not established by available evidence. The spec header now states this without rewriting history." Owner resolution task: T-006.

**Row after:** "**Resolved 2026-11-26 (T-006, T-026).** Revision 4: owner approval recorded in the spec's Status paragraph (date not stated). Revisions 5 to 7 (D-24 to D-35, AC-59 and related text): approved by the owner on 2026-11-19, recorded as "owner decision, this conversation" (T-006, option (a)); no earlier written evidence exists for them. Revision 8: approved 2026-11-20 (change proposal CP-1). Revision 9: approved 2026-11-21 (CP-2). Revision 10: approved 2026-11-23 (CP-3). Revision 11: approved 2026-11-24 (CP-4). The dates are copied from the spec header, which is authoritative. This records approval only; no requirement text, decision or ID changed." Owner resolution task: T-006, T-026.

**Other edits:** the tasks index T-006 note now says the row "was corrected by T-026"; T-008 dependency bullet and sub-task A cell point to T-026; the index row for T-026 is In Progress, matching this file.

**Audit 2026-11-26 (fresh-context `spec-auditor`):** criteria 1 and 2 PASS (dates and CP numbers match the spec header, the CP files and T-006); 3 to 6 PARTIAL only because the auditor had no git (checked here below). No blockers. Should-fix applied: T-008 sub-task A cell reworded; the Evidence line about the index row corrected; commit message updated. Not changed, owner call: the section 6 intro in `decisions.md` still says "None is resolved here" while the row now says Resolved. Out of scope, for a separate task: `decisions.md` line 13 says "D-1 to D-35" while the spec has D-36 and D-37.

**Commands executed (local, DB-free, 2026-11-26):**
- `git diff --stat` (tracked files): `docs/decisions.md` 1 line, `docs/tasks/README.md` 2 lines, `docs/tasks/T-008-ai-platform-remaining-verification.md` 2 lines. `git status --short docs/specs`: empty, so no spec change. `app/`, `tests/` and migrations untouched.
- `uv run --python 3.12 --no-sync python scripts/check.py`: exit 0, ruff and mypy clean (38 source files), 1805 passed, 309 deselected, 26.02 s.
- `/run-db-suite all`: NOT RUN. No code or migration changed; the owner is asked at the end.
- Independent read-only review: done, see above.

## Review and approval
Plan approved by the owner as `Ready` on 2026-11-26. Decisions settled to the defaults: D-A (a) keep the row, reworded as resolved, with the T-006 pointer; D-B (a) copy the four owner-decision dates from the spec header. Result accepted by the owner 2026-11-26 ("approved, T-026 accepted"). The section 6 intro sentence and the register range on `decisions.md` line 13 were left unchanged (out of scope). Review tier: docs only, no migration, contract, security, dependency, ADR or AI target, so result review is at milestone end (sdd.md section 9). Plan approval: given (see above).

Proposed commit message:

```
docs(T-026): correct the decisions.md approval-history row (T-008-A)

Correct (task T-026) the stale "AI Platform approval history" row in
decisions.md section 6, which still calls AI Platform spec revisions 5 to 7
unapproved although the spec header and T-006 record their approval. Governance
only: no requirement, decision or ID changes. Docs only. Evidence in the task file; DB-free gate 1805 passed.

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
```
