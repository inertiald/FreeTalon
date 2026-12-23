"""Fleet peer gossip — tiny signed state packets between node consoles.

The contract for this layer is GOSSIP.md in this package. The short
version: every claimed node console broadcasts one small HMAC-signed
state packet to its peers on the fleet segment every few seconds, and
every node keeps a peer table of what it has heard, so the covey's
health lives in the covey — not in the central check-in. Any node can
then answer "what does the fleet look like from here, and why am I in
the lab" at its own screen, with the fleet server dark.

BOUNDARY — health/display state only. A peer table is eventually-
consistent hearsay: stale, partitionable, and only as trustworthy as
the group key. It must never feed a control decision (work claiming,
updates, pairing — those keep their CONTRACT.md / DESIGN.md §13
paths). Its only consumers are displays. See GOSSIP.md, "The
boundary"; the warning is repeated at the read path (PeerTable.view).

Stdlib only, like the console it ships beside: on a node this file
sits next to node_console.py in /usr/local/lib/freetalon and is
imported as a sibling; in the repo it is freetalon.pairing.gossip.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import socket
import threading
import time
from typing import Any, Callable

GOSSIP_VERSION = 1
PACKET_TYPE_STATE = "s"

DEFAULT_PORT = 47847
MAX_PACKET_BYTES = 512
_TARGET_MAX_AGE_S = 60.0  # broadcast-target cache lifetime (QUEUE N D2)
MAX_DATAGRAM_BYTES = MAX_PACKET_BYTES  # over the bound: not gossip, dropped
DEFAULT_INTERVAL_S = 5.0
JITTER_FRACTION = 0.4

DIGEST_WINDOW_S = 600.0   # how far back a digest still names a peer
FRESH_S = 20.0            # direct word this young is "fresh"
DIRECT_QUIET_S = 90.0     # direct word older than this counts as no word
VIA_FRESH_S = 60.0        # second-hand word this young proves life elsewhere
SILENCE_S = 300.0         # no word from anywhere this long is "silent"

STAGE_FRESH = "fresh"
STAGE_STALE = "stale"
STAGE_PARTITIONED = "partitioned"
STAGE_SILENT = "silent"

_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SIG_HEX_LEN = 16
_DIGEST_KEY_LEN = 8
_MAX_DIGEST_ENTRIES = 64

# The sampler's field names, and their compact packet names.
_METRIC_KEYS = {
    "cpu_load": "cpu",
    "ram_pct": "ram",
    "disk_pct": "dsk",
    "net_bps": "net",
    "temp_c": "tmp",
    "uptime_s": "up",
}
_METRIC_KEYS_REVERSE = {v: k for k, v in _METRIC_KEYS.items()}
_METRIC_ROUND = {"cpu": 2, "net": 1}


# ----------------------------------------------------------------------
# Packet codec
# ----------------------------------------------------------------------

def _canonical(packet: dict[str, Any]) -> bytes:
    """The exact bytes the signature covers: the packet without its
    ``sig``, sorted keys, compact separators. Unknown fields are
    covered too — a future field is authenticated the day it is
    defined, even by readers that ignore it."""
    body = {k: v for k, v in packet.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _signature(packet: dict[str, Any], key: bytes) -> str:
    return hmac.new(key, _canonical(packet), hashlib.sha256).hexdigest()[:_SIG_HEX_LEN]


def verify_packet(packet: dict[str, Any], keyring: dict[int, bytes]) -> bool:
    """True when the packet's signature verifies under any key in the
    ring (epoch -> key bytes). The ring normally holds the current
    epoch and, during a rotation, the previous one."""
    sig = packet.get("sig")
    if not isinstance(sig, str) or len(sig) != _SIG_HEX_LEN:
        return False
    return any(
        hmac.compare_digest(_signature(packet, key), sig)
        for key in keyring.values()
    )


def _compact_metrics(metrics: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(metrics, dict):
        return out
    for sampler_name, short in _METRIC_KEYS.items():
        value = metrics.get(sampler_name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if short in _METRIC_ROUND:
            value = round(float(value), _METRIC_ROUND[short])
        elif short == "up":
            value = int(value)
        out[short] = value
    return out


def _expand_metrics(compact: Any) -> dict[str, Any] | None:
    if not isinstance(compact, dict):
        return None
    out: dict[str, Any] = {}
    for short, sampler_name in _METRIC_KEYS_REVERSE.items():
        value = compact.get(short)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[sampler_name] = value
    return out or None


def _wire_len(packet: dict[str, Any]) -> int:
    sized = dict(packet)
    sized["sig"] = "0" * _SIG_HEX_LEN
    return len(json.dumps(sized, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def build_state_packet(
    *,
    machine_id: str,
    hostname: str | None,
    seq: int,
    wall_ts: float,
    metrics: dict[str, Any] | None,
    console_version: str | None,
    digest: dict[str, float] | None,
    key: bytes,
    epoch: int,
) -> dict[str, Any]:
    """Assemble and sign one state packet, enforcing the wire bound
    by shedding digest entries oldest-first. The bound is never met
    by truncating mid-structure: a packet is whole or it is not
    sent."""
    packet: dict[str, Any] = {
        "v": GOSSIP_VERSION,
        "t": PACKET_TYPE_STATE,
        "id": machine_id,
        "hn": (hostname or "")[:64],
        "seq": int(seq),
        "ts": int(wall_ts),
        "ke": int(epoch),
        "cv": console_version or "",
    }
    compact = _compact_metrics(metrics)
    if compact:
        packet["m"] = compact
    shed: dict[str, int] = {}
    if digest:
        for mid8, age in sorted(digest.items(), key=lambda kv: kv[1]):
            trial = dict(shed)
            trial[str(mid8)[:_DIGEST_KEY_LEN]] = max(0, int(age))
            packet["dg"] = trial
            if _wire_len(packet) > MAX_PACKET_BYTES:
                break
            shed = trial
    packet["dg"] = shed
    packet["sig"] = _signature(packet, key)
    return packet


def packet_to_bytes(packet: dict[str, Any]) -> bytes:
    return json.dumps(packet, sort_keys=True, separators=(",", ":")).encode("utf-8")


def parse_packet(data: bytes) -> dict[str, Any] | None:
    """Parse one datagram. Returns the packet dict, or None when the
    datagram is not a gossip envelope at all. Tolerant by design:
    unknown fields are kept (they are signature-covered) and left for
    the reader to ignore; shape failures are the only refusals here —
    authenticity is verify_packet's job, at record time."""
    if not data or len(data) > MAX_DATAGRAM_BYTES:
        return None
    try:
        packet = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(packet, dict):
        return None
    if not isinstance(packet.get("v"), int):
        return None
    if not isinstance(packet.get("id"), str):
        return None
    return packet


