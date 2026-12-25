# FreeTalon

A local openclaw hive, security hardened and hardware optimized.

## Install (front door)

The one-command desktop install — checks your environment, fetches
and pins the release, and brings up the dashboard:

```bash
# Linux / macOS
curl -fsSL https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.sh | sh
```

```powershell
# Windows — Win+R, then paste (installs into WSL2's Ubuntu):
powershell -c "irm https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.ps1 | iex"
```

Then open the dashboard at http://127.0.0.1:7860. Its **Mobile
Module** card shows a QR code — "QR for mobile app (ONLY WORKS ON
LOCAL NETWORK/WIFI)" — that pairs a phone on the same WiFi with
your instance (start the module server it names:
`python3 -m freetalon.installpath`). No app store, no account.

Installing FreeTalon *as* a machine's OS instead — whole disk or a
partition, from prepared media or over the network — and the trust
design behind the QR bootstrap are specified in
`docs/install-pathway-design.md`. The manual, hash-pinned flow
below remains fully supported.

## Obtaining the release

FreeTalon is distributed as source from its public Git repository. There is
no separate release tarball or installer download.

```bash
git clone https://github.com/inertiald/FreeTalon.git
cd FreeTalon
```

Pin the exact revision you intend to install and record it before running
anything; an install is only reproducible against a named commit:

```bash
git checkout <commit>          # the revision named by your install plan
git rev-parse HEAD             # must print exactly that commit
```

To verify a checkout against a reference archive hash supplied with your
install plan (for example a frozen baseline manifest), compare:

```bash
git archive HEAD | sha256sum
```

with the recorded archive SHA-256 for the same commit. If the two hashes
differ, stop: you do not have the release you planned to install.

## Network allow-list

A fresh install needs outbound HTTPS (TCP 443) to the hosts below, and
nothing else. Anything not obtainable from the release plus these named
hosts is out of scope for a clean install.

| Host | Used for |
|---|---|
| `github.com` | Cloning the release (above) |
| `pypi.org`, `files.pythonhosted.org` | `pip` install of the pinned, hash-checked packages in `requirements.txt` |
| `registry-1.docker.io`, `auth.docker.io`, `production.cloudflare.docker.com` | Docker Hub image pulls (pinned images in `docs/approved-dependency-baseline.md`) |
| `mcr.microsoft.com` | Playwright base image (browser profile only) |
| `cdn.playwright.dev` | Chromium download for `--enable-browser` (optional) |
| `registry.ollama.ai` | Model pulls (`ollama pull`, see Model provisioning) |
| `api.nasdaq.com` | Collector project data source only (see The collector project) |

The dependency policy itself — which packages and images may come from
these hosts, pinned how — is `docs/approved-dependency-baseline.md`.

## 5-minute local UI


Golden path on a fresh Ubuntu-like machine with Python 3 and Docker available:

Debian/Ubuntu hosts need the venv package for their Python first (`sudo apt install python3.12-venv` on Ubuntu 24.04); venv creation fails without it.

```bash
python3 installer.py --yes
python3 dashboard.py
```

Then open:

```text
http://127.0.0.1:7860
```

One-command variant:

```bash
python3 installer.py --yes --start-ui
```

What the installer does:
- creates or reuses `./.venv`
- installs pinned Python dependencies into that venv
- generates `.env` and `docker-compose.yml`
- detects Docker/GPU support and falls back to CPU-safe compose defaults when needed
- optionally prepares local Playwright + Chromium with `--enable-browser`

`python3 dashboard.py` is the supported UI start command after install. It will reuse the project venv automatically, so you do not need to remember `source .venv/bin/activate`.

## Setup modes

| Mode | Command | Use for |
|---|---|---|
| Local UI | `python3 installer.py --yes --mode ui` | NiceGUI dashboard on localhost |
| Local API/CLI | `python3 installer.py --yes --mode api` | `python -m freetalon.cli ...` workflows |
| Docker only | `python3 installer.py --yes --mode docker` | Compose and GPU/runtime validation only |
| Full | `python3 installer.py --yes --mode full` | UI + API + Docker defaults |

