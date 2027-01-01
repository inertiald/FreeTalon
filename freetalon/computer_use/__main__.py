"""Runnable self-check / demo CLI for freetalon.computer_use."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from freetalon.computer_use import (
    ApprovalRequiredError,
    CliffEdgeApprovalGate,
    CompletionAssessor,
    CompletionCheck,
    ComputerUseAction,
    CredentialPolicyError,
    CredentialVault,
    DeterministicComputerUseController,
    RetryPolicy,
    SecretEntry,
    StaleScreenDetector,
    StaleScreenError,
)


def run_demo() -> dict[str, Any]:
    """Exercise all five deterministic controls in a hermetic local scenario."""
    vault = CredentialVault(
        [
            SecretEntry(
                name="demo_token",
                value="ft_demo_secret_987654",
                allowed_origins=("https://app.example.test",),
            )
        ]
    )
    gate = CliffEdgeApprovalGate()
    detector = StaleScreenDetector(retry_threshold=1, abort_threshold=2)
    policy = RetryPolicy(max_attempts=3, base_delay_s=0.0)
    assessor = CompletionAssessor(
        [
            CompletionCheck(
                check_id="url_ok",
                description="Ended on expected confirmation URL",
                predicate=lambda s: str(s.get("url", "")).endswith("/done"),
            ),
            CompletionCheck(
                check_id="record_saved",
                description="Deterministic backend record saved",
                predicate=lambda s: bool(s.get("saved")),
            ),
        ]
    )
    ctrl = DeterministicComputerUseController(
        vault=vault,
        stale_detector=detector,
        retry_policy=policy,
        approval_gate=gate,
        assessor=assessor,
        sleep_fn=lambda _: None,
    )

    # 1. Credential isolation + redaction + transient retry
    calls = {"n": 0}

    def flaky_login(act: ComputerUseAction) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("transient UI lag")
        return {
            "echo": f"typed {act.text}",
            "dom_hash": "dom-logged-in",
            "url": "https://app.example.test/done",
            "frame_bytes": b"frame-1",
        }

    res = ctrl.execute(
        ComputerUseAction(
            action_kind="type",
            target_url="https://app.example.test/login",
            text="{{secret:demo_token}}",
            summary="enter token",
        ),
        flaky_login,
    )

    # 2. Cross-origin secret exfiltration blocked
    cross_origin_blocked = False
    try:
        ctrl.execute(
            ComputerUseAction(
                action_kind="type",
                target_url="https://evil.example.test/phish",
                text="{{secret:demo_token}}",
                summary="type token",
            ),
            lambda a: {"ok": True},
        )
    except CredentialPolicyError:
        cross_origin_blocked = True

    # 3. Cliff-edge approval blocked until hash-bound approval granted
    cliff_blocked = False
    try:
        ctrl.execute(
            ComputerUseAction(
                action_kind="click",
                target_url="https://app.example.test/billing",
                summary="pay invoice now",
            ),
            lambda a: {"ok": True},
        )
    except ApprovalRequiredError as err:
        cliff_blocked = bool(err.packet.packet_hash)

    # 4. Stale screen abort
    stale_aborted = False
    try:
        for _ in range(3):
            ctrl.execute(
                ComputerUseAction(
                    action_kind="click",
                    target_url="https://app.example.test/done",
                    summary="click frozen button",
                ),
                lambda a: {
                    "dom_hash": "dom-logged-in",
                    "url": "https://app.example.test/done",
                    "frame_bytes": b"frame-1",
                },
            )
    except StaleScreenError:
        stale_aborted = True

    # 5. Deterministic completion verdict
    verdict = ctrl.verify_completion({"url": "https://app.example.test/done", "saved": True})

    return {
        "secret_redacted": "ft_demo_secret_987654" not in str(res.observation),
        "retry_attempts": res.attempts,
        "cross_origin_blocked": cross_origin_blocked,
        "cliff_edge_blocked": cliff_blocked,
        "stale_screen_aborted": stale_aborted,
        "completion_verdict": verdict.to_dict(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.computer_use",
        description="Deterministic computer-use controls demo/self-check.",
    )
    parser.add_argument("--demo", action="store_true", help="Run hermetic 5-control demo.")
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    args = parser.parse_args(argv)
    if not args.demo:
        parser.print_help()
        return 0

    summary = run_demo()
    if args.format == "markdown":
        print("# Deterministic Computer-Use Controls Demo\n")
        for k, v in summary.items():
            print(f"- **{k}:** `{v}`")
    else:
        print(json.dumps(summary, indent=2, sort_keys=True))

    ok = (
        summary["secret_redacted"]
        and summary["retry_attempts"] == 2
        and summary["cross_origin_blocked"]
        and summary["cliff_edge_blocked"]
        and summary["stale_screen_aborted"]
        and summary["completion_verdict"]["status"] == "PASS"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
