"""Operational watchers & train-log guards for FreeTalon fleet machinery.

Pure Python standard library (zero third-party dependencies). Implements three
reusable operational-hygiene primitives tracked in ``BOARD.md`` §6 INTAKE:

1. **Dashboard push repeated-failure alarm** (2026-12-21 residual):
   Tracks consecutive non-2xx or transport-errored push attempts in an atomic
   JSON state file, raises a keeper-visible alarm once
   ``consecutive_failures >= threshold`` (preserving the HTTP status and
   truncated response body that hid the Dec 14–21 400-rejection stall), and
   clears the active alarm automatically on the next 2xx push while retaining
   last-incident history.

2. **Cron-freshness sweep** (2026-12-30 Findings 4E/4F):
   Verifies that named periodic jobs (``dashboard_intent_poller``,
   ``price_pull``, ``seeker88-status``, ``dashboard_push``, etc.) actually
   advanced their heartbeat/state file within their declared cadence window.
   Supports file mtime, a named JSON timestamp field (epoch float or ISO-8601),
   or the last non-empty JSONL record timestamp. Classifies each target as
   ``FRESH``, ``STALE``, ``MISSING``, or ``INVALID`` and emits deterministic
   JSON / Markdown reports.

3. **Suite-gate timestamped-log resolver** (2027-01-01 Defect 2):
   Prevents train/resume drivers from handing an empty redirected stdout file
   to ``merge-finisher.sh`` (code 7 ``GATE_EVIDENCE`` abort despite a passing
   gate). Resolves the newest non-empty ``suite-gate-<sha>-<ts>.log`` matching
   the exact target commit SHA prefix, validates minimum size and optional
   evidence markers, and raises ``GateLogResolutionError`` on empty, missing,
   or wrong-SHA files.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Sequence


# ---------------------------------------------------------------------------
# Shared atomic JSON persistence helpers
# ---------------------------------------------------------------------------

def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write *payload* as UTF-8 JSON via temp-file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_timestamp_value(value: Any) -> float | None:
    """Parse an epoch int/float or ISO-8601 string into UTC epoch seconds."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if fval != fval or fval in (float("inf"), float("-inf")) or fval < 0:
            return None
        return fval
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # Numeric string?
        try:
            fval = float(text)
            if fval == fval and fval not in (float("inf"), float("-inf")) and fval >= 0:
                return fval
        except ValueError:
            pass
        # ISO-8601 string (handle trailing Z)
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _truncate_snippet(text: str | None, max_chars: int = 300) -> str:
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)] + "..."


# ---------------------------------------------------------------------------
# 1. Dashboard push repeated-failure alarm (BOARD §6 INTAKE 2026-12-21)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PushOutcome:
    """Single observed push attempt."""

    ok: bool
    timestamp_s: float
    http_status: int | None = None
    error: str = ""
    response_body: str = ""


@dataclass(frozen=True)
class PushAlarmState:
    """Persistent state & evaluated alarm verdict for a push stream."""

    stream_name: str
    threshold: int
    consecutive_failures: int
    alarm_active: bool
    first_failure_at_s: float | None = None
    last_failure_at_s: float | None = None
    last_success_at_s: float | None = None
    last_http_status: int | None = None
    last_error: str = ""
    last_response_snippet: str = ""
    total_successes: int = 0
    total_failures: int = 0
    alarms_triggered: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PushAlarmState":
        return cls(
            stream_name=str(data.get("stream_name", "dashboard_push")),
            threshold=max(1, int(data.get("threshold", 3))),
            consecutive_failures=max(0, int(data.get("consecutive_failures", 0))),
            alarm_active=bool(data.get("alarm_active", False)),
            first_failure_at_s=_parse_timestamp_value(data.get("first_failure_at_s")),
            last_failure_at_s=_parse_timestamp_value(data.get("last_failure_at_s")),
            last_success_at_s=_parse_timestamp_value(data.get("last_success_at_s")),
            last_http_status=(
                int(data["last_http_status"])
                if data.get("last_http_status") is not None
                else None
            ),
            last_error=str(data.get("last_error", "")),
            last_response_snippet=str(data.get("last_response_snippet", "")),
            total_successes=max(0, int(data.get("total_successes", 0))),
            total_failures=max(0, int(data.get("total_failures", 0))),
            alarms_triggered=max(0, int(data.get("alarms_triggered", 0))),
        )

    def format_alert(self) -> str:
        if not self.alarm_active:
            return (
                f"[OK] {self.stream_name}: consecutive_failures="
                f"{self.consecutive_failures}/{self.threshold}"
            )
        detail_parts = []
        if self.last_http_status is not None:
            detail_parts.append(f"HTTP {self.last_http_status}")
        if self.last_error:
            detail_parts.append(self.last_error)
        if self.last_response_snippet:
            detail_parts.append(f"body={self.last_response_snippet!r}")
        detail = "; ".join(detail_parts) if detail_parts else "unknown failure"
        return (
            f"[ALARM] {self.stream_name}: {self.consecutive_failures} consecutive "
            f"push failures (threshold={self.threshold}) — {detail}"
        )


