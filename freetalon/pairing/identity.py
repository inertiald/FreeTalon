"""Canonical fleet pairing-name <-> machine-id identity table.

Closes the M6 fleet observability gap (PLAN.md §5): pairing records in
``pairing-store.json`` bind ``(code, machine_id, mac)`` with generic
claim hostnames (``"freetalon-node"``), provisioning ``nodes.yaml``
binds ``mac -> (name, mode)`` (typically ``freetalon-<last 4 hex>``),
and CHIRP peer tables (``--chirp-peers``) key peers by 32-char hex
``machine_id`` (or its 8-char digest prefix).

This module reconciles those read-only sources into one deterministic,
conflict-checked, bidirectional table (``pairing_name <-> machine_id``)
with atomic JSON persistence, CHIRP peer annotation, and a runnable CLI.

Design rules:
  * Pure Python standard library (optional PyYAML with stdlib fallback).
  * Never mutates ``pairing-store.json`` or ``nodes.yaml`` and never
    exposes ``nonce`` or ``credentials`` from pairing records.
  * Never fabricates a ``machine_id`` for an unpaired ``nodes.yaml``
    entry and never silently overwrites conflicting identities.
  * Corrupt persisted tables raise ``IdentityTableCorruptError`` loudly
    instead of silently resetting.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

TABLE_VERSION = 1

_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_MAC_HEX_RE = re.compile(r"^[0-9a-f]{12}$")
_GENERIC_HOSTNAMES = frozenset(
    {
        "",
        "freetalon-node",
        "localhost",
        "localhost.localdomain",
        "ubuntu",
        "ubuntu-server",
    }
)


class IdentityError(Exception):
    """Base error for fleet identity table operations."""


class IdentityTableCorruptError(IdentityError):
    """Persisted identity table exists but cannot be parsed."""


def normalize_mac(raw: Any) -> str | None:
    """Normalize a MAC address into canonical ``aa:bb:cc:dd:ee:ff``."""
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[:.\-\s]", "", raw.strip().lower())
    if not _MAC_HEX_RE.match(cleaned):
        return None
    return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))


def normalize_machine_id(raw: Any) -> str | None:
    """Validate and normalize a 32-char lowercase hex machine-id."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not _MACHINE_ID_RE.match(cleaned):
        return None
    return cleaned


def derive_fleet_name(mac: str) -> str:
    """Derive ``freetalon-<last 4 hex>`` matching ``post_claim.py``."""
    norm = normalize_mac(mac)
    if norm is None:
        raise ValueError(f"invalid MAC address: {mac!r}")
    compact = norm.replace(":", "")
    return f"freetalon-{compact[-4:]}"


def is_generic_hostname(hostname: Any) -> bool:
    """Return True for placeholder claim hostnames (e.g. ``freetalon-node``)."""
    if not isinstance(hostname, str):
        return True
    return hostname.strip().lower() in _GENERIC_HOSTNAMES


def _short_suffix(pairing_name: str) -> str | None:
    prefix = "freetalon-"
    low = pairing_name.strip().lower()
    if low.startswith(prefix) and len(low) > len(prefix):
        return low[len(prefix) :]
    return None


