# NODE-ADMIN-BUNDLE — Signed-Bundle Node-Admin Payloads (`node-admin.v1`)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/48 (`#48`)
- **Branch:** `dev/ledger-node-admin-bundle-2027-01-01` (off `main` `90cc349`)
- **Head SHA:** `d9713c1`
- **Board Item:** `BOARD.md` §5 BACKLOG — *ROOT-CHANNEL DOWNSTREAM LEGS* (Ask 0l resolved 2026-12-29: extend signed-bundle channel with node-admin payloads, signature-or-nothing)

## Summary of Changes (100% Additive, Zero File Overlap with Open PRs `#27`, `#29`–`#47`)
- `docs/node-admin-bundle-design.md`: Design slice covering threat model (no interactive `sudo` on nodes, deliberately dumb root `node_console`), canonical `node-admin.v1` envelope, all three downstream legs, and atomic apply/rollback invariants.
- `freetalon/fleet/node_admin.py`: Pure-stdlib, standalone-safe `NodeAdminBundle` / `NodeAdminOperation` / `sign_bundle_hmac` / `make_hmac_verifier` (key-rotation keyring) / `verify_bundle_signature` (signature-or-nothing + canonical `payload_sha256`), strict validators & builders for Leg 1 (`ntp_config` timesyncd/chrony drop-ins), Leg 2 (`systemd_unit` durable `pool-rpc`/`llama-server` system units with deterministic `daemon-reload` -> `enable` -> `reload`/`restart`), and Leg 3 (`framebuffer_capture` bounded `/dev/fbN` snapshot with fresh per-bundle `capture_detail` reset), `NodeAdminApplier` (target-node, expiry, strictly monotonic anti-replay `sequence`, atomic temp+`fsync`+`os.replace` writes, `root_dir` staging), and runnable CLI (`python3 -m freetalon.fleet.node_admin demo|verify`).
- `tests/test_node_admin_bundle.py`: 6 hermetic `unittest` cases covering signature-or-nothing rejection, anti-replay/expiry/target guards, Leg 1 NTP + injection rejection, Leg 2 durable systemd unit + key rotation, Leg 3 framebuffer capture + fresh `capture_detail` reset, and CLI round-trips.

## Scoped Local Verification
- `python3 -m py_compile freetalon/fleet/node_admin.py tests/test_node_admin_bundle.py`: **PASS**.
- `python3 -W error -m unittest tests.test_node_admin_bundle -v`: **6/6 PASS x 5 consecutive runs** (`~0.23s/run`, zero warnings).
- `python3 -W error -m freetalon.fleet.node_admin demo`: **PASS** (`status: ok`, 3 operations applied cleanly in staging tempdir).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

## Stewbert review — 2027-01-01 07:16 PT (keeper)
Scoped unittest PASS at the exact tip d9713c1: tests.test_node_admin_bundle 6/6 OK. ACCEPTED pending train; train position 23, behind #47. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