def evaluate_push_alarm(
    prior: PushAlarmState | None,
    outcome: PushOutcome,
    *,
    stream_name: str = "dashboard_push",
    threshold: int = 3,
    max_body_chars: int = 300,
) -> PushAlarmState:
    """Pure state transition for a single push attempt."""
    if threshold < 1:
        raise ValueError("threshold must be >= 1")
    base = prior or PushAlarmState(
        stream_name=stream_name,
        threshold=threshold,
        consecutive_failures=0,
        alarm_active=False,
    )
    if outcome.ok:
        return PushAlarmState(
            stream_name=base.stream_name,
            threshold=threshold,
            consecutive_failures=0,
            alarm_active=False,
            first_failure_at_s=None,
            last_failure_at_s=base.last_failure_at_s,
            last_success_at_s=outcome.timestamp_s,
            last_http_status=outcome.http_status,
            last_error="",
            last_response_snippet="",
            total_successes=base.total_successes + 1,
            total_failures=base.total_failures,
            alarms_triggered=base.alarms_triggered,
        )

    new_streak = base.consecutive_failures + 1
    now_active = new_streak >= threshold
    triggered = base.alarms_triggered + (1 if (now_active and not base.alarm_active) else 0)
    first_fail = (
        base.first_failure_at_s
        if base.first_failure_at_s is not None
        else outcome.timestamp_s
    )
    return PushAlarmState(
        stream_name=base.stream_name,
        threshold=threshold,
        consecutive_failures=new_streak,
        alarm_active=now_active,
        first_failure_at_s=first_fail,
        last_failure_at_s=outcome.timestamp_s,
        last_success_at_s=base.last_success_at_s,
        last_http_status=outcome.http_status,
        last_error=_truncate_snippet(outcome.error, max_chars=max_body_chars),
        last_response_snippet=_truncate_snippet(
            outcome.response_body, max_chars=max_body_chars
        ),
        total_successes=base.total_successes,
        total_failures=base.total_failures + 1,
        alarms_triggered=triggered,
    )


class PushAlarmTracker:
    """File-backed tracker for repeated push-failure alarms."""

    def __init__(
        self,
        state_path: str | Path,
        *,
        stream_name: str = "dashboard_push",
        threshold: int = 3,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if threshold < 1:
            raise ValueError("threshold must be >= 1")
        self.state_path = Path(state_path)
        self.stream_name = stream_name
        self.threshold = threshold
        self._clock = clock

    def load(self) -> PushAlarmState:
        if not self.state_path.exists():
            return PushAlarmState(
                stream_name=self.stream_name,
                threshold=self.threshold,
                consecutive_failures=0,
                alarm_active=False,
            )
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"Invalid push alarm state JSON in {self.state_path}")
        return PushAlarmState.from_dict(raw)

    def record(
        self,
        *,
        ok: bool,
        http_status: int | None = None,
        error: str = "",
        response_body: str = "",
        timestamp_s: float | None = None,
    ) -> PushAlarmState:
        prior = self.load()
        ts = self._clock() if timestamp_s is None else float(timestamp_s)
        nxt = evaluate_push_alarm(
            prior,
            PushOutcome(
                ok=ok,
                timestamp_s=ts,
                http_status=http_status,
                error=error,
                response_body=response_body,
            ),
            stream_name=self.stream_name,
            threshold=self.threshold,
        )
        _atomic_write_json(self.state_path, nxt.to_dict())
        return nxt


