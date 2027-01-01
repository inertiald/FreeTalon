"""Hermetic unit tests for freetalon.computer_use deterministic controls."""

from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.parse
from contextlib import redirect_stdout

from freetalon.computer_use import (
    ApprovalRequiredError,
    CliffEdgeApprovalGate,
    CliffEdgeCategory,
    CompletionAssessor,
    CompletionCheck,
    CompletionStatus,
    ComputerUseAction,
    CredentialPolicyError,
    CredentialVault,
    DeterministicComputerUseController,
    RetryPolicy,
    ScreenSample,
    ScreenStatus,
    SecretEntry,
    StaleScreenDetector,
    StaleScreenError,
    execute_with_retry,
)
from freetalon.computer_use.__main__ import main as cli_main


class CredentialIsolationTests(unittest.TestCase):
    def test_origin_scoped_resolution_and_multiform_redaction(self) -> None:
        secret_val = "s3cr3t/tok+en=42!"
        vault = CredentialVault(
            [
                SecretEntry(
                    name="api_key",
                    value=secret_val,
                    allowed_origins=("https://portal.example.test:443",),
                )
            ]
        )

        # Default HTTPS port normalizes cleanly and resolves handle.
        resolved, used = vault.resolve_text(
            "Bearer {{secret:api_key}}",
            "https://portal.example.test/v1/login",
        )
        self.assertEqual(resolved, f"Bearer {secret_val}")
        self.assertEqual(used, ("api_key",))

        # Cross-origin or scheme-downgrade attempt is rejected.
        with self.assertRaises(CredentialPolicyError):
            vault.resolve_text("{{secret:api_key}}", "https://evil.example.test/hook")
        with self.assertRaises(CredentialPolicyError):
            vault.resolve_text("{{secret:api_key}}", "http://portal.example.test/v1/login")
        with self.assertRaises(CredentialPolicyError):
            vault.resolve_text("{{secret:missing}}", "https://portal.example.test/")

        # Raw, URL-encoded, and base64 forms are all scrubbed from nested payloads.
        payload = {
            "raw": f"leaked={secret_val}",
            "quoted": urllib.parse.quote(secret_val, safe=""),
            "b64": base64.b64encode(secret_val.encode("utf-8")).decode("ascii"),
            "nested": [f"ok {secret_val}"],
        }
        redacted = vault.redact_payload(payload)
        serialized = json.dumps(redacted)
        self.assertNotIn(secret_val, serialized)
        self.assertNotIn(payload["quoted"], serialized)
        self.assertNotIn(payload["b64"], serialized)
        self.assertEqual(redacted["raw"], "leaked=[REDACTED:api_key]")


class StaleScreenDetectorTests(unittest.TestCase):
    def test_escalation_and_reset_on_change(self) -> None:
        det = StaleScreenDetector(retry_threshold=2, abort_threshold=3)
        s1 = ScreenSample(frame_bytes=b"img-a", dom_hash="d1", url="https://a.test")
        s2 = ScreenSample(frame_bytes=b"img-b", dom_hash="d2", url="https://a.test/next")

        self.assertEqual(det.observe(s1).status, ScreenStatus.FRESH)
        self.assertEqual(det.observe(s1).status, ScreenStatus.FRESH)
        r_retry = det.observe(s1)
        self.assertEqual(r_retry.status, ScreenStatus.STALE_RETRY)
        self.assertEqual(r_retry.consecutive_stale, 2)
        r_abort = det.observe(s1)
        self.assertEqual(r_abort.status, ScreenStatus.STALE_ABORT)
        self.assertEqual(r_abort.consecutive_stale, 3)

        # Any screen progress resets consecutive stale counter.
        r_fresh = det.observe(s2)
        self.assertEqual(r_fresh.status, ScreenStatus.FRESH)
        self.assertEqual(r_fresh.consecutive_stale, 0)


class RetryPolicyTests(unittest.TestCase):
    def test_transient_retries_and_permanent_short_circuit(self) -> None:
        sleeps: list[float] = []
        policy = RetryPolicy(max_attempts=4, base_delay_s=0.1, backoff_multiplier=2.0, max_delay_s=0.25)

        calls = {"n": 0}

        def transient_then_ok() -> str:
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("temporary")
            return "ok"

        out = execute_with_retry(transient_then_ok, policy, sleep_fn=sleeps.append)
        self.assertTrue(out.succeeded)
        self.assertEqual(out.attempts, 3)
        self.assertEqual(out.value, "ok")
        self.assertEqual(sleeps, [0.1, 0.2])

        # Permanent error (ValueError) does not retry.
        perm_sleeps: list[float] = []
        perm = execute_with_retry(
            lambda: (_ for _ in ()).throw(ValueError("bad selector")),
            policy,
            sleep_fn=perm_sleeps.append,
        )
        self.assertFalse(perm.succeeded)
        self.assertEqual(perm.attempts, 1)
        self.assertEqual(perm_sleeps, [])


