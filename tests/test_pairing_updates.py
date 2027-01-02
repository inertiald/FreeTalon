"""Fleet update channel tests — store, publisher, and HTTP routes.

Written against freetalon/pairing/CONTRACT.md ("Fleet update channel")
and DESIGN.md section 13: bundles are signed with the fleet key and
served per machine-id, reports land in the fleet state, the operator
view is bearer-gated, and with no fleet directory configured the
channel is off (plain 404s).
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

from freetalon.pairing.server import make_server
from freetalon.pairing.store import PairingStore
from freetalon.pairing.updates import (
    FleetStateCorrupt,
    FleetStatePermissionError,
    FleetStore,
    InvalidBundle,
    build_bundle,
    canonical_manifest_bytes,
)
from freetalon.pairing.updates import main as updates_main

MACHINE = "380ba450743e4e1eab75b10c222f892d"
OTHER_MACHINE = "9f2c1e7ab4d84c0aa123456789abcdef"
TOKEN = "test-operator-token"
SSH_KEYGEN = shutil.which("ssh-keygen")


def _make_keypair(directory: Path) -> Path:
    key = directory / "fleet-key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "test-fleet", "-f", str(key)],
        capture_output=True, check=True, timeout=30,
    )
    return key


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class FleetStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.key = _make_keypair(self.root)
        self.store = FleetStore(self.root / "fleet")

    def _publish(self, machine=MACHINE, version="2026.11.27-1"):
        source = self.root / "payload.txt"
        source.write_text("hello fleet\n", encoding="utf-8")
        bundle = build_bundle(
            machine_id=machine,
            version=version,
            files=[("payload", "/etc/freetalon/payload.txt", source)],
            key_path=self.key,
        )
        bundles = self.root / "fleet" / "bundles"
        bundles.mkdir(parents=True, exist_ok=True)
        (bundles / ("%s.json" % machine)).write_text(
            json.dumps(bundle), encoding="utf-8"
        )
        return bundle

    def test_bundle_round_trip_and_canonical_bytes(self) -> None:
        bundle = self._publish()
        served = self.store.current_bundle(MACHINE)
        self.assertIsNotNone(served)
        self.assertEqual(served["manifest"]["version"], "2026.11.27-1")
        # The canonical string served is byte-identical to the signed bytes.
        self.assertEqual(
            served["manifest_canonical"].encode("utf-8"),
            canonical_manifest_bytes(served["manifest"]),
        )
        self.assertIn("BEGIN SSH SIGNATURE", served["signature"])

    def test_no_bundle_for_unknown_or_malformed_machine(self) -> None:
        self._publish()
        self.assertIsNone(self.store.current_bundle(OTHER_MACHINE))
        self.assertIsNone(self.store.current_bundle("not-a-machine-id"))
        self.assertIsNone(self.store.current_bundle("../pairing"))

    def test_bundle_for_other_machine_is_not_served(self) -> None:
        self._publish(machine=OTHER_MACHINE)
        self.assertIsNone(self.store.current_bundle(MACHINE))

    def test_build_bundle_rejects_bad_machine_and_version(self) -> None:
        source = self.root / "payload.txt"
        source.write_text("x", encoding="utf-8")
        with self.assertRaises(InvalidBundle):
            build_bundle(
                machine_id="nope", version="v1",
                files=[("p", "/etc/freetalon/p", source)], key_path=self.key,
            )
        with self.assertRaises(InvalidBundle):
            build_bundle(
                machine_id=MACHINE, version="bad version!",
                files=[("p", "/etc/freetalon/p", source)], key_path=self.key,
            )

    def test_report_round_trip_and_view(self) -> None:
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "mac": "1c:69:7a:d9:8a:bf",
                "console_version": "3.0",
                "bundle_version": "2026.11.27-1",
                "last_result": "applied",
                "last_detail": "ok",
                "at": "2026-11-27T02:00:00Z",
            },
        )
        self.assertEqual(view["hostname"], "freetalon-6438")
        self.assertEqual(view["bundle_version"], "2026.11.27-1")
        fleet = self.store.fleet_view()
        self.assertEqual(len(fleet["nodes"]), 1)
        self.assertEqual(fleet["nodes"][0]["machine_id"], MACHINE)
        # A fresh store over the same directory sees the report (it persisted).
        again = FleetStore(self.root / "fleet")
        self.assertEqual(len(again.fleet_view()["nodes"]), 1)

    def test_report_rejects_bad_machine(self) -> None:
        with self.assertRaises(InvalidBundle):
            self.store.record_report("nope", {"machine_id": "nope"})

    def _timed_store(self, clock):
        return FleetStore(self.root / "fleet", now_fn=lambda: clock[0])

    def _report(self, store, machine, hostname):
        return store.record_report(
            machine,
            {
                "machine_id": machine,
                "hostname": hostname,
                "console_version": "3.3",
                "bundle_version": "2026.12.07-1",
                "last_result": "applied",
                "at": "2026-12-07T00:00:00Z",
            },
        )

    def test_identity_index_follows_first_report_order(self) -> None:
        clock = [1000.0]
        store = self._timed_store(clock)
        first = self._report(store, OTHER_MACHINE, "freetalon-bbbb")
        clock[0] = 2000.0
        second = self._report(store, MACHINE, "freetalon-aaaa")
        self.assertEqual(first["index"], 1)
        self.assertEqual(first["first_seen_at"], 1000.0)
        self.assertEqual(second["index"], 2)
        self.assertEqual(second["first_seen_at"], 2000.0)
        by_mid = {
            n["machine_id"]: n for n in store.fleet_view()["nodes"]
        }
        self.assertEqual(by_mid[OTHER_MACHINE]["index"], 1)
        self.assertEqual(by_mid[MACHINE]["index"], 2)

    def test_identity_index_stable_across_restart_and_reports(self) -> None:
        clock = [1000.0]
        store = self._timed_store(clock)
        self._report(store, OTHER_MACHINE, "freetalon-bbbb")
        clock[0] = 2000.0
        self._report(store, MACHINE, "freetalon-aaaa")
        # Restart with a later clock; report in the opposite order.
        clock[0] = 9000.0
        again = self._timed_store(clock)
        view = self._report(again, MACHINE, "freetalon-aaaa")
        self.assertEqual(view["index"], 2)
        self.assertEqual(view["first_seen_at"], 2000.0)
        by_mid = {
            n["machine_id"]: n for n in again.fleet_view()["nodes"]
        }
        self.assertEqual(by_mid[OTHER_MACHINE]["index"], 1)
        self.assertEqual(by_mid[OTHER_MACHINE]["first_seen_at"], 1000.0)

    def test_identity_index_tie_breaks_on_machine_id(self) -> None:
        clock = [5000.0]
        store = self._timed_store(clock)
        self._report(store, OTHER_MACHINE, "freetalon-bbbb")
        self._report(store, MACHINE, "freetalon-aaaa")
        by_mid = {
            n["machine_id"]: n for n in store.fleet_view()["nodes"]
        }
        # Same first_seen_at: the lower machine-id takes the lower index.
        self.assertEqual(by_mid[MACHINE]["index"], 1)
        self.assertEqual(by_mid[OTHER_MACHINE]["index"], 2)

    def test_identity_index_backfilled_from_legacy_history(self) -> None:
        fleet_dir = self.root / "fleet"
        fleet_dir.mkdir(parents=True, exist_ok=True)
        legacy = {
            "nodes": {
                MACHINE: {
                    "machine_id": MACHINE,
                    "hostname": "freetalon-aaaa",
                    "received_at": 3000.0,
                    "history": [
                        {"machine_id": MACHINE, "received_at": 3000.0}
                    ],
                },
                OTHER_MACHINE: {
                    "machine_id": OTHER_MACHINE,
                    "hostname": "freetalon-bbbb",
                    "received_at": 1500.0,
                    "history": [
                        {"machine_id": OTHER_MACHINE, "received_at": 1500.0},
                        {"machine_id": OTHER_MACHINE, "received_at": 2500.0},
                    ],
                },
            }
        }
        (fleet_dir / "state.json").write_text(
            json.dumps(legacy), encoding="utf-8"
        )
        store = FleetStore(fleet_dir)
        by_mid = {
            n["machine_id"]: n for n in store.fleet_view()["nodes"]
        }
        self.assertEqual(by_mid[OTHER_MACHINE]["index"], 1)
        self.assertEqual(by_mid[OTHER_MACHINE]["first_seen_at"], 1500.0)
        self.assertEqual(by_mid[MACHINE]["index"], 2)
        self.assertEqual(by_mid[MACHINE]["first_seen_at"], 3000.0)
        # The backfill persisted to the state file.
        raw = json.loads((fleet_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(
            raw["nodes"][OTHER_MACHINE]["first_seen_at"], 1500.0
        )

    def _history(self, machine=MACHINE):
        raw = json.loads(
            (self.root / "fleet" / "state.json").read_text(encoding="utf-8")
        )
        return raw["nodes"][machine].get("history", [])

    def test_report_with_metrics_round_trip(self) -> None:
        metrics = {
            "ts": "2026-11-29T05:00:00Z",
            "cpu_load": 0.42,
            "ram_pct": 31.5,
            "disk_pct": 12.0,
            "net_bps": 1536.0,
            "temp_c": 47.0,
            "uptime_s": 90061,
        }
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "console_version": "3.3",
                "bundle_version": "2026.11.29-1",
                "last_result": "applied",
                "at": "2026-11-29T05:00:00Z",
                "metrics": metrics,
            },
        )
        self.assertEqual(view["metrics"], metrics)
        fleet = self.store.fleet_view()
        self.assertEqual(fleet["nodes"][0]["metrics"], metrics)
        again = FleetStore(self.root / "fleet")
        self.assertEqual(again.fleet_view()["nodes"][0]["metrics"], metrics)

    def test_metrics_are_whitelisted_and_type_checked(self) -> None:
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "metrics": {
                    "ts": "2026-11-29T05:00:00Z",
                    "cpu_load": "busy",          # not a number -> None
                    "ram_pct": True,             # bool is not a number
                    "disk_pct": 12,              # int is fine
                    "net_bps": None,
                    "temp_c": 47.5,
                    "uptime_s": 60,
                    "gpu_power_w": 212.0,        # not in the contract
                    "hostname": "spoof",         # not in the contract
                },
            },
        )
        self.assertEqual(
            view["metrics"],
            {
                "ts": "2026-11-29T05:00:00Z",
                "cpu_load": None,
                "ram_pct": None,
                "disk_pct": 12,
                "net_bps": None,
                "temp_c": 47.5,
                "uptime_s": 60,
            },
        )

    def test_metrics_reports_refresh_current_without_churning_history(self) -> None:
        base = {
            "machine_id": MACHINE,
            "hostname": "freetalon-6438",
            "console_version": "3.3",
            "bundle_version": "2026.11.29-1",
            "last_result": "applied",
        }
        self.store.record_report(
            MACHINE,
            dict(base, at="2026-11-29T05:00:00Z",
                 metrics={"ts": "2026-11-29T05:00:00Z", "cpu_load": 0.1}),
        )
        self.assertEqual(len(self._history()), 1)
        # Five poll-cycle metrics reports, same outcome: current moves,
        # history does not.
        for i in range(5):
            view = self.store.record_report(
                MACHINE,
                dict(base, at="2026-11-29T05:0%d:00Z" % (i + 1),
                     metrics={"ts": "2026-11-29T05:0%d:00Z" % (i + 1),
                              "cpu_load": 0.2 + i}),
            )
        self.assertEqual(view["metrics"]["cpu_load"], 4.2)
        self.assertEqual(len(self._history()), 1)
        # A new bundle outcome is a version event: history grows.
        self.store.record_report(
            MACHINE,
            dict(base, bundle_version="2026.11.29-2",
                 at="2026-11-29T05:10:00Z",
                 metrics={"ts": "2026-11-29T05:10:00Z", "cpu_load": 0.3}),
        )
        self.assertEqual(len(self._history()), 2)

    def test_report_without_metrics_keeps_stored_sample(self) -> None:
        self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "last_result": "applied",
                "metrics": {"ts": "2026-11-29T05:00:00Z", "cpu_load": 0.9},
            },
        )
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "last_result": "applied",
                "at": "2026-11-29T05:05:00Z",
            },
        )
        self.assertEqual(view["metrics"]["cpu_load"], 0.9)

    def test_report_with_hardware_round_trip(self) -> None:
        pci = [
            {"address": "0000:00:00.0", "vendor": "0x8086",
             "device": "0x9a14", "class": "0x060000"},
            {"address": "0000:01:00.0", "vendor": "0x10de",
             "device": "0x1b38", "class": "0x030000"},
            {"address": "0000:02:00.0", "vendor": "0x1002",
             "device": "0x6939", "class": "0x030200"},
        ]
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-9c42",
                "console_version": "3.7",
                "bundle_version": "2026.12.06-2",
                "last_result": "applied",
                "at": "2026-12-06T23:20:00Z",
                # The node's own "gpus" claim is not trusted; the
                # stored subset is re-derived from the class fields.
                "hardware": {"pci": pci, "gpus": []},
            },
        )
        self.assertEqual(view["hardware"]["pci"], pci)
        self.assertEqual(view["hardware"]["gpus"], pci[1:])
        fleet = self.store.fleet_view()
        self.assertEqual(fleet["nodes"][0]["hardware"]["gpus"], pci[1:])
        again = FleetStore(self.root / "fleet")
        self.assertEqual(
            again.fleet_view()["nodes"][0]["hardware"]["pci"], pci
        )

    def test_hardware_entries_are_shape_checked(self) -> None:
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-9c42",
                "hardware": {
                    "pci": [
                        {"address": "0000:01:00.0", "vendor": "0X10DE",
                         "device": "0x1B38", "class": "0x030000",
                         "driver": "nvidia"},       # extra key dropped
                        {"address": "0000:02:00.0", "vendor": "1002",
                         "device": "0x6939", "class": "0x030200"},
                        # ^ vendor missing the 0x prefix -> dropped
                        {"address": "pci:03:00.0", "vendor": "0x8086",
                         "device": "0x1234", "class": "0x060000"},
                        # ^ malformed address -> dropped
                        {"address": "0000:04:00.0", "vendor": "0x8086",
                         "device": "0x1234", "class": "0x0600"},
                        # ^ class too short -> dropped
                        "not-a-dict",
                    ],
                    "gpus": [{"address": "0000:09:00.0"}],  # ignored
                },
            },
        )
        self.assertEqual(
            view["hardware"],
            {
                "pci": [
                    {"address": "0000:01:00.0", "vendor": "0x10de",
                     "device": "0x1b38", "class": "0x030000"},
                ],
                "gpus": [
                    {"address": "0000:01:00.0", "vendor": "0x10de",
                     "device": "0x1b38", "class": "0x030000"},
                ],
            },
        )

    def test_report_without_hardware_keeps_stored_inventory(self) -> None:
        pci = [
            {"address": "0000:01:00.0", "vendor": "0x10de",
             "device": "0x1b38", "class": "0x030000"},
        ]
        self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-9c42",
                "last_result": "applied",
                "hardware": {"pci": pci, "gpus": pci},
            },
        )
        view = self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-9c42",
                "last_result": "applied",
                "at": "2026-12-06T23:25:00Z",
            },
        )
        self.assertEqual(view["hardware"]["pci"], pci)

    def test_node_without_hardware_reports_none(self) -> None:
        view = self.store.record_report(
            MACHINE,
            {"machine_id": MACHINE, "hostname": "freetalon-6438"},
        )
        self.assertIsNone(view["hardware"])

    def test_state_file_mode_0640_and_view_read_back(self) -> None:
        self.store.record_report(
            MACHINE,
            {
                "machine_id": MACHINE,
                "hostname": "freetalon-6438",
                "console_version": "3.0",
                "bundle_version": "2026.11.27-1",
                "last_result": "applied",
                "last_detail": "ok",
                "at": "2026-11-27T02:00:00Z",
            },
        )
        state_path = self.root / "fleet" / "state.json"
        mode = stat.S_IMODE(state_path.stat().st_mode)
        self.assertEqual(mode, 0o640)
        # The operator view reads the saved state back.
        again = FleetStore(self.root / "fleet")
        fleet = again.fleet_view()
        self.assertEqual(len(fleet["nodes"]), 1)
        self.assertEqual(fleet["nodes"][0]["machine_id"], MACHINE)
        self.assertEqual(fleet["nodes"][0]["hostname"], "freetalon-6438")

    def test_permission_denied_load_raises_permission_error(self) -> None:
        fleet_dir = self.root / "fleet-perm"
        fleet_dir.mkdir(parents=True)
        (fleet_dir / "state.json").write_text(
            json.dumps({"nodes": {}}), encoding="utf-8"
        )
        denied = PermissionError(13, "Permission denied")
        with unittest.mock.patch.object(
            Path, "read_text", side_effect=denied
        ):
            with self.assertRaises(FleetStatePermissionError) as ctx:
                FleetStore(fleet_dir)
        # Distinct from corruption: not a FleetStateCorrupt instance,
        # and catchable as a plain PermissionError by callers.
        self.assertNotIsInstance(ctx.exception, FleetStateCorrupt)
        self.assertIsInstance(ctx.exception, PermissionError)
        self.assertIn("permission denied", str(ctx.exception).lower())

    def test_corrupt_state_raises_never_resets(self) -> None:
        fleet_dir = self.root / "fleet2"
        fleet_dir.mkdir(parents=True)
        (fleet_dir / "state.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(FleetStateCorrupt):
            FleetStore(fleet_dir)


class FleetHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.pairing_store = PairingStore(self.root / "pairing.json", ttl_seconds=600)
        self.fleet_dir = self.root / "fleet"
        self.httpd = make_server(
            self.pairing_store, TOKEN, host="127.0.0.1", port=0,
            fleet_dir=str(self.fleet_dir),
        )
        self.addCleanup(self.httpd.server_close)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._join_server_thread, self.thread)
        self.addCleanup(self.httpd.shutdown)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def _join_server_thread(self, thread: threading.Thread) -> None:
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())

    def request(self, method, path, body=None, token=None):
        data = None
        hdrs = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if token is not None:
            hdrs["Authorization"] = "Bearer %s" % token
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
            except ConnectionResetError:
                raw = ""
            finally:
                err.close()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"raw": raw}

    @unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
    def test_bundle_served_after_publish(self) -> None:
        key = _make_keypair(self.root)
        source = self.root / "payload.txt"
        source.write_text("hello fleet\n", encoding="utf-8")
        bundle = build_bundle(
            machine_id=MACHINE, version="2026.11.27-1",
            files=[("payload", "/etc/freetalon/payload.txt", source)],
            key_path=key,
        )
        bundles = self.fleet_dir / "bundles"
        bundles.mkdir(parents=True, exist_ok=True)
        (bundles / ("%s.json" % MACHINE)).write_text(
            json.dumps(bundle), encoding="utf-8"
        )
        status, body = self.request("GET", "/fleet/updates/%s" % MACHINE)
        self.assertEqual(status, 200)
        self.assertEqual(body["manifest"]["version"], "2026.11.27-1")
        status, _ = self.request("GET", "/fleet/updates/%s" % OTHER_MACHINE)
        self.assertEqual(status, 404)

    def test_report_and_operator_view(self) -> None:
        status, _ = self.request("GET", "/fleet")
        self.assertEqual(status, 401)
        status, body = self.request(
            "POST", "/fleet/report",
            {"machine_id": MACHINE, "hostname": "freetalon-6438",
             "console_version": "3.0", "last_result": "applied"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, body = self.request("GET", "/fleet", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["nodes"][0]["hostname"], "freetalon-6438")
        status, _ = self.request(
            "POST", "/fleet/report", {"machine_id": "bad"}
        )
        self.assertEqual(status, 400)

    def test_report_metrics_reach_operator_view(self) -> None:
        status, _ = self.request(
            "POST", "/fleet/report",
            {"machine_id": MACHINE, "hostname": "freetalon-6438",
             "console_version": "3.3", "last_result": "applied",
             "metrics": {"ts": "2026-11-29T05:00:00Z", "cpu_load": 1.5,
                         "ram_pct": 40.0, "disk_pct": 9.5,
                         "net_bps": None, "temp_c": None, "uptime_s": 123}},
        )
        self.assertEqual(status, 200)
        status, body = self.request("GET", "/fleet", token=TOKEN)
        self.assertEqual(status, 200)
        metrics = body["nodes"][0]["metrics"]
        self.assertEqual(metrics["cpu_load"], 1.5)
        self.assertIsNone(metrics["temp_c"])
        self.assertEqual(metrics["uptime_s"], 123)

    def test_wrong_method_is_405_and_pairing_unaffected(self) -> None:
        status, _ = self.request("POST", "/fleet/updates/%s" % MACHINE, {})
        self.assertEqual(status, 405)
        status, _ = self.request("GET", "/fleet/report")
        self.assertEqual(status, 405)
        status, _ = self.request("PUT", "/fleet", {})
        self.assertEqual(status, 405)
        # Pairing routes still behave (unknown code polls as pending).
        status, body = self.request("GET", "/pairing/KESTREL-4821")
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], "pending")


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class FleetPublishCliHealthCheckTests(unittest.TestCase):
    # CLI-level pin: --health-check spec is probe[:timeout_s]; the
    # trailing :<digits> timeout must split even when the probe name
    # itself contains no colon (timedate-synced:300, filed 2026-12-30
    # after the NTP publish failed with
    # "health_check probe is not a named probe: 'timedate-synced:300'").

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.key = _make_keypair(self.root)
        self.source = self.root / "payload.txt"
        self.source.write_text("hello fleet\n", encoding="utf-8")

    def _publish_cli(self, health_check):
        fleet_dir = self.root / "fleet-cli"
        rc = updates_main([
            "publish",
            "--fleet-dir", str(fleet_dir),
            "--key", str(self.key),
            "--machine-id", MACHINE,
            "--version", "2026.12.30-test1",
            "--file", "payload=/etc/freetalon/payload.txt=%s" % self.source,
            "--health-check", health_check,
        ])
        if rc != 0:
            return rc, None
        bundle = json.loads(
            (fleet_dir / "bundles" / ("%s.json" % MACHINE)).read_text(
                encoding="utf-8"))
        return rc, bundle["manifest"].get("health_check")

    def test_timedate_synced_with_timeout(self) -> None:
        rc, health = self._publish_cli("timedate-synced:300")
        self.assertEqual(rc, 0)
        self.assertEqual(
            health, {"probe": "timedate-synced", "timeout_s": 300})

    def test_bare_timedate_synced(self) -> None:
        rc, health = self._publish_cli("timedate-synced")
        self.assertEqual(rc, 0)
        self.assertEqual(health, {"probe": "timedate-synced"})

    def test_colon_probe_with_timeout_still_splits(self) -> None:
        rc, health = self._publish_cli("listener:10.99.0.14:50052:120")
        self.assertEqual(rc, 0)
        self.assertEqual(
            health,
            {"probe": "listener:10.99.0.14:50052", "timeout_s": 120})

    def test_colon_probe_without_timeout_keeps_port(self) -> None:
        rc, health = self._publish_cli("listener:10.99.0.14:50052")
        self.assertEqual(rc, 0)
        self.assertEqual(health, {"probe": "listener:10.99.0.14:50052"})


class FleetDisabledTests(unittest.TestCase):
    def test_no_fleet_dir_means_plain_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PairingStore(Path(tmp) / "pairing.json", ttl_seconds=600)
            httpd = make_server(store, TOKEN, host="127.0.0.1", port=0)
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.01},
                daemon=True,
            )
            thread.start()
            try:
                base = "http://127.0.0.1:%d" % httpd.server_address[1]
                req = urllib.request.Request(base + "/fleet", method="GET")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                httpd.shutdown()
                thread.join(timeout=3.0)
                httpd.server_close()
                self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()