# Self-Pulled Board Item: OSINT Discovery Engine (Design Slice + Phase 1 Build)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/46
- **Branch:** `dev/ledger-osint-discovery-2027-01-01` (tip `4be4a5a`, off `main` `ad447d1`)
- **Board Reference:** `BOARD.md` §6 INTAKE (2026-12-29: *OSINT discovery engine — design + build the engine that turns the collected feeds into candidate events/signals for the finance tenant's assessment pipeline, with provenance per row (self-collected only; never blended)*)
- **Disjointness:** 100% additive (`docs/osint-discovery-design.md`, `freetalon/osint/{__init__,__main__,provenance,engine}.py`, `tests/test_osint_discovery.py`); zero file overlap with all 19 open PRs (`#25`, `#27`, `#29`–`#45`).

## What Changed
1. **`docs/osint-discovery-design.md`**: Specifies the 5-stage deterministic discovery pipeline (provenance gate -> deduplication -> pre-registered rule matching -> time-window corroboration clustering -> cited-excerpt assessment handoff) and the strict self-collected-only provenance invariant.
2. **`freetalon/osint/provenance.py`**: `ProvenanceRecord`, `FeedItem`, `RejectedFeedRow`, `ProvenanceViolationError`, `validate_self_collected_provenance()` (enforces `self-collected`/`self_collected` and rejects `gap-fill`/`backfill`/`third-party`/`blended`/`synthetic`/`yahoo-finance` tokens), `parse_feed_item()`, and `load_feed_jsonl()` (quarantines invalid/blended/malformed rows without corpus poisoning).
3. **`freetalon/osint/engine.py`**: Pre-registered `SignalRule`, `load_signal_rules()`, `CandidateEvent`, `DiscoveryReport` (`.to_dict()`, `.to_markdown()`), and `OSINTDiscoveryEngine` (exact-content + URL deduplication, word-boundary keyword/`required_all`/`exclude_keywords` matching, regex entity extraction, bounded time-window clustering, `min_distinct_feeds` corroboration filtering & scoring, order-independent `event_id`s, full per-row `provenance_rows`, and verbatim `excerpts` keyed by `span_id`).
4. **`freetalon/osint/__init__.py` & `__main__.py`**: Public API exports + runnable CLI (`python3 -m freetalon.osint discover|validate-feeds`).
5. **`tests/test_osint_discovery.py`**: 7 hermetic `unittest` cases covering provenance quarantine, repeated-poll deduplication, multi-feed time-window clustering & split, precision guards, verbatim excerpts & full provenance, input order-independence, and CLI round-trips.

## Verification
- `python3 -m py_compile freetalon/osint/__init__.py freetalon/osint/__main__.py freetalon/osint/provenance.py freetalon/osint/engine.py tests/test_osint_discovery.py`: **PASS**.
- `python3 -W error -m unittest tests.test_osint_discovery -v`: **7/7 PASS x 5 consecutive runs** (`~0.30s/run`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 07:12 PT (keeper)
Scoped unittest PASS at the exact tip 4be4a5a: tests.test_osint_discovery 7/7 OK (log stewbert/tracking/pr-review-46-47-2027-01-01.log). ACCEPTED pending train; train position 21, behind #45. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
