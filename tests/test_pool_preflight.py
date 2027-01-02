"""Hermetic unit tests for freetalon.recovery.pool_preflight."""

from __future__ import annotations

import http.server
import io
import json
import socket
import threading
import unittest
from contextlib import redirect_stdout
from typing import Any

from freetalon.recovery.pool_preflight import (
    PoolLegTarget,
    PoolPreflightError,
    main,
    parse_leg_target,
    recover_serving_pool,
    render_pool_llama_dropin,
    run_inference_canary,
    run_pool_start_preflight,
)


def _start_ephemeral_tcp_listener() -> tuple[socket.socket, int, threading.Event, threading.Thread]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("localhost", 0))
    sock.listen(8)
    port = sock.getsockname()[1]
    stop_evt = threading.Event()

    def _loop() -> None:
        sock.settimeout(0.05)
        while not stop_evt.is_set():
            try:
                conn, _ = sock.accept()
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return sock, port, stop_evt, thread


def _start_mock_pool_http(
    *,
    health_ok: bool = True,
    post_health_ok: bool = True,
    generation_status: int = 200,
    generation_text: str = "PONG",
    drop_on_inference: bool = False,
) -> tuple[http.server.ThreadingHTTPServer, str, dict[str, int], threading.Thread]:
    state = {"health_calls": 0, "gen_calls": 0}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                state["health_calls"] += 1
                ok = health_ok if state["gen_calls"] == 0 else post_health_ok
                code = 200 if ok else 503
                body = b'{"status":"ok"}' if ok else b'{"status":"error"}'
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/v1/chat/completions":
                state["gen_calls"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if drop_on_inference:
                    # Simulate ABRT / abrupt socket close on first inference
                    self.connection.close()
                    return
                body = json.dumps(
                    {
                        "choices": [
                            {"message": {"role": "assistant", "content": generation_text}}
                        ]
                    }
                ).encode("utf-8")
                self.send_response(generation_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("localhost", 0), _Handler)
    port = srv.server_address[1]
    thread = threading.Thread(
        target=srv.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    return srv, f"http://localhost:{port}", state, thread


class PoolPreflightTest(unittest.TestCase):
    def test_parse_leg_and_validation_rejects_unsafe_inputs(self) -> None:
        leg = parse_leg_target("9c00=10.99.0.10:50052@node@10.50.0.10")
        self.assertEqual(leg.name, "9c00")
        self.assertEqual(leg.host, "10.99.0.10")
        self.assertEqual(leg.port, 50052)
        self.assertEqual(leg.ssh_target, "node@10.50.0.10")

        for bad in (
            "no-equals-sign",
            "bad;name=10.99.0.10:50052",
            "9c00=10.99.0.10:notaport",
            "9c00=10.99.0.10:70000",
            "9c00=10.99.0.10;rm:50052",
        ):
            with self.assertRaises(PoolPreflightError):
                parse_leg_target(bad)

        with self.assertRaises(PoolPreflightError):
            PoolLegTarget(name="9c00", host="10.99.0.10", port=50052, unit_name="evil;sh")

    def test_preflight_restarts_legs_and_verifies_live_tcp_accept(self) -> None:
        sock, port, stop_evt, thread = _start_ephemeral_tcp_listener()
        restarted: list[str] = []
        try:
            leg = PoolLegTarget(name="9c00", host="localhost", port=port)
            report = run_pool_start_preflight(
                [leg],
                restart_leg_fn=lambda target: (restarted.append(target.name) or True, ""),
                ready_timeout_s=3.0,
                poll_interval_s=0.05,
            )
            self.assertTrue(report.ok)
            self.assertEqual(restarted, ["9c00"])
            self.assertEqual(len(report.legs), 1)
            self.assertTrue(report.legs[0].tcp_ready)
            self.assertGreaterEqual(report.legs[0].attempts, 1)
            self.assertIn("PASS", report.to_markdown())
        finally:
            stop_evt.set()
            sock.close()
            thread.join(timeout=3.0)
            self.assertFalse(thread.is_alive())

    def test_preflight_fails_closed_when_restart_or_tcp_fails(self) -> None:
        leg_a = PoolLegTarget(name="9c00", host="10.99.0.10", port=50052)
        leg_b = PoolLegTarget(name="9c2c", host="10.99.0.14", port=50052)

        t = [0.0]

        def fake_clock() -> float:
            return t[0]

        def fake_sleep(dt: float) -> None:
            t[0] += dt

        report = run_pool_start_preflight(
            [leg_a, leg_b],
            restart_leg_fn=lambda leg: (False, "ssh refused")
            if leg.name == "9c00"
            else (True, ""),
            probe_fn=lambda _h, _p, _to: (False, "connection timed out"),
            ready_timeout_s=0.5,
            poll_interval_s=0.25,
            sleep_fn=fake_sleep,
            clock_fn=fake_clock,
        )
        self.assertFalse(report.ok)
        self.assertFalse(report.legs[0].restarted)
        self.assertIn("ssh refused", report.legs[0].error)
        self.assertTrue(report.legs[1].restarted)
        self.assertFalse(report.legs[1].tcp_ready)
        self.assertIn("connection timed out", report.legs[1].error)

    def test_canary_passes_on_live_http_server_with_stable_pid(self) -> None:
        srv, base_url, state, thread = _start_mock_pool_http(generation_text="PONG")
        try:
            res = run_inference_canary(
                base_url,
                expect_substring="PONG",
                get_pid_fn=lambda: 1340736,
            )
            self.assertTrue(res.ok)
            self.assertTrue(res.pre_health_ok)
            self.assertTrue(res.generation_ok)
            self.assertTrue(res.post_health_ok)
            self.assertTrue(res.pid_unchanged)
            self.assertEqual(res.response_text, "PONG")
            self.assertEqual(state["health_calls"], 2)
            self.assertEqual(state["gen_calls"], 1)
        finally:
            srv.shutdown()
            thread.join(timeout=3.0)
            srv.server_close()
            self.assertFalse(thread.is_alive())

    def test_canary_catches_idle_healthy_crash_and_pid_change(self) -> None:
        # Case A: idle /health is 200 OK, but first inference drops socket (ABRT)
        srv_drop, url_drop, _, thread_drop = _start_mock_pool_http(
            health_ok=True, post_health_ok=False, drop_on_inference=True
        )
        try:
            res_drop = run_inference_canary(url_drop, timeout_s=3.0)
            self.assertFalse(res_drop.ok)
            self.assertTrue(res_drop.pre_health_ok)
            self.assertFalse(res_drop.generation_ok)
            self.assertFalse(res_drop.post_health_ok)
        finally:
            srv_drop.shutdown()
            thread_drop.join(timeout=3.0)
            srv_drop.server_close()
            self.assertFalse(thread_drop.is_alive())

        # Case B: inference succeeds but MainPID changed (silent restart)
        srv_ok, url_ok, _, thread_ok = _start_mock_pool_http(generation_text="PONG")
        pids = iter([1001, 2002])
        try:
            res_pid = run_inference_canary(url_ok, get_pid_fn=lambda: next(pids))
            self.assertFalse(res_pid.ok)
            self.assertTrue(res_pid.generation_ok)
            self.assertFalse(res_pid.pid_unchanged)
            self.assertIn("MainPID changed 1001->2002", res_pid.error)
        finally:
            srv_ok.shutdown()
            thread_ok.join(timeout=3.0)
            srv_ok.server_close()
            self.assertFalse(thread_ok.is_alive())

    def test_recover_serving_pool_enforces_strict_sequence(self) -> None:
        srv, base_url, _, thread = _start_mock_pool_http(generation_text="PONG")
        order: list[str] = []
        leg = PoolLegTarget(name="9c00", host="10.99.0.10", port=50052)
        try:
            report = recover_serving_pool(
                [leg],
                base_url,
                on_capture=lambda: order.append("capture"),
                stop_pool_fn=lambda: (order.append("stop") or True, ""),
                restart_leg_fn=lambda l: (order.append(f"restart:{l.name}") or True, ""),
                probe_fn=lambda _h, _p, _t: (order.append("probe") or True, ""),
                start_pool_fn=lambda: (order.append("start") or True, ""),
                get_pid_fn=lambda: 7777,
                ready_timeout_s=2.0,
                health_timeout_s=2.0,
                poll_interval_s=0.05,
            )
            self.assertTrue(report.ok)
            self.assertEqual(report.stage_failed, "")
            self.assertEqual(order, ["capture", "stop", "restart:9c00", "probe", "start"])
            self.assertEqual(
                report.events,
                ("capture", "stop_pool", "preflight_rpc_legs", "start_pool", "wait_health", "inference_canary"),
            )
            self.assertIn("Serving Pool Recovery: PASS", report.to_markdown())
        finally:
            srv.shutdown()
            thread.join(timeout=3.0)
            srv.server_close()
            self.assertFalse(thread.is_alive())

    def test_render_dropin_and_cli_demo_roundtrip(self) -> None:
        legs = [
            parse_leg_target("9c00=10.99.0.10:50052"),
            parse_leg_target("9c2c=10.99.0.14:50052"),
        ]
        dropin = render_pool_llama_dropin(legs, ready_timeout_s=25.0)
        self.assertIn("[Service]", dropin)
        self.assertIn("ExecStartPre=", dropin)
        self.assertIn("freetalon.recovery.pool_preflight preflight", dropin)
        self.assertIn("9c00=10.99.0.10:50052", dropin)
        self.assertIn("9c2c=10.99.0.14:50052", dropin)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["demo"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["preflight"]["ok"])
        self.assertTrue(payload["canary"]["ok"])


if __name__ == "__main__":
    unittest.main()