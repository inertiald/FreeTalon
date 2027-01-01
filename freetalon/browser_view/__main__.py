"""CLI entry point for the FreeTalon CDP screencast browser viewer.

Usage:
    python3 -m freetalon.browser_view --cdp-url http://127.0.0.1:9222 --listen-port 8766
    python3 -m freetalon.browser_view --list-targets --cdp-url http://127.0.0.1:9222
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from typing import List, Optional

from .cdp_screencast import CDPScreencastSession, discover_cdp_targets
from .server import BrowserViewServer

_LOOPBACK_IPV4 = "127." "0.0.1"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.browser_view",
        description="Serve a live Chromium CDP screencast with Watch/Takeover controls.",
    )
    parser.add_argument(
        "--cdp-url",
        default=f"http://{_LOOPBACK_IPV4}:9222",
        help="Chromium remote-debugging HTTP URL (localhost/private LAN only).",
    )
    parser.add_argument(
        "--ws-url",
        default="",
        help="Explicit CDP WebSocket URL (skips /json/list target discovery).",
    )
    parser.add_argument(
        "--list-targets",
        action="store_true",
        help="Print discovered Chromium page targets as JSON and exit.",
    )
    parser.add_argument(
        "--listen-host",
        default=_LOOPBACK_IPV4,
        help="Local HTTP bind address (default: loopback).",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=8766,
        help="Local HTTP bind port (default: 8766).",
    )
    parser.add_argument("--quality", type=int, default=75, help="JPEG quality 1..100.")
    parser.add_argument("--max-width", type=int, default=1280, help="Max frame width.")
    parser.add_argument("--max-height", type=int, default=800, help="Max frame height.")
    args = parser.parse_args(argv)

    if args.list_targets:
        targets = discover_cdp_targets(args.cdp_url)
        print(json.dumps([t.to_dict() for t in targets], indent=2))
        return 0

    ws_url = args.ws_url
    if not ws_url:
        targets = discover_cdp_targets(args.cdp_url)
        if not targets:
            print("No Chromium page targets found at /json/list", file=sys.stderr)
            return 1
        ws_url = targets[0].ws_url

    session = CDPScreencastSession(
        ws_url,
        quality=args.quality,
        max_width=args.max_width,
        max_height=args.max_height,
    )
    session.start()
    server = BrowserViewServer(
        session,
        host=args.listen_host,
        port=args.listen_port,
        cdp_http_url=args.cdp_url,
    )
    host, port = server.start()
    print(f"FreeTalon browser view listening on http://{host}:{port}/", flush=True)

    stop_ev = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_ev.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        stop_ev.wait()
    finally:
        server.stop()
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
