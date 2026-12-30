#!/bin/bash
# FreeTalon M6 — fleet update rollback (DESIGN.md §13).
#
# Armed by the node console's updater (systemd-run, 90s — 300s for a
# node-admin bundle carrying a health check or an enable-linger step,
# root-channel Slice 1) before it swaps in a signed bundle. If the new console confirms its apply at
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

# Root-channel Slice 1 (2026-12-30): node-admin compensation records.
# pending.json may carry "compensations" — fixed argv templates the
# console recorded per step BEFORE running it (design SS2.3). After
# the file restore above, execute them in REVERSE step order: disable
# a unit the bundle newly installed, restart a restored one, restart
# timesyncd on its restored drop-in, disable linger only if the bundle
# enabled it. Legacy bundles carry no records and skip this section.
# Sandboxed: the records are counted and logged, never executed —
# the harness inspects files + the marker instead.
COMP_COUNT="$(python3 - "$PENDING" <<'PYEOF'
import json, sys
with open(sys.argv[1]) as fh:
    pending = json.load(fh)
print(sum(len(r.get("actions") or [])
          for r in pending.get("compensations") or []))
PYEOF
)" || COMP_COUNT="unparseable"
if [ "$COMP_COUNT" != "0" ] && [ "$COMP_COUNT" != "unparseable" ]; then
  if [ "$SANDBOXED" = "0" ]; then
    python3 - "$PENDING" "$LOG" <<'PYEOF'
import json, subprocess, sys, time
pending_path, log_path = sys.argv[1], sys.argv[2]
def log(msg):
    try:
        with open(log_path, "a") as fh:
            fh.write("%s rollback: %s\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg))
    except OSError:
        pass
with open(pending_path) as fh:
    pending = json.load(fh)
for record in reversed(pending.get("compensations") or []):
    for argv in record.get("actions") or []:
        if not isinstance(argv, list) or not argv:
            continue
        try:
            proc = subprocess.run([str(a) for a in argv],
                                  capture_output=True, timeout=60)
            if proc.returncode != 0:
                log("compensation failed (%s): exit %d"
                    % (" ".join(str(a) for a in argv), proc.returncode))
            else:
                log("compensation ran: %s" % " ".join(str(a) for a in argv))
        except Exception as exc:
            log("compensation errored (%s): %r"
                % (" ".join(str(a) for a in argv), exc))
PYEOF
  else
    log "compensations recorded ($COMP_COUNT actions); not executed (sandbox)"
  fi
fi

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
