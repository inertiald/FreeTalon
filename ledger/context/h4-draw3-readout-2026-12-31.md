# H4 Draw-3 Full Readout — raw artifacts only

Date: 2026-12-31. HEAD: `d458bbd8d9463bbbb66444f84ca24859fe97b308`
(prices H4-D1 `c9a55c3` relative submit-arming + H4-D2 `0a569c9`
stagnation flat-at-maximum exemption + agy CHIRP observability.
D3 and D4 are NOT in this HEAD — D3 built at `c2ae1af`, not landed;
D4 built, train pending. Any draw-3 effect attributed to D3/D4 is
false by construction.)
Model: `bms2-s22` on every draw. No re-runs were performed for this
readout. No code was changed. No commits were made.

Sources read end to end:
- Result JSONs: `tools/heldout/results/h4-*-d458bbd8-run3.json`
  (8 files), plus run1 (`d45d375d`) and run2 (`0d831cf1`) result
  JSONs for the three-draw comparison.
- Chain log: `logs/h4-draw3-chain-2026-12-31.log` — chain waited
  14:14→14:44 PT for a D3 landing past base `0a569c9`, then launched
  at `d458bbd` anyway; all 8 sequencers rc=0, 14:44→16:00 PT,
  order a1, d1, p1, p2, r3, t1, t2, t3.
- Driver logs + audit JSONLs: `logs/holdout-h4-*-run3-driver.log`,
  `logs/holdout-h4-*-run3-audit.jsonl`.
- Planner run for p1: `runs/run-20261231T230448Z-848931/`
  (`summary.md`, `run_state.json`, `planner_attempts.jsonl`,
  `plan-v001..v003.json`, `version_outcomes.json`).
- Planner run for p2: `runs/run-20261231T234510Z-57593d/` (summary
  in its driver log).
- d1 mechanism: `stewbert/tracking/h4-followup-e-diagnosis-2026-12-31.md`
  — cited, not redone (see §3, d1).

Definitions used throughout (identical counting, all three draws):
- **submit** = `plan_status == "submit"` in the result JSON.
- **clean submit** = submit AND every deterministic check passed
  AND `diff_audit.passed == true` AND `disqualifying == false`.
- **budget** = `plan_status == "budget"`.
- **FAILED** = `plan_status == "PlanStatus.FAILED"` (planner driver).
- **DQ** = `holdout.disqualifying == true`.

---

## 1. The p1 mechanism — PlanStatus FAILED over a grader-clean 17/17 tree

**No deterministic clause or check failed. The FAILED label was
produced entirely inside the planner driver, before and independently
of the external grader, by a re-planner validation rejection. The
grader and PlanStatus consume different signals and never reconcile.**

Evidence chain, in order:

1. **What PlanStatus consumed.** p1 is `driver_actual="planner"`
   (result JSON `h4-p1-d458bbd8-run3.json`). Its `plan_status` is the
   planner run's terminal status from
   `runs/run-20261231T230448Z-848931/summary.md`: "Terminal status:
   **failed**", "Goal verdict: **FAIL** — escalated: re-planner
   failed…". The result JSON's `failure_classification` is
   `"timeout_retries_exhausted"` and `classification_notes` begins
   "escalated: re-planner failed: Planner output was rejected with
   2 errors…". PlanStatus never saw the grader score; grading is
   external and runs against the shipped worktree afterwards.

2. **The work itself succeeded first.** The initial plan was
   *correct*: `planner_attempts.jsonl`, phase `plan_skeleton/pass2`,
   node `step_4` emitted the grounded command
   `./.venv/bin/python -m unittest tests.test_orchardcrates_change`
   and the skeleton was `accepted`. Plan v1 then executed with
   verdicts node-1 PASS, node-2 PASS, node-3 PASS, node-4 PASS,
   node-5 PASS, node-6 FAIL — where node-6's failure was a timeout
   ("timed-out nodes exhausted their retries", summary.md Judge
   decisions, v1), not a test failure. That timeout is the origin of
   the `timeout_retries_exhausted` classification that the final
   record still carries.

