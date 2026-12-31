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
  node_console.py --chirp-peers    query local live CHIRP peer table JSON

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
import re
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
AUTHORIZED_KEYS_PATH = os.path.join(NODE_HOME, ".ssh", "authorized_keys")

# --------------------------------------------------------------------------
# Fleet update channel constants (DESIGN.md §13)
# --------------------------------------------------------------------------

CONSOLE_VERSION = "3.32"

# Root-channel capability table (root-channel design 2026-12-29, Slice 0):
# op name -> minimum CONSOLE_VERSION that implements it. Capability is a
# pure function of this table + CONSOLE_VERSION. Slice 1 (2026-12-30)
# lands the executor for the four state ops below. Slice 3
# (2026-12-30) adds capture-framebuffer, its action op with its own
# return path (SS3.3) -- advertised only now that it exists.
ADMIN_OPS = {
    "install-dropin": "3.30",
    "install-unit": "3.30",
    "set-flag": "3.30",
    "enable-linger": "3.30",
    "capture-framebuffer": "3.32",
}


def _version_tuple(text):
    parts = []
    for piece in str(text).split("."):
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def admin_ops():
    """Ops this console can accept: ADMIN_OPS entries whose minimum
    version is <= CONSOLE_VERSION. Pure function of the two constants."""
    running = _version_tuple(CONSOLE_VERSION)
    return sorted(
        op for op, minimum in ADMIN_OPS.items()
        if _version_tuple(minimum) <= running
    )


# ---------------------------------------------------------------------------
# Root-channel Slice 1: node-admin executor constants (design SS2.2/SS2.3)
# ---------------------------------------------------------------------------

# admin_id -> the ONLY ExecStart lines an install-unit step under that
# admin_id may carry, as anchored regexes matched against the unit's
# single ExecStart value. A .service step whose admin_id has no profile
# here is REFUSED at verify time (design Risk R2: a unit is an exec
# channel, so install-unit without a profile would be arbitrary root
# exec with extra steps). Slice 1 ships the one profile the design
# names (SS3.2, pool-rpc system unit); Slice 2 adds the strict
# template check below (_validate_pool_rpc_unit).
EXECSTART_PROFILES = {
    "pool-rpc-system-unit-v1": [
        r"^/home/node/rpc-stage/ggml-rpc-server"
        r" -H (?:10\.50\.0|10\.99\.0)\.\d{1,3} -p 50052$",
    ],
}

_ADMIN_ID_RE = r"^[a-z][a-z0-9_-]{0,63}$"

# Keys a step object may carry, per op. Anything else — above all a
# command line, argv, env, or shell string — is refused: steps are
# declarations the console maps to fixed argv templates, never code.
_STEP_KEYS = {
    "install-unit": {"op", "path"},
    "install-dropin": {"op", "path"},
    "set-flag": {"op", "path"},
    "enable-linger": {"op"},
    "capture-framebuffer": {"op"},
}

# Root-channel Slice 3 (design SS3.3): framebuffer capture constants.
# Paths are module globals so tests can point them at a fixture
# sysfs/fb tree; production reads the real device. Captures are
# capped at 1 MiB, downscaled (never upscaled) until they fit.
FB_DEVICE_PATH = "/dev/fb0"
FB_SYSFS_ROOT = "/sys/class/graphics/fb0"
CAPTURE_MAX_BYTES = 1024 * 1024
CAPTURE_ADMIN_ID = "fb-capture-v1"

# Drop-in directories an install-dropin step may target: the two that
# already existed on the allowlist plus the timesyncd dirs Slice 1
# adds (design SS2.2 op 2).
_DROPIN_PREFIXES = (
    "/etc/sysctl.d/",
    "/etc/systemd/system.conf.d/",
    "/etc/systemd/timesyncd.conf.d/",
    "/etc/systemd/system/systemd-timesyncd.service.d/",
)
_TIMESYNCD_PREFIXES = (
    "/etc/systemd/timesyncd.conf.d/",
    "/etc/systemd/system/systemd-timesyncd.service.d/",
)

# Named health probes (design SS2.1): no other probe shapes exist.
_HEALTH_PROBE_RES = (
    r"^(?:unit-active:[A-Za-z0-9_.@-]+"
    r"|listener:(?:\d{1,3}\.){3}\d{1,3}:\d{1,5}"
    r"|timedate-synced"
    r"|file-present:/[A-Za-z0-9_./-]+)$"
)


def _rollback_seconds(manifest):
    """Rollback timer for a bundle (design SS2.3): 90 s baseline, as
    today; 300 s when the bundle carries a health_check or an
    enable-linger step — service start + first sync cannot be judged
    in 90 s. Chosen by op set, never a free manifest field."""
    if manifest.get("health_check"):
        return 300
    for step in manifest.get("steps") or []:
        if isinstance(step, dict) and step.get("op") == "enable-linger":
            return 300
    return 90


def _parse_iso8601_utc(text):
    """Epoch seconds for an ISO-8601 UTC timestamp, or None when the
    text does not parse. Accepts the trailing-Z form and explicit
    offsets; a naive timestamp is read as UTC."""
    if not isinstance(text, str) or not text:
        return None
    import datetime
    candidate = text.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.timestamp()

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
    """Percent of the root filesystem in use, df-style: the used
    share of (used + available), so root-reserved blocks are not
    counted as free space the way shutil.disk_usage's total/free
    split counts them (that understated every node by ~1 point).
    "/" is the node's only data mount -- the Ubuntu LVM root spans
    the disk on every fleet node (verified live 2026-12-21)."""
    try:
        st = os.statvfs("/")
        used = st.f_blocks - st.f_bfree
        denom = used + st.f_bavail
        if denom <= 0:
            return None
        return round(100.0 * used / denom, 1)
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


# Thermal zones in the order the sampler should trust them. The
# sorted-glob first zone on the fleet hardware is acpitz, a platform
# zone that sits at 27.8 C regardless of load; taking it first made
# nearly every node report a constant 28.0 while its CPU package
# zone read 34-44 C (verified live 2026-12-21). CPU package sensors
# win; any other real zone beats acpitz; acpitz alone is no sensor
# at all, so downstream renders a gap, never a canned constant.
_TEMP_PREFERRED_TYPES = (
    "x86_pkg_temp", "coretemp", "cpu_thermal", "k10temp", "zenpower",
)


def _thermal_readings():
    """[(zone_type, milli_c)] for every thermal zone that answers."""
    out = []
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            with open(path) as fh:
                milli = int(fh.read().strip())
            ztype = ""
            try:
                with open(os.path.join(os.path.dirname(path), "type")) as fh:
                    ztype = fh.read().strip()
            except OSError:
                pass
        except (OSError, ValueError):
            continue
        if milli > 0:
            out.append((ztype, milli))
    return out


def _pick_temp_milli(readings=None):
    if readings is None:
        readings = _thermal_readings()
    for wanted in _TEMP_PREFERRED_TYPES:
        for ztype, milli in readings:
            if ztype == wanted:
                return milli
    for ztype, milli in readings:
        if ztype != "acpitz":
            return milli
    return None


def _temp():
    milli = _pick_temp_milli()
    if milli is None:
        return "no sensor"
    return "%.0f C" % (milli / 1000.0)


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
    # Root-channel Slice 1 (design SS2.2 op 2): the timesyncd drop-in
    # dirs for the NTP leg. Narrower than the generic dirs above: the
    # filename must carry the freetalon- prefix, so a signed bundle
    # still cannot rewrite another tool's timesyncd configuration.
    for prefix in _TIMESYNCD_PREFIXES:
        if path.startswith(prefix):
            rest = path[len(prefix):]
            return (rest.startswith("freetalon-")
                    and rest.endswith(".conf") and "/" not in rest)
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
    # Fleet access path (TRACKER #127, 2026-12-06): the node user's
    # authorized_keys -- exactly this one path, nothing else in any
    # home directory -- so a signed bundle can install or repair the
    # fleet control key on a node whose claim bundle carried none.
    if path == AUTHORIZED_KEYS_PATH:
        return True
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


def _validate_admin_shape(manifest):
    """Stage-0 validation of a node-admin manifest (design SS2.1/SS2.3),
    run BEFORE any file or signature work is trusted for apply: kind
    bookkeeping, requires_console, expiry, admin_id, health_check
    shape, and the steps list's shape/op/target rules. Content checks
    that need file bytes live in _validate_admin_content. Raises
    ValueError on any refusal; every refusal is final for that bundle
    version (reported as rejected, never retried)."""
    admin_id = manifest.get("admin_id")
    if not isinstance(admin_id, str) \
            or not re.fullmatch(_ADMIN_ID_RE, admin_id):
        raise ValueError("node-admin bundle must carry a valid admin_id")
    required = manifest.get("requires_console")
    if required is not None:
        if not isinstance(required, str) or not required:
            raise ValueError("requires_console must be a version string")
        if _version_tuple(required) > _version_tuple(CONSOLE_VERSION):
            raise ValueError(
                "requires-console %s > running %s"
                % (required, CONSOLE_VERSION))
    expires = manifest.get("expires_at")
    if expires is not None:
        expiry = _parse_iso8601_utc(expires)
        if expiry is None:
            raise ValueError("expires_at is not an ISO-8601 timestamp")
        if time.time() > expiry:
            raise ValueError("expired: bundle expired at %s" % (expires,))
    health = manifest.get("health_check")
    if health is not None:
        if not isinstance(health, dict):
            raise ValueError("health_check must be an object")
        probe = health.get("probe")
        if not isinstance(probe, str) \
                or not re.fullmatch(_HEALTH_PROBE_RES, probe):
            raise ValueError("health_check probe is not a named probe: %r"
                             % (probe,))
        timeout = health.get("timeout_s", 60)
        if not isinstance(timeout, int) or isinstance(timeout, bool) \
                or timeout < 1 or timeout > 600:
            raise ValueError("health_check timeout_s out of range")
    steps = manifest.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("node-admin bundle must carry steps")
    file_paths = {entry.get("path") for entry in manifest.get("files") or []
                  if isinstance(entry, dict)}
    claimed = set()
    has_install_unit = False
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("admin step is malformed")
        op = step.get("op")
        if op not in ADMIN_OPS:
            raise ValueError("unknown op: %s" % (op,))
        if op not in admin_ops():
            raise ValueError(
                "op %s needs a newer console than %s" % (op, CONSOLE_VERSION))
        extra = set(step) - _STEP_KEYS[op]
        if extra:
            raise ValueError(
                "step %s carries forbidden keys: %s"
                % (op, ",".join(sorted(extra))))
        if op in ("enable-linger", "capture-framebuffer"):
            # capture-framebuffer is an ACTION op (design SS3.3): it
            # carries no file target at all.
            continue
        path = step.get("path")
        if not isinstance(path, str) or path not in file_paths:
            raise ValueError(
                "step %s target is not a bundle file: %s" % (op, path))
        claimed.add(path)
        if op == "install-unit":
            has_install_unit = True
            if not (path.startswith("/etc/systemd/system/")
                    and os.path.basename(path).startswith("freetalon-")
                    and (path.endswith(".service")
                         or path.endswith(".timer"))):
                raise ValueError(
                    "install-unit target is not a freetalon unit: %s" % path)
        elif op == "install-dropin":
            if not path.startswith(_DROPIN_PREFIXES):
                raise ValueError(
                    "install-dropin target is not a drop-in dir: %s" % path)
        elif op == "set-flag":
            if not path.startswith("/etc/freetalon/"):
                raise ValueError(
                    "set-flag target is not under /etc/freetalon: %s" % path)
    for step in steps:
        if step.get("op") == "enable-linger" and not has_install_unit:
            raise ValueError(
                "enable-linger refused without an install-unit step")
    unclaimed = file_paths - claimed
    if unclaimed:
        raise ValueError(
            "node-admin files not claimed by any step: %s"
            % ",".join(sorted(p for p in unclaimed if p)))


def _validate_timesyncd_dropin(path, data):
    """A timesyncd drop-in must parse as INI with only a [Time] section
    whose NTP/FallbackNTP values name fleet-segment addresses only
    (design SS2.3 stage-time validation)."""
    import configparser
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("timesyncd drop-in %s does not parse: %s"
                         % (path, exc))
    if parser.sections() != ["Time"]:
        raise ValueError(
            "timesyncd drop-in %s must carry only a [Time] section" % path)
    for key, value in parser.items("Time"):
        if key.lower() not in ("ntp", "fallbackntp"):
            raise ValueError(
                "timesyncd drop-in %s carries forbidden key %s" % (path, key))
        for token in value.split():
            if not token.startswith("10.50.0."):
                raise ValueError(
                    "timesyncd drop-in %s names an off-segment server: %s"
                    % (path, token))


def _validate_pool_rpc_unit(text, path):
    """Strict template check for admin_id pool-rpc-system-unit-v1
    (root-channel Slice 2, design SS3.2): the ExecStart profile check
    alone accepts any unit whose one ExecStart line matches, with
    any other directives at all -- User=root, no Restart, an extra
    Environment. For this admin_id the parser therefore accepts
    ONLY the rendered template (freetalon/recovery/pool_rpc.py is
    the publisher-side render; the console ships alone to nodes and
    carries its own copy of the expectation, pinned by the Slice 2
    tests): exactly the [Unit]/[Service]/[Install] sections, exactly
    the template's keys and values, the profile-matched ExecStart
    the only variable part."""
    import configparser
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except (ValueError, configparser.Error) as exc:
        raise ValueError("pool-rpc unit %s does not parse: %s"
                         % (path, exc))
    if parser.sections() != ["Unit", "Service", "Install"]:
        raise ValueError(
            "pool-rpc unit %s does not match the template sections"
            % path)
    expected = {
        "Unit": {"Description": "FreeTalon pool RPC server"},
        "Service": {
            "User": "node",
            "WorkingDirectory": "/home/node/rpc-stage",
            "Environment": "LD_LIBRARY_PATH=/home/node/rpc-stage",
            "Restart": "always",
            "RestartSec": "3",
        },
        "Install": {"WantedBy": "multi-user.target"},
    }
    for section, want in expected.items():
        got = dict(parser.items(section))
        if section == "Service":
            if "ExecStart" not in got:
                raise ValueError(
                    "pool-rpc unit %s does not match the template: "
                    "no ExecStart" % path)
            del got["ExecStart"]
        if got != want:
            raise ValueError(
                "pool-rpc unit %s does not match the template in "
                "section [%s]" % (path, section))


def _validate_unit_content(admin_id, path, data):
    """Stage-time unit-content check (design SS3.2 / Risk R2). A
    .service must carry exactly one ExecStart and it must match an
    ExecStart profile registered for the bundle's admin_id; no
    profile for that admin_id means install-unit is refused, full
    stop. A .timer carries no ExecStart and must carry a [Timer]
    section. Other Exec* directives are refused in both."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("unit %s is not UTF-8 text" % path)
    exec_starts = []
    has_timer_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line == "[Timer]":
            has_timer_section = True
        if line.startswith("Exec"):
            key = line.split("=", 1)[0].strip()
            if key != "ExecStart":
                raise ValueError(
                    "unit %s carries forbidden directive %s" % (path, key))
            exec_starts.append(line.split("=", 1)[1].strip())
    if path.endswith(".timer"):
        if exec_starts:
            raise ValueError("timer unit %s must not carry ExecStart" % path)
        if not has_timer_section:
            raise ValueError("timer unit %s has no [Timer] section" % path)
        return
    if len(exec_starts) != 1:
        raise ValueError(
            "unit %s must carry exactly one ExecStart" % path)
    profiles = EXECSTART_PROFILES.get(admin_id)
    if not profiles:
        raise ValueError(
            "no ExecStart profile for admin_id %s: install-unit refused"
            % (admin_id,))
    if not any(re.fullmatch(pattern, exec_starts[0])
               for pattern in profiles):
        raise ValueError(
            "unit %s ExecStart does not match the profile for %s"
            % (path, admin_id))
    if admin_id == "pool-rpc-system-unit-v1":
        _validate_pool_rpc_unit(text, path)


def _validate_admin_content(manifest, files):
    """Content validation for a node-admin bundle, run once the file
    bytes are hash-verified (design SS2.3: a bundle that fails any
    stage-time check swaps nothing)."""
    by_path = {}
    for entry in manifest.get("files") or []:
        if isinstance(entry, dict):
            by_path[entry.get("path")] = files.get(entry.get("name"), b"")
    admin_id = manifest.get("admin_id")
    for step in manifest.get("steps") or []:
        op = step.get("op")
        path = step.get("path")
        if op == "install-unit":
            _validate_unit_content(admin_id, path, by_path.get(path, b""))
        elif op == "install-dropin" \
                and isinstance(path, str) \
                and path.startswith(_TIMESYNCD_PREFIXES):
            _validate_timesyncd_dropin(path, by_path.get(path, b""))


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
    # Root-channel Slice 0 (design 2026-12-29 SS2.4): a bundle whose
    # manifest kind is present and not "files" is REFUSED here, before
    # any file check or signature work is trusted for apply. Without
    # this, a pre-Slice-0 console would treat a node-admin bundle as a
    # plain file swap and silently skip its steps. A "files" bundle
    # must not carry steps either (design SS2.1: no smuggling admin
    # semantics into the legacy shape).
    # Root-channel Slice 1 (2026-12-30): "node-admin" is now understood
    # — it is the ONLY other kind, and it goes through the admin shape
    # validation before file checks and the content validation after
    # them. Any other kind is still refused exactly as Slice 0 left it.
    kind = manifest.get("kind")
    if kind is not None and kind not in ("files", "node-admin"):
        raise ValueError("bundle kind is not understood: %s" % (kind,))
    if kind == "node-admin":
        _validate_admin_shape(manifest)
    elif "steps" in manifest:
        raise ValueError("files bundle must not carry steps")
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise ValueError("manifest names no files")
    if not entries:
        # Design SS3.3: an action-only node-admin bundle (a lone
        # capture-framebuffer step) legitimately carries no files;
        # the Slice 1 choice to relax this here, not with a dummy
        # file. Every other shape still requires >=1 file.
        _ops = [s.get("op") for s in manifest.get("steps") or []
                if isinstance(s, dict)]
        if kind != "node-admin" or _ops != ["capture-framebuffer"]:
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
    if kind == "node-admin":
        _validate_admin_content(manifest, files)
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


def _arm_rollback_timer(seconds=90):
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "arm-rollback")
        return
    import subprocess
    try:
        subprocess.run(
            ["systemd-run", "--on-active=%ds" % seconds, ROLLBACK_SCRIPT],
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


def _install_authorized_keys():
    """Live step for a bundle-delivered authorized_keys.

    sshd's StrictModes refuses a key file with loose permissions or
    the wrong owner, so the written file gets the node user's
    ownership and its directory mode 0700 (the file itself was
    swapped in at 0600), and ssh is enabled + started -- the same end
    state apply_bundle produces at claim time, reachable on a node
    whose claim bundle carried no key. Sandboxed, the step lands as a
    recorded intent, like the recovery steps beside it.
    """
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "ssh-keys-install")
        return
    ssh_dir = os.path.dirname(AUTHORIZED_KEYS_PATH)
    try:
        os.chmod(ssh_dir, 0o700)
    except OSError:
        pass
    try:
        import pwd

        entry = pwd.getpwnam(NODE_USER)
        for path in (NODE_HOME, ssh_dir, AUTHORIZED_KEYS_PATH):
            try:
                os.chown(path, entry.pw_uid, entry.pw_gid)
            except OSError:
                pass
    except (KeyError, OSError):
        pass
    import subprocess

    for args in (["systemctl", "enable", "ssh"],
                 ["systemctl", "start", "ssh"]):
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  timeout=30)
            if proc.returncode != 0:
                _update_log("ssh enable/start failed (%s): %s"
                            % (" ".join(args), proc.stderr.strip()[:200]))
        except Exception as exc:
            _update_log("ssh enable/start errored: %r" % (exc,))


def _run_recovery_install_steps(written_targets):
    """The install plan's live steps for the targets just written."""
    if _RECOVERY_SYSCTL_TARGET in written_targets:
        _sysctl_apply()
    if AUTHORIZED_KEYS_PATH in written_targets:
        _install_authorized_keys()
    for path in sorted(written_targets):
        if path.startswith("/etc/systemd/system/") \
                and path.endswith(".timer"):
            _enable_timer(os.path.basename(path))


# ---------------------------------------------------------------------------
# Root-channel Slice 1: the node-admin step executor (design SS2.3)
#
# Steps run IN MANIFEST ORDER, after the file swap, each mapped to a
# fixed argv template — a step never carries its own command. Every
# step that runs leaves a compensation record in pending.json BEFORE
# it runs (built at backup time, below), so both rollback paths — the
# armed update-rollback.sh timer and the inline health-failure path —
# can undo it: the script executes the same records after restoring
# files. Sandboxed, every action lands as a recorded intent instead,
# exactly like the recovery steps above.
# ---------------------------------------------------------------------------

def _run_admin_command(argv):
    """Run one fixed argv template for an admin step/compensation.
    Returns True on success. Sandboxed: records the intent and reports
    success — the sandbox harness inspects intents, never the system."""
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(),
                       "admin-cmd:" + " ".join(argv))
        return True
    import subprocess
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=60)
    except Exception as exc:
        _update_log("admin command errored (%s): %r"
                    % (" ".join(argv), exc))
        return False
    if proc.returncode != 0:
        _update_log("admin command failed (%s): %s"
                    % (" ".join(argv), proc.stderr.strip()[:200]))
        return False
    return True


def _linger_was_enabled():
    """Probe linger state for the node user (recorded at arm time so a
    rollback only disables linger the bundle itself enabled)."""
    if _UPDATE_SANDBOXED:
        return False
    import subprocess
    try:
        proc = subprocess.run(
            ["loginctl", "show-user", NODE_USER, "-p", "Linger",
             "--value"],
            capture_output=True, text=True, timeout=15)
        return proc.returncode == 0 and proc.stdout.strip() == "yes"
    except Exception:
        return False


def _compensation_for_step(step, existed_before, linger_before):
    """The fixed compensation record for one step (design SS2.3):
    argv templates that undo the step, run in reverse step order by
    whichever rollback path fires. File restoration itself is the
    rollback script's existing job and is not repeated here."""
    op = step.get("op")
    path = step.get("path")
    if op == "install-unit":
        unit = os.path.basename(path)
        if existed_before:
            actions = [["systemctl", "daemon-reload"],
                       ["systemctl", "restart", unit]]
        else:
            actions = [["systemctl", "disable", "--now", unit],
                       ["systemctl", "daemon-reload"]]
        return {"op": op, "unit": unit, "existed_before": existed_before,
                "actions": actions}
    if op == "install-dropin":
        if path.startswith(_TIMESYNCD_PREFIXES):
            actions = [["systemctl", "restart", "systemd-timesyncd"]]
        elif path.startswith("/etc/sysctl.d/"):
            actions = [["sysctl", "-p", path]]
        else:
            actions = [["systemctl", "daemon-reload"]]
        return {"op": op, "path": path, "actions": actions}
    if op == "enable-linger":
        actions = [] if linger_before else [
            ["loginctl", "disable-linger", NODE_USER]]
        return {"op": op, "linger_was_enabled": linger_before,
                "actions": actions}
    if op == "capture-framebuffer":
        # An action op has no state to undo; a capture already
        # returned cannot be un-returned, and must never roll back
        # unrelated state (design SS3.3).
        return {"op": op, "path": None, "actions": []}
    # set-flag: the flag's consumer is a console cycle hook; restoring
    # the file (the rollback script's job) IS the compensation.
    return {"op": op, "path": path, "actions": []}


def _build_compensations(manifest, backup_index, linger_before):
    existed = {entry["path"]: bool(entry.get("existed"))
               for entry in backup_index}
    return [
        _compensation_for_step(
            step, existed.get(step.get("path"), False), linger_before)
        for step in manifest.get("steps") or []
    ]


def _run_compensations(compensations):
    """Execute compensation records in REVERSE step order, best
    effort: a failing compensation is logged, never a reason to stop
    unwinding the rest."""
    for record in reversed(compensations or []):
        for argv in record.get("actions") or []:
            _run_admin_command(list(argv))


# ---------------------------------------------------------------------------
# Root-channel Slice 3: framebuffer capture (design SS3.3)
#
# An ACTION op, not a state op: read /dev/fb0 geometry from sysfs,
# copy the frame TWICE 250 ms apart and keep the second (a capture
# taken while curses is mid-draw can tear), convert to PNG in pure
# stdlib (zlib + struct -- no Pillow on a bare node; the console is
# stdlib-only), downscale until the PNG fits the 1 MiB cap, and return
# it on the NEW return path POST /fleet/capture/<machine_id>. A
# missing/unreadable framebuffer degrades to a reported
# "no-framebuffer" result -- never a failed bundle, never a rollback
# of unrelated state. Deduplicated by (admin_id, bundle version):
# the same pair never captures twice.
# ---------------------------------------------------------------------------

def _fb_geometry(sysfs_root=None):
    """(width, height, bits_per_pixel, stride) from fb sysfs, or
    None when the framebuffer is absent or its geometry is unusable."""
    root = sysfs_root or FB_SYSFS_ROOT
    try:
        with open(os.path.join(root, "virtual_size")) as fh:
            w_text, h_text = fh.read().strip().split(",")[:2]
        with open(os.path.join(root, "bits_per_pixel")) as fh:
            bpp = int(fh.read().strip())
        try:
            with open(os.path.join(root, "stride")) as fh:
                stride = int(fh.read().strip())
        except (OSError, ValueError):
            stride = 0
        width, height = int(w_text), int(h_text)
    except (OSError, ValueError):
        return None
    if width <= 0 or height <= 0 or bpp not in (16, 24, 32):
        return None
    bytes_per_px = bpp // 8
    if stride < width * bytes_per_px:
        stride = width * bytes_per_px
    return width, height, bpp, stride


def _encode_png_rgb(width, height, rows):
    """Encode RGB rows (list of bytes, width*3 each) as a PNG using
    only zlib + struct. Filter type 0 per scanline."""
    import struct
    import zlib
    def chunk(tag, data):
        out = struct.pack(">I", len(data)) + tag + data
        out += struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return out
    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def _frame_to_png(raw, width, height, bpp, stride):
    """Convert one raw frame to (png_bytes, out_w, out_h), downscaling
    by integer factors until the PNG fits CAPTURE_MAX_BYTES."""
    bytes_per_px = bpp // 8
    factor = 1
    while True:
        out_w = max(1, width // factor)
        out_h = max(1, height // factor)
        rows = []
        for oy in range(out_h):
            src_y = oy * factor
            base = src_y * stride
            row = bytearray()
            for ox in range(out_w):
                off = base + (ox * factor) * bytes_per_px
                px = raw[off:off + bytes_per_px]
                if len(px) < bytes_per_px:
                    px = px + b"\x00" * (bytes_per_px - len(px))
                if bpp == 32:
                    # fb32 is typically BGRA/XRGB on little-endian.
                    b, g, r = px[0], px[1], px[2]
                elif bpp == 24:
                    b, g, r = px[0], px[1], px[2]
                else:  # 16 bpp RGB565, little-endian
                    val = px[0] | (px[1] << 8)
                    r = ((val >> 11) & 0x1F) * 255 // 31
                    g = ((val >> 5) & 0x3F) * 255 // 63
                    b = (val & 0x1F) * 255 // 31
                row += bytes((r, g, b))
            rows.append(bytes(row))
        png = _encode_png_rgb(out_w, out_h, rows)
        if len(png) <= CAPTURE_MAX_BYTES or (out_w == 1 and out_h == 1):
            return png, out_w, out_h
        factor *= 2


def _read_framebuffer_png():
    """Capture the framebuffer as (png, w, h), or None for
    no-framebuffer. Reads the device twice, 250 ms apart, and keeps
    the second frame (design SS3.3 anti-tearing rule). Sandboxed:
    still reads the (possibly fixture) device, so sandbox tests
    exercise the real conversion; only the upload is an intent."""
    geom = _fb_geometry()
    if geom is None:
        return None
    width, height, bpp, stride = geom
    need = stride * height
    frames = []
    for idx in range(2):
        try:
            with open(FB_DEVICE_PATH, "rb") as fh:
                frames.append(fh.read(need))
        except OSError:
            return None
        if idx == 0 and not _UPDATE_SANDBOXED:
            time.sleep(0.25)
    raw = frames[-1]
    if len(raw) < need:
        return None
    return _frame_to_png(raw, width, height, bpp, stride)


def _upload_capture(png, version):
    """POST one PNG on the capture return path. Returns True on a
    200. Sandboxed: records the intent and reports success -- the
    sandbox harness inspects intents, never the network."""
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(),
                       "capture-upload:%s:%s"
                       % (version, hashlib.sha256(png).hexdigest()))
        return True
    url = "%s/fleet/capture/%s" % (UPDATE_BASE.rstrip("/"), _machine_id())
    req = urllib.request.Request(
        url, data=png, method="POST",
        headers={"Content-Type": "image/png",
                 "X-Bundle-Version": str(version or ""),
                 "User-Agent": "freetalon-node-console"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as exc:
        _update_log("capture upload failed: %r" % (exc,))
        return False


def _do_capture_framebuffer(manifest):
    """Execute the capture-framebuffer action op. NEVER raises: every
    outcome is a reported detail string (design SS3.3). Returns the
    detail the bundle report must carry. Records the dedup pair in
    update state before returning, whatever the outcome was."""
    admin_id = manifest.get("admin_id") or CAPTURE_ADMIN_ID
    version = manifest.get("version") or ""
    state = _load_update_state()
    done = state.get("captures_done") or []
    pair = "%s@%s" % (admin_id, version)
    if pair in done:
        detail = "node-admin %s: capture deduplicated %s" % (
            admin_id, version)
        _update_log(detail)
        return detail
    result = _read_framebuffer_png()
    if result is None:
        detail = "node-admin %s: no-framebuffer" % (admin_id,)
    else:
        png, out_w, out_h = result
        digest = hashlib.sha256(png).hexdigest()
        if _upload_capture(png, version):
            detail = ("node-admin %s: captured %dx%d sha256 %s"
                      % (admin_id, out_w, out_h, digest))
        else:
            detail = ("node-admin %s: capture-upload-failed %dx%d "
                      "sha256 %s" % (admin_id, out_w, out_h, digest))
    state = _load_update_state()
    done = state.get("captures_done") or []
    if pair not in done:
        done.append(pair)
    state["captures_done"] = done[-64:]
    state["capture_detail"] = detail
    _save_update_state(state)
    _update_log(detail)
    return detail



def _run_admin_steps(manifest):
    """Run a node-admin bundle's steps in manifest order. Raises
    ValueError on the first step whose fixed actions fail — the
    caller rolls the whole bundle back; there is no partial state."""
    for step in manifest.get("steps") or []:
        op = step.get("op")
        path = step.get("path")
        if op == "install-unit":
            unit = os.path.basename(path)
            for argv in (["systemctl", "daemon-reload"],
                         ["systemctl", "enable", unit],
                         ["systemctl", "restart", unit]):
                if not _run_admin_command(argv):
                    raise ValueError(
                        "install-unit step failed for %s" % unit)
        elif op == "install-dropin":
            if path.startswith("/etc/sysctl.d/"):
                argv_list = [["sysctl", "-p", path]]
            elif path.startswith(_TIMESYNCD_PREFIXES):
                argv_list = [["systemctl", "restart", "systemd-timesyncd"],
                             ["timedatectl", "set-ntp", "true"]]
            else:  # /etc/systemd/system.conf.d/
                argv_list = [["systemctl", "daemon-reload"]]
            for argv in argv_list:
                if not _run_admin_command(argv):
                    raise ValueError(
                        "install-dropin step failed for %s" % path)
        elif op == "enable-linger":
            if not _run_admin_command(
                    ["loginctl", "enable-linger", NODE_USER]):
                raise ValueError("enable-linger step failed")
        elif op == "capture-framebuffer":
            # Action op: its own result IS the outcome; it never
            # raises and never rolls the bundle back (SS3.3).
            _do_capture_framebuffer(manifest)
        elif op == "set-flag":
            _update_log("node-admin set-flag: %s in place" % path)
        else:  # pragma: no cover - verify refuses unknown ops first
            raise ValueError("unknown op: %s" % (op,))


def _probe_unit_active(unit):
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "health:unit-active:" + unit)
        return True
    import subprocess
    try:
        proc = subprocess.run(["systemctl", "is-active", unit],
                              capture_output=True, text=True, timeout=15)
        return proc.returncode == 0 and proc.stdout.strip() == "active"
    except Exception:
        return False


def _probe_listener(addr, port):
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(),
                       "health:listener:%s:%d" % (addr, port))
        return True
    try:
        with socket.create_connection((addr, port), timeout=3):
            return True
    except OSError:
        return False


def _probe_timedate_synced():
    if _UPDATE_SANDBOXED:
        _record_intent(_load_update_state(), "health:timedate-synced")
        return True
    import subprocess
    try:
        proc = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=15)
        return proc.returncode == 0 and proc.stdout.strip() == "yes"
    except Exception:
        return False


def _probe_file_present(path):
    return os.path.exists(_target_path(path))


def _health_probe_once(probe):
    if probe.startswith("unit-active:"):
        return _probe_unit_active(probe.split(":", 1)[1])
    if probe.startswith("listener:"):
        addr, _, port = probe[len("listener:"):].rpartition(":")
        return _probe_listener(addr, int(port))
    if probe == "timedate-synced":
        return _probe_timedate_synced()
    if probe.startswith("file-present:"):
        return _probe_file_present(probe.split(":", 1)[1])
    return False


def _run_health_check(health_check):
    """Evaluate the bundle's named health probe (design SS2.1/SS2.3),
    polling until timeout_s. Sandboxed probes resolve on the first
    pass (their intents are the record)."""
    probe = health_check.get("probe")
    timeout = health_check.get("timeout_s", 60)
    deadline = time.time() + timeout
    while True:
        if _health_probe_once(probe):
            return True
        if _UPDATE_SANDBOXED or time.time() >= deadline:
            return False
        time.sleep(min(2, max(0, deadline - time.time())))


def _restore_backups(pending):
    """Restore every file a bundle touched from its backup dir — the
    in-console mirror of update-rollback.sh's file section, used by
    the inline health/step-failure rollback path."""
    backup_dir = pending.get("backup_dir") or ""
    netplan_touched = False
    for entry in pending.get("files") or []:
        target = entry.get("path")
        if not target:
            continue
        live = _target_path(target)
        if target.startswith("/etc/netplan/"):
            netplan_touched = True
        if entry.get("existed"):
            mirror = os.path.join(backup_dir, target.lstrip("/"))
            if os.path.exists(mirror):
                os.makedirs(os.path.dirname(live), exist_ok=True)
                tmp = live + ".freetalon-tmp"
                shutil.copy2(mirror, tmp)
                os.replace(tmp, live)
        else:
            try:
                os.unlink(live)
            except OSError:
                pass
    if netplan_touched:
        _netplan_apply()


def _rollback_admin_apply(pending, reason):
    """Inline rollback for a node-admin bundle whose steps or health
    check failed AFTER the swap (design SS2.3: health failure is a
    rollback, not a refusal): compensations in reverse, files
    restored, the version marked rolled-back so it is never retried,
    and the outcome reported with the admin_id prefix."""
    _run_compensations(pending.get("compensations"))
    _restore_backups(pending)
    version = pending.get("version")
    admin_id = pending.get("admin_id")
    state = _load_update_state()
    state["rolled_back_version"] = version
    state["last_result"] = "rolled-back"
    state["last_detail"] = "node-admin %s: rolled back (%s)" % (
        admin_id, reason)
    state.pop("pending_confirm", None)
    _save_update_state(state)
    try:
        os.unlink(PENDING_FILE)
    except OSError:
        pass
    _update_log(state["last_detail"])
    report_update_state("rolled-back", version)
    return "rolled-back"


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



# Root of the PCI sysfs tree, a module constant so tests can point
# the enumeration at a fixture tree; production reads the real one.
_PCI_SYSFS_ROOT = "/sys/bus/pci/devices"

_PCI_HEX_DIGITS = frozenset("0123456789abcdef")


def _pci_hex(path):
    """One sysfs PCI attribute (vendor / device / class) as its
    normalized "0x..." string, or None when unreadable or malformed."""
    try:
        with open(path) as fh:
            raw = fh.read().strip().lower()
    except OSError:
        return None
    digits = raw[2:] if raw.startswith("0x") else ""
    if not digits or any(c not in _PCI_HEX_DIGITS for c in digits):
        return None
    return raw


def _pci_devices(root=None):
    """Enumerate PCI devices from sysfs: one {"address", "vendor",
    "device", "class"} entry per device, sorted by address. A device
    whose attributes cannot be read is skipped -- a partial inventory
    is honest; a fabricated entry is not."""
    base_root = root or _PCI_SYSFS_ROOT
    try:
        names = sorted(os.listdir(base_root))
    except OSError:
        return []
    devices = []
    for name in names:
        base = os.path.join(base_root, name)
        vendor = _pci_hex(os.path.join(base, "vendor"))
        device = _pci_hex(os.path.join(base, "device"))
        klass = _pci_hex(os.path.join(base, "class"))
        if vendor is None or device is None or klass is None:
            continue
        devices.append(
            {"address": name, "vendor": vendor, "device": device, "class": klass}
        )
    return devices


def _is_gpu_class(klass):
    """Display-class PCI devices (class 0x03xxxx -- VGA, XGA, 3D and
    other display controllers) are the fleet's GPUs."""
    return isinstance(klass, str) and klass.startswith("0x03")


