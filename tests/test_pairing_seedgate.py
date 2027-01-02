"""Seed gate tests for the pairing HTTP layer (QUEUE #119).

Written against the gated-join design note
(stewbert/tracking/gated-join-design-2026-12-06.md): the static
fallthrough's install namespaces (/autoinstall/*, /firstboot/*) are
served only to a requester presenting the stick key in a `k-<KEY>`
path segment AND resolving -- from the server's own vantage, via an
injected resolver here -- to a MAC in the expected-node registry.
Unmatched requests in enforce mode get the phone-home-only response;
observe mode evaluates and logs but serves as today. Pairing routes
are never gated.
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from freetalon.pairing.seedgate import ExpectedNodes, SeedGate, redact_key_segment
from freetalon.pairing.server import PairingServerConfig, make_server
from freetalon.pairing.store import PairingStore

TOKEN = "pairing-test-" + "token"
STICK_KEY = "stick-key-for-" + "tests-0123456789"
WRONG_KEY = "stick-key-that-" + "is-wrong"
REGISTERED_MAC = "aa:bb:cc:dd:ee:01"
UNKNOWN_MAC = "aa:bb:cc:dd:ee:99"
CODE = "ANCHOR-8098"
NONCE = "cd" * 16
MACHINE = "40bfb514d951465b9e0a1de64db387d6"

USER_DATA = b"#cloud-config\nautoinstall:\n  version: 1\n  identity: real-seed\n"
META_DATA = b"instance-id: real-seed-instance\n"
FIRSTBOOT = b"#!/bin/sh\necho real firstboot\n"
BLOB = b"not an install payload\n"


class SeedGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "www"
        (self.root / "autoinstall").mkdir(parents=True)
        (self.root / "autoinstall" / "user-data").write_bytes(USER_DATA)
        (self.root / "autoinstall" / "meta-data").write_bytes(META_DATA)
        (self.root / "firstboot").mkdir()
        (self.root / "firstboot" / "firstboot.sh").write_bytes(FIRSTBOOT)
        (self.root / "blob.txt").write_bytes(BLOB)
        registry_path = base / "expected-nodes.json"
        registry_path.write_text(
            json.dumps(
                {
                    "nodes": [
                        {"mac": REGISTERED_MAC, "port": "0/6", "note": "test node"}
                    ]
                }
            ),
            encoding="utf-8",
        )
        # Switchable resolver: tests set the MAC the "server vantage"
        # reports for the requester.
        self.resolved: dict[str, str | None] = {"mac": REGISTERED_MAC}
        self.gate = SeedGate(
            mode="enforce",
            stick_key=STICK_KEY,
            registry=ExpectedNodes(str(registry_path)),
            mac_resolver=lambda ip: self.resolved["mac"],
        )
        self.store = PairingStore(base / "store.json", ttl_seconds=600)
        self.httpd = make_server(
            self.store,
            TOKEN,
            host="127.0.0.1",
            port=0,
            static_root=str(self.root),
            seed_gate=self.gate,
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
        self.port = self.httpd.server_address[1]

    def _join_server_thread(self, thread: threading.Thread) -> None:
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())

    def fetch(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    # -- enforce: matched ------------------------------------------------

    def test_matched_keyed_user_data_served(self) -> None:
        status, _, data = self.fetch("GET", f"/autoinstall/k-{STICK_KEY}/user-data")
        self.assertEqual(status, 200)
        self.assertEqual(data, USER_DATA)

    def test_matched_keyed_firstboot_served(self) -> None:
        status, _, data = self.fetch("GET", f"/firstboot/k-{STICK_KEY}/firstboot.sh")
        self.assertEqual(status, 200)
        self.assertEqual(data, FIRSTBOOT)

    def test_matched_keyed_head_served_without_body(self) -> None:
        status, headers, data = self.fetch(
            "HEAD", f"/autoinstall/k-{STICK_KEY}/user-data"
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, b"")
        self.assertEqual(int(headers["Content-Length"]), len(USER_DATA))

    # -- enforce: unmatched ----------------------------------------------

    def test_unknown_mac_gets_phone_home_user_data(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", f"/autoinstall/k-{STICK_KEY}/user-data")
        self.assertEqual(status, 200)
        self.assertIn(b"/seedgate/phone-home", data)
        self.assertNotIn(b"real-seed", data)

    def test_unknown_mac_gets_phone_home_meta_data(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", f"/autoinstall/k-{STICK_KEY}/meta-data")
        self.assertEqual(status, 200)
        self.assertIn(b"seedgate-unregistered", data)
        self.assertNotIn(b"real-seed-instance", data)

    def test_unknown_mac_firstboot_refused_403(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", f"/firstboot/k-{STICK_KEY}/firstboot.sh")
        self.assertEqual(status, 403)
        self.assertIn(b"phone_home", data)
        self.assertNotIn(b"real firstboot", data)

    def test_wrong_key_refused_even_for_registered_mac(self) -> None:
        status, _, data = self.fetch("GET", f"/autoinstall/k-{WRONG_KEY}/user-data")
        self.assertEqual(status, 200)
        self.assertIn(b"/seedgate/phone-home", data)
        self.assertNotIn(b"real-seed", data)

    def test_unkeyed_refused_even_for_registered_mac(self) -> None:
        status, _, data = self.fetch("GET", "/autoinstall/user-data")
        self.assertEqual(status, 200)
        self.assertIn(b"/seedgate/phone-home", data)
        self.assertNotIn(b"real-seed", data)
        status, _, data = self.fetch("GET", "/firstboot/firstboot.sh")
        self.assertEqual(status, 403)

    def test_unresolvable_mac_refused(self) -> None:
        self.resolved["mac"] = None
        status, _, data = self.fetch("GET", f"/autoinstall/k-{STICK_KEY}/user-data")
        self.assertEqual(status, 200)
        self.assertIn(b"/seedgate/phone-home", data)

    # -- observe mode ------------------------------------------------------

    def test_observe_mode_serves_unkeyed_unknown(self) -> None:
        self.gate.mode = "observe"
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", "/autoinstall/user-data")
        self.assertEqual(status, 200)
        self.assertEqual(data, USER_DATA)

    def test_observe_mode_strips_key_segment(self) -> None:
        self.gate.mode = "observe"
        status, _, data = self.fetch("GET", f"/autoinstall/k-{WRONG_KEY}/user-data")
        self.assertEqual(status, 200)
        self.assertEqual(data, USER_DATA)

    # -- non-gated surface -------------------------------------------------

    def test_non_gated_static_path_unaffected(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", "/blob.txt")
        self.assertEqual(status, 200)
        self.assertEqual(data, BLOB)

    def test_pairing_routes_unaffected(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        body = json.dumps(
            {"code": CODE, "nonce": NONCE, "machine_id": MACHINE, "mac": UNKNOWN_MAC}
        ).encode()
        status, _, _ = self.fetch(
            "POST", "/pairing/register", body=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 201)
        status, _, data = self.fetch("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 404)  # pending shape, as the contract pins
        self.assertIn(b"pending", data)
        status, _, _ = self.fetch("GET", "/pairing")
        self.assertEqual(status, 401)  # operator list still fails closed

    # -- phone-home endpoint ------------------------------------------------

    def test_phone_home_endpoint_records_event(self) -> None:
        self.resolved["mac"] = UNKNOWN_MAC
        status, _, data = self.fetch("GET", "/seedgate/phone-home")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"recorded": True})
        self.assertEqual(len(self.gate.phone_home_events), 1)
        self.assertEqual(self.gate.phone_home_events[0]["mac"], UNKNOWN_MAC)


class RedactKeySegmentTests(unittest.TestCase):
    def test_keyed_path_is_masked(self) -> None:
        self.assertEqual(
            redact_key_segment("/autoinstall/k-abc123/user-data"),
            "/autoinstall/k-REDACTED/user-data",
        )

    def test_unkeyed_path_unchanged(self) -> None:
        self.assertEqual(
            redact_key_segment("/firstboot/firstboot.sh"), "/firstboot/firstboot.sh"
        )


class SeedGateConfigTests(unittest.TestCase):
    def test_config_from_env(self) -> None:
        config = PairingServerConfig.from_env(
            {
                "FREETALON_SEEDGATE_MODE": "enforce",
                "FREETALON_SEED_STICK_KEY": STICK_KEY,
                "FREETALON_SEEDGATE_REGISTRY_PATH": "/var/lib/freetalon/expected-nodes.json",
                "FREETALON_SEEDGATE_LEASE_PATH": "/var/lib/freetalon/dnsmasq.leases",
            }
        )
        self.assertEqual(config.seedgate_mode, "enforce")
        self.assertEqual(config.seed_stick_key, STICK_KEY)
        self.assertEqual(
            config.seedgate_registry_path, "/var/lib/freetalon/expected-nodes.json"
        )
        self.assertEqual(
            config.seedgate_lease_path, "/var/lib/freetalon/dnsmasq.leases"
        )

    def test_config_defaults_observe(self) -> None:
        config = PairingServerConfig.from_env({})
        self.assertEqual(config.seedgate_mode, "observe")
        self.assertIsNone(config.seed_stick_key)


if __name__ == "__main__":
    unittest.main()