# GOSSIP-EPHEMERAL-PORTS — PR #93 (`dev/ledger-gossip-ephemeral-ports-2027-01-02`)

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate — Test-Only)
- **Date:** 2027-01-02 02:36 PT
- **PR:** https://github.com/inertiald/FreeTalon/pull/93
- **Base:** `main` (`03b3735971060a5b745fb8a236801b8bb7623303`)
- **Head:** `dev/ledger-gossip-ephemeral-ports-2027-01-02` (`105cb1a7530753f9da846ce51c206ae1999c25ef`)

## Summary
Eliminates hardcoded static UDP port collisions and unjoined background `GossipService` thread leaks across the remaining two live-loopback gossip/chirp test modules (completing the `GossipService` test-isolation sweep started by fast-landed PR #90):

- **`tests/test_pairing_gossip.py`:** Replaces hardcoded `port_a, port_b = 48101, 48102` in `LiveExchangeTests.test_two_services_hear_each_other` with `_free_udp_ports(2)` (OS-assigned distinct ephemeral UDP ports) and joins both `GossipService` threads (`t.join(timeout=3.0)`) in `finally:` with a zero-live-threads assertion.
- **`tests/test_pairing_chirp_wiring.py`:** Updates `mesh()` to allocate 3 distinct ephemeral UDP ports via `_free_udp_ports(3)` per call instead of reusing hardcoded `(48311, 48312, 48313)` across consecutive tests, and adds `stop_all(services, threads)` thread joins in `finally:` for both `LiveMeshTests` methods.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_pairing_gossip.py tests/test_pairing_chirp_wiring.py`: **PASS**.
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_pairing_gossip.py tests/test_pairing_chirp_wiring.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- `python3 -W error -m unittest tests.test_pairing_gossip tests.test_pairing_chirp_wiring`: **25/25 PASS × 3 consecutive runs** (`8.606s`–`8.618s` unittest time, `8.930s`–`8.947s` wall, `0` warnings, `0` errors).
- **Parallel concurrency proof** (2 simultaneous subprocesses running `LiveExchangeTests` + `LiveMeshTests` concurrently): **2/2 PASS** (`8.623s`–`8.624s` wall, zero port collisions, zero leaked threads).
- Secrets scan: **CLEAN (`0` hits)**.
- Disjointness: test-only (zero production files touched); zero overlap with open PRs `#87`, `#88`, `#89`, `#91`, and `#92`.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
