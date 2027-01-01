"""Generic restart-surviving tenant project runtime for FreeTalon.

Pure-stdlib, zero-dependency implementation of the FreeTalon Project Runtime
(BOARD.md §6 INTAKE #23 and #24, PLAN.md §3 Item 1):
- Declarative tenant project contract (ProjectSpec)
- Atomic-JSON durable state store surviving restarts/crashes (ProjectStateStore)
- Orphan/crash recovery for interrupted in-flight runs
- Bounded exponential-backoff retries (RetryPolicy)
- Runtime-stamped SHA-256 provenance lineage (ProvenanceStamp)
- Deterministic post-run declared checks (DeclaredCheck, CheckResult)
- Honest escalation & unplanned-intervention ledger (EscalationRecord, InterventionRecord)

Layer rule: zero domain-specific logic lives here; projects are generic tenants.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


class RunStatus(str, Enum):
    """Terminal or transitional status of a tenant project run."""

    IN_FLIGHT = "IN_FLIGHT"
    COMPLETED = "COMPLETED"
    FAILED_EXECUTION = "FAILED_EXECUTION"
    FAILED_CHECK = "FAILED_CHECK"
    RECOVERED_INTERRUPTED = "RECOVERED_INTERRUPTED"
    ESCALATED = "ESCALATED"


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry & backoff policy for transient tenant failures."""

    max_attempts: int = 3
    base_backoff_s: float = 60.0
    max_backoff_s: float = 3600.0
    backoff_multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_backoff_s < 0:
            raise ValueError("base_backoff_s must be >= 0")
        if self.max_backoff_s < self.base_backoff_s:
            raise ValueError("max_backoff_s must be >= base_backoff_s")
        if self.backoff_multiplier < 1.0:
            raise ValueError("backoff_multiplier must be >= 1.0")

    def compute_backoff_s(self, failure_count: int) -> float:
        """Compute bounded backoff delay in seconds for 1-based failure_count."""
        if failure_count <= 0:
            return 0.0
        delay = self.base_backoff_s * (self.backoff_multiplier ** (failure_count - 1))
        return min(delay, self.max_backoff_s)


@dataclass(frozen=True)
class CheckResult:
    """Result of evaluating a single declared post-run check."""

    name: str
    passed: bool
    detail: str = ""
    retryable: bool = False
    metrics: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeclaredCheck:
    """Named deterministic check evaluated by the runtime on every RunOutcome."""

    name: str
    evaluator: Callable[["RunOutcome"], CheckResult]


@dataclass(frozen=True)
class RunOutcome:
    """Structured result returned by a tenant project's worker callable."""

    ok: bool
    source_kind: str = "self-collected"
    records_collected: int = 0
    records_expected: int = 0
    payload: Any = None
    inputs_summary: Any = None
    error: Optional[str] = None
    retryable: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProvenanceStamp:
    """Runtime-stamped cryptographic lineage for a tenant project run."""

    project_id: str
    run_id: str
    started_at: float
    completed_at: float
    source_kind: str
    inputs_sha256: str
    output_sha256: str
    records_collected: int
    records_expected: int
    checks_passed: bool
    check_names: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["check_names"] = list(self.check_names)
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProvenanceStamp":
        return cls(
            project_id=str(data["project_id"]),
            run_id=str(data["run_id"]),
            started_at=float(data["started_at"]),
            completed_at=float(data["completed_at"]),
            source_kind=str(data["source_kind"]),
            inputs_sha256=str(data["inputs_sha256"]),
            output_sha256=str(data["output_sha256"]),
            records_collected=int(data["records_collected"]),
            records_expected=int(data["records_expected"]),
            checks_passed=bool(data["checks_passed"]),
            check_names=tuple(data.get("check_names", ())),
        )


