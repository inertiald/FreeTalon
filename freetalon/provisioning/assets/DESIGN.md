# FreeTalon M6 — Secure Fleet Provisioning: Design & Build Spec

Status: PREP BUILD (2026-11-18). Built and VM-tested on seeker7 ahead of Pat's
hardware session. Nothing in here has been applied to a real switch or a real
node yet. Repo (FreeTalon) untouched — this is workspace tooling under
`/home/seeker/freetalon-workspace/provisioning/`.

## 1. What this is

A way to turn a bare machine into a FreeTalon fleet node by plugging it into
the switch and powering it on — no cloned disk images, no per-node hand
installs, and no trust placed in the boot path itself.

Every node is installed fresh from the network:

```
PXE  ->  iPXE  ->  Ubuntu installer over HTTP  ->  autoinstall (unattended)
     ->  cloud-init first boot  ->  node console up  ->  pairing-code join
```

Target OS: **Ubuntu Server 24.04 LTS**. Base payload is identical for every
node; per-node identity (name, mode) is applied at first boot from data served
by seeker7, so nodes stay cattle, not pets.

## 2. Network plan

| Item | Value |
|---|---|
| Provisioning VLAN | **40** |
| Subnet | **10.40.0.0/24** |
| Routing | **None.** No SVI / VLAN interface with an IP on the switch, no gateway, no NAT. The segment cannot reach the LAN or the internet, and nothing can route into it. |
| seeker7 provisioning address | **10.40.0.1/24** (dedicated interface / access port in VLAN 40) |
| DHCP pool (installing nodes) | 10.40.0.50 – 10.40.0.199 |
| Services on seeker7 for this segment | DHCP + TFTP (dnsmasq), HTTP (installer, autoinstall seed, first-boot payload) |
| Node ports | Members of VLAN 40 during provisioning; **moved to the fleet VLAN (50) once the node joins** — a provisioned node's port is never shut |
| DHCP snooping | Enabled on VLAN 40; **only seeker7's port is trusted** |

Why a separate segment at all: PXE/DHCP/TFTP have no authentication and no
encryption (see §4). The design answer is not to fix PXE — it is to make sure
the only machines that can ever hear a PXE conversation are seeker7 and the
one node being born, for the length of one install window.

## 3. Boot sequence, step by step

1. Pat opens the window: un-shuts the target switch port (see runbook, §8).
2. Node powers on and network-boots (UEFI PXE or legacy PXE — both work).
3. The node's PXE ROM broadcasts DHCP. dnsmasq on seeker7 answers and looks
   at the client architecture (DHCP option 93):
   - arch 0 (legacy BIOS) → chainload `undionly.kpxe`
   - arch 7 or 9 (UEFI x86-64) → chainload `ipxe.efi`
   - if the client is already iPXE (option 175 present) → hand it the
     `boot.ipxe` URL directly, no chainload loop.
4. iPXE DHCPs again, fetches `http://10.40.0.1/boot.ipxe`.
5. `boot.ipxe` loads the installer kernel + initrd over HTTP and boots with:
   - `url=http://10.40.0.1/iso/ubuntu-24.04-live-server-amd64.iso`
     (the installer pulls its root filesystem from the ISO over HTTP)
   - `autoinstall ds=nocloud-net;s=http://10.40.0.1/autoinstall/`
     (unattended config fetched from seeker7)
   - `console=tty0 console=ttyS0,115200n8` (serial mirror is for evidence and
     headless debugging; harmless on nodes with no serial port)
6. Subiquity runs the autoinstall `user-data` fully unattended: whole-disk
   LVM layout, DHCP networking, OpenSSH server with **password auth
   disabled**, one local user `node` with a **locked password** (`!`).
7. `late-commands` seed the installed system from seeker7 over HTTP:
   the cloud-init first-boot seed, the node console, its systemd units, and
   `/etc/freetalon/mode` = `compute`.
8. Node reboots into the installed system. cloud-init first boot runs
   `firstboot.sh` (see §5). The node console autolaunches on tty1.
