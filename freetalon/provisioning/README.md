# Fleet machinery in the repo (intake #10)

The provisioning tree and EdgeSwitch driver that previously lived
only in an operator workspace on seeker7 now live here as product
source:

- `freetalon/fleet/switch_driver.py` — batch EdgeSwitch telnet
  driver. Credentials resolve from `SW_USER` / `SW_PASS` /
  `SW_ENABLE_PASS` env vars or `$SW_ENV_FILE` (a 0600 KEY=VALUE
  file); there is no embedded password, no fallback guess, and no
  operator-specific default path.
- `freetalon/fleet/switch_interactive.py` — interactive session
  keeper; host from argv or `$SW_HOST`.
- `freetalon/provisioning/assets/` — the provisioning tree:
  DESIGN.md, OS-IMAGE-MANIFEST.md, dnsmasq configs, templates
  (source of truth), rendered payloads, autoinstall variants,
  firstboot scripts, fleet bootstrap, console service units, and
  the switch VLAN config transcript.
- `freetalon/provisioning/render.py` — the OS-image renderer
  (port of render-os-image.py) with explicit root/env paths.
- `freetalon/pairing/node_console.py` was already in the repo and
  is byte-identical to the workspace copy; it was not duplicated.
- `post_claim.Config` defaults for `console_source`,
  `switch_driver` and `netplan_source` now point at these
  in-repo files (still overridable via
  `FREETALON_CONSOLE_SOURCE` / `FREETALON_SWITCH_DRIVER` /
  `FREETALON_NETPLAN_SOURCE`).
- Operator data paths in `post_claim.Config` (pairing store,
  daemon state, fleet dir/key, staging, nodes.yaml, switch
  workdir) and the pairing server store default are derived,
  not hardcoded: `$FREETALON_WORKSPACE` when set, else the
  last-resort fallback `~/freetalon-workspace` (operator data
  has no repo default -- it stays out of the repo). Every path
  keeps its individual `FREETALON_*` override, which wins
  byte-for-byte. `repo_root` derives from the repo containing
  the code, and there is no site switch-host default:
  `FREETALON_SWITCH_HOST` must be set for the daemon to start.

## Storage layout (drift resolved 2026-11-29)

`http/autoinstall/user-data` is a fresh render of
`templates/http/autoinstall/user-data.tmpl`; `render --check` is
clean and the fleet-machinery test asserts that. The template is
close to, but not identical with, the v4 variant: it drops the ESP
grub_device flag and the LVM partition flag, which only the v4
variant keeps; the bios variant is byte-identical to the shipped
render (see http/SEED-PAIR-README.md).
All variants now agree on the storage layout: lv-root is sized -1
(all remaining space, no separate data LV), matching the live
fleet as grown 2026-11-29. Before this, v4/bios pinned lv-root at
107374182400 (100 GiB) and the shipped payload was older still --
a plain `layout: name: lvm` with no explicit config. GATE: the
DESIGN.md QEMU proof must be re-run before any node is imaged
from this payload; nothing has been imaged from it yet.

Also scrubbed during migration: a real node MAC that appeared in a
comment in `http/firstboot/firstboot.sh` (replaced with a
placeholder in the repo copy; the workspace original is untouched).

## Stayed out (operator-local, deliberately)

- `switch.env` and any credential — secrets never enter the repo.
- Real node entries in nodes.yaml (site MAC addresses): only the
  scrubbed `nodes.example.yaml` (sandbox + placeholders) migrated.
- The real fleet public key: only `fleet-pubkey.example` migrated.
- ISO images, vmlinuz/initrd, TFTP boot binaries (shim/ipxe/grub
  .efi/.kpxe): large upstream binaries, fetched/extracted per
  OS-IMAGE-MANIFEST.md, not source.
- `sandbox/` and `evidence/`: QEMU rig state, VM disks, logs and
  screenshots — operator artifacts, not product source.
- `*.bak-*` / `*.bad-*` files and `__pycache__`: history clutter.
- `http/erase-nvme.py`: NOT migrated in this dispatch — the
  offline-wipe path is a separately tracked, Pat-directed item
  (tracker intake #7) and stays out until that route is chosen.
- Netplan source now lives in the repo at
  `freetalon/provisioning/assets/00-freetalon.yaml`, and the
  `post_claim` default for `netplan_source` points at that
  in-repo file (still overridable via
  `FREETALON_NETPLAN_SOURCE`).
