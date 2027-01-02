# CHIRP-AGE-DRAIN-RACE — Fix Batch 8 Clean-Room `test_chirp_observability` Age Assertion Flake
- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate — Test-Only)
- **PR:** https://github.com/inertiald/FreeTalon/pull/95
- **Branch:** `dev/ledger-chirp-age-drain-race-2027-01-02`
- **Tip SHA:** `764efa69f33652c16d6a4a52feee514056dea837`
- **Base:** `main` (`03b3735971060a5b745fb8a236801b8bb7623303`)
- **Date:** 2027-01-02 03:04 PT

## Problem (Stewbert Response #83 — Batch 8 Clean-Room Failure)
`tests/test_chirp_observability.py::SocketAndCliTests.test_socket_serves_live_peer_table_0600_and_cleans_up` failed in Batch 8 clean-room at `self.assertGreater(age2, age1 + 0.15)` after `svc_b.stop()`, `t_b.join(timeout=3.0)`, and `time.sleep(0.35)`.

## Root Cause (Reproduced Locally on Unmodified `main` `03b37359`)
- Reproduced locally under 4x parallel CPU load (`19/20 PASS, 1 FAIL`):
  `AssertionError: 0.349 not greater than 0.40800000000000003` (`age1 = 0.258s`, `age2 = 0.349s` after `0.35s` sleep).
- Even after `t_b.join()` returns, one or more final UDP datagrams from `svc_b` can still sit queued in `svc_a`'s kernel receive buffer (or be mid-iteration in `GossipService.run()` before `_record_datagram()`).
- Sampling `age1` immediately lets `svc_a` drain that final queued datagram right at the start of `time.sleep(0.35)`, resetting peer B's `last_seen_age_s` to `~0.000s` so `age2` reads `~0.349s <= age1 + 0.15`.

## Fix (Test-Only — Zero Production Files Touched)
- **`tests/test_chirp_observability.py`:**
  1. Adds `_wait_recv_quiescent(svc, quiet_s=0.30, timeout=3.0)` waiting until `svc_a`'s receive counters (`recv_ok`, `chirp_recv_ok`, `recv_drop`, `chirp_recv_drop`) remain unchanged for `0.30s` (> `GossipService`'s `0.25s` socket timeout) after `t_b.join(timeout=3.0)` + `self.assertFalse(t_b.is_alive())`, guaranteeing all in-flight UDP datagrams from stopped peer B are drained before sampling `age1`.
  2. Tightens the initial `_wait_for` predicate to require `chirp_recv_ok > 0` alongside `peer_count >= 1` so a v1 packet arriving before the first chirp cannot race `assertGreater(snap["service"]["counters"]["chirp_recv_ok"], 0)`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_chirp_observability.py`: **PASS**
- Before fix (`main` `03b37359`, 4x parallel): **`19/20 PASS, 1 FAIL`** (`0.349 not greater than 0.408`)
- After fix (4x parallel stress): **`40/40 PASS`** (`23.00s`, `0` failures, `0` warnings)
- Scoped `unittest` (9 non-TTY tests under `-W error`): **`9/9 PASS x 5 consecutive runs`** (`2.308s`–`2.335s`, `0` warnings, `0` errors)
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_chirp_observability.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets scan: **CLEAN (`0` hits)**
- Disjointness: zero overlap with open PRs `#87`, `#88`, `#89`, `#91`, `#92`, `#93`, `#94`.
