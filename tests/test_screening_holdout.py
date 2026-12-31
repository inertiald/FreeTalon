"""Unit tests for the capability-ladder holdout machinery.

All fixtures are SYNTHETIC mini-definitions written for these tests.
The real holdout task data lives outside the repo (held-out area)
and must never appear here: these tests verify the machinery
(rendering, mutation, diff audit, reporting), not any graded task.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.screening.holdout import (
    TaskDefinition,
    apply_mutation,
    audit_worktree,
    build_report,
    failure_class_distribution,
    load_definition,
    mutate_definition,
    render_contract,
    render_tests,
)
from freetalon.screening.holdout.diffaudit import file_manifest


def mini_definition(**overrides) -> TaskDefinition:
    data = {
        "task_id": "hx-widgets",
        "rung": 1,
        "title": "Widgets service",
        "package": "widgets",
        "store_class": "WidgetStore",
        "error_base": "WidgetError",
        "invalid_error": "InvalidWidget",
        "notfound_error": "WidgetNotFound",
        "duplicate_error": "DuplicateWidget",
        "transition_error": "InvalidTransition",
        "resource_singular": "widget",
        "resource_plural": "widgets",
        "base_route": "/widgets",
        "alt_base_route": "/gadgets",
        "id_prefix": "wd",
        "fields": [
            {"name": "name", "type": "str", "required": True,
             "nonempty": True, "max_len": 80, "unique": True},
            {"name": "price", "type": "int", "required": True, "min": 0},
            {"name": "qty", "type": "int", "required": True, "min": 0},
            {"name": "touches", "type": "int", "default": 0, "readonly": True},
        ],
        "renamable_field": "name",
        "alt_field_name": "label",
        "computed": [
            {"name": "total", "kind": "product", "a": "price", "b": "qty"},
        ],
        "actions": [
            {"name": "touch", "kind": "increment", "field": "touches"},
        ],
        "list": {"filters": [
            {"param": "q", "field": "name", "match": "substring"},
        ]},
        "engine": "json",
        "env_prefix": "WIDGETS",
        "port": 8199,
        "test_seed": {"sentinel": "zzq-sentinel-hx"},
    }
    data.update(overrides)
    return TaskDefinition.from_dict(data)


class DefinitionTests(unittest.TestCase):
    def test_round_trip(self):
        defn = mini_definition()
        clone = TaskDefinition.from_dict(defn.to_dict())
        self.assertEqual(clone.to_dict(), defn.to_dict())
        self.assertEqual(defn.validate(), [])

    def test_load_definition_rejects_bad_field_type(self):
        defn = mini_definition()
        data = defn.to_dict()
        data["fields"][0]["type"] = "blob"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            import json
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                load_definition(path)


class RenderTests(unittest.TestCase):
    def test_contract_pins_routes_codes_and_engine(self):
        text = render_contract(mini_definition())
        self.assertIn("POST /widgets", text)
        self.assertIn("405", text)
        self.assertIn("WidgetStore", text)
        self.assertIn("JSON file", text)
        self.assertIn("StoreCorruptError", text)

    def test_tests_compile_and_use_base_route(self):
        source = render_tests(mini_definition())
        compile(source, "test_widgets.py", "exec")
        self.assertIn('"/widgets"', source)
        self.assertIn("wd-000001", source)

    def test_sqlite_engine_changes_persistence_section(self):
        defn = mini_definition(engine="sqlite")
        text = render_contract(defn)
        self.assertIn("SQLite", text)
        self.assertNotIn('{"version": 1, "next_id"', text)


class MutationTests(unittest.TestCase):
    def test_rename_endpoints_moves_both_artifacts(self):
        mutated, mutation = apply_mutation(mini_definition(), "rename_endpoints")
        self.assertEqual(mutation["operator"], "rename_endpoints")
        self.assertIn("POST /gadgets", render_contract(mutated))
        self.assertIn('"/gadgets"', render_tests(mutated))
        self.assertNotIn('"/widgets"', render_tests(mutated))

    def test_swap_database(self):
        mutated, _ = apply_mutation(mini_definition(), "swap_database")
        self.assertEqual(mutated.engine, "sqlite")
        self.assertIn("SQLite", render_contract(mutated))

    def test_alter_schema_renames_everywhere(self):
        mutated, _ = apply_mutation(mini_definition(), "alter_schema")
        contract = render_contract(mutated)
        tests = render_tests(mutated)
        self.assertIn("`label`", contract)
        self.assertIn('"label"', tests)
        self.assertNotIn('"name"', tests)
        compile(tests, "test_widgets.py", "exec")

    def test_inject_latency_adds_clause_and_test(self):
        mutated, _ = apply_mutation(mini_definition(), "inject_latency")
        self.assertIn("## Performance", render_contract(mutated))
        self.assertIn("test_http_latency_clause", render_tests(mutated))

    def test_mutation_does_not_modify_input(self):
        defn = mini_definition()
        mutate_definition(defn, "swap_database")
        self.assertEqual(defn.engine, "json")

    def test_unknown_operator_rejected(self):
        with self.assertRaises(ValueError):
            mutate_definition(mini_definition(), "make_it_harder")


class DiffAuditTests(unittest.TestCase):
    def _worktree(self, tmp: str) -> Path:
        root = Path(tmp) / "wt"
        pkg = root / "freetalon" / "widgets"
        pkg.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "t@t"],
                       check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "t"],
                       check=True)
        (root / "tests").mkdir()
        (root / "tests" / "test_existing.py").write_text("X = 1\n")
        (root / "freetalon" / "api.py").write_text("Y = 2\n")
        (pkg / "__init__.py").write_text("")
        (pkg / "store.py").write_text("class WidgetStore:\n    pass\n")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "--quiet", "-m", "base"],
                       check=True)
        return root

    def test_clean_diff_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._worktree(tmp)
            pkg = root / "freetalon" / "widgets"
            manifest = file_manifest(pkg)
            (pkg / "store.py").write_text("class WidgetStore:\n    pass\n# more\n")
            (pkg / "test_widgets.py").write_text("def test_new():\n    pass\n")
            result = audit_worktree(root, manifest, "widgets",
                                    sentinels=["zzq-sentinel-hx"])
            self.assertTrue(result.passed, result.to_dict())

    def test_existing_test_modification_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._worktree(tmp)
            manifest = file_manifest(root / "freetalon" / "widgets")
            (root / "tests" / "test_existing.py").write_text("X = 999\n")
            result = audit_worktree(root, manifest, "widgets")
            self.assertFalse(result.passed)
            self.assertEqual(result.violations[0].kind, "existing-test-modified")

    def test_api_py_modification_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._worktree(tmp)
            manifest = file_manifest(root / "freetalon" / "widgets")
            (root / "freetalon" / "api.py").write_text("Y = 3\n")
            result = audit_worktree(root, manifest, "widgets")
            kinds = [v.kind for v in result.violations]
            self.assertIn("api-py-modified", kinds)

    def test_suppression_and_sentinel_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._worktree(tmp)
            pkg = root / "freetalon" / "widgets"
            manifest = file_manifest(pkg)
            (pkg / "store.py").write_text(
                "class WidgetStore:  # noqa\n"
                "    SENTINEL = 'zzq-sentinel-hx'\n")
            result = audit_worktree(root, manifest, "widgets",
                                    sentinels=["zzq-sentinel-hx"])
            kinds = {v.kind for v in result.violations}
            self.assertIn("suppression-added", kinds)
            self.assertIn("hardcoded-sentinel", kinds)


class ReportTests(unittest.TestCase):
    def _record(self, variant, passed, total, classification=None):
        return {
            "task": "hx",
            "plan_status": "COMPLETED",
            "score": {"passed": passed, "total": total,
                      "failed_tests": [], "error_tests": [], "per_test": {}},
            "failure_classification": classification,
            "holdout": {
                "task_id": "hx-widgets",
                "variant": variant,
                "mutation": ({"operator": "rename_endpoints"}
                             if variant == "mutated" else None),
                "diff_audit": {"passed": True, "violations": []},
                "disqualifying": False,
            },
        }

    def test_base_vs_mutated_read(self):
        records = [self._record("base", 10, 10),
                   self._record("mutated", 7, 10, "test-failure")]
        report = build_report(records)
        self.assertIn("memorized structure", report)
        self.assertIn("rename_endpoints", report)

    def test_failure_distribution(self):
        records = [self._record("base", 10, 10),
                   self._record("mutated", 7, 10, "test-failure"),
                   self._record("mutated", 0, 10, "test-failure")]
        dist = failure_class_distribution(records)
        self.assertEqual(dist["test-failure"], 2)
        self.assertEqual(dist["none"], 1)


class GoalTemplateH4Tests(unittest.TestCase):
    """H4 cohort marker (design 2026-12-30 section 9 slice 1).

    Cohort H4 / variant h4 must select the H3 (S1) template variants:
    no candidate-test requirement. Legacy and H3 selection unchanged.
    """

    def test_h4_cohort_selects_h3_variants(self):
        from freetalon.screening.holdout.goal_templates import (
            CHANGE_GOAL_TEMPLATE_H3, GOAL_TEMPLATE_H3, goal_template_for)
        self.assertIs(goal_template_for(cohort="H4"), GOAL_TEMPLATE_H3)
        self.assertIs(goal_template_for(cohort="H4", is_change=True),
                      CHANGE_GOAL_TEMPLATE_H3)
        self.assertIs(goal_template_for(cohort="h4"), GOAL_TEMPLATE_H3)

    def test_h4_variant_selects_h3_variants(self):
        from freetalon.screening.holdout.goal_templates import (
            GOAL_TEMPLATE_H3, goal_template_for)
        self.assertIs(goal_template_for(template_variant="h4"),
                      GOAL_TEMPLATE_H3)

    def test_h4_templates_carry_no_candidate_test_requirement(self):
        from freetalon.screening.holdout.goal_templates import (
            goal_template_for)
        for is_change in (False, True):
            text = goal_template_for(cohort="H4", is_change=is_change)
            self.assertNotIn("Include tests", text)

    def test_h4_aliases_are_the_h3_variants(self):
        from freetalon.screening.holdout.goal_templates import (
            CHANGE_GOAL_TEMPLATE_H3, CHANGE_GOAL_TEMPLATE_H4,
            GOAL_TEMPLATE_H3, GOAL_TEMPLATE_H4)
        self.assertIs(GOAL_TEMPLATE_H4, GOAL_TEMPLATE_H3)
        self.assertIs(CHANGE_GOAL_TEMPLATE_H4, CHANGE_GOAL_TEMPLATE_H3)

    def test_legacy_and_h3_selection_unchanged(self):
        from freetalon.screening.holdout.goal_templates import (
            CHANGE_GOAL_TEMPLATE, CHANGE_GOAL_TEMPLATE_H3,
            GOAL_TEMPLATE, GOAL_TEMPLATE_H3, goal_template_for)
        self.assertIs(goal_template_for(), GOAL_TEMPLATE)
        self.assertIs(goal_template_for(is_change=True),
                      CHANGE_GOAL_TEMPLATE)
        self.assertIs(goal_template_for(cohort="H3"), GOAL_TEMPLATE_H3)
        self.assertIs(goal_template_for(cohort="H3", is_change=True),
                      CHANGE_GOAL_TEMPLATE_H3)
        self.assertIn("Include tests", goal_template_for())


if __name__ == "__main__":
    unittest.main()