# ----------------------------------------------------------------------
# Peer table
# ----------------------------------------------------------------------

class PeerTable:
    """What this node has heard, and how long ago it heard it.

    READ-PATH BOUNDARY: this table is hearsay for displays. Never
    feed it to a control decision — see the module docstring and
    GOSSIP.md, "The boundary".

    Ages are computed from the LOCAL monotonic receipt instant,
    never from a sender's wall clock: fleet wall clocks drift, and an
    age derived from a foreign clock is a lie with extra steps. The
    sender's ``ts`` is kept for display only.

    ``now_fn`` / ``mono_fn`` are the clock seams (the pairing store's
    pattern): tests inject fakes, production gets the real clocks.
    """

    def __init__(
        self,
        self_id: str,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.self_id = self_id
        self._now_fn = now_fn
        self._mono_fn = mono_fn
        self._lock = threading.RLock()
        # mid -> {"state": dict, "heard_wall": float, "heard_mono": float,
        #         "digest": {mid8: age-at-receipt float}}
        self._peers: dict[str, dict[str, Any]] = {}

    # -- intake --------------------------------------------------------

    def record(self, packet: dict[str, Any], keyring: dict[int, bytes]) -> bool:
        """Fold one packet into the table. Returns True when it was
        accepted. Refusals are silent and total — wrong type, wrong
        shape, our own echo, or a signature that verifies under no
        known key (a non-fleet source) all leave the table untouched.
        """
        if not isinstance(packet, dict):
            return False
        if packet.get("t") != PACKET_TYPE_STATE:
            return False  # another type's business, not an error
        mid = packet.get("id")
        if not isinstance(mid, str) or not _MACHINE_ID_RE.fullmatch(mid):
            return False
        if mid == self.self_id:
            return False
        if not verify_packet(packet, keyring):
            return False
        digest: dict[str, float] = {}
        raw_digest = packet.get("dg")
        if isinstance(raw_digest, dict):
            for prefix, age in list(raw_digest.items())[:_MAX_DIGEST_ENTRIES]:
                if isinstance(age, (int, float)) and not isinstance(age, bool) \
                        and age >= 0:
                    digest[str(prefix)[:_DIGEST_KEY_LEN]] = float(age)
        state = {
            "hostname": packet.get("hn") if isinstance(packet.get("hn"), str) else None,
            "metrics": _expand_metrics(packet.get("m")),
            "console_version": packet.get("cv") if isinstance(packet.get("cv"), str) else None,
            "seq": packet.get("seq") if isinstance(packet.get("seq"), int) else None,
            "wall_ts": packet.get("ts") if isinstance(packet.get("ts"), int) else None,
            "key_epoch": packet.get("ke") if isinstance(packet.get("ke"), int) else None,
        }
        with self._lock:
            self._peers[mid] = {
                "state": state,
                "heard_wall": self._now_fn(),
                "heard_mono": self._mono_fn(),
                "digest": digest,
            }
        return True

    # -- what I tell others ---------------------------------------------

    def digest(self) -> dict[str, int]:
        """My word for the mesh: each peer I have heard DIRECTLY
        within the digest window, freshest first, as prefix -> age
        seconds. Second-hand word is never relayed — a digest that
        repeated digests would amplify rumour into fact."""
        now = self._mono_fn()
        entries = []
        with self._lock:
            for mid, peer in self._peers.items():
                age = now - peer["heard_mono"]
                if age <= DIGEST_WINDOW_S:
                    entries.append((mid[:_DIGEST_KEY_LEN], age))
        entries.sort(key=lambda kv: kv[1])
        return {prefix: int(age) for prefix, age in entries}

    # -- the read path ----------------------------------------------------

    def view(self) -> list[dict[str, Any]]:
        """The fleet as known from THIS node — displays only (see the
        boundary in the class docstring). One entry per known peer,
        including peers known only second-hand through digests
        (``second_hand`` true, ``state`` None: a digest proves
        existence and age, never metrics).

        Stage vocabulary is GOSSIP.md's: fresh / stale / partitioned
        / silent. ``partitioned`` means a peer I can hear holds fresh
        word of it while I cannot hear it myself; ``silent`` means
        nobody in my hearing has fresh word of it at all. The raw
        ages ride along so a display can grade more finely than four
        words.
        """
        now = self._mono_fn()
        with self._lock:
            peers = {mid: dict(peer) for mid, peer in self._peers.items()}
        direct_age = {
            mid: now - peer["heard_mono"] for mid, peer in peers.items()
        }
        known = set(peers)
        self_prefix = self.self_id[:_DIGEST_KEY_LEN]
        for peer in peers.values():
            for prefix in peer["digest"]:
                if prefix == self_prefix:
                    # Our own echo in a peer's digest. record()
                    # refuses self packets, so we are never a direct
                    # peer — without this guard the digest-only
                    # branch below mints a doppelganger of the
                    # VIEWER ("?69c7c - PARTITIONED" on 9c2c's own
                    # screen, 2026-12-22, QUEUE N D1). We are not a
                    # peer of ourselves; skip it.
                    continue
                for mid in list(known):
                    if mid.startswith(prefix):
                        break
                else:
                    known.add(prefix)  # digest-only identity, prefix-sized
        entries = []
        for mid in known:
            full = mid if len(mid) == 32 else None
            age_direct = direct_age.get(full) if full else None
            via: list[tuple[str, float]] = []
            for reporter, peer in peers.items():
                if full and reporter == full:
                    continue
                for prefix, their_age in peer["digest"].items():
                    if mid.startswith(prefix):
                        via.append((reporter, direct_age[reporter] + their_age))
            via.sort(key=lambda kv: kv[1])
            best_via = via[0][1] if via else None
            ages = [a for a in (age_direct, best_via) if a is not None]
            best_age = min(ages) if ages else None
            if age_direct is not None and age_direct <= FRESH_S:
                stage = STAGE_FRESH
            elif (age_direct is None or age_direct > DIRECT_QUIET_S) \
                    and best_via is not None and best_via <= VIA_FRESH_S:
                stage = STAGE_PARTITIONED
            elif best_age is not None and best_age <= SILENCE_S:
                stage = STAGE_STALE
            else:
                stage = STAGE_SILENT
            state = peers[full]["state"] if full and full in peers else None
            entries.append({
                "machine_id": full,
                "id_prefix": mid[:_DIGEST_KEY_LEN],
                "hostname": state.get("hostname") if state else None,
                "stage": stage,
                "direct_age_s": age_direct,
                "best_age_s": best_age,
                "via": [reporter for reporter, _ in via[:4]],
                "second_hand": age_direct is None,
                "metrics": state.get("metrics") if state else None,
                "console_version": state.get("console_version") if state else None,
                "seq": state.get("seq") if state else None,
            })
        stage_rank = {STAGE_FRESH: 0, STAGE_STALE: 1,
                      STAGE_PARTITIONED: 2, STAGE_SILENT: 3}
        entries.sort(key=lambda e: (
            stage_rank[e["stage"]],
            e["best_age_s"] if e["best_age_s"] is not None else float("inf"),
            e["id_prefix"],
        ))
        return entries

    def __len__(self) -> int:
        with self._lock:
            return len(self._peers)

    # -- persistence ------------------------------------------------------

    def save(self, path: str) -> None:
        """Persist the table atomically at 0600 (the store pattern):
        a console restart should resume ages, not forget the covey.
        Ages after a reload derive from the persisted wall-clock
        heard-at — the one documented seam where an age can be off
        by a restart's length (GOSSIP.md)."""
        with self._lock:
            payload = {
                "version": 1,
                "peers": {
                    mid: {
                        "state": peer["state"],
                        "heard_wall": peer["heard_wall"],
                        "digest": peer["digest"],
                    }
                    for mid, peer in self._peers.items()
                },
            }
        text = json.dumps(payload, sort_keys=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, path)

    @classmethod
    def load(
        cls,
        path: str,
        self_id: str,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> "PeerTable | None":
        """Reload a saved table, or None when there is nothing sound
        to reload — a corrupt peer file is a display forgetting its
        rumours, never a startup failure."""
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("peers"), dict):
            return None
        table = cls(self_id, now_fn=now_fn, mono_fn=mono_fn)
        wall_now = now_fn()
        mono_now = mono_fn()
        for mid, peer in payload["peers"].items():
            if not isinstance(peer, dict) or not _MACHINE_ID_RE.fullmatch(mid):
                continue
            heard_wall = peer.get("heard_wall")
            if not isinstance(heard_wall, (int, float)):
                continue
            age = max(0.0, wall_now - float(heard_wall))
            table._peers[mid] = {
                "state": peer.get("state") or {},
                "heard_wall": float(heard_wall),
                "heard_mono": mono_now - age,
                "digest": peer.get("digest") or {},
            }
        return table


# ----------------------------------------------------------------------
# Service: the send/receive loop
# ----------------------------------------------------------------------

class GossipService:
    """Owns the UDP socket and the cadence. Everything injectable so
    tests can run two services against each other on loopback:
    ``target_fn`` replaces the broadcast derivation, the ``*_fn``
    callables feed identity and state, ``keyring_fn`` is re-read per
    packet so a key learned (or rotated) mid-run takes effect without
    a restart."""

    def __init__(
        self,
        *,
        table: PeerTable,
        keyring_fn: Callable[[], dict[int, bytes]],
        self_id: str,
        hostname_fn: Callable[[], str | None],
        metrics_fn: Callable[[], dict[str, Any] | None],
        version_fn: Callable[[], str | None],
        port: int = DEFAULT_PORT,
        interval_s: float = DEFAULT_INTERVAL_S,
        server_host: str = "10.50.0.1",
        target_fn: Callable[[], tuple[str, int]] | None = None,
        persist_path: str | None = None,
        persist_interval_s: float = 30.0,
        rng: random.Random | None = None,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._table = table
        self._keyring_fn = keyring_fn
        self._self_id = self_id
        self._hostname_fn = hostname_fn
        self._metrics_fn = metrics_fn
        self._version_fn = version_fn
        self._port = int(port)
        self._interval_s = float(interval_s)
        self._server_host = server_host
        self._target_fn = target_fn
        self._persist_path = persist_path
        self._persist_interval_s = float(persist_interval_s)
        self._rng = rng or random.Random()
        self._now_fn = now_fn
        self._mono_fn = mono_fn
        self._stop = threading.Event()
        self._seq = 0
        self._target: tuple[str, int] | None = None
        self._target_at = 0.0
        # Health (QUEUE N D2): a service that cannot send must not
        # be able to fail invisibly — 77fa sat bound-but-silent for
        # hours with no counter, no error, no surface. stats()
        # exposes these; the console reads them for its own screen.
        self._sent_ok = 0
        self._sent_fail = 0
        self._last_error: str | None = None
        self._mute_reason: str | None = None
        self._last_send_ok_mono: float | None = None

    def stats(self) -> dict[str, Any]:
        """Send-path health: counters, the standing mute reason
        (e.g. "no-key"), the last send error, and the age of the
        last successful send. Display/diagnostic use only."""
        age = None
        if self._last_send_ok_mono is not None:
            age = max(0.0, self._mono_fn() - self._last_send_ok_mono)
        return {
            "sent_ok": self._sent_ok,
            "sent_fail": self._sent_fail,
            "last_error": self._last_error,
            "mute": self._mute_reason,
            "last_send_age_s": age,
        }

    def stop(self) -> None:
        self._stop.set()

    def _broadcast_target(self) -> tuple[str, int]:
        """(broadcast address, port) for the fleet segment: the /24
        broadcast of this node's own fleet address, learned from the
        source address a UDP socket to the control side would use.
        Falls back to the limited broadcast — the segment is a /24
        with the control side on it, so either reaches the covey."""
        if self._target_fn is not None:
            return self._target_fn()
        # Re-derive at most every _TARGET_MAX_AGE_S, and after any
        # send failure (which clears the cache in _send_once). The
        # original code cached the first derivation for the process
        # lifetime: a service started before DHCP landed could bind
        # the probe to the wrong subnet and broadcast into the void
        # forever (QUEUE N D2).
        if self._target is None or \
                self._mono_fn() - self._target_at > _TARGET_MAX_AGE_S:
            host = "255.255.255.255"
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect((self._server_host, self._port))
                own = probe.getsockname()[0]
                host = own.rsplit(".", 1)[0] + ".255"
            except OSError:
                pass
            finally:
                probe.close()
            self._target = (host, self._port)
            self._target_at = self._mono_fn()
        return self._target

    def _send_once(self, sock: socket.socket) -> bool:
        keyring = self._keyring_fn() or {}
        if not keyring:
            # No key material: gossip-mute (GOSSIP.md) — by design,
            # but NAMED in the health counters, never silent.
            self._mute_reason = "no-key"
            self._sent_fail += 1
            return False
        epoch = max(keyring)
        try:
            metrics = self._metrics_fn()
        except Exception:
            metrics = None
        self._seq += 1
        packet = build_state_packet(
            machine_id=self._self_id,
            hostname=self._hostname_fn(),
            seq=self._seq,
            wall_ts=self._now_fn(),
            metrics=metrics,
            console_version=self._version_fn(),
            digest=self._table.digest(),
            key=keyring[epoch],
            epoch=epoch,
        )
        try:
            sock.sendto(packet_to_bytes(packet), self._broadcast_target())
        except OSError as exc:
            self._sent_fail += 1
            self._last_error = "send: %s" % exc
            self._target = None  # re-derive on the next attempt
            return False
        self._sent_ok += 1
        self._mute_reason = None
        self._last_error = None
        self._last_send_ok_mono = self._mono_fn()
        return True

    def run(self) -> None:
        """Blocking send/receive loop; call from a daemon thread.
        Weather rules, like the console's other background threads:
        nothing in here raises — a dead socket or a bad packet is a
        display going quiet, never a console failure."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("", self._port))
            sock.settimeout(0.25)
        except OSError:
            sock.close()
            return
        next_send = 0.0
        last_persist = self._mono_fn()
        try:
            while not self._stop.is_set():
                try:
                    data, _addr = sock.recvfrom(2048)
                except socket.timeout:
                    data = None
                except OSError:
                    data = None
                if data:
                    packet = parse_packet(data)
                    if packet is not None:
                        try:
                            self._table.record(packet, self._keyring_fn() or {})
                        except Exception:
                            pass  # a hostile packet meets silence
                now = self._mono_fn()
                if now >= next_send:
                    try:
                        self._send_once(sock)
                    except Exception as exc:
                        self._sent_fail += 1
                        self._last_error = "build: %s" % exc
                    spread = self._interval_s * JITTER_FRACTION
                    next_send = now + max(
                        0.2, self._interval_s + self._rng.uniform(-spread, spread)
                    )
                if self._persist_path and \
                        now - last_persist >= self._persist_interval_s:
                    last_persist = now
                    try:
                        self._table.save(self._persist_path)
                    except OSError:
                        pass
        finally:
            if self._persist_path:
                try:
                    self._table.save(self._persist_path)
                except OSError:
                    pass
            sock.close()
