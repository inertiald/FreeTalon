"""E5 follow-on slice 1: scorer legibility + INCONCLUSIVE labelling.

Pins two behaviours in scripts/fleet_exam_toolloop.py:
(a) a draw ending in a transport error with zero files written and
    zero test executions is recorded INCONCLUSIVE (plan_status and
    score), never as a synthetic 0/1 score, with the transport error
    preserved verbatim;
(b) a unittest loader _FailedTest outcome records the underlying
    import error text in the score record, not a bare synthetic name.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fleet_exam_toolloop as exam

TRANSPORT_DETAIL = (
    "transport error: LLM request failed with HTTP 502: "
    "POOL-PROXY-UPSTREAM-ERROR timed out\n"
)


def _make_checkout(root: Path) -> str:
    repo = root / "checkout"
    (repo / "freetalon" / "logstream").mkdir(parents=True)
    (repo / "freetalon" / "__init__.py").write_text("")
    (repo / "freetalon" / "logstream" / "__init__.py").write_text("")

    def git(*argv):
        subprocess.run(["git", "-C", str(repo), *argv], check=True,
                       capture_output=True, text=True)

    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    git("config", "user.email", "exam@test")
    git("config", "user.name", "exam")
    git("add", "-A")
    git("commit", "--quiet", "-m", "base")
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


class _FakeResult:
    def __init__(self, summary):
        self.summary = summary
        self.model_terminal = summary["model_terminal"]
        self.terminal_detail = summary["terminal_detail"]


def _fake_factory(summary):
    class _Runner:
        def __init__(self, *a, **kw):
            pass

        def run(self):
            return _FakeResult(summary)

    return _Runner


def _summary(**over):
    base = {
        "model_terminal": "error",
        "terminal_detail": TRANSPORT_DETAIL,
        "turns_used": 2,
        "files_written": {},
        "test_executions": 0,
    }
    base.update(over)
    return base


class LoaderLegibilityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.tests_dir = self.root / "tests_c"
        self.tests_dir.mkdir()
        (self.tests_dir / "test_logstream.py").write_text(
            "import unittest\n"
            "from freetalon.logstream.store import LogStreamStore\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertIsNotNone(LogStreamStore)\n"
        )
        self.worktree = self.root / "wt"
        self.worktree.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_failed_test_records_import_error_text(self):
        score = exam._score_in_process(self.worktree, self.tests_dir)
        self.assertEqual(score["total"], 1)
        self.assertEqual(score["passed"], 0)
        self.assertEqual(
            score["error_tests"],
            ["unittest.loader._FailedTest.test_logstream"],
        )
        # (b) the underlying import error is legible in the record.
        detail = score.get("error_detail") or ""
        self.assertIn("ModuleNotFoundError", detail)
        self.assertIn("freetalon.logstream.store", detail)
        per = score.get("error_details") or {}
        self.assertIn("unittest.loader._FailedTest.test_logstream", per)
        self.assertIn("ModuleNotFoundError", per[
            "unittest.loader._FailedTest.test_logstream"])

    def test_clean_score_has_no_error_detail(self):
        ok_dir = self.root / "tests_ok"
        ok_dir.mkdir()
        (ok_dir / "test_ok.py").write_text(
            "import unittest\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertTrue(True)\n"
        )
        score = exam._score_in_process(self.worktree, ok_dir)
        self.assertEqual(score["total"], 1)
        self.assertEqual(score["passed"], 1)
        self.assertFalse(score.get("error_detail"))
        self.assertEqual(score.get("error_details"), {})


class InconclusiveLabellingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.head = _make_checkout(self.root)
        self.contract = self.root / "CONTRACT-C.md"
        self.contract.write_text("# contract c\n")
        self.tests_dir = self.root / "tests_c"
        self.tests_dir.mkdir()
        (self.tests_dir / "test_logstream.py").write_text(
            "import unittest\n"
            "from freetalon.logstream.store import LogStreamStore\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertIsNotNone(LogStreamStore)\n"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, summary):
        return exam.run_exam(
            head=self.head, run_index=200, task="c",
            pool_base="http://10.50.0.1:8801/pool",
            contract_file=self.contract, tests_dir=self.tests_dir,
            token=None, repo_root=self.root / "checkout",
            work_root=self.root / "job",
            runner_factory=_fake_factory(summary), environ={},
        )

    def test_transport_writeless_draw_is_inconclusive(self):
        record = self._run(_summary())
        self.assertEqual(record["plan_status"], "INCONCLUSIVE")
        self.assertFalse(record["scored"])
        self.assertEqual(record["score"]["total"], 0)
        self.assertEqual(record["score"]["passed"], 0)
        self.assertEqual(record["score"]["per_test"], {})
        self.assertEqual(record["score"]["error_tests"], [])
        # Transport error preserved verbatim.
        self.assertEqual(record["transport_error"], TRANSPORT_DETAIL)
        self.assertEqual(record["score"]["error_detail"], TRANSPORT_DETAIL)

    def test_written_draw_is_not_inconclusive(self):
        record = self._run(_summary(
            files_written={"freetalon/logstream/store.py": {}}))
        self.assertEqual(record["plan_status"], "error")
        self.assertTrue(record["scored"])
        self.assertEqual(record["score"]["total"], 1)

    def test_transport_draw_with_test_executions_is_not_inconclusive(self):
        record = self._run(_summary(test_executions=3))
        self.assertEqual(record["plan_status"], "error")
        self.assertTrue(record["scored"])

    def test_non_transport_error_writeless_is_not_inconclusive(self):
        record = self._run(_summary(
            terminal_detail="some other terminal failure"))
        self.assertEqual(record["plan_status"], "error")
        self.assertTrue(record["scored"])


if __name__ == "__main__":
    unittest.main()
