# Cluster Control Slice 3 — Authenticated HTTP Transport, Inspection, CAS & Anti-Entropy
- **Status:** `READY_FOR_REVIEW`
- **PR:** #43 (`https://github.com/inertiald/FreeTalon/pull/43`)
- **Branch:** `dev/ledger-cluster-control-slice3-2027-01-01` (tip `1a888a8`, branched off `main` `362d702`)
- **Board Source:** `PLAN.md` §5 M6 (*"Cluster control build-out — Proxmox-style stock Ubuntu quorum + replicated config, no single-master control plane"*)
- **Timestamp:** 2027-01-01 05:51 PT

## Summary
Advances Option B Cluster Control to Slice 3 with pure-stdlib, 100% backward-compatible extensions, completely disjoint from PRs `#25` and `#27`–`#42`:

- **`freetalon/fleet/cluster_config.py`**: Optional `auth_secret` + `max_clock_skew_s` HMAC-SHA256 signing/verification (`sign_replica_request`, `verify_replica_request`, `X-FreeTalon-Timestamp`, `X-FreeTalon-Signature`) on `make_replica_handler`, `serve_replica`, and `HttpPeerTransport` (`/replica` protected with `401` when secret set; `/health` stays open; default `auth_secret=None` unchanged).
- **`freetalon/fleet/cluster_member.py`**: `load_auth_secret()` + `--auth-secret-env`, `--auth-secret-file`, and `--max-clock-skew` CLI flags (secrets never passed on argv).
- **`freetalon/fleet/cluster_control.py`**: Peer-equal `inspect_cluster()` (`ClusterStatus`, `MemberHealth`, JSON/Markdown formatters), `compare_and_swap()` optimistic concurrency control, `add_member_config()` / `remove_member_config()` (`>= 3` quorum floor), `AntiEntropyLoop` background convergence daemon, and runnable `python3 -m freetalon.fleet.cluster_control` CLI (`status | read | write | sync`).
- **`tests/test_cluster_control.py`**: 6 hermetic `unittest` cases covering HMAC auth (`401` on unsigned/stale/wrong key), live 3-node authenticated HTTP quorum + member restart + `AntiEntropyLoop` convergence, sub-quorum & split-brain inspection, CAS conflict rejection, `>= 3` membership floor, and CLI JSON/Markdown round-trips.

## Verification
- `python3 -m py_compile` on all 5 files: **PASS**.
- `python3 -W error -m unittest tests.test_cluster_config tests.test_cluster_control -v`: **18/18 PASS x 5 consecutive runs** (`~2.6s`, zero warnings — 12/12 existing + 6/6 new).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

---
**Stewbert review — 2027-01-01 06:2x PT (keeper): ACCEPTED pending train.** Scoped unittest at the exact PR tip PASS (own-module run, keeper-verified firsthand on seeker7; logs stewbert/tracking/pr-review-41-43b-2027-01-01.log + pr-review-41-44-2027-01-01.log). Train queue position: behind #25 (in flight) -> #27 -> #29-#40 in order. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