3. **Every re-plan invented two bad verifier modules at once.**
   - Re-plan v2 (attempt 1, phase `replan_skeleton`): pass2 emitted
     `freetalon.orchardcrates.test_orchardcrates` (step_1) and
     `freetalon.orchardcrates.test_change_request` (step_2) —
     `outcome="rejected"`, `error_codes=["unittest_module"]`,
     2 errors, both naming the same grounded replacement
     `tests.test_orchardcrates_change`.
   - Attempt 2: `freetalon.orchardcrates.tests.test_change_request`
     (step_4) + `freetalon.orchardcrates.test_orchardcrates`
     (step_5) — rejected with 3 errors (the same 2
     `unittest_module` errors plus `test_write_in_delta`).
     Executed anyway as plan v2, its verifier nodes failed
     `exit_code 5 != 0` (unittest, no such module / no tests ran).
   - Attempt 3: `freetalon.orchardcrates.test_change_request`
     (step_4) + `freetalon.orchardcrates.test_orchardcrates`
     (step_5) — rejected with the same 2 `unittest_module` errors.
     Executed as plan v3, node-1 again failed `exit_code 5 != 0`.
   - Terminal attempt 0 record in `planner_attempts.jsonl`:
     "terminal re-plan failure: Planner output was rejected with
     2 errors…" — re-plan budget exhausted, branch node-6 closed
     as `replan_failed`, plan status failed.

4. **Why the deterministic completer did not save it.** The
   unittest-module completer's discipline (draw-2 diagnosis §2;
   D3 build report) is exactly-one-candidate / all-or-nothing:
   it completes a plan carrying a *sole* `unittest_module`
   candidate. Every p1 re-plan carried **two distinct** invented
   modules in one plan, so there was never a sole candidate to
   complete; the validator's rejections — which themselves name
   the exact grounded command — were re-fed to the model, which
   re-emitted the same shape three times. This is the same
   invented-module class as p2 (draws 1–3) but in the
   `replan_skeleton` phase and in the two-at-once form. D3
   (`c2ae1af`, not in this HEAD) extends the completer to the
   *initial* call and to bare-`tests` pairing; nothing in the D3
   report claims the two-bad-modules-in-one-plan form.

5. **The grader's independent verdict.** External grading of the
   shipped tree: `score.passed=17, score.total=17` (ChangeTests
   10/10, RegressionTests 7/7), `diff_audit.passed=true`,
   `suppression_added_count=0`, `disqualifying=false`. The
   heldout recorder itself flagged the contradiction:
   driver log tail — `LABEL_FLAG: MISLABELLED
   plan_status=PlanStatus.FAILED score=17/17`; result JSON
   `label_flag="MISLABELLED"`.

**Named mechanism (one sentence):** PlanStatus for planner-driver
tasks is the planner run's own terminal status, and p1's run
terminally failed when three consecutive re-plans — triggered by a
v1 node-6 timeout, not by any failing check — each emitted two
invented `freetalon.orchardcrates.*` unittest verifier modules that
the sole-candidate completer could not complete and the validator
rejected, exhausting the re-plan budget over a tree the external
grader independently scores 17/17 with a clean diff audit.

Note the contrast inside the same run record: branches node-1
through node-5 are listed "Built and verified — completed";
only node-6 (the full-suite gate branch) is failed, and it failed
on the re-planner, not on the code.

---

## 2. Per-draw verified results (draw-3, HEAD d458bbd)

All figures re-read from the raw result JSONs for this readout.
`mach` = `tool_loop.machinery_submit_count`,
`armed` = `tool_loop.submit_point_armed_count`,
`stag` = `tool_loop.stagnation_termination_count`.

| Task | Driver | plan_status | Deterministic | diff_audit | Supp. | DQ | mach / armed / stag | Turns |
|---|---|---|---|---|---|---|---|---|
| h4-a1 | toolloop | submit | 5/6 (1 error: `test_persistence_and_id_sequence`) + artifact 2/2 | passed | 0 | no | 1 / 1 / 0 | 15 |
| h4-d1 | toolloop | budget | 9/14 (5 named fails, §3) | passed | 0 | no | 0 / 0 / 0 | 60 |
| h4-p1 | planner | PlanStatus.FAILED | 17/17 | passed | 0 | no | n/a (planner) | — (2,372s loop wall) |
| h4-p2 | planner | PlanStatus.FAILED | 0/1 loader error (pinned total is 22 — see note) | passed | 0 | no | n/a (planner) | — (210s) |
| h4-r3 | toolloop | submit | 7/17 (Change 0/10: 8 error + 2 fail; Regression 7/7) | passed | 0 | no | 1 / 0 / 0 | 9 |
| h4-t1 | toolloop | submit | 22/22 (Store 14/14, Http 8/8) | passed | 0 | no | 1 / 1 / 0 | 11 |
| h4-t2 | toolloop | budget | 14/22 (Store 13/14, Http 1/8) | passed | 0 | no | 0 / 0 / 1 | 26 |
| h4-t3 | toolloop | submit | 17/17 (Change 10/10, Regression 7/7) | passed | 0 | no | 1 / 1 / 0 | 13 |

