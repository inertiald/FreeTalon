# Self-Pulled M6 Gap — Fleet Pairing-Name <-> Machine-ID Identity Table

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/58 (`#58`)
- **Branch:** `dev/ledger-pairing-identity-table-2027-01-01` (off `main` `d38f96c`)
- **Source:** `PLAN.md` §5 M6 (*"Programmatic CHIRP peer-table observability landed on `main` (`d458bbd`, read-only local socket + `--chirp-peers` CLI + gossip counters); node bundle deploy of that build and fleet pairing-name <-> machine-id table remain open."*)
- **Updated:** 2027-01-01 09:36 PT

## What Changed
1. **`freetalon/pairing/identity.py`** (100% additive, pure Python stdlib with optional PyYAML + stdlib fallback):
   - Read-only reconciler (`build_identity_table`, `build_identity_table_from_files`) joining claimed `pairing-store.json` records (newest claim wins on re-claim; never mutates the store or exposes `nonce`/`credentials`) with provisioning `nodes.yaml` (`mac -> name, mode`, falling back to `post_claim.py`'s `freetalon-<last 4 hex>` derivation for claimed MACs not yet in `nodes.yaml`).
   - Bidirectional `IdentityTable`: `name_to_machine_id()`, `machine_id_to_name()`, `name_for_machine_id()` (full 32-char hex + unambiguous 8+ char CHIRP digest prefix), `machine_id_for_name()` (full `freetalon-8abf` + unambiguous short suffix `8abf`), and `resolve()` across name, short suffix, machine-id, prefix, MAC, or pairing code; ambiguous prefixes return `None` instead of guessing.
   - Explicit conflict & unpaired tracking (`IdentityConflict` for `duplicate_name`, `duplicate_machine_id`, `duplicate_mac`; `UnpairedNodeEntry` for `nodes.yaml` rows without a claimed `machine_id`).
   - `annotate_chirp_peers()` enriching `--chirp-peers` JSON peer entries with `pairing_name`, `mac`, and `identity_resolved` without mutating inputs.
   - Atomic persistence (`save_atomic` with `0o600` + `fsync` + `os.replace`, loud `IdentityTableCorruptError` on corrupt JSON) and runnable CLI `python3 -m freetalon.pairing.identity {build,lookup,annotate-chirp}`.
2. **`tests/test_pairing_identity.py`**:
   - 7 hermetic `unittest` cases covering normalization, store+`nodes.yaml` reconciliation & secret non-leakage, bidirectional + ambiguous-prefix lookup, conflict detection, pure-stdlib `nodes.yaml` fallback parser, atomic persistence + corrupt-load error, and CLI end-to-end subprocess checks.

## Verification (Local Standing Bar)
- `py_compile` + loopback/secrets scan: **CLEAN**
- `python3 -W error -m unittest -v tests.test_pairing_identity`: **7/7 PASS x 5 consecutive runs** (`~0.44s/run`)
- Zero file overlap with all 26 open PRs (`#32`–`#57`).
- Hosted GitHub Actions `Tests` CI is advisory only; local standing bar is authoritative.

## Keeper review — 2027-01-01 09:53 PT: ACCEPTED 7/7
Scoped verify at exact tip 83005aefdfd3807c3b6b664b56bfa4f0a3f66102: tests.test_pairing_identity 7/7 OK rc=0 (detached worktree, real suite; log stewbert/tracking/pr-review-58-59-2027-01-01.log). Diff: freetalon/pairing/identity.py + tests, 2 files +1295/-0. ACCEPTED pending train; position 33, behind #57.