## Docker / GPU notes

- NVIDIA hosts use `runtime: nvidia` in generated compose instead of CDI-only reservations.
- If an NVIDIA GPU is present but Docker lacks the `nvidia` runtime, the installer warns early and generates CPU-safe compose output instead of leaving `docker compose up -d` to fail later.
- AMD hosts keep the ROCm path when `/dev/kfd` and `/dev/dri` are available; otherwise the installer falls back to CPU mode.
- If Docker or the Docker Compose plugin is missing, the local UI/API path still works.

## Model provisioning

The installer does not download any model. It generates a `docker-compose.yml`
whose `ollama` service runs the pinned image
`ollama/ollama:0.40.16@sha256:910d0d8107b538fb0894e63163eb195de0cc7aefcbc666dc62d3b18f71124592`
(ROCm variant on AMD hosts) with model storage in the `freetalon-ollama-models`
volume and the API on `127.0.0.1:11434`. Provision the model named by your
configuration explicitly. For example, the incumbent/control model is:

```bash
docker compose up -d ollama
docker compose exec ollama ollama pull qwen3.8:27b
curl -s http://127.0.0.1:11434/api/tags
```

- Code default: `bms2-s22` — the intake, content-generation, and
  screening/host-profile default. The installer does not provision or register
  that model. Before relying on the defaults, verify `/api/tags` contains
  `bms2-s22` (or `bms2-s22:latest`), or set the component model variables below
  to a provisioned tag.
- `qwen3.8:27b` is an explicit incumbent/control alternate, not the default.
  Its pull is ~17.7 GB; verify the entry in `/api/tags` reports digest
  `aaee06c39dcf2437cde036998d960e1fc1494b8191be7cc9657d01e509097813`.
  If the digest differs, the registry served a different artifact than the
  one this documentation was written against; record the digest you got. If
  using it, set `FREETALON_OLLAMA_MODEL=qwen3.8:27b` and
  `CONTENT_OLLAMA_MODEL=qwen3.8:27b` so no component silently seeks the code
  default instead.
- Which endpoint and model a component uses is environment configuration,
  never code: `FREETALON_OLLAMA_BASE_URL` / `FREETALON_OLLAMA_MODEL` for the
  intake/planner and screening host profile, `CONTENT_OLLAMA_MODEL` for
  content draft generation, `FREETALON_CRITIC_OLLAMA_BASE_URL` /
  `FREETALON_CRITIC_OLLAMA_MODEL` for the critic, and
  `FREETALON_FORMATTER_OLLAMA_BASE_URL` / `FREETALON_FORMATTER_OLLAMA_MODEL`
  for the formatter. A fleet node normally points `FREETALON_OLLAMA_BASE_URL`
  at the model host instead of pulling its own copy.
- Local weights: `models/` carries Gemma 3 12B safetensors
  (`Gemma3ForConditionalGeneration`, bf16, 5 shards, ~24 GB total) and the
  repo-root `Modelfile` (`FROM /workspace/models`) builds a local Ollama
  model from them inside the container, where the checkout is mounted at
  `/workspace`. Verify the shards before use:

  | File | SHA-256 |
  |---|---|
  | `model-00001-of-00005.safetensors` | `01494477bbf6be7a69fcb7c479c73374fedb18fef070124fe5d7908d4edd92b5` |
  | `model-00002-of-00005.safetensors` | `45b05b89b985f082255f615605562b6438821a942fe6ab4aef9122c91f841bd9` |
  | `model-00003-of-00005.safetensors` | `053c6e2a0873554c49da07d18b46a38d6cc2229b769dee681c6768c467c4a217` |
  | `model-00004-of-00005.safetensors` | `fe29b138bed8038b370f69a3e2d82e4d330038db583da4754a531414b36ee4b6` |
  | `model-00005-of-00005.safetensors` | `2ba472881b4e33fecc3c30370e177d7bc5ac97c3675e84313930f0b1736ad3e3` |

  The upstream source of these weights is not recorded in the repository;
  treat the hashes above as the verification of record.