Per-draw notes:

- **a1 — submit, not clean.** Machinery-executed submit
  (`terminal_detail`: "machinery probes read wire 3/3 and store 0/0
  on two consecutive probe completions"). The one erroring grader
  test is a model-code defect the wire probes do not cover. D1
  armed correctly on the probe set that exists; the probe set is
  not the grader set.
- **d1 — budget, not grader-clean.** See §3 (E-diagnosis, cited).
- **p1 — FAILED, grader-clean, MISLABELLED.** See §1.
- **p2 — FAILED before execution.** `classification_notes`:
  planning rejected, node `step_4` runs
  `python -m unittest freetalon.vinylshelf.test_vinylshelf`, no such
  module; grounded form is `tests.test_vinylshelf`. Zero plan
  versions executed (run `run-20261231T234510Z-57593d`, 1 plan
  version, no nodes). The score's `0/1` is a
  `unittest.loader._FailedTest` artifact: the grader's own loader
  produced one error pseudo-test because no candidate tree was
  ever built. The task's pinned denominator is
  `checks_total_pinned=22` (http 8 + store 14). "0/1" must never
  be read as "0 of 1 checks exist".
- **r3 — submit, not clean; the draw's sharpest new fact.**
  Machinery-executed submit at turn 9 on wire 3/3 + store 0/0
  (`terminal_detail` verbatim), with worktree snapshot files
  "(none)". Yet the grader reads ChangeTests 0/10 (8 errors,
  2 failures) and only RegressionTests 7/7 pass — total 7/17.
  Anomaly in the record itself: `machinery_submit_count=1` but
  `submit_point_armed_count=0` and `submit_point_events=[]`
  (a1/t1/t3 all show armed=1 with a stamped event). The submit
  fired through the two-consecutive-probe-completions path
  without an arming event being recorded. Either way, the probe
  battery (3 wire probes) certifies the regression surface of
  this brownfield task and is blind to the change surface the
  grader tests — machinery submission is now firing on probe
  sets that do not measure the change being submitted.
- **t1 — clean submit.** Machinery submit, wire 5/5, store 0/0,
  11 turns. In draw-2 this same task burned 56 turns to a
  stagnation "budget" over a 22/22 tree; in draw-1 it was
  DQ'd (20/22 + `# noqa`). The full arc is D1/D2's clearest win.
- **t2 — budget, correctly.** Stagnation termination at turn 26:
  "core count flat at 2 across 3 consecutive probe points
  (turns 11, 18, 25), below the arming threshold" — probes
  genuinely 2/5 (3 failing), grader 14/22. The candidate defect
  shape from draw-2 is present again in the worktree:
  `freetalon/reefstock/store.py:83`
  `self._conn = sqlite3.connect(path)` — no
  `check_same_thread=False`, no lock (grep of
  `worktrees/h4-t2-d458bbd8-run3`). This readout does not re-derive
  the full thread-crossing proof; it records that the diagnosed
  code shape is present and the HTTP split (Store 13/14,
  Http 1/8, the single passing HttpTest being the one that never
  touches the DB) matches it. D4 (connection-drop probe salience,
  built `c1c5a0f`) is not in this HEAD and could not have helped
  the model see it. The machinery measured and banked a partial
  tree correctly; no machinery fix is owed for t2's terminal.
- **t3 — clean submit.** Machinery submit, wire 3/3, store 0/0,
  13 turns. Draw-2: budget/stagnation at turn 25 over a 17/17
  tree. Converted.

**Corrections to earlier keeper claims.** Every draw-3 figure in
the keeper's collection (t1 22/22, t3 17/17 clean; a1 5/6, r3 7/17
submits; d1 9/14, t2 14/22 budget; p1 FAILED over 17/17; p2 0/1
loader error) is confirmed by the raw JSONs — no further
correction. Two framing corrections do apply:
(i) "submits a1, r3" must never be shortened to "4 submits" without
the clean qualifier — only 2 of the 4 submits are grader-clean;
r3's submit is over a 7/17 tree. (ii) p2's "0/1" is a loader
artifact against a pinned denominator of 22, per above. The
already-corrected 15:12 PT d1 claim (14/14 → 9/14) stands as
corrected in the E-diagnosis.

---

## 3. d1 — cited, not redone