# ---------------------------------------------------------------------------
# 2. Cron-freshness sweep (BOARD §6 INTAKE 2026-12-30 Findings 4E/4F)
# ---------------------------------------------------------------------------

VALID_FRESHNESS_MODES = frozenset({"mtime", "json_field", "jsonl_last_field"})


@dataclass(frozen=True)
class CronWatchSpec:
    """Declarative freshness specification for one periodic job."""

    name: str
    path: str
    max_age_s: float
    mode: str = "mtime"
    timestamp_field: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("CronWatchSpec.name must be non-empty")
        if self.max_age_s <= 0:
            raise ValueError("CronWatchSpec.max_age_s must be > 0")
        if self.mode not in VALID_FRESHNESS_MODES:
            raise ValueError(
                f"CronWatchSpec.mode must be one of {sorted(VALID_FRESHNESS_MODES)}, "
                f"got {self.mode!r}"
            )
        if self.mode in ("json_field", "jsonl_last_field") and not self.timestamp_field:
            raise ValueError(
                f"CronWatchSpec.timestamp_field is required when mode={self.mode!r}"
            )


@dataclass(frozen=True)
class CronFreshnessResult:
    """Freshness verdict for a single cron target."""

    name: str
    path: str
    status: str  # FRESH | STALE | MISSING | INVALID
    max_age_s: float
    observed_ts_s: float | None = None
    age_s: float | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CronSweepReport:
    """Aggregate report across all watched cron targets."""

    checked_at_s: float
    overall_ok: bool
    fresh_count: int
    stale_count: int
    missing_count: int
    invalid_count: int
    results: tuple[CronFreshnessResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at_s": self.checked_at_s,
            "overall_ok": self.overall_ok,
            "fresh_count": self.fresh_count,
            "stale_count": self.stale_count,
            "missing_count": self.missing_count,
            "invalid_count": self.invalid_count,
            "results": [r.to_dict() for r in self.results],
        }

    def to_markdown(self) -> str:
        verdict = "ALL FRESH" if self.overall_ok else "STALE / ATTENTION REQUIRED"
        lines = [
            f"## Cron Freshness Sweep — {verdict}",
            "",
            f"- Fresh: {self.fresh_count} | Stale: {self.stale_count} | "
            f"Missing: {self.missing_count} | Invalid: {self.invalid_count}",
            "",
            "| Job | Status | Age (s) | Max Age (s) | Detail |",
            "|---|---|---:|---:|---|",
        ]
        for r in self.results:
            age_str = f"{r.age_s:.1f}" if r.age_s is not None else "-"
            lines.append(
                f"| {r.name} | {r.status} | {age_str} | {r.max_age_s:.1f} | "
                f"{r.detail or '-'} |"
            )
        return "\n".join(lines) + "\n"


def _extract_dotted_field(mapping: Mapping[str, Any], dotted_key: str) -> Any:
    cur: Any = mapping
    for part in dotted_key.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


