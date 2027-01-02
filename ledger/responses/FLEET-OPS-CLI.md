# FLEET-OPS-CLI — Unified Lazy-Loaded Operator CLI (`ops_cli`)

- **Date:** 2027-01-01 23:18 PT (`2027-01-02T07:18Z`)
- **PR:** [#80](https://github.com/inertiald/FreeTalon/pull/80) (`dev/ledger-fleet-ops-cli-2027-01-02` -> `main`, branched off `c7b6ef66`)
- **Status:** `READY_FOR_REVIEW` (**ASK-4 Fast-Path Candidate** — 100% additive, zero shared-machinery edits, zero file overlap)

## Summary
Wires 9 newly landed standalone operator CLIs on `main` (`power`, `node-admin`, `cluster`, `cliff-edge`, `pool-preflight`, `cpu-thermal`, `ops-watch`, `runtime`, `disk-headroom`) behind a single discoverable, lazy-loaded, pure-stdlib entrypoint (`python3 -m freetalon.fleet.ops_cli <domain> [args...]`) with built-in `list [--json]` and `doctor [--json] [--domains ...]` meta-commands.

## Files Added
- `freetalon/fleet/ops_cli.py`
- `tests/test_fleet_ops_cli.py`

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`: **PASS**
- `python3 -W error -m unittest tests.test_fleet_ops_cli -v`: **9/9 PASS x 5 consecutive runs** (`0.003s`–`0.005s`, `0` warnings, `0` errors)
- Secrets scan: **CLEAN**
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
