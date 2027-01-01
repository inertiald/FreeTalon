"""Deterministic multi-feed OSINT event and signal discovery engine."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

from freetalon.osint.provenance import (
    FeedItem,
    ProvenanceRecord,
    ProvenanceViolationError,
    RejectedFeedRow,
    load_feed_jsonl,
    parse_feed_item,
)


@dataclass(frozen=True)
class SignalRule:
    """Pre-registered deterministic rule mapping OSINT feed items to candidate events."""

    rule_id: str
    event_type: str
    keywords: tuple[str, ...]
    required_all: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    entity_patterns: tuple[str, ...] = ()
    min_distinct_feeds: int = 1
    max_cluster_window_s: int = 14400
    base_confidence: float = 0.5
    horizon_hint: str = ""

    def __post_init__(self) -> None:
        if not self.rule_id or not self.rule_id.strip():
            raise ValueError("SignalRule.rule_id must be non-empty")
        if not self.event_type or not self.event_type.strip():
            raise ValueError("SignalRule.event_type must be non-empty")
        if not self.keywords and not self.required_all:
            raise ValueError("SignalRule requires at least one keyword or required_all term")
        if self.min_distinct_feeds < 1:
            raise ValueError("SignalRule.min_distinct_feeds must be >= 1")
        if self.max_cluster_window_s < 0:
            raise ValueError("SignalRule.max_cluster_window_s must be >= 0")
        if not (0.0 < self.base_confidence <= 1.0):
            raise ValueError("SignalRule.base_confidence must be in (0.0, 1.0]")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignalRule":
        return cls(
            rule_id=str(data["rule_id"]).strip(),
            event_type=str(data["event_type"]).strip(),
            keywords=tuple(str(k).strip() for k in data.get("keywords", ()) if str(k).strip()),
            required_all=tuple(
                str(k).strip() for k in data.get("required_all", ()) if str(k).strip()
            ),
            exclude_keywords=tuple(
                str(k).strip() for k in data.get("exclude_keywords", ()) if str(k).strip()
            ),
            entity_patterns=tuple(
                str(p) for p in data.get("entity_patterns", ()) if str(p).strip()
            ),
            min_distinct_feeds=int(data.get("min_distinct_feeds", 1)),
            max_cluster_window_s=int(data.get("max_cluster_window_s", 14400)),
            base_confidence=float(data.get("base_confidence", 0.5)),
            horizon_hint=str(data.get("horizon_hint", "")).strip(),
        )


def load_signal_rules(path: str | Path) -> list[SignalRule]:
    """Load a JSON list (or {'rules': [...]}) of pre-registered SignalRule objects."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, Mapping) and isinstance(raw.get("rules"), list):
        items = raw["rules"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("rules JSON must be a list or an object with a 'rules' list")
    return [SignalRule.from_dict(item) for item in items]


@dataclass(frozen=True)
class CandidateEvent:
    """Corroborated candidate event with full per-row self-collected provenance."""

    event_id: str
    rule_id: str
    event_type: str
    entities: tuple[str, ...]
    first_seen_at: str
    last_seen_at: str
    feed_ids: tuple[str, ...]
    item_ids: tuple[str, ...]
    item_count: int
    corroboration_score: float
    matched_terms: tuple[str, ...]
    horizon_hint: str
    provenance_rows: tuple[ProvenanceRecord, ...]
    excerpts: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "rule_id": self.rule_id,
            "event_type": self.event_type,
            "entities": list(self.entities),
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "feed_ids": list(self.feed_ids),
            "item_ids": list(self.item_ids),
            "item_count": self.item_count,
            "corroboration_score": self.corroboration_score,
            "matched_terms": list(self.matched_terms),
            "horizon_hint": self.horizon_hint,
            "provenance_rows": [p.to_dict() for p in self.provenance_rows],
            "excerpts": [dict(e) for e in self.excerpts],
        }


