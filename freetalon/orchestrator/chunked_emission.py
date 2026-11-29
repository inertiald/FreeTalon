"""Chunked plan emission (2026-11-29 consultation panel design).

The screening at b99696e measured planner-emission failures in
3 of 16 runs; the lethal shape is one oversized turn carrying a
whole plan's payloads at once — the output truncates (the 48K
death) and the plan is lost mid-stream. The panel's convergent
answer, implemented here behind FREETALON_CHUNKED_EMISSION_ENABLED
(default off):

(a) MANIFEST FIRST — the planner first emits a skeleton /
    manifest: the file list and the intent per file, with NO
    payloads. ``build_plan_manifest`` derives that manifest
    deterministically from the accepted skeleton nodes and
    ``validate_plan_manifest`` judges it: a write entry with no
    file, a duplicate node id, or any payload key smuggled into
    the manifest is a hard error, before any payload turn runs.

(b) BOUNDED PER-FILE TURNS — each file's payload is emitted in
    its own separate turn (the planner's per-node content fill,
    ``_fill_node_payload``, one LLM call chain per node), and a
    chunk is bounded: ``ChunkedPlanAssembler`` refuses a chunk
    over ``max_chunk_chars`` and a chunk that is not one complete
    JSON object (a truncated chunk is a failed chunk, never a
    partial payload).

(c) ATOMICITY OVER SALVAGE — a plan is never partially applied.
    If any chunk fails, truncates, is oversized, or is missing,
    ``assemble`` raises ``ChunkedEmissionError`` and returns
    nothing: there is no partial assembled plan to apply. What
    survives a failed plan is the RECORD — every chunk attempt
    (accepted or failed, with its error) is kept on the
    assembler's ``records`` — salvage at the record level only,
    exactly the line the panel adopted.

This module is the pure core: manifest derivation / validation
and chunk assembly. The planner wiring lives in planner.py
(``_chunked_emission_enabled`` + the gated branch of
``_fill_plan_contents``): with the flag on, a node the skeleton
turn emitted pre-filled does NOT stand — its payload is stripped
and re-emitted through its own bounded fill turn — and any fill
failure aborts the whole plan as a ChunkedEmissionError with
every already-filled chunk discarded. Flag off, none of this
runs and planner behavior is byte-identical to before.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .intake import LLMResponseError, json_truncation_diagnosis, parse_json_object

#: Env flag, in the house style of FREETALON_ANCHOR_RETRY_ENABLED.
CHUNKED_EMISSION_ENV = "FREETALON_CHUNKED_EMISSION_ENABLED"

#: Input keys that are payloads. A manifest entry must never
#: carry one; a skeleton node carrying one is, under chunked
#: emission, stripped and re-filled in its own turn.
PAYLOAD_KEYS = ("content", "edits", "anchor")

#: Default bound for one chunk (one file's payload turn), in
#: characters of raw model output. The observed truncation death
#: was a ~48K single turn carrying many files; one file per turn
#: under this bound keeps each turn far from that cliff while
#: leaving room for a legitimately large single file.
DEFAULT_MAX_CHUNK_CHARS = 32768

_WRITE_CLAWS = ("scaffold", "file_writer")


def chunked_emission_enabled() -> bool:
    """Is chunked emission armed?

    FREETALON_CHUNKED_EMISSION_ENABLED (truthy) — the env style
    of the critic / formatter / anchor-retry switches. Unset or
    non-truthy, the planner runs exactly as before this existed.
    """
    return os.environ.get(CHUNKED_EMISSION_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class ChunkedEmissionError(LLMResponseError):
    """Chunked emission aborted: the plan is NOT applied.

    A subclass of LLMResponseError, so every caller that treats
    a planning failure as a recorded outcome (plan_task_intent's
    FAILED-plan stamp, the repair loop's escalation) is
    unaffected. The failed plan's chunk records, when an
    assembler produced them, ride along on ``chunk_records`` —
    record-level salvage only; no payload is applied.
    """


@dataclass(frozen=True)
class ChunkRecord:
    """One chunk attempt, kept whether it was accepted or not."""

    node_id: str
    ok: bool
    error: str | None = None
    payload_chars: int = 0


def _node_fields(node: Any) -> tuple[str, str, dict[str, Any], str]:
    """(id, assigned_claw, inputs, objective) for a node or dict."""
    if isinstance(node, dict):
        return (
            str(node.get("id") or ""),
            str(node.get("assigned_claw") or ""),
            dict(node.get("inputs") or {}),
            str(node.get("objective") or ""),
        )
    return (
        str(getattr(node, "id", "") or ""),
        str(getattr(node, "assigned_claw", "") or ""),
        dict(getattr(node, "inputs", None) or {}),
        str(getattr(node, "objective", "") or ""),
    )


def build_plan_manifest(nodes: Any) -> list[dict[str, Any]]:
    """The manifest for a skeleton: file list + intent, no payloads.

    One entry per node, in plan order. Write nodes (scaffold /
    file_writer) carry ``file_path`` and ``content_intent``;
    other nodes carry their claw only. Payload VALUES are never
    copied — an entry names what will be emitted, never the
    emission itself — so the manifest is safe to record, log,
    and validate before any payload turn runs.
    """
    manifest: list[dict[str, Any]] = []
    for node in nodes:
        node_id, claw, inputs, objective = _node_fields(node)
        entry: dict[str, Any] = {
            "node_id": node_id,
            "assigned_claw": claw,
            "objective": objective,
            "kind": "write" if claw in _WRITE_CLAWS else "other",
        }
        if claw in _WRITE_CLAWS:
            target = inputs.get("file_path") or inputs.get("path")
            if not target:
                outputs = inputs.get("outputs")
                if isinstance(outputs, (list, tuple)) and outputs:
                    target = outputs[0]
            entry["file_path"] = str(target) if target else ""
            intent = inputs.get("content_intent")
            entry["content_intent"] = str(intent) if intent else ""
        manifest.append(entry)
    return manifest


def validate_plan_manifest(manifest: list[dict[str, Any]]) -> list[str]:
    """Judge a manifest before any payload turn runs.

    Errors: an empty manifest, a duplicate or missing node id, a
    write entry with no file path, and any entry carrying a
    payload key (the manifest is names and intents only — a
    payload here means the emission was not chunked at all).
    """
    errors: list[str] = []
    if not manifest:
        errors.append("chunked emission: the plan manifest is empty")
        return errors
    seen: set[str] = set()
    for entry in manifest:
        node_id = str(entry.get("node_id") or "")
        if not node_id:
            errors.append("chunked emission: a manifest entry has no node id")
        elif node_id in seen:
            errors.append(
                f"chunked emission: duplicate node id {node_id!r} in the manifest"
            )
        seen.add(node_id)
        for key in PAYLOAD_KEYS:
            if key in entry:
                errors.append(
                    f"chunked emission: manifest entry {node_id!r} carries "
                    f"payload key {key!r} — the manifest is file list and "
                    "intent only; payloads are emitted per file, separately"
                )
        if entry.get("kind") == "write" and not entry.get("file_path"):
            errors.append(
                f"chunked emission: write node {node_id!r} names no file "
                "in the manifest"
            )
    return errors


@dataclass
class ChunkedPlanAssembler:
    """Collect one bounded chunk per manifest write entry, atomically.

    ``add_chunk`` judges one turn's raw output: it must belong to
    the manifest, fit the chunk bound, and parse as ONE complete
    JSON object (a truncated turn fails the parse and is recorded
    as a failed chunk, with the truncation diagnosis when the
    intake layer can name one). ``assemble`` returns the payloads
    in manifest order ONLY when every write entry has an accepted
    chunk; otherwise it raises ChunkedEmissionError and returns
    nothing. Accepted chunks of a failed plan are never returned
    by any path — they survive only as ``records``.
    """

    manifest: list[dict[str, Any]]
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS
    records: list[ChunkRecord] = field(default_factory=list)
    _payloads: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _write_ids(self) -> list[str]:
        return [
            str(entry.get("node_id") or "")
            for entry in self.manifest
            if entry.get("kind") == "write"
        ]

    def add_chunk(self, node_id: str, raw_text: str) -> bool:
        """Judge one chunk turn. True when the chunk is accepted."""
        if node_id not in self._write_ids():
            self.records.append(
                ChunkRecord(
                    node_id=node_id,
                    ok=False,
                    error=f"chunk for unknown write node {node_id!r}",
                    payload_chars=len(raw_text or ""),
                )
            )
            return False
        if len(raw_text or "") > self.max_chunk_chars:
            self.records.append(
                ChunkRecord(
                    node_id=node_id,
                    ok=False,
                    error=(
                        f"chunk for node {node_id!r} is {len(raw_text)} chars, "
                        f"over the {self.max_chunk_chars}-char chunk bound — "
                        "one file per bounded turn"
                    ),
                    payload_chars=len(raw_text or ""),
                )
            )
            return False
        try:
            payload = parse_json_object(raw_text)
        except Exception as exc:  # noqa: BLE001 — a failed chunk, recorded
            diagnosis = json_truncation_diagnosis(raw_text or "")
            detail = f": {diagnosis}" if diagnosis else ""
            self.records.append(
                ChunkRecord(
                    node_id=node_id,
                    ok=False,
                    error=(
                        f"chunk for node {node_id!r} is not one complete "
                        f"JSON object ({exc}){detail}"
                    ),
                    payload_chars=len(raw_text or ""),
                )
            )
            return False
        self._payloads[node_id] = payload
        self.records.append(
            ChunkRecord(node_id=node_id, ok=True, payload_chars=len(raw_text or ""))
        )
        return True

    def assemble(self) -> list[tuple[str, dict[str, Any]]]:
        """The (node_id, payload) pairs in manifest order — or nothing.

        Raises ChunkedEmissionError when any chunk failed or is
        missing. The error carries the chunk records (record-level
        salvage); no partial payload list is ever returned.
        """
        problems: list[str] = []
        for record in self.records:
            if not record.ok:
                problems.append(record.error or f"chunk {record.node_id!r} failed")
        for node_id in self._write_ids():
            if node_id not in self._payloads:
                problems.append(f"no chunk was emitted for node {node_id!r}")
        if problems:
            exc = ChunkedEmissionError(
                "chunked emission aborted — the plan is not applied: "
                + "; ".join(problems)
            )
            exc.chunk_records = list(self.records)  # type: ignore[attr-defined]
            raise exc
        return [(node_id, self._payloads[node_id]) for node_id in self._write_ids()]


def assemble_chunked_payloads(
    manifest: list[dict[str, Any]],
    chunks: dict[str, str],
    *,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> list[tuple[str, dict[str, Any]]]:
    """Assemble per-node raw chunks against a manifest, atomically.

    Convenience over ChunkedPlanAssembler for callers holding all
    the turns' outputs at once: any failed, oversized, truncated,
    or missing chunk raises ChunkedEmissionError and nothing is
    returned.
    """
    assembler = ChunkedPlanAssembler(manifest, max_chunk_chars=max_chunk_chars)
    for node_id, raw_text in chunks.items():
        assembler.add_chunk(node_id, raw_text)
    return assembler.assemble()
