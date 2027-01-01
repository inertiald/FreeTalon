"""Adaptive thermal envelope (duty-cycle & prefill chunking) for CPU inference.

Grounded in ``BOARD.md`` §6 INTAKE (2026-12-27, CPU-serving measurement):
- ``77fa`` (i7-1165G7, GPU-less user class) breached 90 °C in 11–17 s under
  every config and never finished warmup — thermally incapable as-is.
- ``8abf`` / ``9e06`` breached 90 °C in ~30 s under sustained unchunked prefill.
- 2027-01-01 sweep corollary: sensor / ``nvidia-smi`` failure strings must be
  treated as unknown temperature with bounded waits, never coerced to a number.

Pure Python stdlib (zero third-party dependencies).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Sequence

_NUMERIC_TEMP_RE = re.compile(
    r"^\s*(?P<val>[+-]?\d+(?:\.\d+)?)\s*(?:°?\s*[Cc])?\s*$"
)

ACTION_PROCEED = "PROCEED"
ACTION_THROTTLE_CHUNK = "THROTTLE_CHUNK"
ACTION_COOLDOWN = "COOLDOWN"
ACTION_ABORT_INCAPABLE = "ABORT_INCAPABLE"
ACTION_ABORT_SENSOR_BLIND = "ABORT_SENSOR_BLIND"


def parse_temp_reading(raw: object) -> float | None:
    """Parse a temperature reading in °C (or Linux hwmon millidegrees).

    Returns ``None`` on error strings (e.g. NVML driver/library mismatch),
    ``N/A``, ``NaN``, ``inf``, booleans, or implausible values (< -40 °C or
    > 150 °C after millidegree conversion). Never coerces failure text to 0.
    """
    if raw is None or isinstance(raw, bool):
        return None
    val: float
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        match = _NUMERIC_TEMP_RE.match(raw)
        if not match:
            return None
        try:
            val = float(match.group("val"))
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(val):
        return None
    # Linux /sys/class/hwmon/.../temp*_input reports millidegrees Celsius.
    if 200.0 < val <= 200_000.0:
        val = val / 1000.0
    if val < -40.0 or val > 150.0:
        return None
    return val


@dataclass(frozen=True)
class CpuThermalProfile:
    """Declarative thermal envelope bounds for one CPU-serving node."""

    node_id: str
    max_temp_c: float = 85.0
    hard_ceiling_c: float = 90.0
    resume_temp_c: float = 75.0
    prefill_chunk_tokens: int = 256
    min_chunk_tokens: int = 64
    cool_pause_s: float = 2.0
    max_cooldown_s: float = 60.0
    max_breaches_before_incapable: int = 3
    max_unknown_reads: int = 3

    def __post_init__(self) -> None:
        if not self.node_id or not self.node_id.strip():
            raise ValueError("node_id must be non-empty")
        if not (0.0 < self.resume_temp_c < self.max_temp_c < self.hard_ceiling_c <= 110.0):
            raise ValueError(
                "require 0 < resume_temp_c < max_temp_c < hard_ceiling_c <= 110"
            )
        if self.min_chunk_tokens < 1 or self.prefill_chunk_tokens < self.min_chunk_tokens:
            raise ValueError("require 1 <= min_chunk_tokens <= prefill_chunk_tokens")
        if self.cool_pause_s < 0.0 or self.max_cooldown_s < 0.0:
            raise ValueError("cool_pause_s and max_cooldown_s must be >= 0")
        if self.max_breaches_before_incapable < 1:
            raise ValueError("max_breaches_before_incapable must be >= 1")
        if self.max_unknown_reads < 1:
            raise ValueError("max_unknown_reads must be >= 1")


@dataclass(frozen=True)
class ChunkDecision:
    """Single-step thermal envelope decision before a prefill chunk."""

    action: str
    recommended_chunk_tokens: int
    pause_s: float
    temp_c: float | None
    breach_count: int
    consecutive_unknown: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PrefillRunSummary:
    """Structured outcome of a thermally governed chunked prefill run."""

    node_id: str
    completed: bool
    tokens_processed: int
    total_tokens: int
    chunks_run: int
    cooldown_pauses: int
    total_cooldown_s: float
    peak_temp_c: float | None
    breach_count: int
    node_incapable: bool
    aborted_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        status = "COMPLETED" if self.completed else f"ABORTED ({self.aborted_reason})"
        peak = f"{self.peak_temp_c:.1f} °C" if self.peak_temp_c is not None else "unknown"
        return "\n".join(
            [
                f"### CPU Thermal Envelope — `{self.node_id}`",
                f"- **Status:** {status}",
                f"- **Tokens:** {self.tokens_processed}/{self.total_tokens} ({self.chunks_run} chunks)",
                f"- **Cooldown:** {self.cooldown_pauses} pauses ({self.total_cooldown_s:.2f}s total)",
                f"- **Peak temp:** {peak} (hard breaches: {self.breach_count}, incapable: {self.node_incapable})",
            ]
        )


class CpuThermalEnvelope:
    """Stateful duty-cycle + adaptive prefill-chunking thermal controller."""

    def __init__(self, profile: CpuThermalProfile) -> None:
        self.profile = profile
        self.current_chunk_tokens = profile.prefill_chunk_tokens
        self.breach_count = 0
        self.consecutive_unknown = 0
        self.cooling = False
        self.incapable = False
        self.peak_temp_c: float | None = None

    def _shrink_chunk(self) -> int:
        halved = self.current_chunk_tokens // 2
        self.current_chunk_tokens = max(self.profile.min_chunk_tokens, halved)
        return self.current_chunk_tokens

    def _grow_chunk(self) -> int:
        grown = self.current_chunk_tokens + self.profile.min_chunk_tokens
        self.current_chunk_tokens = min(self.profile.prefill_chunk_tokens, grown)
        return self.current_chunk_tokens

    def evaluate(self, raw_temp: object) -> ChunkDecision:
        """Evaluate one sensor sample and return the next chunking/duty decision."""
        if self.incapable:
            return ChunkDecision(
                action=ACTION_ABORT_INCAPABLE,
                recommended_chunk_tokens=0,
                pause_s=0.0,
                temp_c=parse_temp_reading(raw_temp),
                breach_count=self.breach_count,
                consecutive_unknown=self.consecutive_unknown,
                reason=f"node {self.profile.node_id} already marked thermally incapable",
            )

        temp_c = parse_temp_reading(raw_temp)
        if temp_c is None:
            self.consecutive_unknown += 1
            if self.consecutive_unknown >= self.profile.max_unknown_reads:
                return ChunkDecision(
                    action=ACTION_ABORT_SENSOR_BLIND,
                    recommended_chunk_tokens=0,
                    pause_s=0.0,
                    temp_c=None,
                    breach_count=self.breach_count,
                    consecutive_unknown=self.consecutive_unknown,
                    reason=(
                        f"sensor blind after {self.consecutive_unknown} consecutive "
                        f"unparseable/missing temperature reads"
                    ),
                )
            return ChunkDecision(
                action=ACTION_COOLDOWN,
                recommended_chunk_tokens=self.current_chunk_tokens,
                pause_s=self.profile.cool_pause_s,
                temp_c=None,
                breach_count=self.breach_count,
                consecutive_unknown=self.consecutive_unknown,
                reason="unknown temperature reading; bounded cooldown wait",
            )

        self.consecutive_unknown = 0
        if self.peak_temp_c is None or temp_c > self.peak_temp_c:
            self.peak_temp_c = temp_c

        if temp_c >= self.profile.hard_ceiling_c:
            self.breach_count += 1
            self.cooling = True
            self._shrink_chunk()
            if self.breach_count >= self.profile.max_breaches_before_incapable:
                self.incapable = True
                return ChunkDecision(
                    action=ACTION_ABORT_INCAPABLE,
                    recommended_chunk_tokens=0,
                    pause_s=0.0,
                    temp_c=temp_c,
                    breach_count=self.breach_count,
                    consecutive_unknown=0,
                    reason=(
                        f"node {self.profile.node_id} breached hard ceiling "
                        f"{self.profile.hard_ceiling_c:.1f} °C {self.breach_count} times "
                        f"(last {temp_c:.1f} °C); classified thermally incapable"
                    ),
                )
            return ChunkDecision(
                action=ACTION_COOLDOWN,
                recommended_chunk_tokens=self.current_chunk_tokens,
                pause_s=self.profile.cool_pause_s * 2.0,
                temp_c=temp_c,
                breach_count=self.breach_count,
                consecutive_unknown=0,
                reason=(
                    f"hard ceiling breach ({temp_c:.1f} °C >= "
                    f"{self.profile.hard_ceiling_c:.1f} °C); cooling and halving chunk"
                ),
            )

        if temp_c >= self.profile.max_temp_c:
            self.cooling = True
            self._shrink_chunk()
            return ChunkDecision(
                action=ACTION_THROTTLE_CHUNK,
                recommended_chunk_tokens=self.current_chunk_tokens,
                pause_s=self.profile.cool_pause_s,
                temp_c=temp_c,
                breach_count=self.breach_count,
                consecutive_unknown=0,
                reason=(
                    f"temp {temp_c:.1f} °C >= throttle {self.profile.max_temp_c:.1f} °C; "
                    f"duty-cycle pause + chunk={self.current_chunk_tokens}"
                ),
            )

        if self.cooling:
            if temp_c <= self.profile.resume_temp_c:
                self.cooling = False
                self._grow_chunk()
                return ChunkDecision(
                    action=ACTION_PROCEED,
                    recommended_chunk_tokens=self.current_chunk_tokens,
                    pause_s=0.0,
                    temp_c=temp_c,
                    breach_count=self.breach_count,
                    consecutive_unknown=0,
                    reason=(
                        f"cooled to {temp_c:.1f} °C <= resume "
                        f"{self.profile.resume_temp_c:.1f} °C; resuming"
                    ),
                )
            return ChunkDecision(
                action=ACTION_COOLDOWN,
                recommended_chunk_tokens=self.current_chunk_tokens,
                pause_s=self.profile.cool_pause_s,
                temp_c=temp_c,
                breach_count=self.breach_count,
                consecutive_unknown=0,
                reason=(
                    f"hysteresis cooldown ({temp_c:.1f} °C > resume "
                    f"{self.profile.resume_temp_c:.1f} °C)"
                ),
            )

        if temp_c <= self.profile.resume_temp_c and (
            self.current_chunk_tokens < self.profile.prefill_chunk_tokens
        ):
            self._grow_chunk()
        return ChunkDecision(
            action=ACTION_PROCEED,
            recommended_chunk_tokens=self.current_chunk_tokens,
            pause_s=0.0,
            temp_c=temp_c,
            breach_count=self.breach_count,
            consecutive_unknown=0,
            reason=f"within envelope ({temp_c:.1f} °C)",
        )

    def run_chunked_prefill(
        self,
        tokens: Sequence[Any],
        *,
        process_chunk: Callable[[Sequence[Any]], None],
        read_temp: Callable[[], object],
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> PrefillRunSummary:
        """Feed ``tokens`` through ``process_chunk`` under the thermal envelope."""
        total = len(tokens)
        cursor = 0
        chunks_run = 0
        cooldown_pauses = 0
        total_cooldown_s = 0.0

        while cursor < total:
            decision = self.evaluate(read_temp())
            if decision.action in (ACTION_ABORT_INCAPABLE, ACTION_ABORT_SENSOR_BLIND):
                return PrefillRunSummary(
                    node_id=self.profile.node_id,
                    completed=False,
                    tokens_processed=cursor,
                    total_tokens=total,
                    chunks_run=chunks_run,
                    cooldown_pauses=cooldown_pauses,
                    total_cooldown_s=total_cooldown_s,
                    peak_temp_c=self.peak_temp_c,
                    breach_count=self.breach_count,
                    node_incapable=self.incapable,
                    aborted_reason=decision.reason,
                )

            if decision.pause_s > 0.0:
                if total_cooldown_s + decision.pause_s > self.profile.max_cooldown_s:
                    return PrefillRunSummary(
                        node_id=self.profile.node_id,
                        completed=False,
                        tokens_processed=cursor,
                        total_tokens=total,
                        chunks_run=chunks_run,
                        cooldown_pauses=cooldown_pauses,
                        total_cooldown_s=total_cooldown_s,
                        peak_temp_c=self.peak_temp_c,
                        breach_count=self.breach_count,
                        node_incapable=self.incapable,
                        aborted_reason=(
                            f"cooldown budget exceeded ({total_cooldown_s:.2f}s + "
                            f"{decision.pause_s:.2f}s > {self.profile.max_cooldown_s:.2f}s)"
                        ),
                    )
                sleep_fn(decision.pause_s)
                cooldown_pauses += 1
                total_cooldown_s += decision.pause_s

            if decision.action == ACTION_COOLDOWN:
                continue

            step = max(1, decision.recommended_chunk_tokens)
            batch = tokens[cursor : cursor + step]
            process_chunk(batch)
            cursor += len(batch)
            chunks_run += 1

        return PrefillRunSummary(
            node_id=self.profile.node_id,
            completed=True,
            tokens_processed=cursor,
            total_tokens=total,
            chunks_run=chunks_run,
            cooldown_pauses=cooldown_pauses,
            total_cooldown_s=total_cooldown_s,
            peak_temp_c=self.peak_temp_c,
            breach_count=self.breach_count,
            node_incapable=self.incapable,
            aborted_reason=None,
        )


def _run_demo() -> list[PrefillRunSummary]:
    """Simulate an 8abf-class throttled node and a 77fa-class incapable node."""
    tokens = list(range(512))

    # 8abf-class: warms to 86 °C after chunk 1, cools to 72 °C, completes cleanly.
    temps_8abf = iter([64.0, 86.0, 72.0, 70.0, 68.0])
    env_8abf = CpuThermalEnvelope(
        CpuThermalProfile(node_id="freetalon-8abf", cool_pause_s=1.5)
    )
    sum_8abf = env_8abf.run_chunked_prefill(
        tokens,
        process_chunk=lambda _batch: None,
        read_temp=lambda: next(temps_8abf, 68.0),
        sleep_fn=lambda _s: None,
    )

    # 77fa-class: spikes >= 90 °C repeatedly and is classified incapable.
    temps_77fa = iter([91.0, 92.5, 93.0])
    env_77fa = CpuThermalEnvelope(
        CpuThermalProfile(node_id="freetalon-77fa", cool_pause_s=1.0)
    )
    sum_77fa = env_77fa.run_chunked_prefill(
        tokens,
        process_chunk=lambda _batch: None,
        read_temp=lambda: next(temps_77fa, 94.0),
        sleep_fn=lambda _s: None,
    )
    return [sum_8abf, sum_77fa]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FreeTalon CPU-serving adaptive thermal envelope."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run deterministic 8abf/77fa thermal envelope simulation.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON output instead of Markdown.",
    )
    args = parser.parse_args(argv)
    if not args.demo:
        parser.print_help()
        return 0
    summaries = _run_demo()
    if args.as_json:
        print(json.dumps([s.to_dict() for s in summaries], indent=2))
    else:
        print("\n\n".join(s.to_markdown() for s in summaries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
