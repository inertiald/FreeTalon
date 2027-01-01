#!/usr/bin/env python3
"""Audit screening and held-out scripts for unbounded nvidia-settings calls.

Closes the 2027-01-01 screening-batch hang defect class (BOARD.md INTAKE):
any ``nvidia-settings`` query or mutation in the screening/held-out path
(``run_heldout.sh``, ``screening_thermal.sh``, ``set-gpu-fans.sh``,
screening drivers, fan seams) MUST:

1. Run under a bounded ``timeout`` (e.g. ``timeout 30 ...`` or
   ``timeout -k 5 15 ...``), OR delegate to ``fan_verify_bounded.sh`` /
   ``probe_fan_control_state``.
2. Provide a non-blocking fallback on query/readback paths so an unknown
   fan state proceeds instead of aborting or stalling a batch.

Pure-stdlib, INTAKE #21 compliant (generic mechanism, zero tenant coupling).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Sequence

_SHELL_EXTS = {".sh", ".bash", ".zsh"}

# Matches a bounded GNU/busybox `timeout` prefix before `nvidia-settings`.
_TIMEOUT_RE = re.compile(
    r"\btimeout\b(?:\s+(?:-[a-zA-Z]+(?:\s+\S+)?|--[a-zA-Z0-9-]+(?:=\S+)?))*\s+"
    r"(?P<dur>\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?[smhd]?)\b"
)

# Matches an actual shell invocation of nvidia-settings (not a bare comment,
# capability value like FREETALON_FAN_CAPABILITY=nvidia-settings, or `command -v`).
_NV_CALL_RE = re.compile(r"(?<![A-Za-z0-9_/-])nvidia-settings(?:\s|$)")
_SKIP_CONTEXT_RE = re.compile(
    r"(?:command\s+-v\s+nvidia-settings|"
    r"which\s+nvidia-settings|"
    r"=[A-Za-z0-9_:-]*nvidia-settings|"
    r"\becho\s+.*nvidia-settings|"
    r"\bprintf\s+.*nvidia-settings)"
)
_FALLBACK_RE = re.compile(r"(\|\||;\s*true\b|\bif\s+)")


@dataclass(frozen=True)
class NvidiaSettingsFinding:
    file: str
    line: int
    command: str
    has_timeout: bool
    timeout_spec: str
    has_fallback: bool
    status: str  # "OK" | "UNBOUNDED_TIMEOUT" | "NO_FALLBACK"


def _strip_shell_comment(line: str) -> str:
    """Return the portion of a shell line before an unquoted `#` comment."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _join_continuations(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Join backslash-continued shell lines, preserving the starting 1-based line number."""
    out: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = 0
    for lineno, raw in enumerate(lines, 1):
        code = _strip_shell_comment(raw).rstrip("\r\n")
        if not buf:
            if not code.strip():
                continue
            start_line = lineno
        stripped = code.rstrip()
        if stripped.endswith("\\") and not stripped.endswith("\\\\"):
            buf.append(stripped[:-1])
        else:
            buf.append(stripped)
            out.append((start_line, " ".join(part.strip() for part in buf if part.strip())))
            buf = []
    if buf:
        out.append((start_line, " ".join(part.strip() for part in buf if part.strip())))
    return out


_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:\|\||&&|;)\s*")


def audit_shell_text(text: str, *, filename: str = "<memory>") -> list[NvidiaSettingsFinding]:
    """Audit shell script text for every ``nvidia-settings`` invocation."""
    findings: list[NvidiaSettingsFinding] = []
    joined = _join_continuations(text.splitlines())
    for lineno, stmt in joined:
        if "nvidia-settings" not in stmt:
            continue
        has_fallback = bool(_FALLBACK_RE.search(stmt))
        for seg in _SEGMENT_SPLIT_RE.split(stmt):
            seg = seg.strip()
            if not seg or "nvidia-settings" not in seg:
                continue
            if _SKIP_CONTEXT_RE.search(seg):
                continue
            # Skip variable assignments whose value is only a command name.
            if re.match(r"^(?:local\s+|export\s+)?[A-Za-z_][A-Za-z0-9_]*=", seg):
                if "$(" not in seg and "`" not in seg:
                    continue
            if not _NV_CALL_RE.search(seg):
                continue
            nv_pos = seg.find("nvidia-settings")
            prefix = seg[:nv_pos]
            tm = _TIMEOUT_RE.search(prefix)
            has_timeout = tm is not None
            timeout_spec = tm.group("dur") if tm else ""
            if not has_timeout:
                status = "UNBOUNDED_TIMEOUT"
            elif not has_fallback:
                status = "NO_FALLBACK"
            else:
                status = "OK"
            findings.append(
                NvidiaSettingsFinding(
                    file=filename,
                    line=lineno,
                    command=seg,
                    has_timeout=has_timeout,
                    timeout_spec=timeout_spec,
                    has_fallback=has_fallback,
                    status=status,
                )
            )
    return findings


def iter_target_files(paths: Iterable[Path]) -> list[Path]:
    """Expand files and directories into sorted shell script targets."""
    targets: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            targets.append(p)
        elif p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
                for name in sorted(files):
                    fp = Path(root) / name
                    if fp.suffix in _SHELL_EXTS:
                        targets.append(fp)
    return sorted(dict.fromkeys(targets))


def audit_paths(paths: Sequence[Path]) -> list[NvidiaSettingsFinding]:
    """Audit all target shell files for unbounded ``nvidia-settings`` calls."""
    all_findings: list[NvidiaSettingsFinding] = []
    for fp in iter_target_files(paths):
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        all_findings.extend(audit_shell_text(text, filename=str(fp)))
    return all_findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit screening/heldout shell scripts for unbounded nvidia-settings calls."
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="Shell files or directories to scan (e.g. scripts/ /path/to/run_heldout.sh).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero (1) if any UNBOUNDED_TIMEOUT or NO_FALLBACK finding exists.",
    )
    args = parser.parse_args(argv)
    findings = audit_paths([Path(p) for p in args.paths])
    defects = [f for f in findings if f.status != "OK"]

    if args.json:
        payload = {
            "total_calls": len(findings),
            "ok_count": len(findings) - len(defects),
            "defect_count": len(defects),
            "findings": [asdict(f) for f in findings],
        }
        print(json.dumps(payload, indent=2))
    else:
        for f in findings:
            print(
                f"[{f.status}] {f.file}:{f.line} "
                f"(timeout={f.timeout_spec or 'NONE'}, fallback={f.has_fallback}) :: {f.command}"
            )
        print(
            f"Summary: {len(findings)} nvidia-settings call(s) audited, "
            f"{len(defects)} defect(s)."
        )

    if args.strict and defects:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
