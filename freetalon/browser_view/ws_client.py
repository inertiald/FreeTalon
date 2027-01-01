"""Minimal, pure-stdlib RFC 6455 WebSocket client for local CDP connections.

Supports ws:// connections (TCP), client-to-server masking, 7/16/64-bit
payload lengths, fragmented messages, ping->pong auto-reply, and clean close.
No third-party dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct
import threading
from typing import Optional, Tuple
from urllib.parse import urlparse

_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


class WebSocketError(RuntimeError):
    """Raised on RFC 6455 handshake or framing errors."""


def compute_accept_key(sec_key: str) -> str:
    """Compute the RFC 6455 Sec-WebSocket-Accept value for a client key."""
    digest = hashlib.sha1((sec_key + _WS_MAGIC_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _mask_bytes(payload: bytes, mask_key: bytes) -> bytes:
    return bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))


def encode_frame(opcode: int, payload: bytes, *, masked: bool = True) -> bytes:
    """Encode a single FIN=1 RFC 6455 frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if masked:
        mask_key = os.urandom(4)
        header.extend(mask_key)
        return bytes(header) + _mask_bytes(payload, mask_key)
    return bytes(header) + payload


class WebSocketClient:
    """Thread-safe RFC 6455 WebSocket client over a plain TCP socket."""

    def __init__(self, url: str, *, timeout: float = 10.0) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"Only ws:// URLs are supported, got scheme {parsed.scheme!r}")
        if not parsed.hostname:
            raise WebSocketError("WebSocket URL missing hostname")
        self.url = url
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.path = parsed.path or "/"
        if parsed.query:
            self.path = f"{self.path}?{parsed.query}"
        self.timeout = float(timeout)
        self._sock: Optional[socket.socket] = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False

    def connect(self) -> None:
        """Open the TCP socket and complete the HTTP/1.1 Upgrade handshake."""
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{self.host}:{self.port}"
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        try:
            sock.sendall(request)
            header_bytes, leftover = self._read_http_headers(sock)
            lines = header_bytes.decode("iso-8859-1").split("\r\n")
            if not lines or " 101 " not in lines[0]:
                raise WebSocketError(f"WebSocket upgrade rejected: {lines[0] if lines else 'empty'}")
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            expected_accept = compute_accept_key(sec_key)
            if headers.get("sec-websocket-accept") != expected_accept:
                raise WebSocketError("Invalid Sec-WebSocket-Accept header in upgrade response")
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self._sock = sock
        self._buf = bytearray(leftover)
        self._closed = False

    @staticmethod
    def _read_http_headers(sock: socket.socket) -> Tuple[bytes, bytes]:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WebSocketError("Connection closed during WebSocket handshake")
            buf.extend(chunk)
            if len(buf) > 65536:
                raise WebSocketError("HTTP upgrade headers exceeded 64 KiB")
        idx = buf.index(b"\r\n\r\n")
        return bytes(buf[:idx]), bytes(buf[idx + 4 :])

    def _recv_exact(self, n: int) -> bytes:
        if self._sock is None:
            raise WebSocketError("WebSocket is not connected")
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("WebSocket connection closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_frame(self) -> Tuple[bool, int, bytes]:
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._recv_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._recv_exact(8))
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked:
            payload = _mask_bytes(payload, mask_key)
        return fin, opcode, payload

    def send_text(self, text: str) -> None:
        """Send a UTF-8 text frame (client-masked per RFC 6455)."""
        if self._sock is None or self._closed:
            raise WebSocketError("WebSocket is closed")
        frame = encode_frame(OPCODE_TEXT, text.encode("utf-8"), masked=True)
        with self._send_lock:
            self._sock.sendall(frame)

    def recv_text(self, *, timeout: Optional[float] = None) -> Optional[str]:
        """Receive the next complete text message, or None on clean CLOSE.

        Automatically responds to PING frames with PONG. Raises
        ``socket.timeout`` / ``TimeoutError`` when the read times out.
        """
        if self._sock is None or self._closed:
            return None
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments = bytearray()
        in_fragment = False
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == OPCODE_PING:
                with self._send_lock:
                    if self._sock is not None and not self._closed:
                        self._sock.sendall(encode_frame(OPCODE_PONG, payload, masked=True))
                continue
            if opcode == OPCODE_PONG:
                continue
            if opcode == OPCODE_CLOSE:
                self.close()
                return None
            if opcode == OPCODE_TEXT:
                fragments.extend(payload)
                if fin:
                    return fragments.decode("utf-8")
                in_fragment = True
            elif opcode == OPCODE_CONT and in_fragment:
                fragments.extend(payload)
                if fin:
                    return fragments.decode("utf-8")
            elif opcode == OPCODE_BINARY:
                # Ignore binary frames in JSON-RPC CDP mode
                continue
            else:
                raise WebSocketError(f"Unexpected WebSocket opcode 0x{opcode:x}")

    def close(self) -> None:
        """Send a best-effort CLOSE frame and close the underlying socket."""
        if self._closed:
            return
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                with self._send_lock:
                    sock.sendall(encode_frame(OPCODE_CLOSE, b"", masked=True))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
