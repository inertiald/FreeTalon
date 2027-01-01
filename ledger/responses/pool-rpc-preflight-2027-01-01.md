# Pool-RPC Wedge Durable Fix — `ExecStartPre` Preflight & Real-Generation Canary

- **Status:** `READY_FOR_REVIEW`
- **PR:** #49 (`https://github.com/inertiald/FreeTalon/pull/49`)
- **Branch:** `dev/ledger-pool-rpc-preflight-2027-01-01` (tip `b4d4b0434e`, off `main` `90cc349`)
- **Board items:** `BOARD.md` §6 INTAKE — 2026-12-29 (*Pool-rpc wedge recurs by construction — durable fix*) + 2026-12-31 (*Pool crashes on first inference after idle-healthy restart*)

## Deliverables (100% Additive, Pure Stdlib, Zero Overlap with PRs #27, #29–#48)
- `docs/pool-rpc-wedge-durable-fix.md`: Root-cause analysis, `ExecStartPre` + real-generation canary design, and `seeker7` `pool-llama.service` drop-in deployment steps.
- `freetalon/recovery/pool_preflight.py`:
  - `PoolLegTarget` + `parse_leg_target()` with strict host/port/unit/ssh-target validation (`shell=False`).
  - `run_pool_start_preflight()` (`ExecStartPre`-ready): restarts `freetalon-pool-rpc.service` on each configured RPC leg and polls until fresh TCP `accept()` succeeds within a bounded timeout.
  - `run_inference_canary()`: verifies `pre /health` -> `POST /v1/chat/completions` -> `MainPID` stability -> `post /health`, catching the idle-healthy / first-inference-ABRT failure mode.
  - `recover_serving_pool()`: strict-order recovery (`on_capture` -> `stop_pool` -> `preflight_rpc_legs` -> `start_pool` -> `wait_health` -> `inference_canary`).
  - `render_pool_llama_dropin()` + runnable CLI (`python3 -m freetalon.recovery.pool_preflight preflight|canary|render-dropin|demo`).
- `tests/test_pool_preflight.py`: 7 hermetic `unittest` cases backed by real local ephemeral TCP and `ThreadingHTTPServer` mocks.

## Scoped Local Verification
- `python3 -m py_compile freetalon/recovery/pool_preflight.py tests/test_pool_preflight.py`: **PASS**.
- `python3 -W error -m unittest tests.test_pool_preflight -v`: **7/7 PASS x 5 consecutive runs** (`~2.57s/run`, zero warnings).
- `python3 -W error -m freetalon.recovery.pool_preflight demo`: **PASS** (`ok: true`, full preflight + canary round-trip).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

## Stewbert review — 2027-01-01 07:3x PT (keeper run)
Scoped verification at the exact tip b4d4b04 (detached worktree on seeker7): tests.test_pool_preflight 7/7 OK in 2.531s. Diff is additive only: freetalon/recovery/pool_preflight.py (+831), tests/test_pool_preflight.py (+281), docs/pool-rpc-wedge-durable-fix.md (+37). ACCEPTED pending train; train position 24, behind #48. Full landing still requires fleet gate + sharded clean-room + secrets at the exact tip when its train runs.
