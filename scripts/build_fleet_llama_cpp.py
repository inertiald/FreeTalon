#!/usr/bin/env python3
"""Deterministic cross-target fleet llama.cpp builder, ISA verifier & packager.

Prevents silent host-ISA downgrades (e.g., building with ``GGML_NATIVE=ON`` on
an AVX2-only build host and shipping zero-AVX-512 binaries to AVX-512+VNNI
fleet nodes) and ensures non-baseline shared libraries (such as ``libgomp`` and
``libvulkan``) are audited and vendored into a self-contained bundle.

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Callable, Iterable, Mapping, Sequence


# ---------------------------------------------------------------------------
# Target ISA profiles
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class TargetProfile:
    """Declarative cross-target build & verification contract for llama.cpp."""

    name: str
    description: str
    cmake_defines: Mapping[str, str]
    required_host_flags: frozenset[str]
    require_avx512: bool
    require_vnni: bool
    require_avx2: bool
    forbid_avx512: bool


TARGET_PROFILES: dict[str, TargetProfile] = {
    "intel-avx512-vnni": TargetProfile(
        name="intel-avx512-vnni",
        description="Explicit Intel AVX-512 + VNNI + VBMI cross-target (GGML_NATIVE=OFF).",
        cmake_defines={
            "GGML_NATIVE": "OFF",
            "GGML_AVX": "ON",
            "GGML_AVX2": "ON",
            "GGML_FMA": "ON",
            "GGML_F16C": "ON",
            "GGML_AVX512": "ON",
            "GGML_AVX512_VBMI": "ON",
            "GGML_AVX512_VNNI": "ON",
            "BUILD_SHARED_LIBS": "ON",
        },
        required_host_flags=frozenset({"avx512f", "avx512bw", "avx512vl", "avx512_vnni"}),
        require_avx512=True,
        require_vnni=True,
        require_avx2=False,
        forbid_avx512=False,
    ),
    "intel-avx2": TargetProfile(
        name="intel-avx2",
        description="Explicit x86-64 AVX2 + FMA + F16C fallback without AVX-512 (GGML_NATIVE=OFF).",
        cmake_defines={
            "GGML_NATIVE": "OFF",
            "GGML_AVX": "ON",
            "GGML_AVX2": "ON",
            "GGML_FMA": "ON",
            "GGML_F16C": "ON",
            "GGML_AVX512": "OFF",
            "GGML_AVX512_VBMI": "OFF",
            "GGML_AVX512_VNNI": "OFF",
            "BUILD_SHARED_LIBS": "ON",
        },
        required_host_flags=frozenset({"avx2", "fma", "f16c"}),
        require_avx512=False,
        require_vnni=False,
        require_avx2=True,
        forbid_avx512=True,
    ),
    "generic-x86_64": TargetProfile(
        name="generic-x86_64",
        description="Baseline portable x86-64 without AVX/AVX2/AVX-512 (GGML_NATIVE=OFF).",
        cmake_defines={
            "GGML_NATIVE": "OFF",
            "GGML_AVX": "OFF",
            "GGML_AVX2": "OFF",
            "GGML_FMA": "OFF",
            "GGML_F16C": "OFF",
            "GGML_AVX512": "OFF",
            "GGML_AVX512_VBMI": "OFF",
            "GGML_AVX512_VNNI": "OFF",
            "BUILD_SHARED_LIBS": "ON",
        },
        required_host_flags=frozenset(),
        require_avx512=False,
        require_vnni=False,
        require_avx2=False,
        forbid_avx512=True,
    ),
}

DEFAULT_PROFILE = "intel-avx512-vnni"


def get_profile(name: str) -> TargetProfile:
    if name not in TARGET_PROFILES:
        valid = ", ".join(sorted(TARGET_PROFILES))
        raise ValueError(f"Unknown target profile {name!r}; expected one of: {valid}")
    return TARGET_PROFILES[name]


# ---------------------------------------------------------------------------
# CMake argument builder & native-flag guard
# ---------------------------------------------------------------------------

_FORBIDDEN_NATIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^-D\s*GGML_NATIVE(?::[A-Z]+)?=(?:ON|1|TRUE|YES)$", re.IGNORECASE),
        "GGML_NATIVE must be OFF for cross-host fleet builds",
    ),
    (
        re.compile(r"(?:^|\s)-march=native(?:\s|$)"),
        "-march=native binds to the build host CPU instead of the target fleet ISA",
    ),
    (
        re.compile(r"(?:^|\s)-mtune=native(?:\s|$)"),
        "-mtune=native binds tuning to the build host CPU instead of the target fleet ISA",
    ),
)


def validate_cmake_args(args: Sequence[str]) -> list[str]:
    """Return a list of policy violations in *args* (empty list means clean)."""
    violations: list[str] = []
    saw_native_off = False
    for arg in args:
        if re.match(r"^-D\s*GGML_NATIVE(?::[A-Z]+)?=(?:OFF|0|FALSE|NO)$", arg, re.IGNORECASE):
            saw_native_off = True
        for pattern, reason in _FORBIDDEN_NATIVE_PATTERNS:
            if pattern.search(arg):
                violations.append(f"{reason}: {arg!r}")
    if not saw_native_off:
        violations.append("Missing explicit -DGGML_NATIVE=OFF in CMake arguments")
    return violations


def build_cmake_args(
    profile_name: str,
    source_dir: str | os.PathLike[str],
    build_dir: str | os.PathLike[str],
    *,
    build_type: str = "Release",
    enable_rpc: bool = True,
    enable_vulkan: bool = False,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Construct validated CMake configure arguments for a fleet target profile."""
    profile = get_profile(profile_name)
    args: list[str] = [
        "cmake",
        "-S",
        str(source_dir),
        "-B",
        str(build_dir),
        f"-DCMAKE_BUILD_TYPE={build_type}",
    ]
    for key, val in profile.cmake_defines.items():
        args.append(f"-D{key}={val}")
    args.append(f"-DGGML_RPC={'ON' if enable_rpc else 'OFF'}")
    args.append(f"-DGGML_VULKAN={'ON' if enable_vulkan else 'OFF'}")
    args.extend(
        [
            "-DCMAKE_BUILD_RPATH=$ORIGIN:$ORIGIN/../lib",
            "-DCMAKE_INSTALL_RPATH=$ORIGIN:$ORIGIN/../lib",
            "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON",
        ]
    )
    args.extend(extra_args)

    violations = validate_cmake_args(args)
    if violations:
        raise ValueError("Invalid fleet CMake arguments: " + "; ".join(violations))
    return args


