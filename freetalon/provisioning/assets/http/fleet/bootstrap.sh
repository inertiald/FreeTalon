#!/bin/bash
# FreeTalon M6 — one-time bootstrap of the fleet update channel onto a
# node that joined before the channel existed (DESIGN.md §13).
#
# Why this exists: the update channel is carried by the node console,
# but a console built before the channel has no updater and no remote
# root path exists by design (the fleet SSH account is unprivileged,
# sudo is password-locked). The one remaining door is the same one the
# erase pre-wipe uses: a human boots the provisioning stick, opens the
# installer's shell, and runs this script as root. It installs the
# channel files into the installed system — the channel-carrying
# console, its rollback script, and the fleet public key — plus the
# node self-recovery pack (R1 install/enable: sysctl drop-in,
# boot-confirm service + timer enabled offline, watchdog drop-in
# only where a watchdog device exists, polkit reboot rule). From
# the next boot on, the node updates itself through the channel.
#
#   curl -fsS http://10.50.0.1/fleet/bootstrap.sh | bash
#
# TARGET_ROOT overrides the target root (sandbox). BASE overrides the
# payload base URL. The script prints a recon block (netplan contents,
# console checksum) — photograph it for the control side before
# rebooting.
set -u

BASE="${FREETALON_BOOTSTRAP_BASE:-http://10.50.0.1}"
LIB_REL="usr/local/lib/freetalon"
ETC_REL="etc/freetalon"

fail() { echo "BOOTSTRAP FAILED: $1" >&2; exit 1; }

