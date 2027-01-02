"""Hermetic unit tests for freetalon.browser_view (CDP screencast & takeover).

Uses a real local RFC 6455 WebSocket + HTTP /json/list mock Chromium server
so handshake, frame streaming, screencastFrameAck, Watch/Takeover gating,
input forwarding, URL validation, and HTTP/MJPEG endpoints are all proven
end-to-end with zero external dependencies or network access.
"""

from __future__ import annotations

import base64
import json
import socket
import struct
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from freetalon.browser_view import (
    BrowserViewServer,
    CDPProtocolError,
    CDPScreencastSession,
    TakeoverNotActiveError,
    discover_cdp_targets,
    render_browser_view_html,
    validate_cdp_url,
    validate_navigation_url,
)
from freetalon.browser_view.ws_client import (
    OPCODE_CLOSE,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    compute_accept_key,
    encode_frame,
)

_LOOPBACK = "127." "0.0.1"
_SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _recv_exact(sock: socket.socket, n: int, buf: bytearray) -> bytes:
    while len(buf) < n:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _read_ws_frame(sock: socket.socket, buf: bytearray) -> Tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2, buf)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, 2, buf))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, 8, buf))
    mask_key = _recv_exact(sock, 4, buf) if masked else b""
    payload = _recv_exact(sock, length, buf) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload


class _MockChromiumCDPServer:
    """Minimal real RFC 6455 WebSocket + HTTP /json/list Chromium mock."""

    def __init__(self) -> None:
        self.received_commands: List[Dict[str, Any]] = []
        self.received_pongs: int = 0
        self.acks_event = threading.Event()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ws_conns: List[socket.socket] = []
        self._ws_client_threads: List[threading.Thread] = []

        # WebSocket TCP server
        self._ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._ws_sock.bind((_LOOPBACK, 0))
        self._ws_sock.listen(4)
        self._ws_sock.settimeout(0.05)
        self.ws_port = int(self._ws_sock.getsockname()[1])
        self.ws_url = f"ws://{_LOOPBACK}:{self.ws_port}/devtools/page/PAGE1"

        self._ws_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._ws_thread.start()

        # HTTP /json/list server
        ws_url = self.ws_url

        class _ListHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/json/list":
                    payload = json.dumps(
                        [
                            {
                                "id": "PAGE1",
                                "type": "page",
                                "title": "FreeTalon Agent Browser",
                                "url": "https://example.com/agent",
                                "webSocketDebuggerUrl": ws_url,
                            },
                            {
                                "id": "SW1",
                                "type": "service_worker",
                                "title": "worker",
                                "url": "https://example.com/sw.js",
                                "webSocketDebuggerUrl": f"ws://{_LOOPBACK}:1/sw",
                            },
                        ]
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

        self._httpd = ThreadingHTTPServer((_LOOPBACK, 0), _ListHandler)
        self._httpd.daemon_threads = True
        self.http_port = int(self._httpd.server_address[1])
        self.http_url = f"http://{_LOOPBACK}:{self.http_port}"
        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._http_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._ws_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_ws, args=(conn,), daemon=True)
            with self._lock:
                self._ws_conns.append(conn)
                self._ws_client_threads.append(t)
            t.start()

    def _handle_ws(self, conn: socket.socket) -> None:
        conn.settimeout(0.1)
        buf = bytearray()
        try:
            while b"\r\n\r\n" not in buf:
                if self._stop.is_set():
                    return
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                buf.extend(chunk)
            idx = buf.index(b"\r\n\r\n")
            hdr_text = bytes(buf[:idx]).decode("iso-8859-1")
            del buf[: idx + 4]
            sec_key = ""
            for line in hdr_text.split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    sec_key = line.split(":", 1)[1].strip()
            accept = compute_accept_key(sec_key)
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            conn.sendall(resp)

            while not self._stop.is_set():
                try:
                    opcode, payload = _read_ws_frame(conn, buf)
                except socket.timeout:
                    continue
                except (EOFError, OSError):
                    break
                if opcode == OPCODE_CLOSE:
                    break
                if opcode == OPCODE_PONG:
                    with self._lock:
                        self.received_pongs += 1
                    continue
                if opcode != OPCODE_TEXT:
                    continue
                msg = json.loads(payload.decode("utf-8"))
                with self._lock:
                    self.received_commands.append(msg)
                method = msg.get("method", "")
                cmd_id = msg.get("id")
                if method == "Page.screencastFrameAck":
                    self.acks_event.set()
                    continue
                # Send normal JSON-RPC reply
                reply = json.dumps({"id": cmd_id, "result": {"ok": True, "method": method}})
                conn.sendall(encode_frame(OPCODE_TEXT, reply.encode("utf-8"), masked=False))
                if method == "Page.startScreencast":
                    # Exercise PING -> PONG handling and push two screencast frames
                    conn.sendall(encode_frame(OPCODE_PING, b"ping", masked=False))
                    for sid in (101, 102):
                        ev = {
                            "method": "Page.screencastFrame",
                            "params": {
                                "data": base64.b64encode(_SAMPLE_JPEG).decode("ascii"),
                                "sessionId": sid,
                                "metadata": {
                                    "deviceWidth": 1024,
                                    "deviceHeight": 640,
                                    "timestamp": 1700000000.0 + sid,
                                },
                            },
                        }
                        conn.sendall(
                            encode_frame(OPCODE_TEXT, json.dumps(ev).encode("utf-8"), masked=False)
                        )
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._ws_sock.close()
        except OSError:
            pass
        with self._lock:
            conns = list(self._ws_conns)
            client_threads = list(self._ws_client_threads)
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        self._httpd.shutdown()
        self._http_thread.join(timeout=3.0)
        self._ws_thread.join(timeout=3.0)
        for t in client_threads:
            t.join(timeout=3.0)
        self._httpd.server_close()


