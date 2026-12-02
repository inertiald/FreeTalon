"""Self-recovery pack — R1 item 1 of the node remote-recovery design.

One pack of OS parameters, identical on every node, configured at
join and delivered either in the OS image or as a signed fleet
bundle (the bundle targets used here are in the node console's
allowlist: ``/etc/sysctl.d/*.conf``, ``/etc/systemd/system.conf.d/*.conf``,
``/etc/systemd/system/freetalon-*.{service,timer}``,
``/etc/polkit-1/rules.d/*freetalon*.rules`` and
``/etc/freetalon/*``):

  * ``kernel.panic=10`` — a panicked kernel reboots itself after
    10 s instead of hanging forever (live fleet at design time:
    ``kernel.panic=0``).
  * ``kernel.hung_task_panic=1`` and ``kernel.softlockup_panic=1`` —
    a wedged userspace / soft lockup becomes a panic, which the
    panic timer above then recovers from.
  * systemd runtime watchdog (``RuntimeWatchdogSec``) — enabled
    ONLY where a watchdog device exists. The design is explicit
    (Q1): node #2 exposed no ``/dev/watchdog*`` at survey time, so
    per-node verification decides whether this layer exists; the
    pack records the result in the join checklist instead of
    pretending the layer is fleet-wide.
  * pstore/ramoops kernel parameters — a wedged node returns WITH
    its crash record instead of rebooting silently.
  * polkit reboot authorization — the fleet node account may
    reboot / power off its own node non-interactively (logind
    actions only, no other user, no other action), so a remote
    operator can recover a node over SSH. Stock policy answers
    those actions with an interactive prompt, and an SSH session
    has no seat to answer it from: without this rule a live but
    wedged node is unreachable for the one action recovery needs
    (Pat's call, 2026-12-01, after survival-proof V1's
    state-node-reboot fault was blocked on exactly this).

Everything here is pure rendering + verification over injected
values, so the whole pack is testable off-node. OS parameters are
image parameters (design section 4): they re-render on the next LTS
from these constants, they are not product architecture.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

# The sysctl settings, in render order. Values are strings exactly as
# they land in /proc/sys.
SYSCTL_SETTINGS: tuple[tuple[str, str], ...] = (
    ("kernel.panic", "10"),
    ("kernel.hung_task_panic", "1"),
    ("kernel.softlockup_panic", "1"),
)

SYSCTL_TARGET = "/etc/sysctl.d/60-freetalon-recovery.conf"
WATCHDOG_TARGET = "/etc/systemd/system.conf.d/60-freetalon-watchdog.conf"
CHECKLIST_TARGET = "/etc/freetalon/recovery-checklist.json"

# User-configurable per site (design section 4); 30 s is the pack
# default, not a law.
DEFAULT_WATCHDOG_TIMEOUT = "30s"

# ramoops: reserve 1 MiB for the persistent crash log, 16 KiB per
# record. The address is deliberately NOT pinned: the kernel picks
# the region when only the size is given, which keeps the pack
# identical across node models with different memory maps.
RAMOOPS_PARAMS: tuple[tuple[str, str], ...] = (
    ("ramoops.mem_size", "1048576"),
    ("ramoops.record_size", "16384"),
    ("ramoops.console_size", "16384"),
)

_WATCHDOG_DEVICE_NAMES = ("watchdog", "watchdog0", "watchdog1")


def render_sysctl_conf(settings: Iterable[tuple[str, str]] = SYSCTL_SETTINGS) -> str:
    """The exact bytes of the pack's sysctl.d file."""
    lines = [
        "# FreeTalon node self-recovery pack (R1) — do not edit by hand;",
        "# rendered by freetalon.recovery.pack from the OS image parameters.",
        "# A panic, hung task, or soft lockup reboots the node on its own:",
        "# no recovery layer here depends on the network or on a human.",
    ]
    lines.extend("%s = %s" % (key, value) for key, value in settings)
    return "\n".join(lines) + "\n"


def parse_sysctl_conf(text: str) -> dict[str, str]:
    """Parse a sysctl.d-style file back into a settings dict."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def render_watchdog_conf(timeout: str = DEFAULT_WATCHDOG_TIMEOUT) -> str:
    """The exact bytes of the systemd manager watchdog drop-in."""
    return (
        "# FreeTalon node self-recovery pack (R1) — do not edit by hand;\n"
        "# rendered by freetalon.recovery.pack. Installed ONLY on nodes\n"
        "# where a watchdog device exists (see the recovery checklist).\n"
        "[Manager]\n"
        "RuntimeWatchdogSec=%s\n" % timeout
    )


# Operator remote-reboot authorization. The rule authorizes ONLY
# the fleet node account and ONLY logind's reboot / power-off
# actions; polkit evaluates it for the requesting subject, so the
# seat-less SSH session is covered while every other user and
# action keeps the stock policy.
POLKIT_TARGET = "/etc/polkit-1/rules.d/49-freetalon-reboot.rules"
POLKIT_NODE_USER = "node"
POLKIT_ACTIONS: tuple[str, ...] = (
    "org.freedesktop.login1.reboot",
    "org.freedesktop.login1.reboot-multiple-sessions",
    "org.freedesktop.login1.reboot-ignore-inhibit",
    "org.freedesktop.login1.power-off",
    "org.freedesktop.login1.power-off-multiple-sessions",
    "org.freedesktop.login1.power-off-ignore-inhibit",
)


def render_polkit_rules(user: str = POLKIT_NODE_USER) -> str:
    """The exact bytes of the pack's polkit rules file."""
    checks = " ||\n            ".join(
        'action.id == "%s"' % action for action in POLKIT_ACTIONS)
    return (
        "// FreeTalon node recovery (R1) — do not edit by hand;\n"
        "// rendered by freetalon.recovery.pack. The fleet node\n"
        "// account may reboot / power off its own node without an\n"
        "// interactive auth prompt, so a remote operator can\n"
        "// recover the node over SSH (nodes have no sudo, and an\n"
        "// SSH session has no seat for polkit to prompt). No other\n"
        "// user, no other action.\n"
        "polkit.addRule(function(action, subject) {\n"
        "    if (subject.user == \"%s\") {\n"
        "        if (%s) {\n"
        "            return polkit.Result.YES;\n"
        "        }\n"
        "    }\n"
        "});\n" % (user, checks)
    )