@dataclass(frozen=True)
class EscalationRecord:
    """Honest escalation emitted when a tenant cannot satisfy its contract."""

    escalation_id: str
    project_id: str
    run_id: str
    created_at: float
    reason: str
    detail: str
    consecutive_failures: int
    acknowledged: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EscalationRecord":
        return cls(
            escalation_id=str(data["escalation_id"]),
            project_id=str(data["project_id"]),
            run_id=str(data["run_id"]),
            created_at=float(data["created_at"]),
            reason=str(data["reason"]),
            detail=str(data["detail"]),
            consecutive_failures=int(data["consecutive_failures"]),
            acknowledged=bool(data.get("acknowledged", False)),
        )


@dataclass(frozen=True)
class InterventionRecord:
    """Ledger entry for operator interventions (feeds capability_metrics)."""

    intervention_id: str
    project_id: str
    recorded_at: float
    planned: bool
    actor: str
    summary: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "InterventionRecord":
        return cls(
            intervention_id=str(data["intervention_id"]),
            project_id=str(data["project_id"]),
            recorded_at=float(data["recorded_at"]),
            planned=bool(data["planned"]),
            actor=str(data["actor"]),
            summary=str(data["summary"]),
        )


@dataclass(frozen=True)
class RunRecord:
    """Persisted record of one tenant run attempt."""

    run_id: str
    project_id: str
    attempt: int
    started_at: float
    completed_at: float
    status: str
    error: Optional[str] = None
    checks: Tuple[Dict[str, Any], ...] = ()
    provenance: Optional[ProvenanceStamp] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "attempt": self.attempt,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "status": self.status,
            "error": self.error,
            "checks": list(self.checks),
            "provenance": self.provenance.to_dict() if self.provenance else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunRecord":
        prov_raw = data.get("provenance")
        return cls(
            run_id=str(data["run_id"]),
            project_id=str(data["project_id"]),
            attempt=int(data["attempt"]),
            started_at=float(data["started_at"]),
            completed_at=float(data["completed_at"]),
            status=str(data["status"]),
            error=data.get("error"),
            checks=tuple(data.get("checks", ())),
            provenance=ProvenanceStamp.from_dict(prov_raw) if prov_raw else None,
        )


@dataclass
class ProjectState:
    """Durable per-project runtime state surviving restarts and crashes."""

    project_id: str
    next_due_at: float = 0.0
    last_run_at: Optional[float] = None
    last_success_at: Optional[float] = None
    consecutive_failures: int = 0
    in_flight_run_id: Optional[str] = None
    in_flight_started_at: Optional[float] = None
    total_runs: int = 0
    total_successes: int = 0
    total_escalations: int = 0
    recent_runs: List[RunRecord] = field(default_factory=list)
    open_escalations: List[EscalationRecord] = field(default_factory=list)
    interventions: List[InterventionRecord] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "next_due_at": self.next_due_at,
            "last_run_at": self.last_run_at,
            "last_success_at": self.last_success_at,
            "consecutive_failures": self.consecutive_failures,
            "in_flight_run_id": self.in_flight_run_id,
            "in_flight_started_at": self.in_flight_started_at,
            "total_runs": self.total_runs,
            "total_successes": self.total_successes,
            "total_escalations": self.total_escalations,
            "recent_runs": [r.to_dict() for r in self.recent_runs],
            "open_escalations": [e.to_dict() for e in self.open_escalations],
            "interventions": [i.to_dict() for i in self.interventions],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectState":
        return cls(
            project_id=str(data["project_id"]),
            next_due_at=float(data.get("next_due_at", 0.0)),
            last_run_at=data.get("last_run_at"),
            last_success_at=data.get("last_success_at"),
            consecutive_failures=int(data.get("consecutive_failures", 0)),
            in_flight_run_id=data.get("in_flight_run_id"),
            in_flight_started_at=data.get("in_flight_started_at"),
            total_runs=int(data.get("total_runs", 0)),
            total_successes=int(data.get("total_successes", 0)),
            total_escalations=int(data.get("total_escalations", 0)),
            recent_runs=[RunRecord.from_dict(r) for r in data.get("recent_runs", [])],
            open_escalations=[
                EscalationRecord.from_dict(e) for e in data.get("open_escalations", [])
            ],
            interventions=[
                InterventionRecord.from_dict(i) for i in data.get("interventions", [])
            ],
        )


