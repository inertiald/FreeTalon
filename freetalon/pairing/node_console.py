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
AUTHORIZED_KEYS_PATH = os.path.join(NODE_HOME, ".ssh", "authorized_keys")

# --------------------------------------------------------------------------
# Fleet update channel constants (DESIGN.md §13)
# --------------------------------------------------------------------------

CONSOLE_VERSION = "3.24"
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
            service = mod.GossipService(
                table=table,
                keyring_fn=_gossip_keyring,
                self_id=_machine_id(),
                hostname_fn=node_name,
                metrics_fn=_metrics_sample,
                version_fn=lambda: CONSOLE_VERSION,
                port=int(os.environ.get("FREETALON_GOSSIP_PORT",
                                        str(mod.DEFAULT_PORT))),
                server_host=server_host,
                persist_path=path,
            )
            _GOSSIP_SERVICE = service
            try:
                service.run()
            except Exception:
                pass
            time.sleep(30.0)
    except Exception:
        return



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
# Ambient screensaver: THE DERIVED FLEET VIEW (Pat, 2026-12-22).
#
# The fourth word on what this screen is; the first three are part
# of the record. v1/v2 (the myco field) drew this node's telemetry
# as weather. The formula portrait drew this node alone by
# closed-form arithmetic; Pat rejected it on sight. The creature
# view (3.23) drew the fleet as literal animals — and Pat's
# correction, verbatim substance, is the spec for THIS build:
#
#   "The animals were not literal — just a way to show that three
#   animals made three shapes because of what they were — just
#   like three machines should make their vectors on the screen.
#   Organic, membrane, fractal, nearly live, true, derived."
#   "Two versions back was closer to what I want, but you are
#   making ground."
#
# So this screen is the FLEET, drawn as derived forms on a
# membrane:
#
#   THE MAP. A star, because the fleet is one. The hub (the
#   switch, with the fleet relay on seeker7) sits at the centre;
#   every node is a form on a ring around it, placed by
#   _map_order — the topology-derived order, so the same topology
#   draws the same map on every node's screen. The viewer is one
#   form of the fleet, standing on a plinth as itself (below).
#
#   THE FORMS. _form_spec grows each node's outline from its
#   measured properties and its identity seed: a radial function
#   whose harmonics are hashed from what the node IS — scale from
#   RAM, lobe richness from cores, a crystalline facet fan for a
#   discrete GPU, a thickened basal band for a fabric link, an
#   echo outline for a second disk, hue from the fastest link.
#   No animal glyphs. Same properties in, same form out, on every
#   node, forever. The outline BREATHES with the node's measured
#   load, and each gossip word actually received from a peer
#   fires one pulse ring on that peer's form — motion keyed to
#   arrivals, never to a redraw timer. Nearly live, and true.
#
#   AGE, LEGIBLE. Colour is a continuous function of word age:
#   full hue while fresh, warming through amber (20-90 s) and
#   ember (90-300 s), full steady RED when silent — and a silent
#   form collapses to a hollow husk, so death reads across the
#   room within a stage change (Pat's plug test, 2026-12-22: the
#   old screen "went stale eventually, but that is all"). The
#   stage WORDS and thresholds stay GOSSIP.md's exactly; only the
#   display stopped waiting for them. Nothing flashes, nothing
#   inverts — Pat's eyes rule.
#
#   THE SELF-MARKER. The home form stands on a double-ring
#   plinth, its label leads "THIS NODE", and the footer names the
#   viewer ("you are <name>"). The pre-creature view's literal
#   "you are here" was, in Pat's words, "obviously useful"; this
#   is its graceful form, restored as a first-class element.
#
#   TRUE, OR A GAP. Forms carry their props' provenance. A node
#   known from census (or self) draws solid; a node known only
#   from gossip draws a HOLLOW silhouette — outline only, no
#   asserted hardware facts. When the relay doc dies or ages past
#   trust, doc-fed forms decay to silhouettes and its links fade:
#   the board shows the gap, never paints defaults as facts
#   (2026-12-22: with the jobs server down, the creature view
#   drew ten identical minimum creatures and called it a fleet).
#
#   LABELS + HIT POINTS. Under each form: its name and gossip
#   stage, an HP bar and number (_creature_hp: real signals only;
#   an unknown signal deducts nothing), and one metrics line
#   whose age is printed when it is not fresh. A peer heard only
#   second-hand is labelled "heard via <reporter>". Ages are
#   honest or absent, never dressed up.
#
#   THE LINKS. One spoke per form, hub to ring, dotted at rest
#   and solid when the node is gossip-fresh. Direct fabric links
#   from a TRUSTED relay doc draw THICK in the link hue over the
#   spoke, tagged with their rate at the midpoint, pulses riding.
#   BOUNDARY (GOSSIP.md): the peer table is hearsay for displays;
#   nothing on this screen feeds a control decision.
#
#   THE MEMBRANE. Two mote layers (deep blue far, teal near)
#   drift on slow phases at different rates — parallax — and
#   every form stands on a soft shadow. Depth by layering and
#   shade; nothing strobes, nothing inverts.
#
#   CADENCE. The frame runs ~5 fps; the local sampler ticks every
#   0.5 s; the gossip view is re-read every ~1 s (peers move at
#   gossip's 5 s cadence and their ages tick from stored
#   timestamps); the /fleet doc is re-fetched every 20 s in a
#   background thread. [L] overlays the same truth in plain
#   words, including this fleet's own form table. Any other key
#   returns to the menu.
#
#   THE DEFECTS THIS BUILD CLOSES (QUEUE N, 2026-12-22, all
#   reproduced live before they were fixed): D1 — the peer
#   table's view minted a digest-only doppelganger of the viewer
#   ("?69c7c - PARTITIONED" on 9c2c's own screen), fixed in
#   gossip.py; D2 — a gossip service could sit bound-but-silent
#   forever with no surface showing it (77fa after a power
#   cycle), fixed with service health counters, broadcast-target
#   re-derivation and a supervised gossip thread; D3 — above,
#   the truthfulness rule.
# --------------------------------------------------------------------------

