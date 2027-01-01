"""Replicated cluster config with majority-quorum writes (option B, slice 1).

Cluster control option B is the Proxmox PATTERN on stock Ubuntu: quorum,
replicated config, management on every node, no single-master control
plane. This module is the first build slice: a tiny versioned JSON
replica of the cluster config, replicated across members behind a
pluggable transport, with reads and writes gated on a majority quorum.

Honest scope: this proves the pattern's three properties — any member
can coordinate a write, writes are refused below quorum, and stale
members converge via anti-entropy sync. It is NOT production consensus:
slice 1 shipped in-memory and per-member-directory transports;
slice 2 adds a real stdlib-HTTP network transport plus a member
replica server behind this same contract. Corosync votequorum
membership or an etcd-class store remain possible later swaps.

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


# ---------------------------------------------------------------------------
# Slice 2: real network transport (stdlib HTTP) + member replica server.
#
# The design note for slice 1 left the real transport mechanism open,
# naming HTTP/SSH as candidates. HTTP over the fleet LAN is the simplest
# real transport consistent with the PeerTransport contract: stdlib only,
# no new services to install (each member runs this module's small
# replica server), no new credentials. Replica servers are unauthenticated
# and must only listen on the trusted fleet segment; TLS/auth remain
# deferred exactly as slice 1 left them.
# ---------------------------------------------------------------------------
import hmac
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPLICA_PATH = "/replica"
HEALTH_PATH = "/health"
AUTH_TIMESTAMP_HEADER = "X-FreeTalon-Timestamp"
AUTH_SIGNATURE_HEADER = "X-FreeTalon-Signature"
DEFAULT_MAX_CLOCK_SKEW_S = 60.0


def sign_replica_request(
    secret: str,
    method: str,
    path: str,
    timestamp: str,
    body: bytes = b"",
) -> str:
    """Compute hex HMAC-SHA256 signature for an inter-member HTTP request."""
    prefix = f"{method.upper()}\n{path}\n{timestamp}\n".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), prefix + body, hashlib.sha256).hexdigest()


def verify_replica_request(
    secret: str,
    method: str,
    path: str,
    timestamp_header: str | None,
    signature_header: str | None,
    body: bytes = b"",
    *,
    now: float | None = None,
    max_clock_skew_s: float = DEFAULT_MAX_CLOCK_SKEW_S,
) -> bool:
    """Verify HMAC-SHA256 signature and anti-replay timestamp window."""
    if not timestamp_header or not signature_header:
        return False
    try:
        ts_val = float(timestamp_header.strip())
    except ValueError:
        return False
    current = time.time() if now is None else float(now)
    if abs(current - ts_val) > max_clock_skew_s:
        return False
    expected = sign_replica_request(
        secret, method, path, timestamp_header.strip(), body
    )
    return hmac.compare_digest(expected, signature_header.strip())


class ReplicaStore:
    """Thread-safe holder for one member's replica, optionally persisted
    to a state file so a restarted member keeps what it already held."""

    def __init__(self, state_file: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_file = Path(state_file) if state_file else None
        self._replica: Replica | None = None
        if self._state_file and self._state_file.is_file():
            self._replica = Replica.from_json(self._state_file.read_text())

    def get(self) -> Replica | None:
        with self._lock:
            return self._replica

    def put(self, replica: Replica) -> None:
        with self._lock:
            if self._replica is not None and replica.version < self._replica.version:
                return
            self._replica = replica
            if self._state_file is not None:
                self._state_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._state_file.with_suffix(".tmp")
                tmp.write_text(replica.to_json())
                tmp.replace(self._state_file)


def make_replica_handler(
    store: ReplicaStore,
    *,
    auth_secret: str | None = None,
    max_clock_skew_s: float = DEFAULT_MAX_CLOCK_SKEW_S,
):
    """Build a request handler class serving one member's replica.

    When ``auth_secret`` is set (slice 3), ``/replica`` GET and PUT requests
    must carry valid ``X-FreeTalon-Timestamp`` and ``X-FreeTalon-Signature``
    HMAC-SHA256 headers within ``max_clock_skew_s``; ``/health`` stays open
    for liveness checks.
    """

    class ReplicaHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # keep member logs clean
            pass

        def _check_auth(self, method: str, body: bytes = b"") -> bool:
            if not auth_secret:
                return True
            ok = verify_replica_request(
                auth_secret,
                method,
                self.path,
                self.headers.get(AUTH_TIMESTAMP_HEADER),
                self.headers.get(AUTH_SIGNATURE_HEADER),
                body,
                max_clock_skew_s=max_clock_skew_s,
            )
            if not ok:
                self.send_response(401)
                self.end_headers()
                return False
            return True

        def do_GET(self):  # noqa: N802 - http.server naming
            if self.path == HEALTH_PATH:
                body = b"ok"
                self.send_response(200)
            elif self.path == REPLICA_PATH:
                if not self._check_auth("GET"):
                    return
                replica = store.get()
                if replica is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = replica.to_json().encode()
                self.send_response(200)
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):  # noqa: N802 - http.server naming
            if self.path != REPLICA_PATH:
                self.send_response(404)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
            except Exception:
                self.send_response(400)
                self.end_headers()
                return
            if not self._check_auth("PUT", raw_body):
                return
            try:
                replica = Replica.from_json(raw_body.decode())
            except Exception:
                self.send_response(400)
                self.end_headers()
                return
            store.put(replica)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ReplicaHandler


def serve_replica(
    store: ReplicaStore,
    host: str,
    port: int,
    *,
    auth_secret: str | None = None,
    max_clock_skew_s: float = DEFAULT_MAX_CLOCK_SKEW_S,
) -> ThreadingHTTPServer:
    """Create (but do not start) a member's replica HTTP server."""
    server = ThreadingHTTPServer(
        (host, port),
        make_replica_handler(
            store,
            auth_secret=auth_secret,
            max_clock_skew_s=max_clock_skew_s,
        ),
    )
    server.daemon_threads = True
    return server


