"""Hermetic unit tests for freetalon.layer_boundary (INTAKE #22)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.layer_boundary import (
    ComponentClass,
    audit_repository,
    classify_path,
    main,
    scan_python_imports,
)


class TestLayerBoundaryClassifier(unittest.TestCase):
    def test_counterexample_classifications(self) -> None:
        cases = [
            ("freetalon/orchestrator/loop.py", ComponentClass.PRODUCT_CORE),
            ("freetalon/orchestrator/planning/entry.py", ComponentClass.PRODUCT_CORE),
            ("freetalon/fleet/cluster_config.py", ComponentClass.PRODUCT_CORE),
            ("freetalon/pairing/node_console.py", ComponentClass.PRODUCT_CORE),
            ("freetalon/recovery/product_gates.py", ComponentClass.PRODUCT_CORE),
            ("freetalon/installpath/server.py", ComponentClass.PRODUCT_CORE),
            # Counterexamples that live inside freetalon/ but are NOT product_core
            ("freetalon/orchestrator/finance.py", ComponentClass.ADAPTER),
            ("freetalon/orchestrator/ecu.py", ComponentClass.ADAPTER),
            ("freetalon/content/generator.py", ComponentClass.ADAPTER),
            ("freetalon/screening/thermal.py", ComponentClass.OPERATOR_TOOLING),
            ("freetalon/orchestrator/calibration/runner.py", ComponentClass.EXPERIMENT),
            # Scripts split cleanly between operator_tooling and experiment
            ("scripts/clean_install_gate.py", ComponentClass.OPERATOR_TOOLING),
            ("scripts/survival_proof_gate.py", ComponentClass.OPERATOR_TOOLING),
            ("scripts/benchmark_hive.py", ComponentClass.EXPERIMENT),
            ("scripts/fleet_exam_toolloop.py", ComponentClass.EXPERIMENT),
        ]
        for rel_path, expected in cases:
            res = classify_path(rel_path)
            self.assertEqual(res.component_class, expected, msg=f"path={rel_path}")
            self.assertTrue(res.rationale)
            self.assertIsNotNone(res.matched_pattern)

    def test_disposition_rule_quarantines_unknown_module(self) -> None:
        res = classify_path("freetalon/mystery_unreviewed.py")
        self.assertEqual(res.component_class, ComponentClass.UNCLASSIFIED)
        self.assertIsNone(res.matched_pattern)
        self.assertIn("disposition", res.rationale.lower())

    def test_path_normalization(self) -> None:
        a = classify_path("./freetalon//orchestrator/finance.py")
        b = classify_path("freetalon\\orchestrator\\finance.py")
        self.assertEqual(a.component_class, ComponentClass.ADAPTER)
        self.assertEqual(b.component_class, ComponentClass.ADAPTER)


class TestLayerImportLeakScanner(unittest.TestCase):
    def test_product_core_importing_product_core_passes(self) -> None:
        src = (
            "import json\n"
            "from freetalon.orchestrator import models\n"
            "from freetalon.recovery.product_gates import run_all_gates\n"
            "from . import dag\n"
        )
        violations = scan_python_imports(src, "freetalon/orchestrator/loop.py")
        self.assertEqual(violations, [])

    def test_product_core_importing_adapter_tooling_or_experiment_fails(self) -> None:
        src = (
            "from freetalon.content import generator\n"
            "import freetalon.screening.thermal\n"
            "from . import finance\n"
            "from .calibration import runner\n"
        )
        violations = scan_python_imports(src, "freetalon/orchestrator/executor.py")
        kinds_targets = {(v.kind, v.target) for v in violations}
        self.assertIn(("cross_layer_import", "freetalon.content"), kinds_targets)
        self.assertIn(("cross_layer_import", "freetalon.screening.thermal"), kinds_targets)
        self.assertIn(("cross_layer_import", "freetalon.orchestrator.finance"), kinds_targets)
        self.assertIn(("cross_layer_import", "freetalon.orchestrator.calibration"), kinds_targets)

    def test_product_core_importing_tenant_term_fails(self) -> None:
        src = (
            "import price_pull\n"
            "from robinhood_client import api\n"
            "import seeker7_local_ops\n"
        )
        violations = scan_python_imports(src, "freetalon/hive.py")
        self.assertEqual(len(violations), 3)
        self.assertTrue(all(v.kind == "tenant_term_import" for v in violations))

    def test_adapter_and_tooling_may_import_product_core(self) -> None:
        src = (
            "from freetalon.orchestrator import gates\n"
            "import price_pull\n"
        )
        self.assertEqual(scan_python_imports(src, "freetalon/orchestrator/finance.py"), [])
        self.assertEqual(scan_python_imports(src, "scripts/clean_install_gate.py"), [])

    def test_syntax_error_is_reported_cleanly(self) -> None:
        violations = scan_python_imports("def broken(:\n", "freetalon/cli.py")
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0].kind, "syntax_error")
        self.assertEqual(violations[0].line, 1)


class TestRepositoryAuditAndCLI(unittest.TestCase):
    def _write(self, root: Path, rel: str, content: str) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    def test_clean_repo_audit_and_cli_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "freetalon/__init__.py", "")
            self._write(root, "freetalon/cli.py", "from freetalon.orchestrator import dag\n")
            self._write(root, "freetalon/orchestrator/dag.py", "import json\n")
            self._write(root, "freetalon/orchestrator/finance.py", "from freetalon.orchestrator import dag\n")
            self._write(root, "scripts/clean_install_gate.py", "from freetalon import cli\n")

            report = audit_repository(root, strict_unclassified=True)
            self.assertTrue(report.passed)
            self.assertEqual(report.files_scanned, 5)
            self.assertEqual(report.class_counts["product_core"], 3)
            self.assertEqual(report.class_counts["adapter"], 1)
            self.assertEqual(report.class_counts["operator_tooling"], 1)
            self.assertIn("PASS", report.to_markdown())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["audit", "--root", str(root), "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["violation_count"], 0)

    def test_strict_audit_fails_on_unclassified_and_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "freetalon/unreviewed_module.py", "x = 1\n")
            self._write(root, "freetalon/api.py", "import freetalon.content.generator\n")

            report = audit_repository(root, strict_unclassified=True)
            self.assertFalse(report.passed)
            kinds = {v.kind for v in report.violations}
            self.assertEqual(kinds, {"unclassified_component", "cross_layer_import"})
            self.assertIn("FAIL", report.to_markdown())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["audit", "--root", str(root)])
            self.assertEqual(rc, 1)
            self.assertIn("LAYER_AUDIT=FAIL", buf.getvalue())

            # --no-strict still catches the cross_layer_import
            report_relaxed = audit_repository(root, strict_unclassified=False)
            self.assertFalse(report_relaxed.passed)
            self.assertEqual([v.kind for v in report_relaxed.violations], ["cross_layer_import"])

    def test_cli_classify_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["classify", "--json", "freetalon/orchestrator/ecu.py", "freetalon/unknown.py"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data[0]["component_class"], "adapter")
        self.assertEqual(data[1]["component_class"], "unclassified")


if __name__ == "__main__":
    unittest.main()