import math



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


def _shape_params():
    """This node's measured hardware, as a property dict.

    Every value comes from the same probes the fleet report uses
    (per-core jiffies, meminfo, the PCI inventory, sysfs net/block),
    so the creature derivation and the fleet view can never disagree
    about what the machine IS. A few dozen small file reads; callers
    re-probe at most once a minute."""
    cores = len(_cpu_times()) or (os.cpu_count() or 1)
    ram_gib = 0.0
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    ram_gib = int(line.split()[1]) / 1048576.0
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        gpu_count = len(_hardware_inventory().get("gpus") or [])
    except Exception:
        gpu_count = 0
    nic_count = 0
    nic_speed = 0
    try:
        for name in sorted(os.listdir("/sys/class/net")):
            if name == "lo":
                continue
            nic_count += 1
            try:
                with open("/sys/class/net/%s/speed" % name) as fh:
                    speed = int(fh.read().strip())
                if speed > nic_speed:
                    nic_speed = speed
            except (OSError, ValueError):
                pass
    except OSError:
        pass
    disk_count = 0
    disk_gib = 0.0
    try:
        for name in sorted(os.listdir("/sys/block")):
            if name.startswith(("loop", "ram", "dm-")):
                continue
            try:
                with open("/sys/block/%s/size" % name) as fh:
                    sectors = int(fh.read().strip())
            except (OSError, ValueError):
                continue
            if sectors <= 0:
                continue
            disk_count += 1
            disk_gib += sectors * 512 / (1024.0 ** 3)
    except OSError:
        pass
    if disk_count == 0:
        try:
            use = shutil.disk_usage("/")
            disk_count = 1
            disk_gib = use.total / (1024.0 ** 3)
        except OSError:
            disk_count = 1
            disk_gib = 0.0
    return {
        "cores": int(cores),
        "ram_gib": round(ram_gib * 4) / 4.0,
        "gpu_count": int(gpu_count),
        "nic_count": int(nic_count),
        "nic_speed_mbps": int(nic_speed),
        "disk_count": int(disk_count),
        "disk_gib": int(round(disk_gib)),
    }


def _discrete_gpu_count():
    """GPUs that are not the chipset's own display block: a display
    device whose vendor is not Intel's. Every fleet NUC carries an
    Intel iGPU; the node with a real card (today 9c42's AMD) is the
    one the creature derivation calls GPU-bearing."""
    try:
        gpus = _hardware_inventory().get("gpus") or []
    except Exception:
        return 0
    return sum(1 for g in gpus
               if str(g.get("vendor") or "").lower() != "0x8086")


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


# --------------------------------------------------------------------------
# The /fleet doc: roster, telemetry and topology from the fleet job
# server — the same channel the myco map read. The token is the job
# channel's own, read from the node user's file (the console runs
# privileged). No token, no doc: the board runs on gossip + self
# and the footer says so.
# --------------------------------------------------------------------------

def _fleet_endpoint():
    """(url, token) for the fleet job server's /fleet read, or
    (None, None) when no token is readable."""
    url = os.environ.get("FREETALON_SAVER_FLEET_URL", "").strip() \
        or "http://10.50.0.1:8801"
    path = os.environ.get("FREETALON_SAVER_TOKEN_FILE", "").strip() \
        or "/home/node/.fleet-jobs-token"
    try:
        with open(path) as fh:
            return url, fh.read().strip()
    except OSError:
        return None, None


def _fleet_fetch(url, token, node):
    """GET /fleet from the job server; parsed JSON or None."""
    req = urllib.request.Request(url.rstrip("/") + "/fleet")
    req.add_header("X-Jobs-Token", token)
    req.add_header("X-Jobs-Node", node)
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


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


def _map_order(nodes, links):
    """Ring order for the star's spokes, derived from the topology
    itself — a pure function of (nodes, links):

    - nodes joined by a direct link form one component and are
      walked neighbour-first, so linked nodes always land in
      ADJACENT ring slots and their chord draws short;
    - components carrying a direct link come first (they are the
      map's structure), then the star-only nodes;
    - inside each group, order is the node's fleet address
      ascending — the lease the hub actually assigned it, the most
      factual ordering the census offers.

    nodes: {name: ip}; links: [{a, b, ...}] from the topology doc.
    The same topology yields the same order whatever order the
    inputs arrive in; a join, a leave or a new link re-derives it.
    """
    names = set(nodes)
    adj = {n: set() for n in names}
    for link in links:
        a, b = link.get("a"), link.get("b")
        if a in names and b in names:
            adj[a].add(b)
            adj[b].add(a)

    def by_addr(n):
        return (_ip_key(nodes[n]), n)

    seen = set()
    comps = []
    for start in sorted(names, key=by_addr):
        if start in seen:
            continue
        comp = []
        queue = [start]
        seen.add(start)
        while queue:
            cur = queue.pop(0)
            comp.append(cur)
            for nb in sorted(adj[cur], key=by_addr):
                if nb not in seen:
                    seen.add(nb)
                    queue.append(nb)
        comps.append(comp)
    comps.sort(key=lambda c: (0 if any(adj[n] for n in c) else 1,
                              min(_ip_key(nodes[n]) for n in c)))
    return [n for comp in comps for n in comp]


def _link_tag(link):
    """The short factual tag drawn at a link's midpoint: its
    negotiated rate class, from the topology probe."""
    mbps = link.get("mbps")
    if mbps and mbps >= 1000:
        return "%dG" % (mbps // 1000)
    if mbps:
        return "%dM" % mbps
    return link.get("kind") or "link"


# --------------------------------------------------------------------------
# The derivation: measured properties -> form.
#
# SCALE says how much machine (RAM), LOBES say how articulated
# the outline is (cores), HUE says how fast it talks (fastest
# link). The facts worn structurally: FACET = a discrete GPU's
# crystalline spokes, BAND = a fabric link's thickened base,
# ECHO = a second disk's inner outline. The harmonics themselves
# are hashed from the node's identity seed, so three machines
# make three shapes because of what they are — Pat's sentence,
# implemented literally.
# --------------------------------------------------------------------------

def _seed_floats(seed, count):
    """Deterministic floats in [0, 1) from a seed string: SHA-256
    digest bytes. Identical on every node and every run — never
    Python's hash(), which is salted per process and would give
    the same node a different shape on every screen."""
    digest = hashlib.sha256(
        ("form:" + str(seed)).encode("utf-8")).digest()
    return [digest[i] / 255.0 for i in range(min(count, 32))]


def _form_spec(props, seed):
    """A node's derived form, as a pure function of its properties
    and its identity seed (machine-id when known, else hostname).

    props: cores, ram_gib, discrete_gpu, fastest_link_mbps,
    dac_linked, disk_count — the property dict the creature
    derivation used to eat. Same props + seed in -> same form out,
    on every node, forever."""
    cores = max(1, int(props.get("cores") or 1))
    ram = max(0.0, float(props.get("ram_gib") or 0.0))
    gpu = bool(props.get("discrete_gpu"))
    dac = bool(props.get("dac_linked"))
    speed = max(0, int(props.get("fastest_link_mbps") or 0))
    disks = max(1, int(props.get("disk_count") or 1))
    f = _seed_floats(seed, 8)
    ks = (2, 3, 5) if cores >= 16 else ((2, 3) if cores >= 8
                                        else (2,))
    harmonics = []
    for i, k in enumerate(ks):
        harmonics.append((k, 0.05 + 0.13 * f[2 * i],
                          6.283185307179586 * f[2 * i + 1]))
    radius = 3.1 + min(3.1, ram / 20.0)
    if ram >= 48.0:
        size = "large"
    elif ram >= 24.0:
        size = "medium"
    else:
        size = "small"
    if speed >= 25000:
        hue = "gold"
    elif speed >= 10000:
        hue = "cyan"
    elif speed >= 1000:
        hue = "green"
    else:
        hue = "steel"
    return {
        "seed": str(seed), "harmonics": harmonics,
        "radius": radius, "size": size, "hue": hue,
        "facet": gpu, "band": dac, "echo": disks > 1,
    }


def _form_outline(spec, breath=1.0):
    """The form's outline as ordered (x, y) cells around its
    centre: r(theta) = radius * (1 + sum a_k cos(k*theta + p_k)),
    sampled finely and rasterised onto the character grid (y
    squashed by the cell aspect). breath scales the outline —
    the renderer's load term, never part of the spec."""
    radius = spec["radius"] * breath
    pts = []
    seen = set()
    for i in range(96):
        th = 2 * math.pi * i / 96.0
        w = 1.0
        for k, amp, phase in spec["harmonics"]:
            w += amp * math.cos(k * th + phase)
        r = radius * w
        cell = (int(round(r * math.cos(th))),
                int(round(r * math.sin(th) * 0.52)))
        if cell not in seen:
            seen.add(cell)
            pts.append(cell)
    return pts


def _form_cells(spec, breath=1.0):
    """The form rasterised: {(x, y): class} with class in
    rim / fill / tex / band / facet. Pure — the renderer assigns
    glyphs and styles, so tests and captures draw the identical
    picture. Texture is a function of place (two sine octaves,
    thresholded): the same blotches on every screen."""
    outline = _form_outline(spec, breath)
    rim = set(outline)
    cells = {}
    rows = {}
    for (x, y) in rim:
        rows.setdefault(y, []).append(x)
    for y, xs in rows.items():
        for x in range(min(xs), max(xs) + 1):
            if (x, y) in rim:
                cells[(x, y)] = "rim"
            else:
                v = (math.sin(x * 1.7 + y * 0.6)
                     + math.sin(y * 2.3 - x * 0.4))
                cells[(x, y)] = "tex" if v > 0.9 else "fill"
    if spec["band"]:
        ymax = max(y for _, y in rim)
        for (x, y) in list(cells):
            if y == ymax:
                cells[(x, y)] = "band"
    if spec["echo"]:
        inner_spec = dict(spec, radius=spec["radius"] * 0.62)
        for cell in _form_outline(inner_spec, breath):
            if cell not in cells:
                cells[cell] = "tex"
    if spec["facet"]:
        for i in range(0, len(outline), 16):
            x1, y1 = outline[i]
            steps = max(abs(x1), abs(y1), 1)
            for s in range(1, steps):
                cell = (int(round(x1 * s / float(steps))),
                        int(round(y1 * s / float(steps))))
                if cells.get(cell) == "fill":
                    cells[cell] = "facet"
    return cells


# How long a relay doc stays trusted for derivation. The doc is
# re-fetched every 20 s; past this age its census and links are
# treated as absent and the board decays to gossip provenance —
# the gap shown, never defaults painted as facts (QUEUE N D3).
_DOC_TRUST_S = 120.0


def _age_tone(hue, age_s, stage):
    """Colour as a continuous function of word age (QUEUE N
    legibility): the hue while the word is fresh, warming through
    amber (20-90 s) and ember (90-300 s) as it ages, full red when
    silent. GOSSIP.md's stage thresholds do not move; the display
    no longer waits for them — a pulled plug starts turning
    within seconds. Steady colours only."""
    if stage == "silent" or (age_s is not None and age_s > 300.0):
        return "dead"
    if age_s is None:
        return hue
    if age_s > 90.0:
        return "ember"
    if age_s > 20.0:
        return "amber"
    return hue


# --------------------------------------------------------------------------
# Hit points: a health number from real signals only. An unknown
# signal deducts nothing — ignorance is not damage; the stage term
# already prices not hearing from a node.
# --------------------------------------------------------------------------

_STAGE_HP_COST = {
    "fresh": 0, "stale": 15, "partitioned": 35, "silent": 70,
    "degraded": 35, "dark": 70,
}


def _creature_hp(stage, temp_c, load_ratio, ram_pct, disk_pct):
    hp = 100 - _STAGE_HP_COST.get(stage, 15)
    if temp_c is not None:
        t = float(temp_c)
        if t > 85.0:
            hp -= 40
        elif t > 75.0:
            hp -= 15 + 2 * int(t - 75.0)
        elif t > 60.0:
            hp -= int(t - 60.0)
    if load_ratio is not None and load_ratio > 1.0:
        hp -= min(20, int(10.0 * (load_ratio - 1.0)))
    if ram_pct is not None and ram_pct > 90:
        hp -= 10
    if disk_pct is not None and disk_pct > 90:
        hp -= 10
    return max(0, min(100, hp))


def _hp_bar(hp, cells=10):
    filled = int(round(cells * max(0, min(100, hp)) / 100.0))
    return "█" * filled + "░" * (cells - filled)


# --------------------------------------------------------------------------
# The board: roster + gossip + self, merged into form entries.
# A pure function of its inputs (the tests drive it with fixtures);
# the saver class below owns the live inputs.
#
# Entry: {name, short, is_self, stage, age_s, via, metrics, props,
#         form, solid, pulse_age_s, gossip, hp}
# metrics: {cpu_load, ram_pct, disk_pct, net_bps, temp_c} or None.
# solid: the entry's props are FACTS (census, or self-measured).
# A gossip-only entry is a silhouette: its form asserts nothing
# about hardware it cannot know. pulse_age_s: for a directly-heard
# peer, the age of its latest word — the renderer fires a pulse
# ring off it, so motion is keyed to arrivals.
# --------------------------------------------------------------------------

def _board_entries(now, doc, view, self_snap):
    """Merge the three sources into the board's entries + links.

    doc:  the /fleet doc (or None) — census, telemetry, links, hub.
    view: the gossip peer table's view() (or []).
    self_snap: {name, machine_id, props, metrics, stage, gossip}
    for this node, built by the saver's local sampler; stage is a
    _CHECKIN_STAGES word.

    A doc older than _DOC_TRUST_S is treated as absent for
    derivation (QUEUE N D3): its census stops asserting props and
    its links stop drawing, and the board decays to what gossip
    alone can honestly say."""
    doc = doc or {}
    hub = (doc.get("hub") or {}).get("name") or "seeker7"
    doc_age = max(0.0, now - float(doc.get("_fetched_at") or now)) \
        if doc else None
    doc_live = bool(doc) and doc_age is not None \
        and doc_age <= _DOC_TRUST_S
    census = (doc.get("nodes") or {}) if doc_live else {}
    telem = (doc.get("telemetry") or {}) if doc_live else {}
    links = [l for l in ((doc.get("links") or []) if doc_live
                         else [])
             if isinstance(l, dict)]

    dac_mbps = {}
    for link in links:
        for end in (link.get("a"), link.get("b")):
            if end and end != hub:
                dac_mbps[end] = max(dac_mbps.get(end, 0),
                                    int(link.get("mbps") or 0))

    entries = {}
    order_names = {}

    def props_for(name, is_self=False):
        info = census.get(name) or {}
        tel = telem.get(name) or {}
        if is_self:
            p = self_snap.get("props") or {}
            return {
                "cores": p.get("cores") or info.get("cores") or 1,
                "ram_gib": p.get("ram_gib")
                or ((info.get("ram_mib") or 0) / 1024.0),
                "discrete_gpu": bool(p.get("discrete_gpu")),
                "fastest_link_mbps": p.get("nic_speed_mbps")
                or (1000 if info else 0),
                "dac_linked": name in dac_mbps,
                "disk_count": p.get("disk_count") or 1,
            }
        return {
            "cores": info.get("cores") or 1,
            "ram_gib": (info.get("ram_mib") or 0) / 1024.0,
            "discrete_gpu": tel.get("gpu_pct") is not None,
            "fastest_link_mbps": dac_mbps.get(name)
            or (1000 if info else 0),
            "dac_linked": name in dac_mbps,
            "disk_count": 1,
        }

    def add(name, stage, age_s, metrics, via=None, is_self=False,
            seed=None, solid=False, pulse_age_s=None):
        props = props_for(name, is_self)
        form = _form_spec(props, seed or name)
        m = metrics or {}
        cores = props.get("cores") or 1
        load = m.get("cpu_load")
        ratio = (float(load) / float(cores)) \
            if load is not None and cores else None
        hp = _creature_hp(stage, m.get("temp_c"), ratio,
                          m.get("ram_pct"), m.get("disk_pct"))
        entries[name] = {
            "name": name, "short": _short_name(name),
            "is_self": is_self, "stage": stage, "age_s": age_s,
            "via": via, "metrics": metrics if metrics else None,
            "props": props, "form": form, "solid": solid,
            "pulse_age_s": pulse_age_s,
            "gossip": self_snap.get("gossip") if is_self else None,
            "hp": hp,
        }
        info = census.get(name) or {}
        if info.get("ip"):
            order_names[name] = info["ip"]

    # Self first — the board always carries the viewer, solid by
    # its own measurement, marked as itself.
    add(self_snap["name"], self_snap.get("stage") or "fresh",
        0.0, self_snap.get("metrics"), is_self=True,
        seed=self_snap.get("machine_id"), solid=True)

    # Gossip: the live word. Direct peers carry metrics; a peer
    # heard only second-hand is existence + age, never state.
    by_id = {}
    for e in view or []:
        if e.get("machine_id") and e.get("hostname"):
            by_id[e["machine_id"]] = e["hostname"]
    for e in view or []:
        name = e.get("hostname")
        if not name:
            via_name = None
            for rid in e.get("via") or []:
                if rid in by_id:
                    via_name = _short_name(by_id[rid])
                    break
            label = "?%s" % (e.get("id_prefix") or "?")[:5]
            entries[label] = {
                "name": label, "short": label, "is_self": False,
                "stage": e.get("stage") or "silent",
                "age_s": e.get("best_age_s"), "via": via_name,
                "metrics": None,
                "props": {"cores": 1, "ram_gib": 0.0,
                          "discrete_gpu": False,
                          "fastest_link_mbps": 0,
                          "dac_linked": False, "disk_count": 1},
                "form": _form_spec({"cores": 1},
                                   e.get("id_prefix") or label),
                "solid": False, "pulse_age_s": None,
                "gossip": None,
                "hp": _creature_hp(e.get("stage") or "silent",
                                   None, None, None, None),
            }
            continue
        if name == self_snap["name"] or name in entries:
            continue
        add(name, e.get("stage") or "silent", e.get("best_age_s"),
            e.get("metrics"), seed=e.get("machine_id"),
            solid=name in census,
            pulse_age_s=None if e.get("second_hand")
            else e.get("direct_age_s"))

    # Census nodes nobody has heard of: drawn silent, "no word" —
    # solid, because the census facts are facts; the husk comes
    # from the stage, not from doubt about the hardware.
    for name in census:
        if name not in entries and name != self_snap["name"]:
            add(name, "silent", None, None, solid=True)

    # Ring order: the topology's own walk, hub included so the
    # fabric component leads; the hub itself is the centre and
    # leaves the ring.
    order_src = dict(order_names)
    hub_ip = (doc.get("hub") or {}).get("ip")
    if hub_ip:
        order_src[hub] = hub_ip
    for name in entries:
        order_src.setdefault(name, "")
    ordered = [n for n in _map_order(order_src, links) if n != hub]
    for name in entries:  # anything the walk missed keeps a place
        if name not in ordered:
            ordered.append(name)
    return {
        "entries": [entries[n] for n in ordered],
        "links": links, "hub": hub, "doc_age": doc_age,
        "doc_live": doc_live,
    }


# --------------------------------------------------------------------------
# Rendering: the board as a grid of (glyph, style) cells. Pure —
# the curses layer below only translates styles to attributes, so
# tests and captures render the identical picture.
# --------------------------------------------------------------------------

def _hash01(n):
    """Deterministic 0..1 hash of an integer (for mote seeds)."""
    x = math.sin(n * 12.9898) * 43758.5453
    return x - math.floor(x)


def _ring_positions(n, rows, cols):
    """Anchor points for n creatures on a rounded-rectangle ring
    around the hub, evenly spaced by perimeter arc length,
    starting at top-centre and walking clockwise. A racetrack,
    not an ellipse: the perimeter gives every creature the same
    elbow room, so a sprite plus its three label lines never has
    to fight a neighbour the way ellipse sides crowd. The same
    (n, rows, cols) always yields the same ring."""
    x0, y0 = 15, 6
    x1, y1 = max(x0 + 8, cols - 16), max(y0 + 8, rows - 7)
    per = []
    for x in range(x0, x1 + 1):
        per.append((x, y0))
    for y in range(y0 + 1, y1 + 1):
        per.append((x1, y))
    for x in range(x1 - 1, x0 - 1, -1):
        per.append((x, y1))
    for y in range(y1 - 1, y0, -1):
        per.append((x0, y))
    if not per:
        return [(cols // 2, rows // 2)] * n
    start = min(range(len(per)),
                key=lambda i: (abs(per[i][0] - cols // 2)
                               + 4 * abs(per[i][1] - y0)))
    pts = []
    for k in range(n):
        idx = (start + int(k * len(per) / float(max(1, n)))) % len(per)
        pts.append(per[idx])
    return pts


_FORM_GLYPHS = {"rim": "▓", "fill": "░", "tex": "▒",
                "band": "═", "facet": "·"}


def _render_board(board, rows, cols, t):
    """Draw the board into a rows x cols grid of (glyph, style).

    t is seconds since the saver opened (the animation clock).
    Styles are palette keys; _DerivedView maps them to curses."""
    grid = [[(" ", "bg")] * cols for _ in range(rows)]
    prio = [[-1.0] * cols for _ in range(rows)]

    def stamp(y, x, ch, style, w):
        if 0 <= y < rows and 0 <= x < cols and w > prio[y][x]:
            prio[y][x] = w
            grid[y][x] = (ch, style)

    cx, cy = cols // 2, (rows - 1) // 2

    # The membrane: two mote layers adrift on slow phases, far
    # deep and dim, near brighter — parallax depth, no strobe.
    for layer, count, glyph, style, speed in (
            (0, 46, "░", "membrane_far", 0.35),
            (1, 22, "▒", "membrane_near", 0.8)):
        for i in range(count):
            seed = layer * 1000 + i
            x = int((_hash01(seed) * cols + t * speed
                     * (0.5 + _hash01(seed + 7))) % cols)
            y = int((_hash01(seed + 31) * rows
                     + math.sin(t * 0.23 + seed) * 1.2) % rows)
            stamp(y, x, glyph, style, 0.5)
    # The hub's soft glow: a breathing ring of shade.
    glow_r = 0.5 + 0.5 * math.sin(t * 0.8)
    for k in range(28):
        a = k * 2 * math.pi / 28.0
        gx = int(cx + math.cos(a) * 11)
        gy = int(cy + math.sin(a) * 5)
        stamp(gy, gx, "░" if glow_r < 0.7 else "▒",
              "membrane_near", 0.6)

    entries = board["entries"]
    hub = board["hub"]
    anchors = {}
    for e, pos in zip(entries, _ring_positions(len(entries),
                                               rows, cols)):
        anchors[e["name"]] = pos

    def line(x0, y0, x1, y1, glyph, style, w, u0=0.0, u1=1.0):
        dist = max(1.0, math.hypot(x1 - x0, y1 - y0))
        steps = int(dist)
        for s in range(steps + 1):
            u = s / float(steps)
            if u < u0 or u > u1:
                continue
            stamp(int(y0 + (y1 - y0) * u), int(x0 + (x1 - x0) * u),
                  glyph, style, w)

    # Spokes: one per form, dotted at rest, solid when fresh,
    # trimmed at both ends so they touch neither the hub disc nor
    # the form.
    for e in entries:
        ax, ay = anchors[e["name"]]
        fresh = e["stage"] == "fresh"
        line(cx, cy, ax, ay, "-" if fresh else ":",
             "spoke_fresh" if fresh else "spoke", 1.2,
             u0=0.10, u1=0.88)

    # Direct links: thick, in the link hue, tagged at the
    # midpoint, pulses riding. Hub links ride the spoke; a
    # node<->node link chords between the two forms. (The board
    # only carries links from a trusted doc — see _board_entries.)
    for link in board["links"]:
        a_name, b_name = link.get("a"), link.get("b")
        pa = (cx, cy) if a_name == hub else anchors.get(a_name)
        pb = (cx, cy) if b_name == hub else anchors.get(b_name)
        if pa is None or pb is None:
            continue
        line(pa[0], pa[1], pb[0], pb[1], "═", "chord", 2.6)
        line(pa[0], pa[1] + 1, pb[0], pb[1] + 1, "═", "chord", 2.4)
        tag = _link_tag(link)
        tx = int((pa[0] + pb[0]) / 2 - len(tag) / 2.0)
        ty = int((pa[1] + pb[1]) / 2)
        for j, ch in enumerate(tag):
            stamp(ty, tx + j, ch, "chord", 8.6)
        dist = max(1.0, math.hypot(pb[0] - pa[0], pb[1] - pa[1]))
        for k in range(3):
            u = (t * 0.22 + k / 3.0) % 1.0
            stamp(int(pa[1] + (pb[1] - pa[1]) * u),
                  int(pa[0] + (pb[0] - pa[0]) * u),
                  "O", "chord", 4.6)

    # Forms, then their labels (labels outrank everything but the
    # hub, so a name is never lost in the weather).
    for e in entries:
        ax, ay = anchors[e["name"]]
        spec = e["form"]
        tone = _age_tone(spec["hue"], e["age_s"], e["stage"])
        husk = e["stage"] == "silent"
        solid = e["solid"] and not husk
        # Breathing: the outline swells with the node's measured
        # load ratio — activity in the shape, not in a needle.
        m = e["metrics"] or {}
        load = m.get("cpu_load")
        cores = (e["props"] or {}).get("cores") or 1
        ratio = (float(load) / float(cores)) if load is not None \
            else 0.0
        breath = 1.0 + 0.05 * math.sin(
            t * (0.6 + 0.8 * min(ratio, 1.5))) * (0.4 + 0.6 * min(
                ratio, 1.0))
        if husk:
            breath *= 0.82  # the collapsed husk of a silent node
        cells = _form_cells(spec, breath)
        max_y = max((y for _, y in cells), default=3)
        # The shadow first: a soft ellipse the form stands on.
        shadow_y = ay + max_y + 1
        for dx in range(-5, 6):
            stamp(shadow_y, ax + dx, "░", "shadow", 0.8)
        if e["is_self"]:
            # The plinth: a steady double ring of equals under the
            # home form — the graceful "you are here".
            for dx in range(-7, 8):
                stamp(shadow_y, ax + dx, "═", "plinth", 5.2)
                stamp(shadow_y + 1, ax + dx, "═", "plinth", 5.2)
        # Arrival pulse: a ring expanding off the form while the
        # peer's latest word is still young. Keyed to the word's
        # own age, so a quiet peer's form is still and a chatty
        # peer's form rings at gossip's cadence — arrivals, not
        # a redraw timer.
        pulse = e.get("pulse_age_s")
        if pulse is not None and pulse < 2.5 and not husk:
            pr = 1.5 + pulse * 3.4
            for k in range(36):
                a = k * 2 * math.pi / 36.0
                stamp(int(ay + math.sin(a) * pr * 0.52),
                      int(ax + math.cos(a) * pr),
                      "·", "pulse:%s" % tone, 3.0)
        body_style = "form:%s" % tone if solid else \
            "formdim:%s" % tone
        for (x, y), cls in cells.items():
            if not solid and cls not in ("rim", "band"):
                continue  # silhouette/husk: the outline only
            glyph = _FORM_GLYPHS[cls]
            style = "chord" if cls == "band" else body_style
            stamp(ay + y, ax + x, glyph, style, 5.0)
        label_y = shadow_y + (2 if e["is_self"] else 1)
        if e["is_self"]:
            name_line = "THIS NODE · %s · %s" % (
                e["short"], e["stage"].upper())
        else:
            name_line = "%s · %s" % (e["short"],
                                     e["stage"].upper())
        stamp_text(grid, prio, label_y, ax, name_line,
                   "label_self" if e["is_self"] else "label", 8.0)
        hp_style = "hp_hi" if e["hp"] >= 70 else (
            "hp_mid" if e["hp"] >= 40 else "hp_lo")
        hp_line = "HP %s %d" % (_hp_bar(e["hp"]), e["hp"])
        stamp_text(grid, prio, label_y + 1, ax, hp_line, hp_style,
                   8.0)
        line_style = "label_dim"
        if m:
            bits = []
            if m.get("cpu_load") is not None:
                bits.append("cpu %s" % m["cpu_load"])
            if m.get("ram_pct") is not None:
                bits.append("ram %s%%" % m["ram_pct"])
            if m.get("temp_c") is not None:
                bits.append("%sC" % m["temp_c"])
            line_txt = " · ".join(bits)
            if e["age_s"] is not None and e["age_s"] > 20:
                line_txt += " · %ds" % int(e["age_s"])
        elif e["via"]:
            line_txt = "heard via %s" % e["via"]
        elif e["is_self"] and e.get("gossip") \
                and not e["gossip"]["ok"]:
            # Our own gossip trouble is said out loud, on our own
            # screen, in the warning colour (QUEUE N D2).
            line_txt = e["gossip"]["note"]
            line_style = "hp_lo"
        elif not e["solid"]:
            line_txt = "silhouette - no census"
        elif e["is_self"]:
            line_txt = ""
        else:
            line_txt = "no word"
        if line_txt:
            stamp_text(grid, prio, label_y + 2, ax, line_txt,
                       line_style, 8.0)

    # The hub: a raised disc at the centre of the star.
    hub_rows = ("╔═══════╗", "║ SWITCH ║", "╚═══════╝")
    for r, row in enumerate(hub_rows):
        for j, ch in enumerate(row):
            stamp(cy - 1 + r, cx - 4 + j, ch, "hub", 9.0)
    stamp_text(grid, prio, cy + 2, cx, hub, "hub_dim", 9.0)
    return grid


def stamp_text(grid, prio, y, cx, text, style, w):
    """Centre `text` on column cx at row y, at stamp weight w."""
    rows = len(grid)
    cols = len(grid[0]) if rows else 0
    x0 = int(cx - len(text) / 2.0)
    for j, ch in enumerate(text):
        x = x0 + j
        if 0 <= y < rows and 0 <= x < cols and w > prio[y][x]:
            prio[y][x] = w
            grid[y][x] = (ch, style)


# --------------------------------------------------------------------------
# The live view: samplers + gossip + the /fleet doc, on the
# cadences the header promises. Weather rules: nothing here raises
# into the UI; a failed source degrades the board honestly (older
# ages, silhouettes, a footer note), never a traceback.
# --------------------------------------------------------------------------

class _DerivedView:
    def __init__(self, win):
        import curses
        self.win = win
        self.curses = curses
        self.colours = self._init_colours()
        self.t0 = time.time()
        self.frame = 0
        self.prev_cpu = _cpu_times()
        self.prev_t = time.time()
        self.cpu_pct = []
        self.params = None
        self._params_at = 0.0
        self.board = {"entries": [], "links": [], "hub": "seeker7",
                      "doc_age": None, "doc_live": False}
        self._board_at = 0.0
        self.doc = None
        self._doc_stop = False
        self._doc_thread = None
        self.checkin_anchor = self.t0

    # -- palette ---------------------------------------------------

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
            base = {
                1: curses.COLOR_BLUE, 2: curses.COLOR_CYAN,
                3: curses.COLOR_GREEN, 4: curses.COLOR_YELLOW,
                5: curses.COLOR_RED, 6: curses.COLOR_MAGENTA,
                7: curses.COLOR_WHITE, 8: curses.COLOR_CYAN,
                9: curses.COLOR_YELLOW, 10: curses.COLOR_GREEN,
                11: curses.COLOR_RED, 12: curses.COLOR_MAGENTA,
            }
            if curses.COLORS >= 256:
                base.update({
                    1: 24, 2: 31, 3: 46, 4: 220, 5: 196, 6: 141,
                    7: 147, 8: 51, 9: 208, 10: 82, 11: 160, 12: 164,
                    13: 68, 14: 238,
                })
            for num, fg in base.items():
                try:
                    curses.init_pair(num, fg, bg)
                    pairs[num] = curses.color_pair(num)
                except Exception:
                    continue
        except Exception:
            return {}
        return pairs

    def _attr(self, style):
        curses = self.curses
        table = {
            "bg": (0, 0), "membrane_far": (1, curses.A_DIM),
            "membrane_near": (2, curses.A_DIM), "shadow": (14, 0),
            "spoke": (2, curses.A_DIM), "spoke_fresh": (2, 0),
            "chord": (9, curses.A_BOLD), "plinth": (8, curses.A_BOLD),
            "hub": (6, curses.A_BOLD), "hub_dim": (6, curses.A_DIM),
            "label": (7, 0), "label_self": (7, curses.A_BOLD),
            "label_dim": (7, curses.A_DIM),
            "hp_hi": (10, 0), "hp_mid": (4, 0), "hp_lo": (11, 0),
        }
        if style.startswith(("form:", "formdim:", "pulse:")):
            kind, tone = style.split(":", 1)
            num = {"gold": 4, "cyan": 8, "green": 3, "steel": 13,
                   "amber": 9, "ember": 11, "dead": 5}.get(tone, 7)
            extra = 0
            if kind == "formdim" or kind == "pulse":
                extra = curses.A_DIM
            elif tone in ("gold", "dead"):
                extra = curses.A_BOLD
            return self.colours.get(num, 0) | extra
        num, extra = table.get(style, (7, 0))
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

    # -- inputs ------------------------------------------------------

    def _doc_loop(self):
        url, token = _fleet_endpoint()
        if not url:
            return
        while not self._doc_stop:
            doc = _fleet_fetch(url, token, node_name())
            if doc is not None:
                doc["_fetched_at"] = time.time()
                self.doc = doc
            for _ in range(40):
                if self._doc_stop:
                    return
                time.sleep(0.5)

    def start(self):
        self._doc_thread = threading.Thread(target=self._doc_loop,
                                            daemon=True)
        self._doc_thread.start()

    def stop(self):
        self._doc_stop = True

    def _self_snapshot(self, now):
        if self.params is None or now - self._params_at >= 60.0:
            self._params_at = now
            self.params = _shape_params()
        p = self.params
        props = {
            "cores": p["cores"], "ram_gib": p["ram_gib"],
            "discrete_gpu": _discrete_gpu_count() > 0,
            "nic_speed_mbps": p["nic_speed_mbps"],
            "disk_count": p["disk_count"],
        }
        self.checkin_anchor = _LAST_CHECKIN["ok_at"] or max(
            _LAST_UPDATE_POLL["at"], self.t0)
        stage = _CHECKIN_STAGES[_checkin_stage(
            now, _LAST_CHECKIN["ok_at"], self.checkin_anchor,
            _update_interval_seconds())]
        load = _load1()
        metrics = {
            "cpu_load": None if load is None else round(load, 2),
            "ram_pct": _mem_pct(), "disk_pct": _disk_pct(),
            "net_bps": None, "temp_c": _temp_c(),
        }
        return {"name": node_name(), "machine_id": _machine_id(),
                "props": props, "metrics": metrics, "stage": stage,
                "gossip": _gossip_health()}

    def sample(self):
        now = time.time()
        cpu = _cpu_times()
        pct = []
        for (t1, i1), (t0, i0) in zip(cpu, self.prev_cpu):
            total = t1 - t0
            if total > 0:
                pct.append(max(0.0, min(1.0,
                                        1.0 - (i1 - i0) / float(total))))
        if pct:
            self.cpu_pct = pct
        self.prev_cpu = cpu
        self.prev_t = now

    def refresh_board(self):
        now = time.time()
        view = []
        table = _GOSSIP_TABLE
        if table is not None:
            try:
                view = table.view()
            except Exception:
                view = []
        self.board = _board_entries(now, self.doc, view,
                                    self._self_snapshot(now))
        self._board_at = now

    # -- outputs -----------------------------------------------------

    def draw(self, show_key):
        win = self.win
        win.erase()
        height, width = win.getmaxyx()
        self.frame += 1
        t = time.time() - self.t0
        grid = _render_board(self.board, max(1, height - 1), width, t)
        for y, row in enumerate(grid):
            x = 0
            while x < width:
                ch, style = row[x]
                attr = self._attr(style)
                x2 = x + 1
                while x2 < width and row[x2][0] != " " \
                        and self._attr(row[x2][1]) == attr:
                    x2 += 1
                text = "".join(c for c, _ in row[x:x2])
                if text.strip():
                    self._put(y, x, text, attr)
                x = x2
        doc_age = self.board.get("doc_age")
        if self.doc is None:
            src = "gossip only (no relay doc)"
        elif not self.board.get("doc_live"):
            src = "gossip + relay doc STALE %ds (forms decayed)" \
                % int(doc_age or 0)
        else:
            src = "gossip + relay doc %ds old" % int(doc_age or 0)
        self_name = next(
            (e["short"] for e in self.board["entries"]
             if e["is_self"]), "?")
        footer = "L = key, any other key = menu  ·  %s  ·  %d nodes" \
            "  ·  you are %s" \
            % (src, len(self.board["entries"]), self_name)
        self._put(height - 1, 2, footer,
                  self._attr("label_dim"))
        if show_key:
            self._legend(height, width)
        win.refresh()

    def _legend(self, height, width):
        lines = ["KEY — what the forms mean", ""]
        lines.append("Every form is one fleet node, GROWN from what")
        lines.append("it is: SCALE = its RAM, LOBES = its cores,")
        lines.append("HUE = its fastest link, FACETS = a discrete")
        lines.append("GPU, thick BASE = a fabric link, echo ring =")
        lines.append("a second disk. Same machine, same shape, on")
        lines.append("every screen. The form breathes with the")
        lines.append("node's load; a pulse ring is a gossip word")
        lines.append("actually received from that node.")
        lines.append("")
        for e in self.board["entries"]:
            f = e["form"]
            lines.append("  %-6s %-7s %-6s %-6s HP %d%s%s" % (
                e["short"], f["size"], f["hue"],
                "solid" if e["solid"] else "silh.",
                e["hp"], "  <- THIS NODE" if e["is_self"] else "",
                "  (facets)" if f["facet"] else ""))
        lines += [
            "",
            "HP  hit points from real signals: gossip stage,",
            "    temperature, load, memory, disk. Unknown = no",
            "    deduction. A bar in the red is a sick node.",
            "COLOUR  the word's age, graded: full hue while",
            "    fresh, amber past 20 s, ember past 90 s, RED",
            "    when silent — a dead node is a red husk.",
            "STAGE  fresh / stale / partitioned / silent — the",
            "    gossip words, as heard from THIS node.",
            "SILH.  silhouette: known only by gossip — the",
            "    outline is drawn, no hardware is claimed.",
            "LINKS  thin spoke = the switch path; the thick gold",
            "    line is a direct fabric link (DAC), tagged with",
            "    its rate, pulses riding it. Links draw only",
            "    from a relay doc fresh enough to trust.",
            "",
            "[L] hide key — any other key = back to the menu",
        ]
        top = max(0, (height - len(lines)) // 2)
        for i, line in enumerate(lines):
            extra = self.curses.A_BOLD if i == 0 else 0
            self._put(top + i, 2, line[:max(10, width - 4)],
                      self._attr("label") | extra)


def screensaver(win):
    """Run the derived fleet view until a key is pressed: [L]
    toggles the legend overlay; any other key returns to the menu.
    ~5 fps. Entry is intentional — [5] in the menu — or by leaving
    the menu idle; both land here."""
    import curses
    view = _DerivedView(win)
    view.start()
    show_key = False
    last_sample = 0.0
    last_board = 0.0
    win.nodelay(True)
    try:
        while True:
            now = time.time()
            if now - last_sample >= 0.5:
                view.sample()
                last_sample = now
            if now - last_board >= 1.0:
                view.refresh_board()
                last_board = now
            view.draw(show_key)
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
    if os.environ.get("FREETALON_BEACON", "1") != "0":
        threading.Thread(target=beacon_thread, daemon=True).start()
    # Peer gossip runs alongside: it never touches the screen and
    # never raises into it (GOSSIP.md).
    if os.environ.get("FREETALON_GOSSIP", "1") != "0":
        threading.Thread(target=gossip_thread, daemon=True).start()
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
