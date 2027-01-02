"""Hermetic consistency tests for STATUS.md and PLAN.md reconciliation."""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATUS_PATH = REPO_ROOT / "STATUS.md"
PLAN_PATH = REPO_ROOT / "PLAN.md"

MAIN_PIN = "92ed21fb864382bab1c88180d50ce988fe198f81"

LANDED_PATHS = (
    "freetalon/api.py",
    "freetalon/orchestrator/judging",
    "freetalon/orchestrator/looping",
    "freetalon/orchestrator/planning",
    "freetalon/orchestrator/capability_metrics.py",
    "freetalon/recovery",
    "freetalon/screening/lane_thermal_guard.py",
    "freetalon/screening/launch_guards.py",
    "freetalon/fleet/ops_cli.py",
    "scripts/survival_proof_gate.py",
    "scripts/clean_install_gate.py",
    "scripts/fast_path_classifier.py",
    "scripts/audit_test_suite_cost.py",
    "scripts/gate_disk_headroom.py",
    "scripts/run_ci_test_shard.py",
    "scripts/screening_thermal.sh",
    "docs/test-suite-cost-audit.md",
)

SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


class TestDocsReconciliation(unittest.TestCase):
    def test_status_and_plan_exist_and_pin_92ed21fb(self) -> None:
        status_text = STATUS_PATH.read_text(encoding="utf-8")
        plan_text = PLAN_PATH.read_text(encoding="utf-8")

        self.assertIn(MAIN_PIN, status_text)
        self.assertIn(MAIN_PIN, plan_text)
        self.assertNotIn("Mainline (`origin/main`):** `a0cbfef", status_text)
        self.assertNotIn("Mainline (`origin/main`):** `980f18a", status_text)
        self.assertNotIn("Mainline (`origin/main`):** `2091df09", status_text)
        self.assertNotIn("verified `origin/main` at\n`a0cbfef", plan_text)
        self.assertNotIn("verified `origin/main` at\n`980f18a", plan_text)
        self.assertNotIn("verified `origin/main` at\n`2091df09", plan_text)
        self.assertNotIn("queued in PR #52", plan_text)
        self.assertNotIn("Batch merge-train drain (PRs `#37`–`#75`)", status_text)
        self.assertNotIn("remaining 15-PR tail drain", status_text)
        self.assertNotIn("queued in fast-path PR #73", status_text)
        self.assertNotIn("queued test-suite cost auditor (PR #71)", status_text)
        self.assertNotIn("PAT MIGRATION OPEN", status_text)
        self.assertNotIn("PAT MIGRATION OPEN", plan_text)

    def test_landed_paths_cited_in_docs_exist_on_disk(self) -> None:
        status_text = STATUS_PATH.read_text(encoding="utf-8")
        plan_text = PLAN_PATH.read_text(encoding="utf-8")
        combined = status_text + "\n" + plan_text

        for rel in LANDED_PATHS:
            target = REPO_ROOT / rel
            self.assertTrue(target.exists(), f"Expected landed path to exist: {rel}")
            self.assertIn(rel, combined, f"Expected landed path to be documented: {rel}")

    def test_honesty_standard_keeps_unproven_live_criteria_distinguished(self) -> None:
        status_text = STATUS_PATH.read_text(encoding="utf-8")
        plan_text = PLAN_PATH.read_text(encoding="utf-8")

        self.assertIn("UNMET", status_text)
        self.assertIn("LIVE RE-PROOF OPEN", status_text)
        self.assertIn("LIVE RUN OPEN", status_text)
        self.assertIn("UNMET", plan_text)
        self.assertIn("LANDED IN CODE", plan_text)

    def test_modularization_sequence_marks_t001_through_t005_landed(self) -> None:
        plan_text = PLAN_PATH.read_text(encoding="utf-8")
        for token in ("T-001", "T-003", "T-004", "T-005", "90cc349", "e44f6b1"):
            self.assertIn(token, plan_text)
        self.assertNotIn("PR #25 open on `dev/ledger-T-004`", plan_text)
        self.assertNotIn("`planning/` map queued next", plan_text)

    def test_docs_contain_no_secrets(self) -> None:
        for path in (STATUS_PATH, PLAN_PATH):
            text = path.read_text(encoding="utf-8")
            for pat in SECRET_PATTERNS:
                self.assertIsNone(pat.search(text), f"Secret-like match in {path.name}")


if __name__ == "__main__":
    unittest.main()