"""Hermetic unit tests for freetalon.orchestrator.cliff_edge (PLAN.md §3.9)."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from freetalon.orchestrator.cliff_edge import (
    CliffEdgeClass,
    EnforcementDecision,
    FindingSeverity,
    assess_plan_node,
    audit_connector_scope,
    build_cliff_edge_gate_kwargs,
    classify_cliff_edge,
    compute_cliff_edge_hash,
    main,
)


class CliffEdgeClassifierTest(unittest.TestCase):
    def test_routine_dev_work_has_zero_ceremony(self) -> None:
        cases = [
            {"action": "bash", "command": "python3 -m unittest discover -s tests -v"},
            {"action": "file_writer", "inputs": {"path": "freetalon/foo.py", "content": "x = 1"}},
            {"action": "bash", "command": "git checkout -b dev/ledger-test && git status"},
            {"action": "bash", "command": "curl -s https://api.cloudflare.com/client/v4/zones/abc/dns_records"},
        ]
        for case in cases:
            res = classify_cliff_edge(**case)
            self.assertEqual(res.cliff_class, CliffEdgeClass.NONE)
            self.assertEqual(res.decision, EnforcementDecision.ALLOW)
            self.assertFalse(res.requires_gate)

    def test_all_five_cliff_edge_classes_require_gate_even_if_declared_reversible(self) -> None:
        cases = [
            (CliffEdgeClass.FLASH, {"action": "flash_ecu", "inputs": {"image": "ecu.bin"}}),
            (CliffEdgeClass.FLASH, {"action": "bash", "command": "dd if=os.img of=/dev/nvme0n1 bs=4M"}),
            (CliffEdgeClass.REAL_MONEY, {"action": "place_order", "inputs": {"symbol": "SPY", "amount_usd": 250}}),
            (CliffEdgeClass.REAL_MONEY, {"action": "bash", "command": "curl -X POST https://api.stripe.com/v1/charges -d amount=5000"}),
            (CliffEdgeClass.DNS, {"action": "update_dns", "inputs": {"zone": "inertiald.com"}}),
            (CliffEdgeClass.DNS, {"action": "bash", "command": "curl -X PUT https://api.cloudflare.com/client/v4/zones/z1/dns_records/r1 -d '{}'"}),
            (CliffEdgeClass.PUBLISH, {"action": "bash", "command": "twine upload dist/*"}),
            (CliffEdgeClass.PUBLISH, {"action": "bash", "command": "docker push ghcr.io/inertiald/freetalon:latest"}),
            (CliffEdgeClass.EXTERNAL_SEND, {"action": "send_email", "inputs": {"to": "alice@example.com"}}),
            (CliffEdgeClass.EXTERNAL_SEND, {"action": "bash", "command": "curl -X POST https://api.sendgrid.com/v3/mail/send -d '{}'"}),
        ]
        for expected_cls, kwargs in cases:
            res = classify_cliff_edge(declared_reversible=True, **kwargs)
            self.assertEqual(res.cliff_class, expected_cls, msg=f"case={kwargs}")
            self.assertEqual(res.decision, EnforcementDecision.REQUIRE_GATE)
            self.assertTrue(res.requires_gate)
            self.assertTrue(res.reversible_override)

    def test_safe_mode_paper_and_dry_run_exemptions(self) -> None:
        paper = classify_cliff_edge(
            action="place_order",
            inputs={"mode": "paper", "symbol": "SPY", "amount_usd": 1000},
        )
        self.assertFalse(paper.requires_gate)
        self.assertTrue(paper.safe_mode_exempt)

        paper_url = classify_cliff_edge(
            action="bash",
            command="curl -X POST https://paper-api.alpaca.markets/v2/orders -d '{}'",
        )
        self.assertFalse(paper_url.requires_gate)

        dry_pub = classify_cliff_edge(
            action="bash",
            command="npm publish --dry-run",
        )
        self.assertFalse(dry_pub.requires_gate)
        self.assertTrue(dry_pub.safe_mode_exempt)

        dry_flash = classify_cliff_edge(
            action="flash_ecu",
            inputs={"simulated": True, "image": "sim.bin"},
        )
        self.assertFalse(dry_flash.requires_gate)
        self.assertTrue(dry_flash.safe_mode_exempt)

    def test_declared_irreversible_honored_without_cliff_pattern(self) -> None:
        res = classify_cliff_edge(
            action="custom_cleanup",
            inputs={"target": "archive"},
            declared_reversible=False,
        )
        self.assertTrue(res.requires_gate)
        self.assertEqual(res.cliff_class, CliffEdgeClass.NONE)
        self.assertEqual(res.matched_rule, "declared_irreversible")
        self.assertFalse(res.reversible_override)

    def test_gate_packet_kwargs_and_canonical_hash_parity(self) -> None:
        inputs = {"symbol": "QQQ", "amount_usd": 1250.5, "side": "buy"}
        assessment = classify_cliff_edge(action="place_order", inputs=inputs)
        kwargs = build_cliff_edge_gate_kwargs(
            run_id="run-1",
            plan_id="plan-1",
            node_id="n-3",
            action="place_order",
            inputs=inputs,
            assessment=assessment,
            evidence=["artifacts/assessment.json"],
        )
        self.assertFalse(kwargs["reversible"])
        self.assertEqual(kwargs["cost"], 1250.5)
        self.assertIn("[REAL_MONEY]", kwargs["what"])

        h1 = compute_cliff_edge_hash("place_order", "n-3", inputs)
        h2 = compute_cliff_edge_hash("place_order", "n-3", {"side": "buy", "amount_usd": 1250.5, "symbol": "QQQ"})
        h3 = compute_cliff_edge_hash("place_order", "n-3", {"side": "sell", "amount_usd": 1250.5, "symbol": "QQQ"})
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)

        # Assess PlanNode-shaped object and dict
        node_obj = SimpleNamespace(tool="bash", tool_args={"command": "gh release create v1.0"}, reversible=True)
        self.assertEqual(assess_plan_node(node_obj).cliff_class, CliffEdgeClass.PUBLISH)
        node_dict = {"tool": "bash", "tool_args": {"command": "pytest -q"}, "reversible": True}
        self.assertEqual(assess_plan_node(node_dict).decision, EnforcementDecision.ALLOW)

        # Rejects building gate kwargs for ALLOW assessment
        with self.assertRaises(ValueError):
            build_cliff_edge_gate_kwargs(
                run_id="r",
                plan_id="p",
                node_id="n",
                action="bash",
                inputs={},
                assessment=assess_plan_node(node_dict),
            )

    def test_connector_scope_auditor_flags_and_passes(self) -> None:
        # Unhardened bridge (wildcard bind + classic OAuth + account-wide + merge tool)
        bad = audit_connector_scope(
            connector_name="ghmcp-legacy",
            bind_host="0.0.0.0",
            token_kind="classic_oauth",
            repo_scope=["account-wide"],
            enabled_tools=["get_file", "merge_pull_request"],
            behind_tls_proxy=False,
        )
        self.assertFalse(bad.passed)
        fail_checks = {f.check for f in bad.findings if f.severity is FindingSeverity.FAIL}
        self.assertEqual(fail_checks, {"bind_host", "token_kind", "repo_scope", "tool_allowlist"})
        self.assertIn("FAIL", bad.to_markdown())

        # Hardened bridge (loopback + fine-grained single-repo PAT + no merge tools)
        good = audit_connector_scope(
            connector_name="ghmcp-hardened",
            bind_host="localhost",
            token_kind="fine_grained_pat",
            repo_scope=["inertiald/FreeTalon"],
            enabled_tools=["get_file", "create_branch", "create_or_update_file", "create_pull_request"],
        )
        self.assertTrue(good.passed)
        self.assertIn("PASS", good.to_markdown())

    def test_cli_classify_audit_and_demo(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["classify", "--action", "bash", "--command", "twine upload dist/*", "--json"])
        self.assertEqual(rc, 2)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["cliff_class"], "publish")
        self.assertTrue(out["requires_gate"])

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = main(["demo", "--json"])
        self.assertEqual(rc2, 0)
        demo = json.loads(buf2.getvalue())
        self.assertFalse(demo["routine_test"]["requires_gate"])
        self.assertFalse(demo["paper_trade"]["requires_gate"])
        self.assertTrue(demo["live_trade"]["requires_gate"])
        self.assertTrue(demo["ecu_flash"]["requires_gate"])
        self.assertTrue(demo["dns_mutate"]["requires_gate"])


if __name__ == "__main__":
    unittest.main()
