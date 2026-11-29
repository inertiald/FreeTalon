#!/bin/bash
# FreeTalon M6 — fleet update rollback (DESIGN.md §13).
#
# Armed by the node console's updater (systemd-run, 90s) before it
# swaps in a signed bundle. If the new console confirms its apply at
# startup, it deletes pending.json and this script is a no-op. If
# pending.json is still there when the timer fires, the new build did
# not come back clean: restore every file the bundle touched from the
# backups the updater kept, restart the console service, and leave a
# rolled-back.json marker the console reports to the control side.
#
# Honours FREETALON_VAR / FREETALON_ROOT_PREFIX for sandbox runs; with
# either set, no systemctl/netplan action is taken (the sandbox harness
# inspects files + the marker instead).
set -u

FT_VAR="${FREETALON_VAR:-/var/lib/freetalon}"
PREFIX="${FREETALON_ROOT_PREFIX:-}"
UPDATES="$FT_VAR/updates"
PENDING="$UPDATES/pending.json"
LOG="$UPDATES/update.log"
SANDBOXED=0
if [ -n "${FREETALON_VAR:-}" ] || [ -n "$PREFIX" ]; then SANDBOXED=1; fi

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) rollback: $1" >> "$LOG" 2>/dev/null || true; }

[ -f "$PENDING" ] || exit 0

# Parse pending.json into shell-friendly lines with python3 (present
# on every node; no jq on a bare install):
#   line 1: VERSION<TAB>BACKUP_DIR
#   rest:   EXISTED(0|1)<TAB>TARGET_PATH
PARSED="$(python3 - "$PENDING" <<'PYEOF'
import json, sys
with open(sys.argv[1]) as fh:
    pending = json.load(fh)
print("%s\t%s" % (pending.get("version"), pending.get("backup_dir")))
for entry in pending.get("files", []):
    print("%d\t%s" % (1 if entry.get("existed") else 0, entry.get("path")))
PYEOF
)" || { log "pending.json unparseable; leaving it in place"; exit 1; }

VERSION="$(echo "$PARSED" | head -n 1 | cut -f 1)"
BACKUP_DIR="$(echo "$PARSED" | head -n 1 | cut -f 2)"
[ -n "$BACKUP_DIR" ] || { log "pending.json names no backup dir"; exit 1; }

NETPLAN_TOUCHED=0
echo "$PARSED" | tail -n +2 | while IFS="$(printf '\t')" read -r existed target; do
  [ -n "$target" ] || continue
  live="$PREFIX$target"
  case "$target" in
    /etc/netplan/*) NETPLAN_TOUCHED=1 ;;
  esac
  if [ "$existed" = "1" ]; then
    mirror="$BACKUP_DIR${target}"
    if [ -f "$mirror" ]; then
      mkdir -p "$(dirname "$live")"
      cp -a "$mirror" "$live.freetalon-tmp" && mv "$live.freetalon-tmp" "$live"
      log "restored $target"
    else
      log "backup missing for $target; cannot restore"
    fi
  else
    rm -f "$live"
    log "removed $target (did not exist before the bundle)"
  fi
done

if [ "$SANDBOXED" = "0" ]; then
  # The while loop above runs in a subshell (pipe), so NETPLAN_TOUCHED
  # cannot be trusted here; re-derive it from pending.json cheaply.
  if grep -q '"/etc/netplan/' "$PENDING"; then
    netplan apply >/dev/null 2>&1 || log "netplan apply after restore failed"
  fi
  systemctl restart freetalon-node-console.service >/dev/null 2>&1 \
    || log "console restart after restore failed"
fi

python3 - "$UPDATES" "$VERSION" <<'PYEOF'
import json, os, sys, time
updates, version = sys.argv[1], sys.argv[2]
marker = {"version": version,
          "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
tmp = os.path.join(updates, "rolled-back.json.tmp")
with open(tmp, "w") as fh:
    json.dump(marker, fh, indent=2)
os.replace(tmp, os.path.join(updates, "rolled-back.json"))
PYEOF

rm -f "$PENDING"
log "bundle $VERSION rolled back"
exit 0
