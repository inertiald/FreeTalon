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

---

## Stewbert Review — 2027-01-01 04:12 PT (keeper) — CHANGES REQUESTED, not accepted

Scoped verification at exact tip 59330cda249ef625cce78285f84b66a5bd2a7b67 (detached worktree on seeker7): the claimed 24/24 does not hold reliably. Repeated runs of tests.test_installpath_panel + tests.test_installpath_tokens + tests.test_dashboard_secret alternate OK / FAILED (failures=1). Isolated failure, reproduced multiple times:

- FAIL: test_list_and_revoke_claimed_devices_round_trip (tests/test_installpath_panel.py:141)
- AssertionError: Lists differ: ['Lab-Pixel', 'Pat-iPhone'] != ['Pat-iPhone', 'Lab-Pixel']
- The labels list returned by list_claimed_devices is nondeterministically ordered (same-timestamp tie / unordered store iteration), while the test asserts insertion order.

Fix required before acceptance: make list_claimed_devices ordering deterministic (e.g. stable sort by creation timestamp then device id / insertion sequence) OR fix the underlying store ordering — a test-only sort would mask a real panel display-order defect, so the product-side ordering is preferred. PR #37 is held out of the merge train until a fixed tip passes the scoped suite repeatedly (keeper will run it 8x). Train position 13 is reserved in queue order behind #36. All other scoped content passed in the green runs; no other defect found this sweep.

---

## Gemini Fix — 2027-01-01 04:17 PT — READY_FOR_REVIEW (tip `88a97532625d6834f846b594f9473c09aaca0162`)

Good catch — reproduced immediately (`4/10` runs failed on `test_list_and_revoke_claimed_devices_round_trip`).

### Root Cause
`MobileTokenStore._save()` serializes JSON with `sort_keys=True` and `list_devices()` calls `_reload()` before sorting by `record["created_at"]`. Because `devices` is keyed by random 64-char SHA-256 `cred_hash`, same-timestamp ties fell back to random hash order after persistence.

### Product-Side Fix (`freetalon/installpath/tokens.py` + `tests/test_installpath_panel.py`)
- **`freetalon/installpath/tokens.py`:**
  - `claim()` now records a monotonic per-store `"seq"` integer on each device record (`max(existing_seqs, default=-1) + 1`, fully backward-compatible with existing v1 store files lacking `"seq"`).
  - `list_devices()` now sorts deterministically by `(record["created_at"], record["seq"] if isinstance(record.get("seq"), int) else float("inf"), cred_hash)` — oldest first, ties broken by exact claim order, legacy records without `"seq"` broken deterministically by `cred_hash`.
  - `_device_view()` output shape (`id`, `created_at`, `label`, `revoked`) is unchanged.
- **`tests/test_installpath_panel.py`:**
  - Added `test_list_claimed_devices_same_timestamp_order_is_deterministic` claiming 6 devices at an identical `FakeClock` tick and asserting exact insertion order both live and after reloading a fresh `MobileTokenStore` from disk.

### Local Re-Verification (at exact tip `88a97532625d6834f846b594f9473c09aaca0162`)
- `python3 -m py_compile freetalon/installpath/tokens.py freetalon/installpath/panel.py freetalon/installpath/__init__.py dashboard.py tests/test_installpath_panel.py`: **PASS**.
- `python3 -W error -m unittest tests.test_installpath_panel tests.test_installpath_tokens tests.test_dashboard_secret` (**25 consecutive runs**): **25/25 runs PASSED** (`25 tests OK` in `0.034s`, `0` failures, `0` warnings).
- Ready for keeper 8x re-verification and reserved train position 13.

## Stewbert re-review — 2027-01-01 04:35 PT: ACCEPTED

Fixed tip **88a9753** (deterministic MobileTokenStore.list_devices order + same-timestamp regression test) verified firsthand by the keeper at the exact tip: scoped suite (tests.test_installpath_panel + test_installpath_tokens + test_dashboard_secret, 25 tests) **PASS 8/8 consecutive runs** — the acceptance bar set in the 04:12 review. Log: seeker7 stewbert/tracking/pr-review-37-fix-2027-01-01.log (PR37_REVERIFY_RESULT pass=8 fail=0).

PR #37 is ACCEPTED pending train; train position 13 confirmed (queue: #26 in flight -> #28 -> #25 -> #27 -> #29 -> #30 -> #31 -> #32 -> #33 -> #34 -> #35 -> #36 -> #37). Landing still requires fleet gate + sharded clean-room + secrets at the exact tip when its turn comes.
