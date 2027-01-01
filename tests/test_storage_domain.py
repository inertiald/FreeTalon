"""Hermetic unit tests for freetalon.storage (Fleet Storage Domain Phase 1)."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.storage import (
    ArtifactManifest,
    ArtifactRecord,
    DeclarationError,
    IntegrityError,
    LocalCASBackend,
    StorageClass,
    StorageNeed,
    configure_backend,
    verify_and_migrate_keep_set,
)
from freetalon.storage.__main__ import main as storage_cli_main


class TestStorageSchemaGuards(unittest.TestCase):
    def test_storage_need_accepts_logical_endpoint_and_rejects_machine_names(self) -> None:
        need = StorageNeed(
            tenant="freetalon-core",
            endpoint="storage://artifacts/keep-set",
            schema_uri="freetalon.artifact/v1",
            storage_class="cold",
            retention_days=365,
        )
        self.assertEqual(need.storage_class, StorageClass.COLD)
        self.assertEqual(need.to_dict()["endpoint"], "storage://artifacts/keep-set")

        for bad_endpoint in (
            "storage://seeker7/artifacts",
            "storage://freetalon-8abf/data",
            "https://10.50.0.187/cas",
            "ftp://artifacts/bad-scheme",
        ):
            with self.assertRaises(DeclarationError):
                StorageNeed(
                    tenant="freetalon-core",
                    endpoint=bad_endpoint,
                    schema_uri="freetalon.artifact/v1",
                )

        with self.assertRaises(DeclarationError):
            StorageNeed(
                tenant="seeker88",
                endpoint="storage://artifacts/keep-set",
                schema_uri="freetalon.artifact/v1",
            )

    def test_backend_config_rejects_ephemeral_vm_paths_and_routes_local_disk(self) -> None:
        with self.assertRaises(DeclarationError):
            configure_backend({"kind": "local_disk", "root": "/home/hatch/storage"})

        with self.assertRaises(DeclarationError):
            configure_backend({"kind": "local_disk", "root": "/var/lib/muse_vm/cas"})

        with self.assertRaises(NotImplementedError):
            configure_backend(
                {"kind": "fleet_pool", "endpoint": "storage://fleet-pool/default"}
            )

        with tempfile.TemporaryDirectory() as tmp:
            backend = configure_backend({"kind": "local_disk", "root": tmp})
            self.assertIsInstance(backend, LocalCASBackend)


class TestLocalCASBackendAndLineage(unittest.TestCase):
    def test_put_get_dedup_verify_and_corruption_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cas = LocalCASBackend(tmp)
            payload = b"freetalon-lineage-artifact-bytes\n"
            expected_sha = hashlib.sha256(payload).hexdigest()

            rec1 = cas.put(
                payload,
                tenant="freetalon-core",
                logical_name="runs/run-001/lineage.json",
                schema_uri="freetalon.lineage/v1",
                storage_class=StorageClass.HOT,
                tags=("keep-set", "verified", "keep-set"),
                provenance={"source": "unit-test"},
            )
            self.assertEqual(rec1.sha256, expected_sha)
            self.assertEqual(rec1.tags, ("keep-set", "verified"))
            self.assertTrue(cas.verify(expected_sha))
            self.assertEqual(cas.get(expected_sha), payload)

            # Idempotent deduplication on identical bytes.
            rec2 = cas.put(
                payload,
                tenant="freetalon-core",
                logical_name="runs/run-001/lineage.json",
                schema_uri="freetalon.lineage/v1",
                storage_class=StorageClass.COLD,
            )
            self.assertEqual(rec2.sha256, expected_sha)
            self.assertEqual(cas.stat(expected_sha).storage_class, StorageClass.COLD)

            # Tampering on disk must be detected by both verify() and get().
            obj_path = (
                Path(tmp)
                / "objects"
                / "sha256"
                / expected_sha[:2]
                / expected_sha[2:4]
                / expected_sha
            )
            obj_path.write_bytes(b"corrupted-bytes")
            self.assertFalse(cas.verify(expected_sha))
            with self.assertRaises(IntegrityError):
                cas.get(expected_sha)

            self.assertTrue(cas.delete(expected_sha))
            self.assertIsNone(cas.stat(expected_sha))
            self.assertFalse(cas.delete(expected_sha))

    def test_manifest_sha256_is_order_independent_and_roundtrips(self) -> None:
        a = ArtifactRecord(
            sha256=hashlib.sha256(b"alpha").hexdigest(),
            size_bytes=5,
            tenant="freetalon-core",
            logical_name="a.bin",
            schema_uri="freetalon.artifact/v1",
            storage_class=StorageClass.HOT,
        )
        b = ArtifactRecord(
            sha256=hashlib.sha256(b"beta").hexdigest(),
            size_bytes=4,
            tenant="freetalon-core",
            logical_name="b.bin",
            schema_uri="freetalon.artifact/v1",
            storage_class=StorageClass.COLD,
        )
        m1 = ArtifactManifest(
            tenant="freetalon-core", endpoint="storage://artifacts", entries=(a, b)
        )
        m2 = ArtifactManifest(
            tenant="freetalon-core", endpoint="storage://artifacts", entries=(b, a)
        )
        self.assertEqual(m1.manifest_sha256(), m2.manifest_sha256())
        self.assertEqual(m1.total_bytes(), 9)

        restored = ArtifactManifest.from_dict(m1.to_dict())
        self.assertEqual(restored.manifest_sha256(), m1.manifest_sha256())


class TestKeepSetMigrationAndCLI(unittest.TestCase):
    def test_non_destructive_keep_set_migration_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "keep_set"
            src_dir.mkdir()
            f1 = src_dir / "report.json"
            f2 = src_dir / "snapshot.bin"
            f1.write_text('{"ok": true}\n', encoding="utf-8")
            f2.write_bytes(b"\x00\x01\x02\x03")

            cas = LocalCASBackend(root / "cas")

            # Dry-run writes nothing to CAS.
            dry = verify_and_migrate_keep_set(
                [f1, f2],
                cas,
                tenant="freetalon-core",
                endpoint="storage://artifacts/keep-set",
                schema_uri="freetalon.keep/v1",
                storage_class=StorageClass.COLD,
                base_dir=src_dir,
                dry_run=True,
            )
            self.assertTrue(dry.all_verified)
            self.assertIsNone(dry.manifest)
            self.assertEqual(cas.list_artifacts(), [])

            # Real migration ingests, verifies read-back, and leaves sources intact.
            real = verify_and_migrate_keep_set(
                [f1, f2],
                cas,
                tenant="freetalon-core",
                endpoint="storage://artifacts/keep-set",
                schema_uri="freetalon.keep/v1",
                storage_class=StorageClass.COLD,
                base_dir=src_dir,
                tags=("audit-keep",),
                dry_run=False,
            )
            self.assertTrue(real.all_verified)
            self.assertIsNotNone(real.manifest)
            self.assertEqual(len(real.items), 2)
            self.assertTrue(f1.exists() and f2.exists())
            self.assertEqual(
                len(cas.list_artifacts(tenant="freetalon-core", storage_class="cold")), 2
            )
            self.assertEqual(
                len(cas.list_artifacts(tenant="freetalon-core", storage_class="hot")), 0
            )

            # CLI round-trip: put, verify, list, manifest.
            cli_cas = root / "cli_cas"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = storage_cli_main(
                    [
                        "--root",
                        str(cli_cas),
                        "put",
                        str(f1),
                        "--tenant",
                        "freetalon-core",
                        "--schema",
                        "freetalon.keep/v1",
                        "--storage-class",
                        "hot",
                    ]
                )
            self.assertEqual(rc, 0)
            put_out = json.loads(buf.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = storage_cli_main(
                    ["--root", str(cli_cas), "verify", put_out["sha256"]]
                )
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["verified"])

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = storage_cli_main(
                    [
                        "--root",
                        str(cli_cas),
                        "manifest",
                        "--tenant",
                        "freetalon-core",
                        "--endpoint",
                        "storage://artifacts/cli",
                    ]
                )
            self.assertEqual(rc3, 0)
            mf_out = json.loads(buf3.getvalue())
            self.assertEqual(mf_out["artifact_count"], 1)
            self.assertEqual(len(mf_out["manifest_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