class HttpPeerTransport:
    """PeerTransport over real HTTP to each member's replica server.

    ``endpoints`` maps member name -> base URL, e.g.
    ``http://10.50.0.187:18711``. A member whose server is down raises
    ConnectionError on fetch (unreachable) and returns False on push,
    matching the slice-1 transports' quorum accounting.
    """

    def __init__(
        self,
        endpoints: dict[str, str],
        timeout: float = 5.0,
        *,
        auth_secret: str | None = None,
    ) -> None:
        self.endpoints = {k: v.rstrip("/") for k, v in endpoints.items()}
        self.timeout = timeout
        self.auth_secret = auth_secret

    def _url(self, member: str) -> str:
        return self.endpoints[member] + REPLICA_PATH

    def _auth_headers(self, method: str, body: bytes = b"") -> dict[str, str]:
        if not self.auth_secret:
            return {}
        ts = f"{time.time():.3f}"
        sig = sign_replica_request(
            self.auth_secret, method, REPLICA_PATH, ts, body
        )
        return {
            AUTH_TIMESTAMP_HEADER: ts,
            AUTH_SIGNATURE_HEADER: sig,
        }

    def fetch(self, member: str) -> Replica | None:
        request = urllib.request.Request(
            self._url(member),
            headers=self._auth_headers("GET"),
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                return Replica.from_json(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise ConnectionError(
                f"member {member} fetch failed: HTTP {exc.code}"
            ) from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(
                f"member {member} unreachable: {exc.reason}"
            ) from exc

    def push(self, member: str, replica: Replica) -> bool:
        body = replica.to_json().encode()
        headers = {"Content-Type": "application/json"}
        headers.update(self._auth_headers("PUT", body))
        request = urllib.request.Request(
            self._url(member),
            data=body,
            headers=headers,
            method="PUT",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError):
            return False