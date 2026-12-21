# FreeTalon install pathway — design (2026-12-21)

Pat's direction, 2026-12-21: the install needs a pathway. GitHub is the
front door; a desktop user installs FreeTalon easily; the dashboard
shows a QR code + link that bootstrap the mobile dashboard module; the
mobile module is LAN-only and auto-updates; no app store and no Apple
Developer account anywhere in the path. The flow asks "Is this the
computer you would like to install FreeTalon on?", offers whole-disk
or partition, and gives per-OS commands to prepare install media.

This design is built ON the machinery that already exists and has
already provisioned the fleet — it is a front door for that stack, not
a second engine:

| Existing piece | Where | What the pathway reuses it for |
|---|---|---|
| GitHub distribution + release pinning (clone → named commit → `git archive HEAD \| sha256sum` vs recorded hash) | repo `README.md` | The front door's integrity rule. Bootstraps automate it, never bypass it. |
| `installer.py` (venv, deps, Docker profile, UI/API bring-up) | repo root | The desktop install itself. The pathway ends inside it. |
| `dashboard.py` (NiceGUI, 127.0.0.1:7860, localhost-only by design) | repo root | The desktop control surface: shows the QR card and (slice 2) the Install panel. It never becomes LAN-facing. |
| Pairing protocol + server (`freetalon/pairing`, CONTRACT.md) | `freetalon/pairing/` | The trust pattern for the QR claim (human sees a code on a physical screen → one-time claim → burn) and, in slice 2, the actual node-join for "another computer". |
| Fleet update channel (SSHSIG-signed bundles, namespace `freetalon-update`) | `freetalon/pairing/updates.py`, DESIGN.md §13 | The product's existing authenticated-update discipline; the mobile module's update design mirrors it (below). |
| Provisioning stack: iPXE + autoinstall + firstboot, seed gate (per-stick `k-<KEY>` + expected-node MAC registry) | `freetalon/provisioning/` | The bare-metal and fleet-node install targets, unchanged. |
| Mode flag `compute \| desktop` | DESIGN.md §7 | What an installed machine becomes; the pathway's targets land in one of these modes. |

## 1. The pathway, end to end

```
0. FRONT DOOR (desktop, from GitHub)
   Linux/macOS:  curl -fsSL https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.sh | sh
   Windows:      Win+R → powershell -c "irm https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.ps1 | iex"
   Both: environment checks → clone → pin the release commit → verify
   the archive hash → hand off to installer.py.

1. DASHBOARD UP (this machine, localhost)
   installer.py --yes → dashboard at http://127.0.0.1:7860.
   This machine is now a FreeTalon desktop instance (orchestrator
   role by default, per installer.py's existing role model).

2. MOBILE MODULE (phone, same WiFi/LAN)
   The desktop dashboard shows a card:
       "QR for mobile app (ONLY WORKS ON LOCAL NETWORK/WIFI)"
       [QR]  + the same URL as a tappable/copyable link.
   Scan → phone loads the module from THIS instance over the LAN →
   one-time claim → device credential → the module (a PWA) is
   installed to the home screen and auto-updates from the instance.

3. INSTALL TARGETS (from the dashboard's Install panel, slice 2)
   "Is this the computer you would like to install FreeTalon on?"
   - THIS computer, whole disk → media flow (§3), reboot, done.
   - THIS computer, a partition → shrink guidance per OS, then media.
   - ANOTHER computer → this instance opens a provisioning window:
     it serves the existing autoinstall/firstboot payloads and the
     pairing server; the target netboots (iPXE) or boots the stick;
     its screen shows a pairing code; the human confirms; it joins.
   - JUST RUN IT HERE → step 1 already did it.
```

## 2. The front door: bootstraps

`install.sh` / `install.ps1` are deliberately thin. Every decision
that can be tested lives in `installer.py` (Python, covered by the
suite); the bootstraps only (a) check the environment, (b) fetch,
(c) pin + verify, (d) delegate. A bootstrap that grows logic is a bug
in this design.

Environment checks (both): OS + arch (x86_64 / arm64), ≥ 10 GB free,
`git` present, Python ≥ 3.11 present (or the exact command that
installs it, printed, not run silently). Fetch: `git clone` of the
public repo into `~/FreeTalon` (or `%USERPROFILE%\FreeTalon` inside
WSL); if the directory exists and is a clean checkout of the same
remote, fast-forward instead. Pin: check out the newest release tag
if one exists, else `main`; print the full commit SHA. Verify: when
the release publishes an archive hash (the README's recorded-hash
rule), compare `git archive HEAD | sha256sum` and stop on mismatch —
the same rule a manual install follows today.

