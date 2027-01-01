# Self-Pulled Board Gap: Install Pathway Slice 2 — Dashboard Install Panel & Device Revoke UI (PR #37)
- **Status:** `READY_FOR_REVIEW`
- **Branch:** `dev/ledger-install-panel-slice2-2027-01-01` (off `main` `c709d6d`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/37
- **Source:** `BOARD.md` §6 INTAKE (2026-12-29: *"Install pathway remainder — slices 2–3"*) + `docs/install-pathway-design.md` (§1, §3, §4, §6, §8, §9)
- **Date:** 2027-01-01 04:03 PT

## Scope (100% Disjoint from PRs #25–#36)
- `freetalon/installpath/panel.py` (pure stdlib, zero new dependencies):
  - `build_install_plan(target, host_os, ...)`: Answers *"Is this the computer you would like to install FreeTalon on?"* across all 4 design targets (`this_keep_os`, `this_whole_disk`, `this_partition`, `another_computer`) and all 3 host OSes (`linux`, `macos`, `windows`), emitting exact §6 *fetch -> verify SHA-256 -> confirm device twice -> write -> eject* commands without scripting destructive disk writes automatically.
  - Dual-boot (`this_partition`) prepends OS-native shrink guidance (`diskmgmt.msc` / Disk Utility / GParted) and explicitly records rejection of unsigned BCD/grub4dos ISO chainloading (§3).
  - `ProvisioningWindowController`: Thread-safe, clock-injectable bounded-TTL controller with injectable `start_fn`/`stop_fn` hooks, MAC address normalization/validation, `desktop | compute` mode validation, and per-window CSPRNG seed-gate key (`k-<hex>`, returned once on `start()`, prefix-only in status snapshots).
  - `list_claimed_devices(store)` / `revoke_claimed_device(store, device_id)`: Clean facade over Slice 1's `MobileTokenStore`.
- `freetalon/installpath/__init__.py`: Re-exports Slice 2 panel API alongside Slice 1 symbols.
- `dashboard.py`: Adds the **Paired Mobile Devices** (list + Revoke button) section and **Install Pathway** panel (target selector, host-OS selector, live per-OS step cards, and Start/Stop Provisioning Window controls) directly below the Slice 1 QR card, wrapped defensively and keeping `dashboard.py` strictly localhost-only.
- `tests/test_installpath_panel.py`: 8 hermetic `unittest` cases covering all 4 targets x 3 OSes, §6 media commands, dual-boot shrink + BCD rejection, seed-gate + MAC registration, `MobileTokenStore` list/revoke round-trip, `ProvisioningWindowController` TTL lifecycle, and `dashboard.py` AST + wiring verification.

## Local Verification
- `python3 -m py_compile freetalon/installpath/panel.py freetalon/installpath/__init__.py dashboard.py tests/test_installpath_panel.py`: **PASS**.
- `python3 -W error -m unittest tests.test_installpath_panel tests.test_installpath_tokens tests.test_dashboard_secret -v`: **24/24 PASS** (`0.055s`, zero warnings — 8 new + 14 existing token-store + 2 existing dashboard secret hygiene tests).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.
