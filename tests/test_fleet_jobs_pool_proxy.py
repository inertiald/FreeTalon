"""QUEUE V Slice E E1: authenticated pool proxy contract.

The fleet-jobs server exposes /pool/<path> on the fleet interface,
gated by the existing jobs token, forwarding ONLY the allowlisted
pool paths to the llama-server on 127.0.0.1:8081. This module is
the repo twin of the operator server's inline mirror: it pins the
allowlist, the by-name refusal, the caller-inherited per-request
ceiling, and streaming-safe forwarding against a stub upstream.
"""
from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from freetalon.orchestrator.fleet_jobs import (
    POOL_PROXY_ALLOWLIST,
    POOL_PROXY_DEFAULT_TIMEOUT_S,
    forward_pool_proxy,
    pool_proxy_refusal,
    pool_proxy_timeout_s,
    pool_proxy_upstream_path,
)


class AllowlistTests(unittest.TestCase):
    def test_allowlist_exact(self):
        self.assertEqual(
            POOL_PROXY_ALLOWLIST,
            frozenset({"/v1/chat/completions", "/health", "/props",
                       "/slots"}))

    def test_upstream_path_maps_allowlisted(self):
        self.assertEqual(pool_proxy_upstream_path("/pool/health"),
                         "/health")
        self.assertEqual(
            pool_proxy_upstream_path("/pool/v1/chat/completions"),
            "/v1/chat/completions")
        self.assertEqual(pool_proxy_upstream_path("/pool/props?x=1"),
                         "/props?x=1")

    def test_upstream_path_refuses_non_allowlisted(self):
        for raw in ("/pool/metrics", "/pool/v1/models", "/pool/",
                    "/pool/health/extra", "/pool/tokenize"):
            self.assertIsNone(pool_proxy_upstream_path(raw), raw)

    def test_refusal_names_path_and_allowlist(self):
        msg = pool_proxy_refusal("/pool/metrics")
        self.assertIn("POOL-PROXY-REFUSED", msg)
        self.assertIn("/metrics", msg)
        self.assertIn("/health", msg)


class TimeoutTests(unittest.TestCase):
    def test_default_is_caller_ceiling_default(self):
        self.assertEqual(pool_proxy_timeout_s(None),
                         POOL_PROXY_DEFAULT_TIMEOUT_S)
        self.assertEqual(pool_proxy_timeout_s({}), 900.0)

    def test_caller_header_inherited(self):
        self.assertEqual(
            pool_proxy_timeout_s({"X-Pool-Timeout-S": "3600"}), 3600.0)
        self.assertEqual(
            pool_proxy_timeout_s({"x-pool-timeout-s": "12.5"}), 12.5)

    def test_bad_or_nonpositive_falls_back(self):
        for bad in ("abc", "0", "-5", ""):
            self.assertEqual(
                pool_proxy_timeout_s({"X-Pool-Timeout-S": bad}), 900.0)


class _StubUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/props":
            body = json.dumps({"total_slots": 4}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/v1/chat/completions" and payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in (b"data: one\n\n", b"data: two\n\n",
                          b"data: [DONE]\n\n"):
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.05)
            self.close_connection = True
        elif self.path == "/v1/chat/completions":
            body = json.dumps(
                {"choices": [{"message": {"content": "hi"}}],
                 "echo_model": payload.get("model")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


class ForwardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubUpstream)
        cls.port = cls.srv.server_address[1]
        cls._srv_thread = threading.Thread(
            target=cls.srv.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        cls._srv_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls._srv_thread.join(timeout=3.0)
        cls.srv.server_close()

    def _forward(self, method, raw, body=b"", headers=None):
        chunks = []
        status, ctype = forward_pool_proxy(
            method, raw, body=body, headers=headers or {},
            write_chunk=chunks.append,
            upstream_host="127.0.0.1", upstream_port=self.port)
        return status, ctype, chunks

    def test_forward_health(self):
        status, ctype, chunks = self._forward("GET", "/pool/health")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/json")
        self.assertEqual(b"".join(chunks), b'{"status":"ok"}')

    def test_forward_completion_echoes_body(self):
        body = json.dumps({"model": "bms2-s22",
                           "messages": []}).encode()
        status, _ct, chunks = self._forward(
            "POST", "/pool/v1/chat/completions", body=body,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        got = json.loads(b"".join(chunks))
        self.assertEqual(got["echo_model"], "bms2-s22")

    def test_streaming_chunks_pass_through_incrementally(self):
        body = json.dumps({"model": "m", "stream": True}).encode()
        status, ctype, chunks = self._forward(
            "POST", "/pool/v1/chat/completions", body=body,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/event-stream")
        self.assertEqual(b"".join(chunks),
                         b"data: one\n\ndata: two\n\ndata: [DONE]\n\n")
        self.assertGreaterEqual(len(chunks), 2)

    def test_forward_refuses_non_allowlisted_by_name(self):
        with self.assertRaises(ValueError) as ctx:
            self._forward("GET", "/pool/metrics")
        self.assertIn("POOL-PROXY-REFUSED", str(ctx.exception))
        self.assertIn("/metrics", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()