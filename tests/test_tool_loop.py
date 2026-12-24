"""QUEUE S tool-loop mechanics tests (CPU-only, stub transport).

These prove the loop machinery -- budgeter, compactor, caps, trace,
terminal accounting -- with a scripted model. Live pricing is the
held-out exam rotation, not this file.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.tool_loop import (
    TOOL_DEFINITIONS,
    ToolLoopConfig,
    ToolLoopRunner,
    estimate_tokens,
)


def _call(name, args):
    return {"function": {"name": name, "arguments": args}}


def _scripted(turns):
    """chat_fn returning one scripted assistant message per turn."""
    state = {"i": 0}

    def chat(messages, tools, settings):
        i = state["i"]
        state["i"] += 1
        if i < len(turns):
            return turns[i]
        return {"content": "", "tool_calls": [_call("give_up", {"reason": "script end"})]}

    return chat


class ToolLoopMechanicsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text("# spec\nbuild the thing\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            chat_fn=_scripted(turns),
            trace_path=self.root / "trace.jsonl",
            **kw,
        )

    def test_full_mechanics_submit(self):
        turns = [
            {"content": "", "tool_calls": [_call("read_files", {"paths": ["SPEC.md"]})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py",
                "content": "def thing():\n    return 42\n",
            })]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_thing.py",
                "content": (
                    "import unittest\n"
                    "from freetalon.thing import thing\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_thing(self):\n"
                    "        self.assertEqual(thing(), 42)\n"
                ),
            })]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_thing -v"],
            })]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {"summary": "done"})]},
        ]
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        result = self._runner(turns).run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(result.turns_used, 5)
        s = result.summary
        self.assertEqual(s["first_write_turn"], 2)
        self.assertEqual(s["test_executions"], 1)
        self.assertEqual(s["invented_module_count"], 0)
        self.assertLessEqual(s["peak_request_tokens"], 20_000)
        self.assertEqual(s["tool_histogram"]["write_file"], 2)
        trace = [json.loads(line) for line in (self.root / "trace.jsonl").read_text().splitlines()]
        events = [e["event"] for e in trace]
        self.assertIn("run_start", events)
        self.assertIn("run_end", events)
        self.assertEqual(events.count("tool_call"), 5)

    def test_give_up_and_no_tool_error(self):
        result = self._runner([
            {"content": "", "tool_calls": [_call("give_up", {"reason": "stuck"})]},
        ]).run()
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual(result.terminal_detail, "stuck")

        result = self._runner([{"content": "thinking aloud"}] * 3).run()
        self.assertEqual(result.model_terminal, "error")
        self.assertIn("no tool call", result.terminal_detail)

    def test_confinement_caps_and_denylist(self):
        runner = self._runner([])
        self.assertIn("escapes the worktree", runner._tool_write(
            {"path": "../evil.py", "content": "x = 1\n"}))
        self.assertIn("escapes the worktree", runner._tool_read(
            {"paths": ["/etc/passwd"]}))
        big = self.root / "big.txt"
        big.write_text("line\n" * 5000)
        out = runner._tool_read({"paths": ["big.txt"]})
        self.assertIn("truncated", out)
        self.assertLess(len(out.encode()), 10_000)
        out, codes = runner._tool_run({"commands": ["curl http://example.com"]})
        self.assertEqual(codes, [126])
        self.assertIn("denylist", out)
        out, codes = runner._tool_run(
            {"commands": ["python3 -c 'print(\"x\" * 50000)'"]})
        self.assertEqual(codes, [0])
        self.assertLessEqual(len(out.encode()), 6_144 + 200)

    def test_edit_fuzz_feedback_and_compile_check(self):
        target = self.root / "mod.py"
        target.write_text("def alpha():\n    return 1\n")
        runner = self._runner([])
        out = runner._tool_edit({
            "path": "mod.py",
            "old_text": "def alpha():\n    return 2",
            "new_text": "def alpha():\n    return 3",
        })
        self.assertIn("Nearest match", out)
        out = runner._tool_write({"path": "bad.py", "content": "def broken(:\n"})
        self.assertIn("SYNTAX ERROR", out)

    def test_invented_module_event_recorded(self):
        turns = [
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest freetalon.nope_xyz"],
            })]},
            {"content": "", "tool_calls": [_call("give_up", {"reason": "saw it"})]},
        ]
        result = self._runner(turns).run()
        self.assertEqual(result.summary["invented_module_count"], 1)
        self.assertEqual(
            result.summary["invented_module_events"][0]["module"],
            "freetalon.nope_xyz",
        )

    def test_budgeter_compacts_and_preserves_goal_and_files(self):
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        runner._files_written["freetalon/thing.py"] = {
            "sha256": "a" * 64, "compile": "ok", "bytes": 10,
        }
        for i in range(30):
            runner.messages.append({"role": "assistant", "content": "",
                                    "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            runner.messages.append({"role": "tool", "tool_name": "read_files",
                                    "content": "y" * 4_000})
            runner._activity.append(f"turn {i}: read_files -> 4000 bytes")
        self.assertGreater(
            estimate_tokens(runner.messages, TOOL_DEFINITIONS), 16_000)
        estimate = runner._budgeted_messages()
        self.assertIsNotNone(estimate)
        self.assertLessEqual(estimate, 20_000)
        self.assertGreaterEqual(runner.compaction_count, 1)
        joined = json.dumps(runner.messages)
        self.assertIn("Build the thing per SPEC.md", joined)
        self.assertIn("freetalon/thing.py", joined)

    def test_nudges_no_write_and_repetition(self):
        turns = [
            {"content": "", "tool_calls": [_call("search_codebase", {"pattern": "thing"})]}
        ] * 13 + [
            {"content": "", "tool_calls": [_call("give_up", {"reason": "nudged"})]},
        ]
        result = self._runner(turns).run()
        notes = " ".join(n["note"] for n in result.summary["nudges_fired"])
        self.assertIn("no file has been written", notes)
        self.assertIn("identical search_codebase call", notes)

    def test_turn_budget_terminal(self):
        turns = [
            {"content": "", "tool_calls": [_call("search_codebase", {"pattern": f"p{i}"})]}
            for i in range(10)
        ]
        result = self._runner(
            turns, config=ToolLoopConfig(max_turns=4)).run()
        self.assertEqual(result.model_terminal, "budget")
        self.assertEqual(result.turns_used, 4)


if __name__ == "__main__":
    unittest.main()
