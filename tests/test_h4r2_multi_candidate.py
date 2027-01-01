"""H4-R2: multi-candidate unittest completion in re-plans.

H4 draw-3 readout (stewbert/tracking/
h4-draw3-readout-2026-12-31.md, sections 1 and 5/R2): task p1
died as PlanStatus.FAILED over a grader-clean 17/17 tree because
every re-plan emitted TWO invented unittest verifier modules at
once -- freetalon.orchardcrates.test_orchardcrates and
freetalon.orchardcrates.test_change_request -- and the
deterministic completer (_complete_unittest_module_delta) could
not complete them: test_change_request does not stem-pair with
the grounded tests.test_orchardcrates_change, and the completer
refuses any grounded module claimed by two different bad modules.
The validator rejection itself named the SAME grounded
replacement (tests.test_orchardcrates_change) for both bad
modules, in the singular steering form.

The slice: when a rejected candidate carries >=2 bad
unittest_module modules and every rejection message names the
same grounded replacement module (the validator singular
steering form), complete ALL of them to that named module.
When the messages name different replacements -- or any bad
module carries no named replacement -- the completer keeps
today behaviour exactly (the stem-pairing path, which refuses
this shape whole).
"""

from __future__ import annotations

import copy
import re
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.models import PlanNode

BAD_A = "freetalon.orchardcrates.test_orchardcrates"
BAD_B = "freetalon.orchardcrates.test_change_request"
BAD_C = "freetalon.orchardcrates.test_regression"
GROUNDED = "tests.test_orchardcrates_change"
GROUNDED_ALT = "tests.test_orchardcrates_regression"


def _write_dict(node_id, target):
    return {
        "id": node_id,
        "objective": f"Write {node_id}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": {"file_path": target, "content_intent": "create"},
        "outputs": [target],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": target}],
        "error": None,
    }


def _bash_dict(node_id, command, depends_on=None):
    return {
        "id": node_id,
        "objective": f"Run {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "bash",
        "inputs": {"command": command},
        "outputs": [],
        "acceptance": ["The check passes."],
        "criteria": [{"type": "exit_code", "equals": 0}],
        "error": None,
    }


def _to_plan_nodes(dicts):
    return [
        PlanNode(
            id=item["id"],
            objective=item["objective"],
            depends_on=list(item.get("depends_on") or []),
            assigned_claw=item["assigned_claw"],
            inputs=dict(item.get("inputs") or {}),
            outputs=list(item.get("outputs") or []),
            acceptance=list(item.get("acceptance") or []),
            criteria=list(item.get("criteria") or []),
        )
        for item in dicts
    ]


def _genuine_records(candidate, root):
    """Real validator errors for a candidate, as PlanError records."""
    errors = planner_module._unittest_module_errors(
        _to_plan_nodes(candidate), root
    )
    records = []
    for message in errors:
        node_id = re.search(r"Planner node \x27([^\x27]+)\x27", message)
        records.append(
            planner_module.PlanError(
                code="unittest_module",
                message=message,
                node_id=node_id.group(1) if node_id else None,
            )
        )
    return records


def _p1_candidate():
    """Draw-3 p1 attempt-3 shape: the plan writes its own test
    file; two verifier nodes each run one invented module, and
    the validator names tests.test_orchardcrates_change for both.
    """
    return [
        _write_dict("step_3", "tests/test_orchardcrates_change.py"),
        _bash_dict(
            "step_4",
            f"python -m unittest {BAD_B}",
            depends_on=["step_3"],
        ),
        _bash_dict(
            "step_5",
            f"python -m unittest {BAD_A}",
            depends_on=["step_3"],
        ),
    ]


class _FixtureCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        (self.root / "freetalon" / "orchardcrates").mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (
            self.root / "freetalon" / "orchardcrates" / "__init__.py"
        ).write_text("")
        (
            self.root / "freetalon" / "orchardcrates" / "change_request.py"
        ).write_text("x = 1\n")

    def tearDown(self):
        self._tmp.cleanup()


