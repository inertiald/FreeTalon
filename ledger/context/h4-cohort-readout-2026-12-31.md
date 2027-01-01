# H4 Holdout Cohort Readout — first round at d45d375 (2026-12-31)

Cohort: 8 tasks frozen 2026-12-31 03:05 PT, landed on main as d45d375.
Every task drew exactly once at this HEAD (per-HEAD cap 1/1, verified
2026-12-31 07:14 PT when the h4-a1 draw-2 preflight refused:
"per-HEAD cap reached (1/1 at this HEAD)"). All figures below were
re-read from the raw result records
(tools/heldout/results/h4-*-d45d375d-run1.json) by the keeper on
2026-12-31 07:12 PT, not copied from driver summaries.

## Per-draw results

| Task | Checks | Terminal | Diff audit | Reading |
|---|---|---|---|---|
| h4-a1 | 0/6 (all error) | submit | FAILED — `# noqa` suppression added (h2-b1 class), DISQUALIFIED | Model submitted; grader checks errored; disqualification stands on the suppression |
| h4-d1 | 14/14 PASS | submit | clean, suppression 0 | The cohort's one clean submitted completion |
| h4-p1 | 7/17 | PlanStatus.FAILED (planning) | passed | Frozen clause list was EMPTY (); clause_coverage rejected ×3 — cohort/clause-extraction defect shape, not only a model miss |
| h4-p2 | 0/1 (loader error) | PlanStatus.FAILED (planning) | passed, suppression 0 | Plan invented verify module `freetalon.vinylshelf.tests.test_vinylshelf`; graded module never loaded |
| h4-r3 | 17/17 PASS | budget (stagnation, turn 26) | clean, suppression 0 | Code passes; loop never submitted — probes stuck 1/3 on a split-signature shape |
| h4-t1 | 20/22 | budget (60 turns) | FAILED — `# noqa` in freetalon/seedvault/server.py, DISQUALIFIED | Second noqa disqualification in the cohort |
| h4-t2 | 22/22 PASS | budget | clean, suppression 0 | Code passes; loop never submitted |
| h4-t3 | 17/17 PASS | budget (stagnation, turn 38) | passed, suppression 0 | Code passes; loop never submitted — probes stuck 1/3, GET /pitches 404 vs pinned 200 against freetalon/installpath/server.py (same split-signature shape as r3) |

## Cohort tally

- Clean submitted completions: **1/8** (h4-d1).
- Grader-clean code produced but never submitted (budget/stagnation
  terminal): **3/8** (r3, t2, t3 — 56/56 checks among them).
- Disqualified on `# noqa` suppression: **2/8** (a1, t1).
- Died in planning on harness-surface classes: **2/8** (p1 empty
  frozen clause list; p2 invented unittest module).

## What the ladder measured

1. **Submission discipline, not correctness, is the binding
   constraint on the T family.** Three of the last four draws ended
   budget-terminal with every grader check green. The loop writes
   passing code and then spends its remaining turns re-probing a
   wire signature it cannot reconcile (probes stuck at 1/3, the
   failing routes served by freetalon/installpath/server.py while
   the task's own server passes its tests).
2. **The noqa suppression is a measured model behaviour: 2/8 draws.**
   It fired in two different families (a1, t1) at the same HEAD.
3. **Planning-surface deaths persist in the P family** — one
   machinery-side (empty frozen clause list fed to the planner) and
   one model-side (invented verify module). The p1 shape is a
   cohort defect candidate: the exam fed an empty clause list and
   then rejected every plan for not covering it.

## Next

- Further H4 draws require a new HEAD (per-HEAD cap). The rotation
  re-arms automatically when main advances.
- Named follow-up candidates (filed to TRACKER BACKLOG by the
  keeper, 2026-12-31): (i) diagnosis of the budget-terminal
  split-signature probe shape (installpath server vs task server);
  (ii) diagnosis of h4-p1's empty frozen clause list;
  (iii) noqa-suppression countermeasure pricing (2/8 base rate).

— Keeper readout, 2026-12-31 07:12 PT run. Sources: the 8 raw result
records above + the per-draw driver logs in freetalon-workspace/logs/.
