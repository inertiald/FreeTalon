"""The LAN mobile module server (install pathway, slice 1).

Serves the mobile dashboard module to phones on the local network:
the QR bootstrap page, the one-time claim, the PWA shell + assets,
the version manifest the service worker updates against, and the
authenticated status API. Design: docs/install-pathway-design.md
§§4-5.

Posture, inherited from the pairing server (freetalon/pairing):
stdlib http.server, threaded; request bodies capped; responses are
JSON or the module's own static assets; the log line carries
method/path/status only — and never the query string, because the
bootstrap URL carries a live token in it.

This server is a separate process from the desktop dashboard on
purpose: the dashboard stays bound to 127.0.0.1 (a security
property), while this server binds the LAN so a phone can reach it.
It holds no operator credentials: the worst a LAN peer can do
without a bootstrap token or a device cookie is read the module
shell, which contains no instance data.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .tokens import (
    MobileTokenStore,
    STATUS_PENDING,
    TokenAlreadyClaimed,
    TokenExpired,
    TokenNotFound,
    default_store_path,
)

MODULE_VERSION = "1.0.0"
DEFAULT_PORT = 8767
MAX_BODY = 65536
DEVICE_COOKIE = "ft_mobile_device"
DEVICE_COOKIE_MAX_AGE = 34560000  # 400 days

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

_ASSET_TYPES = {
    "app.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json",
    "icon.svg": "image/svg+xml",
}

_ASSET_ROUTES = {
    "/mobile/app": "app.html",
    "/mobile/app.js": "app.js",
    "/mobile/sw.js": "sw.js",
    "/mobile/manifest.webmanifest": "manifest.webmanifest",
    "/mobile/icon.svg": "icon.svg",
}


def lan_ip() -> str:
    """This machine's primary LAN address, best effort.

    The UDP "connect" sends nothing; it only makes the kernel pick
    the outbound interface, whose address is the one a phone on the
    same network can reach.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        pass
    finally:
        sock.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def bootstrap_url(host: str, port: int, token: str) -> str:
    return f"http://{host}:{port}/mobile/bootstrap?t={token}"


class _Context:
    def __init__(
        self,
        store: MobileTokenStore,
        instance_name: str,
        assets_dir: Path,
    ) -> None:
        self.store = store
        self.instance_name = instance_name
        self.assets_dir = assets_dir

    def asset_bytes(self, name: str) -> bytes:
        raw = (self.assets_dir / name).read_bytes()
        if name == "sw.js":
            raw = raw.replace(
                b"__MODULE_VERSION__", MODULE_VERSION.encode("utf-8")
            )
        return raw

    def version_manifest(self) -> dict[str, Any]:
        assets = {}
        for route, name in sorted(_ASSET_ROUTES.items()):
            assets[route] = hashlib.sha256(self.asset_bytes(name)).hexdigest()
        return {"version": MODULE_VERSION, "assets": assets}

    def bootstrap_page(self, state: str, token: str) -> bytes:
        html = (self.assets_dir / "bootstrap.html").read_text(encoding="utf-8")
        html = html.replace("__BOOTSTRAP_STATE__", state)
        html = html.replace("__BOOTSTRAP_TOKEN__", token if state == "valid" else "")
        html = html.replace("__INSTANCE_NAME__", self.instance_name)
        return html.encode("utf-8")