@dataclass(frozen=True)
class DiscoveryReport:
    """Complete deterministic output of an OSINT discovery pass."""

    accepted_items: int
    deduplicated_count: int
    rejected_rows: tuple[RejectedFeedRow, ...]
    feed_counts: dict[str, int]
    candidate_events: tuple[CandidateEvent, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_items": self.accepted_items,
            "deduplicated_count": self.deduplicated_count,
            "rejected_count": len(self.rejected_rows),
            "rejected_rows": [r.to_dict() for r in self.rejected_rows],
            "feed_counts": dict(sorted(self.feed_counts.items())),
            "candidate_event_count": len(self.candidate_events),
            "candidate_events": [e.to_dict() for e in self.candidate_events],
        }

    def to_markdown(self) -> str:
        lines = [
            "# OSINT Discovery Report",
            "",
            f"- **Accepted self-collected items:** {self.accepted_items}",
            f"- **Deduplicated items:** {self.deduplicated_count}",
            f"- **Quarantined (rejected) rows:** {len(self.rejected_rows)}",
            f"- **Candidate events emitted:** {len(self.candidate_events)}",
            "",
        ]
        if self.candidate_events:
            lines.extend(
                [
                    "| Event ID | Rule | Type | Entities | Feeds | Score | First Seen |",
                    "|---|---|---|---|---:|---:|---|",
                ]
            )
            for ev in self.candidate_events:
                ents = ", ".join(ev.entities) if ev.entities else "(unscoped)"
                lines.append(
                    f"| `{ev.event_id}` | `{ev.rule_id}` | {ev.event_type} | {ents} | "
                    f"{len(ev.feed_ids)} | {ev.corroboration_score:.3f} | {ev.first_seen_at} |"
                )
        else:
            lines.append("_No candidate events met rule corroboration thresholds._")

        if self.rejected_rows:
            lines.extend(["", "## Quarantined Rows", ""])
            for rej in self.rejected_rows:
                lines.append(
                    f"- `{rej.source_file}:{rej.line_number}` "
                    f"(feed=`{rej.feed_id or 'unknown'}`): {rej.reason}"
                )
        return "\n".join(lines) + "\n"


def _compile_word_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term.strip())
    return re.compile(rf"(?i)(?<!\w){escaped}(?!\w)")


