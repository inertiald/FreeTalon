"""Fleet update channel — signed console-carried updates (DESIGN.md §13).

The pairing-join (section 6) deliberately leaves a node with no root
channel: the fleet SSH account is unprivileged and the console offers
no shell. This module is the server half of the channel that closes
that gap without weakening the posture:

  * The operator builds a bundle for one machine-id: a manifest
    (version, target files, SHA-256 per file) plus the file bytes,
    signed with the fleet Ed25519 key (the same keypair whose public
    half the pairing bundle installs as the node's SSH credential).
    Signing is OpenSSH's SSHSIG via ``ssh-keygen -Y sign`` under the
    namespace ``freetalon-update``; nodes verify with the public key
    at /etc/freetalon/fleet-pubkey. No new secret class: the private
    key never leaves seeker7 and is never printed or logged.
  * Nodes poll ``GET /fleet/updates/<machine_id>`` and verify the
    signature and every hash before touching anything; an unsigned or
    mismatched bundle is ignored. Apply/rollback outcomes come back
    as ``POST /fleet/report`` and land in the fleet state file, which
    is the dashboard's view of fleet versions. Consoles also carry a
    metrics sample on every report (they report once per poll cycle);
    the state file keeps the latest sample per node, which is what
    the dashboard's node-metrics pipeline reads.
  * Publishing is a CLI on the control side (this module's ``main``),
    writing bundle files into the fleet directory directly — there is
    no HTTP publish route, so the node's segment can only ever read.
  * Every node carries a stable identity index (the identity beacon):
    ``first_seen_at`` is recorded once — the server time of the node's
    first report, backfilled for pre-index state from the earliest
    history entry — and never rewritten, so a node's ``index`` (its
    1-based rank by (first_seen_at, machine-id) across the registry)
    is deterministic and survives restarts, report cadence, and
    history trimming. The index rides the public node view, so the
    fleet service, the nodes, and the dashboard all read one table.

The fleet directory layout (FREETALON_FLEET_DIR):

    bundles/<machine_id>.json   one published bundle per node (CLI-written)
    state.json                   node reports (server-written)

Both are plain files; the server reads bundles per request so a
publish takes effect without a restart.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

SIGN_NAMESPACE = "freetalon-update"
SIGN_PRINCIPAL = "freetalon-fleet"
_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_REPORT_HISTORY = 20

# The node-metrics contract (dashboard pipeline): a report may carry a
# "metrics" object sampled by the node's console. Only these keys are
# stored, each a number or None (ts is the node's own sample timestamp
# string); anything else a node sends is dropped, so the fleet state —
# and the dashboard snapshot built from it — keeps one exact shape.
_METRIC_KEYS = (
    "ts", "cpu_load", "ram_pct", "disk_pct", "net_bps", "temp_c", "uptime_s",
)


_ADMIN_OP_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ADMIN_OPS_MAX = 64

# Root-channel Slice 1 (2026-12-30): the publisher mirrors the node's
# closed op vocabulary and named-probe shapes, so a malformed admin
# bundle fails HERE, at publish time — not at ten nodes. The
# vocabulary is the design's (SS2.2), including capture-framebuffer.
# Slice 3 (2026-12-30) implements it in-console (console 3.32) and
# adds the mirror rules below: a capture bundle is action-only (no
# file steps alongside it, no health_check -- its own result is the
# outcome), and build_capture_admin_plan() is the plan shape.
CAPTURE_MAX_BYTES = 1024 * 1024
CAPTURE_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def build_capture_admin_plan() -> dict[str, Any]:
    """The leg-3 capture plan (design SS3.3): an action-only
    node-admin bundle -- no files, one capture-framebuffer step,
    admin_id fb-capture-v1, requires console 3.32."""
    return {
        "kind": "node-admin",
        "admin_id": "fb-capture-v1",
        "steps": [{"op": "capture-framebuffer"}],
        "requires_console": "3.32",
        "files": [],
    }
_ADMIN_VOCABULARY = frozenset({
    "install-dropin", "install-unit", "set-flag", "enable-linger",
    "capture-framebuffer",
})
_ADMIN_STEP_KEYS = {
    "install-unit": {"op", "path"},
    "install-dropin": {"op", "path"},
    "set-flag": {"op", "path"},
    "enable-linger": {"op"},
    "capture-framebuffer": {"op"},
}
_HEALTH_PROBE_RE = re.compile(
    r"^(?:unit-active:[A-Za-z0-9_.@-]+"
    r"|listener:(?:\d{1,3}\.){3}\d{1,3}:\d{1,5}"
    r"|timedate-synced"
    r"|file-present:/[A-Za-z0-9_./-]+)$")
_CONSOLE_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")


def _validate_admin_publish(
    *,
    steps: list[dict[str, Any]] | None,
    admin_id: str | None,
    health_check: dict[str, Any] | None,
    expires_at: str | None,
    requires_console: str | None,
) -> None:
    """Publish-time mirror of the console's Slice 1 admin validation.
    Raises InvalidBundle on anything the node would refuse."""
    if steps is not None:
        for step in steps:
            op = step.get("op")
            if op not in _ADMIN_VOCABULARY:
                raise InvalidBundle("unknown admin op: %r" % (op,))
            extra = set(step) - _ADMIN_STEP_KEYS[op]
            if extra:
                raise InvalidBundle(
                    "step %s carries forbidden keys: %s"
                    % (op, ",".join(sorted(extra))))
        ops = [step.get("op") for step in steps]
        if "enable-linger" in ops and "install-unit" not in ops:
            raise InvalidBundle(
                "enable-linger requires an install-unit step")
        if "capture-framebuffer" in ops:
            # Slice 3 mirror (SS3.3): capture is an action op; the
            # only step that may accompany it is a set-flag carrying
            # its capture config file (the design's one allowed
            # file shape for a capture bundle).
            others = [o for o in ops if o != "capture-framebuffer"]
            if others not in ([], ["set-flag"]):
                raise InvalidBundle(
                    "capture-framebuffer may only accompany a "
                    "set-flag step")
            if health_check is not None:
                raise InvalidBundle(
                    "a capture-framebuffer bundle carries no "
                    "health_check (its own result is the outcome)")
        if admin_id is None:
            raise InvalidBundle("a node-admin bundle must carry admin_id")
    if health_check is not None:
        probe = health_check.get("probe")
        if not isinstance(probe, str) or not _HEALTH_PROBE_RE.fullmatch(probe):
            raise InvalidBundle(
                "health_check probe is not a named probe: %r" % (probe,))
        timeout = health_check.get("timeout_s", 60)
        if not isinstance(timeout, int) or isinstance(timeout, bool) \
                or timeout < 1 or timeout > 600:
            raise InvalidBundle("health_check timeout_s out of range")
    if expires_at is not None:
        import datetime

        candidate = expires_at.strip()
        if candidate.endswith("Z"):
            candidate = candidate[:-1] + "+00:00"
        try:
            datetime.datetime.fromisoformat(candidate)
        except ValueError:
            raise InvalidBundle(
                "expires_at must be an ISO-8601 timestamp") from None
    if requires_console is not None \
            and not _CONSOLE_VERSION_RE.fullmatch(requires_console):
        raise InvalidBundle("requires_console must be a version string")


def _clean_admin_ops(raw: Any) -> list[str] | None:
    """Whitelist + type-check a report's admin_ops list (root-channel
    Slice 0): the ops the node's console says it can accept. Returns
    None when the report carries no usable list at all (pre-Slice-0
    consoles); malformed entries are dropped individually, duplicates
    removed, order normalised by sorting."""
    if not isinstance(raw, list):
        return None
    out = sorted({
        item for item in raw[:_ADMIN_OPS_MAX]
        if isinstance(item, str) and _ADMIN_OP_RE.fullmatch(item)
    })
    return out


def _clean_metrics(raw: Any) -> dict[str, Any] | None:
    """Whitelist + type-check a report's metrics object.

    Returns None when the report carries no metrics object at all.
    Numeric fields accept ints/floats (never bools) and degrade to
    None individually; ts is kept only when it is a string."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in _METRIC_KEYS:
        value = raw.get(key)
        if key == "ts":
            out[key] = value if isinstance(value, str) else None
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            out[key] = None
        else:
            out[key] = value
    return out



