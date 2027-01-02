# OPS-CLI-DOMAIN-WIRING — Wire 6 Landed Domain CLIs into `ops_cli` (21 -> 27 Domains)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/92 (`dev/ledger-ops-cli-domain-wiring-2027-01-02`, tip `a4dd5f9c8f`)
- **Base:** `main` (`03b37359`)
- **Classification:** `FAST_PATH_ISOLATED` (ASK-4 Fast-Path Candidate; same surface & class as fast-landed PR #86)
- **Date:** 2027-01-02 02:19 PT

## Summary
Wires **6 landed `main` domain CLIs** into `freetalon.fleet.ops_cli` (`21 -> 27` domains, `6 -> 9` categories), making them discoverable and executable via `freetalon ops <domain>` with zero eager cross-module imports:

- **`interface`:**
  - `browser-view` (`freetalon.browser_view.__main__:main`)
  - `computer-use` (`freetalon.computer_use.__main__:main`)
- **`storage`:**
  - `storage` (`freetalon.storage.__main__:main`)
- **`workloads`:**
  - `finance` (`freetalon.finance.__main__:main`)
  - `osint` (`freetalon.osint.__main__:main`)
  - `research` (`freetalon.research.__main__:main`)

*(Note: `freetalon.installpath.__main__` is intentionally excluded because its `main()` is a 0-argument env-configured `serve_forever()` daemon rather than an `argv`-parsing CLI.)*

## Files Changed
- `freetalon/fleet/ops_cli.py`
- `tests/test_fleet_ops_cli.py`

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`: **PASS (`0.084s`)**.
- `python3 -W error -m unittest tests.test_fleet_ops_cli -v`: **13/13 PASS × 5 consecutive runs** (`0.107s`–`0.296s` unittest time, `0.424s`–`0.955s` wall, `0` warnings, `0` errors), including live `doctor --json` and live `<domain> --help` dispatch across all 6 newly wired CLIs.
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- Secrets & loopback literal scan: **CLEAN (`0` hits)**.
- Zero file overlap with open PRs `#87`, `#88`, `#89`, and `#91`.
