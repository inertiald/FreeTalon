# OSINT Discovery Engine — Design Slice

**Status:** Design + Phase 1 implementation (`freetalon/osint/`)
**Board Item:** `BOARD.md` §6 INTAKE (`2026-12-29: OSINT discovery engine`)
**Layer Rule:** Generic, pure-stdlib, tenant-agnostic discovery mechanism under `freetalon/osint/`. Domain rules, feed lists, and entity patterns are supplied as data by tenant projects (e.g. the finance tenant's 10 collected OSINT feeds).

---

## 1. Problem Statement

The finance tenant already collects 10 OSINT feeds, but no discovery engine turns raw collected feed rows into structured, corroborated candidate events for the assessment pipeline. Two standing invariants govern this boundary:

1. **Strict self-collected provenance (`self-collected only; never blended`):**
   Every row entering discovery must carry explicit self-collected provenance (`feed_id`, `source_name`, `collected_at`, `collection_mode`, `content_sha256`). Any row marked `gap-fill`, `backfill`, `third-party`, `blended`, `synthetic`, or missing provenance is **quarantined** into `rejected_rows` and never blended into candidate events (preventing the `INTAKE #28` corpus-contamination failure class).
2. **Pre-registered deterministic rules before LLM assessment:**
   Event alpha decays quickly and spurious correlations dominate raw feeds. Candidate discovery must be deterministic, reproducible, and driven by explicit pre-registered `SignalRule` definitions (keywords, required conjunctions, exclusions, entity extraction patterns, time-window clustering, and minimum distinct-feed corroboration) before any LLM assessor runs.

---

## 2. Architecture (`freetalon/osint/`)

```
Collected JSONL feeds (N feeds)
        │
        ▼
[1. Provenance Gate & Normalization]   (freetalon/osint/provenance.py)
   - Validates self-collected mode & rejects forbidden/blended tokens
   - Quarantines invalid/blended rows into RejectedFeedRow (zero poisoning)
   - Computes deterministic content_sha256 and item_id
        │
        ▼
[2. Deterministic Deduplication]       (freetalon/osint/engine.py)
   - Deduplicates by content_sha256 and (feed_id, canonical_url)
   - Order-independent canonical sorting by (published_at, item_id)
        │
        ▼
[3. Pre-Registered Rule Matching]      (SignalRule)
   - Word-boundary keyword matching + required_all + exclude_keywords
   - Deterministic regex entity extraction (e.g. filing IDs, symbols, orgs)
        │
        ▼
[4. Time-Window Corroboration Cluster] (OSINTDiscoveryEngine)
   - Clusters matches by (rule_id, entity_key) within max_cluster_window_s
   - Enforces min_distinct_feeds corroboration floor
   - Scores bounded corroboration_score in (0.0, 1.0]
        │
        ▼
[5. Assessment Pipeline Handoff]       (CandidateEvent + DiscoveryReport)
   - Full per-row ProvenanceRecord list preserved on every CandidateEvent
   - Verbatim title/body excerpts keyed by item_id (ready for cited-clause
     PnL-blind assessment without any hidden state or outcome leakage)
```

---

## 3. Data Contracts

### `ProvenanceRecord`
- `feed_id: str` — unique identifier of the self-collected feed (e.g. `sec_edgar_8k`, `fda_recalls`).
- `source_name: str` — human-readable feed source label.
- `collected_at: str` — ISO-8601 UTC timestamp stamped by the collector at fetch time.
- `collection_mode: str` — must be in `{"self-collected", "self_collected"}`.
- `raw_url: str` — canonical item URL when available.
- `content_sha256: str` — SHA-256 digest of normalized item content.
- `collector_version: str` — optional collector version/tag.

### `SignalRule`
- `rule_id: str` — pre-registered rule identifier.
- `event_type: str` — semantic event category (e.g. `regulatory_action`, `supply_disruption`, `activist_filing`).
- `keywords: tuple[str, ...]` — any-of trigger terms (word-boundary matched, case-insensitive).
- `required_all: tuple[str, ...]` — optional terms that must all appear.
- `exclude_keywords: tuple[str, ...]` — negative filters suppressing known noise.
- `entity_patterns: tuple[str, ...]` — optional regexes extracting entity keys for clustering.
- `min_distinct_feeds: int` — minimum independent feeds required to emit a `CandidateEvent` (default `1`).
- `max_cluster_window_s: int` — maximum seconds between consecutive items in the same event cluster (default `14400` = 4h).
- `base_confidence: float` — rule prior in `(0.0, 1.0]` (default `0.5`).
- `horizon_hint: str` — optional decay/horizon tag (e.g. `intraday`, `1d`, `5d`).

### `CandidateEvent`
- Deterministic `event_id` (SHA-256 of `rule_id`, sorted `entities`, and sorted `item_id`s).
- Full `provenance_rows: tuple[ProvenanceRecord, ...]` (1:1 with contributing items; never summarized away).
- `excerpts: tuple[dict[str, str], ...]` (`span_id`, `feed_id`, `published_at`, `text`) so downstream cited-clause assessors can quote verbatim spans directly.

---

## 4. CLI Entry Points

```bash
# Discover candidate events from collected JSONL feeds
python3 -m freetalon.osint discover \
  --feeds /path/to/feed_a.jsonl --feeds /path/to/feed_b.jsonl \
  --rules /path/to/rules.json \
  --format markdown

# Audit feed files for provenance hygiene (exit 1 if any blended/invalid row)
python3 -m freetalon.osint validate-feeds --feeds /path/to/feed_a.jsonl
```

---

## 5. Non-Goals (Phase 1)
- No live HTTP fetching (collection already exists in the tenant collectors; this engine consumes collected JSONL rows cleanly offline and deterministically).
- No broker or live-trade execution code.
- No third-party dependencies (pure Python stdlib).