## Optional local browser automation


To prepare host-side Playwright for `claw_browser.py`:

```bash
python3 installer.py --yes --enable-browser
```

That installs the pinned Playwright Python package and Chromium browser binaries automatically.

To also build the local Docker images used by claw profiles:

```bash
python3 installer.py --yes --enable-browser --build-images
```

## The collector project

FreeTalon the product runs *projects*; the collector is the first project
and the acceptance workload for a clean install. It is not part of the
product release: a project is declared by its own contract artifact, and
the runtime executes only what the contract declares.

The collector as it runs in production today:

- **Identity:** `market-data-collector` — a self-collected market-data panel.
- **Declared source:** the Nasdaq public API (`https://api.nasdaq.com`,
  keyless, browser user-agent required). It is the *only* source. Fallback,
  gap-fill, and blending from any other source are prohibited by the
  project contract, in all layers.
- **Symbols (12):** SPY, QQQ, DIA (etf); AAPL, MSFT, NVDA, AMZN, GOOGL,
  META, TSLA, AMD, AVGO (stocks).
- **Schedule** (`CRON_TZ=America/New_York`, weekdays): snapshot at 12:30,
  daily close at 17:00, driven by cron entries running the collector
  script; session eligibility follows the project's pinned calendar
  artifact, not the weekday pattern alone.
- **Data layout:** appends rows to its declared corpus files
  (`daily.jsonl`, `snapshots.jsonl`) under the project data directory and
  logs to `collector.log` beside them. Every row carries its source
  identity (`nasdaq-api`) and provenance (`self-collected`); there is no
  separate state file — stored-ness is derived from the corpus itself.
- **Completeness:** per trigger, each symbol ends in exactly one terminal
  disposition — `row_written`, `no_data_explicitly_confirmed`, or
  `unresolved_escalated`. A missing or malformed response is never counted
  as no-data. A session is complete only at 12/12 terminal dispositions
  with zero unresolved.

## Operations lifecycle

- **Start / stop / inspect (hive):** `./.venv/bin/python -m freetalon.cli
  start | stop | status | health`. UI: `python3 dashboard.py` (foreground;
  stop with Ctrl-C). Containers: `docker compose up -d` /
  `docker compose down`.
- **Persistence:** the hive persists task state to
  `~/freetalon-workspace/hive-state.json` and the structured audit stream
  to `audit.log` in the same workspace (paths are config fields
  `state_path` / `audit_log_path`). State is reloaded on start; a state
  file that fails to load is logged as `state.load_failed` in the audit
  log and the hive starts empty rather than crashing. No systemd unit is
  shipped; reboot persistence is the operator's choice (for example a
  user service wrapping the commands above, or `docker compose` with a
  restart policy the operator adds).
- **Backup:** stop the hive, then copy `~/freetalon-workspace/` (state +
  audit), the checkout's `.env`, and any project data directories (for
  the collector, its corpus files). Restore is the same copy back,
  followed by `status` / `health`.
- **Upgrade:** `git checkout <new commit>` in the checkout, re-run
  `python3 installer.py --yes`, restart. The installer is idempotent: it
  reuses `./.venv` and regenerates `.env` / `docker-compose.yml`.
- **Uninstall / deletion:** `docker compose down -v` (the `-v` removes
  the `freetalon-ollama-models` volume and with it all pulled models),
  stop the hive, then delete the checkout and `~/freetalon-workspace/`.
  Deleting one *project* never requires touching product source: stop its
  schedule (for the collector, its cron entries), then delete its
  declared data paths (corpus + logs). Nothing else in the system reads
  project data.

## Stall and restart recovery