# --- find the installed system ----------------------------------------------
T="${TARGET_ROOT:-}"
if [ -z "$T" ]; then
  if [ -d "/target/$LIB_REL" ]; then
    T="/target"
  else
    vgchange -ay >/dev/null 2>&1 || true
    LV=""
    for cand in /dev/mapper/ubuntu--vg-ubuntu--lv /dev/mapper/*ubuntu*lv*; do
      [ -b "$cand" ] && { LV="$cand"; break; }
    done
    [ -n "$LV" ] || fail "cannot find the installed system's root volume"
    T="/mnt/freetalon-target"
    mkdir -p "$T"
    mount "$LV" "$T" 2>/dev/null || fail "cannot mount $LV at $T"
  fi
fi
[ -d "$T/$LIB_REL" ] || fail "$T does not look like an installed node (no $LIB_REL)"
echo "target root: $T"

# --- recon (photograph this) --------------------------------------------------
RECON="$T/var/lib/freetalon/bootstrap-recon.txt"
mkdir -p "$T/var/lib/freetalon"
{
  echo "=== bootstrap recon $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
  echo "--- netplan files ---"
  ls -la "$T/etc/netplan/" 2>&1
  for f in "$T/etc/netplan/"*.yaml; do
    [ -e "$f" ] || continue
    echo "--- $f ---"
    cat "$f"
  done
  echo "--- console before ---"
  md5sum "$T/$LIB_REL/node_console.py" 2>&1
  echo "--- /etc/freetalon ---"
  ls -la "$T/$ETC_REL/" 2>&1
} | tee "$RECON"

# --- install the three files --------------------------------------------------
fetch() {  # fetch URL DEST MODE
  local url="$1" dest="$2" mode="$3" tmp
  tmp="$(mktemp)"
  curl -fsS --max-time 30 "$url" -o "$tmp" || { rm -f "$tmp"; fail "cannot fetch $url"; }
  [ -s "$tmp" ] || { rm -f "$tmp"; fail "empty download: $url"; }
  mkdir -p "$(dirname "$dest")"
  cp "$tmp" "$dest.freetalon-tmp" && chmod "$mode" "$dest.freetalon-tmp" \
    && mv "$dest.freetalon-tmp" "$dest" || { rm -f "$tmp"; fail "cannot install $dest"; }
  rm -f "$tmp"
  echo "installed: $dest"
}

if [ -f "$T/$LIB_REL/node_console.py" ] && [ ! -f "$T/$LIB_REL/node_console.py.pre-channel" ]; then
  cp -a "$T/$LIB_REL/node_console.py" "$T/$LIB_REL/node_console.py.pre-channel"
  echo "previous console kept as node_console.py.pre-channel"
fi

fetch "$BASE/console/node_console.py"    "$T/$LIB_REL/node_console.py"    0755
fetch "$BASE/console/update-rollback.sh" "$T/$LIB_REL/update-rollback.sh" 0755
fetch "$BASE/fleet/fleet-pubkey"         "$T/$ETC_REL/fleet-pubkey"       0644

# --- install the node self-recovery pack (R1 install/enable) -----------------
# Same assets firstboot installs on a fresh node; the install plan is
# freetalon.recovery.install. The sysctl drop-in cannot be APPLIED
# from the installer (its kernel is not the node's kernel): it takes
# effect on the next boot via systemd-sysctl, and this script says so
# instead of pretending otherwise. The timer is enabled offline, the
# way systemctl enable does it: a symlink in timers.target.wants.
# The watchdog drop-in lands ONLY when a watchdog device exists on
# this hardware (the installer runs on the node itself, so /dev here
# is the node's /dev); nodes #1/#3 have none -- no watchdog layer is
# installed or claimed there.
fetch "$BASE/console/60-freetalon-recovery.conf"    "$T/etc/sysctl.d/60-freetalon-recovery.conf"             0644
if ls /dev/watchdog* >/dev/null 2>&1; then
  fetch "$BASE/console/60-freetalon-watchdog.conf"  "$T/etc/systemd/system.conf.d/60-freetalon-watchdog.conf" 0644
else
  echo "recovery pack: no /dev/watchdog* on this node; watchdog drop-in NOT installed (no watchdog layer exists here)"
fi
fetch "$BASE/console/freetalon-boot-confirm.service" "$T/etc/systemd/system/freetalon-boot-confirm.service"  0644
fetch "$BASE/console/freetalon-boot-confirm.timer"   "$T/etc/systemd/system/freetalon-boot-confirm.timer"    0644
# Polkit rule: the node account may reboot / power off its own node
# without an interactive prompt (remote recovery over SSH; polkitd
# reads rules.d at every evaluation, so installation is the whole
# step — Pat, 2026-12-01).
fetch "$BASE/console/49-freetalon-reboot.rules"      "$T/etc/polkit-1/rules.d/49-freetalon-reboot.rules"      0644
fetch "$BASE/console/recovery-checklist.json"        "$T/etc/freetalon/recovery-checklist.json"              0644
mkdir -p "$T/etc/systemd/system/timers.target.wants"
ln -sf /etc/systemd/system/freetalon-boot-confirm.timer "$T/etc/systemd/system/timers.target.wants/freetalon-boot-confirm.timer" \
  && echo "recovery pack: freetalon-boot-confirm.timer enabled (offline symlink); sysctls apply on next boot via systemd-sysctl"

# --- root-channel provisioning parity (Slice 4, 2026-12-30) -------------------
# Same parity plan firstboot executes (freetalon.recovery.parity),
# against the target root. Leg 1 (NTP): the timesyncd drop-in is
# installed for every node; this script runs on the installer
# kernel, so it does NOT restart the node timesyncd service -- the
# drop-in takes effect when systemd-timesyncd starts on the node
# next boot, and this script says so. Leg 2 (pool-rpc): the
# per-node rendered system unit lands ONLY on the named pool nodes
# (node-name in the target root) and ONLY when the rpc binary is
# already staged in the target; it is enabled offline via the
# multi-user.target.wants symlink, the way systemctl enable does it.
fetch "$BASE/console/freetalon-fleet.conf" "$T/etc/systemd/timesyncd.conf.d/freetalon-fleet.conf" 0644
echo "parity: timesyncd drop-in installed; systemd-timesyncd reads it at service start on next boot"
NODE_NAME="$(cat "$T/$ETC_REL/node-name" 2>/dev/null || true)"
case "$NODE_NAME" in
  9c00|9c2c)
    if [ -x "$T/home/node/rpc-stage/ggml-rpc-server" ]; then
      # Per-node rendered assets (Slice 2 render, pinned byte-for-byte):
      # freetalon-pool-rpc.9c00.service / freetalon-pool-rpc.9c2c.service
      fetch "$BASE/console/freetalon-pool-rpc.$NODE_NAME.service" "$T/etc/systemd/system/freetalon-pool-rpc.service" 0644
      mkdir -p "$T/etc/systemd/system/multi-user.target.wants"
      ln -sf /etc/systemd/system/freetalon-pool-rpc.service "$T/etc/systemd/system/multi-user.target.wants/freetalon-pool-rpc.service" \
        && echo "parity: freetalon-pool-rpc.service enabled (offline symlink) for pool node $NODE_NAME"
    else
      echo "parity: $NODE_NAME is a named pool node but rpc-stage binary not staged in target; pool-rpc unit NOT installed"
    fi
    ;;
  *)
    echo "parity: not a named pool node (9c00/9c2c only); no pool-rpc unit installed"
    ;;
esac

# --- prove the installed console runs -----------------------------------------
VERSION="$(FREETALON_ETC="$(mktemp -d)" FREETALON_VAR="$(mktemp -d)" FREETALON_APPLY=0 \
  python3 "$T/$LIB_REL/node_console.py" --version 2>/dev/null)" \
  || fail "the installed console does not run"
echo "installed console reports version: $VERSION"
md5sum "$T/$LIB_REL/node_console.py"

sync
echo ""
echo "BOOTSTRAP COMPLETE. Remove the USB stick and reboot the node."
echo "On boot, the console will check in with the control side and pick"
echo "up its first signed update bundle on its own."