### Windows: the Win+R one-liner, evaluated

Pat's mumble — "win+R … shell check bash sh" — resolves to the
standard Windows bootstrap idiom: Win+R, then

```
powershell -c "irm https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.ps1 | iex"
```

`install.ps1` performs the "shell check" properly: Windows build,
64-bit, admin or not, disk space, and **WSL2 state**. Two doors:

- **WSL2 door (recommended front door on Windows).** If WSL2 with an
  Ubuntu distro is present, the script runs the Linux path *inside*
  it (clone → pin → `installer.py --yes`) and prints the dashboard
  URL; WSL2's localhost forwarding makes `127.0.0.1:7860` answer in
  the Windows browser. This is the true modern heir of Wubi (see
  §3): installed from inside the running OS, no media, no reboot
  into an installer, removable like an app. If WSL2 is absent, the
  script prints the exact enable commands (`wsl --install -d
  Ubuntu`, run elevated, reboot) and stops — it does not silently
  elevate, reboot, or reconfigure the machine.
- **Bare-metal door.** For FreeTalon *as the OS* on that machine,
  the script hands off to the media flow (§3): it can download and
  hash-verify the ISO, but writing the stick and rebooting stay
  deliberate human acts.

Honest limit: `install.ps1` is written to the same thinness rules
but is **not yet tested on a real Windows machine** (the lab has
none). It ships in slice 1 as the designed artifact; device proof
is a named later item, not a claim made here.

## 3. Install targets, and the Wubi question

Pat's recollection is Wubi: Ubuntu installed graphically from inside
a running Windows, then booted into. Wubi is dead for structural
reasons — it predates UEFI, does not support GPT/Secure Boot, and
Canonical discontinued it. Its *idea* survives in exactly two modern
forms, and the pathway uses both, each where it is honest:

| Target | Mechanism | Verdict |
|---|---|---|
| Run FreeTalon on this machine, keep the current OS | **WSL2** (Windows) / the front door itself (Linux, macOS) | The from-inside-the-running-OS path. Recommended default. |
| FreeTalon OS on this machine, **whole disk** | USB media → the existing autoinstall payload (unattended, no secrets in the chain) | Recommended for dedicated hardware. |
| FreeTalon OS on this machine, **a partition** (dual-boot) | OS-native shrink first (Disk Management / Disk Utility / GParted), then the same media with the partition layout variant | Supported, guided; the shrink is the human's, with exact per-OS steps (§5). |
| FreeTalon OS on this machine via a **BCD/boot-entry staged ISO** (EasyBCD/grub4dos class) | Chainload an ISO from the Windows boot manager | **Rejected.** Unsigned chainloading collides with Secure Boot (which this product keeps ON), breaks under routine Windows updates, and places an unauthenticated image in the boot path — the exact shape the provisioning design (§4 of the provisioning DESIGN) exists to refuse. |
| Another machine (fleet node) | The existing iPXE/autoinstall window + pairing join, hosted by this instance | Already built and proven on the fleet; the pathway only gives it a door. |

## 4. The QR bootstrap: trust design

The QR is a **bootstrap**, not a credential. It carries exactly one
URL:

```
http://<instance-LAN-IP>:<mobile-port>/mobile/bootstrap?t=<token>
```

- `token` is 128 bits from the system CSPRNG, **single-use, TTL
  600 s**, minted fresh each time the dashboard card is shown. The
  server stores only its SHA-256 hash — a leaked token store does
  not hand out live tokens.
- The trust anchor is the same one the node pairing protocol uses:
  **physical presence**. The QR is rendered only on the desktop
  dashboard (a localhost-only surface on the operator's own
  machine). Whoever can see that screen is the operator; the token
  is a capability that was only ever visible there.
- Claim: the phone opens the bootstrap URL (token *peeked*, not
  burned — a scanner prefetch must not consume it), the module page
  loads, and an explicit in-page action POSTs the claim. The claim
  burns the token and issues a **device credential**: 256 bits,
  delivered as an `HttpOnly; SameSite=Lax` cookie, stored
  server-side hashed, listed and revocable from the desktop
  dashboard (slice 2 UI; the store supports it in slice 1).
- After claim or TTL, a photographed QR is worthless. The QR never
  carries the operator pairing token, any fleet key, or anything
  that outlives setup.
