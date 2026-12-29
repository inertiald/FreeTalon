"""QUEUE V Slice C slice C1: one shared placement scoring function.

``placement_score`` in fleet_jobs is the single contract the claw
(and, in later slices, the server) scores feasible nodes by:

    (temp_band, best_fit_slots, load_per_core, mem_avail_pct desc, name)

Feasibility stays the landed rule set (policy, drain, declared fit,
spare gate, temperature ceiling); the tuple only ranks the feasible.
Stale telemetry (>90 s) contributes nothing: the pair is scored on
census fields alone, temp_band 2, memory component last-but-finite.
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from freetalon.orchestrator.claws.fleet import FleetClaw, choose_node
from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    placement_score,
)

NOW = 1_700_000_000.0


def entry(**over):
    base = {"cores": 8, "ram_mib": 32768, "slots": 4,
            "reserved_mem_mib": 1024, "temp_ceiling_c": 85,
            "node_policy": "firm", "metrics": {"cpu_load": 0.8}}
    base.update(over)
    return base


def telem(**over):
    base = {"ts": NOW, "load1": 0.8, "temp_c": 50.0,
            "mem_avail_pct": 90.0, "cpu_busy_pct": 10.0,
            "slots_used": 0}
    base.update(over)
    return base


OFFER = {"class": "firm", "cpu_slots": 1, "mem_mib": 512}


class PlacementScoreTests(unittest.TestCase):
    def test_mem_tight_node_loses_to_mem_free_node(self):
        # The live 2026-12-29 shape: one firm node at 38.7% memory
        # available while a peer sits at 94.0%; identical otherwise.
        ok_a, rej_a, score_a = placement_score(
            OFFER, "node-a", entry(), telem(mem_avail_pct=38.7), NOW)
        ok_b, rej_b, score_b = placement_score(
            OFFER, "node-b", entry(), telem(mem_avail_pct=94.0), NOW)
        self.assertTrue(ok_a, rej_a)
        self.assertTrue(ok_b, rej_b)
        self.assertLess(score_b, score_a)

    def test_loaded_node_loses_at_equal_headroom_and_fit(self):
        ok_a, _, score_a = placement_score(
            OFFER, "node-a", entry(), telem(load1=14.4), NOW)
        ok_b, _, score_b = placement_score(
            OFFER, "node-b", entry(), telem(load1=0.4), NOW)
        self.assertTrue(ok_a)
        self.assertTrue(ok_b)
        self.assertEqual(score_a[0], score_b[0])   # same temp band
        self.assertEqual(score_a[1], score_b[1])   # same best fit
        self.assertLess(score_b, score_a)          # load decides

    def test_unknown_temp_never_beats_known_temp_comfortable(self):
        # Unknown-temp node is idle, empty and memory-free; the
        # known-temp comfortable node is loaded -- band still wins.
        ok_a, _, score_a = placement_score(
            OFFER, "node-a", entry(),
            telem(temp_c=None, load1=0.0, mem_avail_pct=99.0), NOW)
        ok_b, _, score_b = placement_score(
            OFFER, "node-b", entry(),
            telem(temp_c=50.0, load1=14.4, mem_avail_pct=40.0), NOW)
        self.assertTrue(ok_a)
        self.assertTrue(ok_b)
        self.assertEqual(score_a[0], 2)
        self.assertEqual(score_b[0], 0)
        self.assertLess(score_b, score_a)

    def test_stale_telemetry_contributes_nothing(self):
        stale = telem(ts=NOW - 3600.0, temp_c=10.0, load1=0.0,
                      mem_avail_pct=99.0, slots_used=3)
        ok_s, _, score_stale = placement_score(
            OFFER, "node-a", entry(), stale, NOW)
        ok_n, _, score_none = placement_score(
            OFFER, "node-a", entry(), None, NOW)
        self.assertTrue(ok_s)
        self.assertTrue(ok_n)
        self.assertEqual(score_stale, score_none)
        self.assertEqual(score_stale[0], 2)  # temp unknown

    def test_declared_cpu_slots_refused_by_name_on_small_node(self):
        ok, rejection, score = placement_score(
            {"class": "firm", "cpu_slots": 6}, "node-small",
            entry(), telem(), NOW)
        self.assertFalse(ok)
        self.assertIsNone(score)
        self.assertIn("node-small", rejection)
        self.assertIn("declared cpu_slots 6", rejection)

    def test_declared_mem_refused_by_name(self):
        ok, rejection, _ = placement_score(
            {"class": "firm", "mem_mib": 99999}, "node-a",
            entry(), telem(), NOW)
        self.assertFalse(ok)
        self.assertIn("node-a", rejection)
        self.assertIn("declared mem_mib 99999", rejection)

    def test_policy_rejections_stay_named(self):
        ok, rejection, _ = placement_score(
            OFFER, "node-a", entry(node_policy="none"), telem(), NOW)
        self.assertFalse(ok)
        self.assertIn("node_policy=none", rejection)
        ok, rejection, _ = placement_score(
            OFFER, "node-a", entry(node_policy="spare-only"),
            telem(), NOW)
        self.assertFalse(ok)
        self.assertIn("spare-only rejects class 'firm'", rejection)

    def test_at_ceiling_is_infeasible_not_band_2(self):
        ok, rejection, _ = placement_score(
            OFFER, "node-a", entry(), telem(temp_c=85.0), NOW)
        self.assertFalse(ok)
        self.assertIn("at/above ceiling", rejection)

    def test_score_tuple_shape_and_name_tiebreak(self):
        ok_a, _, score_a = placement_score(
            OFFER, "node-a", entry(), telem(), NOW)
        ok_b, _, score_b = placement_score(
            OFFER, "node-b", entry(), telem(), NOW)
        self.assertTrue(ok_a and ok_b)
        self.assertEqual(len(score_a), 5)
        self.assertEqual(score_a[-1], "node-a")
        self.assertLess(score_a, score_b)


class ClawDeclaredResourcesTests(unittest.TestCase):
    """Gap C2: the claw must pass declared resources into placement
    and into the submitted spec for firm jobs."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "fleet-jobs"
        self.root.mkdir(parents=True)
        self.workdir = base / "workdir"
        self.workdir.mkdir(parents=True)
        census = {"node-small": entry()}
        (self.root / "nodes.json").write_text(json.dumps(census))
        (self.root / "seen.json").write_text(
            json.dumps({"node-small": time.time()}))
        self.claw = FleetClaw(FleetJobsDispatcher(self.root),
                              wait_poll_s=0.05)

    def test_declared_cpu_slots_6_refused_by_name_on_4_slot_node(self):
        record = self.claw.handler({
            "argv": ["/bin/true"],
            "workdir": str(self.workdir), "timeout_s": 5,
            "run_id": "c1-declared-fit",
            "placement": {"class": "firm",
                          "resources": {"cpu_slots": 6}},
        })
        self.assertEqual(record["status"], "failed", record)
        self.assertIn("node-small", record["error"])
        self.assertIn("declared cpu_slots 6", record["error"])
        # Nothing was submitted: the refusal happened at placement.
        self.assertNotIn("job_id", record["fleet"])

    def test_choose_node_honours_mem_via_live_telemetry(self):
        census = {"node-a": entry(), "node-b": entry()}
        telemetry = {
            "node-a": telem(ts=time.time(), mem_avail_pct=38.7),
            "node-b": telem(ts=time.time(), mem_avail_pct=94.0),
        }
        name, _ = choose_node(census, ["node-a", "node-b"],
                              telemetry=telemetry, cpu_slots=1)
        self.assertEqual(name, "node-b")


if __name__ == "__main__":
    unittest.main()
