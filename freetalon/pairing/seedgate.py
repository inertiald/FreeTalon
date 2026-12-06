"""Seed gate for the provisioning payloads (QUEUE #119, step 1).

Design: freetalon-workspace/stewbert/tracking/gated-join-design-2026-12-06.md

The pairing server's static fallthrough serves the install surface
(/autoinstall/*, /firstboot/*) to anything that can reach the
provisioning segment. This module decides, per request, whether the
requester is an *expected* node installing from a *genuine* stick:

- the stick key, presented as a `k-<KEY>` path segment the stick's
  grub.cfg seed URL carries (the nocloud-net datasource appends
  /user-data to the seed URL, so a query-string key cannot survive;
  a path segment is the only carrier), compared via
  freetalon.security.authorize;
- the requester's MAC, resolved from the server's own vantage --
  local interface table, kernel ARP, dnsmasq leases, in that order --
  and matched against the expected-node registry. The registry is
  keyed on the switch-learned (cabled) MAC: a node may register
  itself under a different interface than the cabled one (observed
  live 2026-12-06, freetalon-792b), so self-reported identity is
  never consulted here.

Modes: "observe" (evaluate and log, serve as today) and "enforce"
(unmatched requests get the phone-home-only response). The key value
is never logged and never appears in any response.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..security import authorize

logger = logging.getLogger("freetalon.pairing.seedgate")

MODE_OBSERVE = "observe"
MODE_ENFORCE = "enforce"

#: First path segments whose GET/HEAD traffic the gate owns.
GATED_NAMESPACES = ("autoinstall", "firstboot")

_KEY_SEGMENT = re.compile(r"^k-(.+)$")
_KEY_SEGMENT_IN_PATH = re.compile(r"/k-[^/]*")


def redact_key_segment(path: str) -> str:
    """A request path with any stick-key segment masked.

    Keyed seed URLs carry the key in the path, so raw request paths
    must never reach a log (the handler logs method+path for every
    request). Everything else about the path is safe to log.
    """
    return _KEY_SEGMENT_IN_PATH.sub("/k-REDACTED", path)
_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

PHONE_HOME_PATH = "/seedgate/phone-home"

# Minimal meta-data so cloud-init accepts the phone-home user-data.
_PHONE_HOME_META_DATA = (
    "instance-id: seedgate-unregistered\n"
    "local-hostname: freetalon-unregistered\n"
)


def normalize_mac(value: Any) -> str | None:
    """Lowercase colon form of a MAC string, or None if unparseable."""
    if not isinstance(value, str):
        return None
    mac = value.strip().lower().replace("-", ":")
    return mac if _MAC_RE.match(mac) else None


class ExpectedNodes:
    """The expected-node registry: a JSON file of {mac, port, note}.

    Read per decision with an mtime cache, so enrolling a node takes
    effect without a service restart. A missing or corrupt file is an
    empty registry (in enforce mode that refuses everything -- see
    the design note's failure modes).
    """

    def __init__(self, path: str | None) -> None:
        self.path = path
        self._mtime: float | None = None
        self._macs: frozenset[str] = frozenset()

    def _load(self) -> frozenset[str]:
        if not self.path:
            return frozenset()
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            self._mtime = None
            self._macs = frozenset()
            return self._macs
        if mtime == self._mtime:
            return self._macs
        macs: set[str] = set()
        try:
            data = json.loads(Path(self.path).read_text(encoding="utf-8"))
            entries = data.get("nodes") if isinstance(data, dict) else data
            for entry in entries or []:
                if isinstance(entry, dict):
                    mac = normalize_mac(entry.get("mac"))
                    if mac:
                        macs.add(mac)
        except (OSError, ValueError) as exc:
            logger.warning("seed gate: registry %s unreadable: %s", self.path, exc)
            macs = set()
        self._mtime = mtime
        self._macs = frozenset(macs)
        return self._macs

    def __contains__(self, mac: str | None) -> bool:
        return mac is not None and mac in self._load()


def parse_arp_table(text: str) -> dict[str, str]:
    """ip -> mac from /proc/net/arp contents (header line skipped)."""
    table: dict[str, str] = {}
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4:
            mac = normalize_mac(parts[3])
            if mac and mac != "00:00:00:00:00:00":
                table[parts[0]] = mac
    return table


def parse_lease_file(text: str) -> dict[str, str]:
    """ip -> mac from dnsmasq lease file contents."""
    table: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        # <expiry> <mac> <ip> <hostname> <clientid>
        if len(parts) >= 3:
            mac = normalize_mac(parts[1])
            if mac:
                table[parts[2]] = mac
    return table


def resolve_mac(
    source_ip: str,
    *,
    arp_text: str | None = None,
    lease_text: str | None = None,
    local_macs: dict[str, str] | None = None,
) -> str | None:
    """Resolve a requester's MAC from the server's own vantage.

    Order: local addresses (the requester is this host), ARP table,
    dnsmasq leases. Never anything the requester asserted.
    """
    if local_macs and source_ip in local_macs:
        return local_macs[source_ip]
    if arp_text:
        mac = parse_arp_table(arp_text).get(source_ip)
        if mac:
            return mac
    if lease_text:
        mac = parse_lease_file(lease_text).get(source_ip)
        if mac:
            return mac
    return None


def local_address_macs() -> dict[str, str]:
    """ip -> mac for this host's own addresses.

    A request from one of the server's own addresses (an operator
    curl from seeker7 itself) must still resolve: this host's
    identity is known locally, not asserted by the requester.
    Interface addresses come from SIOCGIFADDR (stdlib fcntl ioctl),
    interface MACs from /sys/class/net.
    """
    import fcntl
    import socket
    import struct

    table: dict[str, str] = {}
    for _, name in socket.if_nameindex():
        if name == "lo":
            continue
        try:
            mac = normalize_mac(
                Path(f"/sys/class/net/{name}/address").read_text().strip()
            )
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = fcntl.ioctl(
                    sock.fileno(),
                    0x8915,  # SIOCGIFADDR
                    struct.pack("256s", name.encode()[:15]),
                )
                ip = socket.inet_ntoa(packed[20:24])
            finally:
                sock.close()
        except OSError:
            continue
        if mac and ip != "0.0.0.0":
            table[ip] = mac
    return table


@dataclass
class GateDecision:
    allowed: bool
    #: Path to actually serve (key segment stripped), when allowed.
    serve_path: str | None
    reason: str
    mac: str | None
    keyed: bool
    key_ok: bool


@dataclass
class SeedGate:
    mode: str = MODE_OBSERVE
    stick_key: str | None = None
    registry: ExpectedNodes = field(default_factory=lambda: ExpectedNodes(None))
    lease_path: str | None = None
    arp_path: str = "/proc/net/arp"
    mac_resolver: Callable[[str], str | None] | None = None
    phone_home_events: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in (MODE_OBSERVE, MODE_ENFORCE):
            logger.warning(
                "seed gate: unknown mode %r, falling back to observe", self.mode
            )
            self.mode = MODE_OBSERVE
        if self.mac_resolver is None:
            self.mac_resolver = self._default_resolver

    def _default_resolver(self, source_ip: str) -> str | None:
        def _read(path: str | None) -> str | None:
            if not path:
                return None
            try:
                return Path(path).read_text(encoding="utf-8")
            except OSError:
                return None

        return resolve_mac(
            source_ip,
            arp_text=_read(self.arp_path),
            lease_text=_read(self.lease_path),
            local_macs=local_address_macs(),
        )

    @staticmethod
    def gated_namespace(path: str) -> str | None:
        parts = [p for p in path.split("/") if p != ""]
        if parts and parts[0] in GATED_NAMESPACES:
            return parts[0]
        return None

    def decide(self, path: str, source_ip: str) -> GateDecision | None:
        """Gate decision for a static-fallthrough path.

        None means "not a gated path -- serve as today". Otherwise a
        GateDecision; in observe mode `allowed` is always True but the
        reason records what enforcement would have done.
        """
        namespace = self.gated_namespace(path)
        if namespace is None:
            return None
        parts = [p for p in path.split("/") if p != ""]
        presented_key: str | None = None
        serve_parts = parts
        if len(parts) >= 2:
            match = _KEY_SEGMENT.match(parts[1])
            if match:
                presented_key = match.group(1)
                serve_parts = [parts[0]] + parts[2:]
        serve_path = "/" + "/".join(serve_parts)
        keyed = presented_key is not None
        key_ok = False
        if keyed and self.stick_key:
            try:
                key_ok = authorize(presented_key, self.stick_key)
            except TypeError:
                key_ok = False  # non-ASCII key can never match
        mac = self.mac_resolver(source_ip) if self.mac_resolver else None
        registered = mac in self.registry
        if not keyed:
            reason = "unkeyed"
        elif not key_ok:
            reason = "bad-key"
        elif mac is None:
            reason = "mac-unresolved"
        elif not registered:
            reason = "unknown-mac"
        else:
            reason = "matched"
        matched = reason == "matched"
        if self.mode == MODE_ENFORCE:
            allowed = matched
        else:
            allowed = True
        decision = GateDecision(
            allowed=allowed,
            serve_path=serve_path if allowed else None,
            reason=reason if matched or self.mode == MODE_ENFORCE else f"observe:{reason}",
            mac=mac,
            keyed=keyed,
            key_ok=key_ok,
        )
        logger.info(
            "seed gate: mode=%s decision=%s reason=%s ip=%s mac=%s path=%s",
            self.mode,
            "serve" if allowed else "refuse",
            decision.reason,
            source_ip,
            mac or "-",
            redact_key_segment(path),
        )
        return decision

    # -- phone-home-only refusal payloads ------------------------------

    @staticmethod
    def phone_home_user_data(phone_home_url: str) -> bytes:
        """A cloud-config whose only act is to call home, then stop.

        No storage, no packages, no identity: subiquity cannot
        install from it. The early-command runs inside the installer,
        calls the server (which records the unknown-device event from
        its own vantage), and powers off so nothing proceeds.
        """
        return (
            "#cloud-config\n"
            "# FreeTalon seed gate: this device is not an expected node.\n"
            "# This document installs nothing. It phones home so the\n"
            "# fleet operator can see the attempt, then powers off.\n"
            "autoinstall:\n"
            "  version: 1\n"
            "  early-commands:\n"
            f"    - \"wget -qO- '{phone_home_url}' || curl -s '{phone_home_url}' || true\"\n"
            "    - \"poweroff -f || halt -f || true\"\n"
        ).encode("utf-8")

    @staticmethod
    def phone_home_meta_data() -> bytes:
        return _PHONE_HOME_META_DATA.encode("utf-8")

    def record_phone_home(self, source_ip: str) -> dict[str, Any]:
        mac = self.mac_resolver(source_ip) if self.mac_resolver else None
        event = {"source_ip": source_ip, "mac": mac}
        self.phone_home_events.append(event)
        logger.warning(
            "seed gate: phone-home from unknown device ip=%s mac=%s",
            source_ip,
            mac or "-",
        )
        return event
