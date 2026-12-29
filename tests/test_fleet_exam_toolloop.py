"""QUEUE V Slice E2: node-runnable tool-loop exam payload.

Unit/stub-level proof only -- no live pool, no GPU, no exam draw
against a real model. The pool transport is a scripted stub chat_fn
(the same seam test_tool_loop.py uses) and _post_chat_json is mocked
where the header bridge is exercised. A temp git repo stands in for
the node's own FreeTalon checkout: prepare_worktree must clone THAT
repo at the named HEAD and never consult CLONE_SOURCE / seeker7
paths.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fleet_exam_toolloop as exam
from freetalon.orchestrator import tool_loop


def _call(name, args):
    return {"function": {"name": name, "arguments": args}}


class _ScriptedChat:
    def __init__(self, turns):
        self.turns = turns
        self.i = 0
        self.settings_seen = []

    def __call__(self, messages, tools, settings):
        self.settings_seen.append(settings)
        if self.i < len(self.turns):
            turn = self.turns[self.i]
            self.i += 1
            return turn
        return {"content": "", "tool_calls": [
            _call("submit_and_exit", {"summary": "stub modules written"})]}


def _make_checkout(root: Path) -> str:
    """A minimal stand-in for a node's own FreeTalon checkout."""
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


class PoolBaseValidationTest(unittest.TestCase):
    def test_proxy_base_accepted(self):
        self.assertEqual(
            exam.validate_pool_base("http://10.50.0.1:8801/pool/", {}),
            "http://10.50.0.1:8801/pool",
        )

    def test_ollama_port_refused_by_name(self):
        with self.assertRaises(exam.ExamRefusal) as ctx:
            exam.validate_pool_base("http://127.0.0.1:11434", {})
        self.assertIn("EXAM-REFUSED", str(ctx.exception))
        self.assertIn("Ollama-shaped", str(ctx.exception))

    def test_ollama_api_path_refused(self):
        with self.assertRaises(exam.ExamRefusal):
            exam.validate_pool_base("http://node:9999/api", {})

    def test_ollama_backend_env_refused(self):
        with self.assertRaises(exam.ExamRefusal) as ctx:
            exam.validate_pool_base(
                "http://10.50.0.1:8801/pool",
                {"FREETALON_LLM_BACKEND": "ollama"},
            )
        self.assertIn("backend=ollama", str(ctx.exception))

    def test_openai_backend_env_accepted(self):
        self.assertEqual(
            exam.validate_pool_base(
                "http://10.50.0.1:8801/pool",
                {"FREETALON_LLM_BACKEND": "openai_compatible"},
            ),
            "http://10.50.0.1:8801/pool",
        )

    def test_garbage_base_refused(self):
        with self.assertRaises(exam.ExamRefusal):
            exam.validate_pool_base("not-a-url", {})


class PoolSettingsTest(unittest.TestCase):
    def test_pool_profile_settings(self):
        settings = exam.build_pool_settings(
            "http://10.50.0.1:8801/pool", "bms2-s22", "tok", {})
        self.assertEqual(settings.backend, "openai_compatible")
        self.assertEqual(settings.base_url, "http://10.50.0.1:8801/pool")
        self.assertEqual(settings.model, "bms2-s22")
        self.assertEqual(settings.num_ctx, exam.POOL_NUM_CTX)
        self.assertEqual(settings.timeout_seconds, 900.0)

    def test_timeout_env_inherited(self):
        settings = exam.build_pool_settings(
            "http://10.50.0.1:8801/pool", "m", None,
            {"FREETALON_LLM_TIMEOUT_SECONDS": "3600"})
        self.assertEqual(settings.timeout_seconds, 3600.0)


class TokenHeaderBridgeTest(unittest.TestCase):
    def test_pool_request_gains_jobs_token_header(self):
        seen = {}

        def fake_post(url, payload, *, timeout_seconds, headers=None, **kw):
            seen.update(url=url, headers=headers)
            return {"choices": []}

        with mock.patch.object(tool_loop, "_post_chat_json", fake_post):
            restore = exam.install_pool_token_header(
                "http://10.50.0.1:8801/pool", "sekret")
            try:
                tool_loop._post_chat_json(
                    "http://10.50.0.1:8801/pool/v1/chat/completions", {},
                    timeout_seconds=5, headers={"Authorization": "Bearer x"})
            finally:
                restore()
        self.assertEqual(seen["headers"]["X-Jobs-Token"], "sekret")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer x")

    def test_non_pool_request_untouched_and_restore(self):
        seen = {}

        def fake_post(url, payload, *, timeout_seconds, headers=None, **kw):
            seen.update(headers=headers)
            return {}

        original = tool_loop._post_chat_json
        with mock.patch.object(tool_loop, "_post_chat_json", fake_post):
            restore = exam.install_pool_token_header(
                "http://10.50.0.1:8801/pool", "sekret")
            tool_loop._post_chat_json(
                "http://example.invalid/v1/chat/completions", {},
                timeout_seconds=5, headers={})
            self.assertNotIn("X-Jobs-Token", seen["headers"])
            restore()
            self.assertIs(tool_loop._post_chat_json, fake_post)
        self.assertIs(tool_loop._post_chat_json, original)


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.head = _make_checkout(self.root)
        self.contract = self.root / "CONTRACT-C.md"
        self.contract.write_text("# contract c\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_worktree_from_own_checkout_at_head(self):
        wt = exam.prepare_worktree(
            "c", self.head, 7, self.root / "checkout",
            self.root / "worktrees", self.contract)
        self.assertTrue((wt / "freetalon" / "logstream"
                         / "CONTRACT.md").exists())
        out = subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, self.head)

    def test_unknown_head_refused_by_name(self):
        with self.assertRaises(exam.ExamRefusal) as ctx:
            exam.prepare_worktree(
                "c", "deadbeef" * 5, 7, self.root / "checkout",
                self.root / "worktrees", self.contract)
        self.assertIn("EXAM-REFUSED", str(ctx.exception))


class RunExamStubTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.head = _make_checkout(self.root)
        self.contract = self.root / "CONTRACT-C.md"
        self.contract.write_text(
            "# contract c\nLogStreamStore in store.py, make_server "
            "in server.py.\n")
        self.tests_dir = self.root / "tests_c"
        self.tests_dir.mkdir()
        (self.tests_dir / "test_logstream.py").write_text(
            "import unittest\n"
            "from freetalon.logstream.store import LogStreamStore\n"
            "from freetalon.logstream.server import make_server\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_store_exists(self):\n"
            "        self.assertIsNotNone(LogStreamStore())\n"
            "    def test_server_factory_exists(self):\n"
            "        self.assertTrue(callable(make_server))\n"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_end_to_end_stub_record_shape(self):
        turns = [
            {"content": "", "tool_calls": [_call("read_files", {
                "paths": ["freetalon/logstream/CONTRACT.md"]})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/store.py",
                "content": "class LogStreamStore:\n    pass\n"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/server.py",
                "content": "def make_server(*a, **k):\n    return None\n"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_logstream_stub.py",
                "content": (
                    "import unittest\n"
                    "from freetalon.logstream.store import LogStreamStore\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_store(self):\n"
                    "        self.assertIsNotNone(LogStreamStore())\n")})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": [
                    "python3 -m unittest tests.test_logstream_stub -v"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": "stub modules written"})]},
        ]
        chat = _ScriptedChat(turns)
        out = self.root / "outputs" / "exam-result.json"
        record = exam.run_exam(
            head=self.head, run_index=158, task="c",
            pool_base="http://10.50.0.1:8801/pool",
            contract_file=self.contract, tests_dir=self.tests_dir,
            token="sekret", repo_root=self.root / "checkout",
            work_root=self.root / "job", out_path=out,
            chat_fn=chat, environ={},
        )
        # Exact exam shape keys.
        for key in ("task", "head", "run_index", "plan_status",
                    "score", "tool_loop"):
            self.assertIn(key, record)
        self.assertEqual(record["task"], "c")
        self.assertEqual(record["head"], self.head)
        self.assertEqual(record["run_index"], 158)
        self.assertEqual(record["plan_status"], "submit")
        self.assertEqual(record["score"]["total"], 2)
        self.assertEqual(record["score"]["passed"], 2)
        self.assertEqual(record["score"]["failed_tests"], [])
        self.assertEqual(record["score"]["error_tests"], [])
        self.assertEqual(set(record["score"]["per_test"].values()), {"pass"})
        self.assertIn("model_terminal", record["tool_loop"])
        self.assertEqual(record["transport"], "openai_compatible")
        self.assertTrue(record["token_present"])
        # The stub transport saw pool-profile settings, never Ollama.
        settings = chat.settings_seen[0]
        self.assertEqual(settings.backend, "openai_compatible")
        self.assertEqual(settings.base_url, "http://10.50.0.1:8801/pool")
        self.assertEqual(settings.num_ctx, exam.POOL_NUM_CTX)
        # The record on disk is the same record (ONE result record).
        on_disk = json.loads(out.read_text())
        self.assertEqual(on_disk["plan_status"], "submit")
        self.assertEqual(on_disk["run_index"], 158)
        # The token value itself is nowhere in the record.
        self.assertNotIn("sekret", json.dumps(record))

    def test_ollama_pool_base_refused_before_any_work(self):
        with self.assertRaises(exam.ExamRefusal):
            exam.run_exam(
                head=self.head, run_index=158, task="c",
                pool_base="http://127.0.0.1:11434",
                contract_file=self.contract,
                repo_root=self.root / "checkout",
                work_root=self.root / "job",
                chat_fn=_ScriptedChat([]), environ={},
            )
        self.assertFalse((self.root / "job").exists())


if __name__ == "__main__":
    unittest.main()
