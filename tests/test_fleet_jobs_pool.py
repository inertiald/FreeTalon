"""QUEUE V Slice A slice 4: pool addressing + spill.

Pool jobs carry spec node=None; the server (and this library twin)
offers them to any node whose census node_policy allows the job's
class, and claim eligibility follows the same rule. Addressed jobs
are unaffected. choose_node gains declared-fit feasibility and the
hybrid (best-fit among thermally comfortable, else most headroom)
ranking for the addressed path.
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from freetalon.orchestrator.claws.fleet import (
    FleetPlacementError,
    choose_node,
)
from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    FleetJobsError,
    node_policy_for,
    offer_projection,
    policy_allows_class,
    pool_eligible,
)


def census():
    return {
        "node-firm": {"cores": 16, "ram_mib": 32768, "slots": 8,
                      "reserved_mem_mib": 3277, "temp_ceiling_c": 85,
                      "node_policy": "firm",
                      "metrics": {"cpu_load": 1.6}},
        "node-spare": {"cores": 8, "ram_mib": 16384, "slots": 4,
                       "reserved_mem_mib": 1639, "temp_ceiling_c": 85,
                       "node_policy": "spare-only",
                       "metrics": {"cpu_load": 0.8}},
        "node-none": {"cores": 8, "ram_mib": 16384, "slots": 4,
                      "reserved_mem_mib": 1639, "temp_ceiling_c": 85,
                      "node_policy": "none",
                      "metrics": {"cpu_load": 0.0}},
        "node-small": {"cores": 8, "ram_mib": 8192, "slots": 4,
                       "reserved_mem_mib": 1024, "temp_ceiling_c": 85,
                       "node_policy": "firm",
                       "metrics": {"cpu_load": 0.8}},
    }


class PolicyTests(unittest.TestCase):
    def test_policy_matrix(self):
        self.assertTrue(policy_allows_class("firm", "firm"))
        self.assertTrue(policy_allows_class("firm", "spare"))
        self.assertTrue(policy_allows_class("spare-only", "spare"))
        self.assertFalse(policy_allows_class("spare-only", "firm"))
        self.assertFalse(policy_allows_class("none", "firm"))
        self.assertFalse(policy_allows_class("none", "spare"))
        self.assertFalse(policy_allows_class("bogus", "firm"))

    def test_policy_for_defaults_and_census(self):
        self.assertEqual(node_policy_for("freetalon-792b", {}), "none")
        self.assertEqual(node_policy_for("freetalon-9c2c", {}),
                         "spare-only")
        self.assertEqual(node_policy_for("other", {}), "firm")
        self.assertEqual(
            node_policy_for("node-none", census()), "none")

    def test_pool_eligible(self):
        offer = {"job_id": "r--pool--0", "node": None, "class": "firm"}
        self.assertTrue(pool_eligible(offer, "node-firm", census()))
        self.assertFalse(pool_eligible(offer, "node-spare", census()))
        self.assertFalse(pool_eligible(offer, "node-none", census()))
        spare = dict(offer, **{"class": "spare"})
        self.assertTrue(pool_eligible(spare, "node-spare", census()))
        self.assertFalse(pool_eligible(spare, "node-none", census()))
        addressed = {"job_id": "x", "node": "node-firm", "class": "firm"}
        self.assertFalse(pool_eligible(addressed, "node-firm", census()))


class PoolSubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fleet-jobs"
        self.root.mkdir(parents=True)
        (self.root / "nodes.json").write_text(json.dumps(census()))
        self.d = FleetJobsDispatcher(self.root)

    def test_offer_projection_pool_node_null(self):
        offer = offer_projection({
            "job_id": "r--pool--0", "node": None,
            "placement": {"class": "firm",
                          "resources": {"cpu_slots": 1}},
            "submitted_at": 123.0})
        self.assertIsNotNone(offer)
        self.assertIsNone(offer["node"])
        self.assertEqual(offer["cpu_slots"], 1)

    def test_submit_pool_spec_node_null(self):
        job_id = self.d.submit("runp", None, ["/bin/true"],
                               placement={"class": "firm",
                                          "resources": {"cpu_slots": 1}})
        self.assertIn("--pool--", job_id)
        spec = json.loads(
            (self.root / "queue" / "pending" / job_id / "spec.json")
            .read_text())
        self.assertIsNone(spec["node"])
        manifest = self.d.run_jobs("runp")
        self.assertIsNone(manifest[0]["node"])

    def test_submit_addressed_unchanged(self):
        job_id = self.d.submit("runa", "node-firm", ["/bin/true"])
        spec = json.loads(
            (self.root / "queue" / "pending" / job_id / "spec.json")
            .read_text())
        self.assertEqual(spec["node"], "node-firm")
        self.assertNotIn("placement", spec)
        self.assertEqual(job_id, "runa--node-firm--0")

    def test_pending_offers_pool_spill_matrix(self):
        self.d.submit("runp", None, ["/bin/true"],
                      placement={"class": "firm",
                                 "resources": {"cpu_slots": 1}})
        self.d.submit("runp", None, ["/bin/true"],
                      placement={"class": "spare",
                                 "resources": {"cpu_slots": 1}})
        self.d.submit("runa", "node-none", ["/bin/true"])
        firm = self.d.pending_offers("node-firm")
        self.assertEqual(len(firm), 2)  # firm pool + spare pool
        spare = self.d.pending_offers("node-spare")
        self.assertEqual(len(spare), 1)
        self.assertEqual(spare[0]["class"], "spare")
        none_offers = self.d.pending_offers("node-none")
        # Addressed job unaffected; no pool job offered to none node.
        self.assertEqual(len(none_offers), 1)
        self.assertEqual(none_offers[0]["node"], "node-none")

    def test_pool_job_state_finds_result_under_claiming_node(self):
        job_id = self.d.submit("runp", None, ["/bin/true"],
                               placement={"class": "firm"})
        job = self.d.run_jobs("runp")[0]
        dest = self.root / "results" / "runp" / "node-firm" / job_id
        dest.mkdir(parents=True)
        (dest / "result.json").write_text(json.dumps(
            {"job_id": job_id, "node": "node-firm", "state": "done",
             "exit_code": 0}))
        state, detail = self.d.job_state(job)
        self.assertEqual(state, "done")
        self.assertEqual(detail["exit_code"], 0)


def telem(temp_c, load1=0.8, slots_used=0):
    return {"load1": load1, "temp_c": temp_c, "slots_used": slots_used,
            "ts": time.time()}


class ChooseNodeHybridTests(unittest.TestCase):
    def setUp(self):
        self.c = census()
        self.healthy = ["node-firm", "node-small"]

    def test_declared_fit_slots_rejects_by_name(self):
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.c, ["node-small"], cpu_slots=6)
        self.assertIn("slots", str(ctx.exception))
        self.assertIn("node-small", str(ctx.exception))

    def test_declared_fit_memory_rejects_by_name(self):
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.c, ["node-small"], mem_mib=99999)
        self.assertIn("mem", str(ctx.exception))

    def test_best_fit_among_thermally_comfortable(self):
        # Both comfortable (headroom >= 10). node-firm load/core is
        # lower, but best-fit packs onto node-small (4 slots, 1 used
        # + 1 declared leaves least free). Load must NOT win here.
        telemetry = {"node-firm": telem(40.0, load1=0.1, slots_used=0),
                     "node-small": telem(40.0, load1=7.0, slots_used=1)}
        name, _ = choose_node(self.c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-small")

    def test_most_headroom_when_none_comfortable(self):
        telemetry = {"node-firm": telem(80.0),   # headroom 5
                     "node-small": telem(78.0)}  # headroom 7
        name, _ = choose_node(self.c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-small")

    def test_comfortable_beats_hot_best_fit(self):
        telemetry = {"node-firm": telem(50.0),   # headroom 35
                     "node-small": telem(82.0)}  # headroom 3, best fit
        name, _ = choose_node(self.c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-firm")

    def test_over_ceiling_node_ineligible_when_temp_known(self):
        telemetry = {"node-firm": telem(90.0),
                     "node-small": telem(40.0)}
        name, _ = choose_node(self.c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-small")
        with self.assertRaises(FleetPlacementError):
            choose_node(self.c, ["node-firm"], telemetry=telemetry,
                        cpu_slots=1)

    def test_mem_tight_node_loses_via_live_telemetry(self):
        # Slice C C1: live mem_avail_pct enters the ranking (gap C3).
        # Identical nodes, both comfortable; the 38.7%-available node
        # must lose to the 94.0%-available one.
        def telem_mem(mem_pct, load1=0.8):
            return {"load1": load1, "temp_c": 40.0, "slots_used": 0,
                    "mem_avail_pct": mem_pct, "ts": time.time()}
        c = census()
        c["node-small"]["slots"] = 8  # equal fit: memory must decide
        # Equal load-per-core too (1.6/16 == 0.8/8): memory decides.
        telemetry = {"node-firm": telem_mem(38.7, load1=1.6),
                     "node-small": telem_mem(94.0, load1=0.8)}
        name, _ = choose_node(c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-small")

    def test_loaded_node_loses_at_equal_headroom_and_fit(self):
        # Slice C C1: load re-enters the live-branch ranking (gap
        # C4) below best fit. Same slots, same headroom: the loaded
        # node loses even though it has more cores.
        def telem_load(load1):
            return {"load1": load1, "temp_c": 40.0, "slots_used": 0,
                    "mem_avail_pct": 90.0, "ts": time.time()}
        c = census()
        c["node-small"]["slots"] = 8  # equal fit with node-firm
        telemetry = {"node-firm": telem_load(28.8),   # 1.8/core
                     "node-small": telem_load(0.4)}   # 0.05/core
        name, _ = choose_node(c, self.healthy, telemetry=telemetry,
                              cpu_slots=1)
        self.assertEqual(name, "node-small")

    def test_no_temp_data_keeps_load_ranking(self):
        # Back-compat: with no temperature signal anywhere, the
        # historical lowest load-per-core ranking stands.
        name, _ = choose_node(self.c, self.healthy)
        self.assertEqual(name, "node-firm")  # 1.6/16=0.1 vs 0.8/8=0.1 tie->cores
        c2 = census()
        c2["node-small"]["metrics"]["cpu_load"] = 0.0
        name, _ = choose_node(c2, self.healthy)
        self.assertEqual(name, "node-small")


if __name__ == "__main__":
    unittest.main()
