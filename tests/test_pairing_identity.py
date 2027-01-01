"""Hermetic unit tests for freetalon.pairing.identity (M6 pairing-name <-> machine-id table)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from freetalon.pairing.identity import (
    IdentityTable,
    IdentityTableCorruptError,
    build_identity_table,
    build_identity_table_from_files,
    derive_fleet_name,
    is_generic_hostname,
    normalize_mac,
    normalize_machine_id,
    parse_nodes_yaml,
)


MID_8ABF = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
MID_77FA = "11223344556677889900aabbccddeeff"
MID_CCB0 = "fedcba9876543210fedcba9876543210"
MID_DUP = "a1b2c3d4000000000000000000000001"  # shares 8-char digest_key with MID_8ABF


def _sample_store() -> dict:
    return {
        "version": 1,
        "records": {
            "FT-1001": {
                "code": "FT-1001",
                "status": "claimed",
                "machine_id": MID_8ABF,
                "hostname": "freetalon-node",
                "mac": "AA:BB:CC:DD:8A:BF",
                "nonce": "00112233445566778899aabbccddeeff",
                "credentials": {"secret_token": "MUST_NEVER_LEAK"},
                "created_at": 1000.0,
                "confirmed_at": 1010.0,
                "claimed_at": 1020.0,
            },
            # Re-claim of the same machine_id with a newer timestamp wins.
            "FT-1002": {
                "code": "FT-1002",
                "status": "claimed",
                "machine_id": MID_8ABF,
                "hostname": "freetalon-node",
                "mac": "aa-bb-cc-dd-8a-bf",
                "nonce": "ffeeddccbbaa99887766554433221100",
                "credentials": {"secret_token": "ALSO_SECRET"},
                "created_at": 2000.0,
                "confirmed_at": 2010.0,
                "claimed_at": 2020.0,
            },
            # Claimed node not yet in nodes.yaml -> name derived from MAC.
            "FT-1003": {
                "code": "FT-1003",
                "status": "claimed",
                "machine_id": MID_77FA,
                "hostname": "freetalon-node",
                "mac": "de:ad:be:ef:77:fa",
                "created_at": 1500.0,
                "claimed_at": 1550.0,
            },
            # Pending record must be ignored by default.
            "FT-1004": {
                "code": "FT-1004",
                "status": "pending",
                "machine_id": MID_CCB0,
                "hostname": "freetalon-node",
                "mac": "10:20:30:40:cc:b0",
                "created_at": 1600.0,
                "claimed_at": None,
            },
        },
    }


_SAMPLE_NODES_YAML = """\
# Fleet provisioning node map
nodes:
  - mac: "aa:bb:cc:dd:8a:bf"
    name: freetalon-8abf
    mode: compute
  - mac: "10:20:30:40:cc:b0"
    name: freetalon-ccb0
    mode: compute
