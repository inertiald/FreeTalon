# HTTP/WS/TCP Test Teardown Isolation & 10x Speedup (PR #97)

- **PR:** https://github.com/inertiald/FreeTalon/pull/97
- **Branch:** `dev/ledger-http-test-teardown-speed-2027-01-02` (tip `3838bd809f`, off `main` `92ed21fb`)
- **Lane:** `FAST_PATH_ISOLATED` (test-only, zero production files touched, zero overlap with `#91`–`#96`)
- **Date:** 2027-01-02 03:37 PT

## Summary
Eliminates an unclosed-socket `ResourceWarning`, joins all background HTTP/WebSocket/TCP server threads deterministically on teardown, and removes ~16.4 seconds of idle `HTTPServer.serve_forever(poll_interval=0.5)` shutdown wait across 5 test suites with zero coverage loss:

1. `tests/test_fleet_jobs_pool_proxy.py`: calls `cls.srv.server_close()` in `ForwardTests.tearDownClass()` (fixes `ResourceWarning: unclosed <socket.socket ...>`), joins `cls._srv_thread`, sets `poll_interval=0.01`.
2. `tests/test_pool_preflight.py`: returns thread handles from `_start_ephemeral_tcp_listener()` and `_start_mock_pool_http()`, sets `poll_interval=0.01`, joins + asserts `not thread.is_alive()` in all 5 `finally:` blocks.
3. `tests/test_browser_view_cdp.py`: tracks WebSocket client sockets/threads in `_MockChromiumCDPServer`, sets `poll_interval=0.01` on `_httpd.serve_forever` (plus `0.05s`/`0.1s` accept/recv timeouts), and closes + joins all threads in `close()`.
4. `tests/test_cluster_transport_http.py`: sets `poll_interval=0.01` in `__init__` and `revive()`, joins `self.threads[name]` in `kill()` and `close()`.
5. `tests/test_installpath_server.py`: sets `poll_interval=0.01` on `self.server.serve_forever`, joins + asserts `not self.thread.is_alive()` in `tearDown()`.

## Scoped Verification (Local Standing Bar — ASK-4 Fast-Path Candidate)
- **Baseline (`main` `92ed21fb`):** `39` tests in `18.267s` (`18.414s` wall) + `ResourceWarning: unclosed <socket.socket ...>` under `-W error`.
- **After (`3838bd809f`):** `39/39 PASS x 5 consecutive runs` in `1.831s`–`1.855s` (**~10x faster**, `16.4s` saved per run), `0` warnings, `0` errors, `0` leaked live threads (`threading.enumerate()` + `gc.collect()`).
- `python3 -W error -m py_compile` on all 5 files: **PASS**.
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files ...`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- Secrets scan: **CLEAN (`0` hits)**.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
