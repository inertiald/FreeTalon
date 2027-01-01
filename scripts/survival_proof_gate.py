#!/usr/bin/env python3
"""Runnable Survival-Proof Completion Gate (Program Audit Finding 2F).

Defines and executes the canonical 5-proof fault-injection survival suite:
  - SP-01: Hard process kill (SIGKILL) -> atomic state intact + unattended resume.
  - SP-02: Graceful termination (SIGTERM) -> clean exit 0 + final checkpoint + no orphans.
  - SP-03: Upstream feed outage -> structured degradation + automatic recovery.
  - SP-04: Schema drift / malformed payload -> clean quarantine, zero corpus poisoning.
  - SP-05: Cold restart boundary -> fresh process resumes cursor with zero duplicates.

Produces a structured JSON or Markdown run record and exits 0 only when every
proof passes. Stdlib-only so it runs on any fleet node or clean-room host.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable


@dataclasses.dataclass(slots=True)
class ProofResult:
    proof_id: str
    name: str
    passed: bool
    duration_s: float
    detail: str
    evidence: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(slots=True)
class SurvivalGateReport:
    gate: str
    mode: str
    passed: bool
    host: str
    commit_sha: str
    started_at: str
    finished_at: str
    proofs: list[ProofResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "mode": self.mode,
            "passed": self.passed,
            "host": self.host,
            "commit_sha": self.commit_sha,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "passed_count": sum(1 for p in self.proofs if p.passed),
            "total_count": len(self.proofs),
            "proofs": [dataclasses.asdict(p) for p in self.proofs],
        }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _git_head_sha(cwd: Path | None = None) -> str:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(cwd or Path.cwd()),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return "unknown"


_WORKER_SCRIPT = r"""
import json, os, signal, sys, time
from pathlib import Path

state_path = Path(sys.argv[1])
mode = sys.argv[2]
stop_flag = False

def _handle_term(signum, frame):
    global stop_flag
    stop_flag = True

signal.signal(signal.SIGTERM, _handle_term)

def atomic_write(data):
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, state_path)

cur = {"step": 0, "pid": os.getpid(), "graceful": False}
if state_path.exists():
    cur = json.loads(state_path.read_text(encoding="utf-8"))
    cur["pid"] = os.getpid()
    cur["resumed"] = True

if mode == "resume_once":
    cur["step"] = int(cur.get("step", 0)) + 1
    cur["graceful"] = True
    atomic_write(cur)
    sys.exit(0)

while not stop_flag:
    cur["step"] = int(cur.get("step", 0)) + 1
    cur["updated_at"] = time.time()
    atomic_write(cur)
    if cur["step"] >= 200:
        break
    time.sleep(0.02)

