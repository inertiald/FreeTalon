"""Tests for the gate calibration battery itself (BACKLOG #166).

The battery is reporting-only (design 4.5): these tests pin the
instrument -- schema strictness, one-defect mutations, FA/FR computed
separately with expected-class denominators, holdout sealing and
rotation -- never a gate's verdict on production code.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from freetalon.orchestrator.calibration import holdout, seed_fixtures
from freetalon.orchestrator.calibration.mutations import (
    OPERATORS, apply_operator, count_changes,
)
from freetalon.orchestrator.calibration.registry import GATES, GATES_BY_ID
from freetalon.orchestrator.calibration.runner import gate_metrics
from freetalon.orchestrator.calibration.schema import Fixture, FixtureError

FIXTURE_DIR = Path(__file__).parent / "calibration_fixtures"


class TestRegistry(unittest.TestCase):
    def test_all_47_gates_registered(self):
        self.assertEqual(len(GATES), 47)
        pv = [g for g in GATES if g.gate_id.startswith("PV-")]
        ej = [g for g in GATES if g.gate_id.startswith("EJ-")]
        self.assertEqual(len(pv), 32)
        self.assertEqual(len(ej), 15)


class TestSchema(unittest.TestCase):
    def test_seed_fixtures_all_validate(self):
        for fx in seed_fixtures.dev_fixtures():
            fx.validate()
        for fx in seed_fixtures.holdout_fixtures():
            fx.validate()

    def test_validator_reject_requires_error_code(self):
        fx = seed_fixtures.dev_fixtures()[0]
        raw = fx.to_dict()
        raw["gate_id"] = "PV-22"
        raw["expected"]["verdict"] = "reject"
        raw["expected"]["error_code"] = None
        with self.assertRaises(FixtureError):
            Fixture.from_dict(raw)

    def test_unknown_category_rejected(self):
        fx = seed_fixtures.dev_fixtures()[0]
        raw = fx.to_dict()
        raw["expected"]["failure_category"] = "not-a-category"
        with self.assertRaises(FixtureError):
            Fixture.from_dict(raw)

    def test_fixture_ids_unique(self):
        ids = [fx.fixture_id for fx in seed_fixtures.dev_fixtures()]
        self.assertEqual(len(ids), len(set(ids)))


class TestMutations(unittest.TestCase):
    def test_all_eleven_operators_exist(self):
        self.assertEqual(len(OPERATORS), 11)

    def test_one_defect_only(self):
        payload = {"nodes": [{"inputs": {"command": "run tests"}}]}
        out = apply_operator(
            payload, "substitute-irrelevant",
            {"path": "nodes.0.inputs.command", "value": "sed -i x y"},
            __import__("random").Random(1))
        self.assertEqual(count_changes(payload, out), 1)

    def test_surface_noise_preserves_checked_values(self):
        payload = {"nodes": [
            {"id": "a", "objective": "one", "inputs": {"command": "x"}},
            {"id": "b", "objective": "two", "inputs": {"command": "y"}},
        ]}
        out = apply_operator(payload, "surface-noise", {},
                             __import__("random").Random(1))
        commands = sorted(
            n["inputs"]["command"] for n in out["nodes"])
        self.assertEqual(commands, ["x", "y"])


class TestHoldout(unittest.TestCase):
    def test_seal_unseal_roundtrip_and_manifest(self):
        key = b"test-key-not-a-real-secret"
        fixtures = seed_fixtures.holdout_fixtures()
        blob = holdout.seal_fixtures(fixtures, key)
        text = json.dumps(blob)
        for fx in fixtures:
            # Contents stay sealed: no payload text in the blob.
            self.assertNotIn("sed -i", text)
        back = holdout.unseal_fixtures(blob, key)
        self.assertEqual(
            {f.fixture_id for f in back},
            {f.fixture_id for f in fixtures})

    def test_wrong_key_fails_loudly(self):
        blob = holdout.seal_fixtures(
            seed_fixtures.holdout_fixtures(), b"key-one")
        with self.assertRaises(Exception):
            holdout.unseal_fixtures(blob, b"key-two")

    def test_no_dev_leak(self):
        blob = holdout.seal_fixtures(
            seed_fixtures.holdout_fixtures(), b"k")
        with self.assertRaises(ValueError):
            holdout.assert_no_dev_leak(seed_fixtures.holdout_fixtures(), blob)

    def test_rotation_requires_same_category(self):
        key = b"rotation-key"
        fixtures = seed_fixtures.holdout_fixtures()
        blob = holdout.seal_fixtures(fixtures, key)
        disclosed = fixtures[0]
        replacement = seed_fixtures.holdout_fixtures()[1]
        if replacement.failure_category == disclosed.failure_category:
            replacement = fixtures[1]
        with self.assertRaises(ValueError):
            holdout.rotate_disclosed(blob, key, disclosed.fixture_id,
                                     replacement)


class TestMetrics(unittest.TestCase):
    def _result(self, fx, actual):
        run = {"actual": actual, "diagnostic": "", "produced_code": None}
        return {"fixture": fx, "runs": [run, dict(run)]}

    def test_fa_and_fr_are_separate_with_expected_denominators(self):
        fixtures = {fx.fixture_id: fx for fx in seed_fixtures.dev_fixtures()}
        ej04 = [fx for fx in fixtures.values() if fx.gate_id == "EJ-04"]
        results = []
        for fx in ej04:
            # Accept everything: every expected-fail is an FA, and the
            # FAR denominator is the expected-reject count, not total.
            results.append(self._result(fx, "pass"))
        metrics = gate_metrics(results)
        m = metrics["EJ-04"]
        self.assertEqual(m["fr"], 0)
        self.assertGreater(m["fa"], 0)
        self.assertAlmostEqual(m["far"], m["fa"] / m["n_reject"])

    def test_uncalibrated_gate_is_named_not_omitted(self):
        metrics = gate_metrics([])
        for gate in GATES:
            self.assertIn(gate.gate_id, metrics)
            self.assertFalse(metrics[gate.gate_id]["calibrated"])


class TestFixtureFiles(unittest.TestCase):
    def test_built_dev_corpus_loads(self):
        from freetalon.orchestrator.calibration.runner import (
            load_dev_fixtures,
        )

        dev_dir = FIXTURE_DIR / "dev"
        if not dev_dir.exists():
            self.skipTest("fixture corpus not built yet")
        fixtures = load_dev_fixtures(dev_dir)
        self.assertTrue(fixtures)
        for fx in fixtures:
            self.assertIn(fx.gate_id, GATES_BY_ID)


if __name__ == "__main__":
    unittest.main()