class TestP1TwoBadModulesOneReplacement(_FixtureCase):
    def test_p1_shape_completes_both_modules(self):
        candidate = _p1_candidate()
        records_in = _genuine_records(candidate, self.root)
        self.assertEqual(len(records_in), 2, records_in)
        for record in records_in:
            # The validator names the same grounded replacement
            # for both invented modules (readout section 1).
            self.assertIn(
                f"the plan\x27s own test file is run as "
                f"\"python -m unittest {GROUNDED}\"",
                record.message,
            )
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(len(records), 2)
        self.assertEqual(
            {r["module"] for r in records}, {BAD_A, BAD_B}
        )
        for record in records:
            self.assertEqual(record["replacement"], GROUNDED)
            self.assertEqual(
                record["command"], f"python -m unittest {GROUNDED}"
            )
        for node_id in ("step_4", "step_5"):
            node = next(n for n in candidate if n["id"] == node_id)
            self.assertEqual(
                node["inputs"]["command"],
                f"python -m unittest {GROUNDED}",
            )
        self.assertEqual(
            planner_module._unittest_module_errors(
                _to_plan_nodes(candidate), self.root
            ),
            [],
        )

    def test_both_bad_modules_in_one_command_complete(self):
        candidate = [
            _write_dict("step_3", "tests/test_orchardcrates_change.py"),
            _bash_dict(
                "step_4",
                f"python -m unittest {BAD_A} && "
                f"python -m unittest {BAD_B}",
                depends_on=["step_3"],
            ),
        ]
        records_in = _genuine_records(candidate, self.root)
        self.assertEqual(len(records_in), 2, records_in)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(len(records), 2)
        node = next(n for n in candidate if n["id"] == "step_4")
        # The rewrite machinery rejoins touched segments with the
        # bare separator (pre-existing _rewrite_unittest_module_arg
        # behaviour, identical on the stem-pairing path).
        self.assertEqual(
            node["inputs"]["command"],
            f"python -m unittest {GROUNDED}&&"
            f"python -m unittest {GROUNDED}",
        )


class TestMultiCandidateRefusals(_FixtureCase):
    def test_different_named_replacements_still_refuse(self):
        # Each bad module is steered to a DIFFERENT grounded
        # module: build each record genuinely from a sub-plan
        # declaring only its own test file, then judge the
        # combined candidate. R2 must not fire; today refusal
        # stands and the candidate is byte-identical.
        sub_a = [
            _write_dict("step_3", "tests/test_orchardcrates_change.py"),
            _bash_dict(
                "step_4", f"python -m unittest {BAD_B}",
                depends_on=["step_3"],
            ),
        ]
        sub_b = [
            _write_dict("step_3", "tests/test_orchardcrates_regression.py"),
            _bash_dict(
                "step_5", f"python -m unittest {BAD_C}",
                depends_on=["step_3"],
            ),
        ]
        records_in = _genuine_records(sub_a, self.root) + (
            _genuine_records(sub_b, self.root)
        )
        self.assertEqual(len(records_in), 2, records_in)
        self.assertIn(GROUNDED, records_in[0].message)
        self.assertIn(GROUNDED_ALT, records_in[1].message)
        candidate = [
            _write_dict("step_3", "tests/test_orchardcrates_change.py"),
            _write_dict(
                "step_6", "tests/test_orchardcrates_regression.py"
            ),
            _bash_dict(
                "step_4", f"python -m unittest {BAD_B}",
                depends_on=["step_3"],
            ),
            _bash_dict(
                "step_5", f"python -m unittest {BAD_C}",
                depends_on=["step_6"],
            ),
        ]
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_non_sibling_bad_modules_still_refuse(self):
        # A package module and a tests-root module converging on
        # one grounded candidate are NOT invented siblings (the
        # pinned W3-S1 reuse shape): even though both genuine
        # rejections name the same replacement, R2 must not fire
        # and the candidate stands byte-identical.
        candidate = [
            _write_dict("step_3", "tests/test_orchardcrates_change.py"),
            _bash_dict(
                "step_4", f"python -m unittest {BAD_A}",
                depends_on=["step_3"],
            ),
            _bash_dict(
                "step_5", "python -m unittest tests.test_change",
                depends_on=["step_3"],
            ),
        ]
        records_in = _genuine_records(candidate, self.root)
        self.assertEqual(len(records_in), 2, records_in)
        for record in records_in:
            self.assertIn(GROUNDED, record.message)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_one_unnamed_replacement_still_refuses(self):
        # One rejection names the grounded replacement; the other
        # carries only the generic steering (no named module).
        # Not every bad module is named, so R2 must not fire.
        candidate = _p1_candidate()
        records_in = _genuine_records(candidate, self.root)
        self.assertEqual(len(records_in), 2, records_in)
        generic = (
            f"Planner node \x27step_5\x27 runs \"python -m unittest "
            f"{BAD_A}\" \u2014 no module \"{BAD_A}\" exists in the "
            "tree or among the files this plan writes, so the "
            "command can only fail with ModuleNotFoundError; as "
            "the plan\x27s executing verifier its failure vetoes "
            "every clause it verifies. Fix the module argument: "
            "name a module that exists in the tree (for example "
            "\"python -m unittest tests.test_<module>\" for a test "
            "file the plan writes under tests/)."
        )
        records_in = [
            r if r.node_id == "step_4" else planner_module.PlanError(
                code="unittest_module", message=generic,
                node_id="step_5",
            )
            for r in records_in
        ]
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)


if __name__ == "__main__":
    unittest.main()
