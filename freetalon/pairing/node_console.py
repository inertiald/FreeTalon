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

CONSOLE_VERSION = "3.22"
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


def gossip_thread():
    """Background peer gossip, alongside the updater and the beacon.
    Weather rules: never raises, never touches the screen. A node
    with no key material yet stays mute and deaf until its next
    report brings the key — there is no unauthenticated mode."""
    global _GOSSIP_TABLE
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
        service.run()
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
        self.params = None      # last probed hardware parameters
        self.spec = None        # the portrait spec (see _shape_spec)
        self._params_at = 0.0
        self._cells_key = None
        self._cells = {}
        self.stage = 0          # check-in degradation stage (0..3)
        self.checkin_anchor = 0.0
        self._created = self.prev_t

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
        # The portrait and the check-in stage, on the sample cadence:
        # hardware is re-probed at most once a minute (it changes at
        # maintenance stops, not between samples) and the portrait is
        # rebuilt only when the parameters actually change; the stage
        # is a pure function of the last landed fleet check-in.
        if self.spec is None or now - self._params_at >= 60.0:
            self._params_at = now
            params = _shape_params()
            if params != self.params:
                self.params = params
                self.spec = _shape_spec(params)
                self._cells_key = None
        self.checkin_anchor = _LAST_CHECKIN["ok_at"] or max(
            _LAST_UPDATE_POLL["at"], self._created)
        self.stage = _checkin_stage(now, _LAST_CHECKIN["ok_at"],
                                    self.checkin_anchor,
                                    _update_interval_seconds())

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
        if self.stage >= 3:
            period *= 4  # dark: the glow slows to a held breath
        pulse = curses.A_BOLD if (self.frame % period) * 2 < period else 0
        # v2: only the footer line is reserved. Every layer spans the
        # whole field and the draw order is the overlap order — rain
        # behind, then CPU streams, then the network lanes, drifters in
        # front — so where streams cross, the later glyph wins the cell.
        field_rows = max(1, height - 1)
        mem = _mem_pct()
        # As check-ins are missed the whole field thins with the
        # portrait: the weather itself wilts, not just the emblem.
        field_factor = (1.0, 1.0, 0.6, 0.35)[self.stage]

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

        # The portrait — this node, drawn by formula from its own
        # hardware (see _shape_spec), centred in the field, wilting
        # in stages as fleet check-ins are missed (see
        # _checkin_stage). The cell map is rebuilt only when spec,
        # stage or size changes; a frame just blits it.
        if self.spec is not None:
            cells_key = (tuple(sorted(self.spec.items())), self.stage,
                         field_rows, width)
            if cells_key != self._cells_key:
                self._cells_key = cells_key
                self._cells = _portrait_cells(self.spec, self.stage,
                                              field_rows, width)
            for (x, y), (glyph, layer) in self._cells.items():
                self._put(y, x, glyph,
                          self._portrait_attr(layer, field, pulse))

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
            if secrets.randbelow(100) < int(
                    (15 + 70 * load) * field_factor):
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

    def _portrait_attr(self, layer, field, pulse):
        curses = self.curses
        if self.stage >= 3:
            return self._attr(5, curses.A_DIM)  # dark: a grey-blue husk
        if layer == 5:      # crown points burn bright
            attr = self._attr(2, curses.A_BOLD)
        elif layer == 4:    # satellites
            attr = self._attr(4)
        elif layer == 0:    # spores sit faint inside the body
            attr = self._attr(5, curses.A_DIM)
        else:               # arms, rings and rim take the field colour
            attr = self._attr(field, pulse if layer >= 3 else 0)
        if self.stage == 1:
            attr |= curses.A_DIM
        elif self.stage == 2 and layer in (1, 2, 3):
            attr = self._attr(2, curses.A_DIM)  # the amber wilt
        return attr

    def _shape_summary(self):
        if self.spec is None:
            return ""
        s = self.spec
        return "%d arms, %d rings, crown x%d" % (
            s["arms"], s["rings"], s["crown"])

    def _checkin_summary(self):
        if not self.checkin_anchor:
            return _CHECKIN_STAGES[self.stage].upper()
        age = max(0, int(time.time() - self.checkin_anchor))
        return "%s, last report %dm%02ds ago" % (
            _CHECKIN_STAGES[self.stage].upper(), age // 60, age % 60)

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
            "SHAPE the centred portrait is THIS node, by formula: arms",
            "      = cores, rings = RAM doublings, twigs = NICs, spur =",
            "      link speed, satellites = disks, crown = GPUs  %s"
            % self._shape_summary(),
            "CHECK the portrait wilts as fleet check-ins are missed:",
            "      fresh, stale, degraded, dark                 %s"
            % self._checkin_summary(),
            "[L] hide key — any other key = back to the menu",
        ]
        top = max(0, (height - len(lines)) // 2)
        for i, line in enumerate(lines):
            extra = self.curses.A_BOLD if i == 0 else 0
            self._put(top + i, 2, line[:max(10, width - 4)],
                      self._attr(4, extra))


# --------------------------------------------------------------------------
# The portrait: this node's hardware drawn by formula (Pat, 2026-12-21).
#
# "The shape is cool — but I can tell it's not truly programmatic and
# system defined — like the different models have similar shapes to
# like models... similar network architectures look similar because."
#
# So the portrait is a pure function of the machine. Every structural
# feature is one measured parameter, mapped by a closed form:
#
#   arms      one hyphal arm per CPU core (past 24 cores the count
#             folds and the arms lengthen instead)
#   rings     one spore ring per doubling of RAM (log2)
#   twigs     one branchlet per network interface
#   spur      arm-tip spur length from the fastest link's speed tier
#   body      the fruiting body's radius grows with sqrt(total disk)
#   satellite one orbiting spore body per extra disk
#   crown     one bright crown point per GPU
#   spores    phyllotaxis fill inside the body (golden angle)
#
# Same parameters in -> same portrait out, on every node, forever; and
# because each feature is a monotone map of one parameter, machines
# that are alike get portraits that are alike BY CONSTRUCTION — the
# way similar network architectures look similar because their
# structure is similar. Nothing is keyed to the node's name.
#
# The math is deliberately cheap: a handful of sqrt/log evaluations
# per parameter set, a bounded point list per portrait, rasterised
# once per (spec, stage, size) and blitted per frame. No simulation.
#
# Missed check-ins wilt the portrait in stages (see _checkin_stage):
# fresh -> stale -> degraded -> dark. Never binary alive/dead.
# --------------------------------------------------------------------------

_SPEED_TIERS_MBPS = (0, 10, 100, 1000, 2500, 10000, 25000, 40000, 100000)
_GOLDEN_ANGLE = 2.399963229728653  # pi * (3 - sqrt(5)), phyllotaxis
_CHECKIN_STAGES = ("fresh", "stale", "degraded", "dark")


def _shape_params():
    """This node's measured hardware, as the portrait's parameters.

    Every value comes from the same probes the fleet report uses
    (per-core jiffies, meminfo, the PCI inventory, sysfs net/block),
    so the portrait and the fleet view can never disagree about what
    the machine IS. A few dozen small file reads; the saver re-probes
    at most once a minute and rebuilds the portrait only when the
    tuple changes."""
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


def _shape_spec(params):
    """The portrait as pure arithmetic on the parameters.

    Closed forms only — see the section header for the map. The spec
    is a small dict of counts and lengths; _portrait_points turns it
    into geometry and _portrait_cells rasterises it."""
    cores = max(1, int(params.get("cores") or 1))
    ram = max(0.25, float(params.get("ram_gib") or 0.25))
    gpus = max(0, int(params.get("gpu_count") or 0))
    nics = max(0, int(params.get("nic_count") or 0))
    speed = max(0, int(params.get("nic_speed_mbps") or 0))
    disks = max(1, int(params.get("disk_count") or 1))
    disk_gib = max(0, int(params.get("disk_gib") or 0))
    tier = 0
    for i, floor_mbps in enumerate(_SPEED_TIERS_MBPS):
        if speed >= floor_mbps:
            tier = i
    arm_len = 5.0
    if cores > 24:
        arm_len += 1.5 * math.log2(cores / 24.0)
    return {
        "arms": min(cores, 24),
        "arm_len": arm_len,
        "rings": max(1, min(7, 1 + int(math.floor(math.log2(ram))))),
        "ring_step": 1.6,
        "branches": min(nics, 6),
        "spur": 0.8 * tier,
        "body_r": max(1.5, min(6.0, 1.0 + math.sqrt(disk_gib) / 6.0)),
        "satellites": disks - 1,
        "crown": gpus,
    }


def _shape_distance(a, b):
    """Distance between two portrait specs, in feature units: one
    point per arm/ring/twig/satellite/crown point of difference, spur
    and arm length at face value, body radius at half weight (it is a
    sqrt scale). Parameter-near machines score near; that is the
    similarity the portrait promises, made measurable."""
    return (
        abs(a["arms"] - b["arms"])
        + abs(a["rings"] - b["rings"])
        + abs(a["branches"] - b["branches"])
        + abs(a["satellites"] - b["satellites"])
        + abs(a["crown"] - b["crown"])
        + abs(a["spur"] - b["spur"])
        + abs(a["arm_len"] - b["arm_len"])
        + 0.5 * abs(a["body_r"] - b["body_r"])
    )


def _portrait_points(spec):
    """The portrait's geometry: a list of (x, y, glyph, layer, tag)
    in screen coordinates (y down, origin at the portrait's centre).
    Layers draw over lower layers in the same cell. Pure function of
    the spec; the counts are bounded by the spec's own caps, so the
    list stays under ~1200 points for any real machine."""
    pts = []
    body_r = spec["body_r"]
    # Spores: phyllotaxis fill inside the body — r grows as sqrt(k)
    # so the density is uniform, theta steps by the golden angle so
    # no two spokes align. The oldest trick in the plant kingdom.
    n_spores = int(6 * body_r)
    for k in range(n_spores):
        r = body_r * math.sqrt((k + 0.5) / float(n_spores))
        theta = k * _GOLDEN_ANGLE
        pts.append((r * math.cos(theta), r * math.sin(theta),
                    ".", 0, ("spore", k)))
    # Spore rings: one per doubling of RAM.
    for i in range(1, spec["rings"] + 1):
        r = body_r + i * spec["ring_step"]
        n = max(12, int(2 * math.pi * r / 0.9))
        for j in range(n):
            theta = j * 2 * math.pi / n + i * 0.13
            pts.append((r * math.cos(theta), r * math.sin(theta),
                        ":", 1, ("ring", i)))
    # Hyphal arms: one per core, evenly spaced.
    arms = spec["arms"]
    reach = body_r + spec["arm_len"]
    for k in range(arms):
        theta = k * 2 * math.pi / arms
        dx, dy = math.cos(theta), math.sin(theta)
        steps = int((reach - body_r * 0.35) / 0.75)
        for s in range(steps + 1):
            r = body_r * 0.35 + s * 0.75
            tip = s == steps
            pts.append((r * dx, r * dy, "#" if tip else "*",
                        2, ("arm", k)))
        # Spur: the arm reaches past its tip by the link-speed tier.
        spur_steps = int(spec["spur"] / 0.75)
        for s in range(1, spur_steps + 1):
            r = reach + s * 0.75
            pts.append((r * dx, r * dy, "+", 2, ("arm", k)))
        # Branchlets: one fork per network interface, alternating
        # sides as they climb the arm.
        for b in range(spec["branches"]):
            base_r = body_r + spec["arm_len"] * (0.3 + 0.18 * b)
            side = 1 if (b + k) % 2 == 0 else -1
            bt = theta + side * 0.55
            for s in range(1, 3):
                r = base_r + s * 0.55
                pts.append((r * math.cos(bt), r * math.sin(bt),
                            "'", 2, ("branch", k)))
    # The body's rim.
    n = max(10, int(2 * math.pi * body_r / 0.7))
    for j in range(n):
        theta = j * 2 * math.pi / n
        pts.append((body_r * math.cos(theta), body_r * math.sin(theta),
                    "o", 3, ("rim",)))
    # Satellites: one spore body per extra disk, on golden-angle
    # bearings at the orbit just outside the outermost ring.
    orbit = body_r + spec["rings"] * spec["ring_step"] + 2.0
    for s in range(spec["satellites"]):
        theta = s * _GOLDEN_ANGLE + 0.7
        cx, cy = orbit * math.cos(theta), orbit * math.sin(theta)
        for j in range(8):
            a = j * math.pi / 4
            pts.append((cx + 1.05 * math.cos(a), cy + 1.05 * math.sin(a),
                        "o", 4, ("sat", s)))
        pts.append((cx, cy, "*", 4, ("sat", s)))
    # Crown: one bright point per GPU, spread over the top arc.
    for g in range(spec["crown"]):
        frac = (g + 1) / float(spec["crown"] + 1)
        theta = -math.pi + frac * math.pi
        r = body_r + 1.3
        pts.append((r * math.cos(theta), r * math.sin(theta),
                    "@", 5, ("crown", g)))
    return pts


def _stage_keeps(tag, r, stage, body_r):
    """Whether a portrait point survives at a degradation stage.
    Stage 1 (stale) keeps everything — the wilt there is light and
    posture. Stage 2 (degraded) sheds spores and crown and fractures:
    every third arm is dropped, deterministically, by arm index.
    Stage 3 (dark) is the husk: the body's rim and nothing else."""
    if stage <= 1:
        return True
    kind = tag[0]
    if kind == "spore":
        return False
    if stage == 2:
        if kind == "crown":
            return False
        if kind == "arm" and tag[1] % 3 == 2:
            return False
        return True
    return kind == "rim" and r <= body_r + 1.0


def _portrait_cells(spec, stage, rows, cols):
    """Rasterise the portrait to {(x, y): (glyph, layer)} for a
    rows x cols field, centred. Character cells are about twice as
    tall as wide, so x is drawn at double scale to keep the portrait
    round. Stage >= 2 also droops: points outside the body sink,
    further the further out they reach — a wilt, in one line of
    arithmetic. Pure function of (spec, stage, rows, cols); the saver
    caches it and blits the dict per frame."""
    raw = _portrait_points(spec)
    if not raw:
        return {}
    # The fit is a property of the machine, not of the stage: the
    # bounds come from the WHOLE portrait, so a wilting stage sheds
    # substance inside the same frame — it never rescales the frame.
    maxx = max(0.5, max(abs(p[0]) for p in raw))
    maxy = max(0.5, max(abs(p[1]) for p in raw))
    pts = []
    body_r = spec["body_r"]
    for x, y, glyph, layer, tag in raw:
        r = math.hypot(x, y)
        if not _stage_keeps(tag, r, stage, body_r):
            continue
        if stage >= 2:
            sink = (stage - 1) * 0.30 * max(0.0, r - body_r)
            y += sink if y >= 0 else sink * 0.35
        if stage == 1:
            x, y = x * 0.94, y * 0.94
        pts.append((x, y, glyph, layer))
    if not pts:
        return {}
    scale = min((rows - 1) / (2.0 * maxy), (cols - 4) / (4.0 * maxx))
    scale = max(0.02, scale)
    cx, cy = cols // 2, rows // 2
    cells = {}
    for x, y, glyph, layer in pts:
        cell = (cx + int(round(2 * scale * x)), cy + int(round(scale * y)))
        if 0 <= cell[0] < cols and 0 <= cell[1] < rows:
            if cell not in cells or cells[cell][1] <= layer:
                cells[cell] = (glyph, layer)
    return cells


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

def screensaver(win):
    """Run the ambient display until a key is pressed: [L] toggles the
    legend overlay; any other key returns to the menu. ~5 fps.
    Entry is intentional — [5] in the menu — or by leaving the menu
    idle; both land here."""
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
