"""Hermetic tests for draining-node shard exclusion and unclaimed-shard re-routing.

Covers the 2026-12-30 fleet-gate stall defect where an addressed shard
assigned to a draining node sat unclaimed in pending/ until the 3,600 s
timeout:
  (a) Assignment-time exclusion of both telemetry-draining and
      operator-draining nodes in healthy_nodes(exclude_draining=True),
      submit(reject_draining=True), select_group_nodes, and submit_group.
  (b) Bounded unclaimed-pending shard re-routing via
      reroute_unclaimed_pending and wait(unclaimed_reroute_after_s=...).
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    FleetJobsError,
    PLACEMENT_TELEMETRY_MAX_AGE_S,
)


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _census_entry(cores: int = 8, ram_mib: int = 16384, slots: int = 4) -> dict:
    return {
        "cores": cores,
        "ram_mib": ram_mib,
        "slots": slots,
        "node_policy": "firm",
    }


class FleetJobsDrainingRerouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.disp = FleetJobsDispatcher(self.root)
        self.now = time.time()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_fleet(self) -> None:
        _write_json(
            self.root / "nodes.json",
            {
                "node-a": _census_entry(),
                "node-b": _census_entry(),
                "node-c": _census_entry(),
            },
        )
        _write_json(
            self.root / "seen.json",
            {"node-a": self.now, "node-b": self.now, "node-c": self.now},
        )
        _write_json(
            self.root / "telemetry.json",
            {
                "node-a": {
                    "ts": self.now,
                    "temp_c": 50.0,
                    "running": 0,
                    "slots_used": 0,
                    "slots_total": 4,
                    "draining": False,
                },
                "node-b": {
                    "ts": self.now,
                    "temp_c": 67.0,
                    "running": 1,
                    "slots_used": 1,
                    "slots_total": 1,
                    "draining": True,
                },
                "node-c": {
                    "ts": self.now,
                    "temp_c": 48.0,
                    "running": 0,
                    "slots_used": 0,
                    "slots_total": 4,
                    "draining": False,
                },
            },
        )

    def test_healthy_nodes_exclude_draining_both_channels(self) -> None:
        self._seed_fleet()
        self.disp.start_drain("node-a", 300.0)
        # Default preserves backward-compatible liveness-only behavior.
        self.assertEqual(
            self.disp.healthy_nodes(), ["node-a", "node-b", "node-c"]
        )
        # exclude_draining=True filters both operator-draining and
        # fresh telemetry-draining nodes.
        self.assertEqual(
            self.disp.healthy_nodes(exclude_draining=True), ["node-c"]
        )
        # Stale telemetry draining=True is ignored (matching placement_score).
        stale_ts = self.now - (PLACEMENT_TELEMETRY_MAX_AGE_S + 30.0)
        _write_json(
            self.root / "telemetry.json",
            {"node-b": {"ts": stale_ts, "draining": True}},
        )
        draining, reason = self.disp.node_is_draining("node-b", now=self.now)
        self.assertFalse(draining)
        self.assertIsNone(reason)

    def test_submit_reject_draining_refuses_by_name(self) -> None:
        self._seed_fleet()
        self.disp.start_drain("node-a", 300.0)

        with self.assertRaises(FleetJobsError) as ctx_op:
            self.disp.submit(
                "run-op", "node-a", ["echo", "hi"], reject_draining=True
            )
        self.assertIn("SUBMIT-REFUSED", str(ctx_op.exception))
        self.assertIn("node-a", str(ctx_op.exception))

        with self.assertRaises(FleetJobsError) as ctx_tel:
            self.disp.submit(
                "run-tel", "node-b", ["echo", "hi"], reject_draining=True
            )
        self.assertIn("SUBMIT-REFUSED", str(ctx_tel.exception))
        self.assertIn("node-b", str(ctx_tel.exception))

        # Non-draining node succeeds.
        jid = self.disp.submit(
            "run-ok", "node-c", ["echo", "hi"], reject_draining=True
        )
        self.assertEqual(jid, "run-ok--node-c--0")

    def test_select_group_nodes_and_submit_group_exclude_operator_drain(self) -> None:
        self._seed_fleet()
        # Clear telemetry draining on node-b; put operator drain on node-a.
        _write_json(
            self.root / "telemetry.json",
            {
                n: {"ts": self.now, "temp_c": 45.0, "slots_used": 0, "slots_total": 4, "draining": False}
                for n in ("node-a", "node-b", "node-c")
            },
        )
        self.disp.start_drain("node-a", 300.0)

        offer = {"job_id": "g--0", "node": None, "class": "firm", "retryable": False}
        chosen = self.disp.select_group_nodes(offer, 2, now=self.now)
        self.assertEqual(sorted(chosen), ["node-b", "node-c"])

        # Explicit group submission targeting an operator-draining node is
        # refused before any shard is submitted.
        shards = [
            {"run_index": 0, "argv": ["python3", "-m", "unittest"]},
            {"run_index": 1, "argv": ["python3", "-m", "unittest"]},
        ]
        with self.assertRaises(FleetJobsError) as ctx:
            self.disp.submit_group(
                "grp-drain", shards, nodes=["node-a", "node-b"], now=self.now
            )
        self.assertIn("GROUP-REFUSED", str(ctx.exception))
        self.assertIn("operator drain active", str(ctx.exception))
        self.assertIsNone(self.disp.run_jobs("grp-drain"))

    def test_reroute_unclaimed_pending_moves_shard_off_draining_node(self) -> None:
        self._seed_fleet()
        # Submit an addressed shard to node-b (which reports draining=True).
        jid = self.disp.submit("gate-1", "node-b", ["python3", "-m", "unittest"])
        spec_path = self.disp.pending_dir / jid / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["submitted_at"] = self.now - 180.0
        _write_json(spec_path, spec)

        # Too young for min_pending_age_s=300 -> None (no premature reroute).
        self.assertIsNone(
            self.disp.reroute_unclaimed_pending(
                jid, min_pending_age_s=300.0, now=self.now
            )
        )

        # Past threshold -> reroutes to best non-draining firm node.
        ev = self.disp.reroute_unclaimed_pending(
            jid, min_pending_age_s=120.0, now=self.now
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev["action"], "reroute-unclaimed-pending")
        self.assertEqual(ev["from_node"], "node-b")
        self.assertIn(ev["to_node"], ("node-a", "node-c"))

        updated_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_spec["node"], ev["to_node"])
        self.assertEqual(updated_spec["rerouted_from"], "node-b")

        manifest = json.loads(
            (self.disp.runs_dir / "gate-1.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["jobs"][0]["node"], ev["to_node"])
        self.assertEqual(manifest["jobs"][0]["rerouted_from"], "node-b")

        # When all other nodes are also draining -> reroute-skipped, job intact.
        self.disp.start_drain("node-a", 300.0)
        self.disp.start_drain("node-c", 300.0)
        ev_skip = self.disp.reroute_unclaimed_pending(
            jid, min_pending_age_s=0.0, now=self.now
        )
        self.assertIsNotNone(ev_skip)
        self.assertEqual(ev_skip["action"], "reroute-skipped")
        self.assertTrue(spec_path.is_file())

    def test_wait_unclaimed_reroute_completes_run(self) -> None:
        self._seed_fleet()
        jid = self.disp.submit("gate-wait", "node-b", ["python3", "-m", "unittest"])
        spec_path = self.disp.pending_dir / jid / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["submitted_at"] = time.time() - 60.0
        _write_json(spec_path, spec)

        # Background thread watches for reroute away from node-b and posts a
        # terminal result under the replacement node's result directory.
        def _finish_after_reroute() -> None:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if spec_path.is_file():
                    cur = json.loads(spec_path.read_text(encoding="utf-8"))
                    target = cur.get("node")
                    if target and target != "node-b":
                        res_dir = self.disp.result_dir("gate-wait", target, jid)
                        _write_json(res_dir / "result.json", {"exit_code": 0, "wall_s": 0.2})
                        done_dir = self.disp.done_dir / jid
                        done_dir.parent.mkdir(parents=True, exist_ok=True)
                        (self.disp.pending_dir / jid).rename(done_dir)
                        return
                time.sleep(0.02)

        t = threading.Thread(target=_finish_after_reroute, daemon=True)
        t.start()
        out = self.disp.wait(
            "gate-wait",
            timeout_s=5.0,
            poll_s=0.05,
            unclaimed_reroute_after_s=10.0,
        )
        t.join(timeout=2.0)

        self.assertFalse(out["timed_out"])
        self.assertEqual(out["states"][jid], "done")
        self.assertEqual(len(out["rerouted"]), 1)
        self.assertEqual(out["rerouted"][0]["from_node"], "node-b")
        self.assertIn(out["rerouted"][0]["to_node"], ("node-a", "node-c"))


if __name__ == "__main__":
    unittest.main()