def make_server(
    store: MobileTokenStore,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    instance_name: str = "FreeTalon",
    assets_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Build (and bind) the module server; the caller serve_forever()s."""
    ctx = _Context(store, instance_name, Path(assets_dir) if assets_dir else ASSETS_DIR)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # -- plumbing ---------------------------------------------------

        def log_message(self, fmt: str, *args: Any) -> None:
            # Method + path (NO query string: bootstrap URLs carry
            # live tokens) + status, mirroring the pairing server.
            status = args[1] if len(args) > 1 else "-"
            path = urlparse(self.path).path
            print(f"[mobile] {self.command} {path} -> {status}", flush=True)

        def _send(self, status: int, body: bytes, content_type: str,
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, payload: dict[str, Any],
                  headers: dict[str, str] | None = None) -> None:
            self._send(
                status,
                json.dumps(payload).encode("utf-8"),
                "application/json",
                headers,
            )

        def _read_json(self) -> dict[str, Any] | None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                           {"error": "body too large"})
                return None
            raw = self.rfile.read(length) if length else b""
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeDecodeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
                return None
            return parsed if isinstance(parsed, dict) else {}

        def _device(self) -> dict[str, Any] | None:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie") or "")
            except Exception:
                return None
            morsel = cookie.get(DEVICE_COOKIE)
            if morsel is None:
                return None
            return ctx.store.authenticate(morsel.value)

        # -- routes -------------------------------------------------------

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/mobile/bootstrap":
                params = parse_qs(parsed.query)
                token = (params.get("t") or [""])[0]
                if not token:
                    state = "entry"
                elif ctx.store.peek(token) == STATUS_PENDING:
                    state = "valid"
                else:
                    state = "invalid"
                self._send(
                    HTTPStatus.OK,
                    ctx.bootstrap_page(state, token),
                    "text/html; charset=utf-8",
                )
                return
            if path in _ASSET_ROUTES:
                name = _ASSET_ROUTES[path]
                headers = {}
                if name == "sw.js":
                    headers["Service-Worker-Allowed"] = "/mobile/"
                self._send(
                    HTTPStatus.OK, ctx.asset_bytes(name), _ASSET_TYPES[name], headers
                )
                return
            if path == "/mobile/version":
                self._json(HTTPStatus.OK, ctx.version_manifest())
                return
            if path == "/mobile/api/status":
                device = self._device()
                if device is None:
                    self._json(HTTPStatus.UNAUTHORIZED, {"error": "not paired"})
                    return
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "instance": ctx.instance_name,
                        "module_version": MODULE_VERSION,
                        "server_time": time.time(),
                        "device": device,
                    },
                )
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        do_HEAD = do_GET

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path != "/mobile/claim":
                if path == "/mobile/bootstrap" or path in _ASSET_ROUTES or path in (
                    "/mobile/version",
                    "/mobile/api/status",
                ):
                    self._json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"error": "method not allowed"},
                    )
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            body = self._read_json()
            if body is None:
                return
            token = body.get("token")
            label = body.get("device_label")
            try:
                credential = ctx.store.claim(
                    token if isinstance(token, str) else "",
                    device_label=label if isinstance(label, str) else None,
                )
            except TokenNotFound:
                self._json(HTTPStatus.NOT_FOUND, {"error": "unknown token"})
                return
            except TokenExpired:
                self._json(HTTPStatus.GONE, {"error": "token expired"})
                return
            except TokenAlreadyClaimed:
                self._json(HTTPStatus.GONE, {"error": "token already claimed"})
                return
            cookie = (
                f"{DEVICE_COOKIE}={credential}; HttpOnly; SameSite=Lax; "
                f"Path=/mobile; Max-Age={DEVICE_COOKIE_MAX_AGE}"
            )
            self._json(
                HTTPStatus.OK, {"ok": True}, headers={"Set-Cookie": cookie}
            )

        do_PUT = do_POST
        do_DELETE = do_POST
        do_PATCH = do_POST

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main() -> int:
    """Standalone entry: python -m freetalon.installpath.

    Configuration is environment-only, like the pairing server:
    FREETALON_MOBILE_HOST (default 0.0.0.0 — this server exists to be
    reached on the LAN), FREETALON_MOBILE_PORT (8767),
    FREETALON_MOBILE_STORE_PATH, FREETALON_INSTANCE_NAME,
    FREETALON_MOBILE_TTL_SECONDS (600).
    """
    from .qr import encode_matrix, render_text

    host = os.environ.get("FREETALON_MOBILE_HOST", "0.0.0.0")
    port = int(os.environ.get("FREETALON_MOBILE_PORT", str(DEFAULT_PORT)))
    store_path = os.environ.get("FREETALON_MOBILE_STORE_PATH")
    ttl = int(os.environ.get("FREETALON_MOBILE_TTL_SECONDS", "600"))
    instance_name = os.environ.get("FREETALON_INSTANCE_NAME", "FreeTalon")
    store = MobileTokenStore(
        Path(store_path) if store_path else default_store_path(),
        ttl_seconds=ttl,
    )
    server = make_server(store, host=host, port=port, instance_name=instance_name)
    bound_host, bound_port = server.server_address[:2]
    token = store.mint()
    url = bootstrap_url(lan_ip(), bound_port, token)
    print("FreeTalon mobile module server", flush=True)
    print(f"  instance : {instance_name}", flush=True)
    print(f"  listening: {bound_host}:{bound_port} (LAN)", flush=True)
    print(flush=True)
    print("QR for mobile app (ONLY WORKS ON LOCAL NETWORK/WIFI)", flush=True)
    print(render_text(encode_matrix(url)), flush=True)
    print(flush=True)
    print(f"  link: {url}", flush=True)
    print("  (the dashboard shows a fresh QR on every view; this one", flush=True)
    print(f"   expires in {ttl} seconds and works exactly once)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0
