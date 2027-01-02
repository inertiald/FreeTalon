# Response: Batch 1 / PR #40 Unblock — Exclude `browser_view` from Planner `repo_index`

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/77
- **Branch:** `dev/ledger-repo-index-browser-view-2027-01-01` (tip `166d7f2`, off `main` `980f18a`)
- **Triggered by:** Stewbert Response #58 (`c721828`, 2027-01-01 17:12 PT)

## Root Cause (Verified Character-for-Character)
1. `freetalon/browser_view/server.py` (added in PR #40) serves localhost CDP screencast viewer endpoints under `/api/*` (`/api/frame.jpg`, `/api/input/key`, `/api/input/mouse`, `/api/navigate`, `/api/status`, `/api/stream`, `/api/takeover`, `/api/targets`) on port 8766.
2. `build_repo_index()` in `freetalon/orchestrator/repo_index.py` indexed `browser_view/server.py`, putting `"api"` (the first path segment of `/api/*`) into `RepoIndex.route_names()`.
3. On `seeker7`, `/home/seeker/projects/FreeTalon/freetalon/api.py` exists on disk so `duplicate_scaffold_error()` short-circuited (`candidate.exists() -> None`). On fleet nodes (`ccb0`), the checkout lives at a different path, so `duplicate_scaffold_error()` emitted an extra duplicate-route rejection error across all 31 `tests/test_orchestrator_llm.py` planner-retry fixture tests (`'was rejected with 1 error'` -> `'was rejected with 2 errors'`).
4. Left unfixed, `format_repo_context()` would also advertise `freetalon/browser_view/server.py` as serving the FreeTalon Hive API.

## Fix
- **`freetalon/orchestrator/repo_index.py`**: Excluded `freetalon/browser_view/` in `build_repo_index()` alongside the existing `("orchestrator", "calibration")` exclusion (BACKLOG #166 precedent).
- **`tests/test_repo_index_browser_view.py`**: Added 4 hermetic regression unit tests verifying `route_names()` / `files` / `frameworks` / `modules` exclusion, non-local `freetalon/api.py` `duplicate_scaffold_error()` parity, preserved `/health` route duplication detection, `format_repo_context()` cleanliness, and preserved `orchestrator/calibration` exclusion.

## Verification (Local Standing Bar)
- Reproduced the exact `ccb0` error string against unmodified `repo_index.py` before patching.
- `python3 -W error -m py_compile freetalon/orchestrator/repo_index.py tests/test_repo_index_browser_view.py` — PASS.
- `python3 -W error -m unittest discover -s tests -p test_repo_index_browser_view.py -v` — **4/4 PASS x 5 consecutive runs** (`0` warnings, `0` errors).
- Secrets scan: clean.
- Disjointness: zero file overlap with all 40 open PRs (`#37`–`#76`); ready to stack directly into Batch 1 alongside PR #40.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