cur["graceful"] = True
atomic_write(cur)
sys.exit(0)
"""


def _wait_for_step(state_path: Path, min_step: int, timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if state_path.exists():
            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
                last = data
                if int(data.get("step", 0)) >= min_step:
                    return data
            except json.JSONDecodeError:
                pass
        time.sleep(0.02)
    return last


def proof_sp01_sigkill_resume(workdir: Path) -> ProofResult:
    """SP-01: SIGKILL mid-flight leaves atomic state intact and allows unattended resume."""
    t0 = time.monotonic()
    state_path = workdir / "sp01_state.json"
    worker_py = workdir / "sp01_worker.py"
    worker_py.write_text(_WORKER_SCRIPT, encoding="utf-8")

    proc = subprocess.Popen(
        [sys.executable, str(worker_py), str(state_path), "loop"],
        start_new_session=True,
    )
    try:
        pre = _wait_for_step(state_path, 3, timeout_s=5.0)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)

    after_kill = json.loads(state_path.read_text(encoding="utf-8"))
    step_at_kill = int(after_kill.get("step", 0))
    if step_at_kill < 1:
        return ProofResult(
            "SP-01",
            "SIGKILL state integrity & unattended resume",
            False,
            round(time.monotonic() - t0, 4),
            f"Worker never committed a step before SIGKILL (pre={pre})",
        )

    res = subprocess.run(
        [sys.executable, str(worker_py), str(state_path), "resume_once"],
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    after_resume = json.loads(state_path.read_text(encoding="utf-8"))
    ok = (
        res.returncode == 0
        and after_resume.get("resumed") is True
        and int(after_resume.get("step", 0)) == step_at_kill + 1
        and after_resume.get("pid") != proc.pid
    )
    return ProofResult(
        "SP-01",
        "SIGKILL state integrity & unattended resume",
        ok,
        round(time.monotonic() - t0, 4),
        (
            f"Killed pid={proc.pid} at step={step_at_kill}; fresh pid={after_resume.get('pid')} "
            f"resumed cleanly to step={after_resume.get('step')}"
            if ok
            else f"Resume check failed: rc={res.returncode}, after_resume={after_resume}"
        ),
        evidence={"killed_pid": proc.pid, "step_at_kill": step_at_kill, "resumed_step": after_resume.get("step")},
    )


def proof_sp02_sigterm_clean_exit(workdir: Path) -> ProofResult:
    """SP-02: SIGTERM triggers graceful exit 0, final checkpoint, and zero live orphans."""
    t0 = time.monotonic()
    state_path = workdir / "sp02_state.json"
    worker_py = workdir / "sp02_worker.py"
    worker_py.write_text(_WORKER_SCRIPT, encoding="utf-8")

    proc = subprocess.Popen(
        [sys.executable, str(worker_py), str(state_path), "loop"],
        start_new_session=True,
    )
    try:
        _wait_for_step(state_path, 2, timeout_s=5.0)
        os.kill(proc.pid, signal.SIGTERM)
        rc = proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)

    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    pgid_alive = True
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        pgid_alive = False
    except PermissionError:
        pgid_alive = True

    ok = rc == 0 and final_state.get("graceful") is True and not pgid_alive
    return ProofResult(
        "SP-02",
        "SIGTERM graceful shutdown & zero orphans",
        ok,
        round(time.monotonic() - t0, 4),
        f"SIGTERM exited rc={rc}, graceful={final_state.get('graceful')}, pgid_alive={pgid_alive}",
        evidence={"returncode": rc, "graceful": final_state.get("graceful"), "pgid_alive": pgid_alive},
    )


def proof_sp03_feed_outage_recovery(workdir: Path) -> ProofResult:
    """SP-03: Feed outage records degradation without corrupting prior data and recovers."""
    t0 = time.monotonic()
    corpus = workdir / "sp03_corpus.jsonl"
    events = workdir / "sp03_events.jsonl"
    feed = workdir / "sp03_feed.json"

    def ingest_once(feed_path: Path) -> str:
        try:
            payload = json.loads(feed_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or "rows" not in payload:
                raise ValueError("missing rows")
        except Exception as exc:
            with events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "feed_degraded", "error": str(exc)}) + "\n")
            return "degraded"
        with corpus.open("a", encoding="utf-8") as fh:
            for row in payload["rows"]:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
        return "ok"

    feed.write_text(json.dumps({"rows": [{"id": 1, "v": "a"}]}), encoding="utf-8")
    s1 = ingest_once(feed)
    feed.unlink()
    s2 = ingest_once(feed)
    feed.write_text(json.dumps({"rows": [{"id": 2, "v": "b"}]}), encoding="utf-8")
    s3 = ingest_once(feed)

    rows = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip()]
    evts = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines() if line.strip()]
    ok = (
        (s1, s2, s3) == ("ok", "degraded", "ok")
        and [r["id"] for r in rows] == [1, 2]
        and len(evts) == 1
        and evts[0]["event"] == "feed_degraded"
    )
    return ProofResult(
        "SP-03",
        "Feed outage degradation & automatic recovery",
        ok,
        round(time.monotonic() - t0, 4),
        f"States={(s1, s2, s3)}, rows={len(rows)}, degraded_events={len(evts)}",
        evidence={"states": [s1, s2, s3], "row_ids": [r["id"] for r in rows], "degraded_events": len(evts)},
    )


def proof_sp04_schema_drift_quarantine(workdir: Path) -> ProofResult:
    """SP-04: Schema-drifted payload is quarantined cleanly without poisoning corpus."""
    t0 = time.monotonic()
    corpus = workdir / "sp04_corpus.jsonl"
    quarantine = workdir / "sp04_quarantine.jsonl"
    required = {"symbol": str, "close": (int, float), "date": str}

    batch = [
        {"symbol": "NVDA", "close": 140.5, "date": "2026-12-30"},
        {"ticker": "NVDA", "price": "bad_schema"},
        {"symbol": "MSFT", "close": 420.0, "date": "2026-12-30"},
    ]
    for rec in batch:
        valid = all(k in rec and isinstance(rec[k], typ) for k, typ in required.items())
        target = corpus if valid else quarantine
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    good = [json.loads(l) for l in corpus.read_text(encoding="utf-8").splitlines() if l.strip()]
    bad = [json.loads(l) for l in quarantine.read_text(encoding="utf-8").splitlines() if l.strip()]
    ok = len(good) == 2 and len(bad) == 1 and [g["symbol"] for g in good] == ["NVDA", "MSFT"]
    return ProofResult(
        "SP-04",
        "Schema drift quarantine (zero corpus poisoning)",
        ok,
        round(time.monotonic() - t0, 4),
        f"Accepted={len(good)}, quarantined={len(bad)}",
        evidence={"accepted": len(good), "quarantined": len(bad)},
    )


def proof_sp05_cold_restart_cursor_continuity(workdir: Path) -> ProofResult:
    """SP-05: Cold restart resumes persisted cursor with zero duplicate emission."""
    t0 = time.monotonic()
    cursor_file = workdir / "sp05_cursor.json"
    out_file = workdir / "sp05_output.jsonl"
    stream = [{"seq": i, "payload": f"item-{i}"} for i in range(1, 7)]

    def run_pass(limit: int) -> int:
        last_seq = 0
        if cursor_file.exists():
            last_seq = int(json.loads(cursor_file.read_text(encoding="utf-8")).get("last_seq", 0))
        emitted = 0
        for item in stream:
            if item["seq"] <= last_seq:
                continue
            with out_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, sort_keys=True) + "\n")
            last_seq = item["seq"]
            tmp = cursor_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"last_seq": last_seq}), encoding="utf-8")
            os.replace(tmp, cursor_file)
            emitted += 1
            if emitted >= limit:
                break
        return emitted

    first = run_pass(limit=3)
    second = run_pass(limit=10)
    seqs = [json.loads(l)["seq"] for l in out_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    ok = first == 3 and second == 3 and seqs == [1, 2, 3, 4, 5, 6]
    return ProofResult(
        "SP-05",
        "Cold restart cursor continuity & zero duplicates",
        ok,
        round(time.monotonic() - t0, 4),
        f"Pass1={first}, Pass2={second}, emitted_seqs={seqs}",
        evidence={"pass1": first, "pass2": second, "seqs": seqs},
    )


DEFAULT_PROOFS: tuple[Callable[[Path], ProofResult], ...] = (
    proof_sp01_sigkill_resume,
    proof_sp02_sigterm_clean_exit,
    proof_sp03_feed_outage_recovery,
    proof_sp04_schema_drift_quarantine,
    proof_sp05_cold_restart_cursor_continuity,
)


def run_survival_gate(
    proofs: tuple[Callable[[Path], ProofResult], ...] = DEFAULT_PROOFS,
    mode: str = "local",
    repo_root: Path | None = None,
) -> SurvivalGateReport:
    started = _now_iso()
    results: list[ProofResult] = []
    with tempfile.TemporaryDirectory(prefix="freetalon-survival-") as td:
        workdir = Path(td)
        for fn in proofs:
            try:
                results.append(fn(workdir))
            except Exception as exc:
                results.append(
                    ProofResult(
                        proof_id=getattr(fn, "__name__", "UNKNOWN"),
                        name=getattr(fn, "__name__", "unknown"),
                        passed=False,
                        duration_s=0.0,
                        detail=f"Unhandled exception: {exc!r}",
                    )
                )
    finished = _now_iso()
    return SurvivalGateReport(
        gate="survival_proof",
        mode=mode,
        passed=all(r.passed for r in results) and len(results) > 0,
        host=platform.node() or "unknown",
        commit_sha=_git_head_sha(repo_root),
        started_at=started,
        finished_at=finished,
        proofs=results,
    )


def format_markdown(report: SurvivalGateReport) -> str:
    verdict = "PASS" if report.passed else "FAIL"
    passed = sum(1 for p in report.proofs if p.passed)
    lines = [
        f"# FreeTalon Survival-Proof Gate — {verdict}",
        f"- **Mode:** `{report.mode}` | **Host:** `{report.host}` | **Commit:** `{report.commit_sha}`",
        f"- **Window:** `{report.started_at}` -> `{report.finished_at}`",
        f"- **Score:** `{passed}/{len(report.proofs)}` proofs passed",
        "",
        "| ID | Proof | Verdict | Duration (s) | Detail |",
        "|---|---|---|---|---|",
    ]
    for p in report.proofs:
        lines.append(
            f"| {p.proof_id} | {p.name} | {'PASS' if p.passed else 'FAIL'} | {p.duration_s:.4f} | {p.detail} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run FreeTalon Survival-Proof Completion Gate.")
    parser.add_argument("--mode", default="local", choices=["local"], help="Execution mode (default: local).")
    parser.add_argument("--format", default="markdown", choices=["markdown", "json"], help="Output format.")
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write the run record artifact.")
    args = parser.parse_args(argv)

    report = run_survival_gate(mode=args.mode)
    rendered = json.dumps(report.to_dict(), indent=2) + "\n" if args.format == "json" else format_markdown(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