**Feed stall (collector).** If the declared source stalls, the collector
records the gap and retries only the declared request, bounded. It never
substitutes another source. The project contract's escalation timeline,
which the operator executes today, is: T+15m — warning, owner notified;
T+30m — formal structured incident with evidence; T+2h — critical; a
second consecutive missed expected session requires an explicit continuity
decision by the owner. (On the production box, escalation past the log
line is still operator-performed; the timeline above is the contract's,
and following it by hand is the documented procedure until the runtime
owns it.)

**Controlled restart.** 1) `./.venv/bin/python -m freetalon.cli stop`;
confirm with `status`. 2) Restart with `start` (and `docker compose up -d`
if containers were stopped). 3) Verify recovery: `health` and `status`
answer, the tail of `audit.log` shows the state load with no
`state.load_failed` event, and persisted tasks are present in `status`
output. Task lineage recorded by the orchestrator
(`freetalon/orchestrator/lineage.py`) is append-only and survives the
restart; inspect it and the audit log before resuming scheduled project
work. 4) For the collector, confirm the next scheduled trigger writes
rows with the declared source identity before declaring recovery complete.

## Current state vs vision (gap analysis)


### What previously existed
- Docker-oriented claw orchestration primitives (`orchestrator.py`, `resource_manager.py`, `claw_browser.py`)
- NiceGUI dashboard shell (`dashboard.py`)
- Installer scaffolding (`installer.py`)

### What was missing for **local openclaw hive**
- No cohesive local hive runtime with queue/scheduler semantics
- No task retries/backoff/cancellation lifecycle model
- No worker heartbeat/liveness model and status API for a full hive loop
- No single CLI path for start/stop/status/submit workflows

### What was missing for **security hardened**
- No strict central config validation
- No authenticated API boundary for task operations
- No standardized payload sanitization boundary for task submission
- No structured security/audit event stream with secret redaction

### What was missing for **hardware optimized**
- No explicit host capability model connected to adaptive scheduler sizing
- No bounded queue tied to computed runtime capacity
- No benchmark to show tuning effect
- No documented optimization knobs tied to runtime behavior

## Implemented architecture (MVP-complete local hive)

```text
CLI (freetalon.cli)
  ├─ start/stop/status/health/submit/cancel
  └─ local authenticated HTTP API
       ├─ HiveController (scheduler + worker pool)
       │    ├─ retries + backoff + cancellation
       │    ├─ heartbeat/liveness tracking
       │    └─ persisted task state
       ├─ Security boundary (auth + payload sanitization)
       └─ Audit logging (structured JSON events)
```

## Quickstart (local API/CLI)

1. Run the installer:
   ```bash
   python3 installer.py --yes --mode api
   ```
2. Set API token (required):
   ```bash
   export FREETALON_API_TOKEN='change-me-local-token'
   ```
3. Start hive daemon:
   ```bash
   ./.venv/bin/python -m freetalon.cli start
   ```
4. Health + status:
   ```bash
   ./.venv/bin/python -m freetalon.cli health
   ./.venv/bin/python -m freetalon.cli status --token "$FREETALON_API_TOKEN"
   ```
5. Submit task:
   ```bash
   ./.venv/bin/python -m freetalon.cli submit --token "$FREETALON_API_TOKEN" --action echo --text "hello hive"
   ./.venv/bin/python -m freetalon.cli submit --token "$FREETALON_API_TOKEN" --action docker_claw --code "print('hello from docker claw')"
   ```
6. Stop daemon:
   ```bash
   ./.venv/bin/python -m freetalon.cli stop
   ```

## Docker quickstart

After `python3 installer.py --yes --mode docker` or `--mode full`:

```bash
docker compose up -d
docker compose --profile browser up -d
```

Use the browser profile only after preparing the local browser image path (`python3 installer.py --yes --enable-browser --build-images`) or when your workflow specifically needs browser automation.

## Why the installer-first flow is the supported default

- `dashboard.py` depends on NiceGUI, so the installer provisions the venv and dependencies first.
- Docker/browser features have host-specific prerequisites, so the installer validates them up front and prints deterministic next steps.
- The CLI/API workflow remains available and unchanged once the environment is prepared.

