#!/bin/bash
# FreeTalon M6 — first-boot worker for a freshly installed node.
# Triggered by cloud-init (firstboot/user-data) on the installed system's
# first boot; safe to re-run by hand. Idempotent. Never blocks forever and
# never fails the boot: every optional step logs and defers instead.
#
# Duties (DESIGN.md §5):
#   1. Name the node from the MAC -> name map (nodes.yaml on seeker7).
#   2. Ensure /etc/freetalon/mode exists (default: compute).
#   3. Ensure pairing state exists so the console can show a code.
#   4. Add the node user to the kvm group so it can use /dev/kvm
#      natively (nodes have no sudo by design).
#   5. Best-effort Docker + QEMU/OVMF + Tailscale install via seeker7
#      (proxy/payload);
#      on the isolated segment these usually DEFER to pairing time.
#   6. Install + enable the node self-recovery pack (R1): sysctl
#      drop-in fetched + applied, boot-confirm timer installed +
#      enabled, watchdog drop-in ONLY where a watchdog device
#      exists (nodes #1/#3 have none -- no watchdog layer claimed),
#      and the polkit rule that lets the node account reboot /
#      power off its own node without an interactive prompt
#      (remote recovery over SSH -- Pat, 2026-12-01).
#   7. Grow the root LV to the fleet sizing standard (the VG
#      minus a 10 GiB reserve) and resize the filesystem online.
#   8. Enable the node console; drop the done-marker.
set -u
exec >>/var/log/freetalon-firstboot.log 2>&1
echo "=== firstboot $(date -Is) ==="

BASE="http://10.40.0.1"
FT_ETC=/etc/freetalon
FT_LIB=/usr/local/lib/freetalon
FT_VAR=/var/lib/freetalon
mkdir -p "$FT_ETC" "$FT_VAR"

# --- 1. Hostname from the MAC map -------------------------------------------
# Primary NIC preference (fixed 2026-11-26): (1) the interface carrying
# the default route, (2) the onboard wired NIC, (3) any ethernet. The old
# "first en* in glob order" pick chose node #1's first 100G fabric port
# (enp1s0f0np0 sorts before the onboard enp89s0), so the node registered
# — and took its fallback name — from its fabric MAC instead of the
# provisioning NIC's MAC (<node-1-provisioning-mac>).
MAC=""
ROUTE_IF=$(ip -4 route show default 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="dev") {print $(i+1); exit}}')
if [ -n "${ROUTE_IF:-}" ]; then
  # Management-scoped (2026-11-28): a default route over a 100G fabric
  # port (drivers ice / mlx5_core) must not make that port the node's
  # identity -- fabric is reserved for the static ring config. Only
  # management-class interfaces (onboard gigabit, USB adapters) may
  # anchor the recorded MAC.
  ROUTE_DRV=$(basename "$(readlink "/sys/class/net/$ROUTE_IF/device/driver" 2>/dev/null)" 2>/dev/null || true)
  case "$ROUTE_DRV" in
    ice|mlx5_core)
      echo "default route is on fabric ($ROUTE_IF, driver $ROUTE_DRV); ignoring it for identity"
      ;;
    *)
      m=$(cat "/sys/class/net/$ROUTE_IF/address" 2>/dev/null || true)
      if [ -n "$m" ] && [ "$m" != "00:00:00:00:00:00" ]; then MAC="$m"; fi
      ;;
  esac
fi
if [ -z "$MAC" ]; then
  for n in /sys/class/net/enp*s0 /sys/class/net/eth* /sys/class/net/en*; do
    [ -e "$n" ] || continue
    case "$n" in */enp*f*) continue ;; esac  # fabric functions are not the onboard NIC
    m=$(cat "$n/address" 2>/dev/null || true)
    if [ -n "$m" ] && [ "$m" != "00:00:00:00:00:00" ]; then MAC="$m"; break; fi
  done
fi
if [ -z "$MAC" ]; then
  for n in /sys/class/net/en* /sys/class/net/eth*; do
    [ -e "$n" ] || continue
    m=$(cat "$n/address" 2>/dev/null || true)
    if [ -n "$m" ] && [ "$m" != "00:00:00:00:00:00" ]; then MAC="$m"; break; fi
  done
fi
echo "primary MAC: ${MAC:-unknown}"

NAME=""
MODE_FROM_MAP=""
if [ -n "$MAC" ] && curl -fsS --max-time 10 "$BASE/firstboot/nodes.yaml" -o /tmp/nodes.yaml; then
  # Minimal YAML scrape: find the block whose mac matches, read name/mode.
  # nodes.yaml is our own flat format; no YAML library on a bare node.
  read -r NAME MODE_FROM_MAP <<EOF
