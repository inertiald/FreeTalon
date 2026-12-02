"""Install/enable step for the node remote-recovery R1 pack.

The R1 pack (``pack`` / ``boot_confirm`` / ``link_guardian``) renders
the recovery files and pins the provisioning assets to those renders,
but rendering is not installation. This module is the install/enable
contract the two install paths execute:

  * ``firstboot.sh`` on a freshly installed node — fetch the assets,
    apply the sysctls, enable the boot-confirm timer, and install the
    watchdog drop-in ONLY where a watchdog device exists.
  * ``bootstrap.sh`` on an already-installed node, run from the
    provisioning stick — install the same files into the target root,
    enable the timer offline (a ``timers.target.wants`` symlink, the
    way ``systemctl enable`` does it), and let the sysctls take
    effect on the next boot via systemd-sysctl. The installer's
    kernel is not the node's kernel, so bootstrap never pretends to
    apply sysctls live.

Live enablement on already-joined nodes is NOT either script's job:
it rides the signed-bundle path (the console allowlist already covers
exactly these targets), and the console executes this plan's live
steps for the targets a bundle writes — the sysctl apply and the
timer enable — so a delivered pack is an enabled pack. Nothing here
touches a live node, a live network, or live sysctls — it is the
plan + the pinned commands, and the shell scripts are pinned to it
by tests.

Watchdog honesty (design Q1, live-verified on nodes #1/#3):
``kernel.panic=0`` / ``hung_task_panic=0`` were the pre-pack values
and there is NO ``/dev/watchdog*`` on those nodes, so no watchdog
layer exists there. The plan therefore carries the watchdog drop-in
as a conditional step whose exclusion is recorded, never smoothed
over.
"""

from __future__ import annotations

from typing import Any

from freetalon.recovery import boot_confirm, pack

# Provisioning asset name -> installed target path. The assets live
# under freetalon/provisioning/assets/http/console/ and are pinned
# byte-for-byte to the pack / boot_confirm renders by the R1 tests.
ASSET_TARGETS: dict[str, str] = {
    "60-freetalon-recovery.conf": pack.SYSCTL_TARGET,
    "60-freetalon-watchdog.conf": pack.WATCHDOG_TARGET,
    "freetalon-boot-confirm.service": (
        "/etc/systemd/system/" + boot_confirm.SERVICE_NAME),
    "freetalon-boot-confirm.timer": (
        "/etc/systemd/system/" + boot_confirm.TIMER_NAME),
    "49-freetalon-reboot.rules": pack.POLKIT_TARGET,
    "recovery-checklist.json": pack.CHECKLIST_TARGET,
}

WATCHDOG_ASSET = "60-freetalon-watchdog.conf"
POLKIT_ASSET = "49-freetalon-reboot.rules"
CHECKLIST_ASSET = "recovery-checklist.json"

# The sysctl apply step (firstboot, on the node's own running
# system). Bootstrap deliberately has no equivalent live step.
SYSCTL_APPLY_COMMAND: tuple[str, ...] = ("sysctl", "-p", pack.SYSCTL_TARGET)

# The timer enable steps (firstboot, live systemd).
TIMER_ENABLE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("systemctl", "daemon-reload"),
    ("systemctl", "enable", boot_confirm.TIMER_NAME),
)

# The offline equivalent for bootstrap: `systemctl enable` of a timer
# is exactly this symlink inside the target root.
BOOTSTRAP_TIMER_WANTS_LINK = (
    "/etc/systemd/system/timers.target.wants/" + boot_confirm.TIMER_NAME)


def build_install_plan(*, watchdog_available: bool) -> dict[str, Any]:
    """The ordered install/enable steps for one node.

    Pure: the same plan shape firstboot executes live and bootstrap
    executes against a target root. The watchdog step is present in
    both cases — as an install step when a device exists, and as an
    explicitly excluded step (with the reason) when it does not.
    The polkit reboot rule is unconditional: it is not a hardware
    layer, it is the operator's remote-recovery path, and polkitd
    picks up rules.d changes without any enable step.
    """
    steps: list[dict[str, Any]] = []
    for asset, target in ASSET_TARGETS.items():
        if asset == WATCHDOG_ASSET:
            if watchdog_available:
                steps.append({
                    "kind": "install-file", "asset": asset,
                    "target": target, "mode": "0644",
                    "condition": "watchdog-device-present",
                })
            else:
                steps.append({
                    "kind": "excluded", "asset": asset,
                    "target": target,
                    "condition": "watchdog-device-present",
                    "reason": "no /dev/watchdog* on this node; no "
                              "watchdog layer exists here",
                })
            continue
        steps.append({
            "kind": "install-file", "asset": asset,
            "target": target, "mode": "0644",
        })
        if target == pack.SYSCTL_TARGET:
            steps.append({
                "kind": "sysctl-apply",
                "command": list(SYSCTL_APPLY_COMMAND),
                "live_only": True,
                "deferred_note": "bootstrap installs the drop-in only; "
                                 "systemd-sysctl applies it on next boot",
            })
    steps.append({
        "kind": "timer-enable",
        "commands": [list(cmd) for cmd in TIMER_ENABLE_COMMANDS],
        "live_only": True,
        "offline_equivalent": BOOTSTRAP_TIMER_WANTS_LINK,
    })
    return {
        "pack": "self-recovery-r1-install",
        "watchdog_layer": bool(watchdog_available),
        "hard_hang_self_recovery": bool(watchdog_available),
        "steps": steps,
    }
