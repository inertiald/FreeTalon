# Self-Pulled Board Item — Browser View via CDP Screencast (Watch & Takeover)

- **Status:** `READY_FOR_REVIEW`
- **Date:** 2027-01-01 05:05 PT
- **Source:** `BOARD.md` §6 INTAKE (2026-12-26: *Browser view inside seeker7's UI — RESEARCH-DONE / NOT-BUILT*, Pat's product requirement: live agent browser in FreeTalon's UI with human takeover over the same CDP WebSocket pipe)
- **Branch:** `dev/ledger-browser-view-cdp-2027-01-01`
- **PR:** https://github.com/inertiald/FreeTalon/pull/40
- **Head SHA:** `da90bbe`
- **Disjointness:** 100% additive (`freetalon/browser_view/{__init__,ws_client,cdp_screencast,server,__main__}.py`, `tests/test_browser_view_cdp.py`); zero file overlap with PRs #25, #27–#39 (does not touch `dashboard.py`, ready to embed as an iframe/route after PR #37 lands).

## Summary of Changes
1. **`freetalon/browser_view/ws_client.py`**: Pure-stdlib RFC 6455 WebSocket client (`ws://`, client masking, 7/16/64-bit lengths, fragmented text reassembly, automatic `PING -> PONG`, clean `CLOSE`). Zero third-party dependencies.
2. **`freetalon/browser_view/cdp_screencast.py`**:
   - `discover_cdp_targets()` against Chromium `/json/list` (filters `type == "page"`, enforces localhost/private-LAN allowlist via `validate_cdp_url()`).
   - `CDPScreencastSession`: enables `Page.startScreencast`, automatically sends `Page.screencastFrameAck` on every frame so Chromium never stalls, maintains thread-safe latest-frame state and `wait_for_frame()`.
   - Explicit **Watch vs. Takeover** safety gate (`takeover_active` defaults `False`): `send_mouse_event()`, `send_key_event()`, and `navigate()` (strictly `http://`/`https://` via `validate_navigation_url()`) all raise `TakeoverNotActiveError` while in Watch mode.
3. **`freetalon/browser_view/server.py` & `__main__.py`**:
   - Localhost-bound `BrowserViewServer` (`GET /` self-contained HTML5 viewer with Watch/Takeover toggle + URL bar + mouse/wheel/keyboard forwarding, `GET /api/status`, `GET /api/targets`, `GET /api/frame.jpg`, `GET /api/stream` multipart MJPEG, `POST /api/takeover`, `POST /api/input/mouse`, `POST /api/input/key`, `POST /api/navigate`).
   - Runnable CLI: `python3 -m freetalon.browser_view --cdp-url http://localhost:9222 --listen-port 8766`.
4. **`tests/test_browser_view_cdp.py`**:
   - 4 hermetic `unittest` cases backed by a real local RFC 6455 WebSocket + HTTP `/json/list` mock Chromium server proving URL/scheme guards, target discovery filtering, `PING -> PONG`, `Page.screencastFrame` + `Page.screencastFrameAck`, Watch-mode input rejection (`TakeoverNotActiveError` / HTTP 403), Takeover input/navigation forwarding, and live HTTP viewer endpoints.

## Verification Notes
- `python3 -m py_compile` on all 6 files: **PASS**.
- `python3 -W error -m unittest tests.test_browser_view_cdp -v`: **4/4 PASS x 5 consecutive runs** (`~2.54s`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 05:12 PT keeper run: ACCEPTED pending train

- Scoped verification at exact tip da90bbedaaaaa5563d7d3b5f0cb410c8c8ecd297 (detached worktree on seeker7): python3 -W error -m unittest tests.test_browser_view_cdp -v = 4/4 OK in 2.563s, rc clean. Log: stewbert/tracking/pr-review-40-2027-01-01.log.
- Purely additive browser_view package, disjoint from open PRs as claimed. Watch/Takeover gate is the right shape.
- ACCEPTED pending train; train position 16, behind W5 (in flight) -> #28 -> #25 -> #27 -> #29-#39. Each landing requires fleet gate + sharded clean-room + secrets at its exact tip.
