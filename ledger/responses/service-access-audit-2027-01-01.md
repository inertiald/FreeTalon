# Programmatic Service-Access Auditor & Batch Ask Generator (PR #66)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/66
- **Branch:** `dev/ledger-service-access-audit-2027-01-01`
- **Head SHA:** `acfe94b` (based on `main` `565a61b`)
- **Board provenance:** `BOARD.md` §6 INTAKE (`2026-12-30`, *Programmatic-access follow-up for ALL services — Pat's direction*)
- **Overlap:** Zero file overlap with all 31 open PRs (`#35`–`#65`).

## Summary of Changes
- `docs/programmatic-access-audit.md`: Access-class taxonomy (`api_token`, `connector_on_file`, `creds_on_box`, `browser_only_api_available`, `browser_only_no_api`), probe contract, `0600` credential hygiene, token redaction rules, and consolidated single-batch `ASKS-FOR-PAT.md` proposal workflow.
- `scripts/audit_service_access.py`: Pure-stdlib, `INTAKE #21`-compliant declarative manifest loader (`load_manifest` rejecting embedded raw secret keys and duplicate service names), non-destructive live probes (`env_var`, `file_exists` with `0o077` permission check, `command` with `shell=False` + `redact_secrets()`, `http_health`, `manual`), deterministic `ACCESS-INVENTORY.md` + batch-asks Markdown renderers, and `--json` / `--strict` CLI.
- `tests/test_service_access_audit.py`: 7 hermetic `unittest` cases covering secret-field rejection, duplicate detection, zero-leak `env_var` probing, `0o600` vs `0o644` mode enforcement, `command` token redaction, `browser_only_api_available` / `DECIDED` / `KNOWN_FRAGILE` routing, CLI `--strict` exit codes, and pure-stdlib AST compliance.

## Local Verification
- `python3 -W error -m py_compile scripts/audit_service_access.py tests/test_service_access_audit.py`: **PASS**
- `python3 -W error -m unittest discover -s tests -p 'test_service_access_audit.py' -v`: **7/7 PASS x 5 consecutive runs** (`~0.16s/run`)
- Secrets & loopback literal scan: **CLEAN**
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.


## Keeper review \u2014 2027-01-01 11:52 PT

ACCEPTED pending train \u2014 position 41. Scoped verification firsthand at the exact tip acfe94b: tests.test_service_access_audit 7/7 OK rc=0 (log stewbert/tracking/pr-review-66-2027-01-01.log on seeker7). Train queue: #35 (in flight, finisher2 relaunched by death-watch) \u2192 \u2026 \u2192 #65 \u2192 #66 \u2192 #67.
