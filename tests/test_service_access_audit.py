"""Hermetic unit tests for scripts/audit_service_access.py."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import audit_service_access as asa  # noqa: E402


class TestServiceAccessAudit(unittest.TestCase):
    def test_manifest_validation_rejects_raw_secret_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(
                json.dumps([
                    {
                        "name": "example-api",
                        "access_class": "api_token",
                        "token": "do-not-store-here",
                    }
                ]),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                asa.load_manifest(bad)

            dup = Path(tmp) / "dup.json"
            dup.write_text(
                json.dumps({
                    "services": [
                        {"name": "SvcA", "access_class": "connector_on_file"},
                        {"name": "svca", "access_class": "api_token"},
                    ]
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                asa.load_manifest(dup)

    def test_env_var_probe_verifies_without_leaking_secret_value(self) -> None:
        secret_val = "super-sensitive-value-987654321"
        specs = [
            asa.ServiceAccessSpec.from_dict({
                "name": "dns-provider",
                "access_class": "api_token",
                "current_scope": "zone:dns:edit",
                "probe": {"type": "env_var", "env_var": "TEST_DNS_TOKEN"},
            }),
            asa.ServiceAccessSpec.from_dict({
                "name": "missing-provider",
                "access_class": "api_token",
                "probe": {"type": "env_var", "env_var": "TEST_MISSING_TOKEN"},
            }),
        ]
        report = asa.audit_services(
            specs,
            env={"TEST_DNS_TOKEN": secret_val},
            now_utc="2027-01-01T19:30:00Z",
        )
        self.assertEqual(report.results[0].status, asa.ProbeStatus.VERIFIED)
        self.assertEqual(report.results[1].status, asa.ProbeStatus.MISSING)
        self.assertFalse(report.overall_ok)
        serialized = json.dumps(report.to_dict()) + asa.render_access_inventory_markdown(report)
        self.assertNotIn(secret_val, serialized)

    def test_file_exists_probe_enforces_private_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good_file = Path(tmp) / "good.env"
            good_file.write_text("USER=ops\n", encoding="utf-8")
            os.chmod(good_file, 0o600)

            broad_file = Path(tmp) / "broad.env"
            broad_file.write_text("USER=ops\n", encoding="utf-8")
            os.chmod(broad_file, 0o644)

            missing_file = Path(tmp) / "absent.env"

            specs = [
                asa.ServiceAccessSpec.from_dict({
                    "name": "pdu-good",
                    "access_class": "creds_on_box",
                    "probe": {"type": "file_exists", "path": str(good_file)},
                }),
                asa.ServiceAccessSpec.from_dict({
                    "name": "pdu-broad",
                    "access_class": "creds_on_box",
                    "probe": {"type": "file_exists", "path": str(broad_file)},
                }),
                asa.ServiceAccessSpec.from_dict({
                    "name": "pdu-missing",
                    "access_class": "creds_on_box",
                    "probe": {"type": "file_exists", "path": str(missing_file)},
                }),
            ]
            report = asa.audit_services(specs, now_utc="2027-01-01T19:30:00Z")
            self.assertEqual(report.results[0].status, asa.ProbeStatus.VERIFIED)
            self.assertTrue(report.results[0].permission_ok)
            self.assertEqual(report.results[1].status, asa.ProbeStatus.PERMISSION_TOO_BROAD)
            self.assertFalse(report.results[1].permission_ok)
            self.assertEqual(report.results[2].status, asa.ProbeStatus.MISSING)
            self.assertEqual(len(report.failures), 2)

    def test_command_probe_redacts_tokens_from_output(self) -> None:
        def fake_run(cmd, **kwargs):
            self.assertFalse(kwargs.get("shell", True))
            if cmd[0] == "ok-cli":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="Logged in with ghp_1234567890abcdef and Bearer secretTokenXYZ99",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="auth failed for api_key=leakme12345",
            )

        specs = [
            asa.ServiceAccessSpec.from_dict({
                "name": "vcs-cli",
                "access_class": "api_token",
                "probe": {"type": "command", "command": ["ok-cli", "status"]},
            }),
            asa.ServiceAccessSpec.from_dict({
                "name": "broken-cli",
                "access_class": "api_token",
                "probe": {"type": "command", "command": ["bad-cli", "status"]},
            }),
        ]
        report = asa.audit_services(specs, run_cmd=fake_run, now_utc="2027-01-01T19:30:00Z")
        self.assertEqual(report.results[0].status, asa.ProbeStatus.VERIFIED)
        self.assertEqual(report.results[1].status, asa.ProbeStatus.FAILED)
        combined = report.results[0].detail + " " + report.results[1].detail
        self.assertNotIn("ghp_1234567890abcdef", combined)
        self.assertNotIn("secretTokenXYZ99", combined)
        self.assertNotIn("leakme12345", combined)
        self.assertIn("[REDACTED]", combined)

    def test_browser_only_gaps_and_batch_ask_rendering(self) -> None:
        specs = [
            asa.ServiceAccessSpec.from_dict({
                "name": "edge-tunnel-provider",
                "access_class": "browser_only_api_available",
                "proposed_token_scope": "Tunnel:Edit, DNS:Edit (single zone)",
                "rationale": "Avoid interactive Turnstile challenges on tunnel updates.",
                "provider_docs_hint": "Account -> API Tokens -> Create Custom Token",
            }),
            asa.ServiceAccessSpec.from_dict({
                "name": "legacy-billing-portal",
                "access_class": "browser_only_api_available",
                "decision_date": "2027-01-01",
                "decision_note": "Keep browser-only; operator-only cliff edge",
            }),
            asa.ServiceAccessSpec.from_dict({
                "name": "admin-console-no-api",
                "access_class": "browser_only_no_api",
            }),
        ]
        report = asa.audit_services(specs, now_utc="2027-01-01T19:30:00Z")
        self.assertEqual(len(report.token_ask_gaps), 1)
        self.assertEqual(report.token_ask_gaps[0].name, "edge-tunnel-provider")
        self.assertEqual(report.results[1].status, asa.ProbeStatus.DECIDED)
        self.assertEqual(report.results[2].status, asa.ProbeStatus.KNOWN_FRAGILE)
        self.assertFalse(report.overall_ok)

        asks_md = asa.render_batch_ask_markdown(report)
        self.assertIn("edge-tunnel-provider", asks_md)
        self.assertIn("Tunnel:Edit, DNS:Edit (single zone)", asks_md)
        self.assertNotIn("legacy-billing-portal", asks_md)
        self.assertNotIn("admin-console-no-api", asks_md)

    def test_cli_writes_markdown_artifacts_and_strict_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            inv_out = Path(tmp) / "out" / "ACCESS-INVENTORY.md"
            asks_out = Path(tmp) / "out" / "ASKS-BATCH.md"

            manifest_path.write_text(
                json.dumps({
                    "services": [
                        {
                            "name": "known-fragile-ui",
                            "access_class": "browser_only_no_api",
                        },
                        {
                            "name": "decided-portal",
                            "access_class": "browser_only_api_available",
                            "decision_date": "2027-01-01",
                            "decision_note": "Deferred",
                        },
                    ]
                }),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = asa.main([
                    "--manifest", str(manifest_path),
                    "--inventory-out", str(inv_out),
                    "--asks-out", str(asks_out),
                    "--json",
                    "--strict",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["overall_ok"])
            self.assertTrue(inv_out.exists())
            self.assertTrue(asks_out.exists())
            self.assertIn("No open browser-only API token gaps", asks_out.read_text(encoding="utf-8"))

            # Add an unresolved browser-only API gap -> --strict must return 1
            manifest_path.write_text(
                json.dumps([
                    {
                        "name": "needs-token-svc",
                        "access_class": "browser_only_api_available",
                        "proposed_token_scope": "read:status",
                    }
                ]),
                encoding="utf-8",
            )
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = asa.main(["--manifest", str(manifest_path), "--json", "--strict"])
            self.assertEqual(rc2, 1)

    def test_pure_stdlib_and_layer_rule_compliance(self) -> None:
        src = (_REPO_ROOT / "scripts" / "audit_service_access.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], stdlib)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertIn(node.module.split(".")[0], stdlib)


if __name__ == "__main__":
    unittest.main()
