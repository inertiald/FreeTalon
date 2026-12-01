from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.host_profile import ScreeningHostProfile
from freetalon.screening.results_collection import (
    RESULTS_MANIFEST_NAME,
    aggregate_collected,
    build_results_manifest,
    classify_result,
    enrich_run_record,
    ingest_bundle,
    verify_results_bundle,
    write_results_bundle,
)

SEEKER7 = ScreeningHostProfile()
FLEET = ScreeningHostProfile(host_id="freetalon-187", ollama_model="qwen3.8:27b")
HEAD = "a" * 40


def make_record(task="a", head=HEAD, run_index=0, total=10, passed=7):
    return {
        "task": task,
        "head": head,
        "run_index": run_index,
        "worktree": "/home/seeker/freetalon-workspace/tools/heldout/worktrees/a-x-run0",
        "loop_run_id": "run-1",
        "plan_status": "completed",
        "loop_wall_seconds": 1.0,
        "total_wall_seconds": 2.0,
        "score": {
            "total": total,
            "passed": passed,
            "failed_tests": [],
            "error_tests": [],
            "per_test": {},
        },
        "failure_classification": None,
        "classification_notes": None,
    }


def make_results(root: Path) -> Path:
    results = root / "results"
    results.mkdir(parents=True)
    (results / f"a-{HEAD[:8]}-run0.json").write_text(json.dumps(make_record()))
    (results / f"b-{HEAD[:8]}-run1.json").write_text(
        json.dumps(make_record(task="b", run_index=1, total=8, passed=8))
    )
    (results / "batch.tally").write_text("a: 7/10\nb: 8/8\n")
    (results / "worktrees").mkdir()
    (results / "worktrees" / "junk.json").write_text("{}")
    return results


class EnrichTests(unittest.TestCase):
    def test_adds_host_id_and_strips_absolute_worktree(self) -> None:
        record = make_record()
        enriched = enrich_run_record(record, FLEET)
        self.assertEqual(enriched["host_id"], "freetalon-187")
        self.assertEqual(enriched["worktree"], "a-x-run0")
        self.assertNotIn("host_id", record)  # input not mutated

    def test_classify(self) -> None:
        self.assertEqual(classify_result("a-x-run0.json"), "run-record")
        self.assertEqual(classify_result("batch.tally"), "tally")
        with self.assertRaises(ValueError):
            classify_result("notes.txt")


class ManifestTests(unittest.TestCase):
    def test_manifest_identity_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            manifest = build_results_manifest(results, FLEET, screening_head=HEAD)
            paths = [f["path"] for f in manifest["files"]]
            self.assertEqual(manifest["host_id"], "freetalon-187")
            self.assertEqual(manifest["screening_head"], HEAD)
            self.assertEqual(len(paths), 3)
            self.assertFalse(any(p.startswith("worktrees/") for p in paths))

    def test_manifest_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            a = build_results_manifest(results, FLEET, screening_head=HEAD)
            b = build_results_manifest(results, FLEET, screening_head=HEAD)
            self.assertEqual(a, b)

    def test_host_or_head_changes_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            a = build_results_manifest(results, FLEET, screening_head=HEAD)
            b = build_results_manifest(results, SEEKER7, screening_head=HEAD)
            c = build_results_manifest(results, FLEET, screening_head="b" * 40)
            self.assertNotEqual(a["bundle_sha256"], b["bundle_sha256"])
            self.assertNotEqual(a["bundle_sha256"], c["bundle_sha256"])

    def test_misattributed_record_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = Path(tmp) / "results"
            results.mkdir()
            record = make_record()
            record["host_id"] = "some-other-host"
            (results / "a-x-run0.json").write_text(json.dumps(record))
            with self.assertRaises(ValueError):
                build_results_manifest(results, FLEET)

    def test_no_absolute_paths_in_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            bundle = Path(tmp) / "r.tar.gz"
            write_results_bundle(results, bundle, FLEET, screening_head=HEAD)
            with tarfile.open(bundle, "r:gz") as tar:
                for member in tar.getmembers():
                    data = tar.extractfile(member).read()
                    self.assertNotIn(b"/home/seeker", data)
                    self.assertNotIn(b"/home/node", data)


