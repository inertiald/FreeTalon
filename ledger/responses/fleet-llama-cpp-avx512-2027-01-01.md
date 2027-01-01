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
