#!/usr/bin/env python3
"""FreeTalon Node Console — the screen a fleet node shows on tty1.

Design contract (DESIGN.md §5-§7):
  * Autolaunches on tty1. NO login, NO shell, no way to fall through to
    one. This is the only thing a person at the node ever sees.
  * Written for a human with ZERO shell knowledge: plain language, big
    targets, yes/no guided diagnostics, and outcome codes to read out to
    the control side ("tell the control screen: NET-3").
  * Shows: node name, the compute|desktop mode flag, basic health, the
    node's MAC, and the pairing code — the join artifact (DESIGN.md §6).
  * stdlib only. Runs on a bare Ubuntu Server install.

Utility entry points (non-interactive, used by firstboot.sh):
  node_console.py --ensure-state   create pairing state if missing, print code
  node_console.py --show-code      print the current pairing code
  node_console.py --version        print the console version
  node_console.py --check-updates  run one fleet update cycle, print outcome

The console also carries the fleet update channel (DESIGN.md §13): it
runs as root, so it is the one component that can update the node —
signed bundles polled from the control side, verified before anything
is touched, staged, health-checked, swapped with backups kept, and
rolled back automatically if the new build does not come back clean.

Paths honour FREETALON_ETC / FREETALON_VAR so the console can be demoed
and tested without touching a real system layout.
"""

import argparse
import base64
import glob
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import string
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ETC = os.environ.get("FREETALON_ETC", "/etc/freetalon")
VAR = os.environ.get("FREETALON_VAR", "/var/lib/freetalon")
PAIRING_FILE = os.path.join(VAR, "pairing.json")
MODE_FILE = os.path.join(ETC, "mode")
NAME_FILE = os.path.join(ETC, "node-name")
MAC_FILE = os.path.join(ETC, "node-mac")
PAIRING_BASE = os.environ.get("FREETALON_PAIRING_BASE", "http://10.40.0.1")
BUNDLE_FILE = os.path.join(VAR, "bundle.json")
NODE_HOME = os.environ.get("FREETALON_NODE_HOME", "/home/node")
NODE_USER = "node"

# --------------------------------------------------------------------------
# Fleet update channel constants (DESIGN.md §13)
# --------------------------------------------------------------------------

CONSOLE_VERSION = "3.8"
# The fleet segment address of the control side. The pairing base is the
# provisioning segment (pre-join); updates are a post-join concern and
# live on the fleet segment, which has no gateway — the control side is
# on it directly, so no route is needed.
UPDATE_BASE = os.environ.get("FREETALON_UPDATE_BASE", "http://10.50.0.1")
UPDATE_DIR = os.path.join(VAR, "updates")
UPDATE_STATE_FILE = os.path.join(UPDATE_DIR, "state.json")
UPDATE_LOG_FILE = os.path.join(UPDATE_DIR, "update.log")
PENDING_FILE = os.path.join(UPDATE_DIR, "pending.json")
ROLLBACK_MARKER = os.path.join(UPDATE_DIR, "rolled-back.json")
PUBKEY_FILE = os.path.join(ETC, "fleet-pubkey")
LIB_DIR = "/usr/local/lib/freetalon"
ROLLBACK_SCRIPT = os.path.join(LIB_DIR, "update-rollback.sh")
# Sandbox/test hook: when set, bundle target paths resolve under this
# prefix and no system action (service restart, netplan apply, reboot)
# is taken — intents are recorded in the update state instead.
ROOT_PREFIX = os.environ.get("FREETALON_ROOT_PREFIX", "")
_SIGN_NAMESPACE = "freetalon-update"
_SIGN_PRINCIPAL = "freetalon-fleet"
# True when the console's state dir was redirected via FREETALON_VAR
# (demos and tests): the bundle file logic still runs, but nothing touches
# the real system — no chown to a real account, no systemctl.
_SANDBOXED = "FREETALON_VAR" in os.environ
# The updater's sandbox condition: state redirected or a root prefix set.
_UPDATE_SANDBOXED = _SANDBOXED or bool(ROOT_PREFIX)
# Applying a claimed bundle may enable/start ssh on the node. ON by
# default on a real node; tests export FREETALON_APPLY=0 and assert the
# file-writing logic against a temp home instead.
APPLY_BUNDLE = os.environ.get("FREETALON_APPLY", "1") != "0"

WORDS = [
    "KESTREL", "OTTER", "MAPLE", "CINDER", "HARBOR", "JUNIPER", "MAGNET",
    "PUMICE", "QUARTZ", "ROWAN", "SADDLE", "TIMBER", "UMBRA", "VELVET",
    "WALNUT", "YARROW", "ZEPHYR", "ANCHOR", "BIRCH", "COBALT",
]

# --------------------------------------------------------------------------
# State: pairing code + mode flag
# --------------------------------------------------------------------------

def _machine_id():
    # Demos and tests impersonate a node with FREETALON_MACHINE_ID; a
    # real node never sets it and reads /etc/machine-id as before.
    override = os.environ.get("FREETALON_MACHINE_ID")
    if override:
        return override
    for path in ("/etc/machine-id",):
        try:
            with open(path) as fh:
                return fh.read().strip()
        except OSError:
            pass
    return socket.gethostname()


def ensure_state():
    """Create pairing state if missing; return the state dict."""
    os.makedirs(VAR, exist_ok=True)
    if os.path.exists(PAIRING_FILE):
        try:
            with open(PAIRING_FILE) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            pass  # fall through and regenerate a corrupt file
    code = "%s-%04d" % (secrets.choice(WORDS), secrets.randbelow(10000))
    state = {
        "code": code,
        "nonce": secrets.token_hex(16),
        "machine_id": _machine_id(),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "claimed": False,
    }
    tmp = PAIRING_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, PAIRING_FILE)
    return state


