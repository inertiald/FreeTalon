# Pool-RPC Wedge Durable Fix — `ExecStartPre` Preflight & Real-Generation Canary

**Closes:**
- `BOARD.md` §6 INTAKE (2026-12-29): *Pool-rpc wedge recurs by construction — durable fix*
- `BOARD.md` §6 INTAKE (2026-12-31): *Pool crashes on first inference after idle-healthy restart — RPC wedge recurs on the serving path*

## 1. Root Cause
When `llama-server` on `seeker7` (`pool-llama.service`) dies ungracefully (hard reboot, `SIGKILL`, or crash), the remote `ggml-rpc-server` processes on fleet nodes (`9c00` `10.99.0.10:50052`, `9c2c` `10.99.0.14:50052`) remain parked on the dead client's TCP connections and never return to `accept()`.

When `pool-llama.service` restarts:
1. `GET /health` on `:8081` can return `200 OK` at **idle** without exercising the remote RPC send path.
2. On the **first real inference request** (`POST /v1/chat/completions`), `llama-server` hits the stale RPC sockets, aborts (`ABRT in rpc_dispatcher::send`), and enters a restart loop.

## 2. Durable Architecture (`freetalon/recovery/pool_preflight.py`)
1. **Pool-Start Preflight (`ExecStartPre` — Candidate (a)):**
   - Before `llama-server` launches, `run_pool_start_preflight()` restarts `freetalon-pool-rpc.service` on every configured RPC leg (with strict hostname/unit validation and `shell=False`) and polls each leg until a fresh TCP `accept()` succeeds within a bounded timeout.
   - `render_pool_llama_dropin()` emits the exact systemd drop-in (`/etc/systemd/system/pool-llama.service.d/10-rpc-preflight.conf`) invoking `python3 -m freetalon.recovery.pool_preflight preflight ...`.
2. **Real-Generation Inference Canary (`run_inference_canary`):**
   - Replaces idle-only `/health` checks with a bounded real-generation proof:
     1. Snapshot `MainPID` (optional `get_pid_fn`).
     2. Confirm pre-request `GET /health` returns HTTP `200`.
     3. Issue a minimal deterministic `POST /v1/chat/completions` (`max_tokens=16`, `temperature=0.0`, `stream=False`) and verify non-empty assistant content (and optional expected substring).
     4. Confirm `MainPID` is unchanged (catches silent crash-and-restart during the request).
     5. Confirm post-request `GET /health` still returns HTTP `200`.
3. **Ordered Recovery Sequence (`recover_serving_pool`):**
   - Enforces the proven recovery order with zero human intervention:
     `forensic capture (optional)` -> `stop pool-llama` -> `restart RPC legs + verify TCP accept` -> `start pool-llama` -> `wait /health` -> `run_inference_canary`.
   - Complements `freetalon/recovery/pool_watchdog.py` (passive TCP + `/slots` wedge detection) by supplying the active start-time preflight and post-recovery real-generation proof.

## 3. Deployment on `seeker7`
Generate and install the systemd drop-in:
```bash
python3 -m freetalon.recovery.pool_preflight render-dropin \
  --leg 9c00=10.99.0.10:50052 \
  --leg 9c2c=10.99.0.14:50052
```
Then run the live acceptance proof: ungracefully kill `llama-server`, observe `ExecStartPre` reset both RPC legs and verify TCP `accept()`, and confirm `python3 -m freetalon.recovery.pool_preflight canary --base-url http://localhost:8081` passes with `pid_unchanged=true`.
