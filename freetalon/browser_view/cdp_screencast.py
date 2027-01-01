"""Chrome DevTools Protocol (CDP) screencast session & human takeover control.

Implements the CDP screencast recommendation from the 2026-12-26 browser-view
research note: Chromium streams JPEG/PNG frames over its DevTools WebSocket
via ``Page.startScreencast``, each frame is acknowledged via
``Page.screencastFrameAck`` so the stream never stalls, and human takeover
forwards mouse, keyboard, and URL navigation commands over the exact same
DevTools pipe — gated behind an explicit ``takeover_active`` switch so
passive watching can never accidentally mutate the agent's browser.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import socket
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .ws_client import WebSocketClient, WebSocketError

ALLOWED_MOUSE_EVENTS = frozenset({"mousePressed", "mouseReleased", "mouseMoved", "mouseWheel"})
ALLOWED_MOUSE_BUTTONS = frozenset({"none", "left", "middle", "right", "back", "forward"})
ALLOWED_KEY_EVENTS = frozenset({"keyDown", "keyUp", "rawKeyDown", "char"})
ALLOWED_NAV_SCHEMES = frozenset({"http", "https"})

# Local / private RFC1918 + loopback + link-local networks allowed for CDP
_ALLOWED_CDP_HOSTS = frozenset({"localhost"})


class CDPProtocolError(RuntimeError):
    """Raised when Chromium returns a CDP error or protocol violation."""


class TakeoverNotActiveError(PermissionError):
    """Raised when an input/navigation command is sent while in Watch mode."""


def validate_cdp_url(url: str) -> str:
    """Validate that a CDP HTTP/WS endpoint points to localhost or private LAN."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "ws"}:
        raise ValueError(f"Unsupported CDP URL scheme {parsed.scheme!r} (expected http or ws)")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("CDP URL missing hostname")
    if host not in _ALLOWED_CDP_HOSTS:
        try:
            addr = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(f"CDP host {host!r} must be localhost or a private/loopback IP") from exc
        if not (addr.is_loopback or addr.is_private):
            raise ValueError(f"Refusing non-private CDP host {host!r}")
    return url


def validate_navigation_url(url: str) -> str:
    """Allow only http:// and https:// URLs for human takeover navigation."""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_NAV_SCHEMES or not parsed.netloc:
        raise ValueError(
            f"Navigation URL must use http:// or https:// with a host, got {url!r}"
        )
    return cleaned


@dataclass(frozen=True)
class CDPTarget:
    """A discoverable Chromium page target from ``/json/list``."""

    target_id: str
    title: str
    url: str
    ws_url: str
    target_type: str = "page"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.target_id,
            "title": self.title,
            "url": self.url,
            "type": self.target_type,
            "ws_url": self.ws_url,
        }


@dataclass(frozen=True)
class ScreencastFrame:
    """A decoded screencast frame captured from ``Page.screencastFrame``."""

    seq: int
    session_id: int
    image_bytes: bytes
    image_format: str
    width: int
    height: int
    timestamp: float
    received_at: float

    @property
    def data_b64(self) -> str:
        return base64.b64encode(self.image_bytes).decode("ascii")

    def to_meta(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "format": self.image_format,
            "width": self.width,
            "height": self.height,
            "timestamp": self.timestamp,
            "received_at": self.received_at,
            "byte_len": len(self.image_bytes),
        }