def _hardware_inventory(root=None):
    """The node's hardware inventory for the fleet report (BACKLOG
    #120): every PCI device, with the display-class subset broken
    out as "gpus". Sampled fresh on each report like the metrics, so
    a card fitted at a maintenance stop appears without a console
    restart; the control side keeps the latest inventory per node."""
    devices = _pci_devices(root)
    return {
        "pci": devices,
        "gpus": [entry for entry in devices if _is_gpu_class(entry["class"])],
    }


# When the last fleet check-in (report) actually LANDED. Every report
# path funnels through report_update_state, so this is stamped there.
# The ambient screensaver reads it: a node that stops checking in
# should LOOK stopped, in graded stages (see _checkin_stage) — never
# binary alive/dead. 0.0 means no check-in has landed yet.
_LAST_CHECKIN = {"ok_at": 0.0}


def report_update_state(result=None, bundle_version=None):
    """Tell the control side who this node is and where its updates
    stand. Best effort and silent on failure — the next poll retries,
    and the fleet state on the control side is informational.

    Every report also carries a metrics sample (see _metrics_sample)
    and a hardware inventory (see _hardware_inventory); the updater
    thread reports once per poll cycle even when nothing was applied,
    which is what keeps the dashboard's per-node metrics live."""
    state = _load_update_state()
    if result is not None:
        state["last_result"] = result
        _save_update_state(state)
    try:
        metrics = _metrics_sample()
    except Exception:
        metrics = None
    try:
        hardware = _hardware_inventory()
    except Exception:
        hardware = None
    payload = {
        "machine_id": _machine_id(),
        "hostname": node_name(),
        "mac": node_mac(),
        "console_version": CONSOLE_VERSION,
        "admin_ops": admin_ops(),
        "bundle_version": (bundle_version if bundle_version is not None
                           else state.get("applied_version")),
        "last_result": (result if result is not None
                        else state.get("last_result")),
        "last_detail": state.get("last_detail"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metrics": metrics,
        "hardware": hardware,
    }
    status, body = _http_json("%s/fleet/report" % UPDATE_BASE.rstrip("/"),
                              payload=payload)
    if isinstance(body, dict):
        # Gossip key distribution rides the report response
        # (GOSSIP.md, "Key material"); the body is otherwise the
        # node's public view, which the console does not consume.
        _note_gossip_material(body.get("gossip"))
    if status == 200:
        _LAST_CHECKIN["ok_at"] = time.time()
    return status == 200


def _confirm_applied(state, pending, result):
    """Mark a bundle applied: the pending record goes away (which is
    what disarms the rollback), the outcome is reported, and a reboot
    flag is honoured last."""
    version = pending["version"]
    state["applied_version"] = version
    state.pop("pending_confirm", None)
    if pending.get("capture_detail"):
        # Slice 3 (SS3.3): a capture bundle reports the capture
        # outcome itself, not the generic applied line.
        state["last_detail"] = pending["capture_detail"]
    elif pending.get("admin_id"):
        # Design SS2.3: admin outcomes are reported with the admin_id
        # prefix so the action is identifiable across re-issues.
        state["last_detail"] = "node-admin %s: applied" % (
            pending["admin_id"],)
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
    is_admin = manifest.get("kind") == "node-admin"
    linger_before = False
    if is_admin and any(step.get("op") == "enable-linger"
                        for step in manifest.get("steps") or []):
        # Probed and recorded at arm time (design SS2.3): a rollback
        # disables linger only when THIS bundle enabled it.
        linger_before = _linger_was_enabled()
    pending = {
        "version": version,
        "console_version": manifest.get("console_version"),
        "backup_dir": backup_dir,
        "files": backup_index,
        "reboot_after_apply": bool(manifest.get("reboot_after_apply")),
        "armed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if is_admin:
        # Slice 1: the admin record rides pending.json — steps,
        # per-step compensation records (executed by either rollback
        # path), and the health check that gates confirmation.
        pending["admin_id"] = manifest.get("admin_id")
        pending["steps"] = manifest.get("steps") or []
        pending["compensations"] = _build_compensations(
            manifest, backup_index, linger_before)
        if manifest.get("health_check"):
            pending["health_check"] = manifest["health_check"]
        pending["rollback_seconds"] = _rollback_seconds(manifest)
    with open(PENDING_FILE, "w") as fh:
        json.dump(pending, fh, indent=2)
    _arm_rollback_timer(pending.get("rollback_seconds", 90))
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
        elif target == AUTHORIZED_KEYS_PATH:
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
    if is_admin:
        # Steps run in manifest order, then the health check gates
        # confirmation (design SS2.3). Either failing rolls the whole
        # bundle back inline — compensations + file restore — rather
        # than leaving partial admin state for the timer to find.
        try:
            _run_admin_steps(manifest)
        except ValueError as exc:
            return _rollback_admin_apply(pending, str(exc))
        health = manifest.get("health_check")
        if health and not _run_health_check(health):
            return _rollback_admin_apply(
                pending, "health check failed: %s" % health.get("probe"))
        # Only a bundle that actually ran a capture step in THIS
        # apply may report the capture detail. Copying any stale
        # capture_detail left in state by an earlier capture bundle
        # made every later admin bundle misreport that old detail
        # (2026-12-31: the NTP drop-in bundle on 8abf/9c00 reported
        # the previous fb-capture detail and was recorded FAILED).
        if any(step.get("op") == "capture-framebuffer"
               for step in manifest.get("steps") or []):
            _cap_state = _load_update_state()
            if _cap_state.get("capture_detail"):
                pending["capture_detail"] = _cap_state["capture_detail"]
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
    health = pending.get("health_check")
    if health and not _run_health_check(health):
        # A swapped-in admin bundle still has to pass its health check
        # in the new process before it may confirm (design SS2.3).
        _rollback_admin_apply(
            pending, "health check failed at startup: %s"
            % health.get("probe"))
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
# Fleet gossip (GOSSIP.md): this node trades tiny signed state packets
# with its peers every few seconds and keeps a peer table of what it
# has heard, so the covey's health does not depend on the central
# check-in — and this console can show the fleet as known from HERE
# while the control side is dark.
#
# The engine lives in the sibling gossip module (freetalon/pairing/
# gossip.py in the repo, shipped beside this file on the node). It is
# loaded lazily and tolerantly: a node whose bundle predates gossip
# simply runs without it — never an error, never a traceback in the
# UI. BOUNDARY: the peer table is health/display hearsay only;
# nothing may feed it to a control decision. See GOSSIP.md.
# --------------------------------------------------------------------------

_GOSSIP_TABLE = None
_CHIRP_CACHE = None


def _load_gossip_module():
    try:
        from freetalon.pairing import gossip
        return gossip
    except Exception:
        pass
    try:
        import gossip
        return gossip
    except Exception:
        return None


def _load_chirp_derive_module():
    try:
        from freetalon.pairing import chirp_derive
        return chirp_derive
    except Exception:
        pass
    try:
        import chirp_derive
        return chirp_derive
    except Exception:
        return None


def _chirp_cache():
    """The slice-2 ChirpCache this console's gossip service records
    verified v2 packets into (slice 3 wiring), or None when the
    derive module is absent (a bundle that predates chirp)."""
    return _CHIRP_CACHE


def _note_gossip_material(material):
    """Persist gossip key material from a fleet report response
    (GOSSIP.md, "Key material") into the update state. The previous
    epoch is kept alongside: verifiers accept it during a rotation,
    so a key change never partitions the mesh."""
    if not isinstance(material, dict):
        return
    key = material.get("key")
    epoch = material.get("epoch")
    if not isinstance(key, str) or not key or not isinstance(epoch, int):
        return
    try:
        state = _load_update_state()
        current = state.get("gossip") or {}
        if current.get("key") == key and current.get("epoch") == epoch:
            return
        if current.get("key") and current.get("epoch") != epoch:
            state["gossip_prev"] = current
        state["gossip"] = {"key": key, "epoch": epoch}
        _save_update_state(state)
    except Exception:
        pass


def _gossip_keyring():
    """epoch -> key bytes, from the update state. The gossip service
    re-reads this per packet, so material learned (or rotated)
    mid-run takes effect without a console restart."""
    ring = {}
    try:
        state = _load_update_state()
    except Exception:
        return ring
    for slot in ("gossip", "gossip_prev"):
        entry = state.get(slot) or {}
        key = entry.get("key")
        epoch = entry.get("epoch")
        if isinstance(key, str) and isinstance(epoch, int):
            try:
                ring[int(epoch)] = bytes.fromhex(key)
            except ValueError:
                pass
    return ring


_GOSSIP_SERVICE = None


def _gossip_health():
    """This node's own gossip state, for its own screen: a node
    that cannot speak must LOOK mute (2026-12-22, QUEUE N D2 —
    77fa's service sat bound-but-silent for hours after a power
    cycle and no surface anywhere showed it)."""
    svc = _GOSSIP_SERVICE
    if svc is None:
        return {"ok": False, "note": "gossip off"}
    try:
        st = svc.stats()
    except Exception:
        return {"ok": False, "note": "gossip unknown"}
    if st.get("mute"):
        return {"ok": False, "note": "gossip mute: %s" % st["mute"]}
    age = st.get("last_send_age_s")
    if age is None or age > 30.0:
        return {"ok": False, "note": "gossip not sending"}
    if st.get("last_error"):
        return {"ok": False, "note": "gossip send failing"}
    return {"ok": True, "note": "gossip ok - %d sent" % st["sent_ok"]}


def _chirp_health():
    """This node's chirp v2 state, for its own screen — the same
    named-not-silent discipline as _gossip_health. The §7.4 key wart
    rides here honestly: with no key material the service is chirp-
    mute under the shared "no-key" reason, because key material still
    arrives via the central report path in this slice (noted, not
    fixed — design §7.4)."""
    svc = _GOSSIP_SERVICE
    cache = _CHIRP_CACHE
    if cache is None:
        return {"ok": False, "note": "chirp off"}
    if svc is None:
        return {"ok": False, "note": "chirp off"}
    try:
        st = svc.stats()
    except Exception:
        return {"ok": False, "note": "chirp unknown"}
    if not st.get("chirp_enabled"):
        return {"ok": False, "note": "chirp off"}
    if st.get("mute"):
        return {"ok": False, "note": "chirp mute: %s" % st["mute"]}
    age = st.get("chirp_last_send_age_s")
    if age is None or age > 10.0:
        return {"ok": False, "note": "chirp not sending"}
    if st.get("chirp_last_error"):
        return {"ok": False, "note": "chirp send failing"}
    return {"ok": True,
            "note": "chirp ok - %d sent, %d peers heard"
                    % (st["chirp_sent_ok"], len(cache))}


def _build_gossip_service(mod, table, server_host, persist_path):
    """Assemble the gossip service with chirp slice-3 wiring: the
    same service/socket also emits v2 chirp at the design cadence
    (2 s ±10 %, the gossip module's defaults) from this console's
    _chirp_sample, and records verified chirp packets into a fresh
    ChirpCache alongside the v1 PeerTable. Key material path is
    UNCHANGED (§7.4): _gossip_keyring feeds both packet types. When
    the derive module is absent the service is v1-only, never an
    error."""
    global _CHIRP_CACHE
    cache = _CHIRP_CACHE  # survives a supervised service restart
    if cache is None:
        dmod = _load_chirp_derive_module()
        if dmod is not None:
            try:
                cache = dmod.ChirpCache(_machine_id())
            except Exception:
                cache = None
        _CHIRP_CACHE = cache
    return mod.GossipService(
        table=table,
        keyring_fn=_gossip_keyring,
        self_id=_machine_id(),
        hostname_fn=node_name,
        metrics_fn=_metrics_sample,
        version_fn=lambda: CONSOLE_VERSION,
        port=int(os.environ.get("FREETALON_GOSSIP_PORT",
                                str(mod.DEFAULT_PORT))),
        server_host=server_host,
        persist_path=persist_path,
        chirp_cache=cache,
        chirp_sample_fn=_chirp_sample if cache is not None else None,
    )


def gossip_thread():
    """Background peer gossip, alongside the updater and the beacon.
    Weather rules: never raises, never touches the screen. A node
    with no key material yet stays mute and deaf until its next
    report brings the key — there is no unauthenticated mode.

    SUPERVISED (2026-12-22, QUEUE N D2): service.run() returning —
    a bind failure at boot, a dead socket — used to end gossip for
    the whole process lifetime, silently. The loop below brings
    the service back after a backoff, forever; the peer table
    object survives restarts, so the covey is not forgotten."""
    global _GOSSIP_TABLE, _GOSSIP_SERVICE
    mod = _load_gossip_module()
    if mod is None:
        return
    try:
        path = os.path.join(UPDATE_DIR, "gossip-peers.json")
        table = mod.PeerTable.load(path, _machine_id()) or \
            mod.PeerTable(_machine_id())
        _GOSSIP_TABLE = table
        server_host = UPDATE_BASE.split("://", 1)[-1].split(":")[0] \
            .split("/")[0] or "10.50.0.1"
        while True:
            service = _build_gossip_service(mod, table, server_host, path)
            _GOSSIP_SERVICE = service
            try:
                service.run()
            except Exception:
                pass
            time.sleep(30.0)
    except Exception:
        return


# --------------------------------------------------------------------------
# CHIRP peer-state observability (Finding 2C, 2026-12-31): a read-only
# local Unix domain socket serving the live peer table, monotonic
# last-seen ages, and send/receive counters directly from the console's
# in-memory gossip/chirp state — no central server, no dashboard
# connection, no job data, no TCP listener.
#
# BOUNDARY (GOSSIP.md): the returned peer table is display/diagnostic
# hearsay only. Never feed it to a control decision.
# --------------------------------------------------------------------------

CHIRP_STATE_SOCKET = (
    os.environ.get("FREETALON_CHIRP_SOCKET")
    or os.path.join(VAR, "chirp.sock")
)

_CHIRP_STAGE_RANK = {
    "fresh": 0,
    "stale": 1,
    "fading": 2,
    "partitioned": 3,
    "silent": 4,
}


def _round_opt(value, digits=3):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), digits)


def _empty_chirp_counters():
    return {
        "v1_sent_ok": None,
        "v1_sent_fail": None,
        "v1_recv_ok": None,
        "v1_recv_drop": None,
        "v1_last_send_age_s": None,
        "v1_last_recv_age_s": None,
        "chirp_sent_ok": None,
        "chirp_sent_fail": None,
        "chirp_recv_ok": None,
        "chirp_recv_drop": None,
        "chirp_last_send_age_s": None,
        "chirp_last_recv_age_s": None,
        "parse_drop": None,
    }


def _chirp_service_summary(service, keyring_fn=None):
    """Build the service status + counters block. Absent/unknown values
    stay None (never fabricated zeros)."""
    if keyring_fn is None:
        keyring_fn = _gossip_keyring
    try:
        ring = keyring_fn() or {}
        key_epoch = max(ring) if ring else None
    except Exception:
        key_epoch = None
    if service is None:
        return {
            "running": False,
            "chirp_enabled": None,
            "status": "off",
            "mute": None,
            "last_error": None,
            "chirp_last_error": None,
            "key_epoch": key_epoch,
            "counters": _empty_chirp_counters(),
        }
    try:
        st = service.stats()
    except Exception:
        return {
            "running": True,
            "chirp_enabled": None,
            "status": "unknown",
            "mute": None,
            "last_error": None,
            "chirp_last_error": None,
            "key_epoch": key_epoch,
            "counters": _empty_chirp_counters(),
        }
    chirp_enabled = bool(st.get("chirp_enabled"))
    mute = st.get("mute")
    last_error = st.get("last_error")
    chirp_last_error = st.get("chirp_last_error")
    send_age = st.get("last_send_age_s")
    chirp_send_age = st.get("chirp_last_send_age_s")
    if mute:
        status = "mute"
    elif chirp_last_error or last_error:
        status = "failing"
    elif chirp_enabled and (chirp_send_age is None or chirp_send_age > 10.0):
        status = "quiet"
    elif (not chirp_enabled) and (send_age is None or send_age > 30.0):
        status = "quiet"
    else:
        status = "ok"
    return {
        "running": True,
        "chirp_enabled": chirp_enabled,
        "status": status,
        "mute": mute,
        "last_error": last_error,
        "chirp_last_error": chirp_last_error,
        "key_epoch": key_epoch,
        "counters": {
            "v1_sent_ok": st.get("sent_ok"),
            "v1_sent_fail": st.get("sent_fail"),
            "v1_recv_ok": st.get("recv_ok"),
            "v1_recv_drop": st.get("recv_drop"),
            "v1_last_send_age_s": _round_opt(send_age),
            "v1_last_recv_age_s": _round_opt(st.get("last_recv_age_s")),
            "chirp_sent_ok": st.get("chirp_sent_ok"),
            "chirp_sent_fail": st.get("chirp_sent_fail"),
            "chirp_recv_ok": st.get("chirp_recv_ok"),
            "chirp_recv_drop": st.get("chirp_recv_drop"),
            "chirp_last_send_age_s": _round_opt(chirp_send_age),
            "chirp_last_recv_age_s": _round_opt(st.get("chirp_last_recv_age_s")),
            "parse_drop": st.get("parse_drop"),
        },
    }