def load_state():
    try:
        with open(PAIRING_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return ensure_state()


def mark_claimed():
    state = load_state()
    state["claimed"] = True
    with open(PAIRING_FILE, "w") as fh:
        json.dump(state, fh, indent=2)
    return state


def node_name():
    try:
        with open(NAME_FILE) as fh:
            name = fh.read().strip()
            if name:
                return name
    except OSError:
        pass
    return socket.gethostname()


def _default_route_iface():
    """Name of the interface carrying the IPv4 default route, or None."""
    try:
        with open("/proc/net/route") as fh:
            rows = fh.readlines()[1:]
    except OSError:
        return None
    for row in rows:
        fields = row.split()
        if len(fields) > 1 and fields[1] == "00000000":
            return fields[0]
    return None


def _iface_mac(name):
    try:
        with open("/sys/class/net/%s/address" % name) as fh:
            mac = fh.read().strip()
    except OSError:
        return None
    return mac if mac and mac != "00:00:00:00:00:00" else None


# Management-class NIC drivers: the interfaces allowed to carry the
# node's management address. Onboard gigabit (igc / e1000e / igb) and
# USB network adapters (r8152 / ax88179_178a / cdc_ether / cdc_ncm) and
# virtual NICs (virtio_net / e1000 -- QEMU test nodes, added
# 2026-11-29 on Pat's direction). The 100G
# fabric drivers (ice / mlx5_core) are deliberately absent: a fabric
# port must never become the node's reported management interface.
MGMT_DRIVERS = frozenset([
    "igc", "e1000e", "igb", "r8152", "ax88179_178a", "cdc_ether", "cdc_ncm",
    "virtio_net", "e1000",
])


def _iface_driver(name):
    try:
        return os.path.basename(
            os.readlink("/sys/class/net/%s/device/driver" % name))
    except OSError:
        return None


def _is_mgmt_iface(name):
    return _iface_driver(name) in MGMT_DRIVERS


def node_mac():
    # Preference (fixed 2026-11-26; management-scoped 2026-11-28):
    # (1) the interface carrying the default route, if it is a
    # management-class NIC (MGMT_DRIVERS); (2) any management-class
    # wired NIC; (3) the MAC firstboot recorded; (4) any other
    # ethernet. The route pick is driver-scoped because a default
    # route over a 100G fabric port must not make that port the
    # node's reported management MAC -- fabric is reserved for the
    # static ring config. The old glob-order pick returned node #1's
    # first fabric port (enp1s0f0np0 sorts before the onboard
    # enp89s0), so the node registered with 6c:fe:54:8c:64:38
    # instead of 1c:69:7a:d9:8a:bf. machine_id remains the primary
    # identity; this only fixes the reported MAC field.
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        names = []
    route_iface = _default_route_iface()
    if route_iface and _is_mgmt_iface(route_iface):
        mac = _iface_mac(route_iface)
        if mac:
            return mac
    for name in names:
        if _is_mgmt_iface(name):
            mac = _iface_mac(name)
            if mac:
                return mac
    try:
        with open(MAC_FILE) as fh:
            mac = fh.read().strip()
            if mac:
                return mac
    except OSError:
        pass
    for name in names:
        if name.startswith("e"):
            mac = _iface_mac(name)
            if mac:
                return mac
    return "unknown"


def mode_flag():
    try:
        with open(MODE_FILE) as fh:
            mode = fh.read().strip().lower()
            if mode in ("compute", "desktop"):
                return mode
    except OSError:
        pass
    return "compute"


def set_mode_flag(mode):
    os.makedirs(ETC, exist_ok=True)
    with open(MODE_FILE, "w") as fh:
        fh.write(mode + "\n")


# --------------------------------------------------------------------------
# Health snapshot — everything read live, nothing cached from boot.
# --------------------------------------------------------------------------

def _uptime():
    try:
        with open("/proc/uptime") as fh:
            secs = float(fh.read().split()[0])
    except (OSError, ValueError):
        return "unknown"
    days, rem = divmod(int(secs), 86400)
    hrs, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days:
        return "%dd %dh %dm" % (days, hrs, mins)
    if hrs:
        return "%dh %dm" % (hrs, mins)
    return "%dm" % mins


def _uptime_s():
    try:
        with open("/proc/uptime") as fh:
            return int(float(fh.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def _disk():
    try:
        use = shutil.disk_usage("/")
        free_gb = use.free / (1024 ** 3)
        pct = 100 - int(use.free * 100 / use.total)
        return "%d%% full, %.0f GB free" % (pct, free_gb)
    except OSError:
        return "unknown"


def _disk_pct():
    try:
        use = shutil.disk_usage("/")
        return round(100.0 * use.used / use.total, 1)
    except OSError:
        return None


def _memory():
    try:
        info = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    info[key] = int(rest.split()[0])
        used = 100 - int(info["MemAvailable"] * 100 / info["MemTotal"])
        return "%d%% used" % used
    except (OSError, KeyError, ValueError):
        return "unknown"


def _temp():
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            with open(path) as fh:
                milli = int(fh.read().strip())
            if milli > 0:
                return "%.0f C" % (milli / 1000.0)
        except (OSError, ValueError):
            continue
    return "no sensor"


def _ipv4(iface):
    """Best-effort IPv4 for an interface via ioctl; '' if none."""
    import fcntl
    import struct
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        packed = struct.pack("256s", iface[:15].encode())
        addr = fcntl.ioctl(sock.fileno(), 0x8915, packed)[20:24]
        return socket.inet_ntoa(addr)
    except OSError:
        return ""


def _network():
    lines = []
    for iface in sorted(os.listdir("/sys/class/net")):
        if iface == "lo":
            continue
        try:
            with open("/sys/class/net/%s/operstate" % iface) as fh:
                state = fh.read().strip()
        except OSError:
            state = "unknown"
        try:
            with open("/sys/class/net/%s/carrier" % iface) as fh:
                carrier = fh.read().strip()
        except OSError:
            carrier = ""
        # The node's link is ANY interface with carrier (2026-11-28):
        # a cable moved to a USB adapter after an onboard-jack
        # failure is a live link, and this display must say so. All
        # interfaces are listed; the label follows carrier first,
        # operstate second (some drivers report operstate "unknown"
        # while carrier is up).
        up = carrier == "1" or state == "up"
        ip = _ipv4(iface) if up else ""
        if up:
            label = "connected"
        elif carrier == "0" or state == "down":
            label = "no cable / link down"
        else:
            label = state
        lines.append("%s: %s%s" % (iface, label,
                                   (" (%s)" % ip) if ip else ""))
    return lines or ["no network interfaces found"]


def health_lines():
    return [
        ("Uptime", _uptime()),
        ("Disk", _disk()),
        ("Memory", _memory()),
        ("CPU temp", _temp()),
    ]


# --------------------------------------------------------------------------
# Link guardian (recovery R1, install/enable step). The console is a
# single stdlib file on nodes, so this is a self-contained mirror of
# freetalon/recovery/link_guardian.py -- same classification, same
# debounce/cooldown state machine, pinned by tests so the two cannot
# drift silently. It runs inside the update poll loop
# (run_update_cycle): every poll folds a fresh interface report into
# the guardian, and a "redhcp" decision re-runs netplan apply so the
# surviving management interfaces pick up DHCP. Fabric interfaces
# (ice / mlx5_core) are never management candidates and never acted
# on. The guardian itself only decides; _netplan_apply acts, and it
# already records an intent instead of acting when sandboxed.
# --------------------------------------------------------------------------

FABRIC_DRIVERS = frozenset(["ice", "mlx5_core"])
GUARDIAN_DEBOUNCE_SECONDS = 30.0
GUARDIAN_COOLDOWN_SECONDS = 300.0


def _iface_field(name, field):
    try:
        with open("/sys/class/net/%s/%s" % (name, field)) as fh:
            return fh.read().strip()
    except OSError:
        return None


def _link_entry(name, driver=None, carrier=None, operstate=None,
                ipv4_addresses=(), is_default_route=False):
    """One interface's guardian report entry, classified by driver."""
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


def _link_report_from_entries(entries):
    """Assemble a report: the addressed management interface (the one
    holding an IPv4 address; the default-route holder wins) and the
    survivors a guardian could re-DHCP onto. Fabric excluded."""
    ifaces = sorted((dict(e) for e in entries), key=lambda e: e["name"])
    addressed = None
    for entry in ifaces:
        if entry["is_mgmt"] and entry["has_address"]:
            if addressed is None or (
                entry["is_default_route"]
                and not addressed["is_default_route"]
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


def _link_interface_report():
    """Read a live report from sysfs + the console's IPv4 reader.
    Read-only: this never changes any interface."""
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        names = []
    route_iface = _default_route_iface()
    entries = []
    for name in names:
        if name == "lo":
            continue
        carrier = _iface_field(name, "carrier")
        operstate = _iface_field(name, "operstate")
        up = carrier == "1" or operstate == "up"
        ip = _ipv4(name) if up else ""
        entries.append(_link_entry(
            name, driver=_iface_driver(name), carrier=carrier,
            operstate=operstate,
            ipv4_addresses=(ip,) if ip else (),
            is_default_route=(name == route_iface)))
    return _link_report_from_entries(entries)


class _LinkGuardian:
    """Debounced self-heal decisions over successive reports."""

    def __init__(self, debounce_seconds=GUARDIAN_DEBOUNCE_SECONDS,
                 cooldown_seconds=GUARDIAN_COOLDOWN_SECONDS):
        self.debounce_seconds = float(debounce_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self._healthy_iface = None
        self._loss_since = None
        self._loss_iface = None
        self._last_action_at = None
        self._escalated_for_loss = False

    def observe(self, report, now, dhcp_runner=None):
        addressed = report.get("addressed_interface")
        if addressed is not None:
            was_lost = self._loss_since is not None
            self._healthy_iface = addressed
            self._loss_since = None
            self._loss_iface = None
            self._escalated_for_loss = False
            return {"action": "none", "addressed_interface": addressed,
                    "recovered": was_lost}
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
            return {"action": "redhcp",
                    "reason": "addressed-interface-lost",
                    "lost_interface": self._loss_iface,
                    "interfaces": survivors}
        if not self._escalated_for_loss:
            self._escalated_for_loss = True
            return {"action": "escalate",
                    "reason": "no-surviving-interface",
                    "lost_interface": self._loss_iface}
        return {"action": "wait", "reason": "escalated",
                "lost_interface": self._loss_iface}


_LINK_GUARDIAN = _LinkGuardian()


def _guardian_dhcp_runner(survivors):
    _update_log("link guardian: re-DHCP via netplan apply on "
                "survivors %s" % ",".join(survivors))
    _netplan_apply()


def run_link_guardian_cycle(now=None, report=None, guardian=None,
                            dhcp_runner=None):
    """One guardian step of the poll loop. Never raises into the
    caller beyond what observe does with the injected runner; the
    poll loop additionally guards the call. Returns the action dict,
    with the report folded in for logging/tests."""
    if report is None:
        report = _link_interface_report()
    if guardian is None:
        guardian = _LINK_GUARDIAN
    if dhcp_runner is None:
        dhcp_runner = _guardian_dhcp_runner
    out = guardian.observe(
        report, now=time.time() if now is None else now,
        dhcp_runner=dhcp_runner)
    if out.get("action") in ("redhcp", "escalate"):
        _update_log("link guardian: %s (%s) lost=%s survivors=%s"
                    % (out.get("action"), out.get("reason"),
                       out.get("lost_interface"),
                       ",".join(report.get("survivors") or []) or "none"))
    result = dict(out)
    result["report"] = report
    return result


# --------------------------------------------------------------------------
# Root LV grow (fleet sizing standard): the root LV spans its volume
# group minus a 10 GiB reserve. Autoinstalls land with the Ubuntu
# default layout (a 100 GiB root LV on a 1 TB disk, the rest of the
# VG unallocated) because the grow was a hand step in the first three
# joins and existed nowhere in the automation. New installs grow
# themselves in firstboot.sh; a node that predates that (or missed
# it) is fixed by shipping the flag file /etc/freetalon/grow-root —
# an allowed bundle target — after which one poll cycle grows the
# LV and the filesystem online, verifies by read-back, and drops
# the done-marker /var/lib/freetalon/grow-root.done. The marker is
# written ONLY on verified success; any failure logs loudly and
# leaves the flag for a later cycle. Nothing here may take the
# console down: the poll loop guards the call, and the cycle itself
# never raises.
# --------------------------------------------------------------------------

GROW_FLAG = os.path.join(ETC, "grow-root")
GROW_DONE = os.path.join(VAR, "grow-root.done")
GROW_RESERVE_BYTES = 10 * 1024 ** 3
# An LV within this of the target counts as already sized (PE
# rounding lands within a few MiB of the requested size).
GROW_TOLERANCE_BYTES = 512 * 1024 ** 2
# A grown filesystem reports under its LV by its metadata
# overhead — small in absolute terms on a small LV, ~1.6% of the
# LV at the fleet's ~1 TB scale (measured live 2026-12-04: a
# 15.3 GiB gap on a 941 GiB ext4). The verification read-back
# therefore allows the larger of a fixed floor and 1/32 of the LV.
GROW_FS_SLACK_BYTES = 2 * 1024 ** 3
_GROW_LOGGED_SKIPS = set()


def _grow_target_bytes(vg_size, reserve=GROW_RESERVE_BYTES):
    """Target root-LV size for a VG of vg_size bytes, or None when
    the VG cannot hold the reserve and still be worth growing into
    (a tiny or odd VG is not ours to resize)."""
    if vg_size is None or vg_size <= reserve:
        return None
    return vg_size - reserve


def _grow_decision(lv_size, vg_size):
    """Pure sizing decision. Returns ("grow", target) when the LV
    is below target by more than the tolerance, ("sized", target)
    when it is already there, and ("skip", reason) when no safe
    target exists. Growing is the only mutation ever chosen — an
    LV at or above target is "sized", never shrunk."""
    target = _grow_target_bytes(vg_size)
    if target is None:
        return ("skip", "vg-too-small")
    if lv_size >= target - GROW_TOLERANCE_BYTES:
        return ("sized", target)
    return ("grow", target)


def _grow_run(argv, runner=None):
    """Run one command, returning (rc, combined output). The runner
    is injectable so tests never touch a real system."""
    if runner is not None:
        return runner(argv)
    import subprocess
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=180)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "command failed to run: %r" % (exc,)


def _probe_root_lv(runner=None):
    """Read back the root filesystem's LV layout, or None when the
    layout is not the fleet standard one (root not on LVM, probe
    tools missing, output unparseable). Returning None is the safe
    answer everywhere it happens: the grow skips, never guesses."""
    rc, out = _grow_run(["findmnt", "-no", "SOURCE,FSTYPE", "/"],
                        runner=runner)
    if rc != 0:
        return None
    fields = out.split()
    if len(fields) < 2 or not fields[0].startswith("/dev/mapper/"):
        return None
    lv_path, fstype = fields[0], fields[1]
    rc, out = _grow_run(
        ["lvs", "--noheadings", "--units", "B", "--nosuffix",
         "-o", "lv_size,vg_name", lv_path], runner=runner)
    if rc != 0:
        return None
    fields = out.split()
    if len(fields) < 2:
        return None
    try:
        lv_size = int(fields[0])
    except ValueError:
        return None
    vg_name = fields[1]
    rc, out = _grow_run(
        ["vgs", "--noheadings", "--units", "B", "--nosuffix",
         "-o", "vg_size", vg_name], runner=runner)
    if rc != 0:
        return None
    try:
        vg_size = int(out.split()[0])
    except (ValueError, IndexError):
        return None
    return {"lv_path": lv_path, "fstype": fstype, "lv_size": lv_size,
            "vg_name": vg_name, "vg_size": vg_size}


def _grow_skip_once(key, message):
    """Log a permanent skip once per console run, not once per poll:
    a layout that cannot be grown will still be un-growable in five
    minutes, and the update log should say so once, loudly."""
    if key in _GROW_LOGGED_SKIPS:
        return
    _GROW_LOGGED_SKIPS.add(key)
    _update_log(message)


def _grow_mark_done(probe, target, fs_total):
    record = {
        "lv_path": probe["lv_path"],
        "vg_name": probe["vg_name"],
        "lv_size": probe["lv_size"],
        "vg_size": probe["vg_size"],
        "target": target,
        "fs_total": fs_total,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        os.makedirs(VAR, exist_ok=True)
        done_path = _target_path(GROW_DONE)
        tmp = done_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(record, fh, indent=2)
        os.replace(tmp, done_path)
    except OSError as exc:
        _update_log("grow-root: done-marker write failed: %r" % (exc,))


def run_grow_root_cycle(runner=None, statvfs=None):
    """One grow step of the poll loop. Never raises. Returns a short
    outcome word: sandboxed / done / no-flag / skip-layout /
    skip-fstype / skip / grown / sized / unverified / failed /
    error."""
    try:
        return _grow_root_cycle(runner=runner, statvfs=statvfs)
    except Exception as exc:  # weather, not an error worth dying for
        _update_log("grow-root: cycle failed: %r" % (exc,))
        return "error"


def _grow_root_cycle(runner=None, statvfs=None):
    if _UPDATE_SANDBOXED:
        return "sandboxed"
    if os.path.exists(_target_path(GROW_DONE)):
        return "done"
    if not os.path.exists(_target_path(GROW_FLAG)):
        return "no-flag"
    probe = _probe_root_lv(runner=runner)
    if probe is None:
        _grow_skip_once(
            "layout",
            "grow-root: root filesystem is not on a standard LVM "
            "layout; skipping (flag left in place)")
        return "skip-layout"
    action, target = _grow_decision(probe["lv_size"], probe["vg_size"])
    if action == "skip":
        _grow_skip_once(
            "target:%s" % (target,),
            "grow-root: no safe grow target (%s, vg_size=%d); "
            "skipping (flag left in place)" % (target, probe["vg_size"]))
        return "skip"
    if probe["fstype"] not in ("ext2", "ext3", "ext4", "xfs"):
        _grow_skip_once(
            "fstype:%s" % (probe["fstype"],),
            "grow-root: unsupported root filesystem %s; skipping "
            "(flag left in place)" % (probe["fstype"],))
        return "skip-fstype"
    if action == "grow":
        _update_log(
            "grow-root: growing %s from %d to %d bytes (VG %s is %d, "
            "reserve %d)" % (probe["lv_path"], probe["lv_size"], target,
                             probe["vg_name"], probe["vg_size"],
                             GROW_RESERVE_BYTES))
        rc, out = _grow_run(
            ["lvextend", "--size", "%dB" % (target,), probe["lv_path"]],
            runner=runner)
        if rc != 0:
            _update_log("grow-root: lvextend failed (rc=%d): %s"
                        % (rc, out.strip()))
            return "failed"
        if probe["fstype"] == "xfs":
            rc, out = _grow_run(["xfs_growfs", "/"], runner=runner)
        else:
            rc, out = _grow_run(["resize2fs", probe["lv_path"]],
                                runner=runner)
        if rc != 0:
            _update_log("grow-root: filesystem grow failed (rc=%d): %s"
                        % (rc, out.strip()))
            return "failed"
    # Verify by read-back before claiming anything: the LV must be
    # at target and the mounted filesystem must have grown with it.
    after = _probe_root_lv(runner=runner)
    if after is None:
        _update_log("grow-root: verification probe failed; will "
                    "retry on a later cycle")
        return "unverified"
    vfs = (statvfs or os.statvfs)("/")
    fs_total = vfs.f_blocks * vfs.f_frsize
    fs_slack = max(GROW_FS_SLACK_BYTES, after["lv_size"] // 32)
    if (after["lv_size"] >= target - GROW_TOLERANCE_BYTES
            and fs_total >= after["lv_size"] - fs_slack):
        _grow_mark_done(after, target, fs_total)
        _update_log(
            "grow-root: verified: %s lv_size=%d fs_total=%d "
            "target=%d; done-marker written"
            % (after["lv_path"], after["lv_size"], fs_total, target))
        return "grown" if action == "grow" else "sized"
    _update_log(
        "grow-root: verification failed: lv_size=%d fs_total=%d "
        "target=%d; will retry on a later cycle"
        % (after["lv_size"], fs_total, target))
    return "unverified"


# --------------------------------------------------------------------------
# Pairing poll (DESIGN.md §6): 404 = waiting, 200 = claimed once, 410 = gone.
# --------------------------------------------------------------------------

def poll_pairing(code):
    url = "%s/pairing/%s" % (PAIRING_BASE.rstrip("/"), code)
    req = urllib.request.Request(url, headers={"User-Agent": "freetalon-node-console"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = resp.read().decode("utf-8", "replace")
            return ("claimed", body)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return ("waiting", "")
        if err.code == 410:
            return ("gone", "")
        return ("error", "control side answered %d" % err.code)
    except (urllib.error.URLError, OSError) as err:
        return ("unreachable", str(err))




# --------------------------------------------------------------------------
# Self-registration + bundle consumption (DESIGN.md §6). The console used
# to only poll; the control side had to register the code by hand, and a
# claiming poll's credentials were thrown away. Both halves live here now.
# --------------------------------------------------------------------------

def register_pairing(state):
    """Best-effort self-registration: announce this node's code to the
    control side so it exists there before anyone confirms it. The server
    treats re-registration of a live record as idempotent (200; 201 when
    created). Silent on ANY failure — the node may be offline, and the
    human read-the-code flow must never depend on this succeeding."""
    payload = {
        "code": state.get("code"),
        "nonce": state.get("nonce"),
        "machine_id": state.get("machine_id"),
        "hostname": node_name(),
        "mac": node_mac(),
    }
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "%s/pairing/register" % PAIRING_BASE.rstrip("/"),
            data=data,
            headers={"User-Agent": "freetalon-node-console",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            resp.read()
        return True
    except Exception:
        return False


def _record_apply(status):
    """Note the bundle-apply outcome in the pairing state file."""
    try:
        state = load_state()
        state["apply_status"] = status
        with open(PAIRING_FILE, "w") as fh:
            json.dump(state, fh, indent=2)
    except OSError:
        pass


def apply_bundle(body):
    """Consume the credentials bundle carried by a claiming poll.

    The server hands the credentials out exactly once, so the raw poll
    body is persisted to bundle.json (0600) BEFORE anything is applied —
    the node's copy is the only copy. Then what the console understands
    is applied:

      credentials.ssh_authorized_keys: a list of public-key strings,
        written to the node user's ~/.ssh/authorized_keys (dir 0700,
        file 0600, owned by that user), after which ssh is enabled and
        started so the control side can actually sign in.

    Unknown credential keys are ignored. Returns an outcome code —
    "ok", "empty" (nothing applicable in the bundle), or "failed" —
    and never raises.
    """
    try:
        bundle = json.loads(body)
    except (ValueError, TypeError):
        return "failed"
    try:
        os.makedirs(VAR, exist_ok=True)
        tmp = BUNDLE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, BUNDLE_FILE)
    except OSError:
        return "failed"
    creds = bundle.get("credentials") if isinstance(bundle, dict) else None
    if not isinstance(creds, dict):
        return "empty"
    keys = creds.get("ssh_authorized_keys")
    if not isinstance(keys, list):
        return "empty"
    keys = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
    if not keys:
        return "empty"
    try:
        ssh_dir = os.path.join(NODE_HOME, ".ssh")
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(ssh_dir, 0o700)
        except OSError:
            pass
        auth = os.path.join(ssh_dir, "authorized_keys")
        existing = []
        if os.path.exists(auth):
            with open(auth) as fh:
                existing = [ln.rstrip("\n") for ln in fh if ln.strip()]
        merged = existing + [k for k in keys if k not in existing]
        with open(auth, "w") as fh:
            fh.write("\n".join(merged) + "\n")
        os.chmod(auth, 0o600)
        if not _SANDBOXED:
            try:
                import pwd
                entry = pwd.getpwnam(NODE_USER)
                if os.path.isdir(NODE_HOME):
                    os.chown(NODE_HOME, entry.pw_uid, entry.pw_gid)
                os.chown(ssh_dir, entry.pw_uid, entry.pw_gid)
                os.chown(auth, entry.pw_uid, entry.pw_gid)
            except (KeyError, OSError):
                pass  # account absent (demo/sandbox): skip ownership
        if APPLY_BUNDLE and not _SANDBOXED and os.geteuid() == 0:
            import subprocess
            for args in (["systemctl", "enable", "ssh"],
                         ["systemctl", "start", "ssh"]):
                try:
                    subprocess.run(args, timeout=15,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                except Exception:
                    pass  # ssh state is recoverable; the keys are the join
    except OSError:
        return "failed"
    return "ok"


def check_pairing_now(state):
    """One [C]heck: re-announce the code, poll once, and if the poll
    claims, persist + apply the bundle before marking the node claimed.

    Returns (result, detail, outcome): result/detail from poll_pairing;
    outcome is apply_bundle's code when claimed, else None."""
    register_pairing(state)
    result, detail = poll_pairing(state["code"])
    outcome = None
    if result == "claimed":
        outcome = apply_bundle(detail)
        try:
            mark_claimed()
        except OSError:
            pass
        _record_apply(outcome)
    return result, detail, outcome


# --------------------------------------------------------------------------
# Fleet update channel (DESIGN.md §13). The console runs as root, so it
# is the one component that can update the node itself. A background
# thread polls the control side for a signed bundle addressed to this
# machine-id; nothing is staged, let alone applied, unless the bundle's
# SSHSIG signature verifies against the fleet public key AND every file
# matches its manifest hash. Application is stage -> probe -> backup ->
# arm rollback -> swap -> restart -> confirm-at-startup, so a build
# that does not come back clean restores the previous files on its own.
# --------------------------------------------------------------------------

def _update_log(message):
    try:
        os.makedirs(UPDATE_DIR, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(UPDATE_LOG_FILE, "a") as fh:
            fh.write("%s %s\n" % (stamp, message))
    except OSError:
        pass


def _load_update_state():
    try:
        with open(UPDATE_STATE_FILE) as fh:
            state = json.load(fh)
            if isinstance(state, dict):
                return state
    except (OSError, ValueError):
        pass
    return {}


def _save_update_state(state):
    try:
        os.makedirs(UPDATE_DIR, exist_ok=True)
        tmp = UPDATE_STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, UPDATE_STATE_FILE)
    except OSError:
        pass


def _target_path(path):
    """Resolve a bundle target path, honouring the sandbox root prefix."""
    return (ROOT_PREFIX + path) if ROOT_PREFIX else path


def _record_intent(state, intent):
    state.setdefault("intents", []).append(intent)
    _save_update_state(state)


def _http_json(url, payload=None, timeout=5):
    """GET (payload None) or POST a JSON body. Returns (status, parsed);
    status is None when the control side cannot be reached at all."""
    data = None
    headers = {"User-Agent": "freetalon-node-console"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, headers=headers,
        method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, None
    except urllib.error.HTTPError as err:
        return err.code, None
    except (urllib.error.URLError, OSError):
        return None, None


def fetch_update_bundle():
    url = "%s/fleet/updates/%s" % (UPDATE_BASE.rstrip("/"), _machine_id())
    status, body = _http_json(url)
    if status == 200 and isinstance(body, dict):
        return body
    return None


def _allowed_target(path):
    """Bundle targets are confined to the node's own managed files —
    defense in depth behind the signature: even a validly signed
    bundle cannot write outside the console's own house."""
    for prefix in ("/usr/local/lib/freetalon/", "/etc/freetalon/"):
        if path.startswith(prefix):
            rest = path[len(prefix):]
            return bool(rest) and "/" not in rest
    if path.startswith("/etc/netplan/"):
        rest = path[len("/etc/netplan/"):]
        return rest.endswith(".yaml") and "/" not in rest
    # Node self-recovery pack targets (recovery R1, design 2026-11-30):
    # the pack's sysctl drop-in, its systemd manager watchdog drop-in,
    # and the boot confirm-or-restore units. Single filename only,
    # fixed suffixes, and the units must carry the freetalon- prefix —
    # a signed bundle still cannot touch another service's unit, a
    # sysctl file of any other shape, or anything outside these dirs.
    if path.startswith("/etc/sysctl.d/"):
        rest = path[len("/etc/sysctl.d/"):]
        return rest.endswith(".conf") and "/" not in rest
    if path.startswith("/etc/systemd/system.conf.d/"):
        rest = path[len("/etc/systemd/system.conf.d/"):]
        return rest.endswith(".conf") and "/" not in rest
    if path.startswith("/etc/systemd/system/"):
        rest = path[len("/etc/systemd/system/"):]
        return (rest.startswith("freetalon-")
                and (rest.endswith(".service") or rest.endswith(".timer"))
                and "/" not in rest)
    # Operator remote-reboot authorization (recovery R1, Pat
    # 2026-12-01): the pack's polkit rule, and only that shape —
    # the filename must carry the freetalon name and the .rules
    # suffix, so a signed bundle cannot drop an arbitrary polkit
    # rule for other software or other users.
    if path.startswith("/etc/polkit-1/rules.d/"):
        rest = path[len("/etc/polkit-1/rules.d/"):]
        return (rest.endswith(".rules") and "freetalon" in rest
                and "/" not in rest)
    return False


def _verify_signature(canonical_bytes, signature):
    """Verify an SSHSIG signature with ssh-keygen against the fleet
    public key (the stdlib has no Ed25519; ssh-keygen is on every node
    because sshd is). Raises ValueError on any failure."""
    import subprocess
    try:
        with open(PUBKEY_FILE) as fh:
            fields = fh.read().split()
    except OSError:
        raise ValueError("fleet public key is not installed")
    if len(fields) < 2:
        raise ValueError("fleet public key is malformed")
    with tempfile.TemporaryDirectory() as tmp:
        signers = os.path.join(tmp, "allowed_signers")
        with open(signers, "w") as fh:
            fh.write("%s %s %s\n" % (_SIGN_PRINCIPAL, fields[0], fields[1]))
        sig_path = os.path.join(tmp, "manifest.sig")
        with open(sig_path, "w") as fh:
            fh.write(signature)
        proc = subprocess.run(
            ["ssh-keygen", "-Y", "verify",
             "-f", signers,
             "-I", _SIGN_PRINCIPAL,
             "-n", _SIGN_NAMESPACE,
             "-s", sig_path],
            input=canonical_bytes, capture_output=True, timeout=20)
    if proc.returncode != 0:
        raise ValueError("bundle signature does not verify")


def verify_update_bundle(bundle):
    """Return (manifest, {name: bytes}) for a bundle that passes every
    check, or raise ValueError. Checks, in order: shape, addressing
    (this machine-id), canonical form, per-file size + SHA-256, target
    allowlist, and finally the signature over the canonical manifest."""
    manifest = bundle.get("manifest")
    canonical = bundle.get("manifest_canonical")
    signature = bundle.get("signature")
    blobs = bundle.get("files")
    if not isinstance(manifest, dict) or not isinstance(canonical, str) \
            or not isinstance(signature, str) or not isinstance(blobs, dict):
        raise ValueError("bundle is missing pieces")
    if manifest.get("machine_id") != _machine_id():
        raise ValueError("bundle is addressed to a different node")
    recomputed = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    if recomputed != canonical:
        raise ValueError("manifest does not match its canonical form")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("manifest names no files")
    files = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("manifest file entry is malformed")
        name = entry.get("name")
        path = entry.get("path") or ""
        if not _allowed_target(path):
            raise ValueError("target path is not on the allowlist: %s" % path)
        blob = blobs.get(name)
        if not isinstance(blob, str):
            raise ValueError("bundle is missing file %s" % name)
        try:
            data = base64.b64decode(blob, validate=True)
        except (ValueError, TypeError):
            raise ValueError("file %s is not valid base64" % name)
        if len(data) != entry.get("size"):
            raise ValueError("file %s size mismatch" % name)
        if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            raise ValueError("file %s hash mismatch" % name)
        files[name] = data
    _verify_signature(canonical.encode("utf-8"), signature)
    return manifest, files


def _probe_console(staged_path, expected_version):
    """Run the staged console's --version in a scratch sandbox. A build
    that cannot even start — syntax error, import failure — fails here,
    before anything on the node is touched."""
    import subprocess
    env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        env["FREETALON_ETC"] = os.path.join(tmp, "etc")
        env["FREETALON_VAR"] = os.path.join(tmp, "var")
        env["FREETALON_APPLY"] = "0"
        env.pop("FREETALON_ROOT_PREFIX", None)
        proc = subprocess.run(
            [sys.executable, staged_path, "--version"],
            capture_output=True, text=True, timeout=20, env=env)
    if proc.returncode != 0:
        raise ValueError("staged console does not run (exit %d)" % proc.returncode)
    if expected_version and proc.stdout.strip() != expected_version:
        raise ValueError(
            "staged console reports %r, manifest says %r"
            % (proc.stdout.strip(), expected_version))


def _validate_netplan(staged_by_target):
    """Parse staged netplan files in a scratch root before any swap:
    a netplan the node cannot parse must never reach /etc/netplan."""
    import subprocess
    targets = {p: s for p, s in staged_by_target.items()
               if p.startswith("/etc/netplan/")}
    if not targets:
        return
    with tempfile.TemporaryDirectory() as tmp:
        dest_dir = os.path.join(tmp, "etc", "netplan")
        os.makedirs(dest_dir)
        for target, staged in targets.items():
            shutil.copyfile(staged, os.path.join(dest_dir,
                                                 os.path.basename(target)))
        proc = subprocess.run(
            ["netplan", "generate", "--root-dir", tmp],
            capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise ValueError("staged netplan does not parse: %s"
                         % (proc.stderr.strip()[:200]))


def _arm_rollback_timer():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "arm-rollback")
        return
    import subprocess
    try:
        subprocess.run(
            ["systemd-run", "--on-active=90s", ROLLBACK_SCRIPT],
            capture_output=True, timeout=15)
    except Exception:
        _update_log("WARNING: could not arm the rollback timer")


def _restart_console():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "restart-console")
        return
    import subprocess
    try:
        subprocess.Popen(
            ["systemctl", "restart", "freetalon-node-console.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        _update_log("WARNING: console restart could not be launched")


def _netplan_apply():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "netplan-apply")
        return
    import subprocess
    try:
        proc = subprocess.run(["netplan", "apply"],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            _update_log("netplan apply failed: %s" % proc.stderr.strip()[:200])
    except Exception as exc:
        _update_log("netplan apply errored: %r" % (exc,))


def _schedule_reboot():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "reboot")
        return
    import subprocess
    try:
        subprocess.run(
            ["systemd-run", "--on-active=30s", "systemctl", "reboot"],
            capture_output=True, timeout=15)
    except Exception:
        _update_log("WARNING: reboot could not be scheduled")


# The recovery pack's live install steps. freetalon.recovery.install
# is the contract (asset -> target, sysctl apply command, timer
# enable commands); this console is its executor on a joined node,
# the same mirror relationship as the link guardian below. Writing
# the pack's files is not enabling them — the sysctl drop-in must be
# applied and the boot-confirm timer enabled, or the pack sits inert
# until a human notices — so a bundle that writes either target runs
# its step here, right after the swap. Rollback stays file-level,
# like the rest of the updater: a restored sysctl file's values are
# re-read at next boot, and a leftover timer wants-symlink for a
# rolled-back unit is a systemd no-op warning, never a boot block.
_RECOVERY_SYSCTL_TARGET = "/etc/sysctl.d/60-freetalon-recovery.conf"


def _sysctl_apply():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "sysctl-apply")
        return
    import subprocess
    try:
        proc = subprocess.run(
            ["sysctl", "-p", _RECOVERY_SYSCTL_TARGET],
            capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            _update_log("sysctl apply failed: %s"
                        % proc.stderr.strip()[:200])
    except Exception as exc:
        _update_log("sysctl apply errored: %r" % (exc,))


def _enable_timer(name):
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "timer-enable")
        return
    import subprocess
    for args in (["systemctl", "daemon-reload"],
                 ["systemctl", "enable", name]):
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  timeout=30)
            if proc.returncode != 0:
                _update_log("timer enable failed (%s): %s"
                            % (" ".join(args), proc.stderr.strip()[:200]))
        except Exception as exc:
            _update_log("timer enable errored: %r" % (exc,))


def _run_recovery_install_steps(written_targets):
    """The install plan's live steps for the targets just written."""
    if _RECOVERY_SYSCTL_TARGET in written_targets:
        _sysctl_apply()
    for path in sorted(written_targets):
        if path.startswith("/etc/systemd/system/") \
                and path.endswith(".timer"):
            _enable_timer(os.path.basename(path))


def _load1():
    try:
        with open("/proc/loadavg") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


# Previous (monotonic time, rx, tx) for the metrics rate. Reports are
# minutes apart, so the rate is an average over the report interval —
# honest for a dashboard series. The first sample after boot has no
# predecessor and reports None rather than a fabricated number.
_LAST_NET_SAMPLE = {"at": None, "rx": 0, "tx": 0}


def _net_bps():
    rx, tx = _net_bytes()
    now = time.monotonic()
    prev = dict(_LAST_NET_SAMPLE)
    _LAST_NET_SAMPLE.update({"at": now, "rx": rx, "tx": tx})
    if prev["at"] is None or now <= prev["at"]:
        return None
    delta = (rx - prev["rx"]) + (tx - prev["tx"])
    if delta < 0:  # counter reset (an interface bounced): no honest rate
        return None
    return round(delta / (now - prev["at"]), 1)


def _metrics_sample():
    """One dashboard metrics sample, in the fleet-report contract
    shape (the control side whitelists exactly these keys). Every
    field degrades to None independently — a missing sensor must
    never take the whole sample, or the report carrying it, down."""
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cpu_load": _load1(),
        "ram_pct": _mem_pct(),
        "disk_pct": _disk_pct(),
        "net_bps": _net_bps(),
        "temp_c": _temp_c(),
        "uptime_s": _uptime_s(),
    }


def report_update_state(result=None, bundle_version=None):
    """Tell the control side who this node is and where its updates
    stand. Best effort and silent on failure — the next poll retries,
    and the fleet state on the control side is informational.

    Every report also carries a metrics sample (see _metrics_sample);
    the updater thread reports once per poll cycle even when nothing
    was applied, which is what keeps the dashboard's per-node metrics
    live."""
    state = _load_update_state()
    if result is not None:
        state["last_result"] = result
        _save_update_state(state)
    try:
        metrics = _metrics_sample()
    except Exception:
        metrics = None
    payload = {
        "machine_id": _machine_id(),
        "hostname": node_name(),
        "mac": node_mac(),
        "console_version": CONSOLE_VERSION,
        "bundle_version": (bundle_version if bundle_version is not None
                           else state.get("applied_version")),
        "last_result": (result if result is not None
                        else state.get("last_result")),
        "last_detail": state.get("last_detail"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metrics": metrics,
    }
    status, _body = _http_json("%s/fleet/report" % UPDATE_BASE.rstrip("/"),
                                payload=payload)
    return status == 200


def _confirm_applied(state, pending, result):
    """Mark a bundle applied: the pending record goes away (which is
    what disarms the rollback), the outcome is reported, and a reboot
    flag is honoured last."""
    version = pending["version"]
    state["applied_version"] = version
    state.pop("pending_confirm", None)
    _save_update_state(state)
    try:
        os.unlink(PENDING_FILE)
    except OSError:
        pass
    _update_log("confirmed %s (%s)" % (version, result))
    report_update_state(result, version)
    if pending.get("reboot_after_apply"):
        _schedule_reboot()
    return result


def apply_update_bundle(manifest, files):
    """Stage, check, back up, swap. Returns "applied" when the bundle
    needed no console restart (confirmation is immediate) or
    "applied-pending-confirm" when the console itself was swapped —
    the restarted console confirms at startup. Raises ValueError for a
    bundle that fails a pre-swap check; nothing is swapped then."""
    version = manifest["version"]
    stage = os.path.join(UPDATE_DIR, "stage-%s" % version)
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)
    by_name = {}
    by_target = {}
    for entry in manifest["files"]:
        dest = os.path.join(stage, entry["name"])
        with open(dest, "wb") as fh:
            fh.write(files[entry["name"]])
        by_name[entry["name"]] = dest
        by_target[entry["path"]] = dest
    for entry in manifest["files"]:
        if entry["path"].endswith("node_console.py"):
            _probe_console(by_name[entry["name"]],
                           manifest.get("console_version"))
    _validate_netplan(by_target)
    # The full target set: the bundle's files, plus — when netplan is
    # touched at all — every live netplan file the bundle does not
    # carry (the bundle's netplan set replaces the old one wholesale,
    # so an old match-all stanza cannot survive alongside it).
    targets = [(entry["path"], by_name[entry["name"]])
               for entry in manifest["files"]]
    if any(p.startswith("/etc/netplan/") for p, _ in targets):
        try:
            live_names = [n for n in os.listdir(_target_path("/etc/netplan"))
                          if n.endswith(".yaml")]
        except OSError:
            live_names = []
        staged_names = {os.path.basename(p) for p, _ in targets
                        if p.startswith("/etc/netplan/")}
        for name in live_names:
            if name not in staged_names:
                targets.append(("/etc/netplan/" + name, None))
    backup_dir = os.path.join(UPDATE_DIR, "backup-%s" % version)
    shutil.rmtree(backup_dir, ignore_errors=True)
    backup_index = []
    for target, _staged in targets:
        live = _target_path(target)
        if os.path.exists(live):
            mirror = os.path.join(backup_dir, target.lstrip("/"))
            os.makedirs(os.path.dirname(mirror), exist_ok=True)
            shutil.copy2(live, mirror)
            backup_index.append({"path": target, "existed": True})
        else:
            backup_index.append({"path": target, "existed": False})
    pending = {
        "version": version,
        "console_version": manifest.get("console_version"),
        "backup_dir": backup_dir,
        "files": backup_index,
        "reboot_after_apply": bool(manifest.get("reboot_after_apply")),
        "armed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(PENDING_FILE, "w") as fh:
        json.dump(pending, fh, indent=2)
    _arm_rollback_timer()
    console_in_bundle = False
    netplan_changed = False
    for target, staged in targets:
        live = _target_path(target)
        if staged is None:
            try:
                os.unlink(live)
            except OSError:
                pass
            netplan_changed = True
            continue
        os.makedirs(os.path.dirname(live), exist_ok=True)
        tmp = live + ".freetalon-tmp"
        shutil.copyfile(staged, tmp)
        if target.startswith("/usr/local/lib/freetalon/"):
            os.chmod(tmp, 0o755)
        elif target.startswith("/etc/netplan/"):
            os.chmod(tmp, 0o600)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, live)
        if target.endswith("node_console.py"):
            console_in_bundle = True
        if target.startswith("/etc/netplan/"):
            netplan_changed = True
    state = _load_update_state()
    state["last_apply"] = {"version": version, "at": pending["armed_at"]}
    _save_update_state(state)
    if netplan_changed:
        _netplan_apply()
    _run_recovery_install_steps(
        {path for path, staged in targets if staged is not None})
    if console_in_bundle:
        state = _load_update_state()
        state["pending_confirm"] = version
        _save_update_state(state)
        _update_log("applied %s; console swapped, restarting to confirm"
                    % version)
        _restart_console()
        return "applied-pending-confirm"
    # Reload before confirming: the post-swap steps above record
    # intents into a freshly loaded state, and confirming from this
    # older snapshot would silently drop them.
    return _confirm_applied(_load_update_state(), pending, "applied")


def _process_rollback_marker():
    """The rollback script leaves a marker when it restores backups;
    fold it into the update state and report it."""
    try:
        with open(ROLLBACK_MARKER) as fh:
            info = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(info, dict):
        return
    state = _load_update_state()
    state["rolled_back_version"] = info.get("version")
    state["last_result"] = "rolled-back"
    state["last_detail"] = "bundle %s rolled back at %s" % (
        info.get("version"), info.get("at"))
    state.pop("pending_confirm", None)
    _save_update_state(state)
    try:
        os.unlink(ROLLBACK_MARKER)
    except OSError:
        pass
    _update_log(state["last_detail"])
    report_update_state("rolled-back", info.get("version"))


def confirm_pending_at_startup():
    """Runs once as the console starts. If the previous process swapped
    in a bundle and restarted into this one, reaching main() at all is
    the health check passing — confirm the apply. If the pending
    bundle expected a different console build than the one now
    running, a rollback already restored us: record it, and never
    retry that version (a fixed bundle gets a new version)."""
    _process_rollback_marker()
    try:
        with open(PENDING_FILE) as fh:
            pending = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(pending, dict):
        return
    expected = pending.get("console_version")
    state = _load_update_state()
    if expected is not None and expected != CONSOLE_VERSION:
        state["rolled_back_version"] = pending.get("version")
        state["last_result"] = "rolled-back"
        state["last_detail"] = (
            "pending bundle %s expected console %s, running %s"
            % (pending.get("version"), expected, CONSOLE_VERSION))
        state.pop("pending_confirm", None)
        _save_update_state(state)
        try:
            os.unlink(PENDING_FILE)
        except OSError:
            pass
        _update_log(state["last_detail"])
        report_update_state("rolled-back", pending.get("version"))
        return
    _confirm_applied(state, pending, "applied")


# When the last update poll ran (time.time()). The ambient screensaver
# reads this: a poll is real network traffic even when its byte count
# is too small to move the instantaneous rate needles.
_LAST_UPDATE_POLL = {"at": 0.0}


def run_update_cycle():
    """One poll: fetch the current bundle for this node and apply it
    if it is not the version already running. Returns a short outcome
    word. Never raises — the updater must not take the console down."""
    try:
        _LAST_UPDATE_POLL["at"] = time.time()
        _process_rollback_marker()
        # Link guardian (recovery R1): one debounced self-heal
        # step per poll. It must never take the updater down.
        try:
            run_link_guardian_cycle()
        except Exception:
            pass
        # Root LV grow: one flagged, self-verifying step per poll.
        # It must never take the updater down either.
        try:
            run_grow_root_cycle()
        except Exception:
            pass
        state = _load_update_state()
        bundle = fetch_update_bundle()
        if bundle is None:
            return "no-bundle"
        manifest = bundle.get("manifest") or {}
        version = manifest.get("version")
        if not version:
            return "bad-bundle"
        if version == state.get("applied_version"):
            return "current"
        if version == state.get("pending_confirm"):
            return "pending-confirm"
        if version == state.get("rolled_back_version"):
            return "rolled-back-skip"
        canonical = bundle.get("manifest_canonical") or ""
        canonical_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if canonical_sha == state.get("rejected_canonical_sha"):
            return "rejected-skip"
        try:
            manifest, files = verify_update_bundle(bundle)
            result = apply_update_bundle(manifest, files)
        except ValueError as exc:
            _update_log("rejected bundle %s: %s" % (version, exc))
            state = _load_update_state()
            state["rejected_canonical_sha"] = canonical_sha
            state["last_result"] = "rejected"
            state["last_detail"] = str(exc)
            _save_update_state(state)
            report_update_state("rejected", version)
            return "rejected"
        state = _load_update_state()
        state["last_result"] = result
        _save_update_state(state)
        return result
    except Exception as exc:  # weather, not an error worth dying for
        _update_log("update cycle failed: %r" % (exc,))
        return "error"


def _update_interval_seconds():
    try:
        return max(30, int(os.environ.get("FREETALON_UPDATE_INTERVAL", "300")))
    except ValueError:
        return 300


def updater_thread():
    """The background poller. First cycle runs immediately so a freshly
    booted node checks in (and reports its versions) without waiting
    out the interval. Every cycle ends with a state report — apply
    cycles already reported their outcome inside the cycle, and the
    extra report is harmless (the control side only records history
    on outcome changes); quiet cycles would otherwise never report,
    and their metrics are what the dashboard watches."""
    while True:
        run_update_cycle()
        try:
            report_update_state()
        except Exception:
            pass
        time.sleep(_update_interval_seconds())


# --------------------------------------------------------------------------
# Guided diagnostics. Plain language. Each flow is a small state machine:
# a step says something, optionally asks a yes/no question, and branches.
# An outcome ends the flow with a code to read out to the control side.
# --------------------------------------------------------------------------

FLOWS = {
    "1": {
        "title": "No network light",
        "start": "s1",
        "steps": {
            "s1": {
                "say": [
                    "Look at the back of the node, where the network",
                    "cable plugs in. There is a small light right next",
                    "to the plug.",
                ],
                "ask": "Is that light ON?",
                "yes": "ok_link",
                "no": "s2",
            },
            "s2": {
                "say": [
                    "Push the cable in until it clicks — at the node",
                    "end AND at the switch end. Then wait 10 seconds",
                    "and look at the light again.",
                ],
                "ask": "Is the light ON now?",
                "yes": "fixed_cable",
                "no": "s3",
            },
            "s3": {
                "say": [
                    "If there is a spare network cable nearby, swap",
                    "it in. If the switch port is labelled, you can",
                    "also try the next free port.",
                ],
                "ask": "Did the light come ON with the new cable or port?",
                "yes": "fixed_cable",
                "no": "bad_link",
            },
        },
        "outcomes": {
            "ok_link": ("NET-1", "The cable link is alive. If this screen still "
                                   "says WAITING, the problem is on the switch "
                                   "or control side. Tell the control screen: NET-1"),
            "fixed_cable": ("NET-FIXED", "Fixed — it was the cable or the "
                                         "connection. Nothing else to do."),
            "bad_link": ("NET-3", "Still no link light after reseating and a "
                                  "cable swap. Tell the control screen: NET-3"),
        },
    },
    "2": {
        "title": "Node is hot or loud",
        "start": "s1",
        "steps": {
            "s1": {
                "say": [
                    "Check the vents on the node — front, back and",
                    "sides. Look for boxes, paper, cables or another",
                    "machine pushed up against them.",
                ],
                "ask": "Is anything blocking the vents?",
                "yes": "s2",
                "no": "s3",
            },
            "s2": {
                "say": [
                    "Move whatever is blocking the vents at least a",
                    "hand-width away. Wait 5 minutes, then listen",
                    "and feel again.",
                ],
                "ask": "Is it still hot or loud after 5 minutes?",
                "yes": "bad_heat",
                "no": "fixed_heat",
            },
            "s3": {
                "say": [
                    "Think about the room: is it hot in here, is the",
                    "node in direct sunlight, or sitting on top of",
                    "another warm machine?",
                ],
                "ask": "Is any of that true?",
                "yes": "room_heat",
                "no": "bad_heat",
            },
        },
        "outcomes": {
            "fixed_heat": ("HEAT-FIXED", "Fixed — the vents were blocked. "
                                         "Nothing else to do."),
            "room_heat": ("HEAT-3", "The room is the problem. If you can, move "
                                     "the node somewhere cooler and tell the "
                                     "control screen: HEAT-3"),
            "bad_heat": ("HEAT-4", "Vents are clear and the room is fine, but "
                                   "the node is still hot or loud. A fan may be "
                                   "failing. Tell the control screen: HEAT-4"),
        },
    },
    "3": {
        "title": "Screen is blank",
        "start": "s1",
        "steps": {
            "s1": {
                "say": ["Look at the monitor (the screen itself)."],
                "ask": "Is the monitor's power light ON?",
                "yes": "s2",
                "no": "s3",
            },
            "s2": {
                "say": [
                    "The screen may just be asleep. Press any key on",
                    "the keyboard once — the SPACE bar is a good one —",
                    "and wait 5 seconds.",
                ],
                "ask": "Did the picture come back?",
                "yes": "fixed_screen",
                "no": "s4",
            },
            "s3": {
                "say": [
                    "Check the monitor's power cable at both ends and",
                    "press its power button once.",
                ],
                "ask": "Did the power light come ON?",
                "yes": "s2",
                "no": "bad_screen",
            },
            "s4": {
                "say": [
                    "Check the picture cable between the node and the",
                    "monitor. Push it in firmly at BOTH ends.",
                ],
                "ask": "Did the picture come back?",
                "yes": "fixed_screen",
                "no": "bad_screen",
            },
        },
        "outcomes": {
            "fixed_screen": ("SCR-FIXED", "Fixed — the screen is back. "
                                          "Nothing else to do."),
            "bad_screen": ("SCR-3", "The monitor has power but no picture, and "
                                    "the cable is seated. Tell the control "
                                    "screen: SCR-3"),
        },
    },
    "4": {
        "title": "Node will not turn on",
        "start": "s1",
        "steps": {
            "s1": {
                "say": [
                    "Check the power cable: pushed in firmly at the",
                    "back of the node, and plugged in at the wall or",
                    "power strip.",
                ],
                "ask": "Is the cable firmly in at both ends?",
                "yes": "s2",
                "no": "s2_fix",
            },
            "s2_fix": {
                "say": ["Push it in firmly at both ends now."],
                "ask": "Done?",
                "yes": "s2",
                "no": "s2",
            },
            "s2": {
                "say": [
                    "Look at the power strip or outlet: is the strip",
                    "switched ON? Try something you know works — a",
                    "phone charger — in the same outlet.",
                ],
                "ask": "Does the outlet have power?",
                "yes": "s3",
                "no": "bad_power",
            },
            "s3": {
                "say": [
                    "On the back of the node, near the power cable,",
                    "there may be a small rocker switch. It should",
                    "be at | (on), not O (off). Set it to |, then",
                    "press the power button on the front.",
                ],
                "ask": "Did the node start up (fans, lights)?",
                "yes": "fixed_power",
                "no": "bad_power2",
            },
        },
        "outcomes": {
            "fixed_power": ("PWR-FIXED", "Fixed — the node is starting. Wait "
                                         "for this console to appear."),
            "bad_power": ("PWR-2", "No power at the outlet or strip. Tell the "
                                   "control screen: PWR-2"),
            "bad_power2": ("PWR-3", "Power is reaching the node but it will not "
                                    "start. Tell the control screen: PWR-3 — "
                                    "do not open the case."),
        },
    },
}




# --------------------------------------------------------------------------
# Ambient screensaver (Pat, 2026-11-26): the node's LIVE telemetry as
# drifting ASCII. Abstract across the room, honest up close — every
# stream is driven by a real sampler below, and [L] overlays the legend
# WITH the same numbers in plain text for anyone who would rather not
# read the weather. Any other key returns to the menu.
# --------------------------------------------------------------------------

import math

_STREAM_GLYPHS = ".:-=+*#%@"

# The screensaver's network memory, in seconds. An idle fleet node's
# traffic is a few KB per 300 s poll, so an instantaneous rate reads
# 0 B/s ~99% of the time; the sampler also keeps a trailing window of
# the same byte counters (and the update poller's last run) so real
# traffic stays visible for a window after it happens.
_NET_WINDOW = 12.0
_POLL_FLOOR_BPS = 512.0


def _saver_idle_seconds():
    try:
        return max(5, int(os.environ.get("FREETALON_SAVER_IDLE", "60")))
    except ValueError:
        return 60


def _cpu_times():
    """Per-CPU (total, idle) jiffies from /proc/stat."""
    out = []
    try:
        with open("/proc/stat") as fh:
            for line in fh:
                parts = line.split()
                if (not parts or parts[0] == "cpu"
                        or not parts[0].startswith("cpu")):
                    continue
                nums = [int(x) for x in parts[1:]]
                idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
                out.append((sum(nums), idle))
    except (OSError, ValueError):
        pass
    return out


def _net_bytes():
    """(rx, tx) byte totals across real interfaces, from /proc/net/dev."""
    rx = tx = 0
    try:
        with open("/proc/net/dev") as fh:
            for line in fh:
                name, _, rest = line.partition(":")
                name = name.strip()
                if not name or name == "lo":
                    continue
                nums = rest.split()
                rx += int(nums[0])
                tx += int(nums[8])
    except (OSError, ValueError, IndexError):
        pass
    return rx, tx


def _mem_pct():
    text = _memory()
    try:
        return int(text.split("%")[0])
    except (ValueError, IndexError):
        return None


def _temp_c():
    text = _temp()
    try:
        return float(text.split()[0])
    except (ValueError, IndexError):
        return None


def _power_w():
    """RAPL energy counter total (microjoules) across PACKAGE domains,
    or None when the hardware does not expose one. Callers diff two
    readings over time to get watts; degrades silently when absent.
    Only package domains count: the core/uncore subdomains are subsets
    of their package counter, and the psys domain overlaps it, so
    summing every energy_uj in sight counts the same joules two or
    three times (the pre-3.2 sampler did exactly that)."""
    total = 0
    seen = False
    base = "/sys/class/powercap"
    try:
        domains = sorted(os.listdir(base))
    except OSError:
        return None
    for name in domains:
        if not name.startswith("intel-rapl:") or name.count(":") != 1:
            continue  # not a top-level domain (subdomains sit inside one)
        try:
            with open(os.path.join(base, name, "name")) as fh:
                if not fh.read().strip().startswith("package"):
                    continue  # psys and friends overlap the package
        except OSError:
            pass  # name unreadable: keep the domain rather than none
        try:
            with open(os.path.join(base, name, "energy_uj")) as fh:
                total += int(fh.read().strip())
            seen = True
        except (OSError, ValueError):
            continue
    return total if seen else None


def _top_processes(n=6):
    """Names of the busiest processes right now, by cumulative CPU time."""
    procs = []
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % pid, "rb") as fh:
                    raw = fh.read()
                lpar = raw.find(b"(")
                rpar = raw.rfind(b")")
                name = raw[lpar + 1:rpar].decode("utf-8", "replace")
                fields = raw[rpar + 2:].split()
                ticks = int(fields[11]) + int(fields[12])  # utime + stime
                procs.append((ticks, name))
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        pass
    procs.sort(reverse=True)
    return [name for _, name in procs[:n]]


def _fmt_rate(bytes_per_s):
    if bytes_per_s < 1024:
        return "%.0f B/s" % bytes_per_s
    if bytes_per_s < 1024 ** 2:
        return "%.1f KB/s" % (bytes_per_s / 1024.0)
    return "%.1f MB/s" % (bytes_per_s / float(1024 ** 2))


class _Saver:
    """The screensaver's particle field. One particle system per sampler:
    per-core CPU streams flowing right (density + speed = load), network
    currents woven through the whole field as opposing lanes, slow
    memory rain, and the busiest process names drifting through as
    faint glyphs. No layer owns a band — the streams interleave and
    cross (v2, Pat 2026-11-26). Thermal picks the field colour; power
    quickens the glow's pulse."""

    def __init__(self, win):
        import curses
        self.win = win
        self.curses = curses
        self.colours = self._init_colours()
        self.prev_cpu = _cpu_times()
        self.prev_net = _net_bytes()
        self.prev_energy = _power_w()
        self.prev_t = time.time()
        self.cpu_pct = []
        self.rx_rate = 0.0
        self.tx_rate = 0.0
        self.power = None
        self.net_hist = []     # (t, rx, tx) samples inside _NET_WINDOW
        self.glow_w = None     # what drives the glow pulse (see sample)
        self.power_est = False  # True when glow_w is a CPU estimate
        self.frame = 0
        self.cpu_rows = []
        self.rx_lanes = {}
        self.tx_lanes = {}
        self.rain = []
        self.drifters = []
        self.pending_proc = None
        self.last_proc = 0.0

    def _init_colours(self):
        curses = self.curses
        pairs = {}
        if not curses.has_colors():
            return pairs
        try:
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except Exception:
                bg = curses.COLOR_BLACK
            for num, fg in ((1, curses.COLOR_GREEN), (2, curses.COLOR_YELLOW),
                            (3, curses.COLOR_RED), (4, curses.COLOR_CYAN),
                            (5, curses.COLOR_BLUE), (6, curses.COLOR_MAGENTA)):
                curses.init_pair(num, fg, bg)
                pairs[num] = curses.color_pair(num)
        except Exception:
            return {}
        return pairs

    def _attr(self, num, extra=0):
        return self.colours.get(num, 0) | extra

    def _put(self, y, x, text, attr=0):
        height, width = self.win.getmaxyx()
        if y < 0 or y >= height or x >= width or not text:
            return
        x = max(0, x)
        try:
            self.win.addnstr(y, x, text, max(1, width - x - 1), attr)
        except Exception:
            pass

    def sample(self):
        now = time.time()
        dt = max(0.05, now - self.prev_t)
        cpu = _cpu_times()
        pct = []
        for (t1, i1), (t0, i0) in zip(cpu, self.prev_cpu):
            total = t1 - t0
            if total > 0:
                pct.append(max(0.0, min(1.0, 1.0 - (i1 - i0) / float(total))))
        if pct:
            self.cpu_pct = pct
        self.prev_cpu = cpu
        rx, tx = _net_bytes()
        inst_rx = max(0.0, (rx - self.prev_net[0]) / dt)
        inst_tx = max(0.0, (tx - self.prev_net[1]) / dt)
        self.prev_net = (rx, tx)
        # Trailing window over the same counters: the currents show the
        # stronger of the instantaneous rate and the window average, so
        # a poll burst stays visible for a window instead of blinking
        # past between samples on an otherwise silent node.
        self.net_hist.append((now, rx, tx))
        while (len(self.net_hist) > 1
                and now - self.net_hist[0][0] > _NET_WINDOW):
            self.net_hist.pop(0)
        win_rx = win_tx = 0.0
        if len(self.net_hist) > 1:
            t0, rx0, tx0 = self.net_hist[0]
            span = max(0.05, now - t0)
            win_rx = max(0.0, (rx - rx0) / span)
            win_tx = max(0.0, (tx - tx0) / span)
        self.rx_rate = max(inst_rx, win_rx)
        self.tx_rate = max(inst_tx, win_tx)
        # A fleet poll inside the window is real traffic even when its
        # bytes dilute under the spawn threshold on their own.
        if now - _LAST_UPDATE_POLL["at"] < _NET_WINDOW:
            self.rx_rate = max(self.rx_rate, _POLL_FLOOR_BPS)
            self.tx_rate = max(self.tx_rate, _POLL_FLOOR_BPS)
        energy = _power_w()
        watts = None
        if energy is not None and self.prev_energy is not None:
            diff = energy - self.prev_energy
            if diff >= 0:
                cand = diff / dt / 1e6
                if 0 <= cand < 10000:
                    watts = cand
            # diff < 0: the counter wrapped at max_energy_range_uj —
            # no honest reading this sample; the new baseline stands.
        self.power = watts
        self.prev_energy = energy
        # The glow beats with the node's work. RAPL watts drive it when
        # they are real and positive; where RAPL is absent, stuck at a
        # constant (diff 0 on a running node), or rejected, fall back
        # to a CPU-derived estimate so the pulse still tracks load
        # instead of freezing at its slowest cadence.
        load = (sum(self.cpu_pct) / len(self.cpu_pct)) if self.cpu_pct else 0.0
        if watts is not None and watts > 0:
            self.glow_w = watts
            self.power_est = False
        else:
            self.glow_w = 4.0 + 26.0 * load
            self.power_est = True
        self.prev_t = now
        if now - self.last_proc > 3.0:
            self.last_proc = now
            names = _top_processes(6)
            self.pending_proc = secrets.choice(names) if names else None

    def _groups(self, rows_avail):
        if not self.cpu_pct:
            return []
        if len(self.cpu_pct) <= rows_avail:
            return list(self.cpu_pct)
        groups = []
        per = len(self.cpu_pct) / float(rows_avail)
        for i in range(rows_avail):
            chunk = self.cpu_pct[int(i * per):int((i + 1) * per)] or [0.0]
            groups.append(sum(chunk) / len(chunk))
        return groups

    def _flow(self, parts, y, width, rate, direction):
        """One network current: particles drift with the flow; the spawn
        rate grows (log-ish) with the measured byte rate."""
        prob = 0
        if rate > 0:
            prob = min(90, int(18 * math.log10(1 + rate / 512.0)) + 8)
        moved = []
        for x, glyph in parts:
            x += direction * 1.2
            if 0 <= x < width - 1:
                moved.append([x, glyph])
        if secrets.randbelow(100) < prob:
            moved.append([0.0 if direction > 0 else float(width - 2), "~"])
        for x, glyph in moved:
            self._put(y, int(x), glyph, self._attr(4))
        return moved

    def draw(self, show_key):
        curses = self.curses
        win = self.win
        win.erase()
        height, width = win.getmaxyx()
        self.frame += 1
        temp = _temp_c()
        field = 1 if temp is None or temp < 55 else (2 if temp < 75 else 3)
        period = max(2, int(60 / (1 + (self.glow_w or 0))))
        pulse = curses.A_BOLD if (self.frame % period) * 2 < period else 0
        # v2: only the footer line is reserved. Every layer spans the
        # whole field and the draw order is the overlap order — rain
        # behind, then CPU streams, then the network lanes, drifters in
        # front — so where streams cross, the later glyph wins the cell.
        field_rows = max(1, height - 1)
        mem = _mem_pct()

        # Memory rain — fuller memory, more rain. Falls the full field.
        if mem is not None and secrets.randbelow(100) < mem:
            self.rain.append([float(secrets.randbelow(max(1, width - 1))),
                              0.0, "|"])
        new_rain = []
        for x, y, glyph in self.rain:
            y += 0.35
            if y < height - 1:
                new_rain.append([x, y, glyph])
                self._put(int(y), int(x), glyph,
                          self._attr(5, curses.A_DIM))
        self.rain = new_rain

        # CPU streams — one group per core (grouped when cores outnumber
        # rows), spread over the whole field instead of packed at the
        # top: particle storage stays per-group, only the drawn row is
        # distributed.
        groups = self._groups(field_rows)
        while len(self.cpu_rows) < len(groups):
            self.cpu_rows.append([])
        for idx, load in enumerate(groups):
            parts = self.cpu_rows[idx]
            speed = 0.4 + 2.2 * load
            moved = []
            for x, glyph in parts:
                x += speed
                if x < width - 1:
                    moved.append([x, glyph])
            if secrets.randbelow(100) < 15 + int(70 * load):
                gi = min(len(_STREAM_GLYPHS) - 1,
                         int(load * len(_STREAM_GLYPHS)) + secrets.randbelow(2))
                moved.append([0.0, _STREAM_GLYPHS[gi]])
            self.cpu_rows[idx] = moved
            row = (idx * field_rows) // max(1, len(groups))
            for x, glyph in moved:
                self._put(row, int(x), glyph, self._attr(field, pulse))

        # Network currents — lanes woven through the field, opposing.
        # The spawn rate is divided across the lanes so total density
        # stays comparable to the old two bottom currents.
        rx_rows = [int(field_rows * f) for f in (0.16, 0.40, 0.64, 0.88)]
        tx_rows = [int(field_rows * f) for f in (0.28, 0.52, 0.76)]
        for row in rx_rows:
            parts = self.rx_lanes.get(row, [])
            self.rx_lanes[row] = self._flow(
                parts, row, width, self.rx_rate / len(rx_rows), +1)
            self._put(row, 0, ">", self._attr(4, curses.A_DIM))
        for row in tx_rows:
            parts = self.tx_lanes.get(row, [])
            self.tx_lanes[row] = self._flow(
                parts, row, width, self.tx_rate / len(tx_rows), -1)
            self._put(row, width - 2, "<", self._attr(4, curses.A_DIM))

        # Process drifters — the busiest names, faint, slow, spawning
        # anywhere in the field and drawn last (front).
        if self.pending_proc and len(self.drifters) < 3:
            self.drifters.append([float(-len(self.pending_proc)),
                                  float(secrets.randbelow(max(1, height - 1))),
                                  self.pending_proc])
            self.pending_proc = None
        new_drift = []
        for x, y, text in self.drifters:
            x += 0.3
            if x < width:
                new_drift.append([x, y, text])
                for j, ch in enumerate(text):
                    self._put(int(y), int(x) + j, ch,
                              self._attr(6, curses.A_DIM))
        self.drifters = new_drift

        self._put(height - 1, 2, "L = key, any other key = menu",
                  self._attr(4, curses.A_DIM))
        if show_key:
            self._legend(height, width, mem, temp)
        win.refresh()

    def _legend(self, height, width, mem, temp):
        cpu = None
        if self.cpu_pct:
            cpu = int(round(100 * sum(self.cpu_pct) / len(self.cpu_pct)))
        if self.power_est and self.glow_w is not None:
            pwr = "~%.0f W (cpu)" % self.glow_w
        elif self.power is not None:
            pwr = "%.0f W" % self.power
        else:
            pwr = "n/a"
        lines = [
            "KEY — what the stream means",
            "CPU   streams flowing right: denser + faster = busier    CPU %s"
            % ("--" if cpu is None else "%d%%" % cpu),
            "MEM   slow blue rain: more rain = fuller memory          MEM %s"
            % ("--" if mem is None else "%d%%" % mem),
            "NET   cyan currents: > flowing in, < flowing out         IN %s  OUT %s"
            % (_fmt_rate(self.rx_rate), _fmt_rate(self.tx_rate)),
            "TEMP  field colour: green cool, amber warm, red hot      TEMP %s"
            % ("no sensor" if temp is None else "%.0f C" % temp),
            "POWER the glow beats faster as the watts rise            PWR %s"
            % pwr,
            "PROC  faint names drifting are the busiest programs",
            "[L] hide key — any other key = back to the menu",
        ]
        top = max(0, (height - len(lines)) // 2)
        for i, line in enumerate(lines):
            extra = self.curses.A_BOLD if i == 0 else 0
            self._put(top + i, 2, line[:max(10, width - 4)],
                      self._attr(4, extra))


def screensaver(win):
    """Run the ambient display until a key is pressed: [L] toggles the
    legend overlay; any other key returns to the menu. ~5 fps."""
    import curses
    saver = _Saver(win)
    show_key = False
    last_sample = 0.0
    win.nodelay(True)
    try:
        while True:
            now = time.time()
            if now - last_sample >= 0.5:
                saver.sample()
                last_sample = now
            saver.draw(show_key)
            try:
                key = win.getkey()
            except curses.error:
                key = None
            except KeyboardInterrupt:
                return
            if key:
                if key == "KEY_RESIZE":
                    continue
                if key.lower() == "l":
                    show_key = not show_key
                else:
                    return
            time.sleep(0.2)
    finally:
        win.nodelay(False)
        win.timeout(-1)


# --------------------------------------------------------------------------
# Curses UI
# --------------------------------------------------------------------------

def _wrap(text, width):
    out = []
    for para in text.split("\n"):
        words = para.split()
        line = ""
        for word in words:
            if len(line) + len(word) + 1 > width:
                out.append(line)
                line = word
            else:
                line = (line + " " + word).strip()
        out.append(line)
    return out


class UI:
    def __init__(self, win):
        self.win = win

    def draw(self, lines, footer=""):
        self.win.erase()
        height, width = self.win.getmaxyx()
        y = 0
        for line in lines:
            if y >= height - 2:
                break
            self.win.addnstr(y, 2, line, max(10, width - 4))
            y += 1
        if footer:
            self.win.addnstr(height - 1, 2, footer, max(10, width - 4))
        self.win.refresh()

    def key(self):
        return self.win.getkey()

    def screen_idle(self, lines, footer="", idle_after=60):
        """Draw, then wait up to idle_after seconds for a key.

        Returns the key, or None when the wait times out — the main loop
        uses the timeout to fall into the ambient screensaver."""
        import curses
        self.draw(lines, footer)
        self.win.timeout(int(idle_after * 1000))
        try:
            return self.win.getkey()
        except curses.error:
            return None
        finally:
            self.win.timeout(-1)

    def screen(self, lines, footer=""):
        self.draw(lines, footer)
        return self.key()

    def yes_no(self, lines, question):
        full = list(lines) + ["", question + "   [Y]es / [N]o"]
        while True:
            key = self.screen(full, "Press Y or N")
            if key.lower() == "y":
                return True
            if key.lower() == "n":
                return False


def _main_lines():
    state = load_state()
    lines = [
        "F R E E T A L O N   N O D E   C O N S O L E",
        "=" * 44,
        "",
        "Node name : %s" % node_name(),
        "Mode      : %s" % mode_flag(),
        "Node MAC  : %s" % node_mac(),
        "Console   : v%s" % CONSOLE_VERSION,
        "",
    ]
    for label, value in health_lines():
        lines.append("%-10s: %s" % (label, value))
    for net in _network():
        lines.append("Network   : %s" % net)
    lines += ["", ]
    if state.get("claimed"):
        lines.append("Status    : JOINED — this node is part of the fleet.")
    else:
        lines.append("Status    : WAITING TO JOIN")
        lines += [
            "",
            "  PAIRING CODE:  %s" % state["code"],
            "",
            "  Read this code to the person at the control",
            "  screen. They confirm it, and this node joins",
            "  the fleet. Nothing else to type, nothing to",
            "  install — just wait here.",
        ]
    lines += [
        "",
        "-" * 44,
        "[1] Guided help (something looks wrong)",
        "[2] Pairing code / check if I have joined",
        "[3] Node mode (compute / desktop)",
        "[R] Refresh this screen        [Q] Close console",
    ]
    return lines


def main_screen(ui):
    return ui.screen(_main_lines(), "Choose a number")


def pairing_screen(ui):
    state = load_state()
    if not state.get("claimed"):
        register_pairing(state)  # announce this code (best effort, silent)
    while True:
        lines = [
            "JOINING THE FLEET",
            "=" * 44,
            "",
            "  Your pairing code is:",
            "",
            "        %s" % state["code"],
            "",
            "Read it to the person at the control screen,",
            "exactly as shown. They confirm it on their side.",
            "",
        ]
        if state.get("claimed"):
            lines.append("This node has joined the fleet. Nothing more to do here.")
        else:
            lines.append("Not joined yet.")
        lines += ["", "[C] Check now if my code was confirmed",
                  "[B] Back"]
        key = ui.screen(lines, "C = check, B = back")
        if key.lower() == "b" or key == "q":
            return
        if key.lower() == "c" and not state.get("claimed"):
            result, detail, outcome = check_pairing_now(state)
            if result == "claimed":
                state = load_state()
                lines = ["JOINED!", "", "The control side confirmed your code.",
                         "This node is now part of the fleet."]
                if outcome == "ok":
                    lines += ["", "Your access keys were installed — the",
                              "control side can now sign in to this node."]
                elif outcome == "failed":
                    lines += ["", "The access bundle could not be applied",
                              "on this node. Tell the control screen:",
                              "PAIR-APPLY"]
                else:
                    lines += ["", "Nothing more to do at this screen."]
                ui.screen(lines, "Press any key")
                return
            elif result == "waiting":
                ui.screen(["Not yet.", "",
                           "The control side has not confirmed the code yet.",
                           "Wait a moment and check again."],
                          "Press any key")
            elif result == "gone":
                ui.screen(["This code has expired or was already used.", "",
                           "Tell the control screen: PAIR-EXPIRED"],
                          "Press any key")
                return
            else:
                ui.screen(["Could not reach the control side just now.",
                           "That is normal before the node joins — the",
                           "join can also complete on its own. Detail:",
                           detail[:60], "", "Tell the control screen if this",
                           "keeps happening: PAIR-NET"],
                          "Press any key")


def diag_menu(ui):
    while True:
        lines = ["GUIDED HELP", "=" * 44, "",
                 "Pick what looks wrong. You will get one step",
                 "at a time, in plain language. There are no",
                 "wrong answers — just say what you see.", ""]
        for num in sorted(FLOWS):
            lines.append("[%s] %s" % (num, FLOWS[num]["title"]))
        lines += ["", "[B] Back"]
        key = ui.screen(lines, "Choose a number, or B for back")
        if key.lower() == "b" or key == "q":
            return
        if key in FLOWS:
            run_flow(ui, FLOWS[key])


def run_flow(ui, flow):
    node = flow["start"]
    while node in flow["steps"]:
        step = flow["steps"][node]
        lines = [flow["title"].upper(), "=" * 44, ""] + step["say"] + [""]
        answer = ui.yes_no(lines, step["ask"])
        node = step["yes"] if answer else step["no"]
    code, text = flow["outcomes"][node]
    lines = ["RESULT: %s" % code, "=" * 44, ""] + _wrap(text, 44) + [
        "", "Press any key to go back."]
    ui.screen(lines, "")


def mode_screen(ui):
    while True:
        current = mode_flag()
        lines = [
            "NODE MODE",
            "=" * 44,
            "",
            "This node is in:  %s" % current.upper(),
            "",
            "compute = a quiet worker. No desktop, nothing",
            "          extra running. Best for most nodes.",
            "desktop = a screen-and-keyboard workstation",
            "          with the Budgie desktop.",
            "",
            "Changing the mode re-layers this node. It can",
            "take a few minutes and the screen may flicker.",
            "Your work and the node's identity do not change.",
            "",
            "[C] Switch to COMPUTE",
            "[D] Switch to DESKTOP",
            "[B] Back",
        ]
        key = ui.screen(lines, "Choose, or B for back")
        if key.lower() == "b" or key == "q":
            return
        target = {"c": "compute", "d": "desktop"}.get(key.lower())
        if target and target != current:
            sure = ui.yes_no(
                ["Change mode to %s?" % target.upper(), "",
                 "The node will re-layer itself."],
                "Are you sure?")
            if sure:
                set_mode_flag(target)
                ui.screen(
                    ["Mode set to %s." % target.upper(), "",
                     "The new layer is applied by the node's mode",
                     "service (apply-mode.sh). If nothing changes",
                     "in a few minutes, tell the control screen:",
                     "MODE-1"], "Press any key")
                return


def curses_main(win):
    import curses
    try:
        curses.curs_set(0)
    except Exception:
        pass
    win.keypad(True)
    ui = UI(win)
    while True:
        try:
            key = ui.screen_idle(_main_lines(), "Choose a number",
                                 idle_after=_saver_idle_seconds())
            if key is None:
                screensaver(win)  # a minute idle: go ambient
                continue
            if key == "1":
                diag_menu(ui)
            elif key == "2":
                pairing_screen(ui)
            elif key == "3":
                mode_screen(ui)
            elif key.lower() == "q":
                # On a real node the service restarts the console immediately;
                # leaving is harmless and never reaches a shell.
                return
        except KeyboardInterrupt:
            continue  # kiosk rule: an interrupt is weather, not an error


# --------------------------------------------------------------------------
# Plain fallback UI (no curses / dumb terminal): same flows, line input.
# --------------------------------------------------------------------------

def plain_main():
    def show(lines):
        print("\n".join(lines))
    while True:
        state = load_state()
        lines = [
            "", "FREETALON NODE CONSOLE", "=" * 44,
            "Node name : %s" % node_name(),
            "Mode      : %s" % mode_flag(),
            "Node MAC  : %s" % node_mac(),
        ]
        for label, value in health_lines():
            lines.append("%-10s: %s" % (label, value))
        for net in _network():
            lines.append("Network   : %s" % net)
        if state.get("claimed"):
            lines.append("Status    : JOINED")
        else:
            lines += ["Status    : WAITING TO JOIN",
                      "PAIRING CODE: %s" % state["code"]]
        lines += ["", "[1] Guided help  [2] Pairing  [3] Mode  [Q] Close"]
        show(lines)
        choice = input("> ").strip().lower()
        if choice == "q":
            return
        if choice == "1":
            print("Guided help flows:")
            for num in sorted(FLOWS):
                print(" [%s] %s" % (num, FLOWS[num]["title"]))
            pick = input("Flow number (blank to go back)> ").strip()
            if pick in FLOWS:
                flow = FLOWS[pick]
                node = flow["start"]
                while node in flow["steps"]:
                    step = flow["steps"][node]
                    print("\n".join(step["say"]))
                    ans = input(step["ask"] + " [y/n] ").strip().lower()
                    node = step["yes"] if ans.startswith("y") else step["no"]
                code, text = flow["outcomes"][node]
                print("RESULT %s: %s" % (code, text))
        elif choice == "2":
            state = load_state()
            if not state.get("claimed"):
                register_pairing(state)
            print("Pairing code: %s" % state["code"])
            if state.get("claimed"):
                print("This node has joined the fleet.")
                input("Press Enter to go back.")
            else:
                ans = input("Press C to check if your code was confirmed, "
                            "or Enter to go back. ").strip().lower()
                if ans == "c":
                    result, detail, outcome = check_pairing_now(state)
                    if result == "claimed":
                        print("JOINED! This node is now part of the fleet.")
                        if outcome == "ok":
                            print("Your access keys were installed.")
                        elif outcome == "failed":
                            print("The access bundle could not be applied. "
                                  "Tell the control screen: PAIR-APPLY")
                    elif result == "waiting":
                        print("Not yet — the control side has not "
                              "confirmed the code.")
                    elif result == "gone":
                        print("This code has expired or was already used. "
                              "Tell the control screen: PAIR-EXPIRED")
                    else:
                        print("Could not reach the control side just now. "
                              "Tell the control screen if this keeps "
                              "happening: PAIR-NET")
                    input("Press Enter to go back.")
        elif choice == "3":
            print("Current mode: %s" % mode_flag())
            target = input("Type compute or desktop to switch, blank to keep: ").strip().lower()
            if target in ("compute", "desktop"):
                set_mode_flag(target)
                print("Mode set to %s." % target)


def main():
    parser = argparse.ArgumentParser(description="FreeTalon Node Console")
    parser.add_argument("--ensure-state", action="store_true",
                        help="create pairing state if missing, print the code")
    parser.add_argument("--show-code", action="store_true",
                        help="print the current pairing code")
    parser.add_argument("--version", action="store_true",
                        help="print the console version")
    parser.add_argument("--check-updates", action="store_true",
                        help="run one fleet update cycle, print the outcome")
    args = parser.parse_args()
    if args.ensure_state:
        print(ensure_state()["code"])
        return
    if args.show_code:
        print(load_state()["code"])
        return
    if args.version:
        print(CONSOLE_VERSION)
        return
    if args.check_updates:
        print(run_update_cycle())
        return
    ensure_state()
    # If the last process swapped in an update and restarted into this
    # one, confirm it before anything else (DESIGN.md §13).
    confirm_pending_at_startup()
    # The fleet update poller runs alongside the UI; it never touches
    # the screen and never raises into it.
    if os.environ.get("FREETALON_UPDATER", "1") != "0":
        threading.Thread(target=updater_thread, daemon=True).start()
    # Kiosk rule (DESIGN.md §5): Ctrl+C on this screen is weather, not an
    # error. Ignore SIGINT outright, and belt-and-brace any stray
    # KeyboardInterrupt, so the console never prints a traceback.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        import curses
        curses.wrapper(curses_main)
    except KeyboardInterrupt:
        return
    except Exception:
        try:
            plain_main()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
