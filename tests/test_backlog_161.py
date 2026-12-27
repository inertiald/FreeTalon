"""BACKLOG #161: label honesty + guard closure (verification #5 follow-on).

Three defects from the verify5 addendum + mislabel diagnosis at
47d447c (stewbert/tracking/verify5-addendum-diagnosis-2026-12-09.md):

F-A -- check 5 evasion: run 19's accepted plan-v003 carried verify
commands `timeout 60 python3 -m unittest ...` -- the delta validator's
_non_worktree_interpreter_word inspected only each segment's first
word (`timeout`), so the bare system interpreter EXECUTED. The
validator now looks through trivial prefix wrappers (timeout / nice /
stdbuf / env / xargs, with their options and timeout's DURATION) to
the effective command word.

F-B -- promotion honesty: the #90 escalation override + cross-version
promotion labelled 9 verification-#5 runs COMPLETED whose FINAL
versions' shared verify node had run and failed -- #147 granularity
left the clauses "unverified" and promotion restored them from an
earlier version. Promotion now refuses a clause whose final-version
in-scope verifier exists and FAILED; clauses the final version
simply did not re-verify (verifier dropped, or only an out-of-scope
full-suite node failed) still promote exactly as before.

F-C -- shipped-tree consistency: run 19's override fired on a run
whose shipped tree was v1 restored, while the verdict's clause
evidence came from later versions. When shipping restored an
earlier version's tree, the escalation->PASS conversion now
additionally requires the SHIPPED version's own clause accounting
(its nodes/probes only, recorded per version by the loop) to show
every clause verified or waived.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


# -- F-A: wrapper-aware interpreter validation ---------------------

RUN19_NODE5 = (
    "cd /home/seeker/freetalon-workspace/runs/run19/tree && "
    "timeout 60 python3 -m unittest tests.test_logstream_store -v"
)
RUN19_NODE6 = (
    "cd /home/seeker/freetalon-workspace/runs/run19/tree && "
    "timeout 60 python3 -m unittest tests.test_logstream_server -v"
)
RUN19_NODE7 = (
    "cd /home/seeker/freetalon-workspace/runs/run19/tree && "
    "timeout 300 python3 -m unittest discover -s tests -v"
)


def _bash_node(command, node_id="node-1"):
    return PlanNode(
        id=node_id, objective="verify", assigned_claw="bash",
        inputs={"command": command},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _errors(command):
    return planner_module._delta_verify_command_errors([_bash_node(command)])


class TestTimeoutWrapperClosure161(unittest.TestCase):
    def test_run19_exact_commands_are_rejected(self):
        for command in (RUN19_NODE5, RUN19_NODE6, RUN19_NODE7):
            errors = _errors(command)
            self.assertEqual(len(errors), 1, command)
            self.assertIn("'python3'", errors[0])

    def test_venv_form_behind_timeout_is_accepted(self):
        self.assertEqual(_errors(
            "cd /x/tree && timeout 60 ./.venv/bin/python -m unittest "
            "tests.test_logstream_store -v"), [])
        self.assertEqual(_errors(
            "timeout 300 ./.venv/bin/python -m unittest discover "
            "-s tests -v"), [])

    def test_timeout_option_shapes_still_rejected(self):
        for command in (
            "timeout --signal=TERM 60 python3 -m unittest tests.x",
            "timeout -k 5 60 python3 -m unittest tests.x",
            "timeout -s TERM -k 5s 60 python3 -m unittest tests.x",
            "timeout --kill-after=5 60 python3 -m unittest tests.x",
        ):
            self.assertEqual(len(_errors(command)), 1, command)

    def test_other_wrappers_are_looked_through(self):
        for command in (
            "nice -n 5 python3 -m unittest tests.x",
            "nice python3 -m unittest tests.x",
            "stdbuf -oL python3 -m unittest tests.x",
            "stdbuf -o L python3 -m unittest tests.x",
            "env -i python3 -m unittest tests.x",
            "FOO=1 timeout 60 python3 -m unittest tests.x",
            "timeout 60 env FOO=1 python3 -m unittest tests.x",
            "echo tests.x | xargs python3 -m unittest",
            "xargs -a files.txt python3 -m unittest",
        ):
            self.assertEqual(len(_errors(command)), 1, command)

    def test_wrappers_do_not_false_positive(self):
        for command in (
            "timeout 60 ls tests/",
            "timeout 60 ./.venv/bin/python -m unittest tests.x && echo done",
            "echo tests.x | xargs ./.venv/bin/python -m unittest",
            "nice -n 5 ./.venv/bin/python -m unittest tests.x",
        ):
            self.assertEqual(_errors(command), [], command)

    def test_interpreter_word_helper(self):
        word = planner_module._non_worktree_interpreter_word
        self.assertEqual(
            word("timeout 60 python3 -m unittest tests.x"), "python3")
        self.assertIsNone(
            word("timeout 60 ./.venv/bin/python -m unittest tests.x"))
        self.assertIsNone(word("timeout 60"))
        self.assertEqual(
            word("nice -n5 python3 -m unittest tests.x"), "python3")


# -- Shared fixtures for F-B / F-C ----------------------------------

CLAUSES = [
    {"id": "C08", "heading": "logstream store"},
    {"id": "C09", "heading": "logstream server"},
    {"id": "C10", "heading": "configuration"},
]
ALL_CLAUSES = [c["id"] for c in CLAUSES]


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store


def _impl_node(clause_id):
    return PlanNode(
        id=f"impl-{clause_id}", objective="implement",
        assigned_claw="scaffold",
        inputs={"clauses": {"implements": [clause_id], "verifies": []}},
        status=PlanStatus.COMPLETED,
        criteria=[{"type": "file_exists"}],
    )


def _shared_verify_node(clause_ids, ran=25, failed=2):
    out = f"Ran {ran} tests in 1.0s\nFAILED (errors={failed})\n"
    return PlanNode(
        id="node-9", objective="run server module", assigned_claw="bash",
        inputs={
            "command": "./.venv/bin/python -m unittest "
                       "tests.test_logstream_server",
            "stderr": out,
            "clauses": {"implements": [], "verifies": list(clause_ids)},
        },
        status=PlanStatus.FAILED,
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _plan(nodes, metadata=None):
    md = {"contract_clauses": CLAUSES}
    md.update(metadata or {})
    return ExecutionPlan(
        plan_id="plan-161", intent=TaskIntent(goal="test"),
        nodes=nodes, metadata=md,
    )


def _evaluate(runner, plan, prior, **kwargs):
    contract = GoalContract(objective="clause demo")
    return runner._evaluate_goal(
        contract, plan, [], 1.0, "re-plan budget spent (3 re-plans)",
        prior_verified_clause_ids=prior, **kwargs,
    )


# -- F-B: promotion honesty ------------------------------------------

class TestPromotionHonesty161(unittest.TestCase):
    def test_final_shared_verifier_ran_and_failed_blocks_promotion(self):
        # The verification-#5 runs 2/36 shape: every clause verified
        # by an earlier version; the final version's shared verify
        # node FAILED with a partial pass (shared_partial leaves the
        # clauses unverified). Pre-#161 the override labelled this
        # COMPLETED; the clauses must stay unverified now.
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            nodes = [_impl_node(c) for c in ALL_CLAUSES]
            nodes.append(_shared_verify_node(ALL_CLAUSES))
            plan = _plan(nodes)
            plan.status = PlanStatus.FAILED
            # Fixture sanity: the final version's own accounting is
            # the shared-partial unverified shape, not failed.
            states = clause_states(CLAUSES, plan.nodes, [])
            for cid in ALL_CLAUSES:
                self.assertEqual(
                    states[cid]["state"], "unverified", states[cid])
            verdict, detail = _evaluate(runner, plan, prior=set(ALL_CLAUSES))
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("unverified: C08, C09, C10", detail)

    def test_dropped_verifier_still_promotes(self):
        # The #90/#147 intent, preserved: the final delta dropped
        # the verifier entirely -- the final evidence is silence, so
        # earlier verification restores the clauses and the override
        # still fires.
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _plan([_impl_node(c) for c in ALL_CLAUSES])
            plan.status = PlanStatus.FAILED
            verdict, detail = _evaluate(runner, plan, prior=set(ALL_CLAUSES))
            self.assertEqual(verdict, "PASS")
            self.assertIn("3/3 verified or waived", detail)

    def test_mixed_ran_failed_and_dropped_clauses(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            nodes = [_impl_node(c) for c in ALL_CLAUSES]
            nodes.append(_shared_verify_node(["C08", "C09"]))
            plan = _plan(nodes)
            plan.status = PlanStatus.FAILED
            verdict, detail = _evaluate(runner, plan, prior=set(ALL_CLAUSES))
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("1/3 verified or waived", detail)
            self.assertIn("unverified: C08, C09", detail)

    def test_out_of_scope_suite_failure_does_not_block_promotion(self):
        # A failed FULL-SUITE node is out-of-scope evidence for any
        # single clause (build #27): it is not among the clause's
        # in-scope verify_nodes, so promotion is untouched.
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            suite = PlanNode(
                id="node-7", objective="run whole suite",
                assigned_claw="bash",
                inputs={
                    "command": "./.venv/bin/python -m unittest "
                               "discover -s tests -v",
                    "stderr": "Ran 25 tests in 1.0s\nFAILED (errors=2)\n",
                    "clauses": {
                        "implements": [], "verifies": list(ALL_CLAUSES)},
                },
                status=PlanStatus.FAILED,
                criteria=[{"type": "exit_code", "equals": 0}],
            )
            nodes = [_impl_node(c) for c in ALL_CLAUSES] + [suite]
            plan = _plan(nodes)
            plan.status = PlanStatus.FAILED
            states = clause_states(CLAUSES, plan.nodes, [])
            for cid in ALL_CLAUSES:
                self.assertEqual(states[cid]["verify_nodes"], [], states[cid])
            verdict, _detail = _evaluate(runner, plan, prior=set(ALL_CLAUSES))
            self.assertEqual(verdict, "PASS")


# -- F-C: shipped-tree consistency for the override ------------------

def _shipped_states(state_by_clause):
    return {
        cid: {"state": state, "reasons": [], "verify_nodes": []}
        for cid, state in state_by_clause.items()
    }


def _override_plan():
    # fix90's override shape: the final delta's own nodes verify
    # nothing; every clause was verified by an earlier version.
    node = PlanNode(
        id="node-1", objective="leftover check", assigned_claw="bash",
        inputs={"command": "true"},
    )
    plan = _plan([node])
    plan.status = PlanStatus.FAILED
    return plan


class TestShippedTreeConsistency161(unittest.TestCase):
    def test_restored_tree_without_own_verification_blocks_override(self):
        # Run 19's shape: shipping restored v1; v1's own accounting
        # never verified the clauses (its server verify node timed
        # out), so the override's premise does not hold for the tree
        # that actually ships.
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _override_plan()
            verdict, detail = _evaluate(
                runner, plan, prior=set(ALL_CLAUSES),
                shipped_clause_states=_shipped_states(
                    {cid: "unverified" for cid in ALL_CLAUSES}),
                shipped_version=1,
            )
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("shipped version 1", detail)

    def test_restored_tree_with_own_verification_keeps_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _override_plan()
            verdict, _detail = _evaluate(
                runner, plan, prior=set(ALL_CLAUSES),
                shipped_clause_states=_shipped_states(
                    {cid: "verified" for cid in ALL_CLAUSES}),
                shipped_version=1,
            )
            self.assertEqual(verdict, "PASS")

    def test_no_shipping_record_keeps_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _override_plan()
            verdict, _detail = _evaluate(runner, plan, prior=set(ALL_CLAUSES))
            self.assertEqual(verdict, "PASS")

    def test_missing_shipped_accounting_blocks_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _override_plan()
            verdict, detail = _evaluate(
                runner, plan, prior=set(ALL_CLAUSES),
                shipped_clause_states={}, shipped_version=1,
            )
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("shipped version 1", detail)

    def test_waived_clause_counts_toward_shipped_premise(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store = _make_runner(tmp)
            plan = _override_plan()
            plan.metadata["contract_clause_waivers"] = {
                "C08": "operator waived: covered by C09's flows",
            }
            shipped = _shipped_states(
                {cid: "verified" for cid in ALL_CLAUSES})
            shipped["C08"] = {
                "state": "unverified", "reasons": [], "verify_nodes": []}
            verdict, _detail = _evaluate(
                runner, plan, prior=set(ALL_CLAUSES),
                shipped_clause_states=shipped, shipped_version=1,
            )
            self.assertEqual(verdict, "PASS")


class TestFinishRunShippedGate161(unittest.TestCase):
    def _finish(self, runner, plan, shipping, version_clause_states):
        contract = GoalContract(objective="clause demo")
        # run_plan normally creates the run directory at run start;
        # a direct _finish_run call must create it first.
        runner._run_store.run_dir("run-161-fc").mkdir(
            parents=True, exist_ok=True)
        return runner._finish_run(
            "run-161-fc", plan, contract,
            version=3, attempts=[], decision_history=[],
            escalation="re-plan budget spent (3 re-plans)",
            started=time.monotonic(),
            started_at="2026-12-09T16:00:00-08:00",
            shipping=shipping,
            prior_verified_clause_ids=set(ALL_CLAUSES),
            version_clause_states=version_clause_states,
        )

    def test_finish_run_restored_unverified_tree_is_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            plan = _override_plan()
            store.save(plan)
            shipping = {"shipped_version": 1, "final_version": 3,
                        "restored": True, "versions": [], "lost_checks": []}
            result = self._finish(
                runner, plan, shipping,
                {1: _shipped_states({c: "unverified" for c in ALL_CLAUSES})})
            self.assertEqual(result.goal_verdict, "INCONCLUSIVE")
            # Verdict layer (2026-12-27): INCONCLUSIVE is its own
            # terminal status — not COMPLETED (the #161 point),
            # and no longer stamped FAILED either.
            self.assertEqual(result.plan.status, PlanStatus.INCONCLUSIVE)

    def test_finish_run_restored_verified_tree_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            plan = _override_plan()
            store.save(plan)
            shipping = {"shipped_version": 1, "final_version": 3,
                        "restored": True, "versions": [], "lost_checks": []}
            result = self._finish(
                runner, plan, shipping,
                {1: _shipped_states({c: "verified" for c in ALL_CLAUSES})})
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)

    def test_finish_run_no_restore_ignores_shipped_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            plan = _override_plan()
            store.save(plan)
            shipping = {"shipped_version": 3, "final_version": 3,
                        "restored": False, "versions": [], "lost_checks": []}
            result = self._finish(
                runner, plan, shipping,
                {1: _shipped_states({c: "unverified" for c in ALL_CLAUSES})})
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
