#!/usr/bin/env python3
"""Static linter for FreeTalon merge-train and resume shell drivers.

Detects the recurring hand-rolled invocation defects catalogued in
BOARD.md §6 INTAKE (2026-12-31 & 2027-01-01):
  - WRONG_FINISHER_TRAIN_FLAG: `merge-finisher.sh` called with `--train`
    instead of `--train-branch`.
  - MISSING_EXPECTED_SKIPPED: `run-suite-gate.sh` called without an
    explicit `expected_skipped` argument.
  - REDIRECTED_GATE_STDOUT_LOG: `run-suite-gate.sh` stdout redirected to
    a file that is then passed to `--fleet-gate-log` (instead of resolving
    the gate's own timestamped `suite-gate-<sha>-<ts>.log`).
  - STALE_CLONE_CHECKOUT_WITHOUT_RESET: `git checkout <branch>` inside a
    reusable train clone without `git reset --hard origin/<branch>`.
  - PLAIN_GIT_PUSH_AFTER_REBASE: `git rebase` followed by `git push`
    without `--force-with-lease`.

Usage:
    python3 scripts/lint_train_drivers.py [--json] <path> [<path> ...]
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Iterable, List, Sequence


@dataclass(frozen=True)
class DriverLintFinding:
    code: str
    path: str
    line: int
    message: str


_COMMENT_RE = re.compile(r"^\s*#")
_FINISHER_RE = re.compile(r"\bmerge-finisher\.sh\b")
_WRONG_TRAIN_FLAG_RE = re.compile(r"(?:^|\s)--train(?:\s|=|$)")
_GATE_RE = re.compile(r"\brun-suite-gate\.sh\b")
_REDIRECT_RE = re.compile(r"(?:>>?|2>&1\s*>|\|\s*tee(?:\s+-a)?)\s+([^\s;&|]+)")
_FLEET_GATE_LOG_RE = re.compile(r"--fleet-gate-log(?:=|\s+)([^\s;&|]+)")
_GIT_CHECKOUT_RE = re.compile(r"\bgit\b[^\n]*\bcheckout\b(?!\s+-[bB]\b)(?!\s+--\b)")
_GIT_RESET_ORIGIN_RE = re.compile(r"\bgit\b[^\n]*\breset\s+--hard\s+origin/")
_GIT_REBASE_RE = re.compile(r"\bgit\b[^\n]*\brebase\b")
_GIT_PUSH_RE = re.compile(r"\bgit\b[^\n]*\bpush\b")
_FORCE_LEASE_RE = re.compile(r"--force-with-lease\b")


def _join_continuations(text: str) -> List[tuple[int, str]]:
    """Collapse backslash line continuations while preserving starting line numbers."""
    joined: List[tuple[int, str]] = []
    buf: List[str] = []
    start_line = 0
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.rstrip()
        if not buf:
            start_line = idx
        if stripped.endswith("\\") and not _COMMENT_RE.match(stripped):
            buf.append(stripped[:-1] + " ")
        else:
            buf.append(raw)
            joined.append((start_line, "".join(buf)))
            buf = []
    if buf:
        joined.append((start_line, "".join(buf)))
    return joined


def _strip_quotes(token: str) -> str:
    return token.strip().strip('"').strip("'")


def _gate_positional_args(cmd: str) -> List[str]:
    """Return non-redirection tokens after `run-suite-gate.sh`."""
    m = _GATE_RE.search(cmd)
    if not m:
        return []
    tail = cmd[m.end() :]
    # Stop at shell command separators.
    tail = re.split(r"[;&|]", tail, maxsplit=1)[0]
    # Remove shell redirections like `> foo`, `2>&1`, `>>bar`.
    tail = re.sub(r"\d*>>?\s*[^\s]+", "", tail)
    tail = re.sub(r"\d*>&\d+", "", tail)
    return [tok for tok in tail.split() if tok]


def lint_driver_text(text: str, path: str = "<string>") -> List[DriverLintFinding]:
    """Lint a single train/resume shell script and return all findings."""
    findings: List[DriverLintFinding] = []
    logical_lines = _join_continuations(text)

    redirected_gate_targets: dict[str, int] = {}
    has_rebase = False
    checkout_lines: List[int] = []
    has_reset_origin = False

    for line_no, line in logical_lines:
        if _COMMENT_RE.match(line):
            continue

        # 1. merge-finisher.sh invoked with --train instead of --train-branch.
        if _FINISHER_RE.search(line) and _WRONG_TRAIN_FLAG_RE.search(line):
            findings.append(
                DriverLintFinding(
                    code="WRONG_FINISHER_TRAIN_FLAG",
                    path=path,
                    line=line_no,
                    message=(
                        "merge-finisher.sh called with `--train`; "
                        "use `--train-branch` (or source scripts/train_launcher_common.sh)."
                    ),
                )
            )

        # 2. run-suite-gate.sh missing explicit expected_skipped argument.
        if _GATE_RE.search(line):
            args = _gate_positional_args(line)
            has_expected_skipped = (
                len(args) >= 2
                or any(a.startswith("--expected-skipped") for a in args)
            )
            if not has_expected_skipped:
                findings.append(
                    DriverLintFinding(
                        code="MISSING_EXPECTED_SKIPPED",
                        path=path,
                        line=line_no,
                        message=(
                            "run-suite-gate.sh called without its required "
                            "expected_skipped argument (pass `<tip> <expected_skipped>` "
                            "or use train_run_suite_gate)."
                        ),
                    )
                )

            # Track stdout redirection target to flag --fleet-gate-log reuse.
            for rm in _REDIRECT_RE.finditer(line):
                target = _strip_quotes(rm.group(1))
                if target and target not in ("/dev/null", "&1", "&2"):
                    redirected_gate_targets[target] = line_no

        # 3. --fleet-gate-log pointing to a redirected run-suite-gate.sh stdout file.
        for fm in _FLEET_GATE_LOG_RE.finditer(line):
            log_target = _strip_quotes(fm.group(1))
            if log_target in redirected_gate_targets:
                findings.append(
                    DriverLintFinding(
                        code="REDIRECTED_GATE_STDOUT_LOG",
                        path=path,
                        line=line_no,
                        message=(
                            f"`--fleet-gate-log {log_target}` reuses redirected "
                            f"run-suite-gate.sh stdout from line "
                            f"{redirected_gate_targets[log_target]}; resolve the gate's "
                            "own timestamped suite-gate-<sha>-<ts>.log via "
                            "train_resolve_gate_log instead."
                        ),
                    )
                )

        # 4. Stale clone checkout without reset --hard origin/<branch>.
        if _GIT_CHECKOUT_RE.search(line):
            checkout_lines.append(line_no)
        if _GIT_RESET_ORIGIN_RE.search(line):
            has_reset_origin = True

        # 5. Plain git push after git rebase without --force-with-lease.
        if _GIT_REBASE_RE.search(line):
            has_rebase = True
        if has_rebase and _GIT_PUSH_RE.search(line) and not _FORCE_LEASE_RE.search(line):
            findings.append(
                DriverLintFinding(
                    code="PLAIN_GIT_PUSH_AFTER_REBASE",
                    path=path,
                    line=line_no,
                    message=(
                        "git push after git rebase lacks `--force-with-lease` "
                        "(non-fast-forward reject after rebase)."
                    ),
                )
            )

    if checkout_lines and not has_reset_origin:
        findings.append(
            DriverLintFinding(
                code="STALE_CLONE_CHECKOUT_WITHOUT_RESET",
                path=path,
                line=checkout_lines[0],
                message=(
                    "git checkout on an existing branch without "
                    "`git reset --hard origin/<branch>` risks rebasing a stale "
                    "clone tip and pushing backward."
                ),
            )
        )

    return findings


def lint_driver_file(path: Path) -> List[DriverLintFinding]:
    return lint_driver_text(path.read_text(encoding="utf-8", errors="replace"), path=str(path))


def lint_paths(paths: Iterable[Path]) -> List[DriverLintFinding]:
    all_findings: List[DriverLintFinding] = []
    for p in paths:
        if p.is_dir():
            for child in sorted(p.glob("*train*.sh")):
                all_findings.extend(lint_driver_file(child))
        elif p.is_file():
            all_findings.extend(lint_driver_file(p))
    return all_findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lint FreeTalon merge-train/resume shell drivers for hand-rolled invocation bugs."
    )
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="Driver scripts or directories (directories scan *train*.sh).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON findings.",
    )
    args = parser.parse_args(argv)
    findings = lint_paths(args.paths)

    if args.as_json:
        payload = {
            "ok": len(findings) == 0,
            "count": len(findings),
            "findings": [asdict(f) for f in findings],
        }
        print(json.dumps(payload, indent=2))
    else:
        if not findings:
            print("OK: 0 train-driver invocation findings.")
        else:
            for f in findings:
                print(f"{f.path}:{f.line}: [{f.code}] {f.message}")
    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