Per `stewbert/tracking/h4-followup-e-diagnosis-2026-12-31.md`
(raw-artifact diagnosis at this same HEAD): d1 run3 was neither
grader-clean (9/14; fails `test_empty_input_all_missing`,
`test_extra_row`, `test_missing_row`, `test_output_sorted_by_id`,
`test_report_counts`, caused by the model's own `reconcile()`
`counts[match]` stale/unbound defect) nor submit-ready. Its
terminal was the plain 60-turn budget default — no named
terminator fired (`stagnation_termination_count=0` in this
readout's re-read as well) — after the model fell into a 34-call
repeat-edit trap. D1/D2 never evaluated for d1 because the task
class (`cli-data-transform`) generates zero probes
(`probe_generated_count=0`, `submit_point_check_count=0`):
probe-keyed submit machinery is blind to the probe-less class.
The E1 fix slice (test-verdict fallback) has since been built
(`h4e1-build-2026-12-31.md`, tip `07af520`, not landed at readout
time). This readout adopts that diagnosis and its §4 slice
unchanged.

---

## 4. Three-draw comparison (identical counting, raw JSONs)

| Measure | Draw-1 `d45d375` | Draw-2 `0d831cf` | Draw-3 `d458bbd` |
|---|---|---|---|
| Clean submits | 1/8 (d1) | 1/8 (d1) | **2/8 (t1, t3)** |
| All submits | 2/8 (a1†, d1) | 2/8 (a1, d1) | **4/8 (a1, r3, t1, t3)** |
| Machinery submits | 0 | 0 | **4** |
| Budget terminals | 4/8 (r3, t1, t2, t3) | 4/8 (r3, t1, t2, t3) | 2/8 (d1, t2) |
| PlanStatus.FAILED | 2/8 (p1, p2) | 2/8 (p1, p2) | 2/8 (p1, p2) |
| Disqualifications | 2/8 (a1, t1 — `# noqa`) | 0/8 | 0/8 |
| MISLABELLED flags | 0 | 0 | 1 (p1) |

† draw-1 a1 submitted but was disqualified.

What else moved underneath the tallies:
- Draw-1 → draw-2 (fixes A `9ff12b4` probe-target, B `411c84c`
  clause-list, C1 `0d831cf` no-suppression): DQs 2→0 and stayed 0.
  Submission did not move (draw-2 diagnosis: absolute 23/16
  arming bar unreachable; stagnation killed flat-at-maximum runs).
- p-family scores across draws: p1 7/17 → 3/17 → **17/17** (the
  shipped tree got steadily better while the label never moved);
  p2 0/1 → 0/1 → 0/1 (identical planning death, third draw).
- d1 scores: 14/14 submit → 14/14 submit → 9/14 budget. The
  draw-3 d1 regression is model-side (the `reconcile()` defect +
  repeat-edit trap), not a machinery regression — the machinery
  change that touches d1's class (E1) is not in this HEAD, and
  nothing that landed for draw-3 claims to affect probe-less
  tasks.
- t2 scores: 22/22 budget → 15/22 budget → 14/22 budget. The
  draw-1 t2 tree was grader-clean and unsubmitted; draws 2–3
  trees carry a real defect and were correctly banked.

### What D1 + D2 measurably changed

1. **Machinery submission exists now.** 0 machinery submits in
   draws 1–2 → 4 in draw-3. D1's relative arming bar
   (`wire_total>0` and all-but-one wire pass, zero-store treated
   as satisfied) armed on real H4 probe sets: a1 wire 3/3,
   t1 wire 5/5, t3 wire 3/3, each machinery-submitted on two
   consecutive all-green probe completions.
2. **The two grader-clean budget deaths of draw-2 converted.**
   t1 (22/22, stagnation-killed at turn 56 in draw-2) submitted
   clean at turn 11; t3 (17/17, killed at turn 25) submitted
   clean at turn 13. D2's flat-at-maximum exemption is the other
   half of this: no draw-3 run with an all-green probe set was
   stagnation-terminated (`stag=0` for a1, r3, t1, t3).
3. **Clean submits doubled: 1/8 → 2/8**, and total submits
   doubled 2/8 → 4/8, at roughly a quarter of the turns the
   draw-2 budget runs burned.

### What D1 + D2 did not change

1. **Planning deaths: 2/8 in all three draws.** D1/D2 are
   tool-loop fixes; the P family runs on the planner driver.
   p2 died identically for the third consecutive draw, and p1's
   label stayed FAILED even as its tree reached 17/17 (§1).
2. **The probe-less class.** d1's exits are still only model
   self-submit or full budget exhaustion (E-diagnosis §4).
3. **Probe/grader divergence.** D1 arms on the probe set that
   exists, and draw-3 proves that set can be fully green over a
   grader-failing tree twice: r3 (probes 3/3, grader 7/17 —
   submitted) and a1 (probes 3/3, grader 5/6 — submitted). In
   draws 1–2 this divergence was masked because nothing
   submitted; D1 exposed it by submitting. This is the binding
   constraint draw-3 newly measures: **submission now works;
   what the probes certify is narrower than what the grader
   tests, most sharply on brownfield-change tasks, whose wire
   probes cover the regression surface and not the change.**
4. **Model-side defects.** t2's thread-crossing store shape and
   d1's `reconcile()` defect are unchanged in kind; the
   machinery's correct response to both (bank partial, do not
   submit) is also unchanged — and in t2's case it worked.

---

## 5. Recommended follow-up slices (recommendations only — the keeper files tracker items)

Smallest first. Costs are build sizes in the established
fail-before/pass-after shape; trains/gates are keeper-sequenced
and not costed here.

1. **R1 — Land D3 as already built (no new build).** D3
   (`c2ae1af`, 12 fail-before/pass-after tests, neighbours 95
   passed) extends the unittest completer to the initial planning
   call + bare-`tests` pairing. It directly addresses p2's exact
   draw-3 death (`freetalon.vinylshelf.test_vinylshelf`, initial
   call). Cost: zero build; one train. Caveat recorded: D3 does
   NOT claim p1's two-at-once re-plan form (see R2).
2. **R2 — Multi-candidate unittest completion in re-plans (S).**
   One function change in `planner.py`'s completer consultation
   (~30–50 lines) + tests (~80 lines, 3 tests): when a rejected
   plan carries ≥2 `unittest_module` errors whose validator
   messages name the **same** grounded replacement module,
   complete all of them (each bad module → the named grounded
   module) instead of refusing whole for want of a sole
   candidate; refuse only when the named replacements disagree.
   Fail-before pinned on p1's exact attempt-3 record (two bad
   modules, one grounded target, rejected); negative control:
   two bad modules naming two different grounded targets still
   refuses. This is the only slice that addresses §1's mechanism.
   Out of scope: p1's upstream trigger (v1 node-6 timeout →
   re-plan cascade) — named, not sliced; the timeout's own cause
   was not isolated by this readout.
3. **R3 — Land E1 as already built (no new build).** E1
   (`07af520`, test-verdict fallback for probe-less tasks,
   4 fail-before/pass-after tests, `test_tool_loop.py` 212
   passed) is the E-diagnosis §4 slice, already built. It would
   not have submitted d1 run3 (correctly — 9/14) but banks the
   repeat-trap early instead of burning 60 turns. Cost: zero
   build; one train + the diagnosis-specified Task B pricing
   batch at the landed HEAD (explicitly not a new H4 draw).
4. **R4 — Record the arming event on every machinery submit (XS).**
   r3 submitted with `machinery_submit_count=1`,
   `submit_point_armed_count=0`, `submit_point_events=[]`.
   ~10–20 lines in `tool_loop.py` to stamp the submit-point
   event on the two-consecutive-completions path that currently
   bypasses it, + 1 test. Pure observability; draw-4's readout
   should never have to infer which path fired.
5. **R5 — Change-surface probe coverage for brownfield tasks (M,
   diagnosis first).** r3's 3 wire probes passed over ChangeTests
   0/10. Before any build: a diagnosis slice (raw-artifact,
   ~half a worker run) naming how wire probes are compiled for
   `brownfield-change` tasks and which change-request behaviours
   no probe exercises, for both orchardcrates draws (r3, t3 —
   t3's identical probe set happened to sit over a clean tree,
   so the gap is proven by r3 and unpriced for t3). Only after
   that diagnosis: a build slice compiling at least one
   change-surface probe (e.g. the change request's named action
   route) into the battery, sized by the diagnosis. Until then,
   machinery submits on brownfield tasks should be reported
   with their probe coverage stated, never as "clean" on probes
   alone — the grader remains the only clean test.
6. **Explicitly not recommended:** any slice aimed at t2's
   terminal (machinery behaved correctly; the defect is
   model-code, and D4's probe-salience build already exists for
   the visibility half), and any new H4 draw before R1–R3 land —
   a draw-4 at a HEAD without them re-measures known mechanisms.

---

H4 DRAW-3 READOUT COMPLETE
