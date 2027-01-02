# FAST-PATH-LAZY-DISPATCHER — PR #94 (`scripts/fast_path_classifier.py`)

- **Date:** 2027-01-02 02:49 PT
- **Branch / PR:** `dev/ledger-fast-path-lazy-dispatcher-2027-01-02` -> `main` (`03b37359`), **PR #94** (`https://github.com/inertiald/FreeTalon/pull/94`), tip `2d5cae472ab2`
- **Status:** `READY_FOR_REVIEW` (ASK-4 `FAST_PATH_ISOLATED` candidate)

## Context
In Stewbert Response #82 (`02:32 PT`), PR #92 (`freetalon/fleet/ops_cli.py`, 21 -> 27 domains) was accepted fast-path, with a classifier note:
> re-running the PR-body classifier command reproduced `COUPLING_HAZARDS: 0` but printed `VERDICT: BATCH_GATE_COUPLED` solely because `freetalon/cli.py` reverse-imports `ops_cli`.

Separately, Batch 7 (`test_pairing_chirp.py`, PR #90) and PR #93 (`test_pairing_gossip.py`, `test_pairing_chirp_wiring.py`) addressed parallel-shard port-collision flakes caused by hardcoded static UDP/TCP ports in tests.

## Changes
1. **`scripts/fast_path_classifier.py`** (commit `c65c76ef0844`):
   - Splits `RepoImportGraph` into eager (module/class scope) vs. lazy (function-local `def`/`async def`) reverse imports (`_extract_imported_modules_split`, `eager_reverse_imports`).
   - Adds `LAZY_DISPATCHER_SHARED_PATHS = ("freetalon/cli.py",)` and `RepoImportGraph.transitive_coupling_reverse_importers()`: lazy function-local dispatch edges into `freetalon/cli.py` (e.g. `cmd_ops` -> `freetalon/fleet/ops_cli.py`) stay `FAST_PATH_ISOLATED` (recorded in `FileVerdict.lazy_dispatcher_importers`) while `select_scoped_tests()` still pulls `tests.test_cli` into `scoped_test_modules`.
   - Preserves `BATCH_GATE_COUPLED` for eager `cli.py` imports, direct `cli.py` edits, and all eager/lazy reverse imports from core shared machinery (`looping/`, `planning/`, `judging/`, `api.py`, `hive.py`, etc.).
   - Adds `hardcoded_static_port` (`severity="high"`) hazard detection in `_TestCouplingVisitor` for `*.bind((host, <1024..65535>))` and server/gossip listener calls (`GossipService`, `HTTPServer`, `ThreadingHTTPServer`, `TCPServer`, `UDPServer`, `NodeConsole`, `start_server`, `create_server`, `run_server`, `serve_forever`) passing static non-zero ports, while allowing `port=0` and free-port variables.
2. **`tests/test_fast_path_classifier.py`** (commit `2d5cae472ab2`):
   - Adds 3 hermetic unit tests (16 total) covering lazy CLI dispatcher classification + `tests.test_cli` selection, eager/orchestrator safety preservation, and static-port vs. ephemeral-port hazard detection.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile scripts/fast_path_classifier.py tests/test_fast_path_classifier.py`: **PASS**
- `python3 -W error -m unittest tests.test_fast_path_classifier`: **16/16 PASS x 5 consecutive runs** (`0.093s`–`0.112s`, `0` warnings, `0` errors)
- `python3 scripts/fast_path_classifier.py --files scripts/fast_path_classifier.py tests/test_fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets & loopback-literal scan: **CLEAN (`0` hits)**
- Zero file overlap with open PRs `#87`, `#88`, `#89`, `#91`, `#92`, `#93`.
