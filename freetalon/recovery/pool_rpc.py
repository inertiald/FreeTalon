"""Pool-rpc system-unit render for the root channel (Slice 2).

Root-channel design 2026-12-29 SS3.2 (leg 2): the pool's rpc legs on
9c00 and 9c2c run as USER units today, and linger is off, so after a
node reboot pool-rpc starts only at first login. The durable fix is a
SYSTEM unit delivered as a signed ``node-admin`` bundle
(``admin_id=pool-rpc-system-unit-v1``, one ``install-unit`` step, no
``enable-linger`` -- with a system unit, linger is unnecessary).

This module is the publisher-side half of that leg, beside
``freetalon/recovery/install.py`` (the ASSET_TARGETS precedent: render
in repo, pin by tests, publish from the render):

  * ``render_pool_rpc_unit`` renders the ONE unit text the node's
    strict template check accepts for this admin_id. The console
    cannot import this module (it ships alone to the nodes), so it
    carries its own copy of the template expectation; the Slice 2
    tests pin the two together by feeding renders -- and mutated
    renders -- through the console's verify path.
  * ``build_pool_rpc_admin_plan`` returns the manifest pieces a
    publish call needs (steps, health_check, requires_console) plus
    the leg's two named preconditions, so a publisher cannot quietly
    drop them.

Nothing here touches a live node, a live network, or the rpc
binaries: the unit references the ggml-rpc-server binary IN PLACE in
``/home/node/rpc-stage`` -- staging binaries remains the existing
SSH/staging path's job, recorded as a precondition in the plan.
"""

from __future__ import annotations

import ipaddress
from typing import Any

ADMIN_ID = "pool-rpc-system-unit-v1"
UNIT_NAME = "freetalon-pool-rpc.service"
UNIT_TARGET = "/etc/systemd/system/" + UNIT_NAME
RPC_STAGE_DIR = "/home/node/rpc-stage"
RPC_BINARY = RPC_STAGE_DIR + "/ggml-rpc-server"
RPC_PORT = 50052

# Per-node fabric addresses (pool-relaunch report, 2026-12-23,
# read firsthand for this slice): 9c00 serves the pool on
# 10.99.0.10:50052 and 9c2c on 10.99.0.14:50052. The per-node
# ExecStart is why these bundles are per-machine-id anyway.
NODE_FABRIC_IPS: dict[str, str] = {
    "9c00": "10.99.0.10",
    "9c2c": "10.99.0.14",
}

# Segments a pool-rpc fabric address may live on: the fabric segment
# and the fleet segment (the console's ExecStart profile allows the
# same two). Anything else is refused at render time, on seeker7,
# not at a node.
_FABRIC_NETWORKS = (
    ipaddress.ip_network("10.99.0.0/24"),
    ipaddress.ip_network("10.50.0.0/24"),
)