# The hardware-inventory contract (BACKLOG #120): a report may carry
# a "hardware" object -- the node's PCI enumeration, sampled by the
# console (3.7+). Entries are stored only in one exact shape (sysfs
# address + 0x-prefixed hex fields), so the fleet state keeps one
# trustworthy inventory per node; anything else a node sends is
# dropped. The GPU subset is re-derived here from the class field
# rather than trusted from the report, so the stored "gpus" list can
# never disagree with the stored "pci" list.
_HARDWARE_MAX_DEVICES = 256
_PCI_ADDRESS_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$")
_PCI_HEX_RES = {
    "vendor": re.compile(r"^0x[0-9a-f]{4}$"),
    "device": re.compile(r"^0x[0-9a-f]{4}$"),
    "class": re.compile(r"^0x[0-9a-f]{6}$"),
}


def _clean_pci_entry(raw: Any) -> dict[str, str] | None:
    """One PCI entry in the stored shape, or None when malformed."""
    if not isinstance(raw, dict):
        return None
    address = raw.get("address")
    if not isinstance(address, str) or not _PCI_ADDRESS_RE.fullmatch(
        address.lower()
    ):
        return None
    entry = {"address": address.lower()}
    for key, pattern in _PCI_HEX_RES.items():
        value = raw.get(key)
        if not isinstance(value, str) or not pattern.fullmatch(value.lower()):
            return None
        entry[key] = value.lower()
    return entry


