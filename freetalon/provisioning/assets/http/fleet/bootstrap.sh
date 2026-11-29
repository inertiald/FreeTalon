#!/bin/bash
# FreeTalon M6 — one-time bootstrap of the fleet update channel onto a
# node that joined before the channel existed (DESIGN.md §13).
#
# Why this exists: the update channel is carried by the node console,
# but a console built before the channel has no updater and no remote
# root path exists by design (the fleet SSH account is unprivileged,
# sudo is password-locked). The one remaining door is the same one the
# erase pre-wipe uses: a human boots the provisioning stick, opens the
# installer's shell, and runs this script as root. It installs exactly
# three files into the installed system — the channel-carrying console,
# its rollback script, and the fleet public key — and nothing else.
# From the next boot on, the node updates itself through the channel.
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
