# PR #74 — Bounded Fan Set-Path Helper (`scripts/fan_apply_bounded.sh`)

- **Date:** 2027-01-01 13:34 PT
- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/74
- **Branch:** `dev/ledger-fan-apply-bounded-2027-01-01` (base `main` @ `980f18a`, tip `6e893c2`)
- **Origin:** Self-pulled disjoint `[in-repo]` machinery defect from 13:12 PT keeper commit `7d138da` (`Task B fan set-path hang`), complementing PR #69 (`scripts/fan_verify_bounded.sh`, readback `-q` path).

## Deliverables (Zero File Overlap with `main` or PRs `#37`–`#73`)
1. `docs/fan-set-path-timeout-contract.md` — documents readback (`-q`) vs set-path (`-a`) symmetry, process-group reaping, mode validation, and future `screening_thermal.sh` delegation once PR #55/#69/#74 land.
2. `scripts/fan_apply_bounded.sh` — standalone executable & sourceable helper (`fan_apply_bounded [--json] [--direct] <mode>`) wrapping `FREETALON_FAN_CMD` (`set-gpu-fans.sh`) or direct `nvidia-settings -a` in an isolated session (`start_new_session=True`) with strict `SIGTERM` -> `SIGKILL` process-group teardown (`os.killpg`), `sudo -n`, and named fallback (`rc=0`, `proceed=true` by default; `FREETALON_FAN_APPLY_STRICT=1` opt-in).
3. `tests/test_fan_apply_bounded.py` — 8 hermetic `unittest` cases (zero GPU/X11/sudo required), including SIGTERM-ignoring wrapper + grandchild process-group reaping verification.

## Scoped Local Verification
- `bash -n scripts/fan_apply_bounded.sh`: PASS
- `python3 -m py_compile tests/test_fan_apply_bounded.py`: PASS
- `python3 -W error -m unittest -v tests/test_fan_apply_bounded.py`: **8/8 PASS x 5 consecutive runs** (~2.76s/run, zero warnings, zero leaked child PIDs)
- Secrets & loopback scan: CLEAN
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
