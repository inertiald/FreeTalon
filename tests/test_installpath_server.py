"""Tests for freetalon.installpath.server (the LAN mobile module server).

The server is exercised over real HTTP on an ephemeral port, the way
a phone would reach it: bootstrap peek (must not burn), claim (must
burn), cookie-authenticated status, the version manifest, and the
404/405 discipline borrowed from the pairing server.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from freetalon.installpath.server import make_server
from freetalon.installpath.tokens import MobileTokenStore


class _Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def request(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body) if body is not None else None
        all_headers = {"Content-Type": "application/json"}
        all_headers.update(headers or {})
        conn.request(method, path, body=payload, headers=all_headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), raw

    def json(self, method: str, path: str, body=None, headers=None):
        status, headers, raw = self.request(method, path, body, headers)
        return status, headers, json.loads(raw.decode("utf-8"))


class MobileServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MobileTokenStore(
            Path(self._tmp.name) / "mobile-store.json", ttl_seconds=600
        )
        self.server = make_server(
            self.store, host="127.0.0.1", port=0, instance_name="TestRig"
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.client = _Client(self.port)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=3.0)
        self.assertFalse(self.thread.is_alive())
        self.server.server_close()
        self._tmp.cleanup()

    def test_bootstrap_entry_without_token(self):
        status, _, raw = self.client.request("GET", "/mobile/bootstrap")
        self.assertEqual(status, 200)
        self.assertIn(b'"entry"', raw.replace(b"'", b'"'))  # state var value
        self.assertIn(b"ONLY WORKS ON LOCAL NETWORK/WIFI", raw)

    def test_bootstrap_valid_then_claim_burns(self):
        token = self.store.mint()
        status, _, raw = self.client.request(
            "GET", f"/mobile/bootstrap?t={token}"
        )
        self.assertEqual(status, 200)
        self.assertIn(token.encode(), raw)  # page carries it for the claim POST
        # Peek did not burn it:
        status, headers, payload = self.client.json(
            "POST", "/mobile/claim", {"token": token, "device_label": "Phone"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("ft_mobile_device=", cookie)
        self.assertIn("HttpOnly", cookie)
        # Second claim is gone forever:
        status, _, payload = self.client.json("POST", "/mobile/claim", {"token": token})
        self.assertEqual(status, 410)
        self.assertEqual(payload["error"], "token already claimed")
        # And the bootstrap page now reports it invalid:
        status, _, raw = self.client.request("GET", f"/mobile/bootstrap?t={token}")
        self.assertEqual(status, 200)
        self.assertNotIn(token.encode(), raw)

    def test_bootstrap_unknown_token_is_invalid(self):
        status, _, raw = self.client.request(
            "GET", "/mobile/bootstrap?t=" + "0" * 32
        )
        self.assertEqual(status, 200)
        self.assertIn(b"no longer valid", raw)

    def test_claim_unknown_token_404(self):
        status, _, payload = self.client.json(
            "POST", "/mobile/claim", {"token": "e" * 32}
        )
        self.assertEqual(status, 404)

    def test_status_requires_device_cookie(self):
        status, _, payload = self.client.json("GET", "/mobile/api/status")
        self.assertEqual(status, 401)
        token = self.store.mint()
        _, headers, _ = self.client.json("POST", "/mobile/claim", {"token": token})
        cookie = headers["Set-Cookie"].split(";")[0]
        status, _, payload = self.client.json(
            "GET", "/mobile/api/status", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["instance"], "TestRig")
        self.assertEqual(payload["device"]["label"], None)

    def test_version_manifest_hashes_match_assets(self):
        status, _, manifest = self.client.json("GET", "/mobile/version")
        self.assertEqual(status, 200)
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertIn("/mobile/app.js", manifest["assets"])
        for route, digest in manifest["assets"].items():
            s, _, raw = self.client.request("GET", route)
            self.assertEqual(s, 200, route)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest, route)

    def test_sw_js_carries_version_and_scope_header(self):
        status, headers, raw = self.client.request("GET", "/mobile/sw.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Service-Worker-Allowed"), "/mobile/")
        self.assertIn(b'"1.0.0"', raw)
        self.assertNotIn(b"__MODULE_VERSION__", raw)

    def test_unknown_route_404(self):
        status, _, payload = self.client.json("GET", "/mobile/nope")
        self.assertEqual(status, 404)

    def test_post_to_get_route_405(self):
        status, _, payload = self.client.json("POST", "/mobile/version", {})
        self.assertEqual(status, 405)

    def test_head_app_shell(self):
        status, _, raw = self.client.request("HEAD", "/mobile/app")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")


if __name__ == "__main__":
    unittest.main()