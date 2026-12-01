"""Boot-time confirm-or-restore — R1 item 2 (design F3/L1).

The update channel's rollback today is a transient systemd-run
timer armed for 90 s before a bundle swap (DESIGN.md section 13).
Section 13 itself states the limit: a reboot inside that window
loses the timer, and the pending record it guarded is orphaned.

This module is the persistent replacement. The state is the SAME
pending record the updater already writes
(``<updates>/pending.json``: version, backup_dir, files[] with
existed flags) — nothing about the apply path changes. What changes
is who enforces the deadline:

  * On the node, a systemd timer (``freetalon-boot-confirm.timer``,
    rendered below and shipped as a provisioning asset) fires the
    oneshot service a fixed window after EVERY boot. The service
    runs the existing ``update-rollback.sh``, which is already a
    no-op when no pending record exists and restores backups when
    one does. The deadline therefore survives reboots by
    construction: it is anchored to boot, not to a transient unit
    created before the swap.
  * This module is the testable reference implementation of the
    same decision (deadline evaluation + filesystem restore with
    rollback.sh's exact semantics), used by the sandbox/QEMU proof
    harness where no systemd exists. The asset files are pinned to
    this module's renders by tests so the two cannot drift apart
    silently.

Confirming stays the console's job (it deletes pending.json at
startup when the new build comes up clean). This layer only acts
when that confirmation never arrived by the deadline.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

# The confirm window after boot. Deliberately longer than the old
# transient 90 s: the boot path includes netplan/DHCP on a node whose
# network may itself be the thing being recovered.
CONFIRM_DEADLINE_SECONDS = 300

SERVICE_NAME = "freetalon-boot-confirm.service"
TIMER_NAME = "freetalon-boot-confirm.timer"
ROLLBACK_SCRIPT = "/usr/local/lib/freetalon/update-rollback.sh"


def render_boot_confirm_service() -> str:
    """The exact bytes of the boot-confirm oneshot unit (asset)."""
    return (
        "[Unit]\n"
        "Description=FreeTalon boot confirm-or-restore (pending bundle deadline)\n"
        "After=freetalon-node-console.service network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "# update-rollback.sh is a no-op when no bundle is pending; when\n"
        "# one is, the new console had the whole confirm window to delete\n"
        "# the pending record and did not — restore its backups.\n"
        "ExecStart=%s\n" % ROLLBACK_SCRIPT
    )


def render_boot_confirm_timer(
    deadline_seconds: int = CONFIRM_DEADLINE_SECONDS,
) -> str:
    """The exact bytes of the boot-confirm timer unit (asset)."""
    return (
        "[Unit]\n"
        "Description=FreeTalon boot confirm-or-restore deadline timer\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=%ds\n"
        "Unit=%s\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n" % (deadline_seconds, SERVICE_NAME)
    )


def _parse_armed_at(pending: dict[str, Any]) -> float | None:
    raw = pending.get("armed_at")
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        import calendar

        try:
            return float(calendar.timegm(time.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")))
        except ValueError:
            return None
    return None


def evaluate_pending(
    pending: dict[str, Any] | None,
    *,
    now: float,
    deadline_seconds: int = CONFIRM_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Decide what a boot-confirm run should do about ``pending``.

    Pure: no filesystem, no clock reads beyond the injected ``now``.
    """
    if pending is None:
        return {"action": "noop", "reason": "no-pending"}
    armed_at = _parse_armed_at(pending)
    if armed_at is None:
        # A pending record we cannot date cannot be trusted to be
        # fresh; restoring is the safe side (same call the rollback
        # script makes for an unparseable backup dir).
        return {"action": "restore", "reason": "pending-undated",
                "version": pending.get("version")}
    elapsed = now - armed_at
    if elapsed >= deadline_seconds:
        return {"action": "restore", "reason": "confirm-deadline-expired",
                "version": pending.get("version"), "elapsed_s": elapsed}
    return {"action": "wait", "reason": "within-confirm-window",
            "version": pending.get("version"),
            "remaining_s": deadline_seconds - elapsed}


def confirm_or_restore(
    updates_dir: str | Path,
    *,
    now: float | None = None,
    deadline_seconds: int = CONFIRM_DEADLINE_SECONDS,
    root_prefix: str = "",
    restart_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Filesystem confirm-or-restore over an updates directory.

    Mirrors update-rollback.sh semantics exactly: restore each
    pending file from ``backup_dir`` (mirror layout: backup_dir +
    target path), delete files the bundle created, write
    ``rolled-back.json``, remove the pending record, and restart
    the console via ``restart_fn`` when one is supplied (the sandbox
    harness passes None and inspects files + marker instead).
    An unparseable pending record is left in place and reported as
    an error — never silently discarded.
    """
    updates = Path(updates_dir)
    pending_file = updates / "pending.json"
    if not pending_file.is_file():
        return {"action": "noop", "reason": "no-pending"}
    try:
        pending = json.loads(pending_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"action": "error", "reason": "pending-unparseable"}
    if not isinstance(pending, dict):
        return {"action": "error", "reason": "pending-unparseable"}
    decision = evaluate_pending(
        pending, now=time.time() if now is None else now,
        deadline_seconds=deadline_seconds)
    if decision["action"] != "restore":
        return decision
    backup_dir = pending.get("backup_dir")
    if not backup_dir:
        return {"action": "error", "reason": "pending-names-no-backup-dir",
                "version": pending.get("version")}
    restored: list[str] = []
    removed: list[str] = []
    missing_backups: list[str] = []
    for entry in pending.get("files", []):
        target = entry.get("path")
        if not target:
            continue
        live = Path(root_prefix + target)
        if entry.get("existed"):
            mirror = Path(str(backup_dir) + target)
            if mirror.is_file():
                live.parent.mkdir(parents=True, exist_ok=True)
                tmp = live.with_name(live.name + ".freetalon-tmp")
                shutil.copy2(mirror, tmp)
                os.replace(tmp, live)
                restored.append(target)
            else:
                missing_backups.append(target)
        else:
            try:
                live.unlink()
                removed.append(target)
            except OSError:
                pass
    marker = {
        "version": pending.get("version"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            time.time() if now is None else now)),
        "via": "boot-confirm-or-restore",
    }
    tmp_marker = updates / "rolled-back.json.tmp"
    tmp_marker.write_text(json.dumps(marker, indent=2), encoding="utf-8")
    os.replace(tmp_marker, updates / "rolled-back.json")
    try:
        pending_file.unlink()
    except OSError:
        pass
    if restart_fn is not None:
        restart_fn()
    return {"action": "restored", "version": pending.get("version"),
            "reason": decision["reason"], "restored": restored,
            "removed": removed, "missing_backups": missing_backups}
