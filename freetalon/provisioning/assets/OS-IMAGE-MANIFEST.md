# OS image — substitution-point manifest

`os-image.env` is the single source of truth for the OS image.
`render-os-image.py` renders the payloads below from `templates/`;
`--check` fails if any of them drifts from the pin. Decision record:
DESIGN.md §12.

## Rendered from templates (version-bearing)

| Payload | Template | Placeholders used |
| --- | --- | --- |
| `http/boot.ipxe` | `templates/http/boot.ipxe.tmpl` | `{{ISO_FILE}}` (the `set iso` line) |
| `tftp/grub/grub.cfg` | `templates/tftp/grub/grub.cfg.tmpl` | `{{OS_LTS}}` (menuentry title), `{{ISO_FILE}}` (installer `url=`) |
| `http/autoinstall/user-data` | `templates/http/autoinstall/user-data.tmpl` | `{{OS_LTS}}` (header comment only — the seed body is version-free) |

## Checked, not rendered

- `http/iso/<ISO_FILE>` — the ISO itself. Presence is part of `--check`;
  `--verify-iso` compares its sha256 against `ISO_SHA256`. The extracted
  `http/iso/vmlinuz` + `http/iso/initrd` come out of this ISO at refresh
  time (DESIGN.md §12), so they follow the pin without being text.

## No OS version present (verified by grep, 2026-11-24)

- `dnsmasq.conf` — DHCP arch tags (BIOS/UEFI) only; arch is a firmware
  property, not an OS version.
- `http/firstboot/firstboot.sh`, `http/firstboot/apply-mode.sh`,
  `http/firstboot/user-data`, `http/firstboot/nodes.yaml`,
  `http/autoinstall/meta-data`, `http/firstboot/meta-data` — no version
  strings. Package names only (`docker.io`, `budgie-desktop`, `lightdm`),
  which are stable across Ubuntu LTS releases.
- `http/console/node_console.py` + the systemd unit + getty override —
  pure Python stdlib, HTTP pairing poll; no OS version anywhere.
- `switch/edgeswitch-provisioning-vlan.txt` — network config only.

## Deliberately never rewritten

- `sandbox/`, `evidence/` — the QEMU proof rigs and their records. They
  document the 24.04.5 proof as it ran; regenerating them would falsify
  the record. A future OS pin gets its own fresh proof (§11 recipe).
- `DESIGN.md` — prose. §1 names the current pin; §12 records that it is
  a parameter.