def discover_cdp_targets(
    cdp_http_url: str,
    *,
    timeout: float = 3.0,
) -> List[CDPTarget]:
    """Query Chromium's ``/json/list`` endpoint and return page targets."""
    base = validate_cdp_url(cdp_http_url).rstrip("/")
    req = urllib.request.Request(f"{base}/json/list", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    if not isinstance(raw, list):
        raise CDPProtocolError("Expected JSON list from /json/list")
    targets: List[CDPTarget] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") != "page":
            continue
        ws_url = entry.get("webSocketDebuggerUrl")
        if not isinstance(ws_url, str) or not ws_url.startswith("ws://"):
            continue
        targets.append(
            CDPTarget(
                target_id=str(entry.get("id", "")),
                title=str(entry.get("title", "")),
                url=str(entry.get("url", "")),
                ws_url=ws_url,
                target_type="page",
            )
        )
    return targets


class CDPScreencastSession:
    """Manages a live CDP WebSocket connection, screencast loop, and takeover."""

    def __init__(
        self,
        ws_url: str,
        *,
        image_format: str = "jpeg",
        quality: int = 75,
        max_width: int = 1280,
        max_height: int = 800,
        every_nth_frame: int = 1,
        connect_timeout: float = 5.0,
        on_frame: Optional[Callable[[ScreencastFrame], None]] = None,
    ) -> None:
        if image_format not in {"jpeg", "png"}:
            raise ValueError(f"image_format must be 'jpeg' or 'png', got {image_format!r}")
        if not (1 <= quality <= 100):
            raise ValueError("quality must be in [1, 100]")
        if max_width < 64 or max_height < 64:
            raise ValueError("max_width and max_height must be >= 64")
        if every_nth_frame < 1:
            raise ValueError("every_nth_frame must be >= 1")

        self.ws_url = validate_cdp_url(ws_url)
        self.image_format = image_format
        self.quality = int(quality)
        self.max_width = int(max_width)
        self.max_height = int(max_height)
        self.every_nth_frame = int(every_nth_frame)
        self.connect_timeout = float(connect_timeout)
        self._on_frame = on_frame

        self._ws: Optional[WebSocketClient] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._frame_cond = threading.Condition(self._state_lock)

        self._next_id = 1
        self._pending: Dict[int, Tuple[threading.Event, Dict[str, Any]]] = {}

        self._connected = False
        self._streaming = False
        self._takeover_active = False
        self._latest_frame: Optional[ScreencastFrame] = None
        self._frames_received = 0
        self._frames_acked = 0
        self._last_error: Optional[str] = None

    def start(self) -> None:
        """Connect to the CDP WebSocket and start ``Page.startScreencast``."""
        ws = WebSocketClient(self.ws_url, timeout=self.connect_timeout)
        ws.connect()
        self._ws = ws
        self._stop_event.clear()
        with self._state_lock:
            self._connected = True
            self._last_error = None
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="cdp-screencast-reader",
            daemon=True,
        )
        self._reader_thread.start()

        self.send_command("Page.enable")
        self.send_command(
            "Page.startScreencast",
            {
                "format": self.image_format,
                "quality": self.quality,
                "maxWidth": self.max_width,
                "maxHeight": self.max_height,
                "everyNthFrame": self.every_nth_frame,
            },
        )
        with self._state_lock:
            self._streaming = True

    def stop(self) -> None:
        """Stop screencast and close the WebSocket cleanly."""
        if self._streaming and self._ws is not None:
            try:
                self.send_command("Page.stopScreencast", timeout=1.0)
            except Exception:
                pass
        self._stop_event.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            ws.close()
        thread = self._reader_thread
        self._reader_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._state_lock:
            self._connected = False
            self._streaming = False
            self._takeover_active = False
            self._frame_cond.notify_all()

    def send_command(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """Send a CDP JSON-RPC command and wait for its matching response."""
        ws = self._ws
        if ws is None:
            raise CDPProtocolError("CDP session is not connected")
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._state_lock:
            cmd_id = self._next_id
            self._next_id += 1
            self._pending[cmd_id] = (ev, box)
        payload = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        try:
            ws.send_text(json.dumps(payload))
        except Exception:
            with self._state_lock:
                self._pending.pop(cmd_id, None)
            raise
        if not ev.wait(timeout=timeout):
            with self._state_lock:
                self._pending.pop(cmd_id, None)
            raise TimeoutError(f"CDP command {method!r} (id={cmd_id}) timed out after {timeout}s")
        if "error" in box:
            raise CDPProtocolError(f"CDP {method!r} failed: {box['error']}")
        return dict(box.get("result") or {})

    def _send_fire_and_forget(self, method: str, params: Dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            return
        with self._state_lock:
            cmd_id = self._next_id
            self._next_id += 1
        try:
            ws.send_text(json.dumps({"id": cmd_id, "method": method, "params": params}))
        except (OSError, WebSocketError):
            pass

    def _reader_loop(self) -> None:
        while not self._stop_event.is_set():
            ws = self._ws
            if ws is None:
                break
            try:
                raw = ws.recv_text(timeout=0.5)
            except (socket.timeout, TimeoutError):
                continue
            except (OSError, WebSocketError) as exc:
                with self._state_lock:
                    self._last_error = str(exc)
                    self._connected = False
                    self._streaming = False
                    for _, (ev, box) in list(self._pending.items()):
                        box["error"] = {"message": f"WebSocket disconnected: {exc}"}
                        ev.set()
                    self._pending.clear()
                    self._frame_cond.notify_all()
                break
            if raw is None:
                with self._state_lock:
                    self._connected = False
                    self._streaming = False
                    self._frame_cond.notify_all()
                break
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if "id" in msg:
                cmd_id = int(msg["id"])
                with self._state_lock:
                    pending = self._pending.pop(cmd_id, None)
                if pending is not None:
                    ev, box = pending
                    if "error" in msg:
                        box["error"] = msg["error"]
                    else:
                        box["result"] = msg.get("result", {})
                    ev.set()
                continue
            if msg.get("method") == "Page.screencastFrame":
                self._handle_screencast_frame(msg.get("params") or {})

    def _handle_screencast_frame(self, params: Dict[str, Any]) -> None:
        data_b64 = params.get("data")
        session_id = params.get("sessionId")
        if not isinstance(data_b64, str) or session_id is None:
            return
        try:
            image_bytes = base64.b64decode(data_b64)
        except Exception:
            return
        meta = params.get("metadata") or {}
        width = int(meta.get("deviceWidth") or self.max_width)
        height = int(meta.get("deviceHeight") or self.max_height)
        ts = float(meta.get("timestamp") or time.time())

        # Acknowledge immediately so Chromium keeps pushing frames
        self._send_fire_and_forget("Page.screencastFrameAck", {"sessionId": int(session_id)})

        with self._state_lock:
            self._frames_received += 1
            self._frames_acked += 1
            frame = ScreencastFrame(
                seq=self._frames_received,
                session_id=int(session_id),
                image_bytes=image_bytes,
                image_format=self.image_format,
                width=width,
                height=height,
                timestamp=ts,
                received_at=time.time(),
            )
            self._latest_frame = frame
            self._frame_cond.notify_all()

        if self._on_frame is not None:
            try:
                self._on_frame(frame)
            except Exception:
                pass

    # --- Watch vs. Takeover control ---

    @property
    def takeover_active(self) -> bool:
        with self._state_lock:
            return self._takeover_active

    def set_takeover(self, active: bool) -> bool:
        """Toggle human takeover mode (False = passive Watch, True = Takeover)."""
        with self._state_lock:
            self._takeover_active = bool(active)
            return self._takeover_active

    def _require_takeover(self) -> None:
        with self._state_lock:
            if not self._takeover_active:
                raise TakeoverNotActiveError(
                    "Browser view is in Watch mode; enable Takeover before sending input"
                )

    def send_mouse_event(
        self,
        event_type: str,
        x: float,
        y: float,
        *,
        button: str = "left",
        click_count: int = 1,
        delta_x: float = 0.0,
        delta_y: float = 0.0,
        modifiers: int = 0,
    ) -> Dict[str, Any]:
        """Forward a mouse event over CDP (requires active Takeover mode)."""
        self._require_takeover()
        if event_type not in ALLOWED_MOUSE_EVENTS:
            raise ValueError(f"Unsupported mouse event type {event_type!r}")
        if button not in ALLOWED_MOUSE_BUTTONS:
            raise ValueError(f"Unsupported mouse button {button!r}")
        params: Dict[str, Any] = {
            "type": event_type,
            "x": float(x),
            "y": float(y),
            "button": button,
            "clickCount": int(click_count),
            "modifiers": int(modifiers),
        }
        if event_type == "mouseWheel":
            params["deltaX"] = float(delta_x)
            params["deltaY"] = float(delta_y)
        return self.send_command("Input.dispatchMouseEvent", params)

    def send_key_event(
        self,
        event_type: str,
        *,
        key: str = "",
        text: str = "",
        code: str = "",
        modifiers: int = 0,
    ) -> Dict[str, Any]:
        """Forward a keyboard event over CDP (requires active Takeover mode)."""
        self._require_takeover()
        if event_type not in ALLOWED_KEY_EVENTS:
            raise ValueError(f"Unsupported key event type {event_type!r}")
        params: Dict[str, Any] = {
            "type": event_type,
            "modifiers": int(modifiers),
        }
        if key:
            params["key"] = str(key)
        if text:
            params["text"] = str(text)
        if code:
            params["code"] = str(code)
        return self.send_command("Input.dispatchKeyEvent", params)

    def navigate(self, url: str) -> Dict[str, Any]:
        """Navigate the target page to an http(s) URL (requires active Takeover)."""
        self._require_takeover()
        safe_url = validate_navigation_url(url)
        return self.send_command("Page.navigate", {"url": safe_url})

    # --- Frame inspection ---

    def latest_frame(self) -> Optional[ScreencastFrame]:
        with self._state_lock:
            return self._latest_frame

    def wait_for_frame(
        self,
        *,
        after_seq: int = 0,
        timeout: float = 5.0,
    ) -> Optional[ScreencastFrame]:
        """Block until a frame with ``seq > after_seq`` arrives, or timeout."""
        deadline = time.monotonic() + float(timeout)
        with self._frame_cond:
            while True:
                if self._latest_frame is not None and self._latest_frame.seq > after_seq:
                    return self._latest_frame
                if not self._connected and self._stop_event.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._frame_cond.wait(timeout=remaining)

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            frame = self._latest_frame
            return {
                "connected": self._connected,
                "streaming": self._streaming,
                "takeover_active": self._takeover_active,
                "frames_received": self._frames_received,
                "frames_acked": self._frames_acked,
                "latest_frame": frame.to_meta() if frame is not None else None,
                "last_error": self._last_error,
            }
