# Seed pair — explicit storage configs (staged 2026-11-28)

Staged server-side, NOT yet the live default:
- `assets/http/autoinstall-v4/user-data` (this directory) — UEFI variant (ESP carries `grub_device: true`, LVM partition carries `flag: lvm`)
- `assets/http/autoinstall-bios/user-data` (this directory) — BIOS variant (identical except the ESP has NO `grub_device`; proven seed-bios form, no `flag: lvm`)

Both are the live seed with ONLY the storage block changed: the stock
`layout: name: lvm` is replaced by an explicit config (VG `freetalon-vg`,
LV `freetalon-lv` sized -1 (all remaining space; changed
2026-11-29 from exactly 100G to match the template and the live
fleet), disk pinned to /dev/nvme0n1).
Provenance: rig-built in `provisioning/sandbox/probe-matrix/` (seed-v4,
seed-bios); proof log `logs/probe-matrix-2026-11-27.log`.

## Why a pair, and the rule that governs reinstalls

Subiquity's storage probe crashes (`Invalid dep_id lvm-partition-<lv>`)
on a reinstall **iff the disk was built by the same config FORM as the
seed doing the reinstalling** (layout vs explicit). Eleven controlled
QEMU samples, both boot modes; names, VG/LV renaming, and PV type GUIDs
were each tested and are NOT the mechanism. Cross-form reinstalls pass
completely. Consequences:

- Fresh installs: the pair is clean in both boot modes (20/20
  late-commands, 0 errors), and a v4 install boots standalone
  (shim -> kernel -> firstboot -> console).
- Reinstall over a LAYOUT-built disk (every fleet disk today, incl.
  node #1): use the explicit pair. Clean in both modes.
- Reinstall over an EXPLICIT-built disk: use the stock layout seed.
  NOTE 2026-11-29: `provisioning/http/autoinstall/` is no longer
  the preserved stock-layout seed -- it is now a fresh render of
  the template (explicit config, lv-root -1). The stock-layout
  seed must be recovered from git history (pre-2026-11-29) if a
  cross-form reinstall needs it, and the QEMU proof re-run before
  any imaging use.
- Record each node's build form when it joins. Node #1 (freetalon-8abf)
  is LAYOUT-built.

## Remaining step before this is the default path

The stick's grub.cfg must select the seed URL by `$grub_platform`
(efi -> autoinstall-v4/, pc -> autoinstall-bios/). Until the stick is
next in seeker7 and updated, `autoinstall/` is what the
current stick serves; in the repo that payload is now the template
render (explicit config, lv-root -1 -- see the 2026-11-29 note above),
not the stock-layout seed.

Warning: `seed-v4bios` in the sandbox (BIOS twin of v4, with `flag: lvm`)
was never given a Case-B pass. Do not use it; the staged BIOS file is
the proven seed-bios form.
