"""Hermetic unit tests for scripts/cleanroom_provenance.py."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cleanroom_provenance as cp  # noqa: E402


class TestCleanroomProvenance(unittest.TestCase):
    def test_sha256_file_deterministic_and_exact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = Path(tmp) / "cleanroom-node-run.sh"
            payload = b"#!/usr/bin/env bash\nset -euo pipefail\necho ok\n"
            runner.write_bytes(payload)

            digest, size = cp.sha256_file(runner)
            self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
            self.assertEqual(size, len(payload))

            with self.assertRaises(FileNotFoundError):
                cp.sha256_file(Path(tmp) / "does-not-exist.sh")

    def test_stamp_creates_driver_log_and_result_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = root / "cleanroom-node-run.sh"
            driver = root / "cleanroom-gate.sh"
            runner.write_text("#!/bin/sh\necho v4\n", encoding="utf-8")
            driver.write_text("#!/bin/sh\necho driver\n", encoding="utf-8")
            run_dir = root / "run_20270101"

            prov = cp.stamp_run_dir(
                run_dir,
                runner,
                commit_sha="c369901",
                node_id="9c00",
                driver_path=driver,
                work_dir="/var/tmp/cleanroom-work",
                tmpdir="/var/lib/freetalon/cleanroom-tmp",
                sys_path_0="/opt/cleanroom-venv/bin",
                recorded_at_utc="2027-01-01T19:00:00Z",
            )

            self.assertTrue(prov.geometry["geometry_ok"])
            self.assertEqual(prov.geometry["hazards"], [])

            log_text = (run_dir / "driver.log").read_text(encoding="utf-8")
            self.assertIn("CLEANROOM_PROVENANCE", log_text)
            self.assertIn(f"runner_sha256={prov.runner_sha256}", log_text)
            self.assertIn(f"driver_sha256={prov.driver_sha256}", log_text)
            self.assertIn("geometry_ok=true", log_text)

            result_obj = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result_obj["runner_sha256"], prov.runner_sha256)
            self.assertEqual(result_obj["commit"], "c369901")
            self.assertEqual(
                result_obj["runner_provenance"]["driver_sha256"],
                prov.driver_sha256,
            )

    def test_stamp_preserves_existing_result_json_and_appends_driver_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = root / "cleanroom-node-run.sh"
            runner.write_text("#!/bin/sh\necho v4\n", encoding="utf-8")
            run_dir = root / "run_existing"
            run_dir.mkdir()

            (run_dir / "driver.log").write_text("LAUNCH commit=c369901\n", encoding="utf-8")
            (run_dir / "result.json").write_text(
                json.dumps({"ran": 3515, "failures": 0, "errors": 0, "skipped": 14}),
                encoding="utf-8",
            )

            prov = cp.stamp_run_dir(run_dir, runner, commit_sha="c369901", node_id="9c2c")

            log_lines = (run_dir / "driver.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(log_lines), 2)
            self.assertEqual(log_lines[0], "LAUNCH commit=c369901")
            self.assertTrue(log_lines[1].startswith("CLEANROOM_PROVENANCE "))

            result_obj = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result_obj["ran"], 3515)
            self.assertEqual(result_obj["skipped"], 14)
            self.assertEqual(result_obj["runner_sha256"], prov.runner_sha256)

    def test_geometry_detects_v3_tmpdir_and_syspath_hazards(self) -> None:
        geom = cp.evaluate_geometry(
            work_dir="/var/lib/freetalon/cr-work",
            tmpdir="/var/lib/freetalon/cr-work/tmp",
            sys_path_0="/var/lib/freetalon/cr-work",
        )
        self.assertFalse(geom["geometry_ok"])
        self.assertFalse(geom["tmpdir_outside_workdir"])
        self.assertFalse(geom["sys_path_isolated"])
        self.assertEqual(
            geom["hazards"],
            ["tmpdir_inside_workdir", "sys_path_0_in_workdir"],
        )

    def test_compare_detects_runner_drift_without_archaeology(self) -> None:
        """Models the c369901 212632 (v3) vs 220614 (v4) variance diagnosis."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner_v3 = root / "cleanroom-node-run.v3.sh"
            runner_v4 = root / "cleanroom-node-run.v4.sh"
            runner_v3.write_text("#!/bin/sh\nexport TMPDIR=$WORKDIR/tmp\n", encoding="utf-8")
            runner_v4.write_text("#!/bin/sh\nexport TMPDIR=/tmp/cr-isolated\n", encoding="utf-8")

            run_a = root / "run_212632"
            run_b = root / "run_220614"
            cp.stamp_run_dir(
                run_a,
                runner_v3,
                commit_sha="c369901",
                node_id="9c00",
                work_dir="/var/lib/freetalon/cr-work",
                tmpdir="/var/lib/freetalon/cr-work/tmp",
                sys_path_0="/var/lib/freetalon/cr-work",
            )
            cp.stamp_run_dir(
                run_b,
                runner_v4,
                commit_sha="c369901",
                node_id="9c00",
                work_dir="/var/lib/freetalon/cr-work",
                tmpdir="/var/lib/freetalon/cr-isolated",
                sys_path_0="/opt/venv/bin",
            )

            report = cp.compare_runs(run_a, run_b)
            self.assertEqual(report["verdict"], "RUNNER_DRIFT")
            self.assertTrue(report["same_commit"])
            self.assertTrue(report["run_a"]["log_json_consistent"])
            self.assertTrue(report["run_b"]["log_json_consistent"])

    def test_compare_reports_same_runner_clean_geometry_defect_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = root / "cleanroom-node-run.sh"
            runner.write_text("#!/bin/sh\necho v4\n", encoding="utf-8")

            # 1. Missing provenance (legacy run dir)
            legacy = root / "legacy_run"
            legacy.mkdir()
            (legacy / "result.json").write_text('{"ran": 3515}', encoding="utf-8")
            stamped = root / "stamped_run"
            cp.stamp_run_dir(stamped, runner, commit_sha="565a61b", node_id="9c00")
            self.assertEqual(cp.compare_runs(legacy, stamped)["verdict"], "PROVENANCE_MISSING")

            # 2. Same runner + clean geometry
            stamped_2 = root / "stamped_run_2"
            cp.stamp_run_dir(
                stamped_2,
                runner,
                commit_sha="565a61b",
                node_id="9c2c",
                work_dir="/var/tmp/work",
                tmpdir="/var/lib/freetalon/isolated",
                sys_path_0="/opt/venv/bin",
            )
            self.assertEqual(
                cp.compare_runs(stamped, stamped_2)["verdict"],
                "SAME_RUNNER_CLEAN",
            )

            # 3. Same runner + geometry defect
            bad_geom = root / "bad_geom_run"
            cp.stamp_run_dir(
                bad_geom,
                runner,
                commit_sha="565a61b",
                node_id="9c2c",
                work_dir="/var/tmp/work",
                tmpdir="/var/tmp/work/tmp",
            )
            self.assertEqual(
                cp.compare_runs(stamped, bad_geom)["verdict"],
                "GEOMETRY_DEFECT",
            )

    def test_cli_stamp_and_compare_json_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = root / "cleanroom-node-run.sh"
            runner.write_text("#!/bin/sh\necho v4\n", encoding="utf-8")
            run_a = root / "a"
            run_b = root / "b"

            buf_a = io.StringIO()
            with redirect_stdout(buf_a):
                rc_a = cp.main(
                    [
                        "stamp",
                        "--run-dir",
                        str(run_a),
                        "--runner",
                        str(runner),
                        "--commit",
                        "565a61b",
                        "--node",
                        "9c00",
                        "--json",
                    ]
                )
            self.assertEqual(rc_a, 0)
            parsed_a = json.loads(buf_a.getvalue())
            self.assertEqual(parsed_a["commit_sha"], "565a61b")

            buf_b = io.StringIO()
            with redirect_stdout(buf_b):
                rc_b = cp.main(
                    [
                        "stamp",
                        "--run-dir",
                        str(run_b),
                        "--runner",
                        str(runner),
                        "--commit",
                        "565a61b",
                        "--node",
                        "9c2c",
                        "--json",
                    ]
                )
            self.assertEqual(rc_b, 0)

            buf_cmp = io.StringIO()
            with redirect_stdout(buf_cmp):
                rc_cmp = cp.main(
                    [
                        "compare",
                        "--run-a",
                        str(run_a),
                        "--run-b",
                        str(run_b),
                        "--json",
                    ]
                )
            self.assertEqual(rc_cmp, 0)
            cmp_obj = json.loads(buf_cmp.getvalue())
            self.assertEqual(cmp_obj["verdict"], "SAME_RUNNER_CLEAN")


if __name__ == "__main__":
    unittest.main()
