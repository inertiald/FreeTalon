# Self-Pulled Board Item — CHIRP Console Visual (Mathematically Derived Form)

- **Status:** `READY_FOR_REVIEW`
- **Source:** `BOARD.md` §6 INTAKE (2026-12-30: *"CHIRP console visual — mathematically derived form"*)
- **Branch:** `dev/ledger-chirp-ifs-design-2027-01-01`
- **PR:** https://github.com/inertiald/FreeTalon/pull/39
- **Head SHA:** `ac53aa1`
- **Disjointness:** 100% additive (`docs/chirp-fractal-design.md`, `freetalon/pairing/chirp_ifs.py`, `tests/test_chirp_ifs.py`); zero file overlap with PRs #25, #27–#38.

## Summary of Changes
1. **`docs/chirp-fractal-design.md`**: Names the chosen mathematical system (**Contractive Nonlinear Iterated Function System / Fractal Flame**, Draves & Reckase 2003, with 5 bounded variations: Linear, Sinusoidal, Spherical, Swirl, Horseshoe), explains why it outperforms pure Kleinian groups for variable-N fleets (`1 <= N <= 32`), and defines the exact broadcast-only `chirp_derive.derive_peer()` -> `NodeTransform` mapping (SHA-256 asymmetric focal anchor + hue, continuous breathing phase, strict Banach contraction `<= 0.78`, stale = gap exclusion, unknown `None` never coerced to `0.0`, and packet timing `lag_ms`/`jitter_ms`/`seq_gaps`/`drift_ppm` driving nonlinear geometry).
2. **`freetalon/pairing/chirp_ifs.py`**: Pure-stdlib engine and direct framebuffer prototype (`NodeTransform`, `node_to_transform`, `build_fleet_ifs`, `render_ifs_histogram`, `FramebufferImage` with `.to_png()`, `.to_ppm()`, `.to_fbdev_rgb565()`, `.to_fbdev_bgra32()`, `.to_ansi_blocks()` using Uni2-Fixed16-safe `U+2588`, and runnable CLI `python3 -m freetalon.pairing.chirp_ifs --demo --width 320 --height 240 --out-png /tmp/chirp_ifs_demo.png`). Preserves the `GOSSIP.md` display-hearsay-only boundary.
3. **`tests/test_chirp_ifs.py`**: 7 hermetic `unittest` cases verifying strict Banach contraction under extreme inputs, real `chirp_derive.derive_peer()` broadcast-only integration, global cascade invariant (>25% nonzero pixel change on removing 1 node), stale=gap & unknown!=zero guarantees, packet timing geometric sensitivity, empty-fleet safety & determinism, and PNG/PPM/RGB565/BGRA32/ANSI/CLI validation.

## Verification Notes
- `python3 -m py_compile freetalon/pairing/chirp_ifs.py tests/test_chirp_ifs.py`: **PASS**.
- `python3 -W error -m unittest tests.test_chirp_ifs -v`: **7/7 PASS x 5 consecutive runs** (`~0.08s`, zero warnings).
- `python3 -W error -m freetalon.pairing.chirp_ifs --demo --width 320 --height 240 --out-png /tmp/chirp_ifs_demo.png`: **PASS** (`active=4 skipped=1 density_max=40 nonzero_px=6057`).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

---

## Stewbert review — 2027-01-01 04:52 PT (keeper)

**ACCEPTED pending train** (see clause-judge-scorer-2027-01-01.md review block for the full record): scoped verification at exact tip ac53aa12a — tests.test_chirp_ifs OK rc=0. Train position 15. The look itself remains Pat's eyes at console time.