@dataclass(frozen=True)
class ProjectSpec:
    """Declarative contract for a FreeTalon tenant project."""

    project_id: str
    schedule_interval_s: float
    worker: Callable[[], RunOutcome]
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    declared_checks: Tuple[DeclaredCheck, ...] = ()
    allowed_source_kinds: Tuple[str, ...] = ("self-collected",)
    max_history: int = 50

    def __post_init__(self) -> None:
        if not self.project_id or not self.project_id.strip():
            raise ValueError("project_id must be non-empty")
        if self.schedule_interval_s <= 0:
            raise ValueError("schedule_interval_s must be > 0")
        if self.max_history < 1:
            raise ValueError("max_history must be >= 1")


def compute_payload_sha256(payload: Any) -> str:
    """Deterministic SHA-256 digest of any JSON-serializable or bytes/str payload."""
    if payload is None:
        raw = b"null"
    elif isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    return hashlib.sha256(raw).hexdigest()


class ProjectStateStore:
    """Atomic-JSON durable state store for tenant projects."""

    SCHEMA_VERSION = 1

    def __init__(self, state_path: Path | str) -> None:
        self.state_path = Path(state_path)

    def load_all(self) -> Dict[str, ProjectState]:
        if not self.state_path.exists():
            return {}
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        projects = raw.get("projects", {})
        return {pid: ProjectState.from_dict(pdata) for pid, pdata in projects.items()}

    def save_all(self, states: Dict[str, ProjectState]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": self.SCHEMA_VERSION,
            "projects": {pid: st.to_dict() for pid, st in sorted(states.items())},
        }
        encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.state_path.name}.",
            suffix=".tmp",
            dir=str(self.state_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


class ProjectRuntime:
    """Generic restart-surviving scheduler & supervisor for tenant projects."""

    def __init__(
        self,
        store: ProjectStateStore,
        specs: Optional[Iterable[ProjectSpec]] = None,
        run_id_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        self.store = store
        self._specs: Dict[str, ProjectSpec] = {}
        self._states: Dict[str, ProjectState] = self.store.load_all()
        self._run_id_factory = run_id_factory or (lambda: uuid.uuid4().hex[:12])
        if specs:
            for spec in specs:
                self.register(spec)

    def register(self, spec: ProjectSpec, initial_due_at: float = 0.0) -> None:
        """Register a tenant project contract, preserving any existing durable state."""
        self._specs[spec.project_id] = spec
        if spec.project_id not in self._states:
            self._states[spec.project_id] = ProjectState(
                project_id=spec.project_id,
                next_due_at=initial_due_at,
            )
            self.store.save_all(self._states)

    def get_state(self, project_id: str) -> ProjectState:
        return self._states[project_id]

    def list_project_ids(self) -> List[str]:
        return sorted(self._specs.keys())

    def recover_interrupted(self, now: float) -> List[RunRecord]:
        """Recover any projects left with an orphaned in_flight_run_id after a crash."""
        recovered: List[RunRecord] = []
        changed = False
        for pid, spec in sorted(self._specs.items()):
            state = self._states[pid]
            if state.in_flight_run_id is None:
                continue
            orphan_id = state.in_flight_run_id
            started_at = (
                state.in_flight_started_at
                if state.in_flight_started_at is not None
                else now
            )
            state.in_flight_run_id = None
            state.in_flight_started_at = None
            state.consecutive_failures += 1
            rec = RunRecord(
                run_id=orphan_id,
                project_id=pid,
                attempt=state.consecutive_failures,
                started_at=started_at,
                completed_at=now,
                status=RunStatus.RECOVERED_INTERRUPTED.value,
                error="Recovered orphaned in-flight run after process restart",
            )
            self._append_run(state, rec, spec.max_history)
            if state.consecutive_failures >= spec.retry_policy.max_attempts:
                self._emit_escalation(
                    state=state,
                    run_id=orphan_id,
                    now=now,
                    reason="CRASH_RECOVERY_RETRIES_EXHAUSTED",
                    detail=(
                        f"Project {pid} crashed mid-run ({orphan_id}) and reached "
                        f"max_attempts={spec.retry_policy.max_attempts}"
                    ),
                )
                state.next_due_at = now + spec.schedule_interval_s
            else:
                state.next_due_at = now + spec.retry_policy.compute_backoff_s(
                    state.consecutive_failures
                )
            recovered.append(rec)
            changed = True
        if changed:
            self.store.save_all(self._states)
        return recovered

    def tick(self, now: float) -> List[RunRecord]:
        """Recover orphans and execute all due tenant projects at timestamp `now`."""
        records: List[RunRecord] = []
        records.extend(self.recover_interrupted(now))
        for pid in sorted(self._specs.keys()):
            state = self._states[pid]
            if now >= state.next_due_at:
                records.append(self.run_project(pid, now=now))
        return records

    def run_project(self, project_id: str, now: float) -> RunRecord:
        """Execute a single tenant project run with durable in-flight checkpointing."""
        spec = self._specs[project_id]
        state = self._states[project_id]
        run_id = self._run_id_factory()
        attempt = state.consecutive_failures + 1

        # Checkpoint IN_FLIGHT before invoking worker so a crash is detectable on restart.
        state.in_flight_run_id = run_id
        state.in_flight_started_at = now
        state.total_runs += 1
        self.store.save_all(self._states)

        try:
            outcome = spec.worker()
        except Exception as exc:
            outcome = RunOutcome(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                retryable=True,
            )

        completed_at = now
        state.in_flight_run_id = None
        state.in_flight_started_at = None
        state.last_run_at = completed_at

        # Evaluate provenance policy + declared checks outside the worker.
        check_results: List[CheckResult] = []
        if outcome.ok:
            source_allowed = outcome.source_kind in spec.allowed_source_kinds
            check_results.append(
                CheckResult(
                    name="runtime_provenance_policy",
                    passed=source_allowed,
                    detail=(
                        f"source_kind={outcome.source_kind!r} permitted"
                        if source_allowed
                        else (
                            f"source_kind={outcome.source_kind!r} violates "
                            f"allowed_source_kinds={list(spec.allowed_source_kinds)!r} (no blending)"
                        )
                    ),
                    retryable=False,
                )
            )
            for check in spec.declared_checks:
                try:
                    res = check.evaluator(outcome)
                except Exception as exc:
                    res = CheckResult(
                        name=check.name,
                        passed=False,
                        detail=f"check raised {type(exc).__name__}: {exc}",
                        retryable=False,
                    )
                check_results.append(res)

        all_checks_passed = outcome.ok and all(c.passed for c in check_results)
        provenance = ProvenanceStamp(
            project_id=project_id,
            run_id=run_id,
            started_at=now,
            completed_at=completed_at,
            source_kind=outcome.source_kind,
            inputs_sha256=compute_payload_sha256(outcome.inputs_summary),
            output_sha256=compute_payload_sha256(outcome.payload),
            records_collected=outcome.records_collected,
            records_expected=outcome.records_expected,
            checks_passed=all_checks_passed,
            check_names=tuple(c.name for c in check_results),
        )

        serialized_checks = tuple(asdict(c) for c in check_results)

        if all_checks_passed:
            state.consecutive_failures = 0
            state.last_success_at = completed_at
            state.total_successes += 1
            state.next_due_at = completed_at + spec.schedule_interval_s
            record = RunRecord(
                run_id=run_id,
                project_id=project_id,
                attempt=attempt,
                started_at=now,
                completed_at=completed_at,
                status=RunStatus.COMPLETED.value,
                error=None,
                checks=serialized_checks,
                provenance=provenance,
            )
            self._append_run(state, record, spec.max_history)
            self.store.save_all(self._states)
            return record

        # Failure path: execution failure or declared-check failure.
        state.consecutive_failures += 1
        failed_checks = [c for c in check_results if not c.passed]
        if not outcome.ok:
            base_status = RunStatus.FAILED_EXECUTION
            retryable = outcome.retryable
            err_detail = outcome.error or "Worker returned ok=False"
            esc_reason = "EXECUTION_RETRIES_EXHAUSTED" if retryable else "NON_RETRYABLE_EXECUTION_ERROR"
        else:
            base_status = RunStatus.FAILED_CHECK
            retryable = all(c.retryable for c in failed_checks)
            err_detail = "; ".join(f"{c.name}: {c.detail}" for c in failed_checks)
            esc_reason = (
                "DECLARED_CHECK_RETRIES_EXHAUSTED"
                if retryable
                else "DECLARED_CHECK_POLICY_VIOLATION"
            )

        should_escalate = (not retryable) or (
            state.consecutive_failures >= spec.retry_policy.max_attempts
        )
        if should_escalate:
            self._emit_escalation(
                state=state,
                run_id=run_id,
                now=completed_at,
                reason=esc_reason,
                detail=err_detail,
            )
            state.next_due_at = completed_at + spec.schedule_interval_s
            final_status = RunStatus.ESCALATED.value
        else:
            delay = spec.retry_policy.compute_backoff_s(state.consecutive_failures)
            state.next_due_at = completed_at + delay
            final_status = base_status.value

        record = RunRecord(
            run_id=run_id,
            project_id=project_id,
            attempt=attempt,
            started_at=now,
            completed_at=completed_at,
            status=final_status,
            error=err_detail,
            checks=serialized_checks,
            provenance=provenance,
        )
        self._append_run(state, record, spec.max_history)
        self.store.save_all(self._states)
        return record

    def record_intervention(
        self,
        project_id: str,
        *,
        planned: bool,
        actor: str,
        summary: str,
        now: float,
    ) -> InterventionRecord:
        """Record an operator intervention for capability-metric tracking."""
        state = self._states[project_id]
        item = InterventionRecord(
            intervention_id=self._run_id_factory(),
            project_id=project_id,
            recorded_at=now,
            planned=planned,
            actor=actor,
            summary=summary,
        )
        state.interventions.append(item)
        self.store.save_all(self._states)
        return item

    def acknowledge_escalation(self, project_id: str, escalation_id: str) -> bool:
        """Mark an open escalation as acknowledged."""
        state = self._states[project_id]
        updated = False
        new_list: List[EscalationRecord] = []
        for esc in state.open_escalations:
            if esc.escalation_id == escalation_id and not esc.acknowledged:
                new_list.append(
                    EscalationRecord(
                        escalation_id=esc.escalation_id,
                        project_id=esc.project_id,
                        run_id=esc.run_id,
                        created_at=esc.created_at,
                        reason=esc.reason,
                        detail=esc.detail,
                        consecutive_failures=esc.consecutive_failures,
                        acknowledged=True,
                    )
                )
                updated = True
            else:
                new_list.append(esc)
        if updated:
            state.open_escalations = new_list
            self.store.save_all(self._states)
        return updated

    def summary(self) -> Dict[str, Any]:
        """Return a machine-readable status snapshot across all registered projects."""
        projects_out: Dict[str, Any] = {}
        for pid in sorted(self._specs.keys()):
            st = self._states[pid]
            unplanned = sum(1 for i in st.interventions if not i.planned)
            open_unack = sum(1 for e in st.open_escalations if not e.acknowledged)
            projects_out[pid] = {
                "next_due_at": st.next_due_at,
                "last_run_at": st.last_run_at,
                "last_success_at": st.last_success_at,
                "consecutive_failures": st.consecutive_failures,
                "in_flight_run_id": st.in_flight_run_id,
                "total_runs": st.total_runs,
                "total_successes": st.total_successes,
                "total_escalations": st.total_escalations,
                "open_unacknowledged_escalations": open_unack,
                "unplanned_interventions": unplanned,
                "last_status": st.recent_runs[-1].status if st.recent_runs else None,
            }
        return {"projects": projects_out}

    @staticmethod
    def _append_run(state: ProjectState, record: RunRecord, max_history: int) -> None:
        state.recent_runs.append(record)
        if len(state.recent_runs) > max_history:
            state.recent_runs = state.recent_runs[-max_history:]

    def _emit_escalation(
        self,
        *,
        state: ProjectState,
        run_id: str,
        now: float,
        reason: str,
        detail: str,
    ) -> EscalationRecord:
        esc = EscalationRecord(
            escalation_id=self._run_id_factory(),
            project_id=state.project_id,
            run_id=run_id,
            created_at=now,
            reason=reason,
            detail=detail,
            consecutive_failures=state.consecutive_failures,
        )
        state.total_escalations += 1
        state.open_escalations.append(esc)
        return esc


def _completeness_check(min_ratio: float = 0.95) -> DeclaredCheck:
    def _eval(outcome: RunOutcome) -> CheckResult:
        if outcome.records_expected <= 0:
            return CheckResult(
                name="completeness",
                passed=True,
                detail="no expected denominator",
                retryable=True,
            )
        ratio = outcome.records_collected / outcome.records_expected
        return CheckResult(
            name="completeness",
            passed=ratio >= min_ratio,
            detail=f"collected {outcome.records_collected}/{outcome.records_expected} ({ratio:.2%})",
            retryable=True,
            metrics={"ratio": round(ratio, 4)},
        )

    return DeclaredCheck(name="completeness", evaluator=_eval)


def build_demo_runtime(state_path: Path | str) -> Tuple[ProjectRuntime, List[RunOutcome]]:
    """Build a self-contained demo runtime exercising retry, provenance, and recovery."""
    scripted: List[RunOutcome] = [
        RunOutcome(ok=False, error="TimeoutError: upstream feed timed out", retryable=True),
        RunOutcome(
            ok=True,
            source_kind="self-collected",
            records_collected=24,
            records_expected=24,
            payload={"batch": 1, "rows": 24},
            inputs_summary={"cadence": "daily", "expected": 24},
        ),
        RunOutcome(
            ok=True,
            source_kind="blended-fallback",
            records_collected=24,
            records_expected=24,
            payload={"batch": 2, "rows": 24},
            inputs_summary={"cadence": "daily", "expected": 24},
        ),
    ]
    idx = {"i": 0}

    def _worker() -> RunOutcome:
        i = idx["i"]
        idx["i"] = min(i + 1, len(scripted) - 1)
        return scripted[i]

    spec = ProjectSpec(
        project_id="collector-demo",
        schedule_interval_s=3600.0,
        worker=_worker,
        retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=60.0),
        declared_checks=(_completeness_check(0.95),),
        allowed_source_kinds=("self-collected",),
    )
    rt = ProjectRuntime(store=ProjectStateStore(state_path), specs=[spec])
    return rt, scripted


def run_demo() -> Dict[str, Any]:
    """Run an ephemeral end-to-end demonstration of the project runtime."""
    with tempfile.TemporaryDirectory(prefix="ft_runtime_demo_") as tmp:
        state_path = Path(tmp) / "runtime_state.json"
        rt, _ = build_demo_runtime(state_path)
        t0 = 1_700_000_000.0
        r1 = rt.tick(now=t0)
        r2 = rt.tick(now=t0 + 60.0)
        r3 = rt.tick(now=t0 + 60.0 + 3600.0)
        return {
            "runs": [r.to_dict() for r in (r1 + r2 + r3)],
            "summary": rt.summary(),
        }
