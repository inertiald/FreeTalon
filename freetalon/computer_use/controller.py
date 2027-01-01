"""Unified deterministic controller composing all five computer-use controls."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from freetalon.computer_use.controls import (
    ApprovalPacket,
    CliffEdgeApprovalGate,
    CliffEdgeCategory,
    CompletionAssessor,
    CompletionCheck,
    CompletionVerdict,
    CredentialVault,
    RetryPolicy,
    ScreenCheckResult,
    ScreenSample,
    ScreenStatus,
    StaleScreenDetector,
    StaleScreenError,
    execute_with_retry,
)


@dataclass(frozen=True)
class ComputerUseAction:
    """A single model-proposed UI or browser action."""

    action_kind: str
    target_url: str = ""
    text: str = ""
    summary: str = ""
    explicit_cliff_edge: CliffEdgeCategory | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionExecutionResult:
    """Redacted, verified outcome returned back to the model/caller."""

    succeeded: bool
    attempts: int
    observation: Any
    screen_check: ScreenCheckResult | None = None
    approval_packet: ApprovalPacket | None = None
    secrets_resolved: tuple[str, ...] = ()
    error: str = ""
    delays_s: tuple[float, ...] = ()


class DeterministicComputerUseController:
    """Wraps a raw computer-use executor with all five deterministic controls.

    Execution order on ``execute(action, executor_fn)``:
    1. Cliff-edge approval check (before any secret resolution or side effect).
    2. Origin-scoped secret handle resolution on ``action.text``.
    3. Bounded retry execution of ``executor_fn(resolved_action)``.
    4. Recursive secret redaction of the returned observation.
    5. Stale-screen observation (raising ``StaleScreenError`` on ``STALE_ABORT``
       when ``abort_on_stale=True``).
    """

    def __init__(
        self,
        *,
        vault: CredentialVault | None = None,
        stale_detector: StaleScreenDetector | None = None,
        retry_policy: RetryPolicy | None = None,
        approval_gate: CliffEdgeApprovalGate | None = None,
        assessor: CompletionAssessor | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        abort_on_stale: bool = True,
    ) -> None:
        self.vault = vault or CredentialVault()
        self.stale_detector = stale_detector or StaleScreenDetector()
        self.retry_policy = retry_policy or RetryPolicy()
        self.approval_gate = approval_gate or CliffEdgeApprovalGate()
        self.assessor = assessor or CompletionAssessor(())
        self._sleep_fn = sleep_fn
        self.abort_on_stale = abort_on_stale

    def execute(
        self,
        action: ComputerUseAction,
        executor_fn: Callable[[ComputerUseAction], Mapping[str, Any]],
        *,
        is_transient: Callable[[BaseException], bool] | None = None,
    ) -> ActionExecutionResult:
        # 1. Cliff-edge approval check (zero ceremony for routine actions).
        approval_packet = self.approval_gate.require_if_cliff_edge(
            action_kind=action.action_kind,
            target_url=action.target_url,
            summary=action.summary,
            explicit_category=action.explicit_cliff_edge,
        )

        # 2. Origin-scoped credential handle resolution.
        resolved_text, secrets_used = self.vault.resolve_text(
            action.text, action.target_url
        )
        resolved_action = ComputerUseAction(
            action_kind=action.action_kind,
            target_url=action.target_url,
            text=resolved_text,
            summary=action.summary,
            explicit_cliff_edge=action.explicit_cliff_edge,
            metadata=action.metadata,
        )

        # 3. Bounded retry execution.
        outcome = execute_with_retry(
            lambda: executor_fn(resolved_action),
            self.retry_policy,
            is_transient=is_transient,
            sleep_fn=self._sleep_fn,
        )

        if not outcome.succeeded:
            return ActionExecutionResult(
                succeeded=False,
                attempts=outcome.attempts,
                observation=None,
                approval_packet=approval_packet,
                secrets_resolved=secrets_used,
                error=self.vault.redact_text(outcome.error),
                delays_s=outcome.delays_s,
            )

        raw_result = dict(outcome.value or {})
        frame_bytes = raw_result.pop("frame_bytes", b"")
        dom_hash = str(raw_result.get("dom_hash", ""))
        result_url = str(raw_result.get("url", action.target_url))

        # 4. Redact secrets from all observation fields before returning to model.
        redacted_obs = self.vault.redact_payload(raw_result)

        # 5. Stale-screen detection.
        screen_check: ScreenCheckResult | None = None
        if frame_bytes or dom_hash:
            sample = ScreenSample(
                frame_bytes=frame_bytes if isinstance(frame_bytes, (bytes, bytearray)) else b"",
                dom_hash=dom_hash,
                url=result_url,
            )
            screen_check = self.stale_detector.observe(sample)
            if self.abort_on_stale and screen_check.status is ScreenStatus.STALE_ABORT:
                raise StaleScreenError(
                    f"Screen unchanged for {screen_check.consecutive_stale} consecutive actions "
                    f"(digest={screen_check.digest[:12]})"
                )

        return ActionExecutionResult(
            succeeded=True,
            attempts=outcome.attempts,
            observation=redacted_obs,
            screen_check=screen_check,
            approval_packet=approval_packet,
            secrets_resolved=secrets_used,
            delays_s=outcome.delays_s,
        )

    def verify_completion(
        self,
        state: Mapping[str, Any],
        *,
        checks: Sequence[CompletionCheck] | None = None,
    ) -> CompletionVerdict:
        """Evaluate deterministic completion checks (ignoring model self-report)."""
        assessor = CompletionAssessor(checks) if checks is not None else self.assessor
        return assessor.evaluate(state)