def chirp_state_snapshot(
    table=None,
    cache=None,
    service=None,
    *,
    _use_globals=False,
    self_id=None,
    hostname=None,
    now_wall_s=None,
    now_mono_ms=None,
    keyring_fn=None,
):
    """Assemble the live CHIRP peer-state document from the same
    in-memory PeerTable, ChirpCache, and GossipService objects that
    gossip_thread updates and tty1 renders.

    BOUNDARY (GOSSIP.md): display/diagnostic hearsay only. Ages are
    computed from the local monotonic clock, never foreign wall clocks.
    """
    if _use_globals:
        table = _GOSSIP_TABLE
        cache = _CHIRP_CACHE
        service = _GOSSIP_SERVICE
    if self_id is None:
        self_id = _machine_id()
    if hostname is None:
        hostname = node_name()
    if now_wall_s is None:
        now_wall_s = time.time()
    if now_mono_ms is None:
        now_mono_ms = int(time.monotonic() * 1000)

    merged = {}

    if cache is not None:
        for mid in cache.peers():
            if self_id and mid == self_id:
                continue
            entries = cache.packets(mid)
            derived = cache.derive(mid, now_mono_ms)
            latest = entries[-1].packet if entries else {}
            seq_gaps = derived.get("seq_gaps") or {}
            boot_ev = derived.get("boot_events") or []
            merged[mid] = {
                "machine_id": mid,
                "id_prefix": mid[:8],
                "hostname": None,
                "stage": derived.get("stage"),
                "last_seen_age_s": _round_opt(derived.get("age_s")),
                "second_hand": False,
                "sources": {
                    "chirp": {
                        "cached_packets": derived.get("packets"),
                        "age_s": _round_opt(derived.get("age_s")),
                        "missed": derived.get("missed"),
                        "stage": derived.get("stage"),
                        "last_seq": latest.get("seq"),
                        "cadence_ms": latest.get("cad"),
                        "lag_ms": _round_opt(derived.get("lag_ms"), 2),
                        "theta_ms": _round_opt(derived.get("theta_ms"), 2),
                        "theta_warm": derived.get("theta_warm"),
                        "drift_ppm": _round_opt(derived.get("drift_ppm"), 2),
                        "seq_gaps_total": seq_gaps.get("total"),
                        "boot_events_count": len(boot_ev),
                    },
                    "v1": None,
                },
            }

    if table is not None:
        self_prefix = self_id[:8] if self_id else None
        for entry in table.view():
            mid = entry.get("machine_id")
            prefix = entry.get("id_prefix") or (mid[:8] if mid else "")
            if self_id and mid == self_id:
                continue
            if self_prefix and not mid and prefix == self_prefix:
                continue
            target_key = mid if mid else prefix
            if not mid and prefix:
                for existing in merged:
                    if existing.startswith(prefix):
                        target_key = existing
                        break
            v1_info = {
                "stage": entry.get("stage"),
                "direct_age_s": _round_opt(entry.get("direct_age_s")),
                "best_age_s": _round_opt(entry.get("best_age_s")),
                "second_hand": bool(entry.get("second_hand")),
                "via": list(entry.get("via") or []),
                "seq": entry.get("seq"),
                "console_version": entry.get("console_version"),
            }
            if target_key in merged:
                rec = merged[target_key]
                if not rec.get("hostname") and entry.get("hostname"):
                    rec["hostname"] = entry.get("hostname")
                rec["sources"]["v1"] = v1_info
            else:
                direct_age = v1_info["direct_age_s"]
                age = direct_age if direct_age is not None \
                    else v1_info["best_age_s"]
                merged[target_key] = {
                    "machine_id": mid,
                    "id_prefix": prefix,
                    "hostname": entry.get("hostname"),
                    "stage": v1_info["stage"],
                    "last_seen_age_s": age,
                    "second_hand": v1_info["second_hand"],
                    "sources": {
                        "chirp": None,
                        "v1": v1_info,
                    },
                }

    peers = list(merged.values())
    peers.sort(key=lambda p: (
        _CHIRP_STAGE_RANK.get(p.get("stage"), 99),
        p["last_seen_age_s"] if p.get("last_seen_age_s") is not None
        else float("inf"),
        p.get("id_prefix") or "",
    ))
    return {
        "version": 1,
        "boundary": "display-only hearsay; never a control input (GOSSIP.md)",
        "generated_wall_s": round(float(now_wall_s), 3),
        "self_id": self_id,
        "hostname": hostname,
        "console_version": CONSOLE_VERSION,
        "service": _chirp_service_summary(service, keyring_fn=keyring_fn),
        "peer_count": len(peers),
        "peers": peers,
    }


def _safe_unlink_socket(path):
    """Unlink `path` only if it is a Unix domain socket. Returns True
    when the path is free to bind, False if a non-socket exists there."""
    import stat
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISSOCK(st.st_mode):
        return False
    try:
        os.unlink(path)
    except OSError:
        return False
    return True


def serve_chirp_socket(path=None, stop_event=None, snapshot_fn=None):
    """Serve live CHIRP peer-state JSON on a local Unix domain socket
    (mode 0600, read-only). Weather rules: never raises."""
    if path is None:
        path = CHIRP_STATE_SOCKET
    if snapshot_fn is None:
        snapshot_fn = lambda: chirp_state_snapshot(_use_globals=True)
    try:
        if len(os.fsencode(path)) > 107:
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if not _safe_unlink_socket(path):
            return
    except OSError:
        return
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        sock.bind(path)
        bound = True
        os.chmod(path, 0o600)
        sock.listen(8)
        sock.settimeout(0.25)
        while stop_event is None or not stop_event.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(1.0)
                payload = json.dumps(snapshot_fn(), sort_keys=True) + "\n"
                conn.sendall(payload.encode("utf-8"))
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
        if bound:
            _safe_unlink_socket(path)


def query_chirp_socket(path=None, timeout=2.0):
    """Read one JSON snapshot from the local CHIRP peer-state socket.
    Raises OSError / ValueError when unreachable or invalid — callers
    must never substitute fabricated zeros."""
    if path is None:
        path = CHIRP_STATE_SOCKET
    chunks = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        while True:
            buf = sock.recv(8192)
            if not buf:
                break
            chunks.append(buf)
    raw = b"".join(chunks).decode("utf-8").strip()
    if not raw:
        raise ValueError("empty response from chirp socket")
    return json.loads(raw)


def chirp_socket_thread():
    """Supervised daemon thread for the local CHIRP state socket.
    Never raises, never touches the screen."""
    while True:
        try:
            serve_chirp_socket()
        except Exception:
            pass
        time.sleep(5.0)



# --------------------------------------------------------------------------
# Identity beacon (slice 2, Pat 2026-12-07): the node blinks its fleet
# identity index on its management NIC LED via ethtool -p, so a person
# at the rack can count which node is which. Pattern per cycle: each
# node blinks its own index in its own slot (node 1 once, node 2
# twice, ...), then every node blinks marker_blinks times together in
# the marker slot as the loop marker; the rest of the cycle is dark.
# Slots are aligned to the wall clock (cycle offset = epoch mod
# cycle_s), so nodes sharing a clock run the sequence in step.
#
# The actuator lives here, inside the privileged console, because
# ethtool -p needs root and the node user shell cannot do it. It is
# configured ONLY through the signed-bundle channel: a bundle writes
# /etc/freetalon/beacon.json carrying this node's index, fleet size
# and enabled flag; the thread re-reads it every pass, so a later
# config-only bundle disables (or re-enables) the beacon with no
# console swap and no restart. No config file means no beacon.
# --------------------------------------------------------------------------

BEACON_FILE = os.path.join(ETC, "beacon.json")
BEACON_LOG_FILE = os.path.join(VAR, "beacon.log")
_BEACON_DEFAULTS = {
    "enabled": False,
    "index": 0,
    "fleet_size": 0,
    "interface": "",
    "cycle_s": 200.0,
    "slot_s": 20.0,
    "on_s": 1.0,
    "gap_s": 1.0,
    "marker_blinks": 3,
}


