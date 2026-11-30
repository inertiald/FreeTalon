"""Replicated cluster config with majority-quorum writes (option B, slice 1).

Cluster control option B is the Proxmox PATTERN on stock Ubuntu: quorum,
replicated config, management on every node, no single-master control
plane. This module is the first build slice: a tiny versioned JSON
replica of the cluster config, replicated across members behind a
pluggable transport, with reads and writes gated on a majority quorum.

Honest scope: this proves the pattern's three properties — any member
can coordinate a write, writes are refused below quorum, and stale
members converge via anti-entropy sync. It is NOT production consensus:
slice 1 ships in-memory and per-member-directory transports only. A
later slice swaps the transport for Corosync votequorum membership or
an etcd-class store behind this same read/write contract.

Replica locations are caller-supplied (bolt-on, user-configured);
nothing here references a fixed witness machine or any operator
workspace. Writes are gated by FREETALON_CLUSTER_CONFIG_ENABLED
(default OFF); reads are always allowed.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

FLAG_ENV = "FREETALON_CLUSTER_CONFIG_ENABLED"
REPLICA_FILENAME = "cluster-config.json"


def cluster_config_enabled() -> bool:
    """True only when the slice-1 write path is explicitly enabled."""
    return os.environ.get(FLAG_ENV, "0").strip() == "1"


class ClusterConfigError(Exception):
    """Base error for cluster-config failures."""


class QuorumError(ClusterConfigError):
    """Raised when a majority of members cannot be reached/agree."""


class ConflictError(ClusterConfigError):
    """Raised when same-version replicas disagree on content."""


class DisabledError(ClusterConfigError):
    """Raised when a write is attempted with the feature flag OFF."""


def _canonical(version: int, writer: str, data: dict) -> str:
    return json.dumps(
        {"version": version, "writer": writer, "data": data},
        sort_keys=True,
        separators=(",", ":"),
    )


def _checksum(version: int, writer: str, data: dict) -> str:
    return hashlib.sha256(_canonical(version, writer, data).encode()).hexdigest()


@dataclass(frozen=True)
class Replica:
    """One member's copy of the cluster config."""

    version: int
    writer: str
    updated_at: float
    data: dict = field(default_factory=dict)

    @property
    def checksum(self) -> str:
        return _checksum(self.version, self.writer, self.data)

    def to_json(self) -> str:
        payload = {
            "version": self.version,
            "writer": self.writer,
            "updated_at": self.updated_at,
            "data": self.data,
            "checksum": self.checksum,
        }
        return json.dumps(payload, sort_keys=True, indent=1)

    @classmethod
    def from_json(cls, text: str) -> "Replica":
        payload = json.loads(text)
        replica = cls(
            version=int(payload["version"]),
            writer=str(payload["writer"]),
            updated_at=float(payload["updated_at"]),
            data=dict(payload["data"]),
        )
        if payload.get("checksum") != replica.checksum:
            raise ConflictError(
                f"checksum mismatch on replica v{replica.version} "
                f"from {replica.writer!r}: stored data was altered"
            )
        return replica

    @classmethod
    def empty(cls) -> "Replica":
        return cls(version=0, writer="", updated_at=0.0, data={})


class PeerTransport(Protocol):
    """How one member's replica is reached. Slice-1 seam for later
    Corosync/etcd/network transports."""

    def fetch(self, member: str) -> Replica | None:
        """Return the member's replica, None if reachable-but-absent.

        Raises OSError (e.g. ConnectionError) when the member is
        unreachable, so quorum accounting can tell "down" from "empty".
        """
        ...

    def push(self, member: str, replica: Replica) -> bool:
        """Store the replica on the member; True on acknowledgement."""
        ...


class InMemoryTransport:
    """Transport over a dict of member -> Replica (tests, demos)."""

    def __init__(self) -> None:
        self.store: dict[str, Replica] = {}
        self.down: set[str] = set()

    def fetch(self, member: str) -> Replica | None:
        if member in self.down:
            raise ConnectionError(f"member {member} is down")
        return self.store.get(member)

    def push(self, member: str, replica: Replica) -> bool:
        if member in self.down:
            return False
        self.store[member] = replica
        return True


