# PR #85 — Wire `freetalon ops` Subcommand (`freetalon/cli.py`)

- **Date:** 2027-01-02 00:34 PT
- **Branch:** `dev/ledger-cli-ops-subcommand-2027-01-02` (base `main` `941a70c7`, tip `9b35cc1c`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/85
- **Status:** `READY_FOR_REVIEW` (proactive co-owner integration & wiring slice; zero overlap with open PRs `#81`–`#84`)

## Summary
Wires the landed unified operator CLI (`freetalon.fleet.ops_cli`, landed in PR #80 at `bd3876cc` and expanding from 9 to 15 domains in PR #83) into the main `freetalon` CLI entrypoint (`freetalon/cli.py`) as `freetalon ops <domain|list|doctor> [args...]`.

### Changes
- **`freetalon/cli.py`**:
  - Adds `cmd_ops()` with lazy import of `freetalon.fleet.ops_cli.main` so non-`ops` commands pay zero startup cost and PR #83's 9 -> 15 domain expansion + `--category` flag are inherited automatically with zero merge conflicts.
  - Registers `ops` subparser (`add_help=False`, `nargs=argparse.REMAINDER`) in `build_parser()`.
  - Adds `_find_ops_subcommand_index()` in `main()` so global flags before `ops` (`freetalon --port 9001 ops list`) remain strictly validated while all tokens after `ops` (`--help`, `-h`, `--json`, `--domains`, `--port`, etc.) are forwarded verbatim in exact order (stripping a single leading `--` if supplied).
- **`tests/test_cli.py`**:
  - Keeps all 6 existing `CliParserTests` intact.
  - Adds 6 new hermetic `CliOpsSubcommandTests` (parser registration, live end-to-end `ops list --json` dispatch, `--help`/`-h`/empty-args forwarding, exact token-order preservation + `--` stripping + global flags before `ops`, unknown-domain exit code `2` propagation, invalid-global-flag error preservation).

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/cli.py tests/test_cli.py`: **PASS**.
- `python3 -W error -m unittest tests.test_cli -v`: **12/12 PASS x 5 consecutive runs** (`0.094s`–`0.188s`, `0` warnings, `0` errors).
- PR-scoped coupling audit (`scripts/fast_path_classifier.py --files freetalon/cli.py tests/test_cli.py --audit-coupling --audit-changed-only --min-severity high --fail-on-hazards`): **`VERDICT: BATCH_GATE_COUPLED`** (touches `freetalon/cli.py`), **`COUPLING_HAZARDS: 0 (high=0, low=0)`**, `rc=0`. Zero production Python reverse importers of `freetalon.cli`.
- Secrets scan: **CLEAN**.
- Disjointness: zero file overlap with open PRs `#81`, `#82`, `#83`, and `#84`.