def _beacon_log(message):
    try:
        os.makedirs(VAR, exist_ok=True)
        with open(BEACON_LOG_FILE, "a") as fh:
            fh.write("%s %s\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message))
    except OSError:
        pass


def _load_beacon_config():
    """Read /etc/freetalon/beacon.json over the defaults. Returns the
    config dict, or None when the beacon must stay dark: no file, bad
    JSON, disabled, or an index/fleet_size/timing set that cannot
    describe a valid pattern. Never raises."""
    try:
        with open(BEACON_FILE) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    cfg = dict(_BEACON_DEFAULTS)
    for key in _BEACON_DEFAULTS:
        if key in raw:
            cfg[key] = raw[key]
    if cfg["enabled"] is not True:
        return None
    try:
        index = int(cfg["index"])
        fleet = int(cfg["fleet_size"])
        cycle = float(cfg["cycle_s"])
        slot = float(cfg["slot_s"])
        on = float(cfg["on_s"])
        gap = float(cfg["gap_s"])
        marker = int(cfg["marker_blinks"])
    except (TypeError, ValueError):
        return None
    if not (1 <= index <= fleet) or marker < 1:
        return None
    if slot * (fleet + 1) > cycle or on <= 0 or gap < 0 or slot <= 0:
        return None
    if index * (on + gap) > slot or marker * (on + gap) > slot:
        return None
    cfg.update({"index": index, "fleet_size": fleet, "cycle_s": cycle,
                "slot_s": slot, "on_s": on, "gap_s": gap,
                "marker_blinks": marker})
    return cfg


def beacon_phase(cfg, now):
    """Pure schedule math. For epoch time `now`, return a dict with
    kind "own" (this node's slot; blinks = its index), kind "marker"
    (the all-nodes slot; blinks = marker_blinks), or kind None when
    the node is dark at `now`. cycle_id identifies the cycle so a
    caller fires each slot at most once."""
    cycle = cfg["cycle_s"]
    slot = cfg["slot_s"]
    cycle_id = int(now // cycle)
    pos = now - cycle_id * cycle
    slot_idx = int(pos // slot)
    if slot_idx == cfg["index"] - 1:
        return {"kind": "own", "blinks": cfg["index"],
                "cycle_id": cycle_id, "slot": slot_idx}
    if slot_idx == cfg["fleet_size"]:
        return {"kind": "marker", "blinks": cfg["marker_blinks"],
                "cycle_id": cycle_id, "slot": slot_idx}
    return {"kind": None, "blinks": 0, "cycle_id": cycle_id,
            "slot": slot_idx}


def _iface_ipv4(name):
    import fcntl
    import struct
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(
            sock.fileno(), 0x8915,
            struct.pack("256s", name[:15].encode("utf-8")))
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        sock.close()


# Drivers whose ethtool -p (set_phys_id) is known to work. The fleet's
# onboard igc NICs are the counterexample proven live on the canary
# (2026-12-08): ethtool -p exits 255 "Cannot identify NIC: Operation
# not supported", while the nodes' ice fabric NICs support it.
_PHYS_ID_DRIVERS = {
    "ice", "ixgbe", "i40e", "igb", "e1000e", "mlx5_core", "bnxt_en",
    "tg3", "r8169",
}


def _iface_driver(name):
    try:
        return os.path.basename(
            os.readlink(os.path.join("/sys/class/net", name, "driver")))
    except OSError:
        return ""


def _beacon_score(driver, addr):
    """Pure candidate scoring: a driver that can blink beats one that
    cannot; carrying the fleet-segment address breaks ties."""
    score = 0
    if driver in _PHYS_ID_DRIVERS:
        score += 2
    if addr and addr.startswith("10.50."):
        score += 1
    return score


def _beacon_candidates(cfg):
    """Ordered blink candidates: the config override alone when set,
    else physical up interfaces best-first by _beacon_score (name as
    the deterministic tiebreak)."""
    override = cfg.get("interface") or ""
    if override:
        return [override]
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return []
    scored = []
    for name in names:
        if name == "lo":
            continue
        base = os.path.join("/sys/class/net", name)
        if not os.path.exists(os.path.join(base, "device")):
            continue  # virtual (bridge/veth/tun): no LED to blink
        try:
            with open(os.path.join(base, "operstate")) as fh:
                state = fh.read().strip()
        except OSError:
            continue
        if state not in ("up", "unknown", "down"):
            continue
        driver = _iface_driver(name)
        addr = _iface_ipv4(name)
        scored.append((-_beacon_score(driver, addr), name))
    scored.sort()
    return [name for _neg, name in scored]


def _beacon_iface(cfg, exclude=frozenset()):
    """First blink candidate not in `exclude` (interfaces already
    proven unable to blink), or None."""
    for name in _beacon_candidates(cfg):
        if name not in exclude:
            return name
    return None


def _beacon_blink_once(iface, on_s):
    """One LED-on pulse: ethtool -p for the requested seconds (the
    tool takes whole seconds; the pattern's sub-second shape comes
    from the gap sleeps between pulses). Logged with exit status --
    this log line is the actuator's firing record. Returns the exit
    code, or None when ethtool could not be run at all."""
    import subprocess
    tool = os.environ.get("FREETALON_ETHTOOL", "ethtool")
    seconds = max(1, int(round(on_s)))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [tool, "-p", iface, str(seconds)],
            capture_output=True, text=True, timeout=20)
        rc = proc.returncode
        detail = (proc.stderr or "").strip()[:120]
    except Exception as exc:
        rc = None
        detail = "error %r" % (exc,)
    elapsed = time.monotonic() - started
    _beacon_log("blink iface=%s seconds=%d exit=%s elapsed_ms=%d %s"
                % (iface, seconds, rc, int(elapsed * 1000), detail))
    return rc


def _beacon_fire(cfg, phase, iface):
    """Run one slot's blink pattern, honouring the on/gap shape."""
    count = phase["blinks"]
    _beacon_log("fire kind=%s blinks=%d iface=%s cycle=%d"
                % (phase["kind"], count, iface, phase["cycle_id"]))
    unsupported = count > 0
    for k in range(count):
        if _beacon_blink_once(iface, cfg["on_s"]) != 255:
            unsupported = False
        if k < count - 1:
            # ethtool -p blocks for the whole identify window, so
            # the dark gap is slept after the call returns -- an
            # on+gap budget would collapse to a solid light.
            time.sleep(cfg["gap_s"])
    return unsupported


def _beacon_tick(cfg, now, fired, iface):
    """One scheduler step: fire the current slot's pattern if this
    cycle has not fired it yet. `fired` is the caller's set of
    (cycle_id, kind) keys. Returns (phase, unsupported) -- the
    phase fired and whether every pulse on this interface came
    back 255 (ethtool -p unsupported) -- or None."""
    phase = beacon_phase(cfg, now)
    if phase["kind"] is None:
        return None
    key = (phase["cycle_id"], phase["kind"])
    if key in fired:
        return None
    fired.add(key)
    for old in [k for k in fired if k[0] < phase["cycle_id"]]:
        fired.discard(old)
    unsupported = _beacon_fire(cfg, phase, iface)
    return phase, unsupported


def beacon_thread():
    """The beacon scheduler. Re-reads the config every pass so a
    bundle-delivered disable lands within a second, with no restart.
    Interfaces that prove unable to blink (every pulse 255) are
    excluded and the next candidate takes over -- the fleet's igc
    management NICs cannot blink, their ice fabric NICs can. Never
    raises -- a beacon fault must not take the console down."""
    fired = set()
    armed = None
    bad = set()
    bad_signature = None
    while True:
        try:
            cfg = _load_beacon_config()
            if cfg is None:
                if armed is not None:
                    _beacon_log("beacon dark (disabled or unconfigured)")
                    armed = None
                fired.clear()
                bad.clear()
                time.sleep(2)
                continue
            signature = (cfg["index"], cfg["fleet_size"],
                         cfg.get("interface") or "")
            if bad_signature != signature:
                bad = set()
                bad_signature = signature
            iface = _beacon_iface(cfg, frozenset(bad))
            if iface is None:
                if armed is not None:
                    _beacon_log("beacon dark (no blinkable interface)")
                    armed = None
                time.sleep(5)
                continue
            arm_key = signature + (iface,)
            if armed != arm_key:
                _beacon_log("beacon armed index=%d fleet=%d iface=%s"
                            % (cfg["index"], cfg["fleet_size"], iface))
                armed = arm_key
            outcome = _beacon_tick(cfg, time.time(), fired, iface)
            if outcome is not None and outcome[1]:
                _beacon_log(
                    "iface %s cannot blink (ethtool -p unsupported); "
                    "excluding it" % iface)
                bad.add(iface)
                fired.clear()
                armed = None
            time.sleep(0.25)
        except Exception as exc:
            _beacon_log("beacon tick errored: %r" % (exc,))
            time.sleep(5)


# --------------------------------------------------------------------------
# Guided diagnostics. Plain language. Each flow is a small state machine:
# a step says something, optionally asks a yes/no question, and branches.
# An outcome ends the flow with a code to read out to the control side.
#
# ONLY symptoms a person at a WORKING screen can have belong here
# (backlog #100, Pat 2026-12-05): "Screen is blank" and "Node will
# not turn on" were removed from this menu -- a person with either
# problem cannot see this screen at all. Those flows live off-node
# in freetalon/pairing/remote_help.py, served by the control side
# at /fleet/help for reading on a surviving screen.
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
}
# --------------------------------------------------------------------------
# Ambient screensaver: THE FIELD VIEW (QUEUE T, Pat 2026-12-24 design;
# shipped 2026-12-26 on his order — "stop waiting, ship it and find
# out"). This section replaces the derived-forms view (3.24), which
# replaced the creature view (3.23): both drew a *picture* of each
# node — a form grown from its properties, labelled, with an HP bar.
# Pat's verdict on the line, twice over, was that a picture of the
# fleet is not the fleet. The field view draws no pictures:
#
#   * Identity is morphology. Each node's body plan comes from what
#     the node itself claims in its chirp packets (chirp design
#     §5.2): colonies whose satellite count is claimed-threads/2, a
#     thermal heart iff the node's own packets carry a GPU entry.
#     Layout carries no topology claim: angle is a pure hash of the
#     machine-id, radius is the age of the node's word, self sits
#     at the centre, and a fabric tendril is drawn only where §4.4
#     inferred the link from both endpoints' counters.
#   * Signal is rendered, never simulated (design v2 §4.2 — the
#     B3/S23 Life layer of 3.25 was rejected by Pat 2026-12-26 as the
#     generic attractor, "classic LLM interpretation"). Network
#     traffic is pulses: measured events that spawn from a band,
#     travel the drawn path of their link, and die on arrival.
#     Direction is carried twice — travel direction and colour
#     family (amber out, cyan in; myco v1's encoding, restored).
#     Disk writes are an interior density quota, disk reads an
#     outline shimmer quota: pure functions of the current bands.
#     Nothing on screen evolves by its own rules; a quiet fleet is
#     a quiet field because zero band is zero pulses and zero quota.
#   * Energy reads on the impact scale (design §4.3): events/s =
#     0.2+(log2(mbps)-1)*0.331 clamped [0.2, 3.5], so 5->600 mbps is
#     a leap and 700->1000 a nudge.
#   * Degradation is by word age (§5): past 30 s a node's hue warms
#     toward red, and at the 120 s silent horizon it leaves the
#     field entirely — a named gap in the overlay, never a frozen
#     lie painted fresh. Stale nodes seed nothing from frozen
#     metrics.
#   * The default face is all graphical. [L] overlays the raw
#     numbers, the chirp strings and the key; [T] hides the name
#     tags. Any other key wakes the console.
#
# Data, honestly sourced (chirp design 2026-12-30 §5, slice 4):
# the field renders ONLY what this console has heard in chirp v2
# packets — the slice-3 ChirpCache plus the slice-2 derivations in
# chirp_derive.py. No server doc, no stored identity map, no
# synthetic host: a node appears iff it chirps, its position is a
# pure function of its machine-id and its word's age, and a node
# that stops chirping leaves the field and becomes a named gap in
# the overlay — never a frozen frame. This node's own word enters
# the same way (§4.11): its sampler output fed to the derivations
# as a packet sequence heard at build instant.
#
# The renderer core below (_field_* / _Field) began as the slice-1
# prototype (field renderer, first run on 9c00 2026-12-24); v2
# (3.26) replaces its dynamics per derived-view-design-v2-2026-12-26
# while keeping its morphology, layout, banding and degradation.
# The protocol assertions live in tests/test_node_console_field.py.
# Colours are xterm-256 indices; on terminals without 256 colours
# (tty1 is TERM=linux, 8 colours) _field_base_colour folds them to
# the base palette so the field still reads — hues approximate,
# the red degradation stays red.
#
# The sampler helpers and the check-in stage helper below predate
# the field view and are shared with the rest of the console; they
# are kept verbatim.
import math
import random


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
    """(rx, tx) byte totals across real interfaces, from /proc/net/dev.

    The parse must skip the two header lines (they carry no colon)
    and shrug off any single malformed line. The pre-3.21 code let
    the first header line raise IndexError inside one big try, which
    aborted the whole loop and returned (0, 0) on every call -- so
    every node's net_bps sampled as exactly 0.0 while its interfaces
    were carrying traffic (verified live 2026-12-21)."""
    rx = tx = 0
    try:
        with open("/proc/net/dev") as fh:
            lines = fh.readlines()
    except OSError:
        return rx, tx
    for line in lines:
        if ":" not in line:
            continue  # /proc/net/dev header lines carry no colon
        name, _, rest = line.partition(":")
        name = name.strip()
        if not name or name == "lo":
            continue
        nums = rest.split()
        if len(nums) < 9:
            continue
        try:
            rx += int(nums[0])
            tx += int(nums[8])
        except ValueError:
            continue
    return rx, tx


def _mem_pct():
    text = _memory()
    try:
        return int(text.split("%")[0])
    except (ValueError, IndexError):
        return None


def _temp_c():
    milli = _pick_temp_milli()
    if milli is None:
        return None
    return float("%.0f" % (milli / 1000.0))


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


def _fmt_rate(bytes_per_s):
    if bytes_per_s < 1024:
        return "%.0f B/s" % bytes_per_s
    if bytes_per_s < 1024 ** 2:
        return "%.1f KB/s" % (bytes_per_s / 1024.0)
    return "%.1f MB/s" % (bytes_per_s / float(1024 ** 2))


_CHECKIN_STAGES = ("fresh", "stale", "degraded", "dark")


def _checkin_stage(now, ok_at, ref_at, interval_s):
    """Degradation stage for a recurring check-in: 0 fresh, 1 stale,
    2 degraded, 3 dark. `ok_at` is when a check-in last LANDED;
    `ref_at` anchors the count when none ever has (the last attempt,
    or this saver's start — a node inside its first cadence is fresh,
    not dark). Each full cadence elapsed past the anchor without a
    landed check-in is one miss; the stage is a step function of the
    miss count, so it can only ever worsen one honest step at a time
    and recovers the moment a check-in lands. The same function
    serves any check-in cadence the console knows — fleet reports
    today (the update poll interval); anything with a period and a
    last-landed time can be staged by it."""
    interval = max(30.0, float(interval_s))
    anchor = ok_at if ok_at > 0 else ref_at
    if anchor <= 0:
        return 0
    missed = int(max(0.0, now - anchor) // interval)
    if missed <= 0:
        return 0
    if missed == 1:
        return 1
    if missed <= 3:
        return 2
    return 3


def _short_name(name):
    return name[len("freetalon-"):] if name.startswith("freetalon-") \
        else name


def _ip_key(ip):
    """Sort key for a fleet address: the numeric octets, so .53
    precedes .111 precedes .187. Unparseable sorts last."""
    try:
        return tuple(int(p) for p in ip.split("."))
    except (ValueError, AttributeError):
        return (999, 999, 999, 999)


_FIELD_VENDOR_HUE = {"unknown": 245}


def _field_hash01(text, salt=""):
    h = hashlib.sha256((salt + "|" + text).encode()).digest()
    return int.from_bytes(h[:4], "big") / 2**32


def _field_node_rng(stable_id, seq):
    seed = int.from_bytes(
        hashlib.sha256(("%s|%d" % (stable_id, seq)).encode()).digest()[:8],
        "big")
    return random.Random(seed)


def _field_net_band(mbps):
    """12 one-hot bands, doubling edges from 0.01 mbps (design §9.3.1:
    calibrated to the fleet's measured magnitudes — the v2 edges at
    1 mbps sat 10-60x above the fleet's real background life)."""
    if mbps < 0.01:
        return 0
    return min(11, int(math.floor(math.log2(mbps / 0.01))) + 1)


def _field_net_events_per_s(mbps):
    """Impact scale on the calibrated range: log across
    0.005..1000 mbps mapped to 0.15..3.5 events/s — a step at the
    low end (gossip-scale life becoming job traffic) outweighs a
    step at the top (700->1000 mbps is a nudge)."""
    if mbps < 0.005:
        return 0.0            # band 0: zero band, zero births
    frac = math.log2(mbps / 0.005) / math.log2(1000.0 / 0.005)
    return min(3.5, 0.15 + frac * 3.35)


def _field_disk_band(mb_s):
    if mb_s < 0.005:
        return 0
    return min(7, int(math.floor(math.log2(mb_s / 0.005))) + 1)


def _field_disk_events_per_s(mb_s):
    if mb_s < 0.005:
        return 0.0
    frac = math.log2(mb_s / 0.005) / math.log2(200.0 / 0.005)
    return min(3.0, 0.15 + frac * 2.85)


def _field_chirp_string(n):
    b = n["bands"]
    gpu = "G%d" % b["gpu"] if b["gpu"] is not None else "G-"
    return ("%s i%d o%d dR%d dW%d L%d M%d T%s %s age%s src=%s" % (
        n["name"], b["net_in"], b["net_out"], b["disk_r"], b["disk_w"],
        b["load"], b["mem"],
        b["temp"] if b["temp"] is not None else "-",
        gpu,
        ("%.0fs" % n["age_s"]) if n["age_s"] is not None else "?",
        n["source"]))


def _field_make_bands(net_in_mbps, net_out_mbps, disk_r_mb, disk_w_mb,
               load_ratio, mem_used_pct, temp_c, gpu_pct,
               cpu_busy_pct=None):
    if cpu_busy_pct is not None:
        load_band = min(7, int(cpu_busy_pct / 12.5))
    elif load_ratio is not None:
        load_band = min(7, int(load_ratio * 4))
    else:
        load_band = 0
    return {
        "net_in": _field_net_band(net_in_mbps), "net_out": _field_net_band(net_out_mbps),
        "disk_r": _field_disk_band(disk_r_mb), "disk_w": _field_disk_band(disk_w_mb),
        "load": load_band,
        "mem": min(7, int(mem_used_pct / 14)) if mem_used_pct is not None else 0,
        "temp": (min(7, max(0, int((temp_c - 30) / 8)))
                 if temp_c is not None else None),
        "gpu": (min(7, int(gpu_pct / 14)) if gpu_pct is not None else None),
    }


class _FieldSampler:
    """This node's own counters from /proc, banded host-side (chirp v2 shape)."""

    def __init__(self):
        self.prev = None
        self.prev_t = None
        self.prev_cpu = None
        self.cpu_busy_pct = None
        self.rates = dict(net_in=0.0, net_out=0.0, fabric_in=0.0,
                          fabric_out=0.0, disk_r=0.0, disk_w=0.0)

    def _cpu_busy(self):
        try:
            with open("/proc/stat") as fh:
                f = fh.readline().split()[1:]
            vals = [int(x) for x in f[:8]]
            idle = vals[3] + vals[4]
            total = sum(vals)
        except Exception:
            return None
        prev, self.prev_cpu = self.prev_cpu, (idle, total)
        if prev is None or total <= prev[1]:
            return self.cpu_busy_pct
        self.cpu_busy_pct = 100.0 * (1 - (idle - prev[0])
                                     / (total - prev[1]))
        return self.cpu_busy_pct

    @staticmethod
    def _net():
        out = {}
        with open("/proc/net/dev") as fh:
            for line in fh.readlines()[2:]:
                name, rest = line.split(":", 1)
                f = rest.split()
                out[name.strip()] = (int(f[0]), int(f[8]))  # rx, tx bytes
        return out

    @staticmethod
    def _disk():
        r = w = 0
        with open("/proc/diskstats") as fh:
            for line in fh:
                f = line.split()
                if len(f) < 14:
                    continue
                name = f[2]
                if name.startswith(("loop", "ram")) or \
                        any(c.isdigit() for c in name[-1:]) and \
                        ("nvme" in name and "p" in name[4:] or
                         name.startswith("sd") and len(name) > 3):
                    continue
                r += int(f[5]) * 512
                w += int(f[9]) * 512
        return r, w

    @staticmethod
    def _temp_c():
        """Package temperature by sensor type, never a blind max:
        a stray zone must not paint the node red-hot."""
        base = "/sys/class/thermal"
        fallback = None
        try:
            zones = sorted(os.listdir(base))
        except OSError:
            return None
        for d in zones:
            if not d.startswith("thermal_zone"):
                continue
            try:
                with open(os.path.join(base, d, "type")) as fh:
                    kind = fh.read().strip()
                with open(os.path.join(base, d, "temp")) as fh:
                    v = int(fh.read()) / 1000.0
            except (OSError, ValueError):
                continue
            if not (5 < v < 120):
                continue
            if kind == "x86_pkg_temp":
                return v
            if kind == "acpitz":
                fallback = v
        return fallback

    def sample(self):
        now = time.time()
        net, disk = self._net(), self._disk()
        if self.prev is not None and now > self.prev_t:
            dt = now - self.prev_t
            pnet, pdisk = self.prev
            def delta(iface):
                if iface not in net or iface not in pnet:
                    return 0.0, 0.0
                return ((net[iface][0] - pnet[iface][0]) * 8 / dt / 1e6,
                        (net[iface][1] - pnet[iface][1]) * 8 / dt / 1e6)
            fleet = [i for i in net if i not in ("lo",)
                     and not i.startswith(("enp1s0", "wlp"))]
            fabric = [i for i in net if i.startswith("enp1s0")]
            fi = sum(delta(i)[0] for i in fleet)
            fo = sum(delta(i)[1] for i in fleet)
            fai = sum(delta(i)[0] for i in fabric)
            fao = sum(delta(i)[1] for i in fabric)
            self.rates = dict(
                net_in=fi + fai, net_out=fo + fao,
                fabric_in=fai, fabric_out=fao,
                disk_r=max(0.0, (disk[0] - pdisk[0]) / dt / 1e6),
                disk_w=max(0.0, (disk[1] - pdisk[1]) / dt / 1e6))
        self.prev, self.prev_t = (net, disk), now
        with open("/proc/loadavg") as fh:
            load1 = float(fh.read().split()[0])
        mem_used = None
        try:
            info = {}
            with open("/proc/meminfo") as fh:
                for line in fh:
                    k, v = line.split(":", 1)
                    info[k] = int(v.split()[0])
            mem_used = 100.0 * (1 - info["MemAvailable"] / info["MemTotal"])
        except Exception:
            pass
        return dict(rates=dict(self.rates), load1=load1,
                    mem_used_pct=mem_used, temp_c=self._temp_c(),
                    cpu_busy_pct=self._cpu_busy())


# --------------------------------------------------------------------------
# Chirp v2 sender sampler (design 2026-12-30 §3.2/§3.3): source-stamped
# cumulative facts about THIS node only, for gossip.build_chirp_packet.
# Assembled from _metrics_sample's fields, the fleet runner's
# _read_counters per-interface/disk/cpu reads (moved sender-side), and
# _FieldSampler's temperature discipline. No rates are computed here —
# a rate is a comparison between two packets, and only a listener
# holds two packets (§3.4). Every field degrades independently.
# --------------------------------------------------------------------------

_CHIRP_MAX_IFACES = 4
_CHIRP_MAX_GPUS = 2
_CHIRP_WHOLE_DISK = re.compile(r"^(sd[a-z]+|hd[a-z]+|vd[a-z]+|nvme\d+n\d+"
                               r"|mmcblk\d+)$")
_CHIRP_NET_ROOT = "/sys/class/net"


def _chirp_net_counters(path="/proc/net/dev"):
    """{iface: (rx_bytes, tx_bytes)} cumulative counters, loopback
    excluded — the runner's parse (fleet-job-runner.py _read_counters),
    kept per-interface instead of summed away."""
    out = {}
    try:
        with open(path) as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for line in lines:
        if ":" not in line:
            continue  # /proc/net/dev header lines carry no colon
        name, _, rest = line.partition(":")
        name = name.strip()
        if not name or name == "lo":
            continue
        nums = rest.split()
        if len(nums) < 9:
            continue
        try:
            out[name] = (int(nums[0]), int(nums[8]))
        except ValueError:
            continue
    return out


def _chirp_disk_counters(path="/proc/diskstats"):
    """Cumulative (read_bytes, write_bytes) over whole disks only —
    the runner's _WHOLE_DISK rule; partition rows would double-count."""
    read_b = write_b = 0
    try:
        with open(path) as fh:
            lines = fh.readlines()
    except OSError:
        return (0, 0)
    for line in lines:
        parts = line.split()
        if len(parts) < 14 or not _CHIRP_WHOLE_DISK.match(parts[2]):
            continue
        try:
            read_b += int(parts[5]) * 512   # sectors read
            write_b += int(parts[9]) * 512  # sectors written
        except ValueError:
            continue
    return (read_b, write_b)


def _chirp_cpu_jiffies(path="/proc/stat"):
    """(busy, total) cumulative jiffies — the runner's rule: busy is
    total minus idle and iowait. Busy % is listener-derived (§4.3)."""
    try:
        with open(path) as fh:
            for line in fh:
                if line.startswith("cpu "):
                    vals = [int(x) for x in line.split()[1:]]
                    total = sum(vals)
                    busy = total - vals[3] - (vals[4] if len(vals) > 4 else 0)
                    return (busy, total)
    except (OSError, ValueError):
        pass
    return None


def _chirp_mem(path="/proc/meminfo"):
    """(total MiB, MemAvailable %) from /proc/meminfo, or (None, None)."""
    total_kb = avail_kb = None
    try:
        with open(path) as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "MemTotal:":
                    total_kb = int(parts[1])
                elif len(parts) >= 2 and parts[0] == "MemAvailable:":
                    avail_kb = int(parts[1])
    except (OSError, ValueError):
        return (None, None)
    if not total_kb:
        return (None, None)
    avail_pct = round(100.0 * avail_kb / total_kb, 1) \
        if avail_kb is not None else None
    return (total_kb // 1024, avail_pct)


def _chirp_root_fs(path="/"):
    """[used_bytes, total_bytes] for the root filesystem, statvfs —
    the same source _disk_pct reads."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    if total <= 0:
        return None
    return [used, total]


def _chirp_iface_ipv4(name):
    """This node's IPv4 address on one interface, or None."""
    import fcntl
    import struct
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(sock.fileno(), 0x8915,  # SIOCGIFADDR
                             struct.pack("256s", name[:15].encode()))
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        sock.close()


def _chirp_iface_flags(name, root=_CHIRP_NET_ROOT):
    """IFF flags for an interface from sysfs, or 0 when unreadable."""
    try:
        with open(os.path.join(root, name, "flags")) as fh:
            return int(fh.read().strip(), 16)
    except (OSError, ValueError):
        return 0


def _chirp_iface_speed(name, root=_CHIRP_NET_ROOT):
    """Link speed in Mb/s from sysfs; -1/unreadable becomes 0 —
    unknown, never invented (§3.3)."""
    try:
        with open(os.path.join(root, name, "speed")) as fh:
            speed = int(fh.read().strip())
    except (OSError, ValueError):
        return 0
    return speed if speed > 0 else 0


def _chirp_iface_physical(name, root=_CHIRP_NET_ROOT):
    """Physical interfaces only (§3.3): a device symlink, or a VLAN /
    bonded lower-device link (the fleet and fabric VLAN interfaces
    are explicitly kept by role). A bridge also carries lower_ links
    (its enslaved veth ports) but is virtual, and sysfs says so: it
    has a bridge/ directory, which a VLAN never does. Veth and
    docker interfaces have neither mark and are excluded."""
    base = os.path.join(root, name)
    if os.path.exists(os.path.join(base, "device")):
        return True
    if os.path.exists(os.path.join(base, "bridge")):
        return False
    try:
        return any(entry.startswith("lower_") for entry in os.listdir(base))
    except OSError:
        return False


def _chirp_fleet_ipv4():
    """The address this node sources traffic to the fleet control
    side from — by construction, its address on the fleet segment
    (the gossip _broadcast_target derivation). None when unknown."""
    host = UPDATE_BASE.split("://", 1)[-1].split(":")[0].split("/")[0] \
        or "10.50.0.1"
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((host, 47847))
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def _chirp_iface_entries(counters, root=_CHIRP_NET_ROOT, addr_fn=None,
                         fleet_ip=None):
    """Per-interface chirp entries [role, rx, tx, speed_mbps] (§3.3).

    Interfaces are classified BY ROLE, not by name: role 0 is the
    fleet segment (the /24 of the address the broadcast itself
    leaves on), role 1 is fabric (any other point-to-point or
    >=10 Gb/s subnet), role 2 is management/other. Only physical,
    carrier-up interfaces ride, at most _CHIRP_MAX_IFACES, priority
    fleet, fabric, mgmt, then by counter volume."""
    if addr_fn is None:
        addr_fn = _chirp_iface_ipv4
    if fleet_ip is None:
        fleet_ip = _chirp_fleet_ipv4()
    fleet_net = None
    if fleet_ip:
        fleet_net = fleet_ip.rsplit(".", 1)[0]
    entries = []
    for name, (rx, tx) in counters.items():
        if not _chirp_iface_physical(name, root):
            continue
        try:
            with open(os.path.join(root, name, "carrier")) as fh:
                if fh.read().strip() != "1":
                    continue  # no carrier: not an interface in use
        except OSError:
            continue
        addr = addr_fn(name)
        speed = _chirp_iface_speed(name, root)
        flags = _chirp_iface_flags(name, root)
        if addr and fleet_net and addr.rsplit(".", 1)[0] == fleet_net:
            role = 0
        elif flags & 0x10 or speed >= 10000:  # IFF_POINTOPOINT / fabric
            role = 1
        else:
            role = 2
        entries.append((role, rx + tx, [role, rx, tx, speed]))
    entries.sort(key=lambda item: (item[0], -item[1]))
    return [entry for _role, _vol, entry in entries[:_CHIRP_MAX_IFACES]]


def _chirp_gpu_entries(runner=None, drm_root="/sys/class/drm"):
    """GPU entries [util_pct, mem_used_mib, mem_total_mib, temp_c,
    power_w, cap_w], at most _CHIRP_MAX_GPUS (§3.3). Sources are
    capability-probed: NVIDIA via nvidia-smi (the cap is READ from
    the card, not assumed), AMD-style via sysfs gpu_busy_percent.
    Any unreadable subfield rides as None in place; a wholly
    unreadable GPU is omitted — absent means no GPU readable,
    never zero-filled."""
    import subprocess
    run = runner or subprocess.run
    entries = []
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            proc = run([smi, "--query-gpu=utilization.gpu,memory.used,"
                             "memory.total,temperature.gpu,power.draw,"
                             "power.limit",
                        "--format=csv,noheader,nounits"],
                       capture_output=True, text=True, timeout=5)
            for line in (proc.stdout or "").splitlines():
                fields = [f.strip() for f in line.split(",")]
                if len(fields) != 6:
                    continue
                entry = []
                for raw in fields:
                    try:
                        entry.append(int(round(float(raw))))
                    except ValueError:
                        entry.append(None)  # "N/A": null in place
                entries.append(entry)
        except Exception:
            pass
    if not entries:
        for card in sorted(glob.glob(os.path.join(drm_root, "card*"))):
            try:
                with open(os.path.join(card, "device",
                                       "gpu_busy_percent")) as fh:
                    util = int(fh.read().strip())
            except (OSError, ValueError):
                continue  # not an AMD-style readable GPU
            entry = [util, None, None, None, None, None]
            for sysfs_name, idx, scale in (
                    ("mem_info_vram_used", 1, 1.0 / (1024 * 1024)),
                    ("mem_info_vram_total", 2, 1.0 / (1024 * 1024))):
                try:
                    with open(os.path.join(card, "device",
                                           sysfs_name)) as fh:
                        entry[idx] = int(int(fh.read().strip()) * scale)
                except (OSError, ValueError):
                    pass
            entries.append(entry)
    return entries[:_CHIRP_MAX_GPUS]


def _chirp_sample():
    """One chirp sample of this node: the §3.2 field dict for
    gossip.build_chirp_packet. Counters are cumulative; the wall +
    monotonic millisecond pair is stamped by the caller at packet
    build (the pair is the whole clock story, §4.2)."""
    sample = {}
    up = _uptime_s()
    if up is not None:
        sample["up"] = int(up)
    cpus = os.cpu_count()
    if cpus:
        sample["nc"] = int(cpus)
    ram_mib, avail_pct = _chirp_mem()
    if ram_mib is not None:
        sample["ram"] = ram_mib
    if avail_pct is not None:
        sample["mp"] = avail_pct
    load1 = _load1()
    if load1 is not None:
        sample["ld"] = round(float(load1), 2)
    jiffies = _chirp_cpu_jiffies()
    if jiffies is not None:
        sample["cj"] = [jiffies[0], jiffies[1]]
    temp = _FieldSampler._temp_c()
    if temp is not None:
        sample["tmp"] = float(temp)
    root_fs = _chirp_root_fs()
    if root_fs is not None:
        sample["dsk"] = root_fs
    sample["dio"] = list(_chirp_disk_counters())
    ifaces = _chirp_iface_entries(_chirp_net_counters())
    if ifaces:
        sample["if"] = ifaces
    gpus = _chirp_gpu_entries()
    if gpus:
        sample["gpu"] = gpus
    return sample


# --------------------------------------------------------------------------
# Chirp field re-feed (design 2026-12-30 §5, slice 4): the field's
# ONLY input is the v2 ChirpCache (slice 3) plus the slice-2
# derivations. Membership is exactly the machine-ids heard directly
# (§5.1) plus digest silhouettes (§5.3); position is a pure function
# of identity and word age (§5.2); a node past the silent horizon
# leaves the field and is reported by _field_gap_list, never drawn
# frozen (§5.3/§5.5).
# --------------------------------------------------------------------------

_FIELD_SILENT_HORIZON_S = 120.0     # §5.2/§5.3: radius reaches the rim


def _field_angle01(identity):
    """H(identity): first 32 bits of SHA-256(identity) / 2^32 (§5.2).

    A pure function of identity — identical on every console that
    has heard the same packets, stable when peers join or leave."""
    digest = hashlib.sha256(str(identity).encode()).digest()
    return int.from_bytes(digest[:4], "big") / 2**32


def _field_radius_frac(age_s):
    """Freshness is centrality (§5.2): 0.25 at age 0, 1.0 at the
    silent horizon, linear in between."""
    if age_s is None:
        return 1.0
    return 0.25 + 0.75 * min(1.0, max(0.0, age_s) / _FIELD_SILENT_HORIZON_S)


def _heard_packet(heard):
    """The packet dict of a HeardPacket (or a plain mapping shaped
    like one, which is how replay tooling hands packets over)."""
    packet = getattr(heard, "packet", None)
    if isinstance(packet, dict):
        return packet
    if isinstance(heard, dict) and isinstance(heard.get("packet"), dict):
        return heard["packet"]
    return {}


def _field_node_record(dmod, mid, entries, derived, is_self=False):
    """One field node record from a peer's heard packets + its §4
    derivations. Every displayed value traces to the newest packet's
    own claims or to a derivation over the packet stream — nothing
    is looked up, stored, or invented."""
    latest = _heard_packet(entries[-1]) if entries else {}
    name = mid[:8]
    ifaces = derived.get("ifaces") or []

    def _mbps(rx_bps, tx_bps):
        return ((rx_bps or 0) * 8 / 1e6, (tx_bps or 0) * 8 / 1e6)

    net_in = net_out = fleet_in = fleet_out = fabric_in = fabric_out = 0.0
    for entry in ifaces:
        rx, tx = _mbps(entry.get("rx_bps"), entry.get("tx_bps"))
        net_in += rx
        net_out += tx
        if entry.get("role") == 0:
            fleet_in, fleet_out = rx, tx
        elif entry.get("role") == 1:
            fabric_in, fabric_out = rx, tx
    dio = derived.get("dio_bps") or {}
    disk_r = (dio.get("read_bps") or 0) / 1e6
    disk_w = (dio.get("write_bps") or 0) / 1e6
    temp = (derived.get("temp") or {}).get("value_c")
    gpu_claims = latest.get("gpu") if isinstance(latest.get("gpu"), list) \
        else []
    gpu_plaus = derived.get("gpu") or []
    gpu_pct = None
    gpu_gib = 0.0
    for idx, entry in enumerate(gpu_claims):
        if not isinstance(entry, (list, tuple)) or len(entry) != 6:
            continue
        if isinstance(entry[2], (int, float)):
            gpu_gib += entry[2] / 1024.0
        if idx == 0 and isinstance(entry[0], (int, float)) \
                and (idx >= len(gpu_plaus) or gpu_plaus[idx]["plausible"]):
            gpu_pct = entry[0]
    cores = latest.get("nc") if isinstance(latest.get("nc"), int) else 0
    ram_gib = (latest.get("ram") or 0) / 1024.0
    load1 = latest.get("ld") if isinstance(latest.get("ld"), (int, float)) \
        else None
    mem_used = (100.0 - latest["mp"]) \
        if isinstance(latest.get("mp"), (int, float)) else None
    bands = _field_make_bands(
        net_in, net_out, disk_r, disk_w,
        (load1 / cores) if (load1 is not None and cores) else None,
        mem_used, temp, gpu_pct,
        cpu_busy_pct=derived.get("cpu_busy_pct"))
    boots = derived.get("boot_events") or []
    age_s = derived.get("age_s")
    return dict(
        name=name, mid=mid,
        ident=dict(cls="compute", vendor="unknown", gpu_gib=gpu_gib),
        cores=cores, ram_gib=ram_gib, bands=bands, age_s=age_s,
        source="chirp-self" if is_self else "chirp",
        stage=derived.get("stage"), derived=derived, claims=latest,
        angle01=_field_angle01(mid),
        radius_frac=0.0 if is_self else _field_radius_frac(age_s),
        self=is_self, silhouette=False,
        boot_flash=bool(boots and boots[-1] == len(entries) - 1
                        and derived.get("stage") == "fresh"),
        raw=dict(net_in=net_in, net_out=net_out,
                 fleet_in=fleet_in, fleet_out=fleet_out,
                 fabric_in=fabric_in, fabric_out=fabric_out,
                 disk_r=disk_r, disk_w=disk_w,
                 load1=load1, temp_c=temp))


def _field_silhouettes(cache, nodes, now_mono_ms, self_id=None):
    """Second-hand word (§5.3): a peer known only through another
    peer's packet digest renders as an outline — existence and a
    via-age only, no metrics, no bands, no temp. The digest rides
    inside the v2 packets themselves, so the cache is still the
    only input."""
    via = {}
    if cache is None:
        return
    for mid in cache.peers():
        entries = cache.packets(mid)
        if not entries:
            continue
        latest = _heard_packet(entries[-1])
        digest = latest.get("dg")
        if not isinstance(digest, dict):
            continue
        heard_ago = max(0.0, (now_mono_ms - entries[-1].recv_mono_ms)
                        / 1000.0)
        for prefix, age in digest.items():
            if not isinstance(prefix, str) or \
                    not isinstance(age, (int, float)):
                continue
            via_age = float(age) + heard_ago
            if prefix not in via or via_age < via[prefix]:
                via[prefix] = via_age
    known = {node["mid"] for node in nodes.values()}
    for prefix in sorted(via):
        via_age = via[prefix]
        if via_age > _FIELD_SILENT_HORIZON_S:
            continue            # nobody has fresh word: not even a shape
        if any(mid.startswith(prefix) for mid in known):
            continue            # heard directly: the real node stands
        if self_id and self_id.startswith(prefix):
            continue            # our own echo in a peer's digest
        nodes[prefix] = dict(
            name=prefix, mid=prefix,
            ident=dict(cls="compute", vendor="unknown", gpu_gib=0),
            cores=0, ram_gib=0,
            bands=_field_make_bands(0, 0, 0, 0, None, None, None, None),
            age_s=via_age, source="chirp-digest", stage="partitioned",
            derived=None, claims={}, angle01=_field_angle01(prefix),
            radius_frac=_field_radius_frac(via_age),
            self=False, silhouette=True, boot_flash=False,
            raw=dict(net_in=0.0, net_out=0.0, fleet_in=0.0, fleet_out=0.0,
                     fabric_in=0.0, fabric_out=0.0, disk_r=0.0, disk_w=0.0,
                     load1=None, temp_c=None))


def _field_build_nodes(cache, now_mono_ms=None, self_id=None,
                       self_entries=None):
    """Node records + inferred fabric links, from the chirp cache
    and the slice-2 derivations ONLY (§5). Returns (nodes, links):
    nodes keyed by 8-hex machine-id prefix, links as (a, b, kind)
    name tuples for the fabric tendrils §4.4 actually inferred."""
    dmod = _load_chirp_derive_module()
    nodes, links = {}, []
    if dmod is None:
        return nodes, links
    if now_mono_ms is None:
        now_mono_ms = int(time.monotonic() * 1000)
    entries_by_mid = {}
    if cache is not None:
        for mid in cache.peers():
            entries = cache.packets(mid)
            if not entries:
                continue
            derived = dmod.derive_peer(entries, now_mono_ms)
            age = derived.get("age_s")
            if age is None or age > _FIELD_SILENT_HORIZON_S:
                continue        # silent: a gap (§5.3), never a frozen node
            entries_by_mid[mid] = entries
            record = _field_node_record(dmod, mid, entries, derived)
            nodes[record["name"]] = record
    if self_entries:
        self_mid = self_id or _heard_packet(self_entries[-1]).get("id") \
            or ""
        if self_mid:
            derived = dmod.derive_peer(list(self_entries), now_mono_ms)
            record = _field_node_record(dmod, self_mid,
                                        list(self_entries), derived,
                                        is_self=True)
            entries_by_mid[self_mid] = list(self_entries)
            nodes[record["name"]] = record
    # fabric links: drawn iff §4.4 infers them from both endpoints'
    # own counters — agreement is a measurement, not a diagram.
    mids = sorted(entries_by_mid)
    for i, mid_a in enumerate(mids):
        for mid_b in mids[i + 1:]:
            metrics = dmod.link_metrics(entries_by_mid[mid_a],
                                        entries_by_mid[mid_b])
            if not metrics.get("inferred"):
                continue
            name_a, name_b = mid_a[:8], mid_b[:8]
            links.append((name_a, name_b, "fabric"))
            for name in (name_a, name_b):
                if name in nodes:
                    nodes[name]["link_agree"] = metrics.get("agree")
                    nodes[name]["link_speed_mbps"] = \
                        metrics.get("link_speed_mbps")
    _field_silhouettes(cache, nodes, now_mono_ms, self_id=self_id)
    return nodes, links


def _field_gap_list(cache, now_mono_ms=None):
    """The honest residue of silence (§5.3): directly-heard peers
    past the silent horizon, as {prefix, age_s, stage} sorted by
    prefix. A gap is named by id prefix and age — nothing else is
    claimed about a node nobody has heard from."""
    dmod = _load_chirp_derive_module()
    gaps = []
    if dmod is None or cache is None:
        return gaps
    if now_mono_ms is None:
        now_mono_ms = int(time.monotonic() * 1000)
    for mid in cache.peers():
        entries = cache.packets(mid)
        if not entries:
            continue
        derived = dmod.derive_peer(entries, now_mono_ms)
        age = derived.get("age_s")
        if age is not None and age > _FIELD_SILENT_HORIZON_S:
            gaps.append(dict(prefix=mid[:8], age_s=age,
                             stage=derived.get("stage") or "silent"))
    gaps.sort(key=lambda gap: gap["prefix"])
    return gaps


def _field_morphology(node):
    """Identity cells relative to node centre: {(dx,dy): kind}.

    kind: core / satellite / thermal. Morphology is sender-claimed
    (§5.2): body radius from the RAM the node itself reported,
    satellites = claimed logical CPUs / 2, a GPU thermal heart iff
    the node's own packets carry a gpu entry. Nothing here is
    looked up or stored — a node that claims nothing renders as a
    plain body.
    """
    name, ident = node["name"], node["ident"]
    cells = {}
    ram = node.get("ram_gib") or 16
    r = 3 if ram <= 17 else 4 if ram <= 40 else 5
    # solid body (§9.3.3): the v2 checkerboard interior read as
    # speckle at console scale; identity is a filled form, and the
    # disk-write quota lights a ranked prefix of the interior
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            d2 = dx * dx + dy * dy
            if d2 > r * r + 1:
                continue
            cells[(dx, dy)] = "core"
    cells[(0, 0)] = "core"
    # satellite clusters: count scales with claimed threads
    sats = max(2, min(10, (node.get("cores") or 8) // 2))
    for i in range(sats):
        ang = 2 * math.pi * (i / sats + 0.13 * _field_hash01(name, "sat%d" % i))
        dist = r + 2 + int(2 * _field_hash01(name, "satd%d" % i))
        cx, cy = int(round(dist * math.cos(ang))), \
            int(round(dist * math.sin(ang) * 0.85))
        cells.setdefault((cx, cy), "satellite")
        cells.setdefault((cx + 1, cy), "satellite")
    if ident.get("gpu_gib"):
        tr = 1 if ident["gpu_gib"] <= 8 else 2
        ox, oy = r + 2, -(r - 1)
        for dy in range(-tr, tr + 1):
            for dx in range(-tr, tr + 1):
                if dx * dx + dy * dy <= tr * tr + 1:
                    cells[(ox + dx, oy + dy)] = "thermal"
    return cells


# ------------------------------------------------------------ v2 dynamics
# Design v2 §4.2: no neighbour rule, no gliders, no signal-cell
# population with a life of its own. A pulse is a measured event with
# a birth (a band above zero), a journey (the drawn path of its link)
# and a death (arrival, absorbed). Direction is carried twice — by
# travel direction and by colour family: amber = emitted by the node,
# cyan = absorbed by it (myco v1's families, restored after the S23
# regression). State layers (interior density, outline shimmer) are
# quotas rendered from the current snapshot, never simulated.

_FIELD_PULSE_OUT = 214        # amber family: out of the node
_FIELD_PULSE_OUT_HEAD = 226
_FIELD_PULSE_IN = 45          # cyan family: into the node
_FIELD_PULSE_IN_HEAD = 51
_FIELD_PULSE_CHIRP = 153      # pale family: a telemetry report arriving
_FIELD_PULSE_CHIRP_HEAD = 195
_FIELD_SPOKE_SPEED = 16.0     # cells/s on fleet spokes
_FIELD_DAC_SPEED = 40.0       # cells/s on fabric tendrils (faster medium)


def _field_path(x0, y0, x1, y1):
    """Every cell on the straight line (x0,y0)->(x1,y1), inclusive."""
    steps = max(abs(x1 - x0), abs(y1 - y0), 1)
    return [(int(round(x0 + (x1 - x0) * i / steps)),
             int(round(y0 + (y1 - y0) * i / steps)))
            for i in range(steps + 1)]


class _Field:
    def __init__(self, width, height):
        self.w, self.h = width, height
        self.signal = {}          # pulse cells (x,y) -> owner (footer)
        self.identity = {}        # (x,y) -> (node name, kind)
        self.centres = {}
        self.outlines = {}        # node -> boundary cells
        self.interiors = {}       # node -> core-kind cells
        self.fill_pool = {}       # node -> interior cells, hash-ranked
        self.rim_rank = {}        # node -> outline cells, hash-ranked
        self.paths = {}           # channel key -> [cells], oriented
        self.pulses = []          # in-flight measured events
        self.flares = {}          # (x,y) -> (colour, frames left)
        self.acc = {}             # (node, channel) -> event accumulator
        self._chirp_queue = []    # (delay_frames, path, dest)
        self.chirps_fired = 0
        self.seq = 0
        self.frame = 0
        self.births = {}          # node -> pulses spawned (evidence)
        self.links = []
        self.nodes = {}
        self.membrane = (0, 0, 0, 0)

    # layout (§5.2): position from identity, distance from age. Self
    # sits at the centre; every other node's angle is the pure
    # SHA-256 hash of its machine-id and its radius grows with the
    # age of its word, so two consoles that heard the same packets
    # draw the same field and nobody moves when a peer joins.
    def layout(self, nodes, links):
        self.nodes, self.links = nodes, links
        self.identity, self.centres = {}, {}
        self.outlines, self.interiors = {}, {}
        self.tag_dy = {}
        self.fill_pool, self.rim_rank, self.paths = {}, {}, {}
        self.pulses, self.flares = [], {}
        W, H = self.w, self.h
        cx, cy = W * 0.50, H * 0.50
        rx, ry = W * 0.42, H * 0.40
        self.centre_name = None
        pos = {}
        for name, node in nodes.items():
            if node.get("self"):
                pos[name] = (cx, cy)
                self.centre_name = name
                continue
            ang = 2 * math.pi * node.get(
                "angle01", _field_angle01(node.get("mid") or name))
            frac = node.get("radius_frac")
            if frac is None:
                frac = _field_radius_frac(node.get("age_s"))
            pos[name] = (cx + rx * frac * math.cos(ang),
                         cy + ry * frac * math.sin(ang))
        for name, node in nodes.items():
            px, py = pos[name]
            self.centres[name] = (int(px), int(py))
            cells = _field_morphology(node)
            placed = {}
            for (dx, dy), kind in cells.items():
                x, y = int(px) + dx, int(py) + dy
                if 0 <= x < W and 0 <= y < H:
                    placed[(x, y)] = kind
                    self.identity[(x, y)] = (name, kind)
            self.interiors[name] = [p for p, k in placed.items()
                                    if k == "core"]
            self.tag_dy[name] = max(
                [yy - int(py) for (_xx, yy) in placed] or [0]) + 2
            # the form's own boundary cells (placed cells touching
            # the outside), deduplicated — the shimmer quota and the
            # arrival flares both address this rim
            outline = [q for q in placed
                       if any((q[0] + ddx, q[1] + ddy) not in placed
                              for ddx, ddy in ((1, 0), (-1, 0),
                                               (0, 1), (0, -1)))]
            self.outlines[name] = set(outline)
            # interior fill pool: cells enclosed by the form, ranked by
            # identity hash — the disk-write quota (§4.2.3) lights a
            # prefix of this ranking, so the lit count is exact.
            r_max = max([math.hypot(x - int(px), y - int(py))
                         for (x, y) in placed] or [0])
            pool = []
            rr = int(r_max)
            for yy in range(int(py) - rr, int(py) + rr + 1):
                for xx in range(int(px) - rr, int(px) + rr + 1):
                    if (xx, yy) in placed:
                        continue
                    if math.hypot(xx - px, yy - py) <= r_max - 1.5 \
                            and 0 <= xx < W and 0 <= yy < H:
                        pool.append((xx, yy))
            pool.sort(key=lambda c: _field_hash01(
                name, "fill%d,%d" % (c[0], c[1])))
            self.fill_pool[name] = pool
            self.rim_rank[name] = sorted(
                outline, key=lambda c: _field_hash01(
                    name, "rim%d,%d" % (c[0], c[1])))
        self.membrane = (cx, cy, rx + W * 0.055, ry + H * 0.075)
        # oriented paths — pulses ride exactly the lines render
        # draws. A spoke is the fleet segment itself: node <-> field
        # centre (the segment every node is on by construction,
        # §5.2). A tendril exists only for a §4.4-inferred link.
        centre = self.centres.get(self.centre_name, (int(cx), int(cy)))
        for name in nodes:
            if name == self.centre_name:
                continue
            x0, y0 = self.centres[name]
            fwd = _field_path(x0, y0, centre[0], centre[1])
            self.paths[("spoke", name, "out")] = fwd
            self.paths[("spoke", name, "in")] = list(reversed(fwd))
        for a, b, _kind in links:
            if a in self.centres and b in self.centres:
                x0, y0 = self.centres[a]
                x1, y1 = self.centres[b]
                fwd = _field_path(x0, y0, x1, y1)
                self.paths[("dac", a, b)] = fwd
                self.paths[("dac", b, a)] = list(reversed(fwd))
        # a boot event flashes the node's ring once (§5.2)
        for name, node in nodes.items():
            if node.get("boot_flash"):
                for cell in self.outlines.get(name, ()):
                    self.flares[cell] = (226, 2)

    # ------------------------------------------------------------ dynamics
    def _arrive(self, p):
        """A pulse dies at its destination; the rim (or the landing
        tooth) holds its colour for 2 frames — a receipt, not a blink."""
        col = _FIELD_PULSE_OUT if p["family"] == "out" else _FIELD_PULSE_IN
        end = p["path"][-1]
        cells = [end]
        rim = self.outlines.get(p["dest"])
        if rim:
            near = sorted(rim, key=lambda c: abs(c[0] - end[0])
                          + abs(c[1] - end[1]))[:6]
            if near:
                cells = near
        for c in cells:
            if c not in self.identity:
                self.flares[c] = (col, 2)

    def _spawn(self, name, channel, mbps, path, family, dest, dt,
               speed=_FIELD_SPOKE_SPEED):
        if not path or len(path) < 4:
            return
        key = (name, channel)
        self.acc[key] = self.acc.get(key, 0.0) + \
            _field_net_events_per_s(mbps) * dt
        band = _field_net_band(mbps)
        while self.acc[key] >= 1.0:
            self.acc[key] -= 1.0
            self.pulses.append(dict(
                path=path, pos=0.0, speed=speed, size=1 + band // 5,
                family=family, owner=name, dest=dest))
            self.births[name] = self.births.get(name, 0) + 1

    def queue_chirp(self, path, dest, delay=0):
        """A measured arrival event (design §9.3.2): a chirp packet
        heard from a peer, its age dropping at refresh. Queued by
        the view at refresh; fired by advance."""
        if path and len(path) >= 4:
            self._chirp_queue.append((delay, path, dest))

    def advance(self, dt):
        """One frame of v2 dynamics. State layers are rendered from
        the snapshot in render_grid; the only things that move here
        are pulses — measured events in transit, each with a bounded
        lifetime (its path traversal)."""
        self.seq += 1
        self.frame += 1
        if self._chirp_queue:
            waiting = []
            for delay, path, dest in self._chirp_queue:
                if delay > 0:
                    waiting.append((delay - 1, path, dest))
                else:
                    self.pulses.append(dict(
                        path=path, pos=0.0, speed=_FIELD_SPOKE_SPEED,
                        size=1, family="chirp", owner="chirp",
                        dest=dest))
                    self.chirps_fired += 1
            self._chirp_queue = waiting
        self.flares = {c: (col, ttl - 1) for c, (col, ttl)
                       in self.flares.items() if ttl > 1}
        live = []
        for p in self.pulses:
            p["pos"] += p["speed"] * dt
            if p["pos"] >= len(p["path"]) - 1:
                self._arrive(p)
            else:
                live.append(p)
        self.pulses = live
        centre = self.centre_name or "centre"
        for name, node in self.nodes.items():
            if node.get("silhouette"):
                continue      # existence only: a silhouette has no signal
            if node["age_s"] is not None and node["age_s"] > 60:
                continue      # stale word: frozen metrics spawn nothing
            raw = node["raw"]
            # fleet-segment traffic: pulses between the node and the
            # field-centre membrane at the node's role-0 rate (§5.2)
            self._spawn(name, "net_out", raw.get("fleet_out", 0.0),
                        self.paths.get(("spoke", name, "out")),
                        "out", centre, dt)
            self._spawn(name, "net_in", raw.get("fleet_in", 0.0),
                        self.paths.get(("spoke", name, "in")),
                        "in", name, dt)
            # fabric traffic rides only §4.4-inferred tendrils
            for a, b, _kind in self.links:
                if a == name and raw.get("fabric_out"):
                    self._spawn(name, "fabric_out", raw["fabric_out"],
                                self.paths.get(("dac", a, b)),
                                "out", b, dt, speed=_FIELD_DAC_SPEED)
                if b == name and raw.get("fabric_in"):
                    self._spawn(name, "fabric_in", raw["fabric_in"],
                                self.paths.get(("dac", a, b)),
                                "in", name, dt, speed=_FIELD_DAC_SPEED)
        self.signal = {}
        for p in self.pulses:
            for cell, _head in self._pulse_cells(p):
                self.signal[cell] = p["owner"]

    def _pulse_cells(self, p):
        """[(cell, is_head)] — the bolus trails behind its head."""
        head = int(p["pos"])
        out = []
        for k in range(p["size"]):
            i = head - k
            if 0 <= i < len(p["path"]):
                out.append((p["path"][i], k == 0))
        return out

    def pulse_cell_colours(self):
        fam = {"out": (_FIELD_PULSE_OUT, _FIELD_PULSE_OUT_HEAD),
               "in": (_FIELD_PULSE_IN, _FIELD_PULSE_IN_HEAD),
               "chirp": (_FIELD_PULSE_CHIRP, _FIELD_PULSE_CHIRP_HEAD)}
        cells = {}
        for p in self.pulses:
            body, head = fam[p["family"]]
            for cell, is_head in self._pulse_cells(p):
                cells[cell] = head if is_head else body
        return cells

    # ------------------------------------------------------------ rendering
    def node_colour(self, name, kind, now):
        node = self.nodes[name]
        hue = _FIELD_VENDOR_HUE.get(node["ident"]["vendor"], 245)
        age = node["age_s"]
        if node.get("silhouette"):
            return 240 if kind != "thermal" else 244
        if age is not None and age > 30:
            # warming gradient 30s -> steady red at the 120s silent
            # horizon, never flashing (§4.1/§5.2)
            frac = min(1.0, (age - 30) / 90.0)
            return [hue, 178, 214, 208, 202, 196][min(5, int(frac * 6))]
        temp = node["raw"].get("temp_c")
        if temp is not None and temp > 65:
            return 208 if temp < 80 else 196
        if kind == "thermal":
            gpu = node["bands"]["gpu"]
            return 220 if gpu else 178
        if kind == "satellite":
            return hue
        return hue

    def render_grid(self, now, tags=True, self_name=None):
        """Returns {(x,y): colour} cell map + tag list [(x,y,text,colour)].

        Every state layer here is a pure function of the current
        snapshot (+ frame index for the documented viewpoint motions:
        rim breathing and spark rotation). Pulses come from advance().
        """
        cells = {}
        # membrane
        cx, cy, rx, ry = self.membrane
        for i in range(0, 240, 3):
            ang = 2 * math.pi * i / 240
            x, y = int(cx + rx * math.cos(ang)), int(cy + ry * math.sin(ang))
            if 0 <= x < self.w and 0 <= y < self.h:
                cells[(x, y)] = 238
        # spokes node -> field centre (the fleet segment), on the
        # stored paths
        for name in self.nodes:
            path = self.paths.get(("spoke", name, "out"))
            if not path:
                continue
            for i in range(0, len(path), 3):
                x, y = path[i]
                if (x, y) not in self.identity:
                    cells.setdefault((x, y), 236)
        # DAC tendrils (measured links only), on the stored paths
        for (a, b, _kind) in self.links:
            path = self.paths.get(("dac", a, b))
            if not path:
                continue
            for i in range(0, len(path), 2):
                x, y = path[i]
                if (x, y) not in self.identity:
                    cells[(x, y)] = 220
        # state quotas: disk-write interior density, disk-read outline
        # shimmer, load sparks — pure functions of the current bands
        for name, node in self.nodes.items():
            if node.get("silhouette"):
                continue
            bands = node["bands"]
            hue = self.node_colour(name, "core", now)
            pool = self.fill_pool.get(name) or []
            lit = int(round(bands["disk_w"] / 7.0 * len(pool)))
            for cell in pool[:lit]:
                cells[cell] = 255   # body filling with light (§9.3.3)
        # identity (hollow when the word is past the horizon, when
        # the node is a digest silhouette, or when §4.5 says it is
        # lagging without being loaded: rim only, never a full body
        # painted on stale or unexplained word)
        for (x, y), (name, kind) in self.identity.items():
            node = self.nodes[name]
            age = node["age_s"]
            derived = node.get("derived") or {}
            hollow = node.get("silhouette") \
                or derived.get("lagging_not_loaded") \
                or (age is not None
                    and age > _FIELD_SILENT_HORIZON_S)
            if hollow and (x, y) not in self.outlines.get(name, ()):
                continue          # rim only (§5.2/§5.3)
            cells[(x, y)] = self.node_colour(name, kind, now)
        # outline shimmer + load sparks ride the rim itself, over
        # the identity colour (the rim IS identity cells, so this
        # pass must follow the identity pass): the read quota
        # recolours a prefix of the rim ranking, breathing through
        # the load ramp; sparks take rim cells outside the prefix
        for name, node in self.nodes.items():
            if node.get("silhouette"):
                continue
            bands = node["bands"]
            rim = self.rim_rank.get(name) or []
            if not rim:
                continue
            shim = int(round(bands["disk_r"] / 7.0 * len(rim)))
            load_band = bands["load"]
            period = max(1, 8 - load_band)
            for j, cell in enumerate(rim[:shim]):
                if load_band:
                    step = ((self.frame // period) + j) % 3
                    cells[cell] = [159, 123, 51][step]
                else:
                    cells[cell] = 159
            raw = node.get("raw") or {}
            load_ratio = (raw.get("load1") or 0) / max(1, node["cores"] or 1)
            sparks = int(round(min(1.0, load_ratio) * len(rim)))
            if sparks:
                rot = self.frame % len(rim)
                rotated = rim[rot:] + rim[:rot]
                shim_cells = set(rim[:shim])
                for cell in rotated[:sparks]:
                    if cell not in shim_cells:
                        cells[cell] = 222
        # arrival receipts, then pulses on top
        for cell, (col, _ttl) in self.flares.items():
            if cell not in self.identity:
                cells[cell] = col
        for cell, col in self.pulse_cell_colours().items():
            cells[cell] = col
        tag_list = []
        if tags:
            for name, (x, y) in self.centres.items():
                label = name
                if self.nodes.get(name, {}).get("silhouette"):
                    label = "?" + name
                if name == self_name:
                    label = "THIS NODE · " + name
                tag_list.append((x - len(label) // 2,
                                 y + self.tag_dy.get(name, 8), label,
                                 255 if name == self_name else 250))
        return cells, tag_list




def _field_cells_to_rows(cells, tags, width, height, identity=None):
    """Pair rows: two logical rows fold into one char row.

    Glyph discipline (chirp SUPERSEDE audit, 2026-12-30): the fold
    glyph is U+2588 FULL BLOCK, verified present in Uni2-Fixed16 —
    the U+2580/U+2584 half-blocks this fold originally used are NOT
    in that tty font (the v4 lesson) and rendered as missing glyphs
    on tty1. A both-halves cell renders in the upper colour; the
    lower colour is carried as the cell background.
    """
    rows = []
    tag_map = {}
    for x, y, text, colour in tags:
        for i, ch in enumerate(text):
            # a label never overwrites identity (§9.3.5): a tag
            # character yields only to a form cell — spoke and
            # tendril dots under a label are expendable
            top = (y // 2) * 2
            if identity is None or ((x + i, top) not in identity
                                    and (x + i, top + 1) not in identity):
                tag_map[(x + i, y // 2)] = (ch, colour)
    for ry in range(height // 2):
        row = []
        for x in range(width):
            if (x, ry) in tag_map:
                ch, colour = tag_map[(x, ry)]
                row.append((ch, colour, None))
                continue
            top = cells.get((x, ry * 2))
            bot = cells.get((x, ry * 2 + 1))
            if top is None and bot is None:
                row.append((" ", None, None))
            elif top is not None and bot is not None:
                row.append(("█", top, bot))
            elif top is not None:
                row.append(("█", top, None))
            else:
                row.append(("█", bot, None))
        rows.append(row)
    return rows


def _fmt_ms(value):
    return "—" if value is None else "%dms" % round(value)


def _fmt_signed_ms(value):
    return "?" if value is None else "%+dms" % round(value)


def _fmt_clock(age_s):
    """mm:ss (or h:mm:ss) — the gap list's age spelling (§5.3)."""
    total = int(max(0.0, age_s or 0))
    if total >= 3600:
        return "%d:%02d:%02d" % (total // 3600, (total % 3600) // 60,
                                 total % 60)
    return "%02d:%02d" % (total // 60, total % 60)


def _fmt_uptime(seconds):
    if seconds is None:
        return "—"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return "%dd%02dh" % (days, hours)
    if hours:
        return "%dh%02dm" % (hours, rem // 60)
    return "%dm" % (rem // 60)


def _fmt_eta(seconds):
    if seconds is None:
        return "—"
    total = int(seconds)
    if total >= 86400:
        return "%dd" % round(total / 86400.0)
    if total >= 3600:
        return "%dh" % round(total / 3600.0)
    return "%dm" % max(1, round(total / 60.0))


def _fmt_spd(mbps):
    if not mbps:
        return "—"
    if mbps >= 1000:
        return "%gG" % (mbps / 1000.0)
    return "%dM" % mbps


def _fmt_mbps(bytes_per_s):
    if bytes_per_s is None:
        return "—"
    mbps = bytes_per_s * 8 / 1e6
    return "%.0f" % mbps if mbps >= 100 else "%.1f" % mbps


def _field_overlay_lines(nodes, links, self_name, gaps=None, footer=None):
    """The [L] overlay (§5.4): per node, one block of derived
    numbers, every column a §4 derivation with its provenance.
    A pure function of the node records + gap list + footer lines —
    replay the same packet log into two listeners and these lines
    are byte-identical."""
    lines = ["L — chirp field: every number derived on THIS listener "
             "from packets heard (design §5.4)",
             "age from local monotonic receipt (§4.1); lag/off/jit "
             "from the packet timing pair (§4.2); all rates are "
             "listener diffs of cumulative counters (§4.3)",
             "position: angle = sha256(machine-id), radius = word "
             "age (§5.2); pulses amber out / cyan in ride measured "
             "paths only; pale chirp = a packet heard",
             "a node that stops chirping leaves the field and is a "
             "gap below — never a frozen frame (§5.3/§5.5)",
             ""]
    for name in sorted(nodes):
        n = nodes[name]
        if n.get("silhouette"):
            lines.append("?%-8s silhouette via %s — existence only, "
                         "no metrics (digest word, §5.3)"
                         % (name, _fmt_clock(n["age_s"])))
            continue
        d = n.get("derived") or {}
        c = n.get("claims") or {}
        raw = n["raw"]
        lines.append("%-9s %s" % (name, _field_chirp_string(n)))
        jitter = d.get("jitter_ms") or []
        jit = "±%dms" % max(abs(v) for v in jitter[-8:]) if jitter \
            else "—"
        off = _fmt_signed_ms(d.get("theta_ms"))
        if d.get("theta_ms") is not None:
            off += " (≥)"      # min-filter estimate: a lower bound (§4.2)
        lines.append(
            "      age %.1fs  lag %s  off %s  jit %s  gap %d" % (
                n["age_s"] if n["age_s"] is not None else float("nan"),
                _fmt_ms(d.get("lag_ms")), off, jit,
                (d.get("seq_gaps") or {}).get("total", 0)))
        load_core = None
        if isinstance(c.get("ld"), (int, float)) and n["cores"]:
            load_core = c["ld"] / n["cores"]
        rho = d.get("load_lag_rho")
        temp = d.get("temp") or {}
        tmp = "—"
        if temp.get("value_c") is not None:
            tmp = "%.0f°C @%.0fs" % (temp["value_c"],
                                     temp.get("age_s") or 0)
            if temp.get("stale_sensor"):
                tmp += " [sensor frozen]"
        cpu = d.get("cpu_busy_pct")
        lines.append(
            "      ld %s  ρ(lag,ld) %s  tmp %s  cpu %s%s" % (
                ("%.2f/core" % load_core) if load_core is not None
                else "—",
                ("%+.2f" % rho) if rho is not None else "—",
                tmp,
                ("%.0f%%" % cpu) if cpu is not None else "—",
                "  lagging≠loaded" if d.get("lagging_not_loaded")
                else ""))
        iface_bits = []
        for entry in d.get("ifaces") or []:
            iface_bits.append("if%d ↓%s ↑%s Mb/s spd %s" % (
                entry.get("role"), _fmt_mbps(entry.get("rx_bps")),
                _fmt_mbps(entry.get("tx_bps")),
                _fmt_spd(entry.get("speed_mbps"))))
        agree = n.get("link_agree")
        lines.append("      %s%s" % (
            "  ".join(iface_bits) if iface_bits else "if —",
            ("  agree %.2f" % agree) if agree is not None else ""))
        dsk = c.get("dsk")
        fill = None
        if isinstance(dsk, (list, tuple)) and len(dsk) == 2 and dsk[1]:
            fill = 100.0 * dsk[0] / dsk[1]
        eta = (d.get("disk") or {}).get("fill_eta_s")
        boots = d.get("boot_events") or []
        gpu_bits = "gpu —"
        gpu_claims = c.get("gpu") if isinstance(c.get("gpu"), list) \
            else []
        plaus = d.get("gpu") or []
        if gpu_claims:
            entry = gpu_claims[0]
            if isinstance(entry, (list, tuple)) and len(entry) == 6:
                if plaus and not plaus[0]["plausible"]:
                    gpu_bits = "gpu struck: %s" % (
                        "; ".join(plaus[0]["reasons"]) or "implausible")
                else:
                    gpu_bits = "gpu %s %s" % (
                        ("%d%%" % entry[0]) if entry[0] is not None
                        else "—",
                        ("%.0f°C" % entry[3]) if entry[3] is not None
                        else "—")
        svc = d.get("svc_frozen")
        lines.append(
            "      dsk %s fill ETA %s  up %s  boot %s  %s  svc %s" % (
                ("%.0f%%" % fill) if fill is not None else "—",
                _fmt_eta(eta), _fmt_uptime(c.get("up")),
                ("×%d" % len(boots)) if boots else "—",
                gpu_bits,
                "FROZEN" if svc else ("ok" if svc is not None
                                       else "—")))
        lines.append("      net %.2f/%.2f mbps disk %.2f/%.2f MB/s "
                     "cores %s ram %.0fGiB src=%s" % (
                         raw["net_in"], raw["net_out"], raw["disk_r"],
                         raw["disk_w"], n["cores"], n["ram_gib"],
                         n["source"]))
    lines.append("measured fabric links: %s" %
                 (", ".join("%s-%s" % (a, b) for a, b, _ in links)
                  or "none"))
    for gap in gaps or []:
        lines.append("?%s silent %s" % (gap["prefix"],
                                        _fmt_clock(gap["age_s"])))
    for line in footer or []:
        lines.append(line)
    return lines


def _field_self_name():
    host = socket.gethostname()
    return host[len("freetalon-"):] if host.startswith("freetalon-") \
        else host


def _field_base_colour(idx):
    """Fold an xterm-256 colour index to the base 8-colour palette,
    for terminals that cannot show 256 colours (tty1: TERM=linux).
    Cube indices convert through RGB to the nearest base colour;
    the grey ramp folds dark -> blue (drawn dim by _FieldView._attr,
    so membrane and spokes stay visible as texture), mid -> white,
    bright -> white."""
    import curses
    if idx is None:
        return -1
    if idx < 8:
        return idx
    if idx < 16:
        return idx - 8
    if idx >= 232:
        return curses.COLOR_BLUE if idx <= 239 else curses.COLOR_WHITE
    idx -= 16
    r, g, b = idx // 36, (idx // 6) % 6, idx % 6
    base = ((0, 0, 0), (5, 0, 0), (0, 5, 0), (5, 5, 0),
            (0, 0, 5), (5, 0, 5), (0, 5, 5), (5, 5, 5))
    names = (curses.COLOR_BLACK, curses.COLOR_RED, curses.COLOR_GREEN,
             curses.COLOR_YELLOW, curses.COLOR_BLUE,
             curses.COLOR_MAGENTA, curses.COLOR_CYAN,
             curses.COLOR_WHITE)
    best, best_d = 0, None
    for i, (br, bg, bb) in enumerate(base):
        d = (r - br) ** 2 + (g - bg) ** 2 + (b - bb) ** 2
        if best_d is None or d < best_d:
            best, best_d = i, d
    return names[best]


class _FieldView:
    """The field view's live driver (chirp §5, slice 4): peers come
    from this console's own ChirpCache — packets this node heard
    itself, recorded by the gossip service (slice 3) — and this
    node's own word enters as a §4.11 self packet sequence built
    from _chirp_sample at each refresh. There is no fetch and no
    doc thread: kill every server and the picture is unchanged,
    because the picture was never fetched. refresh() rebuilds the
    node records at 1 Hz and re-lays-out when the terminal size or
    the field's membership changes."""

    def __init__(self, win):
        import curses
        self.win = win
        self.curses = curses
        self.me_id = _machine_id()
        self.me = self.me_id[:8]
        self.field = None
        self._size = None
        self._names = None
        self.nodes = {}
        self.links = []
        self.gaps = []
        self.tags = True
        self._prev_ages = None
        self._self_entries = []
        self._self_seq = 0
        self._pairs = {}
        self._colours_ready = False

    # -- inputs: what this console has heard, and its own word ------

    def start(self):
        pass            # hearing is the gossip thread's job (slice 3)

    def stop(self):
        pass

    def _sample_self(self, now):
        """Feed this node's own sampler output to the derivations
        as a packet sequence heard at build instant (§4.11)."""
        dmod = _load_chirp_derive_module()
        if dmod is None:
            return
        try:
            sample = _chirp_sample()
        except Exception:
            return
        self._self_seq += 1
        wall_ms = int(now * 1000)
        mono_ms = int(time.monotonic() * 1000)
        packet = dict(sample)
        packet.update({"v": 2, "t": "c", "id": self.me_id,
                       "seq": self._self_seq, "ts": wall_ms,
                       "mo": mono_ms, "cad": 2000,
                       "cv": CONSOLE_VERSION})
        try:
            ring = _gossip_keyring()
            if ring:
                packet["ke"] = max(ring)
        except Exception:
            pass
        self._self_entries.append(dmod.HeardPacket(
            packet=packet, recv_wall_ms=wall_ms, recv_mono_ms=mono_ms))
        del self._self_entries[:-64]

    # -- palette ------------------------------------------------------

    def _init_colours(self):
        curses = self.curses
        if self._colours_ready:
            return
        self._colours_ready = True
        if not curses.has_colors():
            return
        try:
            curses.start_color()
            try:
                curses.use_default_colors()
            except Exception:
                pass
        except Exception:
            pass

    def _attr(self, fg, bg):
        curses = self.curses
        key = (fg, bg)
        if key in self._pairs:
            return self._pairs[key]
        attr = 0
        try:
            self._init_colours()
            num = len(self._pairs) + 1
            if num < curses.COLOR_PAIRS:
                if curses.COLORS >= 256:
                    curses.init_pair(num,
                                     fg if fg is not None else -1,
                                     bg if bg is not None else -1)
                    attr = curses.color_pair(num)
                else:
                    extra = curses.A_DIM if isinstance(fg, int) \
                        and 232 <= fg <= 249 else 0
                    curses.init_pair(
                        num, _field_base_colour(fg),
                        _field_base_colour(bg)
                        if bg is not None else -1)
                    attr = curses.color_pair(num) | extra
        except Exception:
            attr = 0
        self._pairs[key] = attr
        return attr

    # -- model ----------------------------------------------------------

    def refresh(self, now):
        self._sample_self(now)
        cache = _chirp_cache()
        now_mono_ms = int(time.monotonic() * 1000)
        nodes, links = _field_build_nodes(
            cache, now_mono_ms, self_id=self.me_id,
            self_entries=self._self_entries)
        self.gaps = _field_gap_list(cache, now_mono_ms)
        rows, cols = self.win.getmaxyx()
        if self.field is None or (rows, cols) != self._size \
                or set(nodes) != self._names:
            self.field = _Field(cols, max(4, (rows - 1) * 2))
            self.field.layout(nodes, links)
            self._size = (rows, cols)
            self._names = set(nodes)
        self.field.nodes, self.field.links = nodes, links
        self.nodes, self.links = nodes, links
        # chirp events (§9.3.2): a node's age dropping means a
        # packet from it just arrived — a measured event
        prev_ages = self._prev_ages or {}
        for name, node in nodes.items():
            age = node["age_s"]
            if name in prev_ages and age is not None \
                    and prev_ages[name] is not None \
                    and age < prev_ages[name] - 1.0:
                delay = int(_field_hash01(name, "chirp%d" % int(now))
                            * 16)
                self.field.queue_chirp(
                    self.field.paths.get(("spoke", name, "out")),
                    name, delay)
        self._prev_ages = {n: nd["age_s"] for n, nd in nodes.items()}

    def _overlay_footer(self):
        """The listener's own state (§5.4 footer): packets heard,
        own lag, key epoch, and — when true — the mute/quiet notes
        from the service health counters, surfaced, never silent."""
        cache = _chirp_cache()
        heard = 0
        if cache is not None:
            heard = sum(len(cache.packets(mid)) for mid in cache.peers())
        own = self.nodes.get(self.me) or {}
        own_derived = own.get("derived") or {}
        health = _chirp_health()
        try:
            ring = _gossip_keyring()
            epoch = max(ring) if ring else None
        except Exception:
            epoch = None
        return ["listener: %d packets heard · own lag %s · key epoch "
                "%s · %s" % (heard, _fmt_ms(own_derived.get("lag_ms")),
                             epoch if epoch is not None else "?",
                             health["note"])]

    def step(self, dt):
        if self.field is not None:
            self.field.advance(dt)

    # -- drawing ------------------------------------------------------

    def _put(self, y, x, text, attr=0):
        height, width = self.win.getmaxyx()
        if y < 0 or y >= height or x >= width or not text:
            return
        try:
            self.win.addnstr(y, max(0, x), text,
                             max(1, width - x - 1), attr)
        except Exception:
            pass

    def draw_field(self):
        rows_n, cols = self.win.getmaxyx()
        now = time.time()
        cells, tag_list = self.field.render_grid(
            now, tags=self.tags, self_name=self.me)
        self.win.erase()
        for ry, row in enumerate(_field_cells_to_rows(
                cells, tag_list, self.field.w, self.field.h,
                identity=self.field.identity)):
            if ry >= rows_n - 1:
                break
            x = 0
            for ch, fg, bg in row:
                if ch != " " and x < cols - 1:
                    try:
                        self.win.addstr(ry, x, ch, self._attr(fg, bg))
                    except Exception:
                        pass
                x += 1
        self._put(rows_n - 1, 0,
                  "field · l=numbers+key t=tags · any other key wakes"
                  " · signal cells %d" % len(self.field.signal))
        self.win.refresh()

    def draw_overlay(self):
        rows_n, _cols = self.win.getmaxyx()
        self.win.erase()
        for i, line in enumerate(_field_overlay_lines(
                self.nodes, self.links, self.me, gaps=self.gaps,
                footer=self._overlay_footer())):
            if i >= rows_n - 1:
                break
            self._put(i, 0, line)
        self._put(rows_n - 1, 0, "l=back · any other key wakes")
        self.win.refresh()


def screensaver(win):
    """Run the field view until a key is pressed: [L] toggles the
    numbers+key overlay, [T] toggles the node tags; any other key
    returns to the menu. The field steps at the prototype's 8 fps.
    Entry is intentional — [5] in the menu — or by leaving the
    menu idle; both land here."""
    import curses
    view = _FieldView(win)
    view.start()
    show_key = False
    last_sample = 0.0
    win.nodelay(True)
    try:
        while True:
            now = time.time()
            if now - last_sample >= 1.0:
                view.refresh(now)
                last_sample = now
            view.step(0.125)
            if view.field is not None:
                if show_key:
                    view.draw_overlay()
                else:
                    view.draw_field()
            try:
                key = win.getkey()
            except curses.error:
                key = None
            except KeyboardInterrupt:
                return
            if key:
                if key == "KEY_RESIZE":
                    continue
                lowered = key.lower() if isinstance(key, str) else ""
                if lowered == "l":
                    show_key = not show_key
                elif lowered == "t" and not show_key:
                    view.tags = not view.tags
                else:
                    return
            time.sleep(0.125)
    finally:
        view.stop()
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
        "[4] Fleet peers (what this node can hear)",
        "[5] Screensaver (the ambient display)",
        "[R] Refresh this screen        [Q] Close console",
    ]
    return lines


def main_screen(ui):
    return ui.screen(_main_lines(), "Choose a number")


def _peer_lines():
    """The fleet as known from HERE — the gossip peer table, rendered.

    BOUNDARY (GOSSIP.md): this is word of mouth between nodes, for
    the person standing at this screen. It is not the control side's
    view, it is not checked with the control side, and it must never
    drive a decision beyond what a person reads here. Ages are time
    since THIS node last heard — honest ages, from local clocks."""
    lines = [
        "FLEET PEERS - AS HEARD FROM THIS NODE",
        "=" * 44,
        "",
        "Nodes trade tiny signed state packets every",
        "few seconds. This screen is that word of mouth,",
        "heard by THIS node. The control side is not",
        "involved - this keeps working while it is down,",
        "which is how you can see why you are in the lab.",
        "",
    ]
    table = _GOSSIP_TABLE
    if table is None:
        mod = _load_gossip_module()
        if mod is not None:
            table = mod.PeerTable.load(
                os.path.join(UPDATE_DIR, "gossip-peers.json"),
                _machine_id())
    if table is None:
        lines += ["Gossip is not running on this node.", ""]
        return lines
    view = table.view()
    if not view:
        lines += [
            "No peer word yet.", "",
            "Either this node has not been issued its gossip",
            "key yet (it arrives with the next check-in), or",
            "no peer is in earshot just now.", "",
        ]
        return lines
    for entry in view:
        name = entry.get("hostname") or entry.get("id_prefix") or "?"
        stage = (entry.get("stage") or "?").upper()
        age = entry.get("best_age_s")
        age_txt = "no word" if age is None else "%ds ago" % int(age)
        lines.append("%-18s %-12s %s" % (name[:18], stage, age_txt))
        metrics = entry.get("metrics") or {}
        bits = []
        if metrics.get("cpu_load") is not None:
            bits.append("cpu %s" % metrics["cpu_load"])
        if metrics.get("ram_pct") is not None:
            bits.append("ram %s%%" % metrics["ram_pct"])
        if metrics.get("disk_pct") is not None:
            bits.append("disk %s%%" % metrics["disk_pct"])
        if metrics.get("net_bps") is not None:
            bits.append("net %s B/s" % metrics["net_bps"])
        if metrics.get("temp_c") is not None:
            bits.append("%s C" % metrics["temp_c"])
        if bits:
            lines.append("  " + "  ".join(bits))
        if entry.get("stage") == "partitioned":
            lines.append("  alive elsewhere - heard via peers,")
            lines.append("  but unreachable from this node")
        elif entry.get("second_hand"):
            lines.append("  never heard directly from here")
    lines.append("")
    return lines


def peers_screen(ui):
    while True:
        key = ui.screen(_peer_lines(), "[R] Refresh  [B] Back")
        if key.lower() in ("b", "q"):
            return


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
        lines += ["",
                  "Helping with ANOTHER node whose screen is",
                  "blank, or that will not turn on? Those steps",
                  "live on the control screen (fleet help), so",
                  "they can be read while that node is dark.",
                  "", "[B] Back"]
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
    # ncurses installs its own SIGTERM handler at initscr -- one that
    # cleans up and exits 1, so a systemd stop looked like a failure
    # (9c00, 2026-12-30 22:27:27Z: status=1/FAILURE on Stopping).
    # curses.wrapper has already run initscr by the time this body
    # executes, so re-install the clean-exit handler here, where it
    # survives for the whole curses session (screensaver included).
    install_sigterm_handler()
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
            elif key == "4":
                peers_screen(ui)
            elif key == "5":
                screensaver(win)  # intentional entry; idle entry stays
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
        lines += ["", "[1] Guided help  [2] Pairing  [3] Mode  "
                      "[4] Peers  [5] Screensaver  [Q] Close"]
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
        elif choice == "5":
            print("The screensaver is the ambient display on the full")
            print("console screen: it opens from [5] there, or on its")
            print("own whenever the menu sits idle for a minute.")
            input("Press Enter to go back.")
        elif choice == "3":
            print("Current mode: %s" % mode_flag())
            target = input("Type compute or desktop to switch, blank to keep: ").strip().lower()
            if target in ("compute", "desktop"):
                set_mode_flag(target)
                print("Mode set to %s." % target)
        elif choice == "4":
            for line in _peer_lines():
                print(line)
            input("Press Enter to go back.")


def handle_sigterm(signum, frame):
    """Turn SIGTERM (systemd stop / restart) into a clean exit 0.

    Raises SystemExit(0) rather than returning a flag: the console's
    main loops block in curses getkey / plain input() with no natural
    place to poll a flag, and SystemExit is a BaseException, so the
    ``except Exception: plain_main()`` fallback in main() cannot
    swallow it and resurrect the console during shutdown. Inside
    curses, curses.wrapper's finally still restores the terminal
    before the SystemExit propagates."""
    raise SystemExit(0)


def install_sigterm_handler():
    """Install handle_sigterm for SIGTERM; return the previous handler.

    Called twice on the curses path by design: once in main() before
    the UI starts (covers the plain fallback and the pre-curses
    window) and once at the top of curses_main(), because ncurses
    overwrites the SIGTERM handler when initscr runs."""
    return signal.signal(signal.SIGTERM, handle_sigterm)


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
    parser.add_argument("--chirp-peers", action="store_true",
                        help="query the local live CHIRP peer table JSON")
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
    if args.chirp_peers:
        try:
            print(json.dumps(query_chirp_socket(), indent=2, sort_keys=True))
        except (OSError, ValueError) as exc:
            print("chirp peer table unavailable (%s): %s"
                  % (CHIRP_STATE_SOCKET, exc), file=sys.stderr)
            raise SystemExit(1)
        return
    # A systemd stop sends SIGTERM: exit 0, not the default death by
    # signal and not ncurses' exit 1 (see handle_sigterm).
    install_sigterm_handler()
    ensure_state()
    # If the last process swapped in an update and restarted into this
    # one, confirm it before anything else (DESIGN.md §13).
    confirm_pending_at_startup()
    # The fleet update poller runs alongside the UI; it never touches
    # the screen and never raises into it.
    if os.environ.get("FREETALON_UPDATER", "1") != "0":
        threading.Thread(target=updater_thread, daemon=True).start()
    if os.environ.get("FREETALON_BEACON", "1") != "0":
        threading.Thread(target=beacon_thread, daemon=True).start()
    # Peer gossip runs alongside: it never touches the screen and
    # never raises into it (GOSSIP.md).
    if os.environ.get("FREETALON_GOSSIP", "1") != "0":
        threading.Thread(target=gossip_thread, daemon=True).start()
        threading.Thread(target=chirp_socket_thread, daemon=True).start()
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
        install_sigterm_handler()
        try:
            plain_main()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