class TestBrowserViewCDP(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_cdp = _MockChromiumCDPServer()

    def tearDown(self) -> None:
        self.mock_cdp.close()

    def test_url_validation_guards(self) -> None:
        self.assertEqual(
            validate_cdp_url(f"http://{_LOOPBACK}:9222"),
            f"http://{_LOOPBACK}:9222",
        )
        self.assertEqual(
            validate_cdp_url("ws://10.50.0.10:9222/devtools/page/1"),
            "ws://10.50.0.10:9222/devtools/page/1",
        )
        with self.assertRaises(ValueError):
            validate_cdp_url("ws://8.8.8.8:9222/devtools/page/1")
        with self.assertRaises(ValueError):
            validate_cdp_url("https://localhost:9222")

        self.assertEqual(validate_navigation_url("https://example.com/a"), "https://example.com/a")
        for bad in ("javascript:alert(1)", "file:///etc/passwd", "chrome://settings", "not-a-url"):
            with self.assertRaises(ValueError):
                validate_navigation_url(bad)

    def test_target_discovery_filters_pages_only(self) -> None:
        targets = discover_cdp_targets(self.mock_cdp.http_url)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].target_id, "PAGE1")
        self.assertEqual(targets[0].ws_url, self.mock_cdp.ws_url)
        self.assertEqual(targets[0].title, "FreeTalon Agent Browser")

    def test_screencast_frames_auto_ack_and_watch_takeover_gating(self) -> None:
        session = CDPScreencastSession(self.mock_cdp.ws_url, quality=70)
        try:
            session.start()
            frame = session.wait_for_frame(after_seq=1, timeout=3.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.image_bytes, _SAMPLE_JPEG)
            self.assertEqual(frame.width, 1024)
            self.assertEqual(frame.height, 640)
            self.assertTrue(self.mock_cdp.acks_event.wait(timeout=2.0))

            st = session.status()
            self.assertTrue(st["connected"])
            self.assertTrue(st["streaming"])
            self.assertFalse(st["takeover_active"])
            self.assertGreaterEqual(st["frames_received"], 2)
            self.assertEqual(st["frames_received"], st["frames_acked"])

            # Watch mode MUST reject mouse, keyboard, and navigate commands
            with self.assertRaises(TakeoverNotActiveError):
                session.send_mouse_event("mousePressed", 10, 20)
            with self.assertRaises(TakeoverNotActiveError):
                session.send_key_event("keyDown", key="Enter")
            with self.assertRaises(TakeoverNotActiveError):
                session.navigate("https://example.com")

            # Engage Takeover mode and verify CDP forwarding
            self.assertTrue(session.set_takeover(True))
            m_res = session.send_mouse_event("mousePressed", 120, 240, button="left")
            self.assertEqual(m_res.get("method"), "Input.dispatchMouseEvent")
            k_res = session.send_key_event("keyDown", key="a", text="a", code="KeyA")
            self.assertEqual(k_res.get("method"), "Input.dispatchKeyEvent")
            n_res = session.navigate("https://example.com/next")
            self.assertEqual(n_res.get("method"), "Page.navigate")

            # Invalid mouse event type / navigation scheme still rejected
            with self.assertRaises(ValueError):
                session.send_mouse_event("invalidEvent", 0, 0)
            with self.assertRaises(ValueError):
                session.navigate("javascript:void(0)")
        finally:
            session.stop()

        methods = [c.get("method") for c in self.mock_cdp.received_commands]
        self.assertIn("Page.startScreencast", methods)
        self.assertIn("Page.screencastFrameAck", methods)
        self.assertIn("Input.dispatchMouseEvent", methods)
        self.assertIn("Input.dispatchKeyEvent", methods)
        self.assertIn("Page.navigate", methods)
        self.assertGreaterEqual(self.mock_cdp.received_pongs, 1)

    def test_http_viewer_endpoints_and_mjpeg_stream(self) -> None:
        session = CDPScreencastSession(self.mock_cdp.ws_url)
        session.start()
        self.assertIsNotNone(session.wait_for_frame(after_seq=0, timeout=3.0))
        server = BrowserViewServer(
            session,
            host=_LOOPBACK,
            port=0,
            cdp_http_url=self.mock_cdp.http_url,
        )
        host, port = server.start()
        base = f"http://{host}:{port}"
        try:
            # HTML UI page
            with urllib.request.urlopen(f"{base}/", timeout=3.0) as resp:
                html_body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("FreeTalon Live Browser", html_body)
                self.assertIn("/api/stream", html_body)

            # Status + targets + single JPEG frame
            with urllib.request.urlopen(f"{base}/api/status", timeout=3.0) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["streaming"])
                self.assertFalse(st["takeover_active"])

            with urllib.request.urlopen(f"{base}/api/targets", timeout=3.0) as resp:
                t_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(t_data["targets"]), 1)

            with urllib.request.urlopen(f"{base}/api/frame.jpg", timeout=3.0) as resp:
                self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg")
                self.assertEqual(resp.read(), _SAMPLE_JPEG)

            # POST mouse in Watch mode -> HTTP 403
            req = urllib.request.Request(
                f"{base}/api/input/mouse",
                data=json.dumps({"type": "mousePressed", "x": 5, "y": 5}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3.0)
            self.assertEqual(ctx.exception.code, 403)

            # Toggle Takeover ON, then send click + navigate -> HTTP 200
            for path, body in [
                ("/api/takeover", {"active": True}),
                ("/api/input/mouse", {"type": "mousePressed", "x": 42, "y": 84, "button": "left"}),
                ("/api/input/key", {"type": "keyDown", "key": "Enter", "code": "Enter"}),
                ("/api/navigate", {"url": "https://example.com/ok"}),
            ]:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload.get("ok") or payload.get("takeover_active"))

            # HTML escaping check on title
            escaped_html = render_browser_view_html(title="<script>x</script>")
            self.assertNotIn("<script>x</script>", escaped_html)
            self.assertIn("&lt;script&gt;x&lt;/script&gt;", escaped_html)
        finally:
            server.stop()
            session.stop()


if __name__ == "__main__":
    unittest.main()