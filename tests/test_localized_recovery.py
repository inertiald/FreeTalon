"""Localized recovery slice (2026-12-18, consultation 2026-12-17).

Named shapes, from the recorded batches that motivated the
consultation:

  * the fc338e1 Task B batch (0/6, 102/102): runs oscillated
    between rejection A = (clause_coverage, verify_command) and
    rejection B = (verify_command) -- the pair the #184 P3 test
    file already encodes as signatures;
  * verification run 4 at 5d2ec08 (#160 F4's record): a
    scoped_edit / clause_coverage A/B/A/B/A alternation that
    burned the whole per-call budget without merging the halves;
  * the 4744a7e batch (0/6, 92/102): clause_coverage /
    verify_command oscillation until retries exhausted;
  * r2-01 (#92's record): clause defects C01-verifies ->
    C09-implements -> C01-verifies -- DIFFERENT defects each
    round are iteration, not repetition, and must get a first
    sighting's localized repair each.

The slice: freetalon/orchestrator/localized_recovery.py --
RecoveryLedger (first sight -> localized repair; repeat or
A/B/A/B completion -> policy switch with both constraints
presented jointly; a signature returning after its switch ->
blocked), partition_locked / apply_delta (locked prefix +
deterministic minimal-delta application), and the flag-gated
wiring in planner._call_llm_with_repair
(FREETALON_LOCALIZED_RECOVERY_ENABLED, default off).
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.localized_recovery import (
    ACTION_BLOCKED,
    ACTION_LOCALIZED_REPAIR,
    ACTION_POLICY_SWITCH,
    LOCALIZED_RECOVERY_ENABLED_ENV,
    LocalizedRecoveryBlockedError,
    RecoveryLedger,
    apply_delta,
    joint_constraint_block,
    localized_recovery_enabled,
    partition_locked,
    signature_key,
)
from freetalon.orchestrator import loop as loop_module
from freetalon.orchestrator.models import PlanStatus, TaskIntent
from freetalon.orchestrator.stagnation import (
    RunStagnationBudget,
    run_stagnation_scope,
)

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

# The fc338e1 oscillation pair, as rejection signatures (the
# same shapes test_sweep_p3_run_stagnation.py encodes).
SIG_A = frozenset(
    {
        ("clause_coverage", None, "clause:C04:verifies"),
        ("verify_command", "step_1", "verify-payload"),
    }
)
SIG_B = frozenset({("verify_command", "step_1", "verify-payload")})

# The 5d2ec08 run-4 pair (#160 F4's record).
SIG_SCOPED = frozenset({("scoped_edit", "step_1", "p1")})
SIG_CLAUSE = frozenset(
    {("clause_coverage", None, "clause:C09:implements")}
)


class TestFlag(unittest.TestCase):
    def test_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
            self.assertFalse(localized_recovery_enabled())

    def test_truthy_on(self):
        for value in ("1", "true", "YES", "on"):
            with mock.patch.dict(
                os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: value}
            ):
                self.assertTrue(localized_recovery_enabled())

    def test_non_truthy_off(self):
        with mock.patch.dict(
            os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "0"}
        ):
            self.assertFalse(localized_recovery_enabled())


class TestLedgerPolicy(unittest.TestCase):
    def test_first_sight_is_localized_repair(self):
        ledger = RecoveryLedger()
        decision = ledger.observe(SIG_A)
        self.assertEqual(decision.action, ACTION_LOCALIZED_REPAIR)
        self.assertEqual(decision.occurrence, 1)

    def test_distinct_defects_each_get_a_first_sighting(self):
        # r2-01: C01 verifies -> C09 implements are different
        # defects; neither is a repeat of the other.
        ledger = RecoveryLedger()
        c01 = frozenset(
            {("clause_coverage", None, "clause:C01:verifies")}
        )
        c09 = frozenset(
            {("clause_coverage", None, "clause:C09:implements")}
        )
        self.assertEqual(
            ledger.observe(c01).action, ACTION_LOCALIZED_REPAIR
        )
        self.assertEqual(
            ledger.observe(c09).action, ACTION_LOCALIZED_REPAIR
        )

    def test_plain_repeat_switches_then_blocks(self):
        ledger = RecoveryLedger()
        self.assertEqual(
            ledger.observe(SIG_B).action, ACTION_LOCALIZED_REPAIR
        )
        decision = ledger.observe(SIG_B)
        self.assertEqual(decision.action, ACTION_POLICY_SWITCH)
        self.assertEqual(decision.joint_codes, ("verify_command",))
        self.assertEqual(
            ledger.observe(SIG_B).action, ACTION_BLOCKED
        )

    def test_fc338e1_pair_joint_switch_then_blocked(self):
        ledger = RecoveryLedger()
        actions = [
            ledger.observe(sig).action
            for sig in (SIG_A, SIG_B, SIG_A, SIG_B)
        ]
        self.assertEqual(actions[0], ACTION_LOCALIZED_REPAIR)
        self.assertEqual(actions[1], ACTION_LOCALIZED_REPAIR)
        # The fourth observation completes A/B/A/B: the policy
        # switch presents BOTH signatures' constraints jointly.
        decision = ledger.observe(SIG_A)
        self.assertEqual(decision.action, ACTION_BLOCKED)

    def test_fc338e1_joint_codes_cover_both_signatures(self):
        ledger = RecoveryLedger()
        decision = None
        for sig in (SIG_A, SIG_B, SIG_A, SIG_B):
            decision = ledger.observe(sig)
        self.assertEqual(decision.action, ACTION_POLICY_SWITCH)
        self.assertEqual(
            set(decision.joint_codes),
            {"clause_coverage", "verify_command"},
        )

    def test_5d2ec08_alternation_blocked_after_switch(self):
        ledger = RecoveryLedger()
        seq = (SIG_SCOPED, SIG_CLAUSE, SIG_SCOPED, SIG_CLAUSE)
        actions = [ledger.observe(sig).action for sig in seq]
        self.assertEqual(actions[-1], ACTION_POLICY_SWITCH)
        self.assertEqual(
            ledger.observe(SIG_SCOPED).action, ACTION_BLOCKED
        )

    def test_new_signature_after_switch_is_a_fresh_repair(self):
        ledger = RecoveryLedger()
        ledger.observe(SIG_B)
        ledger.observe(SIG_B)  # policy switch for SIG_B
        fresh = frozenset({("command", "step_5", "other-payload")})
        self.assertEqual(
            ledger.observe(fresh).action, ACTION_LOCALIZED_REPAIR
        )

    def test_joint_block_names_both_constraints(self):
        ledger = RecoveryLedger()
        decision = None
        for sig in (SIG_A, SIG_B, SIG_A, SIG_B):
            decision = ledger.observe(sig)
        block = joint_constraint_block(decision)
        self.assertIn("clause_coverage", block)
        self.assertIn("verify_command", block)
        self.assertIn("POLICY SWITCH", block)
        self.assertIn("MINIMAL", block)

    def test_signature_key_is_order_insensitive(self):
        shuffled = frozenset(reversed(sorted(SIG_A)))
        self.assertEqual(signature_key(SIG_A), signature_key(shuffled))
        self.assertNotEqual(signature_key(SIG_A), signature_key(SIG_B))


def _node(node_id, command):
    return {
        "id": node_id,
        "assigned_claw": "bash",
        "inputs": {"command": command},
    }


class TestLockedPrefixDelta(unittest.TestCase):
    def setUp(self):
        self.nodes = [
            _node("step_1", "true"),
            _node("step_2", "make build"),
            _node("step_3", "make test"),
        ]

    def test_partition_locked_splits_by_rejection(self):
        locked, frontier = partition_locked(self.nodes, ["step_2"])
        self.assertEqual([n["id"] for n in locked], ["step_1", "step_3"])
        self.assertEqual([n["id"] for n in frontier], ["step_2"])

    def test_delta_replaces_frontier_in_place(self):
        merged, violations = apply_delta(
            self.nodes, ["step_2"], [_node("step_2", "make build-v2")]
        )
        self.assertEqual(violations, [])
        self.assertEqual(
            [n["id"] for n in merged], ["step_1", "step_2", "step_3"]
        )
        self.assertEqual(merged[1]["inputs"]["command"], "make build-v2")

    def test_unmentioned_frontier_node_stands(self):
        nodes = self.nodes + [_node("step_4", "make lint")]
        merged, violations = apply_delta(
            nodes, ["step_2", "step_4"], [_node("step_2", "make v2")]
        )
        self.assertEqual(violations, [])
        self.assertEqual(merged[3]["inputs"]["command"], "make lint")

    def test_new_node_appends(self):
        merged, violations = apply_delta(
            self.nodes, ["step_2"], [_node("step_9", "make docs")]
        )
        self.assertEqual(violations, [])
        self.assertEqual(merged[-1]["id"], "step_9")

    def test_locked_restatement_is_a_noop(self):
        merged, violations = apply_delta(
            self.nodes, ["step_2"], [_node("step_1", "true")]
        )
        self.assertEqual(violations, [])
        self.assertEqual(merged[0]["inputs"]["command"], "true")

    def test_locked_mutation_refused_whole(self):
        merged, violations = apply_delta(
            self.nodes,
            ["step_2"],
            [_node("step_2", "make v2"), _node("step_1", "rm -rf /")],
        )
        self.assertIsNone(merged)
        self.assertEqual(violations, ["locked_node_mutation:step_1"])


# ── planner wiring (flag-gated) ────────────────────────────────────

GLUED_A = "python3-munittestdiscover-s/tests_alpha"
GLUED_B = "python3-munittestdiscover-s/tests_beta"


def _bash_dag(command, node_id="step_5"):
    return json.dumps(
        {
            "nodes": [
                {
                    "id": node_id,
                    "objective": f"Step {node_id}",
                    "depends_on": [],
                    "assigned_claw": "bash",
                    "inputs": {"command": command},
                    "outputs": [],
                    "acceptance": ["The step's effect holds."],
                    "criteria": [{"type": "exit_code", "equals": 0}],
                    "error": None,
                }
            ],
            "metadata": {},
        }
    )


class _PlanDriver:
    """A scripted call_llm (last response repeats)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class TestPlannerWiring(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

    def _alternating_driver(self):
        return _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
            ]
        )

    def test_flag_off_keeps_the_oscillation_raise(self):
        # Pre-slice behaviour, pinned: A/B/A/B raises the
        # StuckRepairError oscillation escalation at attempt 4.
        driver = self._alternating_driver()
        intent = TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            plan = planner_module.plan_task_intent(
                intent, settings=SETTINGS, max_repairs=8
            )
        self.assertEqual(len(driver.calls), 4)
        self.assertEqual(plan.status, PlanStatus.FAILED)
        stamp = plan.metadata["planning_failure"]
        self.assertEqual(stamp["error_type"], "StuckRepairError")
        self.assertIn("oscillating", stamp["error"])

    def test_flag_on_switches_policy_then_blocks(self):
        # Flag on: the A/B repeat arms the joint-constraint block
        # in a repair prompt instead of raising at A/B/A/B, and
        # the cycle's return after the switch ends the call as
        # LocalizedRecoveryBlockedError -- never another identical
        # repair.
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        driver = self._alternating_driver()
        intent = TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            plan = planner_module.plan_task_intent(
                intent, settings=SETTINGS, max_repairs=8
            )
        self.assertEqual(plan.status, PlanStatus.FAILED)
        stamp = plan.metadata["planning_failure"]
        self.assertEqual(
            stamp["error_type"], "LocalizedRecoveryBlockedError"
        )
        self.assertIn("blocked", stamp["error"])
        # Five calls: the switch bought exactly one more repair
        # round (with the joint block in its prompt) over the
        # flag-off four, then blocked instead of oscillating on.
        self.assertEqual(len(driver.calls), 5)
        self.assertTrue(
            any("LOCALIZED RECOVERY" in call for call in driver.calls)
        )
        self.assertTrue(
            any("POLICY SWITCH" in call for call in driver.calls)
        )


# ── run-scoped ledger + run-level blocked (slice 2, 2026-12-18) ──


class TestRunScopedLedger(unittest.TestCase):
    """Named shapes (i)-(iii) from the flag-ON diagnosis at e23e417.

    Runs 5/6 shape: the A/B oscillation is split across SEPARATE
    planning calls in one run (max_repairs=1, so each call makes
    exactly two attempts and exhausts its own per-call budget).
    Per-call ledgers never completed switch->blocked; the
    run-scoped ledger must.
    """

    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

    def _intent(self):
        return TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )

    def test_oscillation_across_two_calls_completes_switch_then_blocked(self):
        # (i) Call 1: A, B. Call 2: A, B (A/B/A/B completes in the
        # run ledger -> policy switch). Call 3: A returns after its
        # switch -> blocked, on its FIRST attempt.
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
            ]
        )
        budget = RunStagnationBudget()
        with mock.patch.object(planner_module, "call_llm", driver):
            with run_stagnation_scope(budget):
                first = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
                second = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
                third = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
        for plan in (first, second):
            self.assertEqual(plan.status, PlanStatus.FAILED)
            self.assertNotEqual(
                plan.metadata["planning_failure"]["error_type"],
                "LocalizedRecoveryBlockedError",
            )
        self.assertEqual(third.status, PlanStatus.FAILED)
        stamp = third.metadata["planning_failure"]
        self.assertEqual(stamp["error_type"], "LocalizedRecoveryBlockedError")
        self.assertIn("blocked", stamp["error"])
        # 2 + 2 + 1 LLM calls: blocked fired on call 3's first
        # rejection, not after another whole repair cycle.
        self.assertEqual(len(driver.calls), 5)
        # The ledger is the budget's single run-scoped instance and
        # the blocked decision is recorded on the budget.
        self.assertIsNotNone(budget.recovery_ledger)
        self.assertIsNotNone(budget.recovery_blocked)
        self.assertTrue(
            any("POLICY SWITCH" in call for call in driver.calls)
        )

    def test_blocked_decision_stops_further_rebriefs(self):
        # (ii) planner level: after blocked, a further planning
        # call in the same run raises blocked WITHOUT any LLM call.
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
            ]
        )
        budget = RunStagnationBudget()
        with mock.patch.object(planner_module, "call_llm", driver):
            with run_stagnation_scope(budget):
                for _ in range(3):
                    planner_module.plan_task_intent(
                        self._intent(), settings=SETTINGS, max_repairs=1
                    )
                calls_at_blocked = len(driver.calls)
                fourth = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
        self.assertEqual(len(driver.calls), calls_at_blocked)
        self.assertEqual(
            fourth.metadata["planning_failure"]["error_type"],
            "LocalizedRecoveryBlockedError",
        )

    def test_loop_rebrief_does_not_respend_on_blocked(self):
        # (ii) loop level: _replan_with_rebrief returns the blocked
        # escalation immediately -- one replan call, no re-brief
        # unit charged -- and the closure class is "blocked",
        # distinct from "replan_failed"/"timeout_retries_exhausted".
        calls = []

        def replan(brief):
            calls.append(brief)
            raise LocalizedRecoveryBlockedError(
                "Localized recovery blocked: the rejection "
                "(clause_coverage, verify_command) returned after "
                "its policy switch"
            )

        class _Progress:
            def note_replan(self, progressed):
                raise AssertionError("re-brief unit must not be charged")

            def note_branch_replan(self, branch, progressed):
                raise AssertionError("re-brief unit must not be charged")

        class _Budget:
            max_replans = 3

        class _Judge:
            replans_used = 0
            replans_by_branch: dict = {}
            budget = _Budget()
            progress = _Progress()

        runner = object.__new__(loop_module.LoopRunner)
        runner._audit_logger = None
        nodes, escalation = runner._replan_with_rebrief(
            replan, {}, _Judge(),
            run_id="run-test", plan_id="plan-test", version=1,
            progressed=False,
        )
        self.assertIsNone(nodes)
        self.assertEqual(len(calls), 1)
        self.assertTrue(escalation.startswith("blocked:"))
        self.assertEqual(_Judge.replans_used, 0)
        self.assertEqual(
            loop_module._replan_failure_class(escalation), "blocked"
        )
        self.assertEqual(
            loop_module._replan_failure_class("re-planner failed: x"),
            "replan_failed",
        )
        self.assertNotEqual(
            loop_module._replan_failure_class(escalation),
            "timeout_retries_exhausted",
        )

    def test_flag_off_ledger_never_consulted(self):
        # (iii) Flag off in a run scope: the budget's ledger fields
        # stay untouched and the pre-slice oscillation escalation
        # (driven by the shared signature history) is unchanged.
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
            ]
        )
        budget = RunStagnationBudget()
        with mock.patch.object(planner_module, "call_llm", driver):
            with run_stagnation_scope(budget):
                planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
                second = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1
                )
        self.assertIsNone(budget.recovery_ledger)
        self.assertIsNone(budget.recovery_blocked)
        self.assertEqual(budget.recovery_block, "")
        stamp = second.metadata["planning_failure"]
        self.assertEqual(stamp["error_type"], "StuckRepairError")
        self.assertIn("oscillating", stamp["error"])


if __name__ == "__main__":
    unittest.main()