- The LAN is the bootstrap's boundary, exactly as the provisioning
  segment is the pairing claim's: the copy says ONLY WORKS ON
  LOCAL NETWORK/WIFI because it only does. There is no cloud relay.

## 5. The mobile module and its updates

The module is a **PWA** (web manifest + service worker): installable
to the home screen from Safari/Chrome with **no app store, no Apple
Developer account, no signing identity** — the only store-free
installable surface that exists on iOS. It is served by a small
dedicated module server (`freetalon.installpath`, slice 1) bound to
the LAN, separate from the localhost desktop dashboard — the desktop
surface's localhost-only posture is a security property and the
pathway does not dilute it.

**Auto-update.** The instance is the update origin. The service
worker checks `/mobile/version` at launch and hourly; a newer
version triggers a fetch of the new shell, whose asset manifest
carries a SHA-256 per asset; the worker verifies every asset against
the manifest before swapping, and swaps only on next launch (never
mid-session). Trust chain: the phone trusts the instance it claimed
from (device credential + the §4 ceremony); the instance's own
integrity is the GitHub release pin from §2. If a future slice ever
serves the module from GitHub directly, that variant is only
permitted with an SSHSIG-signed version manifest (the
`freetalon-update` discipline from the fleet channel) and the
release public key pinned into the module at claim time — this is
specified now so the unsigned variant is never shipped by accident.

## 6. Per-OS command sets (outline; full text ships with slice 2's panel)

Media preparation, per host OS — the pattern is always
*fetch → verify SHA-256 → write → eject*, with the dangerous step
(device selection) spelled out and never scripted end-to-end:

- **Windows:** PowerShell `Invoke-WebRequest` for the ISO,
  `Get-FileHash` to verify; write with Rufus or balenaEtcher (GUI,
  named, with the exact settings); partition shrink via Disk
  Management (`diskmgmt.msc`) steps for the dual-boot target.
- **macOS:** `curl -O`, `shasum -a 256`, `diskutil list` →
  `diskutil unmountDisk` → `dd` (or Etcher), with the target disk
  identified by size + the confirm-it-twice wording the panel uses.
- **Linux:** `curl -O`, `sha256sum -c`, `dd`/`cp` to the device
  from `lsblk`, same confirm discipline.

Node target: the stick is a seed-gate citizen — per-stick
`k-<KEY>` path segment + expected-node registry, exactly as the
seed gate already works. Nothing about the media flow weakens it.

## 7. Reused vs new

Reused unchanged: installer.py, dashboard.py's server (one additive
card), the pairing protocol + server, the fleet update channel, the
whole provisioning tree, the seed gate, the mode flag.

New in slice 1: `install.sh`, `install.ps1`, and
`freetalon/installpath/` — `tokens.py` (one-time mobile token +
device credential store, pairing-store discipline: atomic 0600
writes, injected clock, hashes only), `qr.py` (pure-stdlib QR
encoder — byte mode, EC level M — with SVG + terminal renderers; no
new dependency, so the approved-dependency baseline is untouched),
`server.py` (the LAN mobile module server + `python -m
freetalon.installpath` entry that prints the bootstrap link and a
terminal QR), `assets/` (the PWA shell: bootstrap page, app,
service worker, manifest), and the dashboard's QR card. Tests:
`tests/test_installpath_{tokens,qr,server,scripts}.py`. The QR
encoder's matrices are cross-verified against an independent
implementation and pinned as fixtures, so the suite needs no QR
dependency either.

## 8. Slice plan

- **Slice 1 (built with this design):** the front door + the QR
  bootstrap + the module shell with a live status surface. A
  stranger on Linux/macOS can walk it end to end today.
- **Slice 2:** the dashboard Install panel ("Is this the computer…?")
  with the §6 media flows, provisioning-window hosting from the
  dashboard (pairing server + payloads + seed gate under one
  start/stop), and the device list/revoke UI.
- **Slice 3:** Windows proof on real hardware + WSL2-door
  automation; partition-layout autoinstall variant for dual-boot;
  phone-on-tailnet as the away-from-home answer (a decision for
  Pat, not a default).

## 9. Invariants this pathway inherits (never weakened)

Pairing only over the encrypted channel after the one-time claim;
no secrets in any boot chain; per-stick seed keys and expected-node
registry on install media; dark nodes keep a remote-recovery path
(the fleet update channel + rollback); the desktop dashboard stays
localhost-only; operator tokens are env-only, fail-closed, never
logged — the mobile token store follows the same rules.