# ---------------------------------------------------------------------------
# Host CPU feature probing
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class HostCompatibilityReport:
    profile: str
    compatible: bool
    missing_flags: tuple[str, ...]
    observed_flag_count: int
    recommended_profile: str

    def to_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "compatible": self.compatible,
            "missing_flags": list(self.missing_flags),
            "observed_flag_count": self.observed_flag_count,
            "recommended_profile": self.recommended_profile,
        }


def parse_cpuinfo_flags(cpuinfo_text: str) -> frozenset[str]:
    """Parse ``/proc/cpuinfo`` text and return the common CPU flag set across cores."""
    per_core: list[frozenset[str]] = []
    for line in cpuinfo_text.splitlines():
        if line.lower().startswith("flags") and ":" in line:
            _, rhs = line.split(":", 1)
            flags = frozenset(tok.strip().lower() for tok in rhs.split() if tok.strip())
            per_core.append(flags)
    if not per_core:
        return frozenset()
    common = set(per_core[0])
    for core_flags in per_core[1:]:
        common &= core_flags
    return frozenset(common)


def probe_host_cpu_flags(cpuinfo_path: str | os.PathLike[str] = "/proc/cpuinfo") -> frozenset[str]:
    text = Path(cpuinfo_path).read_text(encoding="utf-8", errors="replace")
    return parse_cpuinfo_flags(text)


def select_profile_for_flags(flags: Iterable[str]) -> str:
    flag_set = frozenset(f.lower() for f in flags)
    for candidate in ("intel-avx512-vnni", "intel-avx2", "generic-x86_64"):
        if TARGET_PROFILES[candidate].required_host_flags.issubset(flag_set):
            return candidate
    return "generic-x86_64"