class DirectoryTransport:
    """Transport where each member owns a directory holding one replica
    file. Runs the full three-replica flow end-to-end on one host; a
    member whose directory is missing is treated as unreachable."""

    def __init__(self, roots: dict[str, Path]) -> None:
        self.roots = {name: Path(root) for name, root in roots.items()}

    def _path(self, member: str) -> Path:
        return self.roots[member] / REPLICA_FILENAME

    def fetch(self, member: str) -> Replica | None:
        path = self._path(member)
        if not path.parent.is_dir():
            raise ConnectionError(f"member {member} directory unreachable")
        if not path.is_file():
            return None
        return Replica.from_json(path.read_text())

    def push(self, member: str, replica: Replica) -> bool:
        path = self._path(member)
        if not path.parent.is_dir():
            return False
        tmp = path.with_suffix(".tmp")
        tmp.write_text(replica.to_json())
        tmp.replace(path)
        return True


class QuorumCluster:
    """Quorum-gated replicated config, coordinatable from ANY member.

    There is no leader and no master: the coordinator is whichever
    member the caller runs this object on (``self_id``), used only as
    the write's ``writer`` stamp. Every member reaches the same state.
    """

    def __init__(
        self,
        members: list[str],
        self_id: str,
        transport: PeerTransport,
    ) -> None:
        if self_id not in members:
            raise ValueError("self_id must be one of members")
        if len(members) < 3:
            raise ValueError(
                "a quorum cluster needs at least 3 members; "
                "a 2-member set formalises the outage it prevents"
            )
        self.members = list(members)
        self.self_id = self_id
        self.transport = transport

    @property
    def quorum(self) -> int:
        return len(self.members) // 2 + 1

    def _collect(self) -> dict[str, Replica]:
        """Fetch every reachable member's replica (absent = empty v0).

        Only reachable members appear in the result, so its length is
        the quorum count; a reachable member with no replica yet counts
        as holding the empty v0 replica.
        """
        found: dict[str, Replica] = {}
        for member in self.members:
            try:
                replica = self.transport.fetch(member)
            except (OSError, ConflictError):
                continue
            found[member] = replica if replica is not None else Replica.empty()
        return found

    def _require_quorum(self, found: dict[str, Replica], op: str) -> None:
        if len(found) < self.quorum:
            raise QuorumError(
                f"{op} refused: {len(found)}/{len(self.members)} members "
                f"reachable, quorum is {self.quorum}"
            )

    @staticmethod
    def _newest(found: dict[str, Replica]) -> Replica:
        newest = Replica.empty()
        for replica in found.values():
            if replica.version > newest.version:
                newest = replica
            elif (
                replica.version == newest.version
                and replica.version > 0
                and replica.checksum != newest.checksum
            ):
                raise ConflictError(
                    f"version {replica.version} exists with two different "
                    f"contents (writers {newest.writer!r} and "
                    f"{replica.writer!r}); refusing to pick one"
                )
        return newest

    def read(self) -> Replica:
        """Quorum read: majority reachable, highest version wins."""
        found = self._collect()
        self._require_quorum(found, "read")
        return self._newest(found)

    def write(self, data: dict) -> Replica:
        """Quorum write coordinated by this member.

        Refused when the feature flag is OFF, and refused below quorum
        both before version assignment and on acknowledgements.
        """
        if not cluster_config_enabled():
            raise DisabledError(
                f"cluster-config writes are disabled; set {FLAG_ENV}=1 "
                "to enable the slice-1 write path"
            )
        found = self._collect()
        self._require_quorum(found, "write")
        current = self._newest(found)
        replica = Replica(
            version=current.version + 1,
            writer=self.self_id,
            updated_at=time.time(),
            data=dict(data),
        )
        acks = 0
        for member in self.members:
            try:
                if self.transport.push(member, replica):
                    acks += 1
            except OSError:
                continue
        if acks < self.quorum:
            raise QuorumError(
                f"write of v{replica.version} reached only {acks}/"
                f"{len(self.members)} members, quorum is {self.quorum}; "
                "the partial write is not committed until a quorum "
                "read/sync confirms it"
            )
        return replica

    def sync(self) -> int:
        """Anti-entropy: push the newest replica to stale members.

        Returns the number of members brought up to date. Majority
        gated like a read; a no-op (0) when everyone already agrees.
        """
        found = self._collect()
        self._require_quorum(found, "sync")
        newest = self._newest(found)
        updated = 0
        for member, replica in found.items():
            if replica.version < newest.version:
                try:
                    if self.transport.push(member, newest):
                        updated += 1
                except OSError:
                    continue
        return updated
