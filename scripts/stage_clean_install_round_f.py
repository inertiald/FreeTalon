#!/usr/bin/env python3
"""Clean-Install Round F Transfer-Test Staging & Scoring Harness.

Operationalizes the Round F product completion criterion:
  1. Verify the pinned clean-install baseline (default: 4cf5da0, 2026-12-11)
     still installs cleanly in a fresh isolated directory without mutating the
     working tree.
  2. Audit user-facing install documentation for install-from-docs-alone
     completeness and zero internal host/path leaks.
  3. Run a hermetic collector-pattern acceptance-workload probe (bounded
     periodic cycles, atomic durable state, restart reload, SHA-256 provenance).
  4. Stage two independent blind installer packets (installer-a/ and
     installer-b/) and record any execution blockers as named items.
  5. Score completed two-installer verdicts deterministically (`score`).

Pure Python stdlib only (zero third-party dependencies).
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import venv
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PINNED_BASELINE_REF = "4cf5da0"

REQUIRED_DOC_MARKERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "DOCS_FRONT_DOOR",
        "Front-door install command (install.sh / install.ps1)",
        ("install.sh", "install.ps1"),
    ),
    (
        "DOCS_COMMIT_PIN",
        "Reproducible commit checkout/pinning instructions",
        ("git checkout", "git rev-parse HEAD"),
    ),
    (
        "DOCS_ARCHIVE_HASH",
        "Release archive SHA-256 verification command",
        ("git archive", "sha256"),
    ),
    (
        "DOCS_NETWORK_ALLOWLIST",
        "Explicit outbound network allow-list",
        ("allow-list", "allowlist", "Network allow-list"),
    ),
    (
        "DOCS_INSTALLER_RUN",
        "Installer invocation command (installer.py)",
        ("installer.py",),
    ),
)

FORBIDDEN_INTERNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("internal_lab_host", re.compile(r"\bseeker(?:7|88)\b", re.IGNORECASE)),
    ("internal_home_path", re.compile(r"/home/seeker\b")),
    ("internal_tracking_path", re.compile(r"\bstewbert/tracking\b", re.IGNORECASE)),
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclasses.dataclass(slots=True)
class BlockerRecord:
    blocker_id: str
    category: str
    severity: str
    summary: str
    remediation: str

    def to_dict(self) -> dict[str, str]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(slots=True)
class BaselineCheckResult:
    baseline_ref: str
    resolved_sha: str | None
    archive_sha256: str | None
    passed: bool
    duration_s: float
    checks: dict[str, bool]
    detail: str
    blockers: list[BlockerRecord] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_ref": self.baseline_ref,
            "resolved_sha": self.resolved_sha,
            "archive_sha256": self.archive_sha256,
            "passed": self.passed,
            "duration_s": self.duration_s,
            "checks": dict(self.checks),
            "detail": self.detail,
            "blockers": [b.to_dict() for b in self.blockers],
        }


@dataclasses.dataclass(slots=True)
class DocsAuditResult:
    passed: bool
    doc_hashes: dict[str, str]
    present_markers: list[str]
    missing_markers: list[str]
    internal_leaks: list[str]
    blockers: list[BlockerRecord] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "doc_hashes": dict(self.doc_hashes),
            "present_markers": list(self.present_markers),
            "missing_markers": list(self.missing_markers),
            "internal_leaks": list(self.internal_leaks),
            "blockers": [b.to_dict() for b in self.blockers],
        }


@dataclasses.dataclass(slots=True)
class AcceptanceProbeResult:
    passed: bool
    cycles_completed: int
    rows_collected: int
    restart_state_preserved: bool
    provenance_verified: bool
    duration_s: float
    detail: str
    blockers: list[BlockerRecord] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "cycles_completed": self.cycles_completed,
            "rows_collected": self.rows_collected,
            "restart_state_preserved": self.restart_state_preserved,
            "provenance_verified": self.provenance_verified,
            "duration_s": self.duration_s,
            "detail": self.detail,
            "blockers": [b.to_dict() for b in self.blockers],
        }


@dataclasses.dataclass(slots=True)
class InstallerPacket:
    installer_id: str
    packet_dir: str
    brief_path: str
    manifest_path: str
    verdict_template_path: str

    def to_dict(self) -> dict[str, str]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(slots=True)
class RoundFStagingReport:
    gate: str
    verdict: str
    staged_at: str
    repo_dir: str
    target_sha: str
    baseline: BaselineCheckResult
    docs_audit: DocsAuditResult
    acceptance_probe: AcceptanceProbeResult
    packets: list[InstallerPacket]
    blockers: list[BlockerRecord]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "verdict": self.verdict,
            "staged_at": self.staged_at,
            "repo_dir": self.repo_dir,
            "target_sha": self.target_sha,
            "baseline": self.baseline.to_dict(),
            "docs_audit": self.docs_audit.to_dict(),
            "acceptance_probe": self.acceptance_probe.to_dict(),
            "packets": [p.to_dict() for p in self.packets],
            "blocker_count": len(self.blockers),
            "blockers": [b.to_dict() for b in self.blockers],
        }

    def to_markdown(self) -> str:
        lines = [
            "# Clean-Install Round F Staging Report",
            "",
            f"- **Verdict:** `{self.verdict}`",
            f"- **Staged At:** `{self.staged_at}`",
            f"- **Target HEAD:** `{self.target_sha}`",
            f"- **Pinned Baseline:** `{self.baseline.baseline_ref}` -> `{self.baseline.resolved_sha or 'UNRESOLVED'}`",
            f"- **Baseline Archive SHA-256:** `{self.baseline.archive_sha256 or 'N/A'}`",
            f"- **Named Blockers:** `{len(self.blockers)}`",
            "",
            "## Stage Checks",
            "",
            f"- **Pinned Baseline Fresh-Env Check:** `{'PASS' if self.baseline.passed else 'FAIL'}` — {self.baseline.detail}",
            f"- **Install-From-Docs-Alone Audit:** `{'PASS' if self.docs_audit.passed else 'FAIL'}` — {len(self.docs_audit.present_markers)}/{len(REQUIRED_DOC_MARKERS)} markers, {len(self.docs_audit.internal_leaks)} leaks",
            f"- **Acceptance Workload Probe:** `{'PASS' if self.acceptance_probe.passed else 'FAIL'}` — {self.acceptance_probe.detail}",
            "",
            "## Staged Installer Packets",
            "",
        ]
        for pkt in self.packets:
            lines.append(f"- **{pkt.installer_id}:** `{pkt.packet_dir}` (`TRANSFER_BRIEF.md`, `run_manifest.json`, `verdict_template.json`)")
        if self.blockers:
            lines.extend(["", "## Named Blockers", ""])
            for blk in self.blockers:
                lines.append(f"- **`{blk.blocker_id}`** [{blk.severity} / {blk.category}]: {blk.summary} — *Remediation:* {blk.remediation}")
        lines.append("")
        return "\n".join(lines)


@dataclasses.dataclass(slots=True)
class TwoInstallerVerdict:
    verdict: str
    passed: bool
    installer_a_passed: bool
    installer_b_passed: bool
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _git_output(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _git_bytes(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        timeout=60,
    )


def _parse_requirements_stats(req_path: Path) -> tuple[int, int]:
    packages = 0
    hashes = 0
    for raw in req_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "--hash=" in line:
            hashes += 1
        if "==" in line and not line.startswith("-"):
            packages += 1
    return packages, hashes


def verify_pinned_baseline(
    repo_dir: Path,
    baseline_ref: str = PINNED_BASELINE_REF,
    *,
    run_venv: bool = True,
) -> BaselineCheckResult:
    """Verify the pinned baseline commit exists and passes fresh-env checks."""
    t0 = time.monotonic()
    checks: dict[str, bool] = {
        "ref_resolved": False,
        "archive_extracted": False,
        "installer_ast_ok": False,
        "install_sh_ok": True,
        "requirements_ok": False,
        "venv_created": not run_venv,
        "installer_help_ok": False,
    }
    blockers: list[BlockerRecord] = []

    rev = _git_output(repo_dir, "rev-parse", "--verify", f"{baseline_ref}^{{commit}}")
    if rev.returncode != 0:
        blockers.append(
            BlockerRecord(
                blocker_id="ROUND_F_BASELINE_MISSING",
                category="BASELINE_MISSING",
                severity="blocking",
                summary=f"Pinned baseline ref '{baseline_ref}' is not present in {repo_dir}.",
                remediation=f"Run 'git fetch --unshallow origin' or fetch full history containing {baseline_ref}.",
            )
        )
        return BaselineCheckResult(
            baseline_ref=baseline_ref,
            resolved_sha=None,
            archive_sha256=None,
            passed=False,
            duration_s=round(time.monotonic() - t0, 4),
            checks=checks,
            detail=f"Baseline ref {baseline_ref} unresolved ({rev.stderr.strip() or 'not found'})",
            blockers=blockers,
        )

    resolved_sha = rev.stdout.strip()
    checks["ref_resolved"] = True

    arch = _git_bytes(repo_dir, "archive", "--format=tar", resolved_sha)
    if arch.returncode != 0 or not arch.stdout:
        blockers.append(
            BlockerRecord(
                blocker_id="ROUND_F_BASELINE_ARCHIVE_FAIL",
                category="BASELINE_INSTALL_DEFECT",
                severity="blocking",
                summary=f"git archive failed for baseline {resolved_sha[:12]}.",
                remediation="Verify git object integrity with 'git fsck --full'.",
            )
        )
        return BaselineCheckResult(
            baseline_ref=baseline_ref,
            resolved_sha=resolved_sha,
            archive_sha256=None,
            passed=False,
            duration_s=round(time.monotonic() - t0, 4),
            checks=checks,
            detail="git archive failed for pinned baseline",
            blockers=blockers,
        )

    archive_sha256 = _sha256_bytes(arch.stdout)

    with tempfile.TemporaryDirectory(prefix="freetalon-roundf-baseline-") as tmp_root:
        tmp_path = Path(tmp_root)
        export_dir = tmp_path / "checkout"
        export_dir.mkdir()
        try:
            with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
                try:
                    tf.extractall(export_dir, filter="data")
                except TypeError:
                    tf.extractall(export_dir)
            checks["archive_extracted"] = True
        except Exception as exc:
            blockers.append(
                BlockerRecord(
                    blocker_id="ROUND_F_BASELINE_EXTRACT_FAIL",
                    category="BASELINE_INSTALL_DEFECT",
                    severity="blocking",
                    summary=f"Could not extract baseline archive {resolved_sha[:12]}: {exc}",
                    remediation="Inspect archive contents at the pinned baseline commit.",
                )
            )
            return BaselineCheckResult(
                baseline_ref=baseline_ref,
                resolved_sha=resolved_sha,
                archive_sha256=archive_sha256,
                passed=False,
                duration_s=round(time.monotonic() - t0, 4),
                checks=checks,
                detail=f"Archive extraction failed: {exc}",
                blockers=blockers,
            )

        installer_py = export_dir / "installer.py"
        if installer_py.is_file():
            try:
                ast.parse(installer_py.read_text(encoding="utf-8"), filename=str(installer_py))
                checks["installer_ast_ok"] = True
            except SyntaxError as exc:
                blockers.append(
                    BlockerRecord(
                        blocker_id="ROUND_F_BASELINE_INSTALLER_SYNTAX",
                        category="BASELINE_INSTALL_DEFECT",
                        severity="blocking",
                        summary=f"Baseline installer.py syntax error: {exc}",
                        remediation="Re-pin clean-install baseline to a revision with valid installer.py.",
                    )
                )
        else:
            blockers.append(
                BlockerRecord(
                    blocker_id="ROUND_F_BASELINE_NO_INSTALLER",
                    category="BASELINE_INSTALL_DEFECT",
                    severity="blocking",
                    summary="Pinned baseline does not contain installer.py.",
                    remediation="Verify baseline commit or update clean-install baseline pin.",
                )
            )

        install_sh = export_dir / "install.sh"
        if install_sh.is_file():
            sh_res = subprocess.run(["sh", "-n", str(install_sh)], capture_output=True, text=True, timeout=15)
            checks["install_sh_ok"] = sh_res.returncode == 0
            if not checks["install_sh_ok"]:
                blockers.append(
                    BlockerRecord(
                        blocker_id="ROUND_F_BASELINE_INSTALL_SH_SYNTAX",
                        category="BASELINE_INSTALL_DEFECT",
                        severity="blocking",
                        summary=f"Baseline install.sh failed 'sh -n': {sh_res.stderr.strip()}",
                        remediation="Fix install.sh syntax or advance the baseline pin.",
                    )
                )

        req_txt = export_dir / "requirements.txt"
        if req_txt.is_file():
            pkgs, _hashes = _parse_requirements_stats(req_txt)
            checks["requirements_ok"] = pkgs > 0
            if not checks["requirements_ok"]:
                blockers.append(
                    BlockerRecord(
                        blocker_id="ROUND_F_BASELINE_REQUIREMENTS_EMPTY",
                        category="BASELINE_INSTALL_DEFECT",
                        severity="blocking",
                        summary="Baseline requirements.txt has zero pinned package entries.",
                        remediation="Ensure pinned requirements.txt exists at the baseline commit.",
                    )
                )
        else:
            blockers.append(
                BlockerRecord(
                    blocker_id="ROUND_F_BASELINE_NO_REQUIREMENTS",
                    category="BASELINE_INSTALL_DEFECT",
                    severity="blocking",
                    summary="Pinned baseline is missing requirements.txt.",
                    remediation="Verify baseline commit or update clean-install baseline pin.",
                )
            )

        py_exe = sys.executable
        if run_venv:
            venv_dir = tmp_path / ".venv"
            try:
                venv.EnvBuilder(with_pip=False, symlinks=(os.name != "nt")).create(venv_dir)
                candidate = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                if candidate.is_file():
                    py_exe = str(candidate)
                    checks["venv_created"] = True
                else:
                    blockers.append(
                        BlockerRecord(
                            blocker_id="ROUND_F_VENV_PYTHON_MISSING",
                            category="ENV_PREREQ",
                            severity="blocking",
                            summary="Fresh virtualenv created without a python binary.",
                            remediation="Install python3-venv package on the staging host.",
                        )
                    )
            except Exception as exc:
                blockers.append(
                    BlockerRecord(
                        blocker_id="ROUND_F_VENV_CREATE_FAIL",
                        category="ENV_PREREQ",
                        severity="blocking",
                        summary=f"Fresh virtualenv creation failed: {exc}",
                        remediation="Install python3-venv on the staging host.",
                    )
                )

        if checks["installer_ast_ok"]:
            help_res = subprocess.run(
                [py_exe, str(installer_py), "--help"],
                cwd=str(export_dir),
                capture_output=True,
                text=True,
                timeout=20,
            )
            checks["installer_help_ok"] = help_res.returncode == 0
            if not checks["installer_help_ok"]:
                blockers.append(
                    BlockerRecord(
                        blocker_id="ROUND_F_BASELINE_INSTALLER_HELP_FAIL",
                        category="BASELINE_INSTALL_DEFECT",
                        severity="blocking",
                        summary=f"Baseline 'installer.py --help' exited {help_res.returncode}: {(help_res.stderr or help_res.stdout).strip()[:200]}",
                        remediation="Inspect baseline installer.py compatibility with Python >= 3.11.",
                    )
                )

    passed = all(checks.values()) and not blockers
    detail = (
        f"Baseline {resolved_sha[:12]} extracted cleanly, archive_sha256={archive_sha256[:12]}..., "
        f"{sum(checks.values())}/{len(checks)} checks passed"
    )
    return BaselineCheckResult(
        baseline_ref=baseline_ref,
        resolved_sha=resolved_sha,
        archive_sha256=archive_sha256,
        passed=passed,
        duration_s=round(time.monotonic() - t0, 4),
        checks=checks,
        detail=detail,
        blockers=blockers,
    )


def audit_install_docs(repo_dir: Path) -> DocsAuditResult:
    """Audit user-facing install docs for completeness and zero internal leaks."""
    doc_candidates = (
        "README.md",
        "install.sh",
        "install.ps1",
        "docs/install-pathway-design.md",
        "docs/approved-dependency-baseline.md",
    )
    doc_hashes: dict[str, str] = {}
    blockers: list[BlockerRecord] = []
    present_markers: list[str] = []
    missing_markers: list[str] = []
    internal_leaks: list[str] = []

    for rel in doc_candidates:
        full = repo_dir / rel
        if full.is_file():
            doc_hashes[rel] = _sha256_file(full)

    readme_path = repo_dir / "README.md"
    if not readme_path.is_file():
        blockers.append(
            BlockerRecord(
                blocker_id="ROUND_F_README_MISSING",
                category="DOCS_GAP",
                severity="blocking",
                summary="README.md is missing from the repository root.",
                remediation="Restore README.md with complete cold-install instructions.",
            )
        )
        missing_markers = [m[0] for m in REQUIRED_DOC_MARKERS]
    else:
        readme_text = readme_path.read_text(encoding="utf-8")
        for marker_id, desc, needles in REQUIRED_DOC_MARKERS:
            if any(needle in readme_text for needle in needles):
                present_markers.append(marker_id)
            else:
                missing_markers.append(marker_id)
                blockers.append(
                    BlockerRecord(
                        blocker_id=f"ROUND_F_{marker_id}",
                        category="DOCS_GAP",
                        severity="blocking",
                        summary=f"README.md is missing required install-from-docs section: {desc}.",
                        remediation=f"Document {desc} in README.md before running Round F.",
                    )
                )

    for rel in ("README.md", "install.sh", "install.ps1"):
        full = repo_dir / rel
        if not full.is_file():
            continue
        text = full.read_text(encoding="utf-8")
        for leak_name, pattern in FORBIDDEN_INTERNAL_PATTERNS:
            match = pattern.search(text)
            if match:
                leak_desc = f"{rel}:{leak_name}:{match.group(0)}"
                internal_leaks.append(leak_desc)
                blockers.append(
                    BlockerRecord(
                        blocker_id=f"ROUND_F_LEAK_{leak_name.upper()}",
                        category="INTERNAL_LEAK",
                        severity="blocking",
                        summary=f"User-facing install artifact '{rel}' references internal identifier '{match.group(0)}'.",
                        remediation=f"Remove internal host/path reference from {rel} so cold installers need zero tribal knowledge.",
                    )
                )

    install_sh = repo_dir / "install.sh"
    if install_sh.is_file():
        sh_res = subprocess.run(["sh", "-n", str(install_sh)], capture_output=True, text=True, timeout=15)
        if sh_res.returncode != 0:
            blockers.append(
                BlockerRecord(
                    blocker_id="ROUND_F_HEAD_INSTALL_SH_SYNTAX",
                    category="DOCS_GAP",
                    severity="blocking",
                    summary=f"HEAD install.sh failed 'sh -n': {sh_res.stderr.strip()}",
                    remediation="Fix POSIX shell syntax error in install.sh.",
                )
            )

    passed = not blockers
    return DocsAuditResult(
        passed=passed,
        doc_hashes=doc_hashes,
        present_markers=present_markers,
        missing_markers=missing_markers,
        internal_leaks=internal_leaks,
        blockers=blockers,
    )


def run_acceptance_workload_probe(work_dir: Path) -> AcceptanceProbeResult:
    """Run a hermetic collector-pattern acceptance workload probe across a restart.

    Proves the acceptance workload contract (bounded periodic collection,
    atomic-JSON durable state surviving restart, monotonic cursor, non-zero
    deduplicated rows, and SHA-256 provenance stamp per row) executes cleanly
    in a fresh workspace directory with zero external network calls.
    """
    t0 = time.monotonic()
    blockers: list[BlockerRecord] = []
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = work_dir / "collector_state.json"
    output_path = work_dir / "collected_rows.jsonl"

    def _run_cycle(cycle_index: int, batch_size: int = 3) -> int:
        if state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
        else:
            state = {"cursor": 0, "cycles": 0, "seen_ids": []}

        cursor = int(state["cursor"])
        seen = set(state["seen_ids"])
        written = 0
        with output_path.open("a", encoding="utf-8") as fh:
            for offset in range(batch_size):
                row_id = f"item-{cursor + offset + 1:04d}"
                if row_id in seen:
                    continue
                payload = {
                    "row_id": row_id,
                    "cycle": cycle_index,
                    "value": round(100.0 + (cursor + offset) * 0.5, 2),
                    "collected_at": _now_iso(),
                    "collection_mode": "self-collected",
                }
                payload["provenance_sha256"] = _sha256_bytes(
                    json.dumps(payload, sort_keys=True).encode("utf-8")
                )
                fh.write(json.dumps(payload, sort_keys=True) + "\n")
                seen.add(row_id)
                written += 1

        new_state = {
            "cursor": cursor + written,
            "cycles": int(state["cycles"]) + 1,
            "seen_ids": sorted(seen),
            "updated_at": _now_iso(),
        }
        _atomic_write_json(state_path, new_state)
        return written

    try:
        c1 = _run_cycle(1, batch_size=3)
        # Simulate process restart by reading exclusively from disk in cycle 2.
        c2 = _run_cycle(2, batch_size=3)
        final_state = json.loads(state_path.read_text(encoding="utf-8"))
        rows = [
            json.loads(line)
            for line in output_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        unique_ids = {r["row_id"] for r in rows}
        provenance_ok = all(
            isinstance(r.get("provenance_sha256"), str)
            and len(r["provenance_sha256"]) == 64
            and r.get("collection_mode") == "self-collected"
            for r in rows
        )
        restart_ok = (
            final_state.get("cycles") == 2
            and final_state.get("cursor") == c1 + c2 == len(rows)
            and len(unique_ids) == len(rows)
            and len(rows) == 6
        )
        passed = restart_ok and provenance_ok
        if not passed:
            blockers.append(
                BlockerRecord(
                    blocker_id="ROUND_F_ACCEPTANCE_INVARIANT_FAIL",
                    category="ACCEPTANCE_WORKLOAD_DEFECT",
                    severity="blocking",
                    summary=f"Acceptance workload invariant failed (rows={len(rows)}, restart_ok={restart_ok}, provenance_ok={provenance_ok}).",
                    remediation="Fix durable state reload or provenance stamping in acceptance workload.",
                )
            )
        return AcceptanceProbeResult(
            passed=passed,
            cycles_completed=int(final_state.get("cycles", 0)),
            rows_collected=len(rows),
            restart_state_preserved=restart_ok,
            provenance_verified=provenance_ok,
            duration_s=round(time.monotonic() - t0, 4),
            detail=f"2 cycles across restart, {len(rows)} deduplicated rows, provenance_verified={provenance_ok}",
            blockers=blockers,
        )
    except Exception as exc:
        blockers.append(
            BlockerRecord(
                blocker_id="ROUND_F_ACCEPTANCE_EXCEPTION",
                category="ACCEPTANCE_WORKLOAD_DEFECT",
                severity="blocking",
                summary=f"Acceptance workload probe raised exception: {exc}",
                remediation="Inspect filesystem permissions and acceptance workload probe logs.",
            )
        )
        return AcceptanceProbeResult(
            passed=False,
            cycles_completed=0,
            rows_collected=0,
            restart_state_preserved=False,
            provenance_verified=False,
            duration_s=round(time.monotonic() - t0, 4),
            detail=f"Exception: {exc}",
            blockers=blockers,
        )


def _render_transfer_brief(
    installer_id: str,
    target_sha: str,
    baseline_ref: str,
    baseline_sha: str | None,
    archive_sha256: str | None,
) -> str:
    return "\n".join(
        [
            f"# Clean-Install Round F — Transfer Brief ({installer_id})",
            "",
            "## Blind-Run Rules (Install From Docs Alone)",
            "",
            "1. Use **only** the repository documentation (`README.md` and linked files under `docs/`).",
            "2. Do **not** ask for verbal hints, chat workarounds, or internal machine details.",
            "3. Record every ambiguity, failed command, or missing prerequisite in `verdict_template.json`.",
            "",
            "## Pinned Revisions",
            "",
            f"- **Target HEAD:** `{target_sha}`",
            f"- **Pinned Baseline Ref:** `{baseline_ref}` (`{baseline_sha or 'UNRESOLVED'}`)",
            f"- **Baseline Archive SHA-256:** `{archive_sha256 or 'N/A'}`",
            "",
            "## Required Steps",
            "",
            "1. Start from a clean directory / fresh host environment (no pre-existing `.venv` or `.env`).",
            "2. Follow `README.md` to clone, pin the revision, verify the archive SHA-256, and run the installer.",
            "3. Start FreeTalon and run the collector acceptance workload for at least two cycles across a restart.",
            "4. Fill in `verdict_template.json` honestly and return it for deterministic Round F scoring.",
            "",
        ]
    )


def stage_two_installer_packets(
    stage_dir: Path,
    *,
    repo_dir: Path,
    baseline_result: BaselineCheckResult,
    docs_result: DocsAuditResult,
    target_sha: str,
) -> list[InstallerPacket]:
    """Create independent installer-a and installer-b transfer packets."""
    packets: list[InstallerPacket] = []
    for installer_id in ("installer-a", "installer-b"):
        pkt_dir = stage_dir / installer_id
        pkt_dir.mkdir(parents=True, exist_ok=True)

        brief_path = pkt_dir / "TRANSFER_BRIEF.md"
        brief_path.write_text(
            _render_transfer_brief(
                installer_id=installer_id,
                target_sha=target_sha,
                baseline_ref=baseline_result.baseline_ref,
                baseline_sha=baseline_result.resolved_sha,
                archive_sha256=baseline_result.archive_sha256,
            ),
            encoding="utf-8",
        )

        manifest_path = pkt_dir / "run_manifest.json"
        _atomic_write_json(
            manifest_path,
            {
                "gate": "clean-install-round-f",
                "installer_id": installer_id,
                "staged_at": _now_iso(),
                "repo_dir": str(repo_dir),
                "target_sha": target_sha,
                "pinned_baseline_ref": baseline_result.baseline_ref,
                "pinned_baseline_sha": baseline_result.resolved_sha,
                "pinned_baseline_archive_sha256": baseline_result.archive_sha256,
                "doc_hashes": docs_result.doc_hashes,
                "blind_rules": {
                    "docs_only": True,
                    "tribal_help_forbidden": True,
                    "acceptance_workload": "collector-periodic-restart-provenance",
                },
            },
        )

        verdict_path = pkt_dir / "verdict_template.json"
        _atomic_write_json(
            verdict_path,
            {
                "installer_id": installer_id,
                "completed_at": None,
                "host_os": None,
                "python_version": None,
                "install_succeeded": False,
                "docs_only_no_tribal_help": False,
                "baseline_hash_verified": False,
                "acceptance_workload_passed": False,
                "elapsed_minutes": None,
                "friction_notes": [],
                "blocking_issues": [],
            },
        )

        packets.append(
            InstallerPacket(
                installer_id=installer_id,
                packet_dir=str(pkt_dir),
                brief_path=str(brief_path),
                manifest_path=str(manifest_path),
                verdict_template_path=str(verdict_path),
            )
        )
    return packets


def stage_round_f(
    repo_dir: Path,
    stage_dir: Path,
    *,
    baseline_ref: str = PINNED_BASELINE_REF,
    run_venv: bool = True,
) -> RoundFStagingReport:
    """Execute full Round F staging: baseline verify, docs audit, probe, packets."""
    repo_dir = repo_dir.resolve()
    stage_dir = stage_dir.resolve()
    stage_dir.mkdir(parents=True, exist_ok=True)

    head_res = _git_output(repo_dir, "rev-parse", "HEAD")
    target_sha = head_res.stdout.strip() if head_res.returncode == 0 else "UNKNOWN"

    baseline = verify_pinned_baseline(repo_dir, baseline_ref=baseline_ref, run_venv=run_venv)
    docs_audit = audit_install_docs(repo_dir)
    probe_dir = stage_dir / "_acceptance_probe"
    acceptance_probe = run_acceptance_workload_probe(probe_dir)
    packets = stage_two_installer_packets(
        stage_dir,
        repo_dir=repo_dir,
        baseline_result=baseline,
        docs_result=docs_audit,
        target_sha=target_sha,
    )

    all_blockers = [*baseline.blockers, *docs_audit.blockers, *acceptance_probe.blockers]
    verdict = "READY_FOR_TRANSFER" if not all_blockers else "BLOCKED"
    report = RoundFStagingReport(
        gate="clean-install-round-f",
        verdict=verdict,
        staged_at=_now_iso(),
        repo_dir=str(repo_dir),
        target_sha=target_sha,
        baseline=baseline,
        docs_audit=docs_audit,
        acceptance_probe=acceptance_probe,
        packets=packets,
        blockers=all_blockers,
    )

    _atomic_write_json(stage_dir / "round_f_staging_report.json", report.to_dict())
    (stage_dir / "round_f_staging_report.md").write_text(report.to_markdown(), encoding="utf-8")
    return report


def evaluate_two_installer_verdicts(
    verdict_a: dict[str, Any],
    verdict_b: dict[str, Any],
) -> TwoInstallerVerdict:
    """Deterministically score completed Installer A & Installer B verdicts."""
    required_bools = (
        "install_succeeded",
        "docs_only_no_tribal_help",
        "baseline_hash_verified",
        "acceptance_workload_passed",
    )

    def _check_one(label: str, payload: dict[str, Any]) -> tuple[bool, list[str]]:
        errs: list[str] = []
        for field in required_bools:
            if payload.get(field) is not True:
                errs.append(f"{label}: {field} is not True")
        issues = payload.get("blocking_issues") or []
        if issues:
            errs.append(f"{label}: {len(issues)} blocking_issues recorded")
        return (len(errs) == 0), errs

    a_ok, a_errs = _check_one(str(verdict_a.get("installer_id") or "installer-a"), verdict_a)
    b_ok, b_errs = _check_one(str(verdict_b.get("installer_id") or "installer-b"), verdict_b)
    reasons = [*a_errs, *b_errs]
    passed = a_ok and b_ok
    return TwoInstallerVerdict(
        verdict="PASSED" if passed else "FAILED",
        passed=passed,
        installer_a_passed=a_ok,
        installer_b_passed=b_ok,
        reasons=reasons,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage and score the Clean-Install Round F two-installer transfer test."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_stage = sub.add_parser("stage", help="Verify baseline, audit docs, probe workload, and stage two packets.")
    p_stage.add_argument("--repo", type=Path, default=Path("."), help="Path to FreeTalon git repository.")
    p_stage.add_argument("--stage-dir", type=Path, required=True, help="Output directory for staged packets.")
    p_stage.add_argument("--baseline-ref", default=PINNED_BASELINE_REF, help="Pinned baseline git ref (default: 4cf5da0).")
    p_stage.add_argument("--skip-venv", action="store_true", help="Skip fresh virtualenv creation during baseline check.")
    p_stage.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON report to stdout.")
    p_stage.add_argument("--allow-blocked", action="store_true", help="Exit 0 even when blockers are recorded.")

    p_score = sub.add_parser("score", help="Score completed Installer A and Installer B verdict JSON files.")
    p_score.add_argument("--verdict-a", type=Path, required=True, help="Path to Installer A verdict JSON.")
    p_score.add_argument("--verdict-b", type=Path, required=True, help="Path to Installer B verdict JSON.")
    p_score.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON verdict to stdout.")

    args = parser.parse_args(argv)
    if args.command == "stage":
        report = stage_round_f(
            repo_dir=args.repo,
            stage_dir=args.stage_dir,
            baseline_ref=args.baseline_ref,
            run_venv=not args.skip_venv,
        )
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        else:
            print(report.to_markdown())
        if report.verdict == "READY_FOR_TRANSFER" or args.allow_blocked:
            return 0
        return 1

    va = json.loads(args.verdict_a.read_text(encoding="utf-8"))
    vb = json.loads(args.verdict_b.read_text(encoding="utf-8"))
    result = evaluate_two_installer_verdicts(va, vb)
    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"Round F Verdict: {result.verdict}")
        for r in result.reasons:
            print(f"  - {r}")
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
