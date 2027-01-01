"""Peer-equal cluster control plane primitives (option B, slice 3).

Builds on ``freetalon.fleet.cluster_config`` (quorum reads/writes + HTTP
replica transport) to add the operational control-plane primitives needed
for Proxmox-style stock-Ubuntu fleet management with no single master:

1. **Cluster health & quorum inspection (`inspect_cluster`, `ClusterStatus`):**
   Any member can probe all peers and report reachability, replica versions,
   in-sync vs. stale vs. unreachable members, quorum status, and split-brain
   conflicts without throwing on sub-quorum.
2. **Optimistic Compare-And-Swap (`compare_and_swap`):**
   Prevents silent lost updates when two members coordinate concurrent writes
   by verifying ``expected_version`` before committing.
3. **Replicated membership table helpers (`add_member_config`,
   `remove_member_config`):**
   Deterministic pure helpers managing ``data["cluster_members"]`` while
   enforcing the ``>= 3`` quorum floor (never allowing a 2-member split-brain
   configuration to be committed).
4. **Background anti-entropy convergence (`AntiEntropyLoop`):**
   Lightweight daemon loop any member can run to automatically converge
   stale/restarted peers once quorum is present.
5. **Runnable CLI (`python3 -m freetalon.fleet.cluster_control`):**
   Peer-equal ``status | read | write | sync`` commands with optional HMAC
   auth (``--auth-secret-env`` / ``--auth-secret-file``) and JSON/Markdown
   output.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

from freetalon.fleet.cluster_config import (
    ConflictError,
    HttpPeerTransport,
    QuorumCluster,
    QuorumError,
    Replica,
)
from freetalon.fleet.cluster_member import load_auth_secret

MEMBERS_CONFIG_KEY = "cluster_members"
MIN_QUORUM_MEMBERS = 3


@dataclass(frozen=True)
class MemberHealth:
    """Point-in-time probe result for one cluster member."""

    member: str
    reachable: bool
    version: int | None
    writer: str | None
    checksum: str | None
    stale: bool
    latency_ms: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "member": self.member,
            "reachable": self.reachable,
            "version": self.version,
            "writer": self.writer,
            "checksum": self.checksum,
            "stale": self.stale,
            "latency_ms": round(self.latency_ms, 3),
            "error": self.error,
        }


@dataclass(frozen=True)
class ClusterStatus:
    """Peer-equal quorum and replication snapshot produced by any member."""

    self_id: str
    total_members: int
    quorum_required: int
    reachable_count: int
    has_quorum: bool
    highest_version: int
    highest_writer: str
    highest_checksum: str
    in_sync_members: tuple[str, ...]
    stale_members: tuple[str, ...]
    unreachable_members: tuple[str, ...]
    conflict_error: str | None
    members: tuple[MemberHealth, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "self_id": self.self_id,
            "total_members": self.total_members,
            "quorum_required": self.quorum_required,
            "reachable_count": self.reachable_count,
            "has_quorum": self.has_quorum,
            "highest_version": self.highest_version,
            "highest_writer": self.highest_writer,
            "highest_checksum": self.highest_checksum,
            "in_sync_members": list(self.in_sync_members),
            "stale_members": list(self.stale_members),
            "unreachable_members": list(self.unreachable_members),
            "conflict_error": self.conflict_error,
            "members": [m.to_dict() for m in self.members],
        }

    def to_markdown(self) -> str:
        quorum_badge = "QUORUM" if self.has_quorum else "NO QUORUM"
        lines = [
            f"# Cluster Status ({quorum_badge})",
            f"- Coordinator: `{self.self_id}`",
            f"- Reachable: `{self.reachable_count}/{self.total_members}` (quorum `{self.quorum_required}`)",
            f"- Highest version: `v{self.highest_version}` (writer: `{self.highest_writer or 'none'}`)",
        ]
        if self.conflict_error:
            lines.append(f"- Conflict: **{self.conflict_error}**")
        lines.extend(
            [
                "",
                "| Member | Reachable | Version | Stale | Latency (ms) | Error |",
                "|---|---:|---:|---:|---:|---|",
            ]
        )
        for m in self.members:
            ver = f"v{m.version}" if m.version is not None else "-"
            lines.append(
                f"| `{m.member}` | {'yes' if m.reachable else 'no'} | {ver} | "
                f"{'yes' if m.stale else 'no'} | {m.latency_ms:.1f} | {m.error or ''} |"
            )
        return "\n".join(lines) + "\n"


def inspect_cluster(cluster: QuorumCluster) -> ClusterStatus:
    """Probe every member once and build a full ClusterStatus snapshot.

    Never raises ``QuorumError`` or ``ConflictError``: sub-quorum and
    split-brain conflicts are surfaced explicitly in ``has_quorum`` and
    ``conflict_error`` so operators and UIs always get a complete view.
    """
    probed: list[tuple[str, bool, Replica | None, float, str | None]] = []
    found: dict[str, Replica] = {}
    for member in cluster.members:
        t0 = time.monotonic()
        try:
            replica = cluster.transport.fetch(member)
            latency_ms = (time.monotonic() - t0) * 1000.0
            eff = replica if replica is not None else Replica.empty()
            found[member] = eff
            probed.append((member, True, eff, latency_ms, None))
        except (OSError, ConflictError) as exc:
            latency_ms = (time.monotonic() - t0) * 1000.0
            probed.append((member, False, None, latency_ms, str(exc)))

    conflict_error: str | None = None
    highest = Replica.empty()
    if found:
        try:
            highest = QuorumCluster._newest(found)
        except ConflictError as exc:
            conflict_error = str(exc)
            highest = max(found.values(), key=lambda r: r.version)

    in_sync: list[str] = []
    stale: list[str] = []
    unreachable: list[str] = []
    health_rows: list[MemberHealth] = []

    for member, reachable, replica, latency_ms, err in probed:
        if not reachable or replica is None:
            unreachable.append(member)
            health_rows.append(
                MemberHealth(
                    member=member,
                    reachable=False,
                    version=None,
                    writer=None,
                    checksum=None,
                    stale=False,
                    latency_ms=latency_ms,
                    error=err,
                )
            )
        else:
            is_stale = replica.version < highest.version
            if is_stale:
                stale.append(member)
            else:
                in_sync.append(member)
            health_rows.append(
                MemberHealth(
                    member=member,
                    reachable=True,
                    version=replica.version,
                    writer=replica.writer,
                    checksum=replica.checksum,
                    stale=is_stale,
                    latency_ms=latency_ms,
                    error=None,
                )
            )

    return ClusterStatus(
        self_id=cluster.self_id,
        total_members=len(cluster.members),
        quorum_required=cluster.quorum,
        reachable_count=len(found),
        has_quorum=len(found) >= cluster.quorum and conflict_error is None,
        highest_version=highest.version,
        highest_writer=highest.writer,
        highest_checksum=highest.checksum,
        in_sync_members=tuple(in_sync),
        stale_members=tuple(stale),
        unreachable_members=tuple(unreachable),
        conflict_error=conflict_error,
        members=tuple(health_rows),
    )


def compare_and_swap(
    cluster: QuorumCluster,
    expected_version: int,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
) -> Replica:
    """Optimistically update cluster config only if current version matches.

    Raises ``ConflictError`` if another member already committed a newer
    version, preventing silent lost updates across peer-equal coordinators.
    """
    current = cluster.read()
    if current.version != expected_version:
        raise ConflictError(
            f"compare_and_swap rejected: expected version {expected_version}, "
            f"but quorum is at version {current.version} (writer {current.writer!r})"
        )
    new_data = updater(copy.deepcopy(current.data))
    if not isinstance(new_data, dict):
        raise ValueError("updater must return a dict")
    return cluster.write(new_data)


def _validate_endpoint_url(endpoint: str) -> str:
    parsed = urllib.parse.urlparse(endpoint.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"member endpoint must be an http(s) URL with host:port, got {endpoint!r}"
        )
    return endpoint.strip().rstrip("/")


def add_member_config(
    data: dict[str, Any],
    member_id: str,
    endpoint: str,
    *,
    role: str = "member",
    now: float | None = None,
) -> dict[str, Any]:
    """Return a new config dict with ``member_id`` added to ``cluster_members``."""
    mid = member_id.strip()
    if not mid:
        raise ValueError("member_id must be non-empty")
    clean_ep = _validate_endpoint_url(endpoint)
    out = copy.deepcopy(data)
    table = dict(out.get(MEMBERS_CONFIG_KEY) or {})
    if mid in table:
        raise ValueError(f"member {mid!r} already exists in {MEMBERS_CONFIG_KEY}")
    table[mid] = {
        "endpoint": clean_ep,
        "role": role.strip() or "member",
        "added_at": float(time.time() if now is None else now),
    }
    out[MEMBERS_CONFIG_KEY] = table
    return out


def remove_member_config(
    data: dict[str, Any],
    member_id: str,
) -> dict[str, Any]:
    """Return a new config dict with ``member_id`` removed, enforcing >= 3 quorum floor."""
    mid = member_id.strip()
    out = copy.deepcopy(data)
    table = dict(out.get(MEMBERS_CONFIG_KEY) or {})
    if mid not in table:
        raise ValueError(f"member {mid!r} is not in {MEMBERS_CONFIG_KEY}")
    if len(table) - 1 < MIN_QUORUM_MEMBERS:
        raise QuorumError(
            f"cannot remove {mid!r}: remaining members ({len(table) - 1}) "
            f"would fall below minimum quorum size ({MIN_QUORUM_MEMBERS})"
        )
    del table[mid]
    out[MEMBERS_CONFIG_KEY] = table
    return out


class AntiEntropyLoop:
    """Background anti-entropy daemon that periodically calls ``cluster.sync()``.

    Any member can run this loop independently (no master election required).
    Sub-quorum or transient errors are captured rather than crashing the thread.
    """

    def __init__(
        self,
        cluster: QuorumCluster,
        *,
        interval_s: float = 30.0,
        on_sync: Callable[[int, Exception | None], None] | None = None,
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be positive")
        self.cluster = cluster
        self.interval_s = float(interval_s)
        self.on_sync = on_sync
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.cycles = 0
        self.total_updated = 0
        self.last_error: str | None = None

    def run_once(self) -> int:
        """Execute a single anti-entropy sync cycle."""
        self.cycles += 1
        try:
            updated = self.cluster.sync()
            self.total_updated += updated
            self.last_error = None
            if self.on_sync is not None:
                self.on_sync(updated, None)
            return updated
        except Exception as exc:
            self.last_error = str(exc)
            if self.on_sync is not None:
                self.on_sync(0, exc)
            return 0

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"cluster-anti-entropy-{self.cluster.self_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None


def parse_member_endpoints(specs: list[str]) -> dict[str, str]:
    """Parse ``member_id=http://host:port`` CLI arguments into an endpoints dict."""
    endpoints: dict[str, str] = {}
    for spec in specs:
        if "=" not in spec:
            raise ValueError(f"invalid --member spec {spec!r}; expected id=url")
        mid, url = spec.split("=", 1)
        mid = mid.strip()
        if not mid:
            raise ValueError(f"empty member id in {spec!r}")
        endpoints[mid] = _validate_endpoint_url(url)
    return endpoints


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FreeTalon peer-equal cluster control CLI (option B, slice 3)."
    )
    parser.add_argument(
        "--member",
        action="append",
        required=True,
        help="Cluster member as id=http://host:port (repeat at least 3 times).",
    )
    parser.add_argument("--self-id", required=True, help="This node's member id.")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--auth-secret-env", default=None)
    parser.add_argument("--auth-secret-file", default=None)
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="Inspect quorum and replica health across members.")
    sub.add_parser("read", help="Perform a quorum read of the current cluster config.")
    p_write = sub.add_parser("write", help="Perform a quorum write (or CAS write).")
    p_write.add_argument("--data-json", required=True, help="JSON object payload.")
    p_write.add_argument(
        "--expected-version",
        type=int,
        default=None,
        help="Optional optimistic CAS expected version.",
    )
    sub.add_parser("sync", help="Run one anti-entropy convergence pass.")

    args = parser.parse_args(argv)
    endpoints = parse_member_endpoints(args.member)
    auth_secret = load_auth_secret(
        secret_env=args.auth_secret_env,
        secret_file=args.auth_secret_file,
    )
    transport = HttpPeerTransport(
        endpoints,
        timeout=args.timeout,
        auth_secret=auth_secret,
    )
    cluster = QuorumCluster(list(endpoints.keys()), args.self_id, transport)

    if args.cmd == "status":
        status = inspect_cluster(cluster)
        if args.format == "markdown":
            sys.stdout.write(status.to_markdown())
        else:
            sys.stdout.write(json.dumps(status.to_dict(), sort_keys=True, indent=2) + "\n")
        return 0 if status.has_quorum else 1

    if args.cmd == "read":
        replica = cluster.read()
        sys.stdout.write(replica.to_json() + "\n")
        return 0

    if args.cmd == "write":
        payload = json.loads(args.data_json)
        if not isinstance(payload, dict):
            raise ValueError("--data-json must decode to a JSON object")
        if args.expected_version is not None:
            replica = compare_and_swap(
                cluster, args.expected_version, lambda _cur: payload
            )
        else:
            replica = cluster.write(payload)
        sys.stdout.write(replica.to_json() + "\n")
        return 0

    if args.cmd == "sync":
        updated = cluster.sync()
        sys.stdout.write(json.dumps({"updated": updated}) + "\n")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