def check_host_compatibility(profile_name: str, flags: Iterable[str]) -> HostCompatibilityReport:
    profile = get_profile(profile_name)
    flag_set = frozenset(f.lower() for f in flags)
    missing = tuple(sorted(profile.required_host_flags - flag_set))
    return HostCompatibilityReport(
        profile=profile.name,
        compatible=len(missing) == 0,
        missing_flags=missing,
        observed_flag_count=len(flag_set),
        recommended_profile=select_profile_for_flags(flag_set),
    )


# ---------------------------------------------------------------------------
# Binary ISA verification (objdump disassembly inspection)
# ---------------------------------------------------------------------------

_RE_AVX512 = re.compile(r"(?:%|\b)zmm(?:[12]?[0-9]|3[01])\b|\{%?k[1-7]\}", re.IGNORECASE)
_RE_VNNI = re.compile(r"\bvpdp(?:busd|busds|wssd|wssds)\b", re.IGNORECASE)
_RE_AVX2 = re.compile(r"(?:%|\b)ymm(?:1?[0-9]|2[0-9]|3[01])\b|\bvfmadd[0-9]+[ps]s?\b", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class BinaryIsaStats:
    path: str
    avx512_count: int
    vnni_count: int
    avx2_count: int

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class IsaVerificationReport:
    profile: str
    ok: bool
    reasons: tuple[str, ...]
    total_avx512: int
    total_vnni: int
    total_avx2: int
    artifacts: tuple[BinaryIsaStats, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "ok": self.ok,
            "reasons": list(self.reasons),
            "total_avx512": self.total_avx512,
            "total_vnni": self.total_vnni,
            "total_avx2": self.total_avx2,
            "artifacts": [a.to_dict() for a in self.artifacts],
        }


def analyze_disassembly(disasm_text: str, *, path: str = "<memory>") -> BinaryIsaStats:
    """Count AVX-512, VNNI, and AVX2 instruction occurrences in objdump output."""
    avx512 = 0
    vnni = 0
    avx2 = 0
    for line in disasm_text.splitlines():
        if _RE_AVX512.search(line):
            avx512 += 1
        if _RE_VNNI.search(line):
            vnni += 1
        if _RE_AVX2.search(line):
            avx2 += 1
    return BinaryIsaStats(
        path=path,
        avx512_count=avx512,
        vnni_count=vnni,
        avx2_count=avx2,
    )


def _default_objdump_runner(binary_path: Path) -> str:
    proc = subprocess.run(
        ["objdump", "-d", str(binary_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"objdump failed on {binary_path} (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def verify_artifact_set(
    profile_name: str,
    artifact_paths: Sequence[str | os.PathLike[str]],
    *,
    objdump_runner: Callable[[Path], str] | None = None,
) -> IsaVerificationReport:
    """Verify compiled binaries / shared libs satisfy *profile_name*'s ISA contract."""
    profile = get_profile(profile_name)
    if not artifact_paths:
        raise ValueError("At least one binary or shared library path is required")
    runner = objdump_runner or _default_objdump_runner

    stats_list: list[BinaryIsaStats] = []
    for raw_path in artifact_paths:
        p = Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"Artifact does not exist: {p}")
        disasm = runner(p)
        stats_list.append(analyze_disassembly(disasm, path=str(p)))

    total_avx512 = sum(s.avx512_count for s in stats_list)
    total_vnni = sum(s.vnni_count for s in stats_list)
    total_avx2 = sum(s.avx2_count for s in stats_list)

    reasons: list[str] = []
    if profile.require_avx512 and total_avx512 == 0:
        reasons.append("ISA_MISSING_AVX512")
    if profile.require_vnni and total_vnni == 0:
        reasons.append("ISA_MISSING_VNNI")
    if profile.require_avx2 and total_avx2 == 0:
        reasons.append("ISA_MISSING_AVX2")
    if profile.forbid_avx512 and total_avx512 > 0:
        reasons.append("ISA_UNEXPECTED_AVX512")

    return IsaVerificationReport(
        profile=profile.name,
        ok=len(reasons) == 0,
        reasons=tuple(reasons),
        total_avx512=total_avx512,
        total_vnni=total_vnni,
        total_avx2=total_avx2,
        artifacts=tuple(stats_list),
    )


# ---------------------------------------------------------------------------
# Shared-library portability audit & bundle staging
# ---------------------------------------------------------------------------

_BASE_SYSTEM_LIB_PREFIXES: tuple[str, ...] = (
    "linux-vdso.so",
    "ld-linux-x86-64.so",
    "ld-linux.so",
    "libc.so",
    "libm.so",
    "libpthread.so",
    "libdl.so",
    "librt.so",
    "libresolv.so",
    "libutil.so",
    "libgcc_s.so",
)


@dataclasses.dataclass(frozen=True)
class SharedLibEntry:
    soname: str
    resolved_path: str | None
    classification: str  # "BASE_SYSTEM" | "VENDOR_REQUIRED" | "MISSING"

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SharedLibAuditReport:
    ok: bool
    missing: tuple[str, ...]
    vendor_required: tuple[SharedLibEntry, ...]
    base_system: tuple[SharedLibEntry, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "missing": list(self.missing),
            "vendor_required": [e.to_dict() for e in self.vendor_required],
            "base_system": [e.to_dict() for e in self.base_system],
        }


def _is_base_system_lib(soname: str) -> bool:
    base = os.path.basename(soname)
    return any(base == pref or base.startswith(pref + ".") for pref in _BASE_SYSTEM_LIB_PREFIXES)


def parse_ldd_output(ldd_text: str) -> list[SharedLibEntry]:
    """Parse ``ldd`` stdout into classified shared-library dependency entries."""
    entries: list[SharedLibEntry] = []
    seen: set[str] = set()
    for raw_line in ldd_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("statically linked"):
            continue
        # Format 1: libfoo.so.1 => /usr/lib/x86_64-linux-gnu/libfoo.so.1 (0x0000...)
        # Format 2: libfoo.so.1 => not found
        # Format 3: /lib64/ld-linux-x86-64.so.2 (0x0000...)
        if "=>" in line:
            left, right = line.split("=>", 1)
            soname = left.strip()
            rhs = right.strip()
            if rhs.startswith("not found"):
                if soname not in seen:
                    seen.add(soname)
                    entries.append(SharedLibEntry(soname=soname, resolved_path=None, classification="MISSING"))
                continue
            resolved = rhs.split("(", 1)[0].strip() or None
        else:
            token = line.split("(", 1)[0].strip()
            if not token:
                continue
            soname = os.path.basename(token)
            resolved = token if token.startswith("/") else None

        if soname in seen:
            continue
        seen.add(soname)
        if _is_base_system_lib(soname):
            cls = "BASE_SYSTEM"
        elif resolved is None:
            cls = "MISSING"
        else:
            cls = "VENDOR_REQUIRED"
        entries.append(SharedLibEntry(soname=soname, resolved_path=resolved, classification=cls))
    return entries


def _default_ldd_runner(binary_path: Path) -> str:
    proc = subprocess.run(
        ["ldd", str(binary_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ldd failed on {binary_path} (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def audit_shared_libs(
    artifact_paths: Sequence[str | os.PathLike[str]],
    *,
    ldd_runner: Callable[[Path], str] | None = None,
) -> SharedLibAuditReport:
    """Audit runtime shared-library dependencies across one or more ELF artifacts."""
    if not artifact_paths:
        raise ValueError("At least one artifact path is required")
    runner = ldd_runner or _default_ldd_runner

    merged: dict[str, SharedLibEntry] = {}
    for raw_path in artifact_paths:
        p = Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"Artifact does not exist: {p}")
        for entry in parse_ldd_output(runner(p)):
            prev = merged.get(entry.soname)
            # MISSING always takes precedence over resolved entries
            if prev is None or entry.classification == "MISSING":
                merged[entry.soname] = entry

    missing = tuple(sorted(k for k, v in merged.items() if v.classification == "MISSING"))
    vendor_required = tuple(
        merged[k] for k in sorted(merged) if merged[k].classification == "VENDOR_REQUIRED"
    )
    base_system = tuple(
        merged[k] for k in sorted(merged) if merged[k].classification == "BASE_SYSTEM"
    )
    return SharedLibAuditReport(
        ok=len(missing) == 0,
        missing=missing,
        vendor_required=vendor_required,
        base_system=base_system,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_WRAPPER_SCRIPT = """#!/bin/sh
set -eu
BUNDLE_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
export LD_LIBRARY_PATH="${BUNDLE_DIR}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <binary-name> [args...]" >&2
  exit 2
fi
BIN_NAME="$1"
shift
exec "${BUNDLE_DIR}/bin/${BIN_NAME}" "$@"
"""


def stage_portable_bundle(
    output_dir: str | os.PathLike[str],
    *,
    profile_name: str,
    binaries: Sequence[str | os.PathLike[str]],
    cmake_args: Sequence[str] = (),
    objdump_runner: Callable[[Path], str] | None = None,
    ldd_runner: Callable[[Path], str] | None = None,
) -> dict[str, object]:
    """Verify ISA + shared libs and stage a self-contained portable fleet bundle.

    Raises ``RuntimeError`` if ISA verification or shared-library resolution
    fails so defective/unportable builds can never be staged silently.
    """
    profile = get_profile(profile_name)
    if not binaries:
        raise ValueError("At least one binary is required to stage a bundle")

    bin_paths = [Path(b) for b in binaries]
    isa_report = verify_artifact_set(profile.name, bin_paths, objdump_runner=objdump_runner)
    if not isa_report.ok:
        raise RuntimeError(
            f"ISA verification failed for profile {profile.name!r}: {', '.join(isa_report.reasons)}"
        )

    lib_report = audit_shared_libs(bin_paths, ldd_runner=ldd_runner)
    if not lib_report.ok:
        raise RuntimeError(
            f"Unresolved shared libraries detected: {', '.join(lib_report.missing)}"
        )

    out_root = Path(output_dir)
    bin_dir = out_root / "bin"
    lib_dir = out_root / "lib"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)

    staged_bins: list[dict[str, object]] = []
    for src in bin_paths:
        dst = bin_dir / src.name
        shutil.copy2(src, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        staged_bins.append(
            {
                "name": src.name,
                "relpath": f"bin/{src.name}",
                "size_bytes": dst.stat().st_size,
                "sha256": _sha256_file(dst),
            }
        )

    staged_libs: list[dict[str, object]] = []
    for entry in lib_report.vendor_required:
        assert entry.resolved_path is not None
        src_lib = Path(entry.resolved_path)
        if not src_lib.is_file():
            raise FileNotFoundError(
                f"Vendored library {entry.soname} resolved to missing path: {src_lib}"
            )
        dst_lib = lib_dir / os.path.basename(entry.soname)
        shutil.copyfile(src_lib, dst_lib)
        dst_lib.chmod(0o644)
        staged_libs.append(
            {
                "soname": entry.soname,
                "relpath": f"lib/{dst_lib.name}",
                "size_bytes": dst_lib.stat().st_size,
                "sha256": _sha256_file(dst_lib),
            }
        )

    wrapper_path = out_root / "run-with-bundle-libs.sh"
    wrapper_path.write_text(_WRAPPER_SCRIPT, encoding="utf-8")
    wrapper_path.chmod(0o755)

    manifest: dict[str, object] = {
        "schema_version": 1,
        "profile": profile.name,
        "cmake_args": list(cmake_args),
        "isa_verification": isa_report.to_dict(),
        "binaries": sorted(staged_bins, key=lambda x: str(x["name"])),
        "vendored_libs": sorted(staged_libs, key=lambda x: str(x["soname"])),
        "base_system_libs": [e.soname for e in lib_report.base_system],
        "wrapper": "run-with-bundle-libs.sh",
    }
    manifest_path = out_root / "bundle-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="build_fleet_llama_cpp.py",
        description="Cross-target fleet llama.cpp CMake builder, ISA verifier, and portable packager.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_cmake = sub.add_parser("cmake-args", help="Emit validated cross-target CMake configure arguments.")
    p_cmake.add_argument("--profile", default=DEFAULT_PROFILE, choices=sorted(TARGET_PROFILES))
    p_cmake.add_argument("--source-dir", required=True)
    p_cmake.add_argument("--build-dir", required=True)
    p_cmake.add_argument("--build-type", default="Release")
    p_cmake.add_argument("--no-rpc", action="store_true")
    p_cmake.add_argument("--vulkan", action="store_true")
    p_cmake.add_argument("--json", action="store_true")

    p_host = sub.add_parser("check-host", help="Check whether a host /proc/cpuinfo supports a profile.")
    p_host.add_argument("--profile", default=DEFAULT_PROFILE, choices=sorted(TARGET_PROFILES))
    p_host.add_argument("--cpuinfo", default="/proc/cpuinfo")
    p_host.add_argument("--json", action="store_true")

    p_isa = sub.add_parser("verify-isa", help="Verify ELF binaries/libraries satisfy the target ISA profile.")
    p_isa.add_argument("--profile", default=DEFAULT_PROFILE, choices=sorted(TARGET_PROFILES))
    p_isa.add_argument("artifacts", nargs="+")
    p_isa.add_argument("--json", action="store_true")

    p_libs = sub.add_parser("audit-libs", help="Audit shared-library dependencies for portability.")
    p_libs.add_argument("artifacts", nargs="+")
    p_libs.add_argument("--json", action="store_true")

    p_stage = sub.add_parser("stage-bundle", help="Verify ISA + libs and stage a portable fleet bundle.")
    p_stage.add_argument("--profile", default=DEFAULT_PROFILE, choices=sorted(TARGET_PROFILES))
    p_stage.add_argument("--output-dir", required=True)
    p_stage.add_argument("--binary", dest="binaries", action="append", required=True)
    p_stage.add_argument("--json", action="store_true")

    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "cmake-args":
        cmd = build_cmake_args(
            args.profile,
            args.source_dir,
            args.build_dir,
            build_type=args.build_type,
            enable_rpc=not args.no_rpc,
            enable_vulkan=args.vulkan,
        )
        if args.json:
            print(json.dumps({"profile": args.profile, "args": cmd}, indent=2))
        else:
            print(" ".join(cmd))
        return 0

    if args.cmd == "check-host":
        flags = probe_host_cpu_flags(args.cpuinfo)
        rep = check_host_compatibility(args.profile, flags)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            status = "COMPATIBLE" if rep.compatible else f"INCOMPATIBLE (missing: {', '.join(rep.missing_flags)})"
            print(f"profile={rep.profile} status={status} recommended={rep.recommended_profile}")
        return 0 if rep.compatible else 1

    if args.cmd == "verify-isa":
        rep = verify_artifact_set(args.profile, args.artifacts)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            verdict = "PASS" if rep.ok else f"FAIL ({', '.join(rep.reasons)})"
            print(
                f"profile={rep.profile} verdict={verdict} "
                f"avx512={rep.total_avx512} vnni={rep.total_vnni} avx2={rep.total_avx2}"
            )
        return 0 if rep.ok else 1

    if args.cmd == "audit-libs":
        rep = audit_shared_libs(args.artifacts)
        if args.json:
            print(json.dumps(rep.to_dict(), indent=2))
        else:
            verdict = "PASS" if rep.ok else f"FAIL (missing: {', '.join(rep.missing)})"
            print(
                f"verdict={verdict} vendor_required={len(rep.vendor_required)} "
                f"base_system={len(rep.base_system)}"
            )
        return 0 if rep.ok else 1

    if args.cmd == "stage-bundle":
        manifest = stage_portable_bundle(
            args.output_dir,
            profile_name=args.profile,
            binaries=args.binaries,
        )
        if args.json:
            print(json.dumps(manifest, indent=2))
        else:
            print(
                f"staged profile={manifest['profile']} "
                f"binaries={len(manifest['binaries'])} "
                f"vendored_libs={len(manifest['vendored_libs'])}"
            )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