9. The node displays a **pairing code**. Pat confirms it in the control
   plane. Only then does the node receive real credentials (§6).
10. Pat moves the node's switch port from VLAN 40 to the fleet VLAN (50)
    and saves the switch config. Window closed — the port left the
    provisioning segment; the node itself stays up, now a fleet member.

## 4. Security controls — and why each one exists

PXE is insecure by design: DHCP offers are unauthenticated, TFTP/HTTP are
cleartext, and a rogue server on the segment can hand a booting machine any
image it likes (the PixieFail class of bugs made the PXE stack itself an
attack surface). Every control below exists to contain that fact.

| Control | Why |
|---|---|
| Dedicated VLAN 40, **unrouted**, no gateway | A rogue PXE/DHCP server can only exist on this segment; a compromised node here cannot reach the LAN, the internet, or any other node once its port is shut. Blast radius = one installing node. |
| Node ports **shut** outside provisioning windows | The vulnerable conversation can only happen during a window Pat deliberately opened, for one port, for minutes. The rest of the time the segment is physically silent. |
| DHCP snooping, only seeker7's port trusted | Even inside a window, a second device on the segment cannot answer DHCP offers — the switch drops DHCP server traffic from untrusted ports. |
| **No secrets in the boot chain** | Everything served by DHCP/TFTP/HTTP is treated as public, because on a cleartext segment it is. The autoinstall config contains **zero** credentials: the one local account has a locked password, SSH password auth is off, and no keys or tokens appear in any file under `provisioning/`. |
| Secure Boot stays **ON** | Nodes boot the Ubuntu signed shim chain. A rogue server can offer an image, but an unsigned image will not execute. (Not yet proven on the real node hardware — see the prep report's "not proven" list.) **Refinement from sandbox testing:** the BIOS path chainloads iPXE (`undionly.kpxe`), which Secure Boot does not govern. On UEFI nodes, Ubuntu's `ipxe.efi` is **unsigned**, so a Secure-Boot-enforcing node will refuse it as the first stage. The UEFI first stage must therefore be the signed shim → GRUB netboot path (GRUB fetches kernel+initrd itself), or Secure Boot off for the provisioning window only. See §9 for what the sandbox did and did not prove here. |
| Identity by **pairing code**, after install (§6) | The thing PXE cannot do — authenticate — is done by a human with physical presence, after the OS is installed, and credentials travel only over the encrypted Tailscale channel (plus one one-time claim on the isolated segment, see §6). |
| Installer + payload served from seeker7 only | One known source, on a segment with exactly two kinds of citizen: seeker7 and a node being born. |
| Post-install package installs via apt proxy on seeker7 | The segment has no internet, by design. Extra packages (Docker, Tailscale) are fetched through an apt proxy/cache on seeker7 (apt-cacher-ng, stood up in Pat's session or as a follow-up) or as pinned `.deb` payloads mirrored on seeker7 — never by routing the segment out. A node that cannot reach the proxy logs the deferral and carries on; it never blocks waiting. |

## 5. First boot (cloud-init)

Seeded by autoinstall `late-commands` into
`/var/lib/cloud/seed/nocloud/` on the installed system. On first boot,
cloud-init runs `firstboot.sh`, which:

> **Installer gotcha (found in sandbox testing, 2026-11-18):** Ubuntu's
> installer leaves `/etc/cloud/cloud.cfg.d/99-installer.cfg` on the
> target with `datasource_list: [None]`, and its embedded user-data
> writes `/etc/cloud/cloud-init.disabled` on first boot — stock
> behavior meant to make cloud-init a no-op after install. Left alone,
> the target's cloud-init searches an empty datasource list and never
> reads this seed (verified verbatim in a test target's
> `cloud-init.log`). The autoinstall `late-commands` therefore delete
> that drop-in; the `node` user and sshd settings are written by the
> installer itself, so nothing is lost, and first boot then detects the
> NoCloud seed normally.

1. Reads the primary NIC's MAC address. Preference order: the interface
   carrying the default route, then the onboard wired NIC, then any
   ethernet. (Glob order alone picked node #1's first 100G fabric port —
   `enp1s0f0np0` sorts before the onboard `enp89s0` — so the node first
   registered with its fabric MAC. The console's `node_mac()` applies
   the same preference; machine-id remains the primary identity.)
2. Fetches `http://10.40.0.1/firstboot/nodes.yaml` — the MAC → name map —
   and sets the hostname to the mapped name (unmapped MACs get
   `freetalon-<last 4 of MAC>` so an unknown node is still identifiable).
3. Writes `/etc/freetalon/node-name`, ensures `/etc/freetalon/mode` exists
   (default `compute`).
4. Ensures the node pairing state exists (`node_console.py --ensure-state`)
   so the console has a code to show immediately.
5. Attempts the auxiliary installs — Docker (`docker.io`) and Tailscale —
   through the seeker7 apt proxy / mirrored payload if reachable; otherwise
   logs `deferred` and exits 0. A bare node with a console and a name is a
   success; Docker and Tailscale land at pairing time at the latest.
6. Enables the node console service and touches
   `/var/lib/freetalon/firstboot.done` (idempotency marker).

> **Boot-time network wait (fixed 2026-11-26):** the autoinstall
> netplan configures only the onboard NIC (`enp*s0`). The earlier
> match-all (`e*`) stanza also claimed the PCIe fabric cards, and
> systemd-networkd-wait-online stalled every boot for ~2 minutes
> waiting for the dark, uncabled 100G ports to configure. Interfaces
> netplan does not mention are unmanaged, and wait-online cannot wait
> on an unmanaged interface — so the fabric ports and the WiFi are
> deliberately absent from the install-time config, and the onboard
> NIC is the only waited-on interface. (netplan 1.1.2's
> `optional: true` was tried first: it renders no
> `RequiredForOnline=no` for the networkd backend — verified with a
> sandbox `netplan generate` — so it cannot be trusted to do this
> job.) Fabric networking arrives as a post-join config when the DAC
> ring is cabled.

`nodes.yaml` is the single source of truth for names and intended modes.
Placeholder entries ship in the template; Pat fills in real MACs as nodes
are unboxed (the MAC is printed on every NIC/box label, and the console
shows the node's own MAC on its main screen).

## 6. Pairing-join protocol

The join is the moment a node stops being an anonymous install and becomes
a fleet member. It is deliberately human-in-the-loop: the human standing at
the node is the authentication PXE never had.

1. First boot generates a pairing code on the node:
   `WORD-NNNN` (e.g. `KESTREL-4821`) — a word from a small built-in list plus
   4 digits from the system CSPRNG, bound to a random 128-bit nonce and the
   machine-id. Stored in `/var/lib/freetalon/pairing.json` (mode 0600).
   The code is shown on the node console's main screen and on its
   pairing screen.
2. Pat reads the code off the node's screen and enters/confirms it in the
   control plane (management interface). The control plane marks that code
   as approved and prepares a one-time credential bundle for the node:
   a Tailscale auth key (single-use, short expiry) and the node's SSH
   management key material.
3. The node polls `GET http://10.40.0.1/pairing/<code>` on the provisioning
   segment (the console offers "Check if my code was confirmed"; the
   firstboot/pairing agent also polls in the background during the window).
   - `404` → not confirmed yet; keep waiting.
   - `200` → the one-time bundle, delivered **exactly once** (the server
     burns the code on first successful claim). The segment is isolated
     and the code was only ever visible on the physical console screen,
     so the claim is bound to physical presence.
   - After a claim, further requests return `410 Gone`.
4. The node installs the bundle, joins the tailnet with the auth key, and
   from that moment **all** management traffic is over Tailscale. The
   node's switch port is then **moved from VLAN 40 to the fleet VLAN
   (50)** — not shut. The node keeps its fleet link and never needs the
   provisioning segment again unless it is being re-imaged.
5. Unclaimed codes expire with the provisioning window: when the port
   leaves VLAN 40, an unjoined node simply waits, codelocked, until the
   next window.

Server side of the pairing endpoint is a control-plane component specified
here but not part of this prep build; the console side (generate, display,
poll, claim handling) is prototyped in `node_console.py`.

## 7. The mode flag: `compute | desktop`

One flag, two values, stored on the node at `/etc/freetalon/mode` and
mirrored in the management interface. Either surface can flip it; the other
reflects the change (node → plane on next check-in; plane → node as a
desired-state write over Tailscale). **Default for a newly joined node:
`compute`.**

| | `compute` | `desktop` |
|---|---|---|
| Display | No display manager; multi-user target | Budgie desktop via LightDM; graphical target |
| Console | Node console TUI on tty1 | GUI console app in the Budgie session (node console TUI still on tty1) |
| Posture | Lean: smallest RAM footprint and patch surface | Human-facing: a person can sit down and work |

Flipping is a re-layer, performed by `apply-mode.sh` on the node
(idempotent, run by the mode watcher when `/etc/freetalon/mode` changes):

- → `desktop`: install `budgie-desktop` + `lightdm` if absent (via the
  seeker7 apt proxy), enable LightDM, set default target `graphical`,
  start the display manager.
- → `compute`: set default target `multi-user`, disable/stop the display
  manager, and purge the Budgie packages (the slow path — this is what
  keeps `compute` honest about being lean; the purge list is exactly the
  packages the desktop layer installed, recorded at install time in
  `/var/lib/freetalon/desktop-packages.txt`).

A flip is never destructive to data: it changes the node's human-facing
layer only. Workloads, the console, and the pairing identity are untouched.

## 8. Runbook — Pat's session (hardware day)

### At the switch (EdgeSwitch), once, ~15 minutes
1. Apply `switch/edgeswitch-provisioning-vlan.txt` (create VLAN 40, put
   seeker7's provisioning port in it as the DHCP-snooping-trusted member,
   put the node ports in it, all node ports **shut**). No routing interface
   for VLAN 40 — confirm none exists.
2. Cable seeker7's provisioning interface to its port; cable each node to
   its port (ports still shut).
3. Verify from seeker7: `ping 10.40.0.1` is itself; nothing else answers on
   the segment while all node ports are shut.

### Per node, ~5 minutes of human time each
1. Make sure that node's switch port is enabled and in VLAN 40 (this
   opens its provisioning window).
2. Power the node on. Touch nothing. The install is unattended
   (~10 minutes on real hardware).
   **Reinstall-loop warning (observed in the sandbox test):** when the
   install finishes, the node reboots by itself. If its port is still
   open and it is still set to network-boot, it will PXE again and start
   re-installing over the finished install. The moment the screen shows
   the **Node Console** (step 3) — or the moment the installer screen
   disappears into a reboot — **move the port to the fleet VLAN (50)**
   (or power the node off and move the port). If you ever see the
   installer start a second time, the first install is already
   complete: power off, move the port, power on, and it will boot
   from disk.
3. When the screen shows the **FreeTalon Node Console** with a pairing
   code, read the code and confirm it in the management interface.
4. Wait for the console to show **JOINED** (Tailscale up). 
5. Move the node's switch port from VLAN 40 to the fleet VLAN (50) and
   save the switch config. Window closed — the node stays online as a
   fleet member. Move to the next node.
6. (Optional, later, from the management interface) flip the node to
   `desktop` if it is a human-facing box.

### What the system does (no human involved)
DHCP/arch-detect → iPXE → installer → autoinstall → first-boot naming →
console up → pairing poll → credential claim → tailnet join → check-in.

### If something goes wrong
- Node stuck at a PXE/DHCP screen: port not un-shut, or cable in the wrong
  port. The console-less fix is physical: check the link light (the node
  console's guided diagnostics cover this once a console exists; before
  first boot it's switch-side: port state + link LED).
- Node installed but shows `UNNAMED`: its MAC isn't in `nodes.yaml` yet —
  add it (the console shows the MAC), reboot or re-run firstboot.
- Wrong name/mode: both are data, not installs. Edit `nodes.yaml` /
  flip the flag; never re-image for a rename.
- **Re-imaging a node that already carries our LVM: pre-wipe the drive
  first.** Subiquity probes the storage *before* the autoinstall
  early-commands run, and the probe crashes on the previous install's
  same-name volume group (`Invalid dep_id lvm-partition-ubuntu-lv`).
  The early-commands crypto erase protects fresh drives but runs too
  late for a re-image. From the installer shell, fetch
  `http://10.40.0.1/erase-nvme.py` and run it against the drive, then
  start the install over. (Learned on node #1's re-image, 2026-11-26.)

## 9. Sandbox test rig (how this prep was proven)

The chain was proven on seeker7 with **zero** changes to production
networking or services:

- A dedicated bridge `br-prov40` (no physical members, no uplink) carrying
  10.40.0.1/24 — the same address the real segment will use, so the shipped
  configs were tested essentially verbatim (only the interface name and
  log/pid paths differ, in `sandbox/dnsmasq-sandbox.conf`).
- A sandbox dnsmasq instance bound only to that bridge; a Python HTTP
  server bound only to 10.40.0.1 serving `provisioning/http/`.
- A QEMU VM (KVM) with a tap NIC on the bridge and a fixed MAC that has a
  real entry in `nodes.yaml`, PXE-booted (`-boot order=n`).
- Evidence in `provisioning/evidence/`: dnsmasq log (DHCP + TFTP), HTTP
  access log (boot.ipxe, kernel, ISO, autoinstall seed fetches), the VM
  serial log (installer boot + autoinstall acceptance), and a console
  screendump of the installer running unattended.

Pass bar: the VM gets DHCP from the sandbox server, chainloads iPXE,
fetches `boot.ipxe`, loads the installer, and the installer accepts the
autoinstall config and starts the unattended flow. A full in-VM install
completing, and the installed VM booting into the node console, are
bonuses above the bar.

### Results (2026-11-18 sandbox runs)

**Pass bar exceeded.** On the BIOS path, the full chain ran end to end,
twice: DHCP (with the VM pinned to 10.40.0.51 and named `kestrel-vm` by
the sandbox dnsmasq) → iPXE chainload → `boot.ipxe` → kernel/initrd/ISO
over HTTP → autoinstall seed accepted → **complete unattended install**
(curtin finish + all six late-command payload fetches logged) →
disk boot → cloud-init first boot fetched `nodes.yaml` 43 s in →
**node console live on tty1 showing name `kestrel-vm`, mode `compute`,
and a generated pairing code** (screenshots in `evidence/`). The node
console was additionally demo-driven in a PTY (8/8 scripted steps,
including a guided-diagnostics flow, in `evidence/console-demo.txt`).

Three findings from testing, all folded back into the shipped files:

1. **Installer cloud-init self-disable** — see the callout in §5. The
   autoinstall now removes `99-installer.cfg`; without that fix the
   first-boot seed is silently ignored (proven both ways).
2. **RAM floor for ISO-over-HTTP installs.** The live installer holds
   the 4.1 GB ISO in tmpfs. At 4 GB VM RAM the boot stalled; at 12 GB,
   cloud-init was OOM-killed (`anon-rss ~8 GB`) and the installer fell
   back to interactive mode; at 24 GB everything ran clean. Real nodes
   image the same way, so prefer ≥16 GB nodes for this path; a
   low-RAM node should be served a slimmer image (direct squashfs
   fetch) instead — not yet built.
3. **UEFI is only partially proven.** Under OVMF, UEFI PXE → dnsmasq
   arch-detect → TFTP `ipxe.efi` → iPXE → `boot.ipxe` → kernel+initrd
   fetch all worked, and the Ubuntu kernel booted — then panicked
   (`VFS: Unable to mount root fs on unknown-block(0,0)`): the initrd
   handoff from Ubuntu's `ipxe.efi` (1.21.1) under OVMF did not take.
   Combined with the Secure Boot note in §4, the production UEFI path
   should be shim → GRUB netboot; that path is designed, not yet
   sandbox-proven. The BIOS path above is the proven one.
   **Superseded 2026-11-20:** the shim -> GRUB netboot path has
   since run end-to-end in the sandbox with Secure Boot
   ON — see section 11.

## 10. File map

```
provisioning/
  DESIGN.md                     this document
  dnsmasq.conf                  production DHCP/TFTP config (VLAN 40)
  tftp/                         undionly.kpxe, ipxe.efi (copied from the ipxe package)
  http/
    boot.ipxe                   iPXE script (served over HTTP)
    iso/                        vmlinuz, initrd, ubuntu-24.04-live-server-amd64.iso
    autoinstall/user-data       unattended install config (zero secrets)
    autoinstall/meta-data       (empty instance-id stub)
    firstboot/user-data         cloud-init seed for the installed system
    firstboot/meta-data
    firstboot/nodes.yaml        MAC -> name/mode map (placeholders + VM entry)
    firstboot/firstboot.sh      first-boot worker script
    firstboot/apply-mode.sh     compute|desktop re-layer script
    console/node_console.py     the node console (stdlib-only TUI)
    console/freetalon-node-console.service
    console/getty-tty1-override.conf
  switch/edgeswitch-provisioning-vlan.txt   NOT APPLIED — document only
  sandbox/                      test-rig configs, VM disk, serial/monitor logs
  evidence/                     captured proof from the VM test + console demo
```

## 11. Addendum 2026-11-20 — UEFI path PROVEN end-to-end (QEMU, Secure Boot ON)

The UEFI chain below ran fully unattended in the sandbox (run 5) and
supersedes the "not yet proven" notes in §4 and in §9 item 3.
Evidence: `evidence/uefi-*` (full serial log, dnsmasq log, HTTP log,
console + pairing screenshots, pairing server log, the grub.cfg used).

The proven chain, step by step:

1. DHCP (dnsmasq, tag `efi64`) hands out `shimx64.efi`.
2. shim 15.8 (from the Ubuntu 24.04.5 ISO's `EFI/boot/`, sha256
   6fe6e1bcbe6cf6baec8e056d40361ca1aa715cc04ddcc2855351de060b84350b,
   Microsoft UEFI CA 2011 signed) runs under Secure Boot. It first asks
   TFTP for `revocations.efi`; the 404 is expected and harmless (SBAT
   revocation list is optional). It then loads `grubx64.efi`.
3. `grubx64.efi` is **grubnetx64.efi.signed** from the Ubuntu package
   `grub-efi-amd64-signed` 1.202.5+2.12-1ubuntu7.3 (sha256
   b457801e0f4cfd77fe375ecf8dcf098786e540706d81f552c8e58949755c62e8,
   Canonical signed), served under the name `grubx64.efi` because
   shim's second-stage filename is fixed. grubnet's prefix is
   `(tftp,<server>)/grub`, so it fetches **`grub/grub.cfg`** by TFTP
   (its `grub/x86_64-efi/*.lst` probes 404 harmlessly).
4. `grub/grub.cfg` loads kernel + initrd over HTTP —
   `(http,10.40.0.1)/iso/vmlinuz`, `(http,10.40.0.1)/iso/initrd` — the
   same files and the same kernel command line as the BIOS chain (the
   `ds=` semicolon is quoted; it is GRUB's command separator).
5. Secure Boot held end-to-end: the kernel log attests
   `EFI stub: UEFI Secure Boot is enabled.` and
   `secureboot: Secure boot enabled`. Sandbox firmware was
   OVMF_CODE_4M.ms.fd + a writable copy of OVMF_VARS_4M.ms.fd (Microsoft
   keys pre-enrolled), q35 + SMM, pflash secure=on.
6. The installer fetches the ISO over HTTP, reads the autoinstall seed,
   and curtin installs the UEFI branch of the same user-data
   (`grub-efi-amd64`, `grub-efi-amd64-signed`, `shim-signed`,
   `efibootmgr`); install-grub writes the ESP and the NVRAM entry.
7. Late-commands fetch the same six payload files as the BIOS chain.
8. Reboot: the serial log contains exactly **one** PXE pass — OVMF then
   boots the installed `ubuntu` entry from disk. Network boot is no
   longer first.
9. First boot: cloud-init seed -> firstboot.sh -> nodes.yaml identity
   -> Node Console live on tty1: name `kestrel-vm` (from the MAC map),
   mode compute, pairing code displayed, WAITING TO JOIN.
10. Pairing: a sandbox instance of the shipped server
    (`freetalon.pairing`, commit 64306d9) on 10.40.0.1:80 with a test
    token from env and its store in the sandbox dir. The node's code
    was registered by the operator on the node's behalf (201; the
    shipped console is poll-only by design), the operator list showed
    it pending, and the console's own [2] -> [C] check polled
    `GET /pairing/<code>` -> 404 pending -> console stays
    "Not joined yet." (the waiting state). The full confirm flow was
    already E2E-proven with the endpoint build.

Findings that change the session plan — do not rediscover these live:

- **The ISO's grubx64.efi cannot netboot.** It has no `net/tftp.c` or
  `net/http.c` compiled in (verified in its strings): `net_bootp`
  configures an address, but no `(tftp,...)`/`(http,...)` device ever
  registers and no config is fetched — GRUB falls to a prompt. Use
  `grubnetx64.efi.signed` from the `grub-efi-amd64-signed` package
  (it carries both filesystems and the `(tftp)/grub` prefix
  behaviour). There is no amd64 netboot tarball for 24.04; the
  package is the source. `apt-get download grub-efi-amd64-signed`,
  extract, serve the `.signed` file as `grubx64.efi`.
- **dnsmasq TFTP refuses files that are not world-readable** (a 0640
  grub.cfg failed with "Permission denied" in the TFTP log while the
  file existed). Keep every TFTP payload 0644/0444.
- shim's `revocations.efi` 404 is expected; do not chase it.
- Pairing codes are easy to misread from a photographed console
  (this run: 0884 vs 0084). The poll shape is identical for unknown
  and pending codes (no existence oracle), so a mistyped registration
  still shows "pending" — at the session, read the code off the
  node's screen in person and cross-check the operator list, which
  shows the codes actually registered.
- Sandbox-only note: seeker7 currently exposes no KVM (SVM was left
  disabled by the BIOS 5021 flash reset), so this proof ran under
  QEMU TCG emulation (install ~23 min vs ~10 under KVM). Bare metal
  is unaffected; re-enabling SVM in seeker7's BIOS restores KVM for
  future sandbox work.

Production payload state after this proof: `tftp/` carries
`shimx64.efi`, `grubx64.efi` (the grubnet build), a pristine
`grubnetx64.efi.signed` copy, `mmx64.efi`, and `grub/grub.cfg`;
`dnsmasq.conf`'s efi64 branch now boots `shimx64.efi`. At the live
session, start the pairing server bound to the segment
(`FREETALON_PAIRING_HOST=10.40.0.1 FREETALON_PAIRING_PORT=80`, token
from env, never in the payload tree) before nodes reach the console's
pairing check; nothing in the boot chain starts it.

## 12. Addendum 2026-11-24 — the OS image is a parameter

The fleet is hardware-agnostic by design (NUC 11, NUC 9, 4x4 smalls, HP
mini). The OS layer gets the same treatment: no payload in this tree
hardcodes an Ubuntu version. `os-image.env` is the single source of
truth (version, ISO filename, URL, sha256); `render-os-image.py`
generates the version-bearing payloads from `templates/`, `--check`
fails on drift, and `OS-IMAGE-MANIFEST.md` lists every substitution
point.

Current pin: **Ubuntu Server 24.04.5** — the image §9 and §11 proved
end-to-end in QEMU (2026-11-18 / 2026-11-20). §1's "Target OS" names
this pin, not a commitment.

Refresh path — next LTS (26.04, April 2026): swap the values in
`os-image.env`, drop the new ISO into `http/iso/`, extract its
vmlinuz/initrd, render + `--check` + `--verify-iso`, then re-run the
§11 QEMU proof before imaging any node. Nothing else changes: the boot
chain, seeds, node console and pairing flow carry no version strings
(grep-verified 2026-11-24; firstboot and apply-mode name packages only —
`docker.io`, `budgie-desktop`, `lightdm` — stable across LTS releases).

## 13. Addendum 2026-11-27 — the fleet update channel

The pairing-join (§6) deliberately leaves a node with no root channel:
the fleet SSH account is unprivileged, sudo is password-locked, and
the console offers no shell. That posture is the product's security
story — but it also meant no fix could ever reach a joined node
(node #1 carried a 2-minute boot stall and a wrong reported MAC for
exactly this reason). The update channel closes the gap through the
one component that already runs as root and already talks to the
control side: the node console itself.

**Shape.** The console's background thread polls
`GET http://10.50.0.1/fleet/updates/<machine-id>` (the fleet segment;
the pairing base stays on the provisioning segment, pre-join). The
control side answers with a bundle: a manifest (version, target
files, SHA-256 per file, optional `reboot_after_apply`) plus the file
bytes. Publishing is an operator CLI on seeker7
(`python -m freetalon.pairing.updates publish`); there is no HTTP
publish route, so the node segment can only ever read.

**Trust.** The manifest's canonical JSON is signed with the fleet
Ed25519 key (OpenSSH SSHSIG, `ssh-keygen -Y sign`, namespace
`freetalon-update`) — the same keypair whose public half the pairing
bundle installs as the node's SSH credential. The node verifies the
signature against `/etc/freetalon/fleet-pubkey` (installed at imaging
time; it is a public key, so the cleartext segment is fine) and every
file's hash before staging anything. Unsigned or mismatched bundles
are ignored and logged. Targets are confined to an allowlist
(`/usr/local/lib/freetalon/*`, `/etc/netplan/*.yaml`,
`/etc/freetalon/*`) as defense in depth behind the signature. The
private key never leaves seeker7 and follows the pairing.env 0600
pattern; no new secret class exists.

**Apply.** Stage → probe (a staged console must run and report the
manifest's console version; staged netplan must pass
`netplan generate`) → back up every touched file → arm a 90-second
rollback (systemd-run + `update-rollback.sh` + a pending record) →
swap → restart the console service → the new console confirms at
startup, which deletes the pending record and disarms the rollback.
If confirmation never comes, the rollback restores the backups and
the node reports `rolled-back`; that version is never retried (a
fixed bundle ships under a new version). A bundle's netplan set
replaces the node's netplan files wholesale, with removed files
backed up like everything else. Outcomes are reported back
(`POST /fleet/report`) and kept in the fleet state file — the
dashboard's view of who runs what. Server side:
`freetalon/pairing/updates.py` (`FleetStore`) + `/fleet` routes in
`server.py`, live only when `FREETALON_FLEET_DIR` is set, served on
the fleet segment by the `freetalon-fleet` unit (10.50.0.1:80) with
its own inert pairing store — two server processes never share the
pairing store file, because records are held in memory and saved
whole.

**Bootstrap.** A node that joined before the channel existed has no
updater and — by the design above — no remote way to get one. The
one-time bootstrap is the installer shell (the same physical door as
the erase pre-wipe): boot the provisioning stick, open the shell,
run `curl -fsS http://10.50.0.1/fleet/bootstrap.sh | bash`. It
installs exactly the console, the rollback script, and the public
key into the installed system, prints a recon block for the runbook
photo, and from the next boot the node updates itself. Node #1
(freetalon-6438) is the bootstrap case; every later node is born
with the channel via the autoinstall payload.

**Known limits (v1).** The rollback timer is a transient systemd
unit; a reboot inside the 90-second window loses it (the new console
still confirms at startup if it is healthy). Reports are the node's
own account of itself — informational, on a sealed segment, under
the same unauthenticated node posture as pairing registration.