def check_cron_freshness(
    spec: CronWatchSpec,
    *,
    now_s: float | None = None,
) -> CronFreshnessResult:
    """Evaluate a single ``CronWatchSpec`` against *now_s*."""
    now = time.time() if now_s is None else float(now_s)
    target = Path(spec.path)
    if not target.exists():
        return CronFreshnessResult(
            name=spec.name,
            path=spec.path,
            status="MISSING",
            max_age_s=spec.max_age_s,
            detail="state/heartbeat file does not exist",
        )

    observed_ts: float | None = None
    try:
        if spec.mode == "mtime":
            observed_ts = target.stat().st_mtime
        elif spec.mode == "json_field":
            data = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(data, Mapping):
                return CronFreshnessResult(
                    name=spec.name,
                    path=spec.path,
                    status="INVALID",
                    max_age_s=spec.max_age_s,
                    detail="JSON root is not an object",
                )
            raw_val = _extract_dotted_field(data, spec.timestamp_field)
            observed_ts = _parse_timestamp_value(raw_val)
            if observed_ts is None:
                return CronFreshnessResult(
                    name=spec.name,
                    path=spec.path,
                    status="INVALID",
                    max_age_s=spec.max_age_s,
                    detail=f"missing or unparseable field {spec.timestamp_field!r}",
                )
        elif spec.mode == "jsonl_last_field":
            last_line = ""
            for line in target.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped:
                    last_line = stripped
            if not last_line:
                return CronFreshnessResult(
                    name=spec.name,
                    path=spec.path,
                    status="INVALID",
                    max_age_s=spec.max_age_s,
                    detail="JSONL file is empty",
                )
            data = json.loads(last_line)
            if not isinstance(data, Mapping):
                return CronFreshnessResult(
                    name=spec.name,
                    path=spec.path,
                    status="INVALID",
                    max_age_s=spec.max_age_s,
                    detail="last JSONL line is not an object",
                )
            raw_val = _extract_dotted_field(data, spec.timestamp_field)
            observed_ts = _parse_timestamp_value(raw_val)
            if observed_ts is None:
                return CronFreshnessResult(
                    name=spec.name,
                    path=spec.path,
                    status="INVALID",
                    max_age_s=spec.max_age_s,
                    detail=f"missing or unparseable JSONL field {spec.timestamp_field!r}",
                )
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return CronFreshnessResult(
            name=spec.name,
            path=spec.path,
            status="INVALID",
            max_age_s=spec.max_age_s,
            detail=f"read/parse error: {exc}",
        )

    assert observed_ts is not None
    age_s = max(0.0, now - observed_ts)
    if age_s <= spec.max_age_s:
        return CronFreshnessResult(
            name=spec.name,
            path=spec.path,
            status="FRESH",
            max_age_s=spec.max_age_s,
            observed_ts_s=observed_ts,
            age_s=age_s,
            detail="within cadence window",
        )
    return CronFreshnessResult(
        name=spec.name,
        path=spec.path,
        status="STALE",
        max_age_s=spec.max_age_s,
        observed_ts_s=observed_ts,
        age_s=age_s,
        detail=f"exceeded cadence window by {age_s - spec.max_age_s:.1f}s",
    )


def run_cron_freshness_sweep(
    specs: Iterable[CronWatchSpec],
    *,
    now_s: float | None = None,
) -> CronSweepReport:
    """Evaluate all *specs* and return an aggregate ``CronSweepReport``."""
    now = time.time() if now_s is None else float(now_s)
    results = tuple(check_cron_freshness(s, now_s=now) for s in specs)
    fresh = sum(1 for r in results if r.status == "FRESH")
    stale = sum(1 for r in results if r.status == "STALE")
    missing = sum(1 for r in results if r.status == "MISSING")
    invalid = sum(1 for r in results if r.status == "INVALID")
    return CronSweepReport(
        checked_at_s=now,
        overall_ok=(stale == 0 and missing == 0 and invalid == 0),
        fresh_count=fresh,
        stale_count=stale,
        missing_count=missing,
        invalid_count=invalid,
        results=results,
    )


# ---------------------------------------------------------------------------
# 3. Suite-gate timestamped-log resolver (BOARD §6 INTAKE 2027-01-01 Defect 2)
# ---------------------------------------------------------------------------

_SUITE_GATE_LOG_RE = re.compile(
    r"^suite-gate-(?P<sha>[0-9a-fA-F]{7,40})-(?P<ts>\d{8,14})\.log$"
)


class GateLogResolutionError(RuntimeError):
    """Raised when no valid, non-empty suite-gate log matches the target SHA."""


