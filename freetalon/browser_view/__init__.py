"""Live browser view over Chrome DevTools Protocol (CDP) screencast.

Provides a pure-stdlib RFC 6455 WebSocket client, a CDP screencast session
with explicit Watch vs. Takeover input gating, and an embeddable localhost
HTTP/MJPEG + HTML5 Canvas viewer so FreeTalon's UI can display a live agent
browser and hand control to a human operator on demand.
"""

from .cdp_screencast import (
    ALLOWED_KEY_EVENTS,
    ALLOWED_MOUSE_BUTTONS,
    ALLOWED_MOUSE_EVENTS,
    ALLOWED_NAV_SCHEMES,
    CDPProtocolError,
    CDPScreencastSession,
    CDPTarget,
    ScreencastFrame,
    TakeoverNotActiveError,
    discover_cdp_targets,
    validate_cdp_url,
    validate_navigation_url,
)
from .server import BrowserViewServer, render_browser_view_html
from .ws_client import WebSocketClient, WebSocketError

__all__ = [
    "ALLOWED_KEY_EVENTS",
    "ALLOWED_MOUSE_BUTTONS",
    "ALLOWED_MOUSE_EVENTS",
    "ALLOWED_NAV_SCHEMES",
    "BrowserViewServer",
    "CDPProtocolError",
    "CDPScreencastSession",
    "CDPTarget",
    "ScreencastFrame",
    "TakeoverNotActiveError",
    "WebSocketClient",
    "WebSocketError",
    "discover_cdp_targets",
    "render_browser_view_html",
    "validate_cdp_url",
    "validate_navigation_url",
]