"""


class TestNormalizationHelpers(unittest.TestCase):
    def test_mac_and_machine_id_normalization(self):
        self.assertEqual(normalize_mac("AA-BB-CC-DD-8A-BF"), "aa:bb:cc:dd:8a:bf")
        self.assertEqual(normalize_mac("aabb.ccdd.8abf"), "aa:bb:cc:dd:8a:bf")
        self.assertIsNone(normalize_mac("not-a-mac"))
        self.assertEqual(normalize_machine_id(MID_8ABF.upper()), MID_8ABF)
        self.assertIsNone(normalize_machine_id("short"))
        self.assertEqual(derive_fleet_name("AA:BB:CC:DD:8A:BF"), "freetalon-8abf")
        self.assertTrue(is_generic_hostname("freetalon-node"))
        self.assertTrue(is_generic_hostname(None))
        self.assertFalse(is_generic_hostname("freetalon-8abf"))


class TestIdentityReconciliationAndLookups(unittest.TestCase):
    def test_reconcile_store_and_nodes_yaml_without_leaking_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "pairing-store.json"
            nodes_path = Path(tmp) / "nodes.yaml"
            store_path.write_text(json.dumps(_sample_store()), encoding="utf-8")
            nodes_path.write_text(_SAMPLE_NODES_YAML, encoding="utf-8")

            table = build_identity_table_from_files(
                store_path=store_path,
                nodes_yaml_path=nodes_path,
                now_fn=lambda: 3000.0,
            )

        self.assertEqual(table.conflicts, ())
        self.assertEqual(
            table.name_to_machine_id(),
            {
                "freetalon-77fa": MID_77FA,
                "freetalon-8abf": MID_8ABF,
            },
        )
        self.assertEqual(
            table.machine_id_to_name(),
            {
                MID_77FA: "freetalon-77fa",
                MID_8ABF: "freetalon-8abf",
            },
        )

        # Newest claim (FT-1002) wins on re-claim of MID_8ABF.
        e_8abf = table.resolve("freetalon-8abf")
        self.assertIsNotNone(e_8abf)
        assert e_8abf is not None
        self.assertEqual(e_8abf.pairing_code, "FT-1002")
        self.assertEqual(e_8abf.source, "nodes.yaml+pairing-store")
        self.assertEqual(e_8abf.mode, "compute")

        # Unpaired nodes.yaml entry is recorded honestly, never fabricated.
        self.assertEqual(len(table.unpaired_nodes), 1)
        self.assertEqual(table.unpaired_nodes[0].pairing_name, "freetalon-ccb0")
        self.assertEqual(table.unpaired_nodes[0].mac, "10:20:30:40:cc:b0")
        self.assertIsNone(table.machine_id_for_name("freetalon-ccb0"))

        # Serialized output never leaks nonce or credentials.
        dumped = json.dumps(table.to_dict())
        self.assertNotIn("MUST_NEVER_LEAK", dumped)
        self.assertNotIn("ALSO_SECRET", dumped)
        self.assertNotIn("nonce", dumped)

    def test_bidirectional_resolution_and_ambiguous_prefix_refusal(self):
        table = build_identity_table(
            pairing_records=[
                {
                    "code": "FT-2001",
                    "status": "claimed",
                    "machine_id": MID_8ABF,
                    "mac": "aa:bb:cc:dd:8a:bf",
                    "claimed_at": 10.0,
                },
                {
                    "code": "FT-2002",
                    "status": "claimed",
                    "machine_id": MID_DUP,
                    "mac": "aa:bb:cc:dd:99:01",
                    "claimed_at": 20.0,
                },
            ],
            now_fn=lambda: 100.0,
        )
        # Exact full lookups + short suffix + MAC + pairing code work.
        self.assertEqual(table.name_for_machine_id(MID_8ABF), "freetalon-8abf")
        self.assertEqual(table.machine_id_for_name("freetalon-8abf"), MID_8ABF)
        self.assertEqual(table.machine_id_for_name("8abf"), MID_8ABF)
        self.assertEqual(table.resolve("AA-BB-CC-DD-8A-BF").machine_id, MID_8ABF)
        self.assertEqual(table.resolve("ft-2001").machine_id, MID_8ABF)

        # Shared 8-char prefix ("a1b2c3d4") is ambiguous -> returns None.
        self.assertIsNone(table.name_for_machine_id("a1b2c3d4"))
        self.assertIsNone(table.resolve("a1b2c3d4"))
        # Longer unambiguous prefix resolves cleanly.
        self.assertEqual(table.name_for_machine_id("a1b2c3d4e5f6"), "freetalon-8abf")

    def test_conflict_detection_never_silently_drops_collisions(self):
        table = build_identity_table(
            pairing_records=[
                {
                    "code": "FT-3001",
                    "status": "claimed",
                    "machine_id": MID_8ABF,
                    "mac": "aa:bb:cc:dd:8a:bf",
                    "claimed_at": 100.0,
                },
                {
                    "code": "FT-3002",
                    "status": "claimed",
                    "machine_id": MID_77FA,
                    "mac": "11:22:33:44:8a:bf",  # same last-4 hex -> same derived name!
                    "claimed_at": 200.0,
                },
            ],
            now_fn=lambda: 500.0,
        )
        self.assertEqual(len(table.conflicts), 1)
        self.assertEqual(table.conflicts[0].kind, "duplicate_name")
        self.assertEqual(table.conflicts[0].key, "freetalon-8abf")
        self.assertEqual(table.conflicts[0].candidates, (MID_77FA, MID_8ABF))
        # Newest claim occupies primary slot while conflict is surfaced loudly.
        self.assertEqual(table.machine_id_for_name("freetalon-8abf"), MID_77FA)

    def test_stdlib_nodes_yaml_fallback_parser(self):
        entries = parse_nodes_yaml(_SAMPLE_NODES_YAML, use_pyyaml=False)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["mac"], "aa:bb:cc:dd:8a:bf")
        self.assertEqual(entries[0]["name"], "freetalon-8abf")
        self.assertEqual(entries[1]["name"], "freetalon-ccb0")

    def test_atomic_persistence_roundtrip_and_corrupt_load(self):
        table = build_identity_table(
            pairing_records=[
                {
                    "code": "FT-4001",
                    "status": "claimed",
                    "machine_id": MID_8ABF,
                    "mac": "aa:bb:cc:dd:8a:bf",
                    "claimed_at": 100.0,
                }
            ],
            nodes_entries=[
                {"mac": "aa:bb:cc:dd:8a:bf", "name": "freetalon-8abf", "mode": "compute"},
                {"mac": "10:20:30:40:cc:b0", "name": "freetalon-ccb0", "mode": "compute"},
            ],
            now_fn=lambda: 777.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "identity-table.json"
            table.save_atomic(out)
            # No temp litter left behind.
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["identity-table.json"])
            loaded = IdentityTable.load(out)
            self.assertEqual(loaded, table)

            bad = Path(tmp) / "corrupt.json"
            bad.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(IdentityTableCorruptError):
                IdentityTable.load(bad)

    def test_annotate_chirp_peers_and_cli_roundtrip(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "pairing-store.json"
            nodes_path = Path(tmp) / "nodes.yaml"
            table_path = Path(tmp) / "identity.json"
            peers_path = Path(tmp) / "chirp-peers.json"

            store_path.write_text(json.dumps(_sample_store()), encoding="utf-8")
            nodes_path.write_text(_SAMPLE_NODES_YAML, encoding="utf-8")
            peers_path.write_text(
                json.dumps(
                    {
                        "peers": [
                            {"machine_id": MID_8ABF, "stage": "fresh"},
                            {"machine_id": MID_77FA[:8], "stage": "fresh"},
                            {"machine_id": MID_CCB0, "stage": "silent"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            env = {"PYTHONPATH": str(repo_root)}
            r_build = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.pairing.identity",
                    "build",
                    "--store",
                    str(store_path),
                    "--nodes-yaml",
                    str(nodes_path),
                    "--out",
                    str(table_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_build.returncode, 0, r_build.stderr)
            built = json.loads(r_build.stdout)
            self.assertEqual(built["name_to_machine_id"]["freetalon-8abf"], MID_8ABF)

            r_lookup = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.pairing.identity",
                    "lookup",
                    "8abf",
                    "--table",
                    str(table_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_lookup.returncode, 0, r_lookup.stderr)
            self.assertEqual(json.loads(r_lookup.stdout)["entry"]["machine_id"], MID_8ABF)

            r_chirp = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.pairing.identity",
                    "annotate-chirp",
                    "--peers-json",
                    str(peers_path),
                    "--table",
                    str(table_path),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_chirp.returncode, 0, r_chirp.stderr)
            annotated = json.loads(r_chirp.stdout)["peers"]
            self.assertEqual(annotated[0]["pairing_name"], "freetalon-8abf")
            self.assertTrue(annotated[0]["identity_resolved"])
            self.assertEqual(annotated[1]["pairing_name"], "freetalon-77fa")
            self.assertTrue(annotated[1]["identity_resolved"])
            self.assertIsNone(annotated[2]["pairing_name"])
            self.assertFalse(annotated[2]["identity_resolved"])


if __name__ == "__main__":
    unittest.main()
