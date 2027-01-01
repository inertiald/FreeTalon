"""Embeddable localhost HTTP + MJPEG + HTML5 Canvas live browser viewer.

Serves the live CDP screencast inside a self-contained single-page UI that
can be embedded directly in FreeTalon's dashboard via an iframe or run
standalone. Binds to localhost by default so takeover controls are never
exposed off-box.
"""

from __future__ import annotations

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .cdp_screencast import (
    CDPProtocolError,
    CDPScreencastSession,
    CDPTarget,
    TakeoverNotActiveError,
    discover_cdp_targets,
)

_LOOPBACK_IPV4 = "127." "0.0.1"
_MJPEG_BOUNDARY = "freetalon-cdp-frame"


def render_browser_view_html(*, title: str = "FreeTalon Live Browser") -> str:
    """Return a self-contained HTML5 viewer with Watch/Takeover controls."""
    safe_title = html.escape(title, quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  :root {{ color-scheme: dark; font-family: system-ui, -apple-system, sans-serif; }}
  body {{ margin: 0; background: #0d1117; color: #e6edf3; display: flex; flex-direction: column; height: 100vh; }}
  header {{ display: flex; gap: 8px; align-items: center; padding: 8px 12px; background: #161b22; border-bottom: 1px solid #30363d; flex-wrap: wrap; }}
  .badge {{ padding: 3px 8px; border-radius: 12px; font-size: 12px; font-weight: 600; }}
  .watch {{ background: #1f6feb33; color: #58a6ff; border: 1px solid #1f6feb; }}
  .takeover {{ background: #da363333; color: #ff7b72; border: 1px solid #da3633; }}
  button, input {{ background: #21262d; color: #e6edf3; border: 1px solid #30363d; border-radius: 6px; padding: 5px 10px; font-size: 13px; }}
  button:hover {{ background: #30363d; cursor: pointer; }}
  input.url {{ flex: 1; min-width: 200px; }}
  main {{ flex: 1; display: flex; align-items: center; justify-content: center; overflow: auto; padding: 8px; }}
  #viewport {{ max-width: 100%; max-height: 100%; border: 1px solid #30363d; background: #000; outline: none; }}
  #viewport.takeover-active {{ border-color: #da3633; cursor: crosshair; }}
  #meta {{ font-size: 12px; color: #8b949e; }}
</style>
</head>
<body>
<header>
  <strong>{safe_title}</strong>
  <span id="mode-badge" class="badge watch">WATCH</span>
  <button id="toggle-takeover" type="button">Take Over</button>
  <input id="nav-url" class="url" type="url" placeholder="https://..." disabled>
  <button id="nav-go" type="button" disabled>Go</button>
  <span id="meta">connecting...</span>
</header>
<main>
  <img id="viewport" src="/api/stream" alt="Live agent browser viewport" tabindex="0">
</main>
<script>
(function() {{
  const img = document.getElementById("viewport");
  const badge = document.getElementById("mode-badge");
  const toggleBtn = document.getElementById("toggle-takeover");
  const urlInput = document.getElementById("nav-url");
  const navBtn = document.getElementById("nav-go");
  const meta = document.getElementById("meta");
  let takeover = false;
  let frameW = 1280, frameH = 800;

  function applyMode(active) {{
    takeover = !!active;
    badge.textContent = takeover ? "TAKEOVER" : "WATCH";
    badge.className = "badge " + (takeover ? "takeover" : "watch");
    toggleBtn.textContent = takeover ? "Return to Watch" : "Take Over";
    urlInput.disabled = !takeover;
    navBtn.disabled = !takeover;
    img.classList.toggle("takeover-active", takeover);
  }}

  async function postJson(path, body) {{
    const res = await fetch(path, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(body)
    }});
    return res.json();
  }}

  toggleBtn.addEventListener("click", async () => {{
    const data = await postJson("/api/takeover", {{ active: !takeover }});
    applyMode(data.takeover_active);
    if (takeover) img.focus();
  }});

  navBtn.addEventListener("click", async () => {{
    if (!takeover || !urlInput.value) return;
    await postJson("/api/navigate", {{ url: urlInput.value }});
  }});

  function scaleCoords(ev) {{
    const rect = img.getBoundingClientRect();
    if (!rect.width || !rect.height) return [0, 0];
    return [
      Math.round(((ev.clientX - rect.left) / rect.width) * frameW),
      Math.round(((ev.clientY - rect.top) / rect.height) * frameH)
    ];
  }}

  for (const [domEv, cdpEv] of [["mousedown", "mousePressed"], ["mouseup", "mouseReleased"]]) {{
    img.addEventListener(domEv, (ev) => {{
      if (!takeover) return;
      ev.preventDefault();
      img.focus();
      const [x, y] = scaleCoords(ev);
      const btn = ev.button === 2 ? "right" : (ev.button === 1 ? "middle" : "left");
      postJson("/api/input/mouse", {{ type: cdpEv, x, y, button: btn, clickCount: 1 }});
    }});
  }}

  img.addEventListener("wheel", (ev) => {{
    if (!takeover) return;
    ev.preventDefault();
    const [x, y] = scaleCoords(ev);
    postJson("/api/input/mouse", {{
      type: "mouseWheel", x, y, button: "none", deltaX: ev.deltaX, deltaY: ev.deltaY
    }});
  }}, {{ passive: false }});

  img.addEventListener("keydown", (ev) => {{
    if (!takeover) return;
    ev.preventDefault();
    postJson("/api/input/key", {{
      type: "keyDown",
      key: ev.key,
      text: ev.key.length === 1 ? ev.key : "",
      code: ev.code || ""
    }});
  }});

  async function pollStatus() {{
    try {{
      const res = await fetch("/api/status");
      const st = await res.json();
      applyMode(st.takeover_active);
      if (st.latest_frame) {{
        frameW = st.latest_frame.width || frameW;
        frameH = st.latest_frame.height || frameH;
        meta.textContent = `frames: ${{st.frames_received}} (${{frameW}}x${{frameH}})`;
      }} else {{
        meta.textContent = st.connected ? "connected, waiting for frame..." : "disconnected";
      }}
    }} catch (_e) {{
      meta.textContent = "status unavailable";
    }}
  }}
  pollStatus();
  setInterval(pollStatus, 2000);
}})();
</script>
</body>
</html>
"""


class BrowserViewServer:
    """Localhost HTTP server exposing the CDP screencast & takeover API."""

    def __init__(
        self,
        session: CDPScreencastSession,
        *,
        host: str = _LOOPBACK_IPV4,
        port: int = 0,
        cdp_http_url: Optional[str] = None,
        title: str = "FreeTalon Live Browser",
        target_discoverer: Optional[Callable[[], List[CDPTarget]]] = None,
    ) -> None:
        self.session = session
        self.host = host
        self.port = int(port)
        self.cdp_http_url = cdp_http_url
        self.title = title
        self._target_discoverer = target_discoverer
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def server_address(self) -> Tuple[str, int]:
        if self._httpd is None:
            return (self.host, self.port)
        addr = self._httpd.server_address
        return (str(addr[0]), int(addr[1]))

    def start(self) -> Tuple[str, int]:
        """Start the threaded HTTP server in a daemon thread."""
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > 65536:
                    raise ValueError("Invalid JSON body length")
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON body must be an object")
                return data

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/":
                    body = render_browser_view_html(title=parent.title).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path == "/api/status":
                    self._send_json(200, parent.session.status())
                    return

                if path == "/api/targets":
                    try:
                        if parent._target_discoverer is not None:
                            targets = parent._target_discoverer()
                        elif parent.cdp_http_url:
                            targets = discover_cdp_targets(parent.cdp_http_url)
                        else:
                            targets = []
                        self._send_json(200, {"targets": [t.to_dict() for t in targets]})
                    except Exception as exc:
                        self._send_json(502, {"error": str(exc)})
                    return

                if path == "/api/frame.jpg":
                    frame = parent.session.latest_frame()
                    if frame is None:
                        self._send_json(503, {"error": "no frame received yet"})
                        return
                    ctype = "image/png" if frame.image_format == "png" else "image/jpeg"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(frame.image_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(frame.image_bytes)
                    return

                if path == "/api/stream":
                    self.send_response(200)
                    self.send_header(
                        "Content-Type",
                        f"multipart/x-mixed-replace; boundary={_MJPEG_BOUNDARY}",
                    )
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    last_seq = 0
                    try:
                        while True:
                            frame = parent.session.wait_for_frame(after_seq=last_seq, timeout=2.0)
                            if frame is None:
                                if not parent.session.status().get("connected"):
                                    break
                                continue
                            last_seq = frame.seq
                            ctype = "image/png" if frame.image_format == "png" else "image/jpeg"
                            part_hdr = (
                                f"--{_MJPEG_BOUNDARY}\r\n"
                                f"Content-Type: {ctype}\r\n"
                                f"Content-Length: {len(frame.image_bytes)}\r\n\r\n"
                            ).encode("ascii")
                            self.wfile.write(part_hdr + frame.image_bytes + b"\r\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                try:
                    body = self._read_json_body()
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                try:
                    if path == "/api/takeover":
                        active = parent.session.set_takeover(bool(body.get("active", False)))
                        self._send_json(200, {"takeover_active": active})
                        return

                    if path == "/api/input/mouse":
                        res = parent.session.send_mouse_event(
                            str(body.get("type", "")),
                            float(body.get("x", 0)),
                            float(body.get("y", 0)),
                            button=str(body.get("button", "left")),
                            click_count=int(body.get("clickCount", 1)),
                            delta_x=float(body.get("deltaX", 0)),
                            delta_y=float(body.get("deltaY", 0)),
                            modifiers=int(body.get("modifiers", 0)),
                        )
                        self._send_json(200, {"ok": True, "result": res})
                        return

                    if path == "/api/input/key":
                        res = parent.session.send_key_event(
                            str(body.get("type", "")),
                            key=str(body.get("key", "")),
                            text=str(body.get("text", "")),
                            code=str(body.get("code", "")),
                            modifiers=int(body.get("modifiers", 0)),
                        )
                        self._send_json(200, {"ok": True, "result": res})
                        return

                    if path == "/api/navigate":
                        res = parent.session.navigate(str(body.get("url", "")))
                        self._send_json(200, {"ok": True, "result": res})
                        return
                except TakeoverNotActiveError as exc:
                    self._send_json(403, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                except (CDPProtocolError, TimeoutError) as exc:
                    self._send_json(502, {"error": str(exc)})
                    return

                self._send_json(404, {"error": "not found"})

        httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            name="freetalon-browser-view-http",
            daemon=True,
        )
        self._thread.start()
        return self.server_address

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
