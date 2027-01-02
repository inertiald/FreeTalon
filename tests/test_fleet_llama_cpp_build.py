"""Hermetic unit tests for scripts/build_fleet_llama_cpp.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest


_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "build_fleet_llama_cpp.py"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("build_fleet_llama_cpp", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(spec.name)
    try:
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        if prev is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = prev
    return mod


MOD = _load_build_module()


_DISASM_AVX512_VNNI = """
  401000: 62 f1 7d 48 6f 07     vmovdqa64 (%rdi),%zmm0
  401006: 62 f2 75 48 50 c1     vpdpbusd %zmm1,%zmm1,%zmm0
  40100c: 62 f1 7d 49 6f 0f     vmovdqa64 (%rdi),%zmm1{%k1}
  401012: c5 fc 28 06           vmovaps (%rsi),%ymm0
"""

_DISASM_AVX2_ONLY = """
  401000: c5 fc 28 06           vmovaps (%rsi),%ymm0
  401004: c4 e2 7d b8 c1        vfmadd231ps %ymm1,%ymm0,%ymm0
"""

_DISASM_GENERIC = """
  401000: 48 89 e5              mov %rsp,%rbp
  401003: 0f 28 07              movaps (%rdi),%xmm0
"""

_CPUINFO_ZEN3_AVX2 = """
processor\t: 0
model name\t: AMD Ryzen 9 5950X
flags\t\t: fpu vme de pse tsc msr pae avx avx2 fma f16c

processor\t: 1
model name\t: AMD Ryzen 9 5950X
flags\t\t: fpu vme de pse tsc msr pae avx avx2 fma f16c
"""

_CPUINFO_INTEL_AVX512_VNNI = """
processor\t: 0
model name\t: Intel Core i9-11900KB
flags\t\t: fpu vme avx avx2 fma f16c avx512f avx512dq avx512bw avx512vl avx512_vbmi avx512_vnni

