"""FleetClaw slice 2: plan node -> fleet job channel -> run record.

The node side here is a faithful miniature of the slice-1 runner
contract (claim from queue/pending, extract inputs.tar.gz into a
scratch dir, run argv, post results/<run>/<node>/<job>/result.json
+ outputs/**). It proves the claw against the channel layout; the
real-fleet proof runs the same claw against live nodes
(scripts/fleet_claw_proof.py).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from freetalon.orchestrator.claws.fleet import (
    FleetClaw,
    FleetPlacementError,
    choose_node,
    register_fleet_claw,
)
from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    FleetJobsError,
    build_inputs_tar,
)


class SimulatedNode(threading.Thread):
    """One fleet node runner, per the slice-1 contract."""

    def __init__(self, root: Path, node: str, scratch: Path) -> None:
        super().__init__(daemon=True)
        self.root = root
        self.node = node
        self.scratch = scratch
        self.stop_flag = threading.Event()
        self.claimed: list[str] = []

    def stop(self) -> None:
        self.stop_flag.set()

    def run(self) -> None:
        pending = self.root / "queue" / "pending"
        while not self.stop_flag.is_set():
            jobs = sorted(p.name for p in pending.glob("*") if p.is_dir()) \
                if pending.is_dir() else []
            mine = [j for j in jobs if f"--{self.node}--" in j]
            if not mine:
                time.sleep(0.05)
                continue
            self._run_job(mine[0])

    def _run_job(self, job_id: str) -> None:
        src = self.root / "queue" / "pending" / job_id
        claimed = self.root / "queue" / "claimed" / job_id
        claimed.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, claimed)
        except OSError:
            return
        self.claimed.append(job_id)
        (claimed / "claimed.json").write_text(
            json.dumps({"claimed_at": time.time(), "node": self.node})
        )
        spec = json.loads((claimed / "spec.json").read_text())
        work = self.scratch / job_id
        work.mkdir(parents=True, exist_ok=True)
        inputs = claimed / "inputs.tar.gz"
        if inputs.exists():
            with tarfile.open(inputs, mode="r:*") as tf:
                tf.extractall(work, filter="data")
        env = dict(os.environ)
        env.update(spec.get("env") or {})
        env["FLEET_JOB_ID"] = job_id
        env["FLEET_JOB_NODE"] = self.node
        started = time.time()
        timed_out = False
        try:
            proc = subprocess.run(
                spec["argv"], cwd=work, env=env,
                capture_output=True, text=True,
                timeout=float(spec.get("timeout_s") or 3600),
            )
            exit_code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out, exit_code = True, None
            stdout = (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = (exc.stderr or b"").decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        result = {
            "job_id": job_id,
            "node": self.node,
            "hostname": self.node,
            "state": "done",
            "exit_code": exit_code,
            "timed_out": timed_out,
            "wall_s": round(time.time() - started, 2),
            "started_at": started,
            "finished_at": time.time(),
            "stdout_tail": stdout[-4000:],
            "stderr_tail": stderr[-4000:],
        }
        dest = self.root / "results" / spec["run_id"] / self.node / job_id
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True))
        (dest / "stdout.log").write_text(stdout)
        (dest / "stderr.log").write_text(stderr)
        outputs = work / "outputs"
        if outputs.is_dir():
            shutil.copytree(outputs, dest / "outputs", dirs_exist_ok=True)
        done = self.root / "queue" / "done" / job_id
        done.parent.mkdir(parents=True, exist_ok=True)
        os.replace(claimed, done)


def census_entry(cores, ram_mib, load, **extra):
    entry = {"cores": cores, "ram_mib": ram_mib,
             "metrics": {"cpu_load": load, "ram_pct": 10.0}}
    entry.update(extra)
    return entry


class FleetClawTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "fleet-jobs"
        self.workdir = base / "workdir"
        self.workdir.mkdir(parents=True)
        self.root.mkdir(parents=True)
        # Two healthy nodes: busy-big (load/core 0.9) vs idle-small (0.05).
        self.write_census({
            "node-busy": census_entry(32, 65536, 28.8),
            "node-idle": census_entry(8, 16384, 0.4),
            "node-dark": census_entry(64, 131072, 0.0),
        })
        self.write_seen(["node-busy", "node-idle"])
        self.dispatcher = FleetJobsDispatcher(self.root)
        self.claw = FleetClaw(self.dispatcher, wait_poll_s=0.05)
        self.nodes = []
        for name in ("node-busy", "node-idle"):
            node = SimulatedNode(self.root, name, base / f"scratch-{name}")
            node.start()
            self.nodes.append(node)
            self.addCleanup(node.stop)

    def write_census(self, census) -> None:
        (self.root / "nodes.json").write_text(json.dumps(census))

    def write_seen(self, names, age_s=0.0) -> None:
        seen = {n: time.time() - age_s for n in names}
        (self.root / "seen.json").write_text(json.dumps(seen))


class PlacementTests(FleetClawTestBase):
    def test_least_loaded_per_core_wins_not_biggest(self):
        name, _info = choose_node(
            self.dispatcher.load_census(), ["node-busy", "node-idle"])
        self.assertEqual(name, "node-idle")

    def test_requirements_filter_before_load(self):
        name, _info = choose_node(
            self.dispatcher.load_census(), ["node-busy", "node-idle"],
            min_cores=16)
        self.assertEqual(name, "node-busy")

    def test_dark_node_never_chosen(self):
        # node-dark is biggest and idle but its runner is not healthy.
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "print('hi')"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "placement-dark",
        })
        self.assertEqual(record["status"], "completed", record)
        self.assertNotEqual(record["fleet"]["node"], "node-dark")

    def test_gpu_requirement_fails_by_name_until_advertised(self):
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.dispatcher.load_census(),
                        ["node-busy", "node-idle"], require_gpu=True)
        self.assertIn("no GPU advertised in census", str(ctx.exception))
        census = self.dispatcher.load_census()
        census["node-busy"]["gpu"] = {"model": "test-gpu", "vram_mib": 8192}
        name, _info = choose_node(census, ["node-busy", "node-idle"],
                                  require_gpu=True)
        self.assertEqual(name, "node-busy")

    def test_no_healthy_runners_is_named_failure_not_exception(self):
        self.write_seen(["node-busy", "node-idle"], age_s=3600)
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "pass"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "placement-none",
        })
        self.assertEqual(record["status"], "failed")
        self.assertIn("no eligible node", record["error"])
        self.assertEqual(record["fleet"]["healthy_nodes"], [])


class ExecutionTests(FleetClawTestBase):
    def test_plan_node_end_to_end_artifacts_and_lineage(self):
        (self.workdir / "input.txt").write_text("seed-data\n")
        node = SimpleNamespace(
            id="transform",
            inputs={
                "argv": [sys.executable, "-c",
                         "import os,pathlib;"
                         "data=pathlib.Path('input.txt').read_text();"
                         "pathlib.Path('outputs').mkdir(exist_ok=True);"
                         "pathlib.Path('outputs/result.txt').write_text("
                         "data.upper()+os.environ['MODE']+'@'+os.environ['FLEET_JOB_NODE']);"
                         "pathlib.Path('outputs/extra.log').write_text('extra')"],
                "env": {"MODE": "fleet"},
                "input_files": ["input.txt"],
            },
            outputs=["result.txt"],
            timeout_s=60,
        )
        record = self.claw.execute_plan_node(
            node, run_id="run-42", workdir=self.workdir)
        self.assertEqual(record["status"], "completed", record)
        self.assertEqual(record["exit_code"], 0)
        # Declared output mapped back into the workdir.
        self.assertEqual(
            (self.workdir / "result.txt").read_text(),
            "SEED-DATA\nfleet@node-idle")
        # Undeclared artifact preserved under outputs/, not dropped.
        self.assertEqual(
            (self.workdir / "outputs" / "extra.log").read_text(), "extra")
        self.assertEqual(record["artifacts"]["result.txt"],
                         str(self.workdir / "result.txt"))
        # Lineage for the plan node's record.
        fleet = record["fleet"]
        self.assertEqual(fleet["run_id"], "run-42")
        self.assertEqual(fleet["plan_node"], "transform")
        self.assertEqual(fleet["node"], "node-idle")
        self.assertEqual(fleet["job_id"], "run-42--node-idle--0")
        self.assertEqual(fleet["job_state"], "done")
        self.assertEqual(fleet["placement"]["cores"], 8)
        # Channel contract on disk: manifest final + result.json.
        manifest = json.loads((self.root / "runs" / "run-42.json").read_text())
        self.assertEqual(manifest["final"], {"run-42--node-idle--0": "done"})
        self.assertEqual(manifest["lost"], [])
        result = json.loads(
            (self.root / "results" / "run-42" / "node-idle"
             / "run-42--node-idle--0" / "result.json").read_text())
        self.assertEqual(result["exit_code"], 0)

    def test_handler_form_declared_outputs_prefix(self):
        record = self.claw.handler({
            "fleet": {
                "argv": [sys.executable, "-c",
                         "import pathlib;pathlib.Path('outputs').mkdir(exist_ok=True);"
                         "pathlib.Path('outputs/a.txt').write_text('A')"],
                "outputs": ["outputs/a.txt"],
            },
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "handler-form",
        })
        self.assertEqual(record["status"], "completed", record)
        self.assertEqual((self.workdir / "outputs" / "a.txt").read_text(), "A")

    def test_nonzero_exit_is_failed_with_exit_code(self):
        record = self.claw.handler({
            "argv": [sys.executable, "-c",
                     "import sys;print('out');print('err',file=sys.stderr);sys.exit(3)"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "nonzero",
        })
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["exit_code"], 3)
        self.assertIn("exited 3", record["error"])
        self.assertIn("err", record["stderr"])

    def test_missing_declared_output_fails_by_name(self):
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "pass"],
            "outputs": ["never-written.txt"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "missing-output",
        })
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["missing_outputs"], ["never-written.txt"])
        self.assertIn("declared outputs are missing", record["error"])

    def test_missing_input_file_fails_before_submit(self):
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "pass"],
            "input_files": ["nope.txt"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "missing-input",
        })
        self.assertEqual(record["status"], "failed")
        self.assertIn("declared input file not found", record["error"])
        self.assertNotIn("job_id", record["fleet"])

    def test_no_argv_is_named_failure(self):
        record = self.claw.handler({
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "no-argv",
        })
        self.assertEqual(record["status"], "failed")
        self.assertIn("requires 'argv'", record["error"])

    def test_job_timeout_reports_timeout_status(self):
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "import time;time.sleep(30)"],
            "workdir": str(self.workdir), "timeout_s": 1,
            "run_id": "job-timeout",
        })
        self.assertEqual(record["status"], "timeout", record)
        self.assertIn("timed out", record["error"])


class DispatcherContractTests(FleetClawTestBase):
    def test_submit_spec_and_manifest_shapes_match_slice1(self):
        for node in self.nodes:
            node.stop()
        job_id = self.dispatcher.submit(
            "shape-run", "node-idle", ["echo", "hi"],
            env={"A": "1"}, inputs_tar=build_inputs_tar({"x.txt": b"x"}),
            timeout_s=99)
        self.assertEqual(job_id, "shape-run--node-idle--0")
        spec = json.loads(
            (self.root / "queue" / "pending" / job_id / "spec.json").read_text())
        self.assertEqual(
            set(spec),
            {"job_id", "run_id", "node", "argv", "env",
             "timeout_s", "submitted_at"})
        self.assertEqual(spec["argv"], ["echo", "hi"])
        manifest = json.loads((self.root / "runs" / "shape-run.json").read_text())
        self.assertEqual(manifest["jobs"][0]["job_id"], job_id)
        # Second submit to same node in same run increments the index.
        job2 = self.dispatcher.submit("shape-run", "node-idle", ["true"])
        self.assertEqual(job2, "shape-run--node-idle--1")

    def test_lost_job_declared_by_claim_age(self):
        for node in self.nodes:
            node.stop()
        job_id = self.dispatcher.submit(
            "lost-run", "node-idle", ["sleep", "300"], timeout_s=10)
        claimed = self.root / "queue" / "claimed" / job_id
        claimed.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.root / "queue" / "pending" / job_id, claimed)
        (claimed / "claimed.json").write_text(
            json.dumps({"claimed_at": time.time() - 10000}))
        outcome = self.dispatcher.wait(
            "lost-run", timeout_s=5, lost_after_s=60, poll_s=0.05)
        self.assertEqual(outcome["states"][job_id], "lost")
        self.assertEqual(outcome["lost"], [job_id])
        manifest = json.loads((self.root / "runs" / "lost-run.json").read_text())
        self.assertEqual(manifest["final"][job_id], "lost")

    def test_dead_channel_fail_fast(self):
        for node in self.nodes:
            node.stop()
        dispatcher = FleetJobsDispatcher(
            self.root, server_alive=lambda: False)
        dispatcher.submit("dead-run", "node-idle", ["true"])
        outcome = dispatcher.wait(
            "dead-run", timeout_s=30, dead_after_s=0.1, poll_s=0.05)
        self.assertTrue(outcome["infra_dead"])

    def test_inputs_tar_rejects_escapes(self):
        with self.assertRaises(FleetJobsError):
            build_inputs_tar({"../evil": b"x"})
        with self.assertRaises(FleetJobsError):
            build_inputs_tar({"/abs": b"x"})
        data = build_inputs_tar({"a/b.txt": b"hi"})
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            self.assertEqual(tf.getnames(), ["a/b.txt"])


class RegistrationTests(unittest.TestCase):
    def test_register_fleet_claw_registers_fleet_capability(self):
        registered = {}

        class FakeRegistry:
            def register(self, capability, handler):
                registered[capability] = handler

        claw = register_fleet_claw(FakeRegistry())
        self.assertIn("fleet", registered)
        self.assertEqual(registered["fleet"], claw.handler)


if __name__ == "__main__":
    unittest.main()


# --- QUEUE O slice 1: spare-class jobs on live telemetry (2026-12-23) ---

def telemetry_entry(load1, cpu_busy_pct=5.0, mem_avail_pct=80.0,
                    gpu_pct=None, age_s=0.0):
    return {"load1": load1, "cpu_busy_pct": cpu_busy_pct,
            "mem_avail_pct": mem_avail_pct, "gpu_pct": gpu_pct,
            "ts": time.time() - age_s}


class LiveTelemetryPlacementTests(FleetClawTestBase):
    def test_fresh_telemetry_overrides_stale_census_load(self):
        # Census says node-busy is loaded (0.9/core) and node-idle is
        # idle (0.05/core); live telemetry says the opposite. Fresh
        # telemetry (<=90s) must win for firm placement.
        telemetry = {"node-busy": telemetry_entry(0.32),
                     "node-idle": telemetry_entry(7.2)}
        name, info = choose_node(
            self.dispatcher.load_census(), ["node-busy", "node-idle"],
            telemetry=telemetry)
        self.assertEqual(name, "node-busy")
        self.assertIn("live", info)

    def test_stale_telemetry_ignored_census_wins(self):
        telemetry = {"node-busy": telemetry_entry(0.32, age_s=3600),
                     "node-idle": telemetry_entry(7.2, age_s=3600)}
        name, _info = choose_node(
            self.dispatcher.load_census(), ["node-busy", "node-idle"],
            telemetry=telemetry)
        self.assertEqual(name, "node-idle")

    def test_dispatcher_loads_telemetry_file(self):
        payload = {"node-idle": telemetry_entry(0.4)}
        (self.root / "telemetry.json").write_text(json.dumps(payload))
        loaded = self.dispatcher.load_telemetry()
        self.assertEqual(loaded["node-idle"]["load1"], 0.4)
        # Absent file is an empty dict, never an exception.
        (self.root / "telemetry.json").unlink()
        self.assertEqual(self.dispatcher.load_telemetry(), {})


class SparePlacementTests(FleetClawTestBase):
    def setUp(self):
        super().setUp()
        # node-pool: census-idle donor; node-hot: census-idle but live-hot.
        census = self.dispatcher.load_census()
        census["node-pool"] = census_entry(8, 32768, 0.0,
                                           node_policy="spare-only")
        census["node-hot"] = census_entry(8, 32768, 0.0)
        census["node-none"] = census_entry(8, 32768, 0.0,
                                            node_policy="none")
        self.write_census(census)
        self.write_seen(["node-busy", "node-idle", "node-pool",
                         "node-hot", "node-none"])
        self.telemetry = {
            "node-pool": telemetry_entry(0.8),   # 0.1/core: cool
            "node-hot": telemetry_entry(7.2),    # 0.9/core: hot
            "node-none": telemetry_entry(0.0),
            "node-idle": telemetry_entry(0.4),
            "node-busy": telemetry_entry(28.8),
        }

    def test_spare_eligible_on_cool_live_telemetry(self):
        name, _info = choose_node(
            self.dispatcher.load_census(),
            ["node-pool", "node-hot", "node-none"],
            telemetry=self.telemetry, job_class="spare",
            spare_max_load_per_core=0.5)
        self.assertEqual(name, "node-pool")

    def test_spare_ineligible_on_hot_live_telemetry(self):
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.dispatcher.load_census(), ["node-hot"],
                        telemetry=self.telemetry, job_class="spare",
                        spare_max_load_per_core=0.5)
        self.assertIn("spare", str(ctx.exception))
        self.assertIn("node-hot", str(ctx.exception))

    def test_spare_requires_fresh_telemetry_not_census(self):
        # node-pool census load is 0.0 but there is no live telemetry:
        # a spare job must fail by name, never trust the stale census.
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.dispatcher.load_census(), ["node-pool"],
                        telemetry={}, job_class="spare",
                        spare_max_load_per_core=0.5)
        self.assertIn("no fresh telemetry", str(ctx.exception))

    def test_node_policy_none_excluded_for_both_classes(self):
        for cls in ("firm", "spare"):
            with self.assertRaises(FleetPlacementError) as ctx:
                choose_node(self.dispatcher.load_census(), ["node-none"],
                            telemetry=self.telemetry, job_class=cls,
                            spare_max_load_per_core=0.5)
            self.assertIn("node_policy=none", str(ctx.exception))

    def test_spare_only_node_rejects_firm_accepts_spare(self):
        with self.assertRaises(FleetPlacementError) as ctx:
            choose_node(self.dispatcher.load_census(), ["node-pool"],
                        telemetry=self.telemetry, job_class="firm")
        self.assertIn("spare-only", str(ctx.exception))
        name, _info = choose_node(
            self.dispatcher.load_census(), ["node-pool"],
            telemetry=self.telemetry, job_class="spare",
            spare_max_load_per_core=0.5)
        self.assertEqual(name, "node-pool")

    def test_spare_claw_end_to_end_spec_carries_placement(self):
        (self.root / "telemetry.json").write_text(
            json.dumps(self.telemetry))
        record = self.claw.handler({
            "argv": [sys.executable, "-c", "print(chr(115))"],
            "job_class": "spare", "spare_max_load_per_core": 0.5,
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "spare-e2e",
        })
        # SimulatedNode claims by node name in the job id; only
        # node-busy/node-idle have simulated runners, and node-idle is
        # spare-eligible (cool telemetry, policy firm). The job must
        # land there and its spec must carry the placement block.
        self.assertEqual(record["status"], "completed", record)
        self.assertEqual(record["fleet"]["node"], "node-idle")
        self.assertEqual(record["fleet"]["placement"]["class"], "spare")
        job_id = record["fleet"]["job_id"]
        spec = json.loads(
            (self.root / "queue" / "done" / job_id / "spec.json")
            .read_text())
        self.assertEqual(spec["placement"]["class"], "spare")
        self.assertEqual(
            spec["placement"]["spare"]["max_load_per_core"], 0.5)
        self.assertEqual(spec["placement"]["spare"]["yield"], "kill")


class SpareYieldHelperTests(unittest.TestCase):
    def test_yield_due_after_two_consecutive_hot_samples(self):
        from freetalon.orchestrator.fleet_jobs import spare_yield_due
        self.assertFalse(spare_yield_due([0.9], 0.5))
        self.assertFalse(spare_yield_due([0.9, 0.1], 0.5))
        self.assertFalse(spare_yield_due([0.1, 0.9], 0.5))
        self.assertTrue(spare_yield_due([0.9, 0.9], 0.5))
        self.assertTrue(spare_yield_due([0.1, 0.9, 0.7], 0.5))
        self.assertFalse(spare_yield_due([], 0.5))

    def test_submit_rejects_unknown_job_class_by_name(self):
        with TemporaryDirectory() as tmp:
            dispatcher = FleetJobsDispatcher(Path(tmp))
            with self.assertRaises(FleetJobsError):
                dispatcher.submit("bad-class", "node-x", ["true"],
                                  placement={"class": "platinum"})
            with self.assertRaises(FleetJobsError):
                dispatcher.submit(
                    "bad-ceiling", "node-x", ["true"],
                    placement={"class": "spare",
                               "spare": {"max_load_per_core": 0}})
