# Self-Pulled Board Item — Fleet Storage Tier Phase 1 (Schema + Local CAS + Lineage Manifest)

- **Status:** `READY_FOR_REVIEW`
- **Date:** 2027-01-01 05:19 PT
- **Source:** `BOARD.md` §6 INTAKE (2026-12-18: *Fleet storage tier as a FreeTalon product domain*, Pat's 22:33 + 22:40 PT directives: declared needs via endpoint+schema never machine names, content-addressed SHA-256 artifacts, deterministic lineage manifest, user-configured bolt-on backends never Muse's VM, explicit hot/cold by declaration, non-destructive keep-set migration)
- **Branch:** `dev/ledger-storage-domain-phase1-2027-01-01`
- **PR:** https://github.com/inertiald/FreeTalon/pull/41
- **Head SHA:** `bd0e03c`
- **Disjointness:** 100% additive (`freetalon/storage/{__init__,schema,backend,migrator,__main__}.py`, `tests/test_storage_domain.py`); zero file overlap with PRs #25, #27–#40.

## Summary of Changes
1. **`freetalon/storage/schema.py`**:
   - `StorageClass` (`hot` / `cold`), `BackendKind` (`local_disk` / `fleet_pool` / `user_bucket`), `StorageNeed`, `ArtifactRecord`, and `ArtifactManifest`.
   - Declaration guards rejecting machine names and LAN IPs (`seeker*`, `freetalon-*`, `10.*`, `192.168.*`) in `endpoint`/`tenant`/`schema_uri`, and rejecting ephemeral VM paths (`/home/hatch`, `muse-vm`, `stewbert-vm`) in backend configs.
   - Order-independent `ArtifactManifest.manifest_sha256()` aligned with FreeTalon's deterministic artifact lineage.
2. **`freetalon/storage/backend.py`**:
   - `StorageBackend` ABC + pure-stdlib `LocalCASBackend` (`objects/sha256/<ab>/<cd>/<digest>`, atomic temp-file + `fsync` + `os.replace` writes, `index.json`, idempotent deduplication, on-disk SHA-256 tamper detection raising `IntegrityError`).
   - `configure_backend()` user-configured bolt-on factory (live for `local_disk`; validates Phase 2 `fleet_pool`/`user_bucket` configs).
3. **`freetalon/storage/migrator.py`**:
   - `verify_and_migrate_keep_set()`: non-destructive keep-set ingestion with dry-run mode, read-back SHA-256 verification, and `ArtifactManifest` emission (source files are never modified or deleted).
4. **`freetalon/storage/__init__.py` & `__main__.py`**:
   - Public exports + runnable CLI (`python3 -m freetalon.storage --root <dir> put|verify|list|manifest|migrate`).
5. **`tests/test_storage_domain.py`**:
   - 5 hermetic `unittest` cases covering schema/machine-name/ephemeral-VM guards, CAS put/get/dedup/verify/tamper detection, order-independent lineage manifests, non-destructive keep-set migration, and CLI round-trip.

## Verification Notes
- `python3 -m py_compile` on all 6 files: **PASS**.
- `python3 -W error -m unittest tests.test_storage_domain -v`: **5/5 PASS x 5 consecutive runs** (`~0.027s`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.