processor\t: 1
model name\t: Intel Core i9-11900KB
flags\t\t: fpu vme avx avx2 fma f16c avx512f avx512dq avx512bw avx512vl avx512_vbmi avx512_vnni
"""


class FleetLlamaCppBuildTests(unittest.TestCase):
    def test_cmake_args_explicit_avx512_vnni_and_forbids_native(self):
        args = MOD.build_cmake_args("intel-avx512-vnni", "/src/llama.cpp", "/bld/avx512")
        self.assertIn("-DGGML_NATIVE=OFF", args)
        self.assertIn("-DGGML_AVX512=ON", args)
        self.assertIn("-DGGML_AVX512_VNNI=ON", args)
        self.assertIn("-DGGML_AVX512_VBMI=ON", args)
        self.assertIn("-DGGML_RPC=ON", args)
        self.assertIn("-DGGML_VULKAN=OFF", args)
        self.assertEqual(MOD.validate_cmake_args(args), [])

        # Passing GGML_NATIVE=ON or -march=native must be rejected loudly
        with self.assertRaises(ValueError):
            MOD.build_cmake_args(
                "intel-avx512-vnni",
                "/src",
                "/bld",
                extra_args=["-DGGML_NATIVE=ON"],
            )
        with self.assertRaises(ValueError):
            MOD.build_cmake_args(
                "intel-avx512-vnni",
                "/src",
                "/bld",
                extra_args=["-DCMAKE_CXX_FLAGS=-O3 -march=native"],
            )
        # Missing explicit -DGGML_NATIVE=OFF is also flagged
        self.assertTrue(MOD.validate_cmake_args(["cmake", "-DGGML_AVX512=ON"]))

    def test_host_cpu_compatibility_distinguishes_zen3_and_intel_avx512(self):
        zen3_flags = MOD.parse_cpuinfo_flags(_CPUINFO_ZEN3_AVX2)
        zen3_rep = MOD.check_host_compatibility("intel-avx512-vnni", zen3_flags)
        self.assertFalse(zen3_rep.compatible)
        self.assertIn("avx512f", zen3_rep.missing_flags)
        self.assertIn("avx512_vnni", zen3_rep.missing_flags)
        self.assertEqual(zen3_rep.recommended_profile, "intel-avx2")

        intel_flags = MOD.parse_cpuinfo_flags(_CPUINFO_INTEL_AVX512_VNNI)
        intel_rep = MOD.check_host_compatibility("intel-avx512-vnni", intel_flags)
        self.assertTrue(intel_rep.compatible)
        self.assertEqual(intel_rep.missing_flags, ())
        self.assertEqual(intel_rep.recommended_profile, "intel-avx512-vnni")

    def test_verify_artifact_set_catches_zero_avx512_zen3_downgrade(self):
        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "llama-server"
            bin_path.write_bytes(b"\x7fELFdummy")

            # AVX2-only build fails intel-avx512-vnni verification
            bad = MOD.verify_artifact_set(
                "intel-avx512-vnni",
                [bin_path],
                objdump_runner=lambda _p: _DISASM_AVX2_ONLY,
            )
            self.assertFalse(bad.ok)
            self.assertIn("ISA_MISSING_AVX512", bad.reasons)
            self.assertIn("ISA_MISSING_VNNI", bad.reasons)

            # Same AVX2-only build passes intel-avx2
            ok_avx2 = MOD.verify_artifact_set(
                "intel-avx2",
                [bin_path],
                objdump_runner=lambda _p: _DISASM_AVX2_ONLY,
            )
            self.assertTrue(ok_avx2.ok)

            # AVX-512 binary is rejected under intel-avx2 (would SIGILL on AVX2-only host)
            bad_avx2 = MOD.verify_artifact_set(
                "intel-avx2",
                [bin_path],
                objdump_runner=lambda _p: _DISASM_AVX512_VNNI,
            )
            self.assertFalse(bad_avx2.ok)
            self.assertIn("ISA_UNEXPECTED_AVX512", bad_avx2.reasons)

            # Split binary + libggml-cpu.so aggregates ISA counts across artifact set
            so_path = Path(td) / "libggml-cpu.so"
            so_path.write_bytes(b"\x7fELFdummy-so")
            split = MOD.verify_artifact_set(
                "intel-avx512-vnni",
                [bin_path, so_path],
                objdump_runner=lambda p: _DISASM_GENERIC if p.name == "llama-server" else _DISASM_AVX512_VNNI,
            )
            self.assertTrue(split.ok)
            self.assertGreater(split.total_avx512, 0)
            self.assertGreater(split.total_vnni, 0)

    def test_audit_shared_libs_classifies_base_vendor_and_missing(self):
        with tempfile.TemporaryDirectory() as td:
            bin_path = Path(td) / "llama-server"
            bin_path.write_bytes(b"\x7fELF")

            ldd_ok = (
                "\tlinux-vdso.so.1 (0x00007fff)\n"
                "\tlibgomp.so.1 => /usr/lib/x86_64-linux-gnu/libgomp.so.1 (0x00007f01)\n"
                "\tlibvulkan.so.1 => /usr/lib/x86_64-linux-gnu/libvulkan.so.1 (0x00007f02)\n"
                "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f03)\n"
                "\t/lib64/ld-linux-x86-64.so.2 (0x00007f04)\n"
            )
            rep = MOD.audit_shared_libs([bin_path], ldd_runner=lambda _p: ldd_ok)
            self.assertTrue(rep.ok)
            self.assertEqual([e.soname for e in rep.vendor_required], ["libgomp.so.1", "libvulkan.so.1"])
            self.assertIn("libc.so.6", [e.soname for e in rep.base_system])

            ldd_missing = ldd_ok + "\tlibggml-cpu.so => not found\n"
            rep_bad = MOD.audit_shared_libs([bin_path], ldd_runner=lambda _p: ldd_missing)
            self.assertFalse(rep_bad.ok)
            self.assertEqual(rep_bad.missing, ("libggml-cpu.so",))

    def test_stage_portable_bundle_vendors_libs_and_writes_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_path = root / "llama-server"
            bin_path.write_bytes(b"\x7fELF-server-binary")
            gomp = root / "libgomp.so.1"
            gomp.write_bytes(b"\x7fELF-gomp-bytes")
            vulkan = root / "libvulkan.so.1"
            vulkan.write_bytes(b"\x7fELF-vulkan-bytes")

            ldd_text = (
                f"\tlibgomp.so.1 => {gomp} (0x01)\n"
                f"\tlibvulkan.so.1 => {vulkan} (0x02)\n"
                "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x03)\n"
            )
            bundle_dir = root / "bundle"
            cmake_args = MOD.build_cmake_args("intel-avx512-vnni", "/src", "/bld", enable_vulkan=True)
            manifest = MOD.stage_portable_bundle(
                bundle_dir,
                profile_name="intel-avx512-vnni",
                binaries=[bin_path],
                cmake_args=cmake_args,
                objdump_runner=lambda _p: _DISASM_AVX512_VNNI,
                ldd_runner=lambda _p: ldd_text,
            )

            self.assertEqual(manifest["profile"], "intel-avx512-vnni")
            self.assertTrue((bundle_dir / "bin" / "llama-server").is_file())
            self.assertTrue((bundle_dir / "lib" / "libgomp.so.1").is_file())
            self.assertTrue((bundle_dir / "lib" / "libvulkan.so.1").is_file())
            self.assertFalse((bundle_dir / "lib" / "libc.so.6").exists())
            wrapper = bundle_dir / "run-with-bundle-libs.sh"
            self.assertTrue(wrapper.is_file())
            self.assertTrue(wrapper.stat().st_mode & stat.S_IXUSR)

            loaded = json.loads((bundle_dir / "bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([b["name"] for b in loaded["binaries"]], ["llama-server"])
            self.assertEqual([l["soname"] for l in loaded["vendored_libs"]], ["libgomp.so.1", "libvulkan.so.1"])

    def test_stage_portable_bundle_refuses_defective_isa_or_missing_libs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_path = root / "llama-server"
            bin_path.write_bytes(b"\x7fELF")

            with self.assertRaisesRegex(RuntimeError, "ISA_MISSING_AVX512"):
                MOD.stage_portable_bundle(
                    root / "bad_isa",
                    profile_name="intel-avx512-vnni",
                    binaries=[bin_path],
                    objdump_runner=lambda _p: _DISASM_AVX2_ONLY,
                    ldd_runner=lambda _p: "\tlibc.so.6 => /lib/libc.so.6 (0x01)\n",
                )

            with self.assertRaisesRegex(RuntimeError, "libgomp.so.1"):
                MOD.stage_portable_bundle(
                    root / "bad_libs",
                    profile_name="intel-avx512-vnni",
                    binaries=[bin_path],
                    objdump_runner=lambda _p: _DISASM_AVX512_VNNI,
                    ldd_runner=lambda _p: "\tlibgomp.so.1 => not found\n",
                )

    def test_cli_cmake_args_and_check_host_json(self):
        with tempfile.TemporaryDirectory() as td:
            cpuinfo = Path(td) / "cpuinfo"
            cpuinfo.write_text(_CPUINFO_INTEL_AVX512_VNNI, encoding="utf-8")

            from contextlib import redirect_stdout
            import io

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = MOD.main(["cmake-args", "--profile", "intel-avx512-vnni", "--source-dir", "/s", "--build-dir", "/b", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertIn("-DGGML_NATIVE=OFF", payload["args"])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = MOD.main(["check-host", "--profile", "intel-avx512-vnni", "--cpuinfo", str(cpuinfo), "--json"])
            self.assertEqual(rc2, 0)
            host_payload = json.loads(buf2.getvalue())
            self.assertTrue(host_payload["compatible"])


if __name__ == "__main__":
    unittest.main()