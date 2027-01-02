# RESIDENCY-RESET-GUARD — Teardown-Aware Ollama Residency Reset (`>=120s` Bound)

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** `#87` (`https://github.com/inertiald/FreeTalon/pull/87`)
- **Branch:** `dev/ledger-residency-reset-guard-2027-01-02` (off `main` `7f88b730`, tip `9a3dd9ae`)
- **Date:** 2027-01-02 01:04 PT
- **Source INTAKE:** Stewbert Response #76 (`stewbert/tracking/taskb-validation-relaunch-2027-01-02.md`) — Task B run 338 aborted at the 30s residency bound while a 17.9 GB `llama.cpp` runner was still tearing down after a 21-min session (`expires_at` already rewritten into the past).

## Changes
- **`freetalon/screening/launch_guards.py`** (`b6cacdff`):
  - Adds `OllamaResidentEntry`, `ResidencyResetResult`, `parse_ollama_timestamp()` (handles `Z`, UTC offsets, and 9-digit Go nanosecond timestamps), `fetch_ollama_ps_entries()`, `request_ollama_unload()` (`POST /api/generate` with `keep_alive=0`), and `reset_ollama_residency()`.
  - Default poll bound `>=120s` (`DEFAULT_RESIDENCY_TIMEOUT_S = 120.0`, `DEFAULT_RESIDENCY_POLL_INTERVAL_S = 2.0`, `DEFAULT_RESIDENCY_REISSUE_INTERVAL_S = 15.0`).
  - Treats past `expires_at <= now` as in-progress teardown; aborts early only on refreshed future `expires_at` (external reload/contention); re-issues unload every `~15s` while still listed in `/api/ps`.
  - Adds CLI subcommand `python3 -m freetalon.screening.launch_guards reset-residency`.
- **`tests/test_screening_launch_guards.py`** (`9a3dd9ae`):
  - Adds 7 hermetic unit tests (6 -> 13 total) covering default bounds, nanosecond timestamp parsing, >30s past-`expires_at` teardown with 15s re-issues, refreshed-future-expiry aborts, timeout/transient-error reporting, and CLI JSON output.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/screening/launch_guards.py tests/test_screening_launch_guards.py`: **PASS**.
- `python3 -W error -m unittest tests.test_screening_launch_guards -v`: **13/13 PASS x 5 consecutive runs** (`1.304s`–`1.558s` unittest time, `0` warnings, `0` errors).
- Live CLI `--help` smoke (`--help`, `reset-residency --help`, `wait-batch --help`): **3/3 PASS (`rc=0`)**.
- **PR-scoped coupling hazards in touched files:** **0** (pure stdlib; zero `os.environ`/`mkdtemp`/`chdir`/`sys.modules`/`/tmp` mutations; zero production Python reverse importers of `freetalon.screening.launch_guards` on `main` `7f88b730`).
- Secrets & loopback scan: **CLEAN**.
- Disjointness: zero file overlap with open PRs `#84`, `#85`, `#86`.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