# The unit template (design SS3.2, verbatim field set): a system unit
# running the in-place rpc binary as the node user, restarted always.
# {fabric_ip} is the only variable part.
UNIT_TEMPLATE = (
    "[Unit]\n"
    "Description=FreeTalon pool RPC server\n"
    "\n"
    "[Service]\n"
    "User=node\n"
    "WorkingDirectory=/home/node/rpc-stage\n"
    "Environment=LD_LIBRARY_PATH=/home/node/rpc-stage\n"
    "ExecStart=/home/node/rpc-stage/ggml-rpc-server "
    "-H {fabric_ip} -p 50052\n"
    "Restart=always\n"
    "RestartSec=3\n"
    "\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)

# Provisioning asset names (root-channel Slice 4, provisioning
# parity): the provisioning tree ships one rendered unit per named
# pool node under http/console/, pinned byte-for-byte to
# render_pool_rpc_unit() by the Slice 4 tests, so a re-imaged pool
# node is born with its system unit. There is deliberately no
# generic asset: the unit is per-node (fabric IP in ExecStart).
PROVISIONING_ASSETS: dict[str, str] = {
    node: "freetalon-pool-rpc.%s.service" % (node,)
    for node in NODE_FABRIC_IPS
}

# Console version whose strict template check this render is pinned
# against (Slice 2 bumps the console to 3.31). A plan that names an
# older console would be judged by the loose ExecStart-only check.
REQUIRES_CONSOLE = "3.31"

# The leg's preconditions (design SS3.2 / premise P5): neither is a
# bundle concern, and both must happen outside/before any publish.
PRECONDITIONS: tuple[str, ...] = (
    "rpc binary + libggml libraries staged in place at "
    "/home/node/rpc-stage (existing SSH/staging path; the bundle "
    "does not deliver them)",
    "old user unit pool-rpc.service stopped/disabled over fleet SSH "
    "before publish, so the system unit owns port 50052 alone "
    "(runbook step, not new machinery)",
)


def _validate_fabric_ip(fabric_ip: Any) -> str:
    """Return the canonical fabric IP text, or raise ValueError.

    Accepts only a plain IPv4 address on the fabric/fleet segments --
    no hostnames, no flags, no embedded arguments (the value lands
    inside a signed ExecStart line, so anything that is not exactly
    an address is an injection attempt, not a typo).
    """
    if not isinstance(fabric_ip, str):
        raise ValueError("fabric_ip must be an IPv4 address string")
    try:
        addr = ipaddress.IPv4Address(fabric_ip)
    except ValueError:
        raise ValueError(
            "fabric_ip is not a plain IPv4 address: %r" % (fabric_ip,)
        ) from None
    if str(addr) != fabric_ip:
        raise ValueError(
            "fabric_ip is not in canonical form: %r" % (fabric_ip,))
    if not any(addr in net for net in _FABRIC_NETWORKS):
        raise ValueError(
            "fabric_ip is not on the fabric/fleet segment: %s"
            % (fabric_ip,))
    return fabric_ip


def fabric_ip_for_node(node_name: str) -> str:
    """The fabric IP for a named pool-rpc node (9c00 / 9c2c only)."""
    try:
        return NODE_FABRIC_IPS[node_name]
    except (KeyError, TypeError):
        raise ValueError(
            "no pool-rpc fabric address recorded for node %r"
            % (node_name,)) from None


def render_pool_rpc_unit(fabric_ip: str) -> str:
    """Render the pool-rpc system unit for one node's fabric IP.

    Pure: the same input renders byte-identical text, and that text
    is exactly what the console's strict template check for
    ``pool-rpc-system-unit-v1`` accepts -- no more, no less.
    """
    return UNIT_TEMPLATE.format(
        fabric_ip=_validate_fabric_ip(fabric_ip))


def build_pool_rpc_admin_plan(fabric_ip: str) -> dict[str, Any]:
    """The manifest pieces + unit text for one node's admin bundle.

    Steps carry ONLY the ``install-unit`` step: ``enable-linger`` is
    deliberately absent (design SS3.2 -- a system unit makes linger
    unnecessary for pool-rpc; do not spend the op here). The health
    check is the single named probe the manifest schema carries: the
    listener probe, which proves the rpc port is actually bound (a
    unit-active probe alone would not). ``unit-active`` remains the
    runbook's read-back, alongside the reboot acceptance -- both are
    publish/runbook legs, not part of this build slice.
    """
    fabric_ip = _validate_fabric_ip(fabric_ip)
    return {
        "admin_id": ADMIN_ID,
        "kind": "node-admin",
        "unit_name": UNIT_NAME,
        "unit_target": UNIT_TARGET,
        "unit_text": render_pool_rpc_unit(fabric_ip),
        "fabric_ip": fabric_ip,
        "rpc_port": RPC_PORT,
        "steps": [{"op": "install-unit", "path": UNIT_TARGET}],
        "health_check": {
            "probe": "listener:%s:%d" % (fabric_ip, RPC_PORT),
            "timeout_s": 120,
        },
        "requires_console": REQUIRES_CONSOLE,
        "preconditions": list(PRECONDITIONS),
    }


def build_pool_rpc_admin_plan_for_node(node_name: str) -> dict[str, Any]:
    """``build_pool_rpc_admin_plan`` for a named node (9c00 / 9c2c)."""
    return build_pool_rpc_admin_plan(fabric_ip_for_node(node_name))