class BundleTests(unittest.TestCase):
    def test_roundtrip_verify_and_ingest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            bundle = Path(tmp) / "r.tar.gz"
            written = write_results_bundle(results, bundle, FLEET, screening_head=HEAD)
            verified = verify_results_bundle(bundle)
            self.assertEqual(written["bundle_sha256"], verified["bundle_sha256"])
            collection = Path(tmp) / "collected"
            ingest_bundle(bundle, collection)
            landed = collection / "freetalon-187" / f"a-{HEAD[:8]}-run0.json"
            record = json.loads(landed.read_text())
            self.assertEqual(record["host_id"], "freetalon-187")
            self.assertEqual(record["worktree"], "a-x-run0")
            # Re-ingest of identical bytes is idempotent.
            ingest_bundle(bundle, collection)

    def test_ingest_collision_with_different_bytes_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            bundle = Path(tmp) / "r.tar.gz"
            write_results_bundle(results, bundle, FLEET, screening_head=HEAD)
            collection = Path(tmp) / "collected"
            ingest_bundle(bundle, collection)
            target = collection / "freetalon-187" / "batch.tally"
            target.write_text("tampered tally\n")
            with self.assertRaises(ValueError):
                ingest_bundle(bundle, collection)

    def test_tampered_file_fails_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            bundle = Path(tmp) / "r.tar.gz"
            write_results_bundle(results, bundle, FLEET)
            raw = {}
            with tarfile.open(bundle, "r:gz") as tar:
                for m in tar.getmembers():
                    raw[m.name] = tar.extractfile(m).read()
            raw["results/batch.tally"] = b"tampered\n"
            evil = Path(tmp) / "evil.tar.gz"
            with tarfile.open(evil, "w:gz") as tar:
                for name, data in raw.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            with self.assertRaises(ValueError):
                verify_results_bundle(evil)

    def test_traversal_member_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = make_results(Path(tmp))
            bundle = Path(tmp) / "r.tar.gz"
            manifest = write_results_bundle(results, bundle, FLEET)
            evil = Path(tmp) / "evil2.tar.gz"
            with tarfile.open(evil, "w:gz") as tar:
                data = json.dumps(manifest).encode()
                info = tarfile.TarInfo(RESULTS_MANIFEST_NAME)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
                info = tarfile.TarInfo("results/../escape.json")
                info.size = 3
                tar.addfile(info, io.BytesIO(b"bad"))
            with self.assertRaises(ValueError):
                verify_results_bundle(evil)


class AggregateTests(unittest.TestCase):
    def test_aggregate_across_hosts_and_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collection = Path(tmp) / "collected"
            for profile in (FLEET, SEEKER7):
                results = make_results(Path(tmp) / profile.host_id)
                bundle = Path(tmp) / f"{profile.host_id}.tar.gz"
                write_results_bundle(results, bundle, profile, screening_head=HEAD)
                ingest_bundle(bundle, collection)
            agg = aggregate_collected(collection)
            self.assertEqual(agg["overall"]["runs"], 4)
            self.assertEqual(agg["overall"]["score_total"], 36)
            self.assertEqual(agg["overall"]["score_passed"], 30)
            self.assertEqual(agg["hosts"]["freetalon-187"]["tasks"]["a"]["runs"], 1)
            self.assertEqual(agg["duplicates"], [])
            # A duplicate record under the same host is flagged, not
            # double-counted.
            dup_dir = collection / "freetalon-187" / "again"
            dup_dir.mkdir()
            src = collection / "freetalon-187" / f"a-{HEAD[:8]}-run0.json"
            (dup_dir / "dup.json").write_text(src.read_text())
            agg2 = aggregate_collected(collection)
            self.assertEqual(agg2["overall"]["runs"], 4)
            self.assertEqual(len(agg2["duplicates"]), 1)


if __name__ == "__main__":
    unittest.main()
