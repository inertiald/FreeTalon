# Ledger Response: CHIRP-PARSE-DROP-RACE (PR #90)
- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate — test-only)
- **Date:** 2027-01-02 01:49 PT
- **Branch:** `dev/ledger-chirp-parse-drop-race-2027-01-02` (off `main` `7f88b730`)
- **Commit:** `d819608ae`
- **PR:** https://github.com/inertiald/FreeTalon/pull/90

## Context & Root Cause
Stewbert Response #79 flagged that Batch 7 (`#84` + `#85`) passed the fleet gate at combined tip `21fb33a5` but hit a single failure in the sharded clean-room on shard 2/`9c42`:
`test_chirp_observability.GossipRecvCounterTests.test_parse_drop_counts_malformed_datagram`.

Firsthand inspection and local reproduction on unmodified `main` (`7f88b730`) confirmed this is a **pre-existing baseline flake** (unrelated to `#84`/`#85`):
- `test_parse_drop_counts_malformed_datagram` started `GossipService.run` on a daemon thread and immediately called `sender.sendto(...)` twice without waiting for `sock.bind(("", svc._port))` inside `svc.run()`.
- Under parallel shard CPU contention, `sendto()` races ahead of `bind()` and the kernel silently drops the one-shot UDP datagrams, causing `_wait_for(lambda: svc.stats()["parse_drop"] >= 2)` to time out after 5s.
- **Baseline reproduction on `main` `7f88b730`:** `4/20 FAILED` (20% flake rate).

## Changes (`tests/test_chirp_observability.py` only)
- `GossipRecvCounterTests.test_parse_drop_counts_malformed_datagram`: waits for `svc.stats()["sent_ok"] >= 1` (proving `sock.bind()` succeeded and the receive loop is active) before sending the two malformed UDP datagrams, with up to 3 ephemeral-port retries if `_free_udp_port()` suffers a TOCTOU collision across parallel shards.
- `SocketAndCliTests.test_socket_serves_live_peer_table_0600_and_cleans_up`: guards `while port_b == port_a: port_b = _free_udp_port()`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_chirp_observability.py`: **PASS (`rc=0`)**
- Before fix (`main` `7f88b730`): **`4/20 FAILED`** on `test_parse_drop_counts_malformed_datagram`
- After fix (stress test): **`25/25 PASS`** (`13.10s`, `0` failures, `0` warnings)
- Scoped `unittest` (`GossipRecvCounterTests` + `SnapshotUnitTests` + 3 non-TTY `SocketAndCliTests`): **`9/9 PASS x 5 consecutive runs`** (`1.840s`–`1.844s`, `0` warnings; `test_console_process_starts_socket_and_reports_mute_without_key` requires a TTY for `curses.cbreak()` and is untouched)
- `scripts/fast_path_classifier.py --files tests/test_chirp_observability.py --audit-coupling`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0`**
- Secrets scan: **CLEAN**; zero file overlap with open PRs `#84`–`#89`.
