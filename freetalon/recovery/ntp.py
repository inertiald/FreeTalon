"""Fleet NTP drop-in render for the root channel (Slice 1 leg 1).

Root-channel design 2026-12-29 SS3.1: fleet clocks are
unsynchronised and the only reachable time source on the
gateway-less fleet segment is seeker7 at 10.50.0.1. Slice 1 landed
the retrofit shape — a signed ``node-admin`` bundle carrying one
``install-dropin`` step that writes a timesyncd drop-in naming
10.50.0.1, with the console's fixed post-swap action (restart
systemd-timesyncd + ``timedatectl set-ntp true``).

This module is the canonical render of that drop-in, beside
``freetalon/recovery/pool_rpc.py`` (the Slice 2 precedent: render
in repo, pin by tests, publish/install from the render). Slice 4
(provisioning parity) installs the SAME bytes at provisioning
time so a new node is born synced; the bundle remains the retrofit
for already-joined nodes.

Filename note (premise correction, Slice 4 build report): design
SS3.1 names the file ``50-freetalon-fleet.conf``, but the landed
Slice 1 console allowlist requires timesyncd drop-in filenames to
start with ``freetalon-`` — a ``50-``-prefixed name would be
REFUSED by the very console that must accept the retrofit. The
landed shape (Slice 1 tests) is ``freetalon-fleet.conf``; parity
follows the landed code, not the design's draft name.
"""

from __future__ import annotations

# The one fleet time source: seeker7 on the fleet segment. No
# FallbackNTP — off-segment names/addresses are unreachable by
# design and would only add silent failure (design SS3.1).
NTP_SERVER = "10.50.0.1"

DROPIN_NAME = "freetalon-fleet.conf"
DROPIN_TARGET = "/etc/systemd/timesyncd.conf.d/" + DROPIN_NAME

# The console executor's fixed action for a timesyncd drop-in
# (design SS2.2 op 2), mirrored here so the provisioning install
# paths run exactly the steps a retrofit bundle would run.
TIMESYNCD_APPLY_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("systemctl", "restart", "systemd-timesyncd"),
    ("timedatectl", "set-ntp", "true"),
)


def render_timesyncd_dropin() -> str:
    """Render the fleet NTP timesyncd drop-in.

    Pure: byte-identical for every node (the server is the segment
    gateway for every node), and exactly what the console's
    stage-time ``_validate_timesyncd_dropin`` accepts — a single
    [Time] section, only the NTP key, only a fleet-segment server.
    """
    return "[Time]\nNTP=%s\n" % (NTP_SERVER,)