class CliffEdgeApprovalGateTests(unittest.TestCase):
    def test_zero_ceremony_for_routine_and_hash_bound_for_cliff_edge(self) -> None:
        gate = CliffEdgeApprovalGate()

        # Routine UI actions require no approval packet.
        self.assertIsNone(
            gate.require_if_cliff_edge(
                action_kind="click",
                target_url="https://docs.example.test/guide",
                summary="click next page",
            )
        )

        # Cliff-edge action raises with deterministic SHA-256 packet.
        with self.assertRaises(ApprovalRequiredError) as ctx:
            gate.require_if_cliff_edge(
                action_kind="click",
                target_url="https://shop.example.test/cart",
                summary="confirm payment for order #42",
            )
        packet = ctx.exception.packet
        self.assertEqual(packet.category, CliffEdgeCategory.FINANCIAL)
        self.assertEqual(len(packet.packet_hash), 64)

        # Approving the exact packet hash allows the exact action...
        gate.approve(packet.packet_hash)
        approved = gate.require_if_cliff_edge(
            action_kind="click",
            target_url="https://shop.example.test/cart",
            summary="confirm payment for order #42",
        )
        self.assertEqual(approved.packet_hash, packet.packet_hash)

        # ...but a modified summary (different order) still blocks.
        with self.assertRaises(ApprovalRequiredError):
            gate.require_if_cliff_edge(
                action_kind="click",
                target_url="https://shop.example.test/cart",
                summary="confirm payment for order #99",
            )


class CompletionAssessorTests(unittest.TestCase):
    def test_never_trusts_model_done_flag_and_scores_deterministically(self) -> None:
        # Empty check list -> INCONCLUSIVE even if model claims done=True.
        empty = CompletionAssessor([]).evaluate({"model_says_done": True})
        self.assertEqual(empty.status, CompletionStatus.INCONCLUSIVE)

        assessor = CompletionAssessor(
            [
                CompletionCheck("c1", "url matches", lambda s: s.get("url") == "/ok"),
                CompletionCheck("c2", "file exists", lambda s: bool(s.get("file_ok"))),
            ]
        )
        # Model claims done, but deterministic check fails -> FAIL (1/2).
        fail_v = assessor.evaluate({"model_says_done": True, "url": "/ok", "file_ok": False})
        self.assertEqual(fail_v.status, CompletionStatus.FAIL)
        self.assertEqual(fail_v.score_str, "1/2")

        # Raising check predicate -> INCONCLUSIVE (not silently promoted to PASS).
        err_assessor = CompletionAssessor(
            [CompletionCheck("c_err", "broken probe", lambda s: 1 / 0 == 0)]
        )
        err_v = err_assessor.evaluate({})
        self.assertEqual(err_v.status, CompletionStatus.INCONCLUSIVE)
        self.assertEqual(err_v.unverified, 1)

        # All checks green -> PASS (2/2).
        pass_v = assessor.evaluate({"url": "/ok", "file_ok": True})
        self.assertEqual(pass_v.status, CompletionStatus.PASS)
        self.assertEqual(pass_v.score_str, "2/2")


class ControllerIntegrationAndCliTests(unittest.TestCase):
    def test_controller_blocks_cliff_edge_before_secret_resolution(self) -> None:
        vault = CredentialVault(
            [SecretEntry("pw", "topsecret_pw_1", ("https://bank.example.test",))]
        )
        ctrl = DeterministicComputerUseController(
            vault=vault,
            stale_detector=StaleScreenDetector(retry_threshold=1, abort_threshold=2),
            retry_policy=RetryPolicy(max_attempts=2, base_delay_s=0.0),
            sleep_fn=lambda _: None,
        )
        called = {"n": 0}

        def exec_fn(act: ComputerUseAction) -> dict[str, object]:
            called["n"] += 1
            return {"ok": True}

        with self.assertRaises(ApprovalRequiredError):
            ctrl.execute(
                ComputerUseAction(
                    action_kind="submit",
                    target_url="https://bank.example.test/wire",
                    text="{{secret:pw}}",
                    summary="wire transfer $500",
                ),
                exec_fn,
            )
        self.assertEqual(called["n"], 0)

    def test_cli_demo_exits_zero_and_emits_valid_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--demo", "--format", "json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["secret_redacted"])
        self.assertTrue(parsed["cross_origin_blocked"])
        self.assertTrue(parsed["cliff_edge_blocked"])
        self.assertTrue(parsed["stale_screen_aborted"])
        self.assertEqual(parsed["completion_verdict"]["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
