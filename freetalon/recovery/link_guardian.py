"""Link guardian + per-interface reporting — R1 item 3 (design F1).

The 2026-11-30 incident shape: node #2's USB management adapter
died, its onboard NIC was cabled and working — and nothing detected,
reported, or exploited the failover. The netplan already matches
management interfaces by driver allowlist with ``optional: true``,
so a surviving interface can carry the node; what was missing is
the reporting and the self-heal trigger. This module is both:

  * ``build_interface_report`` — every management-allowlisted
    interface's driver / carrier / operstate / IPv4 addresses, plus
    which interface currently holds the node's fleet address.
    Fabric interfaces (ice / mlx5_core) are reported as fabric and
    are NEVER management candidates and NEVER acted on.
  * ``LinkGuardian`` — a debounced state machine over successive
    reports. When the addressed interface loses carrier or its
    address, the guardian waits out the debounce (a flapping cable
    must not trigger a DHCP storm), then produces ONE re-DHCP action
    naming the surviving management interfaces, subject to a
    cooldown. With no survivor it escalates instead of acting. The
    action is a plan dict; the caller injects the actual DHCP runner
    (``netplan apply`` on a real node), so the guardian itself never
    touches network state in tests or in reporting-only mode.

Driver allowlist mirrors the node console's MGMT_DRIVERS and the
netplan asset — one list, three readers, pinned by tests.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Iterable, Mapping, Sequence

MGMT_DRIVERS = frozenset([
    "igc", "e1000e", "igb", "r8152", "ax88179_178a", "cdc_ether",
    "cdc_ncm", "virtio_net", "e1000",
])
FABRIC_DRIVERS = frozenset(["ice", "mlx5_core"])

DEFAULT_DEBOUNCE_SECONDS = 30.0
DEFAULT_COOLDOWN_SECONDS = 300.0


def interface_entry(
    name: str,
    *,
    driver: str | None,
    carrier: str | None,
    operstate: str | None,
    ipv4_addresses: Sequence[str] = (),
    is_default_route: bool = False,
) -> dict[str, Any]:
    """One interface's report entry, classified by driver."""
    has_carrier = carrier == "1" or operstate == "up"
    return {
        "name": name,
        "driver": driver,
        "is_mgmt": driver in MGMT_DRIVERS,
        "is_fabric": driver in FABRIC_DRIVERS,
        "carrier": has_carrier,
        "operstate": operstate,
        "ipv4": list(ipv4_addresses),
        "has_address": bool(ipv4_addresses),
        "is_default_route": bool(is_default_route),
    }


def build_interface_report(entries: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Assemble a report: interfaces, the addressed interface, and
    the survivors a guardian could re-DHCP onto.

    The addressed interface is the management interface holding an
    IPv4 address — the default-route holder wins when several do.
    Survivors are management interfaces with carrier but no address
    (or any other addressed management interface), fabric excluded.
    """
    ifaces = sorted((dict(e) for e in entries), key=lambda e: e["name"])
    addressed = None
    for entry in ifaces:
        if entry["is_mgmt"] and entry["has_address"]:
            if addressed is None or (
                entry["is_default_route"] and not addressed["is_default_route"]
            ):
                addressed = entry
    survivors = [
        e["name"] for e in ifaces
        if e["is_mgmt"] and e["carrier"]
        and (addressed is None or e["name"] != addressed["name"])
    ]
    return {
        "interfaces": ifaces,
        "addressed_interface": addressed["name"] if addressed else None,
        "survivors": survivors,
    }


def collect_interface_report(
    sys_root: str = "/sys/class/net",
    *,
    addresses: Mapping[str, Sequence[str]] | None = None,
    default_route_iface: str | None = None,
) -> dict[str, Any]:
    """Read a live report from sysfs. Read-only: this function
    never changes any interface. IPv4 addresses are supplied by the
    caller (the console has its own ioctl reader); interfaces with
    no supplied address report ``has_address=False``.
    """
    addresses = addresses or {}
    entries = []
    try:
        names = sorted(os.listdir(sys_root))
    except OSError:
        names = []
    for name in names:
        base = os.path.join(sys_root, name)

        def _read(field: str) -> str | None:
            try:
                with open(os.path.join(base, field)) as fh:
                    return fh.read().strip()
            except OSError:
                return None

        driver = None
        try:
            driver = os.path.basename(os.readlink(
                os.path.join(base, "device", "driver")))
        except OSError:
            pass
        entries.append(interface_entry(
            name, driver=driver, carrier=_read("carrier"),
            operstate=_read("operstate"),
            ipv4_addresses=addresses.get(name, ()),
            is_default_route=(name == default_route_iface),
        ))
    return build_interface_report(entries)


class LinkGuardian:
    """Debounced self-heal decisions over successive reports."""

    def __init__(
        self,
        *,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    ) -> None:
        self.debounce_seconds = float(debounce_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self._healthy_iface: str | None = None
        self._loss_since: float | None = None
        self._loss_iface: str | None = None
        self._last_action_at: float | None = None
        self._escalated_for_loss = False

    def observe(
        self,
        report: Mapping[str, Any],
        *,
        now: float,
        dhcp_runner: Callable[[list[str]], Any] | None = None,
    ) -> dict[str, Any]:
        """Fold one report into the state machine; return the action.

        Actions: ``none`` (healthy / nothing to do), ``wait``
        (inside debounce or cooldown), ``redhcp`` (survivors named;
        ``dhcp_runner`` invoked with them when supplied),
        ``escalate`` (addressed path lost, no survivor — a human or
        the control side must act; emitted once per loss episode).
        """
        addressed = report.get("addressed_interface")
        if addressed is not None:
            was_lost = self._loss_since is not None
            self._healthy_iface = addressed
            self._loss_since = None
            self._loss_iface = None
            self._escalated_for_loss = False
            return {"action": "none", "addressed_interface": addressed,
                    "recovered": was_lost}
        # No management interface holds an address.
        if self._loss_since is None:
            self._loss_since = now
            self._loss_iface = self._healthy_iface
            self._escalated_for_loss = False
        elapsed = now - self._loss_since
        if elapsed < self.debounce_seconds:
            return {"action": "wait", "reason": "debounce",
                    "lost_interface": self._loss_iface,
                    "remaining_s": self.debounce_seconds - elapsed}
        survivors = list(report.get("survivors") or [])
        if survivors:
            if (self._last_action_at is not None
                    and now - self._last_action_at < self.cooldown_seconds):
                return {"action": "wait", "reason": "cooldown",
                        "lost_interface": self._loss_iface,
                        "survivors": survivors}
            self._last_action_at = now
            if dhcp_runner is not None:
                dhcp_runner(survivors)
            return {"action": "redhcp", "reason": "addressed-interface-lost",
                    "lost_interface": self._loss_iface,
                    "interfaces": survivors}
        if not self._escalated_for_loss:
            self._escalated_for_loss = True
            return {"action": "escalate", "reason": "no-surviving-interface",
                    "lost_interface": self._loss_iface}
        return {"action": "wait", "reason": "escalated",
                "lost_interface": self._loss_iface}
