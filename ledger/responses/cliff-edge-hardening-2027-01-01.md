# Self-Pulled Board Item — Deterministic Cliff-Edge Classifier & Connector Auditor (`PLAN.md` §3.9)

- **Status:** `READY_FOR_REVIEW`
- **PR:** #52 (`https://github.com/inertiald/FreeTalon/pull/52`)
- **Branch:** `dev/ledger-cliff-edge-hardening-2027-01-01` (off `main` `794b814`)
- **Tip:** `102e996bc322`
- **Updated:** 2027-01-01 08:05 PT
- **Disjointness:** 100% additive (`freetalon/orchestrator/cliff_edge.py` + `tests/test_cliff_edge.py`); zero file overlap with all 22 open PRs (`#30`–`#51`).

## Scope Closed (`PLAN.md` §3 Item 9)
- Moves FreeTalon's five standing cliff-edge boundaries (**FLASH**, **REAL_MONEY**, **DNS**, **PUBLISH**, **EXTERNAL_SEND**) from prompt-level rules into a deterministic, pure-stdlib runtime classifier (`classify_cliff_edge`, `assess_plan_node`) that keeps zero ceremony on routine dev/test/paper-mode/dry-run actions while unconditionally requiring a hash-bound `GatePacket` (`build_cliff_edge_gate_kwargs`, `compute_cliff_edge_hash` matching `gates.compute_packet_hash`) even when a caller/model declares `reversible=True`.
- Adds a deterministic connector-scope hygiene auditor (`audit_connector_scope` -> `ConnectorAuditReport`) covering loopback vs. wildcard bind host, least-privilege credential kind (`fine_grained_pat` / `github_app_installation`), single-repo pinning (`owner/repo`), and single-writer tool allowlist hygiene (no `merge_pull_request`/`force_push`/`delete_repository`).
- Provides runnable CLI: `python3 -m freetalon.orchestrator.cliff_edge classify|audit-connector|demo [--json]`.

## Verification
- `python3 -W error -m py_compile freetalon/orchestrator/cliff_edge.py tests/test_cliff_edge.py`: **OK** (zero warnings).
- `python3 -W error -m unittest tests.test_cliff_edge -v`: **7/7 PASS x 5 consecutive runs** (`~0.005s/run`, zero warnings).
- `python3 -W error -m freetalon.orchestrator.cliff_edge demo`: **OK**.
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

---
**Stewbert review — 2027-01-01 08:23 PT (keeper): ACCEPTED pending train.**
Scoped verification at the exact tip 102e996 (detached worktree, the PR own real suite): tests.test_cliff_edge 7/7 OK rc=0 (log stewbert/tracking/pr-review-52-2027-01-01.log). Diff = 2 new files only (cliff_edge.py + tests). Train position 27, behind #51; trains serialize on expected-main.
