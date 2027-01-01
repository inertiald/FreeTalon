"""Strict self-collected provenance validation and feed-item ingestion for OSINT discovery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

SELF_COLLECTED_MODES = frozenset({"self-collected", "self_collected"})

# Tokens that indicate non-self-collected, gap-filled, or blended rows (INTAKE #28 class).
FORBIDDEN_PROVENANCE_TOKENS = frozenset(
    {
        "gap-fill",
        "gap_fill",
        "gapfill",
        "backfill",
        "third-party",
        "third_party",
        "blended",
        "synthetic",
        "yahoo-finance",
        "yahoo_finance",
        "manual-import",
        "manual_import",
    }
)

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9_-]+")


class ProvenanceViolationError(ValueError):
    """Raised when a feed row violates the self-collected-only provenance invariant."""


def parse_iso_timestamp(value: str, *, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ProvenanceViolationError(f"{field_name} must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ProvenanceViolationError(f"invalid ISO-8601 {field_name}: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_content_sha256(title: str, body: str) -> str:
    """Compute a deterministic SHA-256 digest over normalized title and body text."""
    norm_title = " ".join((title or "").split())
    norm_body = " ".join((body or "").split())
    payload = f"{norm_title}\n{norm_body}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _contains_forbidden_token(value: str) -> str | None:
    lowered = value.strip().lower()
    if not lowered:
        return None
    if lowered in FORBIDDEN_PROVENANCE_TOKENS:
        return lowered
    for tok in _TOKEN_SPLIT_RE.split(lowered):
        if tok in FORBIDDEN_PROVENANCE_TOKENS:
            return tok
    return None


@dataclass(frozen=True)
class ProvenanceRecord:
    """Per-row provenance metadata enforcing self-collected-only hygiene."""

    feed_id: str
    source_name: str
    collected_at: str
    collection_mode: str
    raw_url: str
    content_sha256: str
    collector_version: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "feed_id": self.feed_id,
            "source_name": self.source_name,
            "collected_at": self.collected_at,
            "collection_mode": self.collection_mode,
            "raw_url": self.raw_url,
            "content_sha256": self.content_sha256,
            "collector_version": self.collector_version,
        }


def validate_self_collected_provenance(
    record: ProvenanceRecord,
    *,
    extra_provenance_tags: Iterable[str] = (),
) -> ProvenanceRecord:
    """Validate that a ProvenanceRecord is strictly self-collected and never blended."""
    if not record.feed_id or not record.feed_id.strip():
        raise ProvenanceViolationError("missing required provenance field: feed_id")
    if not record.source_name or not record.source_name.strip():
        raise ProvenanceViolationError("missing required provenance field: source_name")
    parse_iso_timestamp(record.collected_at, field_name="collected_at")

    mode_norm = (record.collection_mode or "").strip().lower()
    if mode_norm not in SELF_COLLECTED_MODES:
        raise ProvenanceViolationError(
            f"collection_mode must be self-collected (got {record.collection_mode!r})"
        )

    for label, text in (
        ("feed_id", record.feed_id),
        ("source_name", record.source_name),
        ("collection_mode", record.collection_mode),
        ("collector_version", record.collector_version),
    ):
        bad = _contains_forbidden_token(text)
        if bad is not None:
            raise ProvenanceViolationError(
                f"forbidden blended/non-self-collected provenance token {bad!r} in {label}"
            )

    for tag in extra_provenance_tags:
        if isinstance(tag, str):
            bad = _contains_forbidden_token(tag)
            if bad is not None:
                raise ProvenanceViolationError(
                    f"forbidden blended/non-self-collected provenance token {bad!r} in provenance tag"
                )

    digest = (record.content_sha256 or "").strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ProvenanceViolationError(
            f"content_sha256 must be a 64-char hex SHA-256 digest (got {record.content_sha256!r})"
        )

    return record


@dataclass(frozen=True)
class FeedItem:
    """Normalized, provenance-verified OSINT feed item."""

    item_id: str
    feed_id: str
    published_at: str
    title: str
    body: str
    provenance: ProvenanceRecord
    entities: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    @property
    def published_dt(self) -> datetime:
        return parse_iso_timestamp(self.published_at, field_name="published_at")

    @property
    def full_text(self) -> str:
        if self.title and self.body:
            return f"{self.title}\n{self.body}"
        return self.title or self.body

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "feed_id": self.feed_id,
            "published_at": self.published_at,
            "title": self.title,
            "body": self.body,
            "entities": list(self.entities),
            "tags": list(self.tags),
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class RejectedFeedRow:
    """Quarantined raw feed row that failed schema or provenance validation."""

    source_file: str
    line_number: int
    reason: str
    feed_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "line_number": self.line_number,
            "reason": self.reason,
            "feed_id": self.feed_id,
        }


def _extract_string(mapping: Mapping[str, Any], *keys: str, default: str = "") -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def parse_feed_item(raw: Mapping[str, Any]) -> FeedItem:
    """Parse and strictly provenance-validate a raw OSINT feed dict into a FeedItem."""
    if not isinstance(raw, Mapping):
        raise ProvenanceViolationError("feed row must be a JSON object")

    prov_obj = raw.get("provenance")
    prov_map: Mapping[str, Any] = prov_obj if isinstance(prov_obj, Mapping) else {}
    prov_str = prov_obj if isinstance(prov_obj, str) else ""

    if raw.get("blended") is True or prov_map.get("blended") is True:
        raise ProvenanceViolationError("blended=true rows are forbidden by self-collected invariant")

    feed_id = _extract_string(prov_map, "feed_id") or _extract_string(raw, "feed_id", "feed")
    source_name = (
        _extract_string(prov_map, "source_name", "source")
        or _extract_string(raw, "source_name", "source")
    )
    collected_at = (
        _extract_string(prov_map, "collected_at", "fetched_at")
        or _extract_string(raw, "collected_at", "fetched_at")
    )
    collection_mode = (
        _extract_string(prov_map, "collection_mode", "mode")
        or _extract_string(raw, "collection_mode")
        or prov_str
    )
    raw_url = _extract_string(prov_map, "raw_url", "url") or _extract_string(raw, "raw_url", "url")
    collector_version = (
        _extract_string(prov_map, "collector_version")
        or _extract_string(raw, "collector_version")
    )

    title = _extract_string(raw, "title", "headline")
    body = _extract_string(raw, "body", "summary", "text", "content")
    if not title and not body:
        raise ProvenanceViolationError("feed row must contain non-empty title or body text")

    published_at = _extract_string(raw, "published_at", "timestamp", "event_time") or collected_at
    pub_dt = parse_iso_timestamp(published_at, field_name="published_at")
    published_iso = pub_dt.isoformat().replace("+00:00", "Z")

    col_dt = parse_iso_timestamp(collected_at, field_name="collected_at")
    collected_iso = col_dt.isoformat().replace("+00:00", "Z")

    supplied_digest = _extract_string(prov_map, "content_sha256") or _extract_string(
        raw, "content_sha256"
    )
    content_sha256 = supplied_digest.lower() if supplied_digest else compute_content_sha256(title, body)

    extra_tags: list[str] = []
    if prov_str:
        extra_tags.append(prov_str)
    for key in ("provenance_tag", "origin", "ingest_kind"):
        v = raw.get(key)
        if isinstance(v, str) and v.strip():
            extra_tags.append(v.strip())
    raw_tags = raw.get("tags")
    tags_tuple: tuple[str, ...] = ()
    if isinstance(raw_tags, list):
        cleaned_tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        tags_tuple = tuple(dict.fromkeys(cleaned_tags))
        extra_tags.extend(tags_tuple)

    provenance = validate_self_collected_provenance(
        ProvenanceRecord(
            feed_id=feed_id,
            source_name=source_name,
            collected_at=collected_iso,
            collection_mode=collection_mode,
            raw_url=raw_url,
            content_sha256=content_sha256,
            collector_version=collector_version,
        ),
        extra_provenance_tags=extra_tags,
    )

    raw_entities = raw.get("entities")
    entities_tuple: tuple[str, ...] = ()
    if isinstance(raw_entities, list):
        cleaned_ents = [str(e).strip().upper() for e in raw_entities if str(e).strip()]
        entities_tuple = tuple(sorted(set(cleaned_ents)))

    id_seed = f"{provenance.feed_id}|{provenance.raw_url or title}|{published_iso}|{provenance.content_sha256}"
    item_id = hashlib.sha256(id_seed.encode("utf-8")).hexdigest()[:16]

    return FeedItem(
        item_id=item_id,
        feed_id=provenance.feed_id,
        published_at=published_iso,
        title=title,
        body=body,
        provenance=provenance,
        entities=entities_tuple,
        tags=tags_tuple,
    )


def load_feed_jsonl(path: str | Path) -> tuple[list[FeedItem], list[RejectedFeedRow]]:
    """Load a JSONL feed file, quarantining invalid or non-self-collected rows cleanly."""
    p = Path(path)
    accepted: list[FeedItem] = []
    rejected: list[RejectedFeedRow] = []

    with p.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                rejected.append(
                    RejectedFeedRow(
                        source_file=str(p),
                        line_number=line_no,
                        reason=f"malformed JSON: {exc.msg}",
                    )
                )
                continue

            feed_hint = ""
            if isinstance(obj, Mapping):
                prov = obj.get("provenance")
                if isinstance(prov, Mapping) and isinstance(prov.get("feed_id"), str):
                    feed_hint = prov["feed_id"].strip()
                elif isinstance(obj.get("feed_id"), str):
                    feed_hint = obj["feed_id"].strip()

            try:
                accepted.append(parse_feed_item(obj))
            except ProvenanceViolationError as exc:
                rejected.append(
                    RejectedFeedRow(
                        source_file=str(p),
                        line_number=line_no,
                        reason=str(exc),
                        feed_id=feed_hint,
                    )
                )

    return accepted, rejected