def _clean_hardware(raw: Any) -> dict[str, Any] | None:
    """Whitelist + type-check a report's hardware inventory.

    Returns None when the report carries no hardware object at all.
    Malformed entries are dropped individually; the GPU list is
    re-derived from the surviving entries' class fields."""
    if not isinstance(raw, dict):
        return None
    raw_pci = raw.get("pci")
    if not isinstance(raw_pci, list):
        return None
    devices = []
    for item in raw_pci[:_HARDWARE_MAX_DEVICES]:
        entry = _clean_pci_entry(item)
        if entry is not None:
            devices.append(entry)
    return {
        "pci": devices,
        "gpus": [d for d in devices if d["class"].startswith("0x03")],
    }


class FleetError(Exception):
    """Base class for fleet update channel errors."""


class FleetStateCorrupt(FleetError):
    """The fleet state file exists but its contents are corrupt.
    Never silently reset: the state is the fleet's version record."""


class FleetStatePermissionError(FleetError, PermissionError):
    """The fleet state file exists but cannot be read due to file
    permissions. This is an operator-access problem, not corruption:
    the contents were never read, so nothing can be said about them."""


class InvalidBundle(FleetError, ValueError):
    """A bundle offered to the publisher failed validation."""


def canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """The exact bytes that get signed: one canonical JSON encoding,
    produced identically by the publisher and checked by the node."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def sign_manifest(key_path: str | Path, canonical: bytes) -> str:
    """SSHSIG-armored signature over the canonical manifest bytes.

    Shells out to ssh-keygen (the fleet key is an OpenSSH Ed25519 key;
    the stdlib has no Ed25519). The key file is passed by path only —
    its contents are never read by this process, printed, or logged.
    """
    with tempfile.TemporaryDirectory() as tmp:
        msg = Path(tmp) / "manifest.json"
        msg.write_bytes(canonical)
        proc = subprocess.run(
            [
                "ssh-keygen", "-Y", "sign",
                "-f", str(key_path),
                "-n", SIGN_NAMESPACE,
                str(msg),
            ],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            raise FleetError(
                "ssh-keygen -Y sign failed: %s" % (proc.stderr.strip() or "unknown")
            )
        sig = Path(str(msg) + ".sig")
        if not sig.exists():
            raise FleetError("ssh-keygen -Y sign produced no signature file")
        return sig.read_text(encoding="utf-8")


def build_bundle(
    *,
    machine_id: str,
    version: str,
    files: list[tuple[str, str, Path]],
    key_path: str | Path,
    reboot_after_apply: bool = False,
    notes: str = "",
    console_version: str | None = None,
    kind: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    requires_console: str | None = None,
    admin_id: str | None = None,
    health_check: dict[str, Any] | None = None,
    expires_at: str | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Assemble + sign one bundle record (the shape the server serves).

    ``files`` is a list of (name, target_path, source_path): the name
    keys the bundle's file table, the target path is where the file
    lands on the node (the node re-checks it against its allowlist).
    """
    if not _MACHINE_ID_RE.fullmatch(machine_id or ""):
        raise InvalidBundle("machine_id must be 32 lowercase hex characters")
    if not _VERSION_RE.fullmatch(version or ""):
        raise InvalidBundle("version must be a short [A-Za-z0-9._-] token")
    entries: list[dict[str, Any]] = []
    blobs: dict[str, str] = {}
    for name, target, source in files:
        data = Path(source).read_bytes()
        entries.append(
            {
                "name": name,
                "path": target,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        )
        blobs[name] = base64.b64encode(data).decode("ascii")
    manifest: dict[str, Any] = {
        "version": version,
        "machine_id": machine_id,
        "created_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_fn())
        ),
        "reboot_after_apply": bool(reboot_after_apply),
        "files": entries,
        "notes": notes,
    }
    if console_version is not None:
        manifest["console_version"] = console_version
    # Root-channel Slice 0 (design 2026-12-29 SS2.1): the publisher
    # accepts and passes through the new optional manifest fields,
    # validated here so a bad admin bundle fails at publish time, not
    # at ten nodes. Slice 0 does NOT emit or apply node-admin bundles
    # in any run; this is pass-through plumbing only.
    if kind is not None:
        if kind not in ("files", "node-admin"):
            raise InvalidBundle("kind must be 'files' or 'node-admin'")
        if kind == "node-admin" and not steps:
            raise InvalidBundle("a node-admin bundle must carry steps")
        if kind == "files" and steps is not None:
            raise InvalidBundle("a files bundle must not carry steps")
        manifest["kind"] = kind
    elif steps is not None:
        raise InvalidBundle("steps require kind='node-admin'")
    if steps is not None:
        if not isinstance(steps, list) or any(
            not isinstance(step, dict)
            or not isinstance(step.get("op"), str)
            or not step.get("op")
            for step in steps
        ):
            raise InvalidBundle("steps must be a list of {op, ...} objects")
        manifest["steps"] = steps
    if requires_console is not None:
        if not isinstance(requires_console, str) or not requires_console:
            raise InvalidBundle("requires_console must be a version string")
        manifest["requires_console"] = requires_console
    if admin_id is not None:
        if not isinstance(admin_id, str) or not _ADMIN_OP_RE.fullmatch(admin_id):
            raise InvalidBundle("admin_id must be a short [a-z0-9_-] token")
        manifest["admin_id"] = admin_id
    if health_check is not None:
        if not isinstance(health_check, dict):
            raise InvalidBundle("health_check must be an object")
        manifest["health_check"] = health_check
    if expires_at is not None:
        if not isinstance(expires_at, str) or not expires_at:
            raise InvalidBundle("expires_at must be an ISO timestamp string")
        manifest["expires_at"] = expires_at
    if kind == "node-admin" or steps is not None \
            or health_check is not None or expires_at is not None:
        _validate_admin_publish(
            steps=steps, admin_id=admin_id, health_check=health_check,
            expires_at=expires_at, requires_console=requires_console)
    canonical = canonical_manifest_bytes(manifest)
    return {
        "manifest": manifest,
        "manifest_canonical": canonical.decode("utf-8"),
        "signature": sign_manifest(key_path, canonical),
        "files": blobs,
    }


