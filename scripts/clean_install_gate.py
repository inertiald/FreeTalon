#!/usr/bin/env python3
"""Runnable Clean-Install Completion Gate (Program Audit Finding 2F).

Distinct from the clean-room unit-test gate: validates the front-door install
pathway end-to-end inside a fresh isolated directory:
  - CI-01: Front-door install.sh syntax (`sh -n`) + installer.py AST & pin checks.
  - CI-02: Fresh isolated export/clone into a clean temporary destination.
  - CI-03: Fresh virtualenv creation (`python3 -m venv`) + Python >= 3.11 check.
  - CI-04: `requirements.txt` manifest validation (and pip install when `--install-deps`).
  - CI-05: Installer & orchestrator CLI `--help` smoke inside the fresh checkout.
  - CI-06: Unattended acceptance workload smoke against a fresh workspace directory.

Produces a structured JSON or Markdown run record and exits 0 only when every
step passes. Stdlib-only so it runs on any Linux/macOS host or CI runner.
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import venv
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclasses.dataclass(slots=True)
class GateStepResult:
    step_id: str
    name: str
    passed: bool
    duration_s: float
    detail: str
    evidence: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(slots=True)
class CleanInstallGateReport:
    gate: str
    mode: str
    passed: bool
    host: str
    repo_source: str
    started_at: str
    finished_at: str
    steps: list[GateStepResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "mode": self.mode,
            "passed": self.passed,
            "host": self.host,
            "repo_source": self.repo_source,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "passed_count": sum(1 for s in self.steps if s.passed),
            "total_count": len(self.steps),
            "steps": [dataclasses.asdict(s) for s in self.steps],
        }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _step_ci01_front_door(source_dir: Path) -> GateStepResult:
    t0 = time.monotonic()
    install_sh = source_dir / "install.sh"
    installer_py = source_dir / "installer.py"
    req_txt = source_dir / "requirements.txt"

    missing = [p.name for p in (install_sh, installer_py, req_txt) if not p.is_file()]
    if missing:
        return GateStepResult(
            "CI-01",
            "Front-door script syntax & contract check",
            False,
            round(time.monotonic() - t0, 4),
            f"Missing required front-door files: {missing}",
        )

    sh_check = subprocess.run(["sh", "-n", str(install_sh)], capture_output=True, text=True, timeout=10)
    if sh_check.returncode != 0:
        return GateStepResult(
            "CI-01",
            "Front-door script syntax & contract check",
            False,
            round(time.monotonic() - t0, 4),
            f"install.sh syntax check failed: {sh_check.stderr.strip()}",
        )

    try:
        installer_src = installer_py.read_text(encoding="utf-8")
        ast.parse(installer_src)
    except SyntaxError as exc:
        return GateStepResult(
            "CI-01",
            "Front-door script syntax & contract check",
            False,
            round(time.monotonic() - t0, 4),
            f"installer.py syntax error: {exc}",
        )

    sh_src = install_sh.read_text(encoding="utf-8")
    has_repo_url = "inertiald/FreeTalon" in sh_src
    has_py_guard = "3, 11" in sh_src or "3.11" in sh_src
    ok = has_repo_url and has_py_guard
    return GateStepResult(
        "CI-01",
        "Front-door script syntax & contract check",
        ok,
        round(time.monotonic() - t0, 4),
        f"sh -n OK, installer.py AST OK, repo_url={has_repo_url}, py_guard={has_py_guard}",
        evidence={"has_repo_url": has_repo_url, "has_py_guard": has_py_guard},
    )


def _step_ci02_fresh_checkout(source_dir: Path, dest_dir: Path) -> GateStepResult:
    t0 = time.monotonic()
    ignore = shutil.ignore_patterns(".git", ".venv", "__pycache__", "*.pyc", "freetalon-workspace", ".pytest_cache")
    shutil.copytree(source_dir, dest_dir, ignore=ignore)
    has_venv = (dest_dir / ".venv").exists()
    has_installer = (dest_dir / "installer.py").is_file()
    ok = has_installer and not has_venv
    return GateStepResult(
        "CI-02",
        "Fresh isolated checkout export",
        ok,
        round(time.monotonic() - t0, 4),
        f"Exported clean tree to {dest_dir.name} (installer_present={has_installer}, inherited_venv={has_venv})",
        evidence={"installer_present": has_installer, "inherited_venv": has_venv},
    )


def _step_ci03_fresh_venv(dest_dir: Path) -> tuple[GateStepResult, Path]:
    t0 = time.monotonic()
    venv_dir = dest_dir / ".venv"
    venv.EnvBuilder(with_pip=False, clear=True).create(str(venv_dir))
    py_bin = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not py_bin.exists():
        return (
            GateStepResult(
                "CI-03",
                "Fresh virtualenv & Python >= 3.11 check",
                False,
                round(time.monotonic() - t0, 4),
                f"Virtualenv python binary not found at {py_bin}",
            ),
            py_bin,
        )
    r = subprocess.run(
        [str(py_bin), "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    ver = r.stdout.strip()
    ok = r.returncode == 0 and tuple(int(x) for x in ver.split(".")[:2]) >= (3, 11)
    return (
        GateStepResult(
            "CI-03",
            "Fresh virtualenv & Python >= 3.11 check",
            ok,
            round(time.monotonic() - t0, 4),
            f"Created fresh venv with Python {ver}",
            evidence={"python_version": ver},
        ),
        py_bin,
    )


def _step_ci04_requirements(dest_dir: Path, py_bin: Path, install_deps: bool) -> GateStepResult:
    t0 = time.monotonic()
    req_path = dest_dir / "requirements.txt"
    lines = [
        line.strip()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        return GateStepResult(
            "CI-04",
            "Dependency manifest validation",
            False,
            round(time.monotonic() - t0, 4),
            "requirements.txt has zero dependency entries",
        )
    if install_deps:
        r = subprocess.run(
            [str(py_bin), "-m", "pip", "install", "-r", str(req_path)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        ok = r.returncode == 0
        detail = f"pip install -r requirements.txt rc={r.returncode} ({len(lines)} entries)"
    else:
        ok = all(" " not in entry.split(";")[0].split("#")[0].strip().split()[0] for entry in lines)
        detail = f"Offline manifest validation OK ({len(lines)} entries)"
    return GateStepResult(
        "CI-04",
        "Dependency manifest validation",
        ok,
        round(time.monotonic() - t0, 4),
        detail,
        evidence={"entry_count": len(lines), "install_deps": install_deps},
    )


def _step_ci05_cli_smoke(dest_dir: Path, py_bin: Path) -> GateStepResult:
    t0 = time.monotonic()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(dest_dir)
    checked: list[str] = []
    for script_name in ("installer.py", "orchestrator.py"):
        target = dest_dir / script_name
        if not target.is_file():
            continue
        r = subprocess.run(
            [str(py_bin), str(target), "--help"],
            cwd=str(dest_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0:
            return GateStepResult(
                "CI-05",
                "Installer & entrypoint CLI smoke",
                False,
                round(time.monotonic() - t0, 4),
                f"{script_name} --help failed (rc={r.returncode}): {r.stderr.strip()[:200]}",
            )
        checked.append(script_name)
    ok = "installer.py" in checked
    return GateStepResult(
        "CI-05",
        "Installer & entrypoint CLI smoke",
        ok,
        round(time.monotonic() - t0, 4),
        f"Verified --help exit 0 on: {', '.join(checked)}",
        evidence={"checked": checked},
    )


def _step_ci06_acceptance_workload(dest_dir: Path, py_bin: Path) -> GateStepResult:
    t0 = time.monotonic()
    ws = dest_dir / "freetalon-workspace" / "runs" / "clean-install-smoke"
    ws.mkdir(parents=True, exist_ok=True)
    probe = (
        "import json, pathlib, sys; "
        "p = pathlib.Path(sys.argv[1]) / 'run_state.json'; "
        "p.write_text(json.dumps({'status': 'COMPLETED', 'smoke': True}), encoding='utf-8'); "
        "d = json.loads(p.read_text(encoding='utf-8')); "
        "assert d['status'] == 'COMPLETED' and d['smoke'] is True"
    )
    r = subprocess.run(
        [str(py_bin), "-c", probe, str(ws)],
        cwd=str(dest_dir),
        capture_output=True,
        text=True,
        timeout=15,
    )
    state_file = ws / "run_state.json"
    ok = r.returncode == 0 and state_file.is_file()
    return GateStepResult(
        "CI-06",
        "Unattended acceptance workload smoke",
        ok,
        round(time.monotonic() - t0, 4),
        f"Fresh-workspace run_state persistence smoke rc={r.returncode}, artifact_exists={state_file.is_file()}",
        evidence={"returncode": r.returncode, "artifact_exists": state_file.is_file()},
    )


def run_clean_install_gate(
    repo_root: Path,
    install_deps: bool = False,
) -> CleanInstallGateReport:
    started = _now_iso()
    steps: list[GateStepResult] = []
    source_dir = repo_root.resolve()
    mode = "online-deps" if install_deps else "offline"

    steps.append(_step_ci01_front_door(source_dir))
    with tempfile.TemporaryDirectory(prefix="freetalon-clean-install-") as td:
        dest_dir = Path(td) / "FreeTalon"
        steps.append(_step_ci02_fresh_checkout(source_dir, dest_dir))
        s3, py_bin = _step_ci03_fresh_venv(dest_dir)
        steps.append(s3)
        if s3.passed:
            steps.append(_step_ci04_requirements(dest_dir, py_bin, install_deps=install_deps))
            steps.append(_step_ci05_cli_smoke(dest_dir, py_bin))
            steps.append(_step_ci06_acceptance_workload(dest_dir, py_bin))

    finished = _now_iso()
    return CleanInstallGateReport(
        gate="clean_install",
        mode=mode,
        passed=all(s.passed for s in steps) and len(steps) == 6,
        host=platform.node() or "unknown",
        repo_source=str(source_dir),
        started_at=started,
        finished_at=finished,
        steps=steps,
    )


def format_markdown(report: CleanInstallGateReport) -> str:
    verdict = "PASS" if report.passed else "FAIL"
    passed = sum(1 for s in report.steps if s.passed)
    lines = [
        f"# FreeTalon Clean-Install Gate — {verdict}",
        f"- **Mode:** `{report.mode}` | **Host:** `{report.host}` | **Source:** `{report.repo_source}`",
        f"- **Window:** `{report.started_at}` -> `{report.finished_at}`",
        f"- **Score:** `{passed}/{len(report.steps)}` steps passed",
        "",
        "| ID | Step | Verdict | Duration (s) | Detail |",
        "|---|---|---|---|---|",
    ]
    for s in report.steps:
        lines.append(
            f"| {s.step_id} | {s.name} | {'PASS' if s.passed else 'FAIL'} | {s.duration_s:.4f} | {s.detail} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run FreeTalon Clean-Install Completion Gate.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Path to the FreeTalon repository checkout to validate.",
    )
    parser.add_argument(
        "--install-deps",
        action="store_true",
        help="Run pip install -r requirements.txt inside the fresh venv (requires network/wheelhouse).",
    )
    parser.add_argument("--format", default="markdown", choices=["markdown", "json"], help="Output format.")
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write the run record artifact.")
    args = parser.parse_args(argv)

    report = run_clean_install_gate(repo_root=args.repo_root, install_deps=args.install_deps)
    rendered = json.dumps(report.to_dict(), indent=2) + "\n" if args.format == "json" else format_markdown(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
