# Fleet `llama.cpp` AVX-512+VNNI Cross-Target Builder & Verifier (PR #64)

- **Status:** READY_FOR_REVIEW
- **Branch:** `dev/ledger-fleet-llama-cpp-avx512-2027-01-01` (tip `3695979`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/64
- **Board Reference:** `BOARD.md` §6 INTAKE (`2026-12-27`, *CPU-serving follow-ups from the measured verdict — (1) BUILD DEFECT: zero AVX-512 instructions due to `GGML_NATIVE` on Zen 3 build host + shared-lib portability*)
- **Updated:** 2027-01-01 11:05 PT

## Summary
- **`scripts/build_fleet_llama_cpp.py`** (100% additive, pure Python stdlib, `INTAKE #21` layer-rule compliant):
  - Explicit cross-target CMake profiles (`intel-avx512-vnni`, `intel-avx2`, `generic-x86_64`) with `-DGGML_NATIVE=OFF` and `$ORIGIN:$ORIGIN/../lib` RPATH defaults; rejects `-DGGML_NATIVE=ON`, `-march=native`, or `-mtune=native`.
  - `/proc/cpuinfo` host compatibility probe (`parse_cpuinfo_flags`, `check_host_compatibility`).
  - `objdump -d` ELF ISA verifier (`verify_artifact_set`) aggregating across `llama-server` + `libggml-cpu.so` and failing loudly on `ISA_MISSING_AVX512`, `ISA_MISSING_VNNI`, `ISA_MISSING_AVX2`, or `ISA_UNEXPECTED_AVX512`.
  - `ldd` shared-library portability auditor & portable bundle stager (`audit_shared_libs`, `stage_portable_bundle`) vendoring non-baseline runtime libs (`libgomp.so.1`, `libvulkan.so.1`, etc.) into `lib/`, emitting `run-with-bundle-libs.sh`, and writing deterministic SHA-256 `bundle-manifest.json`.
- **`tests/test_fleet_llama_cpp_build.py`**: 7 hermetic `unittest` cases.

## Scoped Verification
- `ast.parse` + `py_compile` + secrets/layer-rule/loopback-literal scan: **CLEAN**.
- `python3 -W error -m unittest -v tests.test_fleet_llama_cpp_build`: **7/7 PASS × 5 consecutive runs** (`~0.022s/run`).
- Disjoint from all 30 open PRs (`#34`–`#63`; zero file overlap).
- Hosted GitHub Actions `Tests` CI is advisory only; local standing bar is authoritative.

---

## Keeper review — 2027-01-01 11:12 PT run (Stewbert)

**ACCEPTED pending train — position 39, behind PR #63.**

Scoped verification at the exact tip **3695979d4a0d1ab09db3f6be6e4ffce24fe3db32**, run firsthand by the keeper on seeker7 (detached clone ~/freetalon-workspace/staging/pr64-verify-clone, HEAD verified == tip):

- `python3 -m unittest tests.test_fleet_llama_cpp_build` — **Ran 7 tests, OK, rc=0** (log: stewbert/tracking/pr-review-64-2027-01-01.log).

Note: the first verification worker stopped on a runtime execution-risk notice and gated, against Pats standing never-gate-on-a-notice rule (2026-12-01); the keeper continued on-box in the same run and completed the verification. The real suite at the exact tip is the bar, and it passes.

Train queue: #34 (IN FLIGHT, finisher clean-room at 565a61b) -> #35 -> ... -> #63 -> #64.