def ramoops_cmdline() -> str:
    """The ramoops kernel-command-line fragment for the image."""
    return " ".join("%s=%s" % pair for pair in RAMOOPS_PARAMS)


def parse_cmdline(cmdline: str) -> dict[str, str]:
    """Parse a kernel command line into key -> value (flags -> '')."""
    out: dict[str, str] = {}
    for token in cmdline.split():
        key, sep, value = token.partition("=")
        out[key] = value if sep else ""
    return out


def watchdog_status(device_names: Iterable[str]) -> dict[str, Any]:
    """Decide watchdog availability from present /dev basenames.

    ``device_names`` is whatever the caller found in /dev (or a
    fixture of it). The first watchdog device in pack order wins.
    """
    present = set(device_names)
    for name in _WATCHDOG_DEVICE_NAMES:
        if name in present:
            return {"available": True, "device": "/dev/" + name}
    return {"available": False, "device": None}


def verify_self_recovery(
    *,
    sysctl_values: Mapping[str, str],
    watchdog_devices: Iterable[str],
    cmdline: str,
    pstore_mounted: bool,
) -> dict[str, Any]:
    """The per-node join checklist record for the self-recovery pack.

    Every layer is checked against the live values the caller read;
    a layer that does not exist on this node model is recorded as
    absent, never smoothed over (design Q1).
    """
    watchdog = watchdog_status(watchdog_devices)
    cmdline_map = parse_cmdline(cmdline)
    checks: list[dict[str, Any]] = []
    for key, expected in SYSCTL_SETTINGS:
        actual = sysctl_values.get(key)
        checks.append(
            {"name": key, "expected": expected, "actual": actual,
             "ok": actual == expected}
        )
    checks.append(
        {"name": "watchdog_device", "expected": "present",
         "actual": watchdog["device"], "ok": watchdog["available"]}
    )
    checks.append(
        {"name": "runtime_watchdog",
         "expected": "armed" if watchdog["available"] else "unavailable",
         "actual": "armed" if watchdog["available"] else "unavailable",
         "ok": True}
    )
    for key, expected in RAMOOPS_PARAMS:
        actual = cmdline_map.get(key)
        checks.append(
            {"name": key, "expected": expected, "actual": actual,
             "ok": actual == expected}
        )
    checks.append(
        {"name": "pstore_mounted", "expected": True,
         "actual": bool(pstore_mounted), "ok": bool(pstore_mounted)}
    )
    return {
        "pack": "self-recovery-r1",
        "watchdog": watchdog,
        "checks": checks,
        "ok": all(check["ok"] for check in checks),
        # The honest ceiling for THIS node, stated in the record:
        # without a watchdog device a total hard hang still has no
        # self-recovery layer (design Q1/Q2 — the PDU layer is R3).
        "hard_hang_self_recovery": bool(watchdog["available"]),
    }


def render_checklist(watchdog_available: bool = False) -> str:
    """The exact bytes of the pack's recovery checklist file.

    The checklist is the pack's join/verify template: which layers
    this node shape carries and where they land. The default (no
    watchdog device) is the live fleet shape — nodes #1/#3 (and #2
    at survey time) expose no /dev/watchdog*, so the provisioning
    asset pinned to this render records watchdog_device_expected
    false honestly instead of claiming a layer that does not exist.
    """
    checklist = {
        "pack": "self-recovery-r1",
        "watchdog_device_expected": bool(watchdog_available),
        "ramoops_cmdline": ramoops_cmdline(),
        "sysctl_target": SYSCTL_TARGET,
        "polkit_target": POLKIT_TARGET,
    }
    return json.dumps(checklist, indent=2) + "\n"


def build_self_recovery_pack(
    *, watchdog_available: bool,
    watchdog_timeout: str = DEFAULT_WATCHDOG_TIMEOUT,
) -> dict[str, Any]:
    """Assemble the pack: target path -> file content, plus the
    checklist template the node's join/verify step fills in.

    The watchdog drop-in is included ONLY when the node has a
    watchdog device — arming RuntimeWatchdogSec with no device
    would log a failure on every boot and protect nothing.
    """
    files: dict[str, str] = {SYSCTL_TARGET: render_sysctl_conf()}
    if watchdog_available:
        files[WATCHDOG_TARGET] = render_watchdog_conf(watchdog_timeout)
    # The polkit rule is not hardware-dependent: every node gets
    # the operator's remote-reboot path.
    files[POLKIT_TARGET] = render_polkit_rules()
    files[CHECKLIST_TARGET] = render_checklist(watchdog_available)
    return {"files": files, "checklist": json.loads(files[CHECKLIST_TARGET])}