class OSINTDiscoveryEngine:
    """Deterministic multi-feed OSINT discovery engine with strict provenance isolation."""

    def __init__(self, rules: Sequence[SignalRule]) -> None:
        self._rules = tuple(rules)
        self._compiled: list[
            tuple[
                SignalRule,
                tuple[tuple[str, re.Pattern[str]], ...],
                tuple[tuple[str, re.Pattern[str]], ...],
                tuple[re.Pattern[str], ...],
                tuple[re.Pattern[str], ...],
            ]
        ] = []
        for rule in self._rules:
            kw_pats = tuple((k, _compile_word_pattern(k)) for k in rule.keywords)
            req_pats = tuple((k, _compile_word_pattern(k)) for k in rule.required_all)
            exc_pats = tuple(_compile_word_pattern(k) for k in rule.exclude_keywords)
            ent_pats = tuple(re.compile(p) for p in rule.entity_patterns)
            self._compiled.append((rule, kw_pats, req_pats, exc_pats, ent_pats))

    @property
    def rules(self) -> tuple[SignalRule, ...]:
        return self._rules

    def _deduplicate(self, items: Sequence[FeedItem]) -> tuple[list[FeedItem], int]:
        """Deduplicate deterministically across exact content digests and (feed_id, raw_url)."""
        ordered = sorted(items, key=lambda it: (it.published_at, it.feed_id, it.item_id))
        seen_content: set[tuple[str, str]] = set()
        seen_url: set[tuple[str, str]] = set()
        unique: list[FeedItem] = []
        dup_count = 0

        for it in ordered:
            content_key = (it.feed_id, it.provenance.content_sha256)
            url_key = (it.feed_id, it.provenance.raw_url) if it.provenance.raw_url else None
            if content_key in seen_content or (url_key is not None and url_key in seen_url):
                dup_count += 1
                continue
            seen_content.add(content_key)
            if url_key is not None:
                seen_url.add(url_key)
            unique.append(it)

        return unique, dup_count

    def discover_from_items(
        self,
        items: Sequence[FeedItem],
        *,
        rejected_rows: Sequence[RejectedFeedRow] = (),
    ) -> DiscoveryReport:
        """Run deterministic rule matching, time-window clustering, and corroboration."""
        unique_items, dup_count = self._deduplicate(items)

        feed_counts: dict[str, int] = {}
        for it in unique_items:
            feed_counts[it.feed_id] = feed_counts.get(it.feed_id, 0) + 1

        events: list[CandidateEvent] = []
        for rule, kw_pats, req_pats, exc_pats, ent_pats in self._compiled:
            # Group matching items by entity key (or "__global__" when no entity is extracted)
            grouped: dict[str, list[tuple[FeedItem, tuple[str, ...]]]] = {}

            for it in unique_items:
                text = it.full_text
                if any(pat.search(text) for pat in exc_pats):
                    continue

                matched_req: list[str] = []
                req_ok = True
                for term, pat in req_pats:
                    if pat.search(text):
                        matched_req.append(term.lower())
                    else:
                        req_ok = False
                        break
                if not req_ok:
                    continue

                matched_kw = [term.lower() for term, pat in kw_pats if pat.search(text)]
                if kw_pats and not matched_kw:
                    continue

                matched_terms = tuple(sorted(set(matched_req + matched_kw)))

                extracted_ents = set(it.entities)
                for epat in ent_pats:
                    for m in epat.finditer(text):
                        val = m.group(1) if m.lastindex else m.group(0)
                        cleaned = val.strip().upper()
                        if cleaned:
                            extracted_ents.add(cleaned)

                keys = sorted(extracted_ents) if extracted_ents else ["__GLOBAL__"]
                for key in keys:
                    grouped.setdefault(key, []).append((it, matched_terms))

            for entity_key, matches in sorted(grouped.items()):
                matches.sort(key=lambda pair: (pair[0].published_dt, pair[0].item_id))
                clusters: list[list[tuple[FeedItem, tuple[str, ...]]]] = []
                for pair in matches:
                    if not clusters:
                        clusters.append([pair])
                        continue
                    prev_dt = clusters[-1][-1][0].published_dt
                    delta_s = (pair[0].published_dt - prev_dt).total_seconds()
                    if delta_s <= rule.max_cluster_window_s:
                        clusters[-1].append(pair)
                    else:
                        clusters.append([pair])

                for cluster in clusters:
                    cluster_items = [p[0] for p in cluster]
                    distinct_feeds = tuple(sorted({ci.feed_id for ci in cluster_items}))
                    if len(distinct_feeds) < rule.min_distinct_feeds:
                        continue

                    all_terms = tuple(sorted({t for _, ts in cluster for t in ts}))
                    item_ids = tuple(ci.item_id for ci in cluster_items)
                    entities = () if entity_key == "__GLOBAL__" else (entity_key,)

                    # Bounded deterministic corroboration score in (0.0, 1.0]:
                    # base_confidence boosted by distinct-feed corroboration & term density.
                    feed_bonus = 0.12 * min(len(distinct_feeds) - 1, 3)
                    term_bonus = 0.04 * min(max(len(all_terms) - 1, 0), 3)
                    score = round(min(1.0, rule.base_confidence + feed_bonus + term_bonus), 4)

                    ev_seed = f"{rule.rule_id}|{','.join(entities)}|{','.join(item_ids)}"
                    event_id = hashlib.sha256(ev_seed.encode("utf-8")).hexdigest()[:16]

                    provenance_rows = tuple(ci.provenance for ci in cluster_items)
                    excerpts = tuple(
                        {
                            "span_id": ci.item_id,
                            "feed_id": ci.feed_id,
                            "published_at": ci.published_at,
                            "text": ci.full_text[:600],
                        }
                        for ci in cluster_items
                    )

                    events.append(
                        CandidateEvent(
                            event_id=event_id,
                            rule_id=rule.rule_id,
                            event_type=rule.event_type,
                            entities=entities,
                            first_seen_at=cluster_items[0].published_at,
                            last_seen_at=cluster_items[-1].published_at,
                            feed_ids=distinct_feeds,
                            item_ids=item_ids,
                            item_count=len(cluster_items),
                            corroboration_score=score,
                            matched_terms=all_terms,
                            horizon_hint=rule.horizon_hint,
                            provenance_rows=provenance_rows,
                            excerpts=excerpts,
                        )
                    )

        events.sort(key=lambda ev: (-ev.corroboration_score, ev.first_seen_at, ev.event_id))
        return DiscoveryReport(
            accepted_items=len(unique_items),
            deduplicated_count=dup_count,
            rejected_rows=tuple(rejected_rows),
            feed_counts=feed_counts,
            candidate_events=tuple(events),
        )

    def discover_from_raw_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        source_label: str = "<memory>",
    ) -> DiscoveryReport:
        """Ingest raw dicts with strict provenance quarantine, then run discovery."""
        accepted: list[FeedItem] = []
        rejected: list[RejectedFeedRow] = []
        for idx, row in enumerate(rows, start=1):
            try:
                accepted.append(parse_feed_item(row))
            except ProvenanceViolationError as exc:
                feed_hint = ""
                if isinstance(row, Mapping):
                    prov = row.get("provenance")
                    if isinstance(prov, Mapping) and isinstance(prov.get("feed_id"), str):
                        feed_hint = prov["feed_id"].strip()
                    elif isinstance(row.get("feed_id"), str):
                        feed_hint = row["feed_id"].strip()
                rejected.append(
                    RejectedFeedRow(
                        source_file=source_label,
                        line_number=idx,
                        reason=str(exc),
                        feed_id=feed_hint,
                    )
                )
        return self.discover_from_items(accepted, rejected_rows=rejected)

    def discover_from_jsonl_files(self, paths: Sequence[str | Path]) -> DiscoveryReport:
        """Load one or more JSONL feed files and run deterministic discovery."""
        all_accepted: list[FeedItem] = []
        all_rejected: list[RejectedFeedRow] = []
        for path in paths:
            acc, rej = load_feed_jsonl(path)
            all_accepted.extend(acc)
            all_rejected.extend(rej)
        return self.discover_from_items(all_accepted, rejected_rows=all_rejected)