class FleetStore:
    """Bundle files + node report state under one fleet directory.

    Bundles are written by the publisher CLI and only read here, per
    request, so publishing never needs a server restart. Reports are
    written by the server process alone (this class), with the same
    atomic-save discipline as the pairing store.
    """

    def __init__(
        self,
        root: str | Path,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._root = Path(root)
        self._bundles = self._root / "bundles"
        self._state_path = self._root / "state.json"
        self._now_fn = now_fn
        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._load_state()
        if self._backfill_first_seen():
            self._save_state()

    # -- identity index --------------------------------------------------

    @staticmethod
    def _derive_first_seen(node: dict[str, Any]) -> float | None:
        """The earliest server-receipt time recorded for a node: the
        minimum ``received_at`` across its history entries and its
        current entry, or None when nothing is recorded."""
        stamps = [
            entry.get("received_at")
            for entry in node.get("history", [])
        ]
        stamps.append(node.get("received_at"))
        known = [s for s in stamps if isinstance(s, (int, float))]
        return min(known) if known else None

    def _backfill_first_seen(self) -> bool:
        """Give every stored node a ``first_seen_at`` (identity-beacon
        migration for state written before the index existed): derived
        from the node's recorded history, never from report order of
        the moment. Returns True when any node changed. A node whose
        records carry no timestamp at all gets none here — its first
        report under the new code stamps it."""
        changed = False
        for node in self._state["nodes"].values():
            if node.get("first_seen_at") is None:
                derived = self._derive_first_seen(node)
                if derived is not None:
                    node["first_seen_at"] = derived
                    changed = True
        return changed

    def _index_map(self) -> dict[str, int]:
        """machine-id -> identity index: the 1-based rank by
        (first_seen_at, machine-id). The machine-id tie-break keeps
        the table deterministic even for same-instant first reports.
        Callers hold the lock."""
        def sort_key(mid: str) -> tuple[bool, float, str]:
            first = self._state["nodes"][mid].get("first_seen_at")
            return (first is None, float(first or 0.0), mid)

        ordered = sorted(self._state["nodes"], key=sort_key)
        return {mid: rank + 1 for rank, mid in enumerate(ordered)}

    # -- persistence ---------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"nodes": {}}
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except PermissionError as exc:
            raise FleetStatePermissionError(
                f"fleet state at {self._state_path} cannot be read: "
                f"permission denied: {exc}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise FleetStateCorrupt(
                f"fleet state at {self._state_path} is unreadable: {exc}"
            ) from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("nodes"), dict):
            raise FleetStateCorrupt(
                f"fleet state at {self._state_path} has an unexpected shape"
            )
        return raw

    def _save_state(self) -> None:
        text = json.dumps(self._state, indent=2, sort_keys=True)
        self._root.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_name(self._state_path.name + ".tmp")
        # State contents are whitelisted node reports (no secrets), so
        # group-read lets an operator read the view without the writer
        # account. No shared fleet group mechanism exists in the repo,
        # so 0640 owned by the writer is the slice. fchmod enforces it
        # regardless of umask or a pre-existing tmp file.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        os.fchmod(fd, 0o640)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, self._state_path)
        dir_fd = os.open(self._root, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    # -- bundles (read-only here; the publisher writes) -----------------

    def current_bundle(self, machine_id: str) -> dict[str, Any] | None:
        """The published bundle record for a node, or None. A bundle
        file that cannot be parsed is treated as absent (the publisher
        writes atomically, so this only happens on manual damage; the
        node would reject a malformed bundle anyway)."""
        if not _MACHINE_ID_RE.fullmatch(machine_id or ""):
            return None
        path = self._bundles / ("%s.json" % machine_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        manifest = raw.get("manifest")
        if not isinstance(manifest, dict):
            return None
        if manifest.get("machine_id") != machine_id:
            return None
        return raw

    def published_versions(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self._bundles.is_dir():
            for path in sorted(self._bundles.glob("*.json")):
                bundle = self.current_bundle(path.stem)
                if bundle is not None:
                    out[path.stem] = str(bundle["manifest"].get("version"))
        return out

    # -- reports ---------------------------------------------------------

    def record_report(self, machine_id: str, report: dict[str, Any]) -> dict[str, Any]:
        """Store one node report; returns the node's public view.

        The report is the node's own account of itself (console and
        bundle versions, last apply outcome, and — since console 3.3 —
        a metrics sample). It is informational — the segment is sealed
        and pairing's node routes follow the same unauthenticated
        posture (CONTRACT.md).

        Consoles report every poll cycle so the dashboard sees live
        metrics, but history is the fleet's VERSION record: an entry
        is appended only when the report's outcome fields (bundle
        version, last result, last detail) differ from what is
        stored, or the node is reporting for the first time. A
        metrics-only report refreshes the node's current entry —
        metrics included — without churning that record."""
        if not _MACHINE_ID_RE.fullmatch(machine_id or ""):
            raise InvalidBundle("machine_id must be 32 lowercase hex characters")
        metrics = _clean_metrics(report.get("metrics"))
        hardware = _clean_hardware(report.get("hardware"))
        admin_ops = _clean_admin_ops(report.get("admin_ops"))
        entry = {
            "machine_id": machine_id,
            "hostname": report.get("hostname"),
            "mac": report.get("mac"),
            "console_version": report.get("console_version"),
            "bundle_version": report.get("bundle_version"),
            "last_result": report.get("last_result"),
            "last_detail": report.get("last_detail"),
            "reported_at": report.get("at"),
            "received_at": self._now_fn(),
        }
        with self._lock:
            node = self._state["nodes"].get(machine_id, {})
            if metrics is None:
                # A report with no metrics (pre-3.3 consoles, apply
                # reports) must not erase the last known sample.
                metrics = node.get("metrics")
            entry["metrics"] = metrics
            if hardware is None:
                # Same rule as metrics: a report with no hardware
                # (pre-3.7 consoles) must not erase the last known
                # inventory.
                hardware = node.get("hardware")
            entry["hardware"] = hardware
            if admin_ops is None:
                # Same rule: a report with no admin_ops (pre-Slice-0
                # consoles) must not erase the last known capability.
                admin_ops = node.get("admin_ops")
            entry["admin_ops"] = admin_ops
            # The identity index anchor: stamped on the node's first
            # report (or derived once from its recorded history) and
            # never rewritten by later reports.
            first_seen = node.get("first_seen_at")
            if first_seen is None:
                first_seen = self._derive_first_seen(node)
            entry["first_seen_at"] = (
                first_seen if first_seen is not None else entry["received_at"]
            )
            outcome_changed = not node or any(
                entry[key] != node.get(key)
                for key in ("bundle_version", "last_result", "last_detail")
            )
            history = list(node.get("history", []))
            if outcome_changed:
                history.append(entry)
            node.update(entry)
            node["history"] = history[-_MAX_REPORT_HISTORY:]
            self._state["nodes"][machine_id] = node
            self._save_state()
            return self._public_node(node, self._index_map()[machine_id])

    @staticmethod
    def _public_node(
        node: dict[str, Any], index: int | None = None
    ) -> dict[str, Any]:
        view = {
            key: node.get(key)
            for key in (
                "machine_id", "hostname", "mac", "console_version",
                "bundle_version", "last_result", "last_detail",
                "reported_at", "received_at", "metrics", "hardware",
                "admin_ops", "first_seen_at",
            )
        }
        view["index"] = index
        return view

    def fleet_view(self) -> dict[str, Any]:
        with self._lock:
            indexes = self._index_map()
            nodes = [
                self._public_node(self._state["nodes"][mid], indexes[mid])
                for mid in sorted(self._state["nodes"])
            ]
        return {"nodes": nodes, "published": self.published_versions()}

    # -- captures (root-channel Slice 3, design SS3.3) ------------------

    def store_capture(
        self, machine_id: str, version: str, data: bytes
    ) -> dict[str, Any]:
        """Store one framebuffer capture PNG under
        captures/<machine_id>-<version>.png. Captures are node
        screen contents (they can show a pairing code): the dir is
        0700, the file 0600, and captures NEVER enter state.json or
        the fleet view -- there is no read route for them."""
        if not _MACHINE_ID_RE.fullmatch(machine_id or ""):
            raise InvalidBundle(
                "machine_id must be 32 lowercase hex characters")
        if not _VERSION_RE.fullmatch(version or ""):
            raise InvalidBundle("version must be a short token")
        if not isinstance(data, (bytes, bytearray)) \
                or not bytes(data).startswith(CAPTURE_PNG_SIGNATURE):
            raise InvalidBundle("capture is not a PNG")
        if len(data) > CAPTURE_MAX_BYTES:
            raise InvalidBundle("capture exceeds the 1 MiB cap")
        captures = self._root / "captures"
        captures.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(captures, 0o700)
        except OSError:
            pass
        name = "%s-%s.png" % (machine_id, version)
        dest = captures / name
        tmp = dest.with_name(dest.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(bytes(data))
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, dest)
        return {"name": name, "size": len(data),
                "sha256": hashlib.sha256(bytes(data)).hexdigest()}

    # -- gossip key material -------------------------------------------

    def gossip_material(self) -> dict[str, Any]:
        """The fleet gossip group key, issued to nodes in the report
        response (GOSSIP.md, "Key material"). Generated once and
        persisted at ``gossip-key.json`` in the fleet directory,
        mode 0600 — unlike the fleet state file (0640, whitelisted
        reports, no secrets by design), this file is a live secret
        and is stored like one. Rotation is an operator act: replace
        the file with a fresh key at epoch + 1; nodes converge within
        one report cycle and verifiers accept the previous epoch
        during the overlap (GOSSIP.md)."""
        with self._lock:
            cached = getattr(self, "_gossip_cache", None)
            if cached is not None:
                return dict(cached)
            path = self._root / "gossip-key.json"
            data: Any = None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if not (isinstance(data, dict)
                    and isinstance(data.get("key"), str)
                    and data["key"]
                    and isinstance(data.get("epoch"), int)):
                data = {"epoch": 1, "key": secrets.token_hex(32)}
                self._root.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.fchmod(fd, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps(data, sort_keys=True))
                        fh.flush()
                        os.fsync(fh.fileno())
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
                os.replace(tmp, path)
            self._gossip_cache = {"epoch": data["epoch"], "key": data["key"]}
            return dict(self._gossip_cache)


# ----------------------------------------------------------------------
# Publisher CLI (control side only): python -m freetalon.pairing.updates
# ----------------------------------------------------------------------

def _probe_console_version(source: Path) -> str | None:
    """Run a candidate console file's --version probe, sandboxed, and
    return what it reports. The node runs the identical probe against
    the staged file before swapping, and compares against the value
    recorded in the manifest."""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env["FREETALON_ETC"] = str(Path(tmp) / "etc")
        env["FREETALON_VAR"] = str(Path(tmp) / "var")
        env["FREETALON_APPLY"] = "0"
        proc = subprocess.run(
            [sys.executable, str(source), "--version"],
            capture_output=True, text=True, timeout=30, env=env,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None


def _publish(args: argparse.Namespace) -> int:
    files: list[tuple[str, str, Path]] = []
    console_version: str | None = None
    for spec in args.file:
        parts = spec.split("=", 2)
        if len(parts) != 3:
            raise InvalidBundle(
                "--file must be NAME=TARGET_PATH=SOURCE_PATH, got %r" % spec
            )
        name, target, source = parts
        files.append((name, target, Path(source)))
        if target.endswith("node_console.py"):
            console_version = _probe_console_version(Path(source))
            if console_version is None:
                raise InvalidBundle(
                    "console probe failed for %s (--version did not answer)"
                    % source
                )
    steps = None
    if getattr(args, "steps", None):
        steps = json.loads(Path(args.steps).read_text(encoding="utf-8"))
    health_check = None
    if getattr(args, "health_check", None):
        # spec form is probe[:timeout_s]; probe itself may contain
        # colons (listener:addr:port) -- the timeout, when present,
        # is a trailing :<digits> segment. Split it only when the
        # remaining candidate is itself a valid named probe: that
        # admits colon-less probes (timedate-synced:300) and keeps a
        # bare listener:addr:port from losing its port as a timeout.
        health_check = {"probe": args.health_check}
        parts = args.health_check.rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit() \
                and _HEALTH_PROBE_RE.fullmatch(parts[0]):
            health_check = {"probe": parts[0],
                            "timeout_s": int(parts[1])}
    bundle = build_bundle(
        machine_id=args.machine_id,
        version=args.version,
        files=files,
        key_path=args.key,
        reboot_after_apply=args.reboot,
        notes=args.notes or "",
        console_version=console_version,
        kind=getattr(args, "kind", None),
        steps=steps,
        admin_id=getattr(args, "admin_id", None),
        health_check=health_check,
        expires_at=getattr(args, "expires", None),
        requires_console=getattr(args, "requires_console", None),
    )
    root = Path(args.fleet_dir)
    bundles = root / "bundles"
    bundles.mkdir(parents=True, exist_ok=True)
    dest = bundles / ("%s.json" % args.machine_id)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(bundle, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    print(
        "published bundle %s for %s (%d files, reboot=%s) -> %s"
        % (args.version, args.machine_id, len(files), args.reboot, dest)
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    store = FleetStore(args.fleet_dir)
    print(json.dumps(store.fleet_view(), indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FreeTalon fleet update channel — publisher + state viewer"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    pub = sub.add_parser("publish", help="build, sign and publish one bundle")
    pub.add_argument("--fleet-dir", required=True)
    pub.add_argument("--key", required=True, help="path to the fleet private key")
    pub.add_argument("--machine-id", required=True)
    pub.add_argument("--version", required=True)
    pub.add_argument("--reboot", action="store_true",
                     help="flag the bundle reboot-after-apply")
    pub.add_argument("--notes", default="")
    pub.add_argument(
        "--file", action="append", default=[],
        metavar="NAME=TARGET=SOURCE",
        help="one payload file; repeat per file (an action-only "
             "capture-framebuffer bundle carries none)",
    )
    pub.add_argument("--kind", default=None,
                     help="'files' or 'node-admin' (Slice 3 CLI)")
    pub.add_argument("--steps", default=None,
                     help="path to a JSON file with the steps list")
    pub.add_argument("--admin-id", default=None)
    pub.add_argument("--health-check", default=None,
                     help="named probe, optionally :<timeout_s>")
    pub.add_argument("--expires", default=None)
    pub.add_argument("--requires-console", default=None)
    pub.set_defaults(func=_publish)
    show = sub.add_parser("show", help="print published bundles + node reports")
    show.add_argument("--fleet-dir", required=True)
    show.set_defaults(func=_show)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FleetError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