$(awk -v mac="$(echo "$MAC" | tr 'A-F' 'a-f')" '
  BEGIN { IGNORECASE=1 }
  /mac:/   { inblk = (index(tolower($0), mac) > 0) }
  inblk && /name:/ { n = $2 }
  inblk && /mode:/ { m = $2; print n, m; exit }
' /tmp/nodes.yaml)
EOF
fi

if [ -n "${NAME:-}" ]; then
  echo "map match: name=$NAME mode=${MODE_FROM_MAP:-compute}"
else
  suffix=$(echo "${MAC:-0000}" | tr -d ':' | tail -c 5)
  NAME="freetalon-$suffix"
  echo "no map match; fallback name=$NAME (add this MAC to nodes.yaml)"
fi
hostnamectl set-hostname "$NAME" 2>/dev/null || echo "$NAME" > /etc/hostname
grep -q "$NAME" /etc/hosts || echo "127.0.1.1 $NAME" >> /etc/hosts
echo "$NAME" > "$FT_ETC/node-name"
[ -n "$MAC" ] && echo "$MAC" > "$FT_ETC/node-mac"

# --- 2. Mode flag -------------------------------------------------------------
if [ ! -f "$FT_ETC/mode" ]; then
  echo "${MODE_FROM_MAP:-compute}" > "$FT_ETC/mode"
  echo "mode initialised: $(cat "$FT_ETC/mode")"
fi

# --- 3. Pairing state ---------------------------------------------------------
python3 "$FT_LIB/node_console.py" --ensure-state || \
  echo "pairing state: deferred (console will generate on first launch)"

# --- 4. KVM access for the node user ------------------------------------------
# /dev/kvm exists on nodes but is group-kvm only, and nodes have no sudo
# by design, so without this the node user cannot host the QEMU proof
# rig natively (node-product defect #2, 2026-11-28). Idempotent.
if getent group kvm >/dev/null && id node >/dev/null 2>&1; then
  usermod -aG kvm node && echo "node user added to kvm group" \
    || echo "kvm group add failed; deferred"
else
  echo "kvm group or node user missing; kvm access deferred"
fi

# --- 5. Auxiliary installs (best effort; defer, never block) ------------------
# The provisioning segment is unrouted (DESIGN.md §4): packages come from
# seeker7's apt proxy (apt-cacher-ng on 10.40.0.1:3142) or not at all.
# If the proxy is not up yet, log the deferral — pairing time is the latest
# these land, over the tailnet, once the node has joined.
APT_PROXY="http://10.40.0.1:3142"
if curl -fsS --max-time 5 -o /dev/null "http://10.40.0.1:3142/" 2>/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o Acquire::http::Proxy="$APT_PROXY" update -qq \
    && apt-get -o Acquire::http::Proxy="$APT_PROXY" install -y -qq docker.io qemu-system-x86 ovmf \
    && systemctl enable --now docker \
    && echo "docker+qemu/ovmf installed via proxy" \
    || echo "docker/qemu install failed via proxy; deferred"
else
  echo "apt proxy not reachable; docker/tailscale installs deferred to pairing"
fi
# Tailscale is delivered as part of the pairing bundle (its auth key is a
# credential, so it cannot exist before pairing — DESIGN.md §6).

# --- 6. Node self-recovery pack (R1 install/enable) ---------------------------
# Assets are the provisioning console assets, rendered byte-for-byte
# from freetalon.recovery (pack / boot_confirm) and pinned by tests;
# the install plan (asset -> target, sysctl apply, timer enable) is
# freetalon.recovery.install. Every step logs and defers on failure,
# like the rest of firstboot: a missing provisioning server must
# never fail the boot. Live enablement on already-joined nodes rides
# the signed-bundle path, not this script.
install_recovery_asset() {  # ASSET DEST MODE
  if curl -fsS --max-time 10 "$BASE/console/$1" -o /tmp/freetalon-recovery-asset; then
    mkdir -p "$(dirname "$2")"
    install -m "$3" /tmp/freetalon-recovery-asset "$2" \
      && echo "recovery pack: installed $2" \
      || echo "recovery pack: install failed for $2; deferred"
  else
    echo "recovery pack: cannot fetch $1; deferred"
  fi
}
install_recovery_asset 60-freetalon-recovery.conf /etc/sysctl.d/60-freetalon-recovery.conf 0644
if [ -f /etc/sysctl.d/60-freetalon-recovery.conf ]; then
  sysctl -p /etc/sysctl.d/60-freetalon-recovery.conf \
    && echo "recovery pack: sysctls applied" \
    || echo "recovery pack: sysctl apply failed; systemd-sysctl applies it at boot"
fi
# Watchdog drop-in ONLY where a watchdog device exists. Live fleet
# fact: nodes #1/#3 report NO /dev/watchdog* -- on such a node this
# layer does not exist and must not be installed or claimed.
if ls /dev/watchdog* >/dev/null 2>&1; then
  install_recovery_asset 60-freetalon-watchdog.conf /etc/systemd/system.conf.d/60-freetalon-watchdog.conf 0644
else
  echo "recovery pack: no /dev/watchdog* on this node; RuntimeWatchdogSec layer NOT installed (no watchdog layer exists here)"
fi
install_recovery_asset freetalon-boot-confirm.service /etc/systemd/system/freetalon-boot-confirm.service 0644
install_recovery_asset freetalon-boot-confirm.timer /etc/systemd/system/freetalon-boot-confirm.timer 0644
if [ -f /etc/systemd/system/freetalon-boot-confirm.timer ]; then
  systemctl daemon-reload 2>/dev/null || true
  systemctl enable freetalon-boot-confirm.timer \
    && echo "recovery pack: freetalon-boot-confirm.timer enabled" \
    || echo "recovery pack: timer enable failed; deferred"
fi
# Polkit rule: the node account may reboot / power off its own node
# non-interactively, so a remote operator can recover the node over
# SSH (stock policy demands an interactive prompt an SSH session
# cannot answer). polkitd picks up rules.d changes on its own --
# there is no enable step to forget.
install_recovery_asset 49-freetalon-reboot.rules /etc/polkit-1/rules.d/49-freetalon-reboot.rules 0644
# Recovery checklist: the pack's join/verify record for this node.
# The asset is the pack render for the no-watchdog fleet shape (see
# freetalon.recovery.pack.render_checklist); it is a record, not a
# config -- nothing reads it at runtime, it proves what was installed.
install_recovery_asset recovery-checklist.json /etc/freetalon/recovery-checklist.json 0644

# --- 7. Root LV grow (fleet sizing standard) -----------------------------------
# The root LV spans its VG minus a 10 GiB reserve. The autoinstall
# default leaves a 100 GiB LV on a 1 TB disk with the rest of the VG
# unallocated; the first three nodes were grown by hand and the step
# lived nowhere in the automation. Idempotent, online, never
# shrinks, and — like every step here — logs and defers instead of
# failing the boot. A node that misses this (imaged before it
# existed) is grown later by the console's grow-root flag instead.
grow_root_lv() {
  local src fstype lv_size vg_name vg_size target
  src=$(findmnt -no SOURCE / 2>/dev/null || true)
  fstype=$(findmnt -no FSTYPE / 2>/dev/null || true)
  case "$src" in
    /dev/mapper/*) ;;
    *) echo "grow-root: root is not on LVM (${src:-unknown}); skipping"; return 0 ;;
  esac
  lv_size=$(lvs --noheadings --units B --nosuffix -o lv_size "$src" 2>/dev/null | tr -d ' ' || true)
  vg_name=$(lvs --noheadings -o vg_name "$src" 2>/dev/null | tr -d ' ' || true)
  if [ -z "${lv_size:-}" ] || [ -z "${vg_name:-}" ]; then
    echo "grow-root: cannot read LV/VG identity; deferred"
    return 0
  fi
  vg_size=$(vgs --noheadings --units B --nosuffix -o vg_size "$vg_name" 2>/dev/null | tr -d ' ' || true)
  if [ -z "${vg_size:-}" ]; then
    echo "grow-root: cannot read VG size; deferred"
    return 0
  fi
  target=$((vg_size - 10737418240))
  if [ "$lv_size" -ge $((target - 536870912)) ]; then
    echo "grow-root: root LV already at the standard size (lv=$lv_size target=$target)"
    return 0
  fi
  case "$fstype" in
    ext2|ext3|ext4|xfs) ;;
    *) echo "grow-root: unsupported root filesystem ${fstype:-unknown}; skipping"; return 0 ;;
  esac
  echo "grow-root: growing $src from $lv_size to $target (VG $vg_name is $vg_size, reserve 10 GiB)"
  lvextend --size "${target}B" "$src" \
    || { echo "grow-root: lvextend failed; deferred"; return 0; }
  if [ "$fstype" = "xfs" ]; then
    xfs_growfs / || { echo "grow-root: xfs_growfs failed; deferred"; return 0; }
  else
    resize2fs "$src" || { echo "grow-root: resize2fs failed; deferred"; return 0; }
  fi
  echo "grow-root: done; root filesystem total is now $(df -B1 / | awk 'NR==2 {print $2}') bytes"
}
grow_root_lv

# --- 8. Console on, marker down ------------------------------------------------
systemctl enable freetalon-node-console.service 2>/dev/null || true
touch "$FT_VAR/firstboot.done"
echo "=== firstboot complete $(date -Is) ==="