@dataclass(frozen=True)
class NodeIdentity:
    """One verified bidirectional mapping between pairing-name and machine-id."""

    pairing_name: str
    machine_id: str
    mac: str | None = None
    pairing_code: str | None = None
    mode: str | None = None
    source: str = "pairing-store"
    claimed_at: float | None = None
    reported_hostname: str | None = None

    @property
    def digest_key(self) -> str:
        """8-char CHIRP gossip digest prefix (``machine_id[:8]``)."""
        return self.machine_id[:8]

    @property
    def short_name(self) -> str | None:
        """Short fleet suffix (e.g. ``8abf`` for ``freetalon-8abf``)."""
        return _short_suffix(self.pairing_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pairing_name": self.pairing_name,
            "machine_id": self.machine_id,
            "digest_key": self.digest_key,
            "short_name": self.short_name,
            "mac": self.mac,
            "pairing_code": self.pairing_code,
            "mode": self.mode,
            "source": self.source,
            "claimed_at": self.claimed_at,
            "reported_hostname": self.reported_hostname,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NodeIdentity":
        if not isinstance(data, dict):
            raise IdentityTableCorruptError("identity entry must be a JSON object")
        name = data.get("pairing_name")
        mid = normalize_machine_id(data.get("machine_id"))
        if not isinstance(name, str) or not name.strip():
            raise IdentityTableCorruptError("identity entry missing pairing_name")
        if mid is None:
            raise IdentityTableCorruptError(
                f"identity entry {name!r} has invalid machine_id"
            )
        mac_raw = data.get("mac")
        mac = normalize_mac(mac_raw) if mac_raw is not None else None
        claimed_raw = data.get("claimed_at")
        claimed_at = float(claimed_raw) if claimed_raw is not None else None
        return cls(
            pairing_name=name.strip(),
            machine_id=mid,
            mac=mac,
            pairing_code=(
                str(data["pairing_code"])
                if data.get("pairing_code") is not None
                else None
            ),
            mode=str(data["mode"]) if data.get("mode") is not None else None,
            source=str(data.get("source") or "pairing-store"),
            claimed_at=claimed_at,
            reported_hostname=(
                str(data["reported_hostname"])
                if data.get("reported_hostname") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class IdentityConflict:
    """A detected disagreement across pairing-store / nodes.yaml sources."""

    kind: str
    key: str
    detail: str
    candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "detail": self.detail,
            "candidates": list(self.candidates),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IdentityConflict":
        return cls(
            kind=str(data["kind"]),
            key=str(data["key"]),
            detail=str(data["detail"]),
            candidates=tuple(str(c) for c in data.get("candidates", ())),
        )


@dataclass(frozen=True)
class UnpairedNodeEntry:
    """A ``nodes.yaml`` entry that has no claimed ``machine_id`` yet."""

    pairing_name: str
    mac: str
    mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pairing_name": self.pairing_name,
            "mac": self.mac,
            "mode": self.mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UnpairedNodeEntry":
        mac = normalize_mac(data.get("mac"))
        if mac is None:
            raise IdentityTableCorruptError("unpaired entry has invalid mac")
        return cls(
            pairing_name=str(data["pairing_name"]),
            mac=mac,
            mode=str(data["mode"]) if data.get("mode") is not None else None,
        )


@dataclass(frozen=True)
class IdentityTable:
    """Immutable, bidirectional fleet pairing-name <-> machine-id table."""

    entries: tuple[NodeIdentity, ...] = ()
    conflicts: tuple[IdentityConflict, ...] = ()
    unpaired_nodes: tuple[UnpairedNodeEntry, ...] = ()
    generated_at: float = 0.0
    version: int = TABLE_VERSION
    _by_name: dict[str, NodeIdentity] = field(init=False, repr=False, compare=False)
    _by_machine_id: dict[str, NodeIdentity] = field(
        init=False, repr=False, compare=False
    )
    _by_mac: dict[str, NodeIdentity] = field(init=False, repr=False, compare=False)
    _by_code: dict[str, NodeIdentity] = field(init=False, repr=False, compare=False)
    _by_short: dict[str, list[NodeIdentity]] = field(
        init=False, repr=False, compare=False
    )
    _by_digest: dict[str, list[NodeIdentity]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        by_name: dict[str, NodeIdentity] = {}
        by_mid: dict[str, NodeIdentity] = {}
        by_mac: dict[str, NodeIdentity] = {}
        by_code: dict[str, NodeIdentity] = {}
        by_short: dict[str, list[NodeIdentity]] = {}
        by_digest: dict[str, list[NodeIdentity]] = {}
        for entry in self.entries:
            by_name[entry.pairing_name.lower()] = entry
            by_mid[entry.machine_id] = entry
            if entry.mac:
                by_mac[entry.mac] = entry
            if entry.pairing_code:
                by_code[entry.pairing_code.upper()] = entry
            if entry.short_name:
                by_short.setdefault(entry.short_name.lower(), []).append(entry)
            by_digest.setdefault(entry.digest_key, []).append(entry)
        object.__setattr__(self, "_by_name", by_name)
        object.__setattr__(self, "_by_machine_id", by_mid)
        object.__setattr__(self, "_by_mac", by_mac)
        object.__setattr__(self, "_by_code", by_code)
        object.__setattr__(self, "_by_short", by_short)
        object.__setattr__(self, "_by_digest", by_digest)

    # -- bidirectional lookup API -------------------------------------

    def name_to_machine_id(self) -> dict[str, str]:
        """Return deterministic ``{pairing_name: machine_id}`` mapping."""
        return {
            e.pairing_name: e.machine_id
            for e in sorted(self.entries, key=lambda x: x.pairing_name)
        }

    def machine_id_to_name(self) -> dict[str, str]:
        """Return deterministic ``{machine_id: pairing_name}`` mapping."""
        return {
            e.machine_id: e.pairing_name
            for e in sorted(self.entries, key=lambda x: x.machine_id)
        }

    def name_for_machine_id(self, machine_id: str) -> str | None:
        """Resolve a full 32-char machine-id or unambiguous 8-char prefix."""
        if not isinstance(machine_id, str):
            return None
        key = machine_id.strip().lower()
        if not key:
            return None
        exact = self._by_machine_id.get(key)
        if exact is not None:
            return exact.pairing_name
        if len(key) >= 8 and _HEX_RE.match(key):
            matches = [
                e for e in self.entries if e.machine_id.startswith(key)
            ]
            if len(matches) == 1:
                return matches[0].pairing_name
        return None

    def machine_id_for_name(self, name: str) -> str | None:
        """Resolve a full pairing-name or unambiguous short suffix (e.g. ``8abf``)."""
        if not isinstance(name, str):
            return None
        key = name.strip().lower()
        if not key:
            return None
        exact = self._by_name.get(key)
        if exact is not None:
            return exact.machine_id
        short_matches = self._by_short.get(key)
        if short_matches and len(short_matches) == 1:
            return short_matches[0].machine_id
        return None

    def resolve(self, identifier: str) -> NodeIdentity | None:
        """Resolve any fleet identifier (name, short suffix, machine-id,
        unambiguous 8+ char machine-id prefix, MAC, or pairing code)."""
        if not isinstance(identifier, str):
            return None
        raw = identifier.strip()
        if not raw:
            return None
        low = raw.lower()

        if low in self._by_name:
            return self._by_name[low]
        if low in self._by_machine_id:
            return self._by_machine_id[low]

        mac = normalize_mac(raw)
        if mac and mac in self._by_mac:
            return self._by_mac[mac]

        up = raw.upper()
        if up in self._by_code:
            return self._by_code[up]

        short_matches = self._by_short.get(low)
        if short_matches and len(short_matches) == 1:
            return short_matches[0]

        if len(low) >= 8 and _HEX_RE.match(low):
            prefix_matches = [
                e for e in self.entries if e.machine_id.startswith(low)
            ]
            if len(prefix_matches) == 1:
                return prefix_matches[0]
        return None

    def annotate_chirp_peers(
        self, peers: Iterable[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Return shallow copies of CHIRP peer dicts enriched with
        ``pairing_name``, ``mac``, and ``identity_resolved``."""
        annotated: list[dict[str, Any]] = []
        for peer in peers:
            if not isinstance(peer, dict):
                continue
            item = dict(peer)
            mid_raw = (
                item.get("machine_id")
                or item.get("node_id")
                or item.get("id")
                or item.get("digest_key")
            )
            identity = self.resolve(str(mid_raw)) if mid_raw else None
            if identity is not None:
                item["pairing_name"] = identity.pairing_name
                item["mac"] = identity.mac
                item["identity_resolved"] = True
            else:
                item.setdefault("pairing_name", None)
                item.setdefault("mac", None)
                item["identity_resolved"] = False
            annotated.append(item)
        return annotated

    # -- serialization & persistence ----------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "generated_at": self.generated_at,
            "name_to_machine_id": self.name_to_machine_id(),
            "machine_id_to_name": self.machine_id_to_name(),
            "entries": [e.to_dict() for e in self.entries],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "unpaired_nodes": [u.to_dict() for u in self.unpaired_nodes],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "IdentityTable":
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            raise IdentityTableCorruptError(
                "identity table JSON has an unexpected shape"
            )
        entries = tuple(NodeIdentity.from_dict(e) for e in raw["entries"])
        conflicts = tuple(
            IdentityConflict.from_dict(c) for c in raw.get("conflicts", ())
        )
        unpaired = tuple(
            UnpairedNodeEntry.from_dict(u) for u in raw.get("unpaired_nodes", ())
        )
        return cls(
            entries=entries,
            conflicts=conflicts,
            unpaired_nodes=unpaired,
            generated_at=float(raw.get("generated_at") or 0.0),
            version=int(raw.get("version") or TABLE_VERSION),
        )

    def save_atomic(self, path: str | Path) -> Path:
        """Persist the table atomically (0o600, fsync + os.replace)."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return target

    @classmethod
    def load(cls, path: str | Path) -> "IdentityTable":
        target = Path(path)
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IdentityTableCorruptError(
                f"identity table at {target} is unreadable: {exc}"
            ) from exc
        return cls.from_dict(raw)

    def format_markdown(self) -> str:
        lines = [
            "| Pairing Name | Machine ID | MAC | Code | Mode | Source |",
            "|---|---|---|---|---|---|",
        ]
        for e in self.entries:
            lines.append(
                f"| {e.pairing_name} | {e.machine_id} | "
                f"{e.mac or '-'} | {e.pairing_code or '-'} | "
                f"{e.mode or '-'} | {e.source} |"
            )
        if self.unpaired_nodes:
            lines.append("")
            lines.append(
                f"Unpaired nodes.yaml entries ({len(self.unpaired_nodes)}): "
                + ", ".join(
                    f"{u.pairing_name} ({u.mac})" for u in self.unpaired_nodes
                )
            )
        if self.conflicts:
            lines.append("")
            lines.append(f"Conflicts ({len(self.conflicts)}):")
            for c in self.conflicts:
                lines.append(f"- [{c.kind}] {c.key}: {c.detail}")
        return "\n".join(lines)


# ---------------------------------------------------------------------
# Source parsers (read-only)
# ---------------------------------------------------------------------


def _parse_nodes_yaml_stdlib(text: str) -> list[dict[str, Any]]:
    """Minimal stdlib parser for ``nodes.yaml`` ``nodes:`` list-of-maps."""
    entries: list[dict[str, Any]] = []
    in_nodes = False
    current: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if not in_nodes:
            if stripped == "nodes:" or stripped.startswith("nodes:"):
                in_nodes = True
            continue
        if not raw_line.startswith((" ", "\t", "-")):
            # Reached another top-level YAML key.
            break
        if stripped.startswith("- "):
            if current is not None:
                entries.append(current)
            current = {}
            rest = stripped[2:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                current[k.strip()] = v.strip().strip("\"'")
        elif ":" in stripped and current is not None:
            k, v = stripped.split(":", 1)
            current[k.strip()] = v.strip().strip("\"'")
    if current is not None:
        entries.append(current)
    return entries


def parse_nodes_yaml(
    text: str, *, use_pyyaml: bool = True
) -> list[dict[str, Any]]:
    """Parse ``nodes.yaml`` entries (PyYAML when available, stdlib fallback)."""
    if use_pyyaml:
        try:
            import yaml  # type: ignore

            doc = yaml.safe_load(text)
            if isinstance(doc, dict) and isinstance(doc.get("nodes"), list):
                return [
                    dict(item)
                    for item in doc["nodes"]
                    if isinstance(item, dict)
                ]
            if doc is None:
                return []
        except Exception:
            pass
    return _parse_nodes_yaml_stdlib(text)


def load_nodes_yaml(path: str | Path | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    p = Path(path)
    if not p.exists():
        return []
    return parse_nodes_yaml(p.read_text(encoding="utf-8"))


def load_pairing_store_records(
    path: str | Path | None,
    *,
    statuses: tuple[str, ...] = ("claimed",),
) -> list[dict[str, Any]]:
    """Read public fields from ``pairing-store.json`` without touching secrets."""
    if path is None:
        return []
    p = Path(path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IdentityTableCorruptError(
            f"pairing store at {p} is unreadable: {exc}"
        ) from exc
    records = raw.get("records") if isinstance(raw, dict) else None
    if not isinstance(records, dict):
        raise IdentityTableCorruptError(
            f"pairing store at {p} has an unexpected shape"
        )
    allowed = frozenset(statuses)
    out: list[dict[str, Any]] = []
    for rec in records.values():
        if not isinstance(rec, dict):
            continue
        if rec.get("status") not in allowed:
            continue
        # Copy only public non-secret fields (never nonce or credentials).
        out.append(
            {
                "code": rec.get("code"),
                "status": rec.get("status"),
                "machine_id": rec.get("machine_id"),
                "hostname": rec.get("hostname"),
                "mac": rec.get("mac"),
                "created_at": rec.get("created_at"),
                "confirmed_at": rec.get("confirmed_at"),
                "claimed_at": rec.get("claimed_at"),
            }
        )
    out.sort(
        key=lambda r: (
            float(r.get("claimed_at") or r.get("created_at") or 0.0),
            str(r.get("code") or ""),
        )
    )
    return out


# ---------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------


def build_identity_table(
    *,
    pairing_records: Iterable[dict[str, Any]] = (),
    nodes_entries: Iterable[dict[str, Any]] = (),
    now_fn: Callable[[], float] = time.time,
) -> IdentityTable:
    """Reconcile pairing-store records and ``nodes.yaml`` entries into a
    canonical bidirectional ``IdentityTable`` with explicit conflict checks."""
    conflicts: list[IdentityConflict] = []

    # 1. Index nodes.yaml by normalized MAC (and detect duplicate MAC/name).
    nodes_by_mac: dict[str, dict[str, Any]] = {}
    nodes_by_name: dict[str, str] = {}
    for item in nodes_entries:
        if not isinstance(item, dict):
            continue
        mac = normalize_mac(item.get("mac"))
        if mac is None:
            continue
        raw_name = item.get("name")
        name = (
            str(raw_name).strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else derive_fleet_name(mac)
        )
        mode = (
            str(item["mode"]).strip()
            if isinstance(item.get("mode"), str) and item["mode"].strip()
            else None
        )
        explicit_mid = normalize_machine_id(item.get("machine_id"))
        if mac in nodes_by_mac and nodes_by_mac[mac]["name"] != name:
            conflicts.append(
                IdentityConflict(
                    kind="duplicate_mac",
                    key=mac,
                    detail=(
                        f"nodes.yaml maps {mac} to multiple names: "
                        f"{nodes_by_mac[mac]['name']!r} vs {name!r}"
                    ),
                    candidates=(nodes_by_mac[mac]["name"], name),
                )
            )
            continue
        low_name = name.lower()
        if low_name in nodes_by_name and nodes_by_name[low_name] != mac:
            conflicts.append(
                IdentityConflict(
                    kind="duplicate_name",
                    key=name,
                    detail=(
                        f"nodes.yaml maps {name!r} to multiple MACs: "
                        f"{nodes_by_name[low_name]} vs {mac}"
                    ),
                    candidates=(nodes_by_name[low_name], mac),
                )
            )
            continue
        nodes_by_mac[mac] = {
            "name": name,
            "mac": mac,
            "mode": mode,
            "machine_id": explicit_mid,
        }
        nodes_by_name[low_name] = mac

    # 2. Deduplicate claimed pairing records per machine_id (newest claim wins).
    latest_by_mid: dict[str, dict[str, Any]] = {}
    for rec in pairing_records:
        if not isinstance(rec, dict):
            continue
        mid = normalize_machine_id(rec.get("machine_id"))
        if mid is None:
            continue
        prev = latest_by_mid.get(mid)
        rec_ts = float(rec.get("claimed_at") or rec.get("created_at") or 0.0)
        prev_ts = (
            float(prev.get("claimed_at") or prev.get("created_at") or 0.0)
            if prev is not None
            else -1.0
        )
        if prev is None or rec_ts >= prev_ts:
            latest_by_mid[mid] = rec

    # 3. Join pairing records with nodes.yaml.
    matched_macs: set[str] = set()
    provisional: list[NodeIdentity] = []
    for mid, rec in sorted(latest_by_mid.items()):
        mac = normalize_mac(rec.get("mac"))
        node_entry = nodes_by_mac.get(mac) if mac else None
        reported_hostname = (
            str(rec["hostname"]).strip()
            if isinstance(rec.get("hostname"), str) and rec["hostname"].strip()
            else None
        )
        if node_entry is not None:
            if (
                node_entry["machine_id"] is not None
                and node_entry["machine_id"] != mid
            ):
                conflicts.append(
                    IdentityConflict(
                        kind="duplicate_machine_id",
                        key=node_entry["name"],
                        detail=(
                            f"nodes.yaml pins {node_entry['name']!r} to "
                            f"{node_entry['machine_id']} but pairing-store "
                            f"claims {mid} for MAC {mac}"
                        ),
                        candidates=(node_entry["machine_id"], mid),
                    )
                )
            pairing_name = node_entry["name"]
            mode = node_entry["mode"]
            source = "nodes.yaml+pairing-store"
            if mac:
                matched_macs.add(mac)
        elif mac is not None:
            pairing_name = derive_fleet_name(mac)
            mode = None
            source = "pairing-store-derived"
        elif not is_generic_hostname(reported_hostname):
            pairing_name = str(reported_hostname)
            mode = None
            source = "pairing-store-hostname"
        else:
            pairing_name = f"freetalon-{mid[:8]}"
            mode = None
            source = "pairing-store-machine-id"

        claimed_raw = rec.get("claimed_at")
        provisional.append(
            NodeIdentity(
                pairing_name=pairing_name,
                machine_id=mid,
                mac=mac,
                pairing_code=(
                    str(rec["code"]) if rec.get("code") is not None else None
                ),
                mode=mode,
                source=source,
                claimed_at=(
                    float(claimed_raw) if claimed_raw is not None else None
                ),
                reported_hostname=reported_hostname,
            )
        )

    # 4. Include nodes.yaml entries that explicitly declare a machine_id
    #    even if absent from pairing-store.json; record remaining as unpaired.
    unpaired: list[UnpairedNodeEntry] = []
    seen_mids = {e.machine_id for e in provisional}
    for mac, node_entry in sorted(nodes_by_mac.items()):
        if mac in matched_macs:
            continue
        explicit_mid = node_entry["machine_id"]
        if explicit_mid is not None and explicit_mid not in seen_mids:
            provisional.append(
                NodeIdentity(
                    pairing_name=node_entry["name"],
                    machine_id=explicit_mid,
                    mac=mac,
                    mode=node_entry["mode"],
                    source="nodes.yaml",
                )
            )
            seen_mids.add(explicit_mid)
        elif explicit_mid is None:
            unpaired.append(
                UnpairedNodeEntry(
                    pairing_name=node_entry["name"],
                    mac=mac,
                    mode=node_entry["mode"],
                )
            )

    # 5. Enforce 1-to-1 bijection: detect any pairing_name collision across
    #    distinct machine_ids without silently overwriting.
    by_low_name: dict[str, list[NodeIdentity]] = {}
    for entry in provisional:
        by_low_name.setdefault(entry.pairing_name.lower(), []).append(entry)

    final_entries: list[NodeIdentity] = []
    for low_name, group in sorted(by_low_name.items()):
        if len(group) == 1:
            final_entries.append(group[0])
            continue
        group_sorted = sorted(
            group,
            key=lambda e: (-(e.claimed_at or 0.0), e.machine_id),
        )
        mids = tuple(e.machine_id for e in group_sorted)
        conflicts.append(
            IdentityConflict(
                kind="duplicate_name",
                key=group_sorted[0].pairing_name,
                detail=(
                    f"multiple machine_ids map to {group_sorted[0].pairing_name!r}: "
                    + ", ".join(mids)
                ),
                candidates=mids,
            )
        )
        # Keep the newest claim in the primary map; conflicting peers are
        # explicitly surfaced in ``conflicts`` so callers never see silent loss.
        final_entries.append(group_sorted[0])

    final_entries.sort(key=lambda e: (e.pairing_name.lower(), e.machine_id))
    unpaired.sort(key=lambda u: (u.pairing_name.lower(), u.mac))
    return IdentityTable(
        entries=tuple(final_entries),
        conflicts=tuple(conflicts),
        unpaired_nodes=tuple(unpaired),
        generated_at=float(now_fn()),
    )


def build_identity_table_from_files(
    *,
    store_path: str | Path | None = None,
    nodes_yaml_path: str | Path | None = None,
    now_fn: Callable[[], float] = time.time,
) -> IdentityTable:
    """Convenience loader that reads ``pairing-store.json`` and ``nodes.yaml``."""
    records = load_pairing_store_records(store_path)
    nodes = load_nodes_yaml(nodes_yaml_path)
    return build_identity_table(
        pairing_records=records, nodes_entries=nodes, now_fn=now_fn
    )


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------


def _workspace_default() -> Path:
    override = os.environ.get("FREETALON_WORKSPACE")
    if override:
        return Path(override)
    return Path.home() / "freetalon-workspace"


def _load_or_build(args: argparse.Namespace) -> IdentityTable:
    if getattr(args, "table", None):
        return IdentityTable.load(args.table)
    ws = _workspace_default()
    store_path = (
        args.store if args.store is not None else str(ws / "pairing-store.json")
    )
    nodes_path = (
        args.nodes_yaml
        if args.nodes_yaml is not None
        else str(ws / "provisioning" / "http" / "firstboot" / "nodes.yaml")
    )
    return build_identity_table_from_files(
        store_path=store_path, nodes_yaml_path=nodes_path
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.pairing.identity",
        description="Fleet pairing-name <-> machine-id table builder & lookup CLI",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Reconcile store + nodes.yaml")
    p_build.add_argument("--store", default=None, help="Path to pairing-store.json")
    p_build.add_argument("--nodes-yaml", default=None, help="Path to nodes.yaml")
    p_build.add_argument("--out", default=None, help="Atomic JSON output path")
    p_build.add_argument("--json", action="store_true", help="Emit JSON output")

    p_lookup = sub.add_parser("lookup", help="Resolve a name, machine-id, MAC, or code")
    p_lookup.add_argument("identifier", help="Fleet identifier to resolve")
    p_lookup.add_argument("--table", default=None, help="Pre-built identity table JSON")
    p_lookup.add_argument("--store", default=None, help="Path to pairing-store.json")
    p_lookup.add_argument("--nodes-yaml", default=None, help="Path to nodes.yaml")
    p_lookup.add_argument("--json", action="store_true", help="Emit JSON output")

    p_chirp = sub.add_parser(
        "annotate-chirp", help="Annotate CHIRP --chirp-peers JSON with pairing names"
    )
    p_chirp.add_argument(
        "--peers-json",
        required=True,
        help="Path to CHIRP peers JSON file (list or {'peers': [...]})",
    )
    p_chirp.add_argument("--table", default=None, help="Pre-built identity table JSON")
    p_chirp.add_argument("--store", default=None, help="Path to pairing-store.json")
    p_chirp.add_argument("--nodes-yaml", default=None, help="Path to nodes.yaml")

    args = parser.parse_args(argv)

    if args.cmd == "build":
        table = _load_or_build(args)
        if args.out:
            table.save_atomic(args.out)
        if args.json:
            print(json.dumps(table.to_dict(), indent=2, sort_keys=True))
        else:
            print(table.format_markdown())
        return 1 if table.conflicts else 0

    if args.cmd == "lookup":
        table = _load_or_build(args)
        entry = table.resolve(args.identifier)
        if entry is None:
            if args.json:
                print(json.dumps({"found": False, "identifier": args.identifier}))
            else:
                print(f"not found: {args.identifier}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"found": True, "entry": entry.to_dict()}, indent=2))
        else:
            print(f"{entry.pairing_name}\t{entry.machine_id}\t{entry.mac or '-'}")
        return 0

    if args.cmd == "annotate-chirp":
        table = _load_or_build(args)
        raw = json.loads(Path(args.peers_json).read_text(encoding="utf-8"))
        if isinstance(raw, list):
            peers = raw
            out: Any = table.annotate_chirp_peers(peers)
        elif isinstance(raw, dict) and isinstance(raw.get("peers"), list):
            out = dict(raw)
            out["peers"] = table.annotate_chirp_peers(raw["peers"])
        else:
            print("peers JSON must be a list or object with 'peers' list", file=sys.stderr)
            return 2
        print(json.dumps(out, indent=2, sort_keys=True))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
