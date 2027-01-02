"""Pairing HTTP tests — real HTTP against a live server instance.

Written against freetalon/pairing/CONTRACT.md: the section-6 poll
mapping (404 pending / 200 bundle exactly once / 410 gone), the
fail-closed operator bearer auth, and the no-oracle rule (an unknown
code polls exactly like a pending one).
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from freetalon.pairing.server import (
    FleetKeyUnavailable,
    make_server,
    read_fleet_pubkey,
    with_fleet_key,
)
from freetalon.pairing.store import PairingStore

CODE = "KESTREL-4821"
NONCE = "ab" * 16
MACHINE = "9f2c1e7ab4d84c0aa123456789abcdef"
TOKEN = "operator-token-TESTONLY"
BUNDLE = {"tailscale_auth_key": "tskey-auth-TESTONLY", "ssh_key": "ssh-ed25519 TEST"}


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class PairingServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock()
        self.store = PairingStore(
            Path(self._tmp.name) / "store.json", ttl_seconds=600, now_fn=self.clock
        )
        self.httpd = make_server(self.store, TOKEN, host="127.0.0.1", port=0)
        self.addCleanup(self.httpd.server_close)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._join_server_thread, self.thread)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _join_server_thread(self, thread: threading.Thread) -> None:
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())

    # -- tiny client -----------------------------------------------------

    def request(self, method, path, body=None, token=None, headers=None):
        data = None
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            self.base + path, data=data, headers=hdrs, method=method
        )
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

    def register(self, code=CODE):
        return self.request(
            "POST",
            "/pairing/register",
            {"code": code, "nonce": NONCE, "machine_id": MACHINE,
             "hostname": "kestrel-01", "mac": "aa:bb:cc:dd:ee:ff"},
        )

    # -- the flow ----------------------------------------------------------

    def test_full_flow_over_http(self) -> None:
        status, view = self.register()
        self.assertEqual(status, 201)
        self.assertEqual(view["status"], "pending")

        status, again = self.register()
        self.assertEqual(status, 200)  # idempotent re-register

        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], "pending")
        self.assertNotIn("credentials", body)

        # Operator gate: no header, then wrong token, both refused and
        # the record is untouched.
        status, _ = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE}
        )
        self.assertEqual(status, 401)
        status, _ = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token="wrong-token",
        )
        self.assertEqual(status, 401)
        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual((status, body["status"]), (404, "pending"))

        status, view = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(view["status"], "confirmed")
        self.assertNotIn("credentials", view)

        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "confirmed")
        self.assertEqual(body["credentials"], BUNDLE)

        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 410)
        self.assertEqual(body["status"], "claimed")
        self.assertNotIn("credentials", body)

        status, body = self.request("GET", "/pairing", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual([r["status"] for r in body["records"]], ["claimed"])
        raw = json.dumps(body)
        self.assertNotIn("tskey-auth-TESTONLY", raw)
        self.assertNotIn(NONCE, raw)

    def test_unknown_code_polls_exactly_like_pending(self) -> None:
        self.register()
        pending = self.request("GET", f"/pairing/{CODE}")
        unknown = self.request("GET", "/pairing/MAPLE-0001")
        self.assertEqual(pending[0], 404)
        self.assertEqual(unknown[0], 404)
        self.assertEqual(unknown[1]["status"], pending[1]["status"])

    def test_expired_code_polls_410_without_credentials(self) -> None:
        self.register()
        self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        self.clock.advance(601)
        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 410)
        self.assertEqual(body["status"], "expired")
        self.assertNotIn("credentials", body)

    # -- operator auth -------------------------------------------------------

    def test_operator_api_fails_closed_without_configured_token(self) -> None:
        httpd = make_server(self.store, None, host="127.0.0.1", port=0)
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()
        try:
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            req = urllib.request.Request(
                base + "/pairing",
                headers={"Authorization": "Bearer anything"},
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            httpd.shutdown()
            thread.join(timeout=3.0)
            httpd.server_close()
            self.assertFalse(thread.is_alive())

    def test_list_requires_operator_token(self) -> None:
        status, _ = self.request("GET", "/pairing")
        self.assertEqual(status, 401)

    # -- error shapes ---------------------------------------------------------

    def test_register_validation_and_conflict(self) -> None:
        status, _ = self.request(
            "POST", "/pairing/register",
            {"code": "bad-code", "nonce": NONCE, "machine_id": MACHINE},
        )
        self.assertEqual(status, 400)
        self.register()
        status, _ = self.request(
            "POST", "/pairing/register",
            {"code": CODE, "nonce": "cd" * 16, "machine_id": MACHINE},
        )
        self.assertEqual(status, 409)

    def test_confirm_error_shapes(self) -> None:
        status, _ = self.request(
            "POST", "/pairing/MAPLE-0001/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        self.assertEqual(status, 404)
        self.register()
        status, _ = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": {}},
            token=TOKEN,
        )
        self.assertEqual(status, 400)
        self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        status, _ = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        self.assertEqual(status, 409)
        self.request("GET", f"/pairing/{CODE}")  # claim it
        status, body = self.request(
            "POST", f"/pairing/{CODE}/confirm", {"credentials": BUNDLE},
            token=TOKEN,
        )
        self.assertEqual(status, 410)
        self.assertEqual(body["status"], "claimed")

    def test_malformed_bodies_and_routes(self) -> None:
        req = urllib.request.Request(
            self.base + "/pairing/register",
            data=b"{ not json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        status, _ = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        status, _ = self.request("PUT", "/pairing", {"x": 1}, token=TOKEN)
        self.assertEqual(status, 405)

    def test_wrong_method_routing(self) -> None:
        # CONTRACT.md: an unknown route is 404 whatever the method; a
        # known path with the wrong method is 405 -- never the stdlib
        # default 501.
        status, _ = self.request("PUT", "/nope", {"x": 1}, token=TOKEN)
        self.assertEqual(status, 404)
        status, _ = self.request("DELETE", "/nope")
        self.assertEqual(status, 404)
        status, _ = self.request("PATCH", "/nope", {"x": 1}, token=TOKEN)
        self.assertEqual(status, 404)
        status, _ = self.request("PATCH", "/pairing", {"x": 1}, token=TOKEN)
        self.assertEqual(status, 405)
        status, _ = self.request("DELETE", f"/pairing/{CODE}")
        self.assertEqual(status, 405)
        status, _ = self.request("HEAD", "/pairing")
        self.assertEqual(status, 405)
        status, _ = self.request("POST", "/pairing", {"x": 1}, token=TOKEN)
        self.assertEqual(status, 405)
        status, _ = self.request(
            "POST", f"/pairing/{CODE}", {"x": 1}, token=TOKEN
        )
        self.assertEqual(status, 405)
        status, _ = self.request("GET", f"/pairing/{CODE}/confirm")
        self.assertEqual(status, 405)

    def test_non_ascii_bearer_is_401_not_a_dropped_connection(self) -> None:
        # hmac.compare_digest raises TypeError on non-ASCII str input;
        # unguarded, that killed the handler thread and the client saw
        # a dropped connection instead of the contract's one 401.
        weird = "Bearer t" + chr(0xF6) + "k" + chr(0xE9) + "n"
        status, body = self.request(
            "GET", "/pairing", token=None, headers={"Authorization": weird}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        # The server is unharmed: a correct request still works.
        status, _ = self.request("GET", "/pairing", token=TOKEN)
        self.assertEqual(status, 200)

    def test_oversized_body_is_413(self) -> None:
        status, _ = self.request(
            "POST", "/pairing/register",
            {"code": CODE, "nonce": NONCE, "machine_id": MACHINE,
             "hostname": "x" * 70000},
        )
        self.assertEqual(status, 413)


FLEET_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTFLEETKEYMATERIAL0000"
    " freetalon-fleet-control"
)
OPERATOR_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTOPERATORKEYMATERIAL0 operator"
)


class PairingFleetKeyTests(unittest.TestCase):
    """Confirm-time fleet key injection (TRACKER #127): with
    FREETALON_FLEET_PUBKEY_PATH configured (make_server's
    fleet_pubkey_path), every confirm's claim bundle carries the
    fleet control key, whatever the operator composed."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.pubkey_path = tmp / "fleet-control-key.pub"
        self.pubkey_path.write_text(FLEET_KEY + "\n")
        self.clock = FakeClock()
        self.store = PairingStore(
            tmp / "store.json", ttl_seconds=600, now_fn=self.clock
        )
        self.httpd = make_server(
            self.store,
            TOKEN,
            host="127.0.0.1",
            port=0,
            fleet_pubkey_path=str(self.pubkey_path),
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
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.client = PairingServerTests.__new__(PairingServerTests)
        self.client.base = self.base

    def _join_server_thread(self, thread: threading.Thread) -> None:
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())

    # reuse the tiny client from PairingServerTests
    def request(self, *args, **kwargs):
        return PairingServerTests.request(self.client, *args, **kwargs)

    def register(self, code=CODE):
        return PairingServerTests.register(self.client, code=code)

    def confirm_and_claim(self, credentials):
        status, _ = self.register()
        self.assertIn(status, (200, 201))
        status, view = self.request(
            "POST",
            f"/pairing/{CODE}/confirm",
            {"credentials": credentials},
            token=TOKEN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(view["status"], "confirmed")
        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 200)
        return body["credentials"]

    def test_confirm_injects_fleet_key(self) -> None:
        creds = self.confirm_and_claim({"attestation": "operator-was-here"})
        self.assertEqual(creds["attestation"], "operator-was-here")
        self.assertEqual(creds["ssh_authorized_keys"], [FLEET_KEY])

    def test_confirm_merges_operator_keys(self) -> None:
        creds = self.confirm_and_claim(
            {"ssh_authorized_keys": [OPERATOR_KEY]}
        )
        self.assertEqual(
            creds["ssh_authorized_keys"], [OPERATOR_KEY, FLEET_KEY]
        )

    def test_confirm_without_credentials_gets_fleet_key(self) -> None:
        status, _ = self.register()
        self.assertIn(status, (200, 201))
        status, view = self.request(
            "POST", f"/pairing/{CODE}/confirm", {}, token=TOKEN
        )
        self.assertEqual(status, 200)
        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual(status, 200)
        self.assertEqual(
            body["credentials"]["ssh_authorized_keys"], [FLEET_KEY]
        )

    def test_confirm_does_not_duplicate_fleet_key(self) -> None:
        same_material = FLEET_KEY.rsplit(" ", 1)[0] + " another-comment"
        creds = self.confirm_and_claim(
            {"ssh_authorized_keys": [same_material]}
        )
        self.assertEqual(creds["ssh_authorized_keys"], [same_material])

    def test_missing_pubkey_file_refuses_confirm(self) -> None:
        self.httpd.fleet_pubkey_path = str(
            Path(self._tmp.name) / "does-not-exist.pub"
        )
        status, _ = self.register()
        self.assertIn(status, (200, 201))
        status, body = self.request(
            "POST",
            f"/pairing/{CODE}/confirm",
            {"credentials": {"attestation": "x"}},
            token=TOKEN,
        )
        self.assertEqual(status, 500)
        self.assertIn("error", body)
        status, body = self.request("GET", f"/pairing/{CODE}")
        self.assertEqual((status, body["status"]), (404, "pending"))

    def test_with_fleet_key_and_reader_units(self) -> None:
        self.assertEqual(
            with_fleet_key(None, FLEET_KEY),
            {"ssh_authorized_keys": [FLEET_KEY]},
        )
        self.assertEqual(
            with_fleet_key({"ssh_authorized_keys": "not-a-list"}, FLEET_KEY),
            {"ssh_authorized_keys": [FLEET_KEY]},
        )
        self.assertEqual(read_fleet_pubkey(str(self.pubkey_path)), FLEET_KEY)
        bad = Path(self._tmp.name) / "bad.pub"
        bad.write_text("not a key\n")
        with self.assertRaises(FleetKeyUnavailable):
            read_fleet_pubkey(str(bad))
        with self.assertRaises(FleetKeyUnavailable):
            read_fleet_pubkey(str(Path(self._tmp.name) / "absent.pub"))


if __name__ == "__main__":
    unittest.main()