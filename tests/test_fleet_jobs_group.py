"""QUEUE V Slice E slice E3: cooperative group orchestration + fan-in verdict.

A group is ONE test run cooperatively by 2-4 distinct firm nodes:
submit_group submits one ADDRESSED job per shard (distinct
run-indices), placement via placement_score, retryable: false on
every shard (a lost shard is a named hole, never a silent re-draw).
collect_group waits the run and writes ONE fan-in verdict file:
COMPLETE only when every shard is terminal with a record pulled
from the fleet results tree and deduped by (host, task, head,
run_index) -- the results_collection key; otherwise INCOMPLETE,
stated plainly.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from freetalon.orchestrator.fleet_jobs import (
    GROUP_MAX_SHARDS,
    GROUP_MIN_SHARDS,
    FleetJobsDispatcher,
    FleetJobsError,
    dedupe_shard_records,
    shard_completed,
)


def census():
    def node(load, policy="firm"):
        return {"cores": 8, "ram_mib": 32768, "slots": 4,
                "reserved_mem_mib": 1024, "temp_ceiling_c": 85,
                "node_policy": policy, "metrics": {"cpu_load": load}}
    return {
        "node-a": node(0.4), "node-b": node(1.6), "node-c": node(3.2),
        "node-d": node(6.4), "node-spare": node(0.1, "spare-only"),
        "node-none": node(0.1, "none"),
    }


def shards(*indices):
    return [{"run_index": i,
             "argv": ["/bin/true", "--run-index", str(i)]}
            for i in indices]


def exam_record(run_index, plan_status="submit", passed=2, total=2,
                head="cbaa9ce", task="c"):
    return {"task": task, "head": head, "run_index": run_index,
            "plan_status": plan_status,
            "score": {"total": total, "passed": passed,
                      "failed_tests": [], "error_tests": [],
                      "per_test": {}}}


class GroupSubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fleet-jobs"
        self.root.mkdir(parents=True)
        (self.root / "nodes.json").write_text(json.dumps(census()))
        self.d = FleetJobsDispatcher(self.root)

    def test_group_constants(self):
        self.assertEqual((GROUP_MIN_SHARDS, GROUP_MAX_SHARDS), (2, 4))

    def test_submit_group_distinct_best_nodes_retryable_false(self):
        group = self.d.submit_group("grp1", shards(158, 159, 160))
        self.assertEqual(group["group_id"], "grp1-group")
        self.assertEqual(group["node_count"], 3)
        nodes = [s["node"] for s in group["shards"]]
        # placement_score order: lowest load first, firm nodes only.
        self.assertEqual(nodes, ["node-a", "node-b", "node-c"])
        self.assertEqual(len(set(nodes)), 3)
        self.assertEqual([s["run_index"] for s in group["shards"]],
                         [158, 159, 160])
        for shard in group["shards"]:
            spec = json.loads(
                (self.root / "queue" / "pending" / shard["job_id"]
                 / "spec.json").read_text())
            self.assertEqual(spec["node"], shard["node"])
            self.assertEqual(spec["placement"]["class"], "firm")
            self.assertIs(spec["placement"]["retryable"], False)
            self.assertEqual(spec["env"]["FLEET_GROUP_ID"], "grp1-group")
            self.assertEqual(spec["env"]["FLEET_GROUP_RUN_INDEX"],
                             str(shard["run_index"]))
        # Group identity beyond run_id: group file + manifest entry.
        self.assertEqual(self.d.load_group("grp1")["group_id"], "grp1-group")
        manifest = json.loads((self.root / "runs" / "grp1.json").read_text())
        self.assertEqual(manifest["group"]["group_id"], "grp1-group")
        self.assertEqual(len(manifest["jobs"]), 3)

    def test_submit_group_forces_retryable_false(self):
        group = self.d.submit_group(
            "grp2", shards(1, 2), placement={"retryable": True})
        for shard in group["shards"]:
            spec = json.loads(
                (self.root / "queue" / "pending" / shard["job_id"]
                 / "spec.json").read_text())
            self.assertIs(spec["placement"]["retryable"], False)

    def test_explicit_nodes_checked_by_placement(self):
        group = self.d.submit_group("grp3", shards(1, 2),
                                    nodes=["node-d", "node-b"])
        self.assertEqual([s["node"] for s in group["shards"]],
                         ["node-d", "node-b"])
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.submit_group("grp4", shards(1, 2),
                                nodes=["node-a", "node-spare"])
        self.assertIn("GROUP-REFUSED", str(ctx.exception))
        self.assertIsNone(self.d.run_jobs("grp4"))

    def test_refusals(self):
        cases = [
            ("dup index", lambda: self.d.submit_group("g1", shards(5, 5))),
            ("too few", lambda: self.d.submit_group("g2", shards(5))),
            ("too many",
             lambda: self.d.submit_group("g3", shards(1, 2, 3, 4, 5))),
            ("count mismatch",
             lambda: self.d.submit_group("g4", shards(1, 2), node_count=3)),
            ("dup nodes",
             lambda: self.d.submit_group("g5", shards(1, 2),
                                         nodes=["node-a", "node-a"])),
        ]
        for name, call in cases:
            with self.subTest(name=name):
                with self.assertRaises(FleetJobsError) as ctx:
                    call()
                self.assertIn("GROUP-REFUSED", str(ctx.exception))

    def test_not_enough_feasible_firm_nodes_refused_by_name(self):
        (self.root / "nodes.json").write_text(json.dumps({
            "only-firm": census()["node-a"],
            "node-spare": census()["node-spare"],
            "node-none": census()["node-none"]}))
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.submit_group("g6", shards(1, 2))
        self.assertIn("GROUP-REFUSED", str(ctx.exception))
        self.assertIn("spare-only", str(ctx.exception))
        self.assertIsNone(self.d.run_jobs("g6"))


class DedupeTests(unittest.TestCase):
    def test_dedupe_key_host_task_head_run_index(self):
        rec = exam_record(158)
        entries = [
            {"node": "node-a", "record": rec},
            {"node": "node-a", "record": dict(rec)},
            {"node": "node-b", "record": dict(rec)},  # other host: kept
            {"node": "node-a", "record": exam_record(159)},
            {"node": "node-a", "record": None},
        ]
        kept, dupes = dedupe_shard_records(entries)
        self.assertEqual(len(kept), 4)
        self.assertEqual(dupes, [entries[1]])

    def test_shard_completed_vocabulary(self):
        self.assertTrue(shard_completed(exam_record(1, "submit")))
        for status in ("give_up", "budget", "wall", "error", None):
            self.assertFalse(shard_completed(exam_record(1, status)))
        self.assertFalse(shard_completed(None))


class GroupVerdictTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fleet-jobs"
        self.root.mkdir(parents=True)
        (self.root / "nodes.json").write_text(json.dumps(census()))
        self.d = FleetJobsDispatcher(self.root)
        self.group = self.d.submit_group("grp", shards(158, 159))

    def _write_result(self, shard, record):
        rdir = self.d.result_dir("grp", shard["node"], shard["job_id"])
        (rdir / "outputs").mkdir(parents=True)
        (rdir / "result.json").write_text(json.dumps(
            {"exit_code": 0, "state": "done", "wall_s": 1.0}))
        if record is not None:
            (rdir / "outputs" / "exam-result.json").write_text(
                json.dumps(record))

    def test_complete_verdict_via_collect_group(self):
        self._write_result(self.group["shards"][0], exam_record(158))
        self._write_result(self.group["shards"][1],
                           exam_record(159, passed=1))
        verdict = self.d.collect_group("grp", timeout_s=5, poll_s=0.01)
        self.assertEqual(verdict["state"], "COMPLETE")
        self.assertEqual(verdict["shards_expected"], 2)
        self.assertEqual(verdict["shards_received"], 2)
        self.assertEqual(verdict["shards_lost"], [])
        self.assertEqual(verdict["shards_missing"], [])
        self.assertEqual(verdict["completions"], 2)
        self.assertEqual(verdict["score_passed"], 3)
        self.assertEqual(verdict["score_total"], 4)
        self.assertEqual([s["plan_status"] for s in verdict["shards"]],
                         ["submit", "submit"])
        for pointer in verdict["evidence"]["records"]:
            self.assertTrue((self.root / pointer).is_file())
        on_disk = json.loads(self.d.group_verdict_path("grp").read_text())
        self.assertEqual(on_disk["state"], "COMPLETE")

    def test_incomplete_when_shard_record_missing(self):
        self._write_result(self.group["shards"][0], exam_record(158))
        self._write_result(self.group["shards"][1], None)
        verdict = self.d.collect_group("grp", timeout_s=5, poll_s=0.01)
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertEqual(verdict["shards_missing"], [159])
        self.assertEqual(verdict["shards_received"], 1)
        self.assertEqual(verdict["completions"], 1)

    def test_incomplete_when_shard_lost(self):
        self._write_result(self.group["shards"][0], exam_record(158))
        states = {s["job_id"]: "done" for s in self.group["shards"]}
        states[self.group["shards"][1]["job_id"]] = "lost"
        verdict = self.d.build_group_verdict(
            "grp", states, [self.group["shards"][1]["job_id"]])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertEqual(verdict["shards_lost"], [159])

    def test_duplicate_record_is_named_not_double_counted(self):
        self._write_result(self.group["shards"][0], exam_record(158))
        # Second shard's record carries the first shard's key fields
        # on the SAME host: a duplicate under the dedupe key.
        dupe = dict(self.group["shards"][1])
        dupe["node"] = self.group["shards"][0]["node"]
        self._write_result(dupe, exam_record(158))
        verdict = self.d.build_group_verdict(
            "grp", {s["job_id"]: "done" for s in self.group["shards"]}, [])
        self.assertEqual(verdict["state"], "INCOMPLETE")
        self.assertEqual(len(verdict["duplicates"]), 1)
        self.assertEqual(verdict["shards_received"], 1)
        self.assertEqual(verdict["completions"], 1)

    def test_non_submit_draw_is_received_but_not_a_completion(self):
        self._write_result(self.group["shards"][0], exam_record(158))
        self._write_result(self.group["shards"][1],
                           exam_record(159, plan_status="error", passed=0))
        verdict = self.d.collect_group("grp", timeout_s=5, poll_s=0.01)
        self.assertEqual(verdict["state"], "COMPLETE")
        self.assertEqual(verdict["completions"], 1)
        self.assertEqual(verdict["shards"][1]["plan_status"], "error")


if __name__ == "__main__":
    unittest.main()