@dataclass(frozen=True)
class ResolvedGateLog:
    """Validated timestamped suite-gate log ready for merge-finisher."""

    path: Path
    matched_sha: str
    timestamp_token: str
    size_bytes: int
    matched_markers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "matched_sha": self.matched_sha,
            "timestamp_token": self.timestamp_token,
            "size_bytes": self.size_bytes,
            "matched_markers": list(self.matched_markers),
        }


def resolve_suite_gate_log(
    logs_dir: str | Path,
    target_sha: str,
    *,
    min_bytes: int = 32,
    required_markers: Sequence[str] = (),
) -> ResolvedGateLog:
    """Locate the newest non-empty ``suite-gate-<sha>-<ts>.log`` for *target_sha*.

    Matches when either ``filename_sha`` is a prefix of ``target_sha`` or
    ``target_sha`` is a prefix of ``filename_sha`` (minimum 7 hex characters).
    Rejects empty/redirected-stdout files (< *min_bytes*) and files lacking any
    entry in *required_markers*.
    """
    clean_sha = target_sha.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", clean_sha):
        raise GateLogResolutionError(
            f"GATE_LOG_INVALID_SHA: target_sha must be 7-40 hex chars, got {target_sha!r}"
        )

    root = Path(logs_dir)
    if not root.is_dir():
        raise GateLogResolutionError(
            f"GATE_LOG_DIR_MISSING: logs directory does not exist: {root}"
        )

    candidates: list[tuple[str, float, Path, str, int]] = []
    skipped_empty: list[str] = []

    for entry in root.iterdir():
        if not entry.is_file():
            continue
        m = _SUITE_GATE_LOG_RE.match(entry.name)
        if not m:
            continue
        file_sha = m.group("sha").lower()
        if not (clean_sha.startswith(file_sha) or file_sha.startswith(clean_sha)):
            continue
        st = entry.stat()
        if st.st_size < min_bytes:
            skipped_empty.append(f"{entry.name} ({st.st_size} B)")
            continue
        candidates.append((m.group("ts"), st.st_mtime, entry, file_sha, st.st_size))

    if not candidates:
        extra = (
            f"; skipped undersized/empty matches: {', '.join(skipped_empty)}"
            if skipped_empty
            else ""
        )
        raise GateLogResolutionError(
            f"GATE_LOG_NOT_FOUND: no valid suite-gate log >= {min_bytes} B for "
            f"SHA {clean_sha} in {root}{extra}"
        )

    # Sort newest timestamp token first, breaking ties by mtime then filename
    candidates.sort(key=lambda item: (item[0], item[1], item[2].name), reverse=True)

    missing_marker_notes: list[str] = []
    for ts_token, _mtime, path, file_sha, size_bytes in candidates:
        if not required_markers:
            return ResolvedGateLog(
                path=path,
                matched_sha=file_sha,
                timestamp_token=ts_token,
                size_bytes=size_bytes,
                matched_markers=(),
            )
        body = path.read_text(encoding="utf-8", errors="replace")
        found = tuple(marker for marker in required_markers if marker in body)
        if len(found) == len(required_markers):
            return ResolvedGateLog(
                path=path,
                matched_sha=file_sha,
                timestamp_token=ts_token,
                size_bytes=size_bytes,
                matched_markers=found,
            )
        missing = [marker for marker in required_markers if marker not in body]
        missing_marker_notes.append(f"{path.name} missing {missing}")

    raise GateLogResolutionError(
        f"GATE_LOG_EVIDENCE_INCOMPLETE: candidate logs for {clean_sha} lacked "
        f"required markers ({'; '.join(missing_marker_notes)})"
    )


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.recovery.ops_watch",
        description="FreeTalon operational watchers & suite-gate log resolver.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_push = sub.add_parser("push-alarm", help="Record a push outcome & check alarm.")
    p_push.add_argument("--state-file", required=True)
    p_push.add_argument("--stream", default="dashboard_push")
    p_push.add_argument("--threshold", type=int, default=3)
    p_push.add_argument("--ok", action="store_true")
    p_push.add_argument("--http-status", type=int, default=None)
    p_push.add_argument("--error", default="")
    p_push.add_argument("--response-body", default="")
    p_push.add_argument("--json", action="store_true", dest="as_json")

    p_cron = sub.add_parser("cron-sweep", help="Run a cron-freshness sweep from JSON config.")
    p_cron.add_argument("--config", required=True, help="JSON list of CronWatchSpec dicts")
    p_cron.add_argument("--json", action="store_true", dest="as_json")

    p_gate = sub.add_parser("resolve-gate-log", help="Resolve newest suite-gate log by SHA.")
    p_gate.add_argument("--logs-dir", required=True)
    p_gate.add_argument("--sha", required=True)
    p_gate.add_argument("--min-bytes", type=int, default=32)
    p_gate.add_argument("--require-marker", action="append", default=[])
    p_gate.add_argument("--json", action="store_true", dest="as_json")

    p_demo = sub.add_parser("demo", help="Run a self-contained hermetic demonstration.")
    p_demo.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "push-alarm":
        tracker = PushAlarmTracker(
            args.state_file,
            stream_name=args.stream,
            threshold=args.threshold,
        )
        state = tracker.record(
            ok=bool(args.ok),
            http_status=args.http_status,
            error=args.error,
            response_body=args.response_body,
        )
        if args.as_json:
            print(json.dumps(state.to_dict(), indent=2, sort_keys=True))
        else:
            print(state.format_alert())
        return 1 if state.alarm_active else 0

    if args.command == "cron-sweep":
        raw = json.loads(Path(args.config).read_text(encoding="utf-8"))
        specs = [CronWatchSpec(**item) for item in raw]
        report = run_cron_freshness_sweep(specs)
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        else:
            print(report.to_markdown(), end="")
        return 0 if report.overall_ok else 1

    if args.command == "resolve-gate-log":
        try:
            resolved = resolve_suite_gate_log(
                args.logs_dir,
                args.sha,
                min_bytes=args.min_bytes,
                required_markers=args.require_marker,
            )
        except GateLogResolutionError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(resolved.to_dict(), indent=2, sort_keys=True))
        else:
            print(str(resolved.path))
        return 0

    if args.command == "demo":
        with tempfile.TemporaryDirectory(prefix="freetalon-ops-watch-demo-") as tmp:
            root = Path(tmp)
            tracker = PushAlarmTracker(root / "push_alarm.json", threshold=2)
            tracker.record(ok=False, http_status=400, response_body="value exceeds 300 chars")
            alarmed = tracker.record(ok=False, http_status=400, response_body="value exceeds 300 chars")
            cleared = tracker.record(ok=True, http_status=200)

            hb = root / "poller_heartbeat.json"
            hb.write_text(json.dumps({"last_poll_utc": "2027-01-01T16:00:00Z"}), encoding="utf-8")
            sweep = run_cron_freshness_sweep(
                [
                    CronWatchSpec(
                        name="dashboard_intent_poller",
                        path=str(hb),
                        max_age_s=180.0,
                        mode="json_field",
                        timestamp_field="last_poll_utc",
                    )
                ],
                now_s=datetime(2027, 1, 1, 16, 1, 0, tzinfo=timezone.utc).timestamp(),
            )

            logs = root / "logs"
            logs.mkdir()
            (logs / "suite-gate-90cc349-20270101061557.log").write_text(
                "PASS ran=4561/4561 reconciled=True exit=0\n", encoding="utf-8"
            )
            gate = resolve_suite_gate_log(
                logs, "90cc34959db5", required_markers=("PASS", "reconciled=True")
            )
            summary = {
                "alarmed": alarmed.to_dict(),
                "cleared": cleared.to_dict(),
                "cron_sweep": sweep.to_dict(),
                "resolved_gate_log": gate.to_dict(),
            }
            if args.as_json:
                print(json.dumps(summary, indent=2, sort_keys=True))
            else:
                print(alarmed.format_alert())
                print(cleared.format_alert())
                print(sweep.to_markdown(), end="")
                print(f"Resolved gate log: {gate.path.name} ({gate.size_bytes} B)")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
