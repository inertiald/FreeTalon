"""Provisioning parity plan for the root channel (Slice 4).

Root-channel design 2026-12-29 SS4 Slice 4: "firstboot /
autoinstall assets gain whatever each landed leg installs, so new
nodes are born converged and bundles remain retrofits."

This module is the parity CONTRACT the provisioning install paths
execute, in the shape of ``freetalon/recovery/install.py`` (the R1
precedent: a pure plan, pinned by tests, that firstboot executes
live and bootstrap executes against a target root):

  * Leg 1 (NTP, Slice 1): EVERY new node is born with the
    timesyncd drop-in (``freetalon/recovery/ntp.py``) installed,
    and firstboot runs the console executor's own live steps
    (restart systemd-timesyncd + ``timedatectl set-ntp true``).
    Bootstrap installs the file only — it runs on the installer's
    kernel, so the restart is the node's next boot, and the plan
    says so instead of pretending otherwise.
  * Leg 2 (pool-rpc, Slice 2): the system unit is PER-NODE
    rendered (the ExecStart carries that node's fabric IP) and
    exists only for the two named pool nodes, 9c00 and 9c2c. A
    generic node therefore gets an explicitly EXCLUDED step, not
    a unit: born-current for pool-rpc means "the named pool nodes
    are born with their unit", never "every node runs an rpc
    server". Even on a pool node the unit is born-installed ONLY
    when its precondition holds — the rpc binary staged in place
    at /home/node/rpc-stage (Slice 2 precondition; the bundle and
    the provisioning assets alike do not deliver binaries) — and
    firstboot defers, logging the reason, when it does not.
  * Slices 0–1 (console/admin vocabulary): a new node is born
    carrying the current console, whose ADMIN_OPS capability is a
    pure function of its version. The plan names the capability
    set a born node must report (``console_admin_ops`` /
    ``console_requires``) so a provisioning tree serving a stale
    console is a visible parity failure, not a silent one. The
    rollback asset parity (Slice 1 compensation section) is
    pinned by the Slice 4 tests against the shipped asset.

Nothing here touches a live node, a live network, or live
systemd — it is the plan + the pinned commands, and the shell
scripts are pinned to it by tests.
"""

from __future__ import annotations

from typing import Any

from freetalon.recovery import ntp, pool_rpc

# Console capability a born node must carry: Slice 1's ADMIN_OPS
# minimum version and its op set (capture-framebuffer is Slice 3,
# deliberately absent — advertising it early would be a
# capability lie, per the Slice 1 build).
CONSOLE_REQUIRES = "3.30"
CONSOLE_ADMIN_OPS: tuple[str, ...] = (
    "enable-linger", "install-dropin", "install-unit", "set-flag",
)

# The pool-rpc unit enable steps (firstboot, live systemd): the
# offline equivalent for bootstrap is the multi-user.target.wants
# symlink, the way `systemctl enable` does it.
POOL_RPC_ENABLE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("systemctl", "daemon-reload"),
    ("systemctl", "enable", pool_rpc.UNIT_NAME),
    ("systemctl", "restart", pool_rpc.UNIT_NAME),
)
BOOTSTRAP_POOL_RPC_WANTS_LINK = (
    "/etc/systemd/system/multi-user.target.wants/" + pool_rpc.UNIT_NAME)


def build_parity_plan(*, node_name: str | None) -> dict[str, Any]:
    """The ordered born-current steps for one new node.

    Pure: the same plan shape firstboot executes live and
    bootstrap executes against a target root. ``node_name`` is
    the name firstboot resolves from the MAC map (or the
    node-name file bootstrap reads); None/unknown names get the
    full generic plan with pool-rpc honestly excluded.
    """
    steps: list[dict[str, Any]] = []
    steps.append({
        "kind": "install-file", "asset": ntp.DROPIN_NAME,
        "target": ntp.DROPIN_TARGET, "mode": "0644",
        "leg": "ntp-fleet-v1",
    })
    steps.append({
        "kind": "timesyncd-apply",
        "commands": [list(c) for c in ntp.TIMESYNCD_APPLY_COMMANDS],
        "live_only": True,
        "deferred_note": "bootstrap installs the drop-in only; "
                         "systemd-timesyncd reads it at service "
                         "start on the node's next boot",
        "leg": "ntp-fleet-v1",
    })
    if node_name in pool_rpc.NODE_FABRIC_IPS:
        steps.append({
            "kind": "install-file",
            "asset": pool_rpc.PROVISIONING_ASSETS[node_name],
            "target": pool_rpc.UNIT_TARGET, "mode": "0644",
            "leg": pool_rpc.ADMIN_ID,
            "condition": "rpc-binary-staged",
        })
        steps.append({
            "kind": "unit-enable",
            "commands": [list(c) for c in POOL_RPC_ENABLE_COMMANDS],
            "live_only": True,
            "offline_equivalent": BOOTSTRAP_POOL_RPC_WANTS_LINK,
            "leg": pool_rpc.ADMIN_ID,
        })
    else:
        steps.append({
            "kind": "excluded",
            "asset": pool_rpc.UNIT_NAME,
            "target": pool_rpc.UNIT_TARGET,
            "condition": "named-pool-node",
            "reason": "pool-rpc is a per-node rendered unit for "
                      "the named pool nodes 9c00 and 9c2c only; "
                      "this node is not one of them",
            "leg": pool_rpc.ADMIN_ID,
        })
    return {
        "pack": "root-channel-provisioning-parity",
        "node_name": node_name,
        "console_requires": CONSOLE_REQUIRES,
        "console_admin_ops": sorted(CONSOLE_ADMIN_OPS),
        "preconditions": [
            "rpc binary staged in place at %s (existing "
            "SSH/staging path; neither the bundle nor provisioning "
            "delivers binaries)" % (pool_rpc.RPC_BINARY,)]
        + list(pool_rpc.PRECONDITIONS),
        "steps": steps,
    }