## Trusted dependency baseline

- Python runtime dependencies are pinned to exact versions with SHA256 hashes in `requirements.txt`.
- External container images are pinned by immutable digest in `docker-compose.yml` and Dockerfiles.
- Local images use explicit version tags: `trusted-python-base:1.0.0` and `freetalon-claw-browser:1.0.0`.
- Policy and allowlisted sources are documented in `docs/approved-dependency-baseline.md`.
- Automated policy check:
  ```bash
  python scripts/check_trusted_dependencies.py
  ```

## Security hardening controls

- Strict config schema validation (`freetalon/config.py`, Pydantic)
- Deny-by-default auth on status/metrics/task APIs (shared token required)
- Input validation/sanitization for all task payloads (`freetalon/security.py`)
- Secret loading from env/secret file with explicit token redaction in logs
- Structured audit log (`audit.log`) for start/stop/auth failures/task actions

## Hardware optimization controls

- Host CPU/memory/GPU capability detection (`freetalon/hardware.py`)
- Adaptive worker-pool and bounded queue sizing from host capacity
- Optional acceleration fast-path tagging when libs (cupy/torch/numba) are present
- Runtime knobs: `worker_cap`, `queue_multiplier`, `poll_interval_seconds`
- Benchmark script:
  ```bash
  python scripts/benchmark_hive.py
  ```

## Capability matrix (before → after)

| Capability | Before | After |
|---|---:|---:|
| Local runnable hive loop | Partial | ✅ |
| Multi-worker scheduler | ❌ | ✅ |
| Retries/backoff/cancel/status | ❌ | ✅ |
| Heartbeat/liveness | ❌ | ✅ |
| Strict config validation | ❌ | ✅ |
| Authenticated task API | ❌ | ✅ |
| Payload sanitization | Partial | ✅ |
| Structured audit logging | ❌ | ✅ |
| Adaptive host-aware tuning | Partial | ✅ |
| Benchmark for tuning effect | ❌ | ✅ |
| Deterministic tests | ❌ | ✅ |

## Hardening checklist

- [x] Bind API to localhost by default
- [x] Require token for sensitive endpoints
- [x] Validate all task payload fields
- [x] Bound queue and worker concurrency
- [x] Redact token in logs
- [x] Persist and recover task state

## Known limitations / next steps

- Single-node local deployment only (no distributed cluster federation yet)
- Token auth is single-shared-secret (can evolve to mTLS or multi-role local ACL)
- Retry policy is exponential-like linear backoff (`backoff * attempt`), can be extended with jitter
- Existing Docker-focused modules remain available but are not yet integrated with the new local API runtime

## Roadmap — distributed and parallel compute

Detailed design in [ADR 0002](docs/adr/0002-distributed-parallel-compute.md).

| Capability | Status |
|---|---|
| Ring topology (ring-allreduce, peer-to-peer task flow) | 📋 Planned |
| Star topology (coordinator + worker fan-out) | 📋 Planned |
| RDMA transport (InfiniBand / RoCE v2 / iWARP, opt-in) | 📋 Planned |
| Pipeline parallelism (`pipeline_parallel_size` parameter) | 📋 Planned |
| Tensor parallelism (`tensor_parallel_size` parameter) | 📋 Planned |
| vLLM inference engine (vendored, SHA256-pinned, quarterly CVE audit) | 📋 Planned |
| DeepSpeed training engine (vendored, SHA256-pinned, quarterly CVE audit) | 📋 Planned |
| NCCL collective backend (system or vendored, version-documented) | 📋 Planned |
| Pydantic config schema for all parallelism/topology knobs | 📋 Planned |
| Extended `health` endpoint covering GPU/NCCL worker status | 📋 Planned |

Supply-chain policy for all new frameworks: same as existing OpenClaw-parity model — copy a
point-in-time release, pin every dependency with a SHA256 hash, add to
`docs/approved-dependency-baseline.md`, and gate updates behind a PR with an advisory-database clear.
