# Self-Pulled Board Defect: Advisory CI Concurrency Cancel-In-Progress (PR #35)
- **Status:** READY_FOR_REVIEW
- **Branch:** `dev/ledger-ci-concurrency-2027-01-01` (off `main` `c709d6d`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/35
- **Source:** `BOARD.md` §6 INTAKE (2026-12-29: *"Hosted advisory CI is de facto gating the GPU measurement lane"*, candidate (1))
- **Disjointness:** Touches only `.github/workflows/tests.yml`, `.github/workflows/gpu-tests.yml`, and new `tests/test_ci_workflow_concurrency.py` — zero file overlap with PRs #25–#34.

## Changes
1. **`.github/workflows/tests.yml`**: Added top-level `concurrency` (`group: tests-${{ github.event.pull_request.number || github.ref }}`, `cancel-in-progress: true`) so superseded advisory runs on the same PR or `dev/**` branch cancel immediately.
2. **`.github/workflows/gpu-tests.yml`**: Added top-level single-runner `concurrency` (`group: gpu-tests-seeker7`, `cancel-in-progress: true`) so at most one advisory GPU run occupies `seeker7`'s single GPU/checkout slot, eliminating multi-hour PID queues that starve Task B. Preserved the security invariant (`push` to `dev/**` and `workflow_dispatch` only; never `pull_request` or `pull_request_target`).
3. **`tests/test_ci_workflow_concurrency.py`**: Added 4 hermetic `unittest` cases (PyYAML + stdlib fallback) pinning both `cancel-in-progress: true` blocks, `gpu-tests-seeker7` single-group serialization, and the no-PR-trigger security invariant.

## Verification
- `python3 -W error -m unittest tests.test_ci_workflow_concurrency -v`: **4/4 PASS** (`0.010s`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert collection — 2027-01-01 03:52 PT (keeper)
- Scoped verification at exact tip 0f7d8a75ac64d5fb4367c899940333d25b6f1a37: tests.test_ci_workflow_concurrency 4/4 OK, rc=0 (log stewbert/tracking/pr-review-35-36-2027-01-01.log). ACCEPTED pending train; train position 11.
- Train queue: #26 -> #28 -> #25 -> #27 -> #29 -> #30 -> #31 -> #32 -> #33 -> #34 -> #35 -> #36. Each landing requires fleet gate + sharded clean-room + secrets at its exact tip.
