"""Node remote recovery — R1 slice (design note 2026-11-30, CPU #22).

R1 is the self-recovery slice of the node remote-recovery design:
a node that wedges or loses its management NIC comes back on its own,
and proves it. Three pieces, each in its own module:

  * ``pack`` — the node self-recovery pack: kernel panic / hung-task /
    soft-lockup settings, a systemd runtime watchdog where a watchdog
    device exists, and pstore/ramoops parameters, rendered as the
    exact files a signed fleet bundle (or the OS image) installs,
    plus the per-node verification checklist the join flow records.
  * ``boot_confirm`` — boot-time confirm-or-restore: the persistent
    replacement for the update channel's transient 90 s rollback
    timer (DESIGN.md section 13 lists losing that timer to a reboot
    inside the window as a known limit). A pending bundle that the
    new console does not confirm by the deadline is restored from
    its backups at boot, by construction across reboots.
  * ``link_guardian`` — the console-side link guardian: per-interface
    reporting for every management-allowlisted interface, and a
    debounced decision to re-DHCP the surviving management
    interfaces when the addressed one loses carrier/address. Fabric
    interfaces are never reported as management and never touched.
  * ``install`` — the install/enable step for this pack: the
    asset -> target map, the sysctl apply command, and the
    boot-confirm timer enable steps (live for firstboot, offline
    symlink for bootstrap) that wire the pack into a node.

Deferred by the design, NOT in this slice: the control-side
staleness detector / automatic port bounce (R1 item 4 — the
act-without-a-human decision is open question Q7), Tailscale as a
second path (R2), PDU power control (R3), peer-replicated control
(R4). Nothing here changes live network, switch, or power state.
"""

from freetalon.recovery import boot_confirm, install, link_guardian, pack

__all__ = ["boot_confirm", "install", "link_guardian", "pack"]
