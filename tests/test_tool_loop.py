"""QUEUE S tool-loop mechanics tests (CPU-only, stub transport).

These prove the loop machinery -- budgeter, compactor, caps, trace,
terminal accounting -- with a scripted model. Live pricing is the
held-out exam rotation, not this file.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import tool_loop
from freetalon.orchestrator.intake import LLMSettings, LLMTimeoutError
from freetalon.orchestrator.tool_loop import (
    CONVERSION_TOOLS,
    REPO_INDEX_MAX_CHARS,
    RESTRICTED_TOOL_DEFINITIONS,
    SYSTEM_PROMPT,
    TOOL_DEFINITIONS,
    ToolLoopConfig,
    ToolLoopRunner,
    _call_signature,
    _classify_transport_error,
    estimate_tokens,
)


def _call(name, args):
    return {"function": {"name": name, "arguments": args}}


def _scripted(turns):
    """chat_fn returning one scripted assistant message per turn."""
    state = {"i": 0}

    def chat(messages, tools, settings):
        chat.calls.append({
            "messages": copy.deepcopy(messages),
            "tools": [tool["function"]["name"] for tool in tools],
            "settings": settings,
        })
        i = state["i"]
        state["i"] += 1
        if i < len(turns):
            return turns[i]
        return {"content": "", "tool_calls": [_call("give_up", {"reason": "script end"})]}

    chat.calls = []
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
        chat_fn = kw.pop("chat_fn", None) or _scripted(turns)
        return ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            chat_fn=chat_fn,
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

    def test_opening_repo_map_is_compact_and_goal_aware(self):
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (package / "CONTRACT.md").write_text("# contract\n")
        for i in range(30):
            module = self.root / "freetalon" / f"irrelevant_{i}.py"
            module.write_text(f"def irrelevant_symbol_{i}():\n    pass\n")
        (self.root / "IRRELEVANT.md").write_text("# irrelevant\n")
        runner = self._runner([])
        runner.goal = (
            "Implement freetalon/logstream/store.py per "
            "freetalon/logstream/CONTRACT.md. Do not modify freetalon/api.py."
        )
        opening = runner._opening_messages()[1]["content"]
        repo_map = opening.split("Compact repo map (look at real files with tools):\n", 1)[1]
        self.assertLessEqual(len(repo_map), REPO_INDEX_MAX_CHARS)
        self.assertIn("freetalon/logstream/store.py (not present)", repo_map)
        self.assertIn("freetalon/logstream/CONTRACT.md (present)", repo_map)
        self.assertIn("freetalon/api.py (not present)", repo_map)
        self.assertNotIn("irrelevant_symbol", repo_map)
        self.assertNotIn("IRRELEVANT.md", repo_map)

    def test_cumulative_read_budget_fails_soft(self):
        (self.root / "a.txt").write_text("a" * 4_000)
        (self.root / "b.txt").write_text("b" * 4_000)
        runner = self._runner(
            [], config=ToolLoopConfig(read_run_max_bytes=3_000))
        first = runner._tool_read({"paths": ["a.txt"]})
        self.assertIn("cumulative read budget", first)
        self.assertIn("search_codebase", first)
        self.assertLessEqual(runner._read_bytes_total, 3_000)
        used = runner._read_bytes_total
        second = runner._tool_read({"paths": ["b.txt"]})
        self.assertIn("cumulative read budget", second)
        self.assertIn("write/test", second)
        self.assertEqual(runner._read_bytes_total, used)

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

    def test_class_qualified_unittest_target_not_invented(self):
        # Run 62's stamp counted class-qualified targets in an
        # existing test module as invented modules.
        self._thing_and_test()
        runner = self._runner([])
        self.assertTrue(runner._module_exists("tests.test_thing.T"))
        self.assertTrue(
            runner._module_exists("tests.test_thing.T.test_ok"))
        self.assertFalse(runner._module_exists("tests.nope_xyz.T"))
        turns = [
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": [
                    "python3 -m unittest tests.test_thing.T.test_ok"],
            })]},
            {"content": "", "tool_calls": [_call("give_up", {"reason": "saw it"})]},
        ]
        result = self._runner(turns).run()
        self.assertEqual(result.summary["invented_module_count"], 0)

    def test_budgeter_compacts_and_preserves_goal_and_files(self):
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        runner._files_written["freetalon/thing.py"] = {
            "sha256": "a" * 64, "compile": "ok", "bytes": 10,
        }
        for i in range(30):
            runner.messages.append({"role": "assistant", "content": "",
                                    "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            # Distinct contents per turn: byte-identical results
            # are the stale class B5 prunes before folding, and
            # this test prices the fold itself.
            runner.messages.append({"role": "tool", "tool_name": "read_files",
                                    "content": "y" * 4_000 + f" {i}"})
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

    def _runner_trace_outside(self, turns, **kw):
        # The trace must live outside the searched worktree (as it
        # does in exam runs): inside, each search would match the
        # trace's own recorded args and no two results would ever
        # be identical.
        return ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            chat_fn=_scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def test_nudges_no_write_and_repetition(self):
        turns = [
            {"content": "", "tool_calls": [_call("search_codebase", {"pattern": "thing"})]}
        ] * 13 + [
            {"content": "", "tool_calls": [_call("give_up", {"reason": "nudged"})]},
        ]
        result = self._runner_trace_outside(turns).run()
        s = result.summary
        notes = " ".join(n["note"] for n in s["nudges_fired"])
        self.assertIn("no file has been written", notes)
        self.assertIn("next tool call must be write_file or edit_file", notes)
        self.assertIn("final write nudge", notes)
        write_nudge_turns = [
            n["turn"] for n in s["nudges_fired"]
            if "no file has been written" in n["note"]
            or "still no file has been written" in n["note"]
        ]
        self.assertEqual(write_nudge_turns, [8, 12])
        # Round A steal #3: the identical-call advisory nudge is
        # gone -- the repeat is refused outright. Three executions
        # build the identical-result streak, the next three calls
        # are repeat_call refusals (the third latches escalation),
        # and the remaining searches hit the restriction backstop.
        self.assertNotIn("identical search_codebase call", notes)
        self.assertEqual(
            [r["kind"] for r in s["refusals"]],
            ["repeat_call"] * 3 + ["refusal_escalation"] * 7)
        self.assertEqual(result.model_terminal, "give_up")

    def test_repeat_run_refused_until_write(self):
        # Run 52 issued one identical grep 39 times (turns 22-60).
        grep = {"commands": ["grep -rln test_thing tests/ || true"]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", grep)]},
            {"content": "", "tool_calls": [_call("run_commands", grep)]},
            {"content": "", "tool_calls": [_call("run_commands", grep)]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            {"content": "", "tool_calls": [_call("run_commands", grep)]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        # Both repeats refused; the post-edit re-run executed.
        self.assertEqual(s["refusal_count"], 2)
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["repeat_run", "repeat_run"])
        self.assertEqual(s["edit_file_uses"], 1)
        # A grep mentioning a test file is not a test execution.
        self.assertEqual(s["test_executions"], 0)
        trace = [json.loads(line) for line in
                 (self.root / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(
            [e["kind"] for e in trace if e["event"] == "refusal"],
            ["repeat_run", "repeat_run"])

    def test_streak_nudge_and_exploration_refusal(self):
        # Run 50 drifted ~26 turns through sed/grep after its last
        # write. Streak nudge at 3, exploration refusal at 5 (test
        # config); test commands still run; an edit re-opens things.
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "test_thing.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_ok(self):\n        self.assertTrue(True)\n")
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
        ] + [
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": [f"echo explore{i}"]})]}
            for i in range(5)
        ] + [
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_thing"]})]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["echo explore-again"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner(turns, config=ToolLoopConfig(
            streak_nudge_turns=3, streak_refuse_turns=5,
            endgame_turn=10_000)).run()
        s = result.summary
        notes = " ".join(n["note"] for n in s["nudges_fired"])
        self.assertIn("turns since your last edit", notes)
        self.assertIn("freetalon/thing.py", notes)
        # Turns 2-5 explore (streak 1-4), turn 6 streak 5 refused;
        # the test run at turn 7 executed; post-edit echo executed.
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["exploration"])
        self.assertEqual(s["test_executions"], 1)
        self.assertEqual(s["max_no_write_streak"], 6)
        self.assertEqual(result.model_terminal, "submit")

    def test_endgame_refusal_and_nudge(self):
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["echo a"]})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["echo b"]})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["echo c"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "partial"})]},
        ]
        result = self._runner(turns, config=ToolLoopConfig(
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=4)).run()
        s = result.summary
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["exploration"])
        notes = " ".join(n["note"] for n in s["nudges_fired"])
        self.assertIn("endgame", notes)
        self.assertIn("partial checks", notes)
        self.assertEqual(result.model_terminal, "submit")
        self.assertIn("grading tests are not in this worktree",
                      SYSTEM_PROMPT)

    def _thing_and_test(self):
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "tests" / "test_thing.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_ok(self):\n        self.assertTrue(True)\n")

    def test_test_streak_cap_refuses_until_edit(self):
        # Run 57: 15 test executions in one no-write streak, no
        # submit. Cap at 3 (test config); an edit re-arms.
        self._thing_and_test()
        run = lambda tail: {"content": "", "tool_calls": [_call(
            "run_commands", {"commands": [
                f"python3 -m unittest tests.test_thing 2>&1 | tail -{tail}"]})]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            run(3), run(4), run(5),
            run(6),  # 4th test execution in the streak: refused
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            run(3),  # re-armed by the edit
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner(turns, config=ToolLoopConfig(
            test_streak_cap=3, test_plateau_repeats=10_000,
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000)).run()
        s = result.summary
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["test_streak"])
        self.assertEqual(s["test_executions"], 4)
        self.assertEqual(s["max_tests_since_write"], 3)
        self.assertEqual(result.model_terminal, "submit")

    def test_test_plateau_refusal(self):
        # Run 54: byte-identical test results turns 50-60 via flag
        # variants. Three identical results refuse the next test
        # command until an edit; command text is excluded from the
        # comparison so variants still plateau. Round B note: the
        # variants below are distinct CORE commands (different
        # path spellings of one deterministic test script) --
        # suffix-shaped variants of a single core command now
        # belong to the normalized-signature repeat_call refusal
        # (B3), and the plateau is the cross-command shape.
        self._thing_and_test()
        (self.root / "tests" / "test_thing.py").write_text(
            "print('OK')\n")
        run = lambda cmd: {"content": "", "tool_calls": [_call(
            "run_commands", {"commands": [cmd]})]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            run("python3 tests/test_thing.py"),
            run("python3 ./tests/test_thing.py"),
            run("python3 tests/../tests/test_thing.py"),
            run("python3 tests//test_thing.py"),  # plateau: refused
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            run("python3 tests/test_thing.py"),
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner(turns, config=ToolLoopConfig(
            test_streak_cap=10_000, test_plateau_repeats=3,
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000)).run()
        s = result.summary
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["test_plateau"])
        self.assertEqual(s["test_executions"], 4)
        self.assertEqual(result.model_terminal, "submit")

    def test_harness_interpreter_on_path_and_wire_prompt(self):
        # Rotation 54-57 runs burned turns discovering system
        # python3 lacks project dependencies. Commands inherit the
        # harness interpreter via PATH.
        import sys
        runner = self._runner([])
        out, codes = runner._tool_run({"commands": [
            "python3 -c 'import sys; print(sys.executable)'"]})
        self.assertEqual(codes, [0])
        self.assertIn(str(Path(sys.executable).resolve().parent), out)
        self.assertIn("literal format", SYSTEM_PROMPT)
        self.assertIn("project interpreter", SYSTEM_PROMPT)

    def test_refusal_escalation_and_refused_hash_recorded(self):
        # Run 61 re-issued one identical refused command turns
        # 26-60 into 35 refusals: the refused call never entered
        # the repeat tracker. Now it does (second identical call
        # is repeat_run), and after 3 refusals since the last
        # successful write only write/edit/submit/give_up are
        # offered. Run 65 then burned 39 refusals when those were
        # merely the only tools accepted after the fact.
        self._thing_and_test()
        run = lambda tail: {"content": "", "tool_calls": [_call(
            "run_commands", {"commands": [
                f"python3 -m unittest tests.test_thing 2>&1 | tail -{tail}"]})]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            run(3),   # executes; test-streak cap (1) now spent
            run(4),   # refused test_streak; hash recorded
            run(4),   # identical refused call: repeat_run
            run(5),   # third refusal: escalation latches
            {"content": "", "tool_calls": [_call(
                "read_files", {"paths": ["SPEC.md"]})]},  # escalated
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            run(3),   # re-armed by the edit
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        chat = _scripted(turns)
        result = self._runner(turns, chat_fn=chat, config=ToolLoopConfig(
            test_streak_cap=1, test_plateau_repeats=10_000,
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000)).run()
        s = result.summary
        self.assertEqual(
            [r["kind"] for r in s["refusals"]],
            ["test_streak", "repeat_run", "test_streak",
             "refusal_escalation"])
        self.assertEqual(s["max_consecutive_refusals"], 4)
        self.assertEqual(s["refusal_escalations"], 1)
        self.assertFalse(s["refusal_escalation_active"])
        self.assertEqual(s["tool_restriction_turns"], [6, 7])
        self.assertEqual(s["tool_restriction_turn_count"], 2)
        full_tools = [tool["function"]["name"]
                      for tool in TOOL_DEFINITIONS]
        self.assertEqual(
            [call["tools"] for call in chat.calls],
            [full_tools] * 5
            + [list(CONVERSION_TOOLS)] * 2
            + [full_tools] * 2,
        )
        self.assertGreaterEqual(s["refused_call_hash_count"], 3)
        self.assertEqual(s["test_executions"], 2)
        self.assertEqual(result.model_terminal, "submit")
        trace = [json.loads(line) for line in
                 (self.root / "trace.jsonl").read_text().splitlines()]
        self.assertIn("refusal_escalation",
                      [e["event"] for e in trace])
        restricted = [e for e in trace
                      if e["event"] == "model_turn"
                      and e["tool_restriction_active"]]
        self.assertEqual([e["turn"] for e in restricted], [6, 7])
        self.assertTrue(all(
            e["offered_tools"] == list(CONVERSION_TOOLS)
            for e in restricted
        ))

    def test_ollama_payload_carries_restricted_tools(self):
        # The transport seam must pass the per-request tool list
        # through to the Ollama payload unchanged; otherwise the
        # restriction would exist only in runner state.
        runner = self._runner([])
        runner._preflight_done = True
        response = {"message": {"content": "", "tool_calls": []}}
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=response
        ) as post:
            runner._ollama_chat(
                [{"role": "user", "content": "act"}],
                RESTRICTED_TOOL_DEFINITIONS,
                runner.settings,
            )
        payload = post.call_args.args[1]
        self.assertEqual(
            [tool["function"]["name"] for tool in payload["tools"]],
            list(CONVERSION_TOOLS),
        )

    def test_work_destroying_git_denylist(self):
        # Run 61's refused command began `git stash -u`; executed,
        # it would have stashed the model's own work.
        for command in (
            "git stash -u -q && python3 -m unittest tests.test_thing",
            "git stash list && git stash pop",
            "git checkout -- freetalon/thing.py",
            "git restore freetalon/thing.py",
            "git reset --hard HEAD",
            "git clean -fd",
        ):
            runner = self._runner([])
            out, codes = runner._tool_run({"commands": [command]})
            self.assertEqual(codes, [126], command)
            self.assertIn("denylist", out)
            self.assertEqual(
                [r["kind"] for r in runner.refusals], ["denylist"])
        # Runs 62/64 were refused for read-only stash inspection.
        for command in ("git stash list", "git stash show"):
            runner = self._runner([])
            out, codes = runner._tool_run({"commands": [command]})
            self.assertNotEqual(codes, [126], command)
            self.assertNotIn("denylist", out)
            self.assertEqual(runner.refusals, [])

    def test_run_timeout_kills_process_group(self):
        # Rotation 58-61 discover timeouts orphaned grandchildren.
        runner = self._runner([], config=ToolLoopConfig(
            run_command_timeout=0.2))
        out, codes = runner._tool_run({"commands": [
            "(sleep 0.7; touch orphan-marker) & sleep 5"]})
        self.assertEqual(codes, [124])
        self.assertIn("process group killed", out)
        time.sleep(1.0)
        self.assertFalse((self.root / "orphan-marker").exists())

    def test_submit_gate_holds_first_submit_once(self):
        (self.root / "SPEC.md").write_text(
            "# spec\n"
            "POST /ingest/text accepts a text/plain request body.\n"
            "The response status is 201 with a JSON payload.\n"
            '  "id": 1\n')
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "confirmed"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        # Round B (B6b): the submit detail is machinery-prefixed
        # with the executed test verdict line; the model's own
        # summary follows it verbatim.
        self.assertIn("confirmed", result.terminal_detail)
        self.assertIn("[machinery test verdict:", result.terminal_detail)
        self.assertEqual(result.turns_used, 4)
        self.assertTrue(s["submit_gate_fired"])
        self.assertEqual(s["submit_gate_turn"], 2)
        self.assertGreaterEqual(s["submit_gate_excerpt_lines"], 2)
        trace = [json.loads(line) for line in
                 (self.root / "trace.jsonl").read_text().splitlines()]
        self.assertIn("submit_gate", [e["event"] for e in trace])

    def test_submit_gate_never_holds_last_turn(self):
        (self.root / "SPEC.md").write_text(
            "# spec\nPOST /ingest/text, text/plain, status 201.\n")
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner(
            turns, config=ToolLoopConfig(max_turns=2)).run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertFalse(result.summary["submit_gate_fired"])

    def test_transport_http500_retried_once(self):
        # Run 59 died at turn 46 on a serving-layer HTTP 500; run
        # 64 proved a byte-identical retry at temperature 0.0
        # reproduces it. The retry must perturb the request.
        calls = []

        def flaky(messages, tools, settings):
            calls.append({
                "messages": copy.deepcopy(messages),
                "tools": [tool["function"]["name"] for tool in tools],
                "temperature": settings.temperature,
            })
            if len(calls) == 1:
                raise RuntimeError(
                    "LLM request failed with HTTP 500: invalid tool call")
            return {"content": "", "tool_calls": [
                _call("submit_and_exit", {"summary": "recovered"})]}

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=flaky,
            trace_path=self.root / "trace.jsonl")
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(len(result.summary["transport_retries"]), 1)
        retry = result.summary["transport_retries"][0]
        self.assertEqual(retry["perturbation"],
                         "machinery_note+temperature")
        self.assertEqual(retry["retry_temperature"], 0.2)
        self.assertEqual(calls[0]["temperature"], 0.0)
        self.assertEqual(calls[1]["temperature"], 0.2)
        self.assertNotEqual(calls[0]["messages"], calls[1]["messages"])
        self.assertIn("malformed tool call",
                      calls[1]["messages"][-1]["content"])

        def down(messages, tools, settings):
            raise RuntimeError("LLM request failed with HTTP 500: nope")

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=down,
            trace_path=self.root / "trace2.jsonl")
        result = runner.run()
        self.assertEqual(result.model_terminal, "error")
        self.assertEqual(len(result.summary["transport_retries"]), 1)

    def test_malformed_tool_arguments_never_execute(self):
        # Round A steal #1 (Cline parseToolInput): malformed JSON
        # arguments are never executed -- the parse error itself
        # becomes the tool result. The old code silently
        # substituted {} and ran the tool anyway.
        turns = [
            {"content": "", "tool_calls": [
                {"function": {"name": "write_file", "arguments":
                    '{"path": "freetalon/thing.py", "content": "x = '}}]},
            {"content": "", "tool_calls": [
                {"function": {"name": "write_file", "arguments":
                    '["not", "an", "object"]'}}]},
            {"content": "", "tool_calls": [
                {"function": {"arguments": {"path": "x"}}}]},
            {"content": "", "tool_calls": [
                {"function": {"name": "write_file", "arguments":
                    '{"path": "freetalon/thing.py", '
                    '"content": "x = 1"}'}}]},
            {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual(s["malformed_tool_call_count"], 3)
        self.assertEqual(
            [m["reason"] for m in s["malformed_tool_calls"]],
            ["invalid_arguments", "invalid_arguments", "missing_name"])
        tool_results = [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
        ]
        self.assertIn("invalid JSON arguments", tool_results[0])
        self.assertIn("NOT executed", tool_results[0])
        self.assertIn("must be a JSON object", tool_results[1])
        self.assertIn("did not name a tool", tool_results[2])
        # The one valid call (arguments as a JSON string) executed.
        self.assertTrue((self.root / "freetalon" / "thing.py").exists())
        trace = [json.loads(line) for line in
                 (self.root / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(
            [e["event"] for e in trace].count("malformed_tool_call"), 3)

    def test_unified_failure_counter_feeds_escalation(self):
        # Round A steal #2 (Cline MistakeTracker): one consecutive
        # counter over every failure class feeds the escalation
        # latch, so alternating failure shapes cannot evade it.
        # Refusal threshold is set out of reach to isolate the
        # failure path.
        (self.root / "mod.py").write_text("x = 1\n")
        turns = [
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "mod.py", "old_text": "not there",
                "new_text": "y = 2"})]},                      # failure 1
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["exit 3"]})]},                   # failure 2
            {"content": "", "tool_calls": [
                {"function": {"name": "write_file", "arguments":
                    '{"path": '}}]},                          # failure 3
            {"content": "", "tool_calls": [_call("search_codebase", {
                "pattern": "thing"})]},                       # latched
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        chat = _scripted(turns)
        result = self._runner(turns, chat_fn=chat, config=ToolLoopConfig(
            failure_escalation_threshold=3,
            refusal_escalation_threshold=10_000,
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000, test_streak_cap=10_000,
            test_plateau_repeats=10_000)).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(s["refusal_escalations"], 1)
        self.assertEqual(s["max_consecutive_failures"], 4)
        self.assertEqual(s["consecutive_failures"], 0)
        self.assertFalse(s["refusal_escalation_active"])
        self.assertEqual(
            [r["kind"] for r in s["refusals"]], ["refusal_escalation"])
        full_tools = [t["function"]["name"] for t in TOOL_DEFINITIONS]
        self.assertEqual(
            [call["tools"] for call in chat.calls],
            [full_tools] * 3
            + [list(CONVERSION_TOOLS)] * 2
            + [full_tools],
        )
        trace = [json.loads(line) for line in
                 (self.root / "trace.jsonl").read_text().splitlines()]
        latch = [e for e in trace if e["event"] == "refusal_escalation"]
        self.assertEqual(len(latch), 1)
        self.assertEqual(latch[0]["source"], "failures")

    def test_signature_repeat_refused_across_tools(self):
        # Round A steal #3 (Cline loop-detection scope, OpenCode
        # granularity): per-signature identical-result streaks
        # over ALL tools, counted across interleaved calls; only
        # a differing result for the same signature resets one.
        search_a = {"content": "", "tool_calls": [
            _call("search_codebase", {"pattern": "thing"})]}
        search_b = {"content": "", "tool_calls": [
            _call("search_codebase", {"pattern": "spec"})]}
        turns = [
            search_a, search_b, search_a, search_b,
            search_a, search_b,
            search_a,  # streak 3 already recorded: refused
            search_b,  # streak 3 already recorded: refused
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        result = self._runner_trace_outside(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(
            [r["kind"] for r in s["refusals"]],
            ["repeat_call", "repeat_call"])
        # Two search signatures plus the write's.
        self.assertEqual(s["signature_tracked_count"], 3)
        # A differing result resets only its own signature.
        runner = self._runner([])
        sig = _call_signature("read_files", {"paths": ["x"]})
        for _ in range(3):
            runner._record_signature_result(sig, "same")
        self.assertEqual(runner._signature_streak(sig), 3)
        runner._record_signature_result(sig, "different")
        self.assertEqual(runner._signature_streak(sig), 1)

    def test_edit_and_write_results_carry_diff(self):
        # Round A steal #4 (Cline editor createLineDiff): the
        # result of an edit / overwrite carries a bounded line
        # diff so the change is self-verifying.
        runner = self._runner([])
        out = runner._tool_write(
            {"path": "mod.py", "content": "def alpha():\n    return 1\n"})
        self.assertNotIn("diff of the overwrite", out)
        out = runner._tool_edit({
            "path": "mod.py", "old_text": "return 1",
            "new_text": "return 2"})
        self.assertIn("diff of the change:", out)
        self.assertIn("-    return 1", out)
        self.assertIn("+    return 2", out)
        out = runner._tool_write(
            {"path": "mod.py", "content": "def alpha():\n    return 3\n"})
        self.assertIn("diff of the overwrite:", out)
        self.assertIn("+    return 3", out)
        out = runner._tool_write(
            {"path": "mod.py", "content": "def alpha():\n    return 3\n"})
        self.assertNotIn("diff of the overwrite", out)

    def test_token_estimator_calibration(self):
        # Round A steal #5 (Cline compaction.ts): the estimator is
        # corrected by the server's actual previous count --
        # floored at 1 (never loosens), capped at the config max.
        import math
        runner = self._runner([])
        messages = runner._opening_messages()
        raw = estimate_tokens(messages, TOOL_DEFINITIONS)
        self.assertEqual(
            runner._estimate_tokens(messages, TOOL_DEFINITIONS), raw)
        runner._calibrate_token_estimate(3_000, 1_000)
        self.assertEqual(runner._token_calibration_factor, 3.0)
        self.assertEqual(
            runner._estimate_tokens(messages, TOOL_DEFINITIONS),
            math.ceil(raw * 3.0))
        runner._calibrate_token_estimate(10**9, 100)
        self.assertEqual(runner._token_calibration_factor, 4.0)
        runner._calibrate_token_estimate(500, 1_000)
        self.assertEqual(runner._token_calibration_factor, 1.0)
        # The calibration is stamped on the run summary.
        runner2 = self._runner([
            {"content": "", "tool_calls": [
                _call("give_up", {"reason": "x"})]}])
        runner2._calibrate_token_estimate(3_000, 1_000)
        s = runner2.run().summary
        self.assertEqual(s["token_calibration_factor"], 3.0)
        self.assertEqual(s["token_calibration_samples"], 1)
        self.assertEqual(s["last_actual_input_tokens"], 3_000)

    def test_overflow_recovery_compacts_and_retries(self):
        # Round A steal #6 (Cline's overflow path): a provider
        # overflow forces a hard compaction and one retry, only
        # if the request verifiably shrank.
        for name in ("big1.txt", "big2.txt", "big3.txt"):
            (self.root / name).write_text("line\n" * 1_500)
        reads = [
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": [name]})]}
            for name in ("big1.txt", "big2.txt", "big3.txt")
        ]
        state = {"i": 0}

        def chat(messages, tools, settings):
            i = state["i"]
            state["i"] += 1
            if i < 3:
                return reads[i]
            if i == 3:
                raise RuntimeError(
                    "LLM request failed with HTTP 400: the request "
                    "exceeds the available context size, try "
                    "increasing it")
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "recovered"})]}

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=chat,
            trace_path=self.root / "trace.jsonl")
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual(s["overflow_recovery_count"], 1)
        self.assertTrue(s["overflow_recoveries"][0]["shrank"])
        self.assertGreaterEqual(s["compaction_count"], 1)

        # No shrink available (opening messages only): terminal.
        def down(messages, tools, settings):
            raise RuntimeError(
                "LLM request failed with HTTP 400: the request "
                "exceeds the available context size")

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=down,
            trace_path=self.root / "trace2.jsonl")
        result = runner.run()
        self.assertEqual(result.model_terminal, "error")
        self.assertIn("transport error", result.terminal_detail)
        self.assertEqual(result.summary["overflow_recovery_count"], 1)
        self.assertFalse(
            result.summary["overflow_recoveries"][0]["shrank"])

    def test_truncation_recovery_via_done_reason(self):
        # Round A steal #7 (Cline
        # recoverFromIncompleteMaxTokensTurn): a turn ending
        # done_reason=length with no usable call is recovered with
        # a conciseness nudge, not counted toward the no-tool
        # death; the streak is bounded and resets on a tool call.
        holder = {}
        state = {"i": 0}
        script = [
            {"content": "partial prose, cut off"},
            {"content": "partial prose, cut off"},
            {"content": "", "tool_calls": [
                _call("give_up", {"reason": "recovered"})]},
        ]

        def chat(messages, tools, settings):
            i = state["i"]
            state["i"] += 1
            holder["runner"]._last_done_reason = (
                "length" if i < 2 else "stop")
            return script[min(i, len(script) - 1)]

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=chat,
            trace_path=self.root / "trace.jsonl")
        holder["runner"] = runner
        result = runner.run()
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual(result.summary["truncation_recoveries"], 2)

        # Streak exhausted: further truncated turns count toward
        # the ordinary no-tool death (3 more turns).
        holder2 = {}
        state2 = {"i": 0}

        def chat2(messages, tools, settings):
            state2["i"] += 1
            holder2["runner"]._last_done_reason = "length"
            return {"content": "partial prose, cut off"}

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=chat2,
            trace_path=self.root / "trace2.jsonl")
        holder2["runner"] = runner
        result = runner.run()
        self.assertEqual(result.model_terminal, "error")
        self.assertIn("no tool call", result.terminal_detail)
        self.assertEqual(result.summary["truncation_recoveries"], 3)
        self.assertEqual(result.turns_used, 6)

    def test_submit_refused_after_failed_tool_same_turn(self):
        # Round A steal #8 (Roo didToolFailInCurrentTurn):
        # completion is refused when a tool already failed on the
        # same turn; a clean later turn submits normally.
        turns = [
            {"content": "", "tool_calls": [
                _call("run_commands", {"commands": ["exit 3"]}),
                _call("submit_and_exit", {"summary": "too early"}),
            ]},
            {"content": "", "tool_calls": [
                _call("submit_and_exit", {"summary": "verified now"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(
            [r["kind"] for r in s["refusals"]], ["submit_after_failure"])
        self.assertEqual(result.model_terminal, "submit")
        # Round B (B6b): machinery verdict prefix precedes the
        # model's summary (here: no task-scoped test ran at all).
        self.assertIn("verified now", result.terminal_detail)
        self.assertIn("no task-scoped test execution",
                      result.terminal_detail)
        self.assertEqual(result.turns_used, 2)

    def test_transport_error_classification(self):
        # Round A steal #9: retries are classified, not matched
        # against the literal string "HTTP 500".
        cases = [
            ("LLM request failed with HTTP 500: x", "server"),
            ("LLM request failed with HTTP 503: x", "server"),
            ("LLM request failed with HTTP 429: x", "rate_limit"),
            ("LLM request failed with HTTP 401: x", "auth"),
            ("LLM request failed with HTTP 403: x", "auth"),
            ("LLM request failed with HTTP 400: bad request", "client"),
            ("LLM request failed with HTTP 400: the request "
             "exceeds the available context size", "overflow"),
            ("LLM request failed: Connection refused", "network"),
            ("something entirely different", "unknown"),
        ]
        for text, expected in cases:
            self.assertEqual(
                _classify_transport_error(RuntimeError(text)),
                expected, text)
        self.assertEqual(
            _classify_transport_error(LLMTimeoutError("boom")),
            "network")

        # A 503 now earns the same perturbed retry a 500 did.
        calls = {"i": 0}

        def flaky(messages, tools, settings):
            calls["i"] += 1
            if calls["i"] == 1:
                raise RuntimeError(
                    "LLM request failed with HTTP 503: unavailable")
            return {"content": "", "tool_calls": [
                _call("submit_and_exit", {"summary": "recovered"})]}

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=flaky,
            trace_path=self.root / "trace.jsonl")
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(len(result.summary["transport_retries"]), 1)
        self.assertEqual(
            result.summary["transport_retries"][0]["error_class"],
            "server")

        # Auth errors are never retried.
        def denied(messages, tools, settings):
            raise RuntimeError(
                "LLM request failed with HTTP 401: unauthorized")

        runner = ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"), chat_fn=denied,
            trace_path=self.root / "trace2.jsonl")
        result = runner.run()
        self.assertEqual(result.model_terminal, "error")
        self.assertEqual(result.summary["transport_retries"], [])

    def test_turn_budget_terminal(self):
        turns = [
            {"content": "", "tool_calls": [_call("search_codebase", {"pattern": f"p{i}"})]}
            for i in range(10)
        ]
        result = self._runner(
            turns, config=ToolLoopConfig(max_turns=4)).run()
        self.assertEqual(result.model_terminal, "budget")
        self.assertEqual(result.turns_used, 4)


class ToolLoopRoundBTest(unittest.TestCase):
    """Round B mechanics (diagnosis 2026-12-24, rotation 70-73).

    Each test is the fail-before/pass-after proof for one slice,
    scripted from the raw trace shape that indicted it. CPU-only,
    stub transport, like the mechanics class above.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text("# spec\nbuild the thing\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, goal="Build the thing per SPEC.md", **kw):
        # Trace outside the worktree (as in exam runs): inside, a
        # git stash (B2 baseline) or a search could meet it.
        return ToolLoopRunner(
            self.root, goal,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    # -- B1: restriction must survive cosmetic edits ----------------

    def test_cosmetic_edit_does_not_clear_escalation(self):
        # Run 72, turns 22-60: restriction turns 25/35/40/44/48/52/
        # 56/60 were each answered by a docstring-only edit to the
        # run's own test file; every edit cleared the latch, so the
        # refusal -> restriction -> cosmetic-edit cycle never
        # terminated. Pass-after: the docstring edit is stamped
        # cosmetic and the latch, counters, and restriction all
        # survive it; only the substantive edit clears them.
        test_cmd = {"commands": ["python3 -m unittest tests.test_thing"]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_thing.py",
                "content": (
                    '"""Thing contract tests.\n\n'
                    "Original note line.\n"
                    '"""\n'
                    "import unittest\n\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n")})]},
            {"content": "", "tool_calls": [_call("run_commands", test_cmd)]},
            {"content": "", "tool_calls": [_call("run_commands", test_cmd)]},
            {"content": "", "tool_calls": [_call("run_commands", test_cmd)]},
            {"content": "", "tool_calls": [_call("run_commands", test_cmd)]},
            # Restriction latched by the third refusal. The answer
            # run 72 gave eight times: a docstring-only edit.
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "tests/test_thing.py",
                "old_text": "Original note line.",
                "new_text": "Original note line, annotated."})]},
            {"content": "", "tool_calls": [_call("run_commands", test_cmd)]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        chat = _scripted(turns)
        result = self._runner(turns, chat_fn=chat, config=ToolLoopConfig(
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000)).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(s["cosmetic_edit_count"], 1)
        self.assertEqual(s["cosmetic_edits"][0]["path"],
                         "tests/test_thing.py")
        # The latch survived the cosmetic edit: turns 7, 8, 9 all
        # opened restricted, and the run under restriction was
        # refused as escalation with no fresh refusal ramp.
        self.assertEqual(s["tool_restriction_turns"], [7, 8, 9])
        self.assertEqual(
            [r["kind"] for r in s["refusals"]],
            ["repeat_run"] * 3 + ["refusal_escalation"])
        self.assertEqual(s["max_consecutive_refusals"], 4)
        self.assertFalse(s["refusal_escalation_active"])
        restricted = [list(CONVERSION_TOOLS)] * 3
        self.assertEqual(
            [call["tools"] for call in chat.calls[6:9]], restricted)

    def test_substantive_test_edit_clears_escalation(self):
        # B1 route 2: an edit to a TEST file whose diff changes a
        # real code line (not docstring/comment) is substantive
        # and clears the latch like any implementation edit.
        runner = self._runner([])
        target = self.root / "tests" / "test_thing.py"
        target.write_text(
            '"""Docs."""\nimport unittest\n\n\n'
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n")
        runner._tool_edit({
            "path": "tests/test_thing.py",
            "old_text": "self.assertTrue(True)",
            "new_text": "self.assertEqual(1, 1)",
        })
        # The edit above changed parsed code (docstrings aside);
        # assert the classifier agrees it is substantive (not
        # stamped cosmetic). A comment-ONLY change is cosmetic.
        self.assertEqual(runner.cosmetic_edits, [])
        runner._tool_edit({
            "path": "tests/test_thing.py",
            "old_text": "import unittest\n",
            "new_text": "import unittest  # comment only\n",
        })
        self.assertEqual(len(runner.cosmetic_edits), 1)

    # -- B2: verification-scope guard + baseline --------------------

    def test_full_suite_classification(self):
        f = tool_loop._is_full_suite_command
        self.assertTrue(f(
            "python3 -m unittest discover -s tests -p 'test_*.py' -v"))
        self.assertTrue(f("pytest tests/ -q -p no:cacheprovider"))
        self.assertTrue(f("python3 -m pytest tests/"))
        self.assertTrue(f("pytest"))
        self.assertFalse(f("python3 -m unittest tests.test_thing"))
        self.assertFalse(f("pytest tests/test_thing.py -q"))
        self.assertFalse(f(
            "python3 -m unittest discover -s tests "
            "-p 'test_thing*.py'"))
        self.assertFalse(f("echo hello"))

    def _git(self, *args):
        env = dict(os.environ,
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "-C", str(self.root), *args],
                       env=env, check=True, capture_output=True)

    def test_full_suite_guard_and_baseline(self):
        # Runs 70/72: one full-suite run surfaced pre-existing
        # failures in unrelated modules and the model spent the
        # rest of the budget re-running the whole suite. Pass-
        # after: at most one executed full-suite run per no-write
        # streak; the second is refused with the baseline offer;
        # accepting runs the machinery baseline (changes stashed)
        # and returns the named pre-existing failures; later
        # full-suite runs are refused citing it. Task-scoped runs
        # are never refused by this slice.
        (self.root / "tests" / "test_preexisting.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_broken(self):\n"
            "        self.assertTrue(False)\n")
        (self.root / "tests" / "test_thing.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n")
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "fixture")
        suite = {"commands": [
            "python3 -m unittest discover -s tests -p 'test_*.py'"]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_thing"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        with mock.patch.dict(os.environ, env):
            runner = self._runner(turns, config=ToolLoopConfig(
                streak_nudge_turns=10_000, streak_refuse_turns=10_000,
                endgame_turn=10_000, test_streak_cap=10_000,
                test_plateau_repeats=10_000))
            result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(s["full_suite_run_count"], 1)
        self.assertEqual(
            [r["kind"] for r in s["refusals"]],
            ["full_suite", "full_suite"])
        self.assertEqual(len(s["baseline_comparisons"]), 1)
        baseline = s["baseline_comparisons"][0]
        self.assertTrue(baseline["available"])
        self.assertTrue(any(
            "test_preexisting" in name or "test_broken" in name
            for name in baseline["preexisting_failures"]))
        tool_results = [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
        ]
        self.assertIn("baseline", tool_results[2])
        self.assertIn("pre-date your changes", tool_results[3])
        self.assertIn("test_broken", tool_results[3])
        # The stash was popped: the run's own file is back.
        self.assertTrue((self.root / "freetalon" / "thing.py").exists())

    # -- B3: signature counts the goal, not the byte shape ----------

    def test_run_command_signature_normalization(self):
        sig = lambda cmds: _call_signature(
            "run_commands", {"commands": cmds})
        core = ("python3 -m unittest tests.test_anchor_retry "
                "tests.test_backlog_160 tests.test_backlog_164")
        base = sig([core])
        self.assertEqual(base, sig([core + " 2>&1 | tail -8"]))
        self.assertEqual(base, sig([core + " > /tmp/suite_out.txt"]))
        self.assertEqual(base, sig([core + " 2>&1 | grep FAIL"]))
        self.assertEqual(base, sig([core + "; grep -n FAIL /tmp/suite_out.txt"]))
        self.assertNotEqual(base, sig([
            "python3 -m unittest tests.test_other"]))
        # Other tools keep byte-exact signatures.
        self.assertNotEqual(
            _call_signature("read_files", {"paths": ["a"]}),
            _call_signature("read_files", {"paths": ["b"]}))

    def test_signature_streak_merges_suffix_variants(self):
        # Run 72 turns 22-36: the same core command mutated across
        # output-shaping suffixes; each mutation was a fresh
        # signature with a fresh streak, so the repeat refusal
        # only built on the final byte-identical variant (turn
        # 37). Pass-after: the variants share one normalized
        # signature and one identical-result streak; the fourth
        # variant is refused before executing.
        (self.root / "f.txt").write_text("alpha\nbeta\ngamma\n")
        cmd = lambda suffix: {"content": "", "tool_calls": [_call(
            "run_commands", {"commands": [
                f"grep -c a f.txt {suffix}"]})]}
        turns = [
            cmd("| tail -1"), cmd("| tail -3"), cmd("| head -5"),
            cmd("| tail -2"),  # streak 3 already: refused
            {"content": "", "tool_calls": [_call("give_up",
                                                  {"reason": "saw it"})]},
        ]
        result = self._runner(turns, config=ToolLoopConfig(
            streak_nudge_turns=10_000, streak_refuse_turns=10_000,
            endgame_turn=10_000)).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["repeat_call"])
        self.assertEqual(s["signature_tracked_count"], 1)

    # -- B4: submit-gate deadline + verification contract -----------

    def _wire_spec(self):
        (self.root / "SPEC.md").write_text(
            "# spec\n"
            "POST /ingest/text accepts a text/plain request body.\n"
            "The response status is 201 with a JSON payload.\n"
            '  "id": 1\n')

    def test_submit_gate_deadline_window(self):
        # Run 73: first submit at turn 59 of 60; the gate fired
        # and the one remaining turn went to a re-read -- budget
        # death. A gate inside the deadline window (fewer than 5
        # turns left) is functionally a refusal. Pass-after: the
        # submit is terminal as-is.
        self._wire_spec()
        turns = [
            {"content": "", "tool_calls": [
                _call("search_codebase", {"pattern": f"p{i}"})]}
            for i in range(6)
        ] + [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "late"})]},
        ]
        result = self._runner(
            turns, config=ToolLoopConfig(max_turns=10)).run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(result.terminal_detail.splitlines()[-1], "late")
        self.assertFalse(result.summary["submit_gate_fired"])

    def test_submit_gate_requires_verification_before_resubmit(self):
        # Run 71: gate at turn 17, then re-reads only, then a
        # resubmit whose "verification" never executed a test or
        # an edit -- the broken wire shape passed straight
        # through. Pass-after: a resubmit with neither an executed
        # task-scoped test run nor a substantive edit since the
        # gate is refused once with that stated reason.
        self._wire_spec()
        (self.root / "tests" / "test_thing.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n")
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("read_files",
                                                  {"paths": ["SPEC.md"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "resubmit"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_thing"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "verified"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertTrue(s["submit_gate_fired"])
        self.assertEqual(s["submit_gate_verify_refusals"], 1)
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["submit_gate_unverified"])
        self.assertIn("verified", result.terminal_detail)

    # -- B5: working-set protection in compaction -------------------

    def test_compaction_pins_working_set(self):
        # Run 70: 9 compactions; after each, the model re-read
        # CONTRACT.md in fragments through run_commands sed
        # ranges because compaction had evicted the content (the
        # FILES section keeps names, not bytes). Pass-after: the
        # contract/spec file and any file read >= 2 times are
        # pinned into the compacted context verbatim.
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (package / "CONTRACT.md").write_text(
            "# contract\n"
            "PINNED-CONTRACT-LINE: POST /ingest/text returns "
            "status 201.\n" + "filler line\n" * 50)
        runner = self._runner(
            [], goal="Implement freetalon/logstream per "
                     "freetalon/logstream/CONTRACT.md")
        runner.messages = runner._opening_messages()
        runner._tool_read({"paths": ["freetalon/logstream/CONTRACT.md"]})
        runner._tool_read({
            "paths": ["freetalon/logstream/CONTRACT.md"],
            "ranges": [[1, 5]]})
        for i in range(30):
            runner.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            runner.messages.append({
                "role": "tool", "tool_name": "read_files",
                "content": "y" * 4_000 + f" {i}"})
            runner._activity.append(f"turn {i}: read_files -> bytes")
        estimate = runner._budgeted_messages()
        self.assertIsNotNone(estimate)
        self.assertLessEqual(estimate, 20_000)
        self.assertGreaterEqual(runner.compaction_count, 1)
        joined = json.dumps(runner.messages)
        self.assertIn("PINNED-CONTRACT-LINE", joined)
        self.assertIn("freetalon/logstream/CONTRACT.md",
                      runner._working_set())
        trace = [json.loads(line) for line in
                 Path(self._tmp.name + "-trace", "trace.jsonl")
                 .read_text().splitlines()]
        compactions = [e for e in trace if e["event"] == "compaction"]
        self.assertTrue(any(
            "freetalon/logstream/CONTRACT.md"
            in e.get("working_set_pinned", [])
            for e in compactions))

    # -- B6: task-target accounting ---------------------------------

    def test_off_target_accounting_and_submit_verdict_prefix(self):
        # Run 73: the run drifted onto the pre-existing look-alike
        # tests/test_backlog_155.py (edits at turns 43/44/51) with
        # zero machinery signal; run 71's submit summary claimed
        # "all 17 tests pass" over a scorer verdict of 8 FAILs.
        # Pass-after: the first write to an existing non-own test
        # file is refused once with a redirect naming the own-test
        # path; off-target test executions are stamped; the submit
        # detail is prefixed with the machinery's own executed
        # test verdict.
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (package / "CONTRACT.md").write_text(
            "# contract\nImplement the logstream package.\n")
        (self.root / "tests" / "test_backlog_155.py").write_text(
            "def _raw_scaffold(node_id):\n    return node_id\n")
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/store.py",
                "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_logstream_contract.py",
                "content": (
                    "import unittest\n\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n")})]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "tests/test_backlog_155.py",
                "old_text": "def _raw_scaffold(node_id):",
                "new_text": "def _raw_scaffold(node_id, extra):"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": [
                    "python3 -m unittest tests.test_backlog_155"]})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": [
                    "python3 -m unittest "
                    "tests.test_logstream_contract"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "all tests pass"})]},
        ]
        runner = self._runner(
            turns, goal="Implement freetalon/logstream/store.py per "
                        "freetalon/logstream/CONTRACT.md")
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual([r["kind"] for r in s["refusals"]],
                         ["off_target_write"])
        tool_results = [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
        ]
        self.assertIn("tests/test_logstream_contract.py",
                      tool_results[2])
        # The drift target was not modified by the refused edit.
        self.assertEqual(
            (self.root / "tests" / "test_backlog_155.py").read_text(),
            "def _raw_scaffold(node_id):\n    return node_id\n")
        off_target = s["off_target_events"]
        self.assertTrue(any(
            e["kind"] == "test_execution"
            and e["path"] == "tests/test_backlog_155.py"
            for e in off_target))
        # The machinery verdict rides in front of the claim.
        self.assertTrue(result.terminal_detail.startswith(
            "[machinery test verdict:"))
        self.assertIn("all tests pass", result.terminal_detail)
        verdict = s["submit_test_verdict"]
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["ran"], 1)
        self.assertEqual(verdict["failures"], 0)
        self.assertEqual(verdict["errors"], 0)


class ToolLoopRoundCTest(unittest.TestCase):
    """Round C mechanics (Round B report 2026-12-24, rotation
    74-77 residuals #1 and #3).

    Each test is the fail-before/pass-after proof for one slice,
    scripted from the raw trace shape that indicted it. CPU-only,
    stub transport, like the classes above.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text("# spec\nbuild the thing\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, goal="Build the thing per SPEC.md", **kw):
        # Trace outside the worktree, as in the Round B class: a
        # git stash (baseline) or a search could meet it inside.
        return ToolLoopRunner(
            self.root, goal,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _git(self, *args):
        env = dict(os.environ,
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "-C", str(self.root), *args],
                       env=env, check=True, capture_output=True)

    # -- C1: pins yield oldest-first under a reduced cap -----------

    def test_pinned_section_yields_oldest_first(self):
        # Run 77: the pinned working set (re-injected on every
        # compaction) set an irreducible floor over the ceiling.
        # Pass-after: under a reduced pin cap the OLDEST pins
        # yield first; the most recently read pins survive.
        for name, marker in (("fa", "AAA"), ("fb", "BBB"),
                             ("fc", "CCC")):
            (self.root / "freetalon" / f"{name}.py").write_text(
                f"# {marker}\n" + "x" * 3_000 + "\n")
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        for name in ("fa", "fb", "fc"):
            runner._tool_read({"paths": [f"freetalon/{name}.py"]})
            runner._tool_read({"paths": [f"freetalon/{name}.py"]})
        self.assertEqual(
            runner._working_set(),
            ["freetalon/fa.py", "freetalon/fb.py", "freetalon/fc.py"])
        text, included, yielded = runner._pinned_section()
        self.assertEqual(included, [
            "freetalon/fa.py", "freetalon/fb.py", "freetalon/fc.py"])
        self.assertEqual(yielded, [])
        self.assertIn("AAA", text)
        text, included, yielded = runner._pinned_section(6_500)
        self.assertEqual(included,
                         ["freetalon/fb.py", "freetalon/fc.py"])
        self.assertEqual(yielded, ["freetalon/fa.py"])
        self.assertNotIn("AAA", text)
        self.assertIn("CCC", text)
        text, included, yielded = runner._pinned_section(3_500)
        self.assertEqual(included, ["freetalon/fc.py"])
        self.assertEqual(yielded,
                         ["freetalon/fa.py", "freetalon/fb.py"])

    # -- C1: the run-77 shape degrades instead of dying ------------

    def test_run77_shape_degrades_instead_of_dying(self):
        # Run 77, turn 31: request estimated 22,900; hard
        # compaction reached only 21,940 -- still over the 20,000
        # ceiling -- and the run terminated with "request could
        # not be compacted under the token ceiling; not sent".
        # The shape, constructed directly: an oversized pinned
        # set plus a full recent window, under a calibrated
        # estimator (the budgeter acts on calibrated estimates;
        # run 77's floor was in that space). Pass-after: the
        # escape valve yields pins and narrows the window until
        # the request fits -- an estimate comes back, stamped,
        # and no terminal can ever come out of the budgeter.
        names = ["pa", "pb", "pc", "pd"]
        for name in names:
            (self.root / "freetalon" / f"{name}.py").write_text(
                f"# PIN-{name}\n" + "y" * 7_800 + "\n")
        runner = self._runner([])
        runner._token_calibration_factor = 2.5
        runner.messages = runner._opening_messages()
        for name in names + names:
            runner._tool_read({"paths": [f"freetalon/{name}.py"]})
        for i in range(20):
            runner.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            runner.messages.append({
                "role": "tool", "tool_name": "read_files",
                "content": "q" * 4_000 + f" {i}"})
            runner._activity.append(f"turn {i}: read_files -> bytes")
        self.assertGreater(
            runner._estimate_tokens(runner.messages, TOOL_DEFINITIONS),
            20_000)
        estimate = runner._budgeted_messages()
        self.assertIsNotNone(estimate)
        self.assertLessEqual(estimate, 20_000)
        # Round I (G4 hysteresis) supersedes the escape-valve
        # expectation for this shape: the first compaction now
        # steps its recent window down to land at/below the
        # compact-to target when it can, so this shape fits under
        # the ceiling in one compaction event and the valve never
        # fires. The valve itself remains covered by
        # test_escape_valve_breach_is_stamped_not_terminal. If the
        # valve does fire here, its first rung is unchanged.
        if runner.budget_escape_events:
            self.assertEqual(
                runner.budget_escape_events[0]["pin_cap_bytes"],
                8_192)
        self.assertEqual(runner._budget_breaches, 0)
        joined = json.dumps(runner.messages)
        self.assertIn("Build the thing per SPEC.md", joined)
        # The yielded pins' content is gone from the request; the
        # run degraded its context instead of dying.
        self.assertNotIn("PIN-pa", joined)
        trace = [json.loads(line) for line in
                 Path(self._tmp.name + "-trace", "trace.jsonl")
                 .read_text().splitlines()]
        events = [e["event"] for e in trace]
        self.assertIn("compaction", events)
        self.assertNotIn("request_over_ceiling", events)
        compactions = [e for e in trace if e["event"] == "compaction"]
        self.assertTrue(any(
            e.get("working_set_yielded") for e in compactions))

    def test_escape_valve_breach_is_stamped_not_terminal(self):
        # The last rung: even system + goal alone exceeds the
        # ceiling (a goal text larger than the whole budget).
        # The valve sends anyway -- stamped as a breach -- because
        # the ceiling is machinery's own budget and a degraded
        # request can still be answered. Pass-after: an estimate
        # comes back, the breach is counted, nothing terminates.
        runner = self._runner(
            [], goal="Build " + "z" * 30_000,
            config=ToolLoopConfig(max_request_tokens=3_000,
                                  compact_at_tokens=2_000))
        runner.messages = runner._opening_messages()
        estimate = runner._budgeted_messages()
        self.assertIsNotNone(estimate)
        self.assertGreater(estimate, 3_000)
        self.assertEqual(runner._budget_breaches, 1)
        self.assertEqual(len(runner.budget_escape_events), 5)
        self.assertTrue(runner.budget_escape_events[-1]["breached"])

    # -- C2: baseline runs the normalized core, full capture -------

    def test_baseline_uses_normalized_core_with_full_capture(self):
        # Rotation 74-77: every baseline reported 0 pre-existing
        # failures because the baseline executed the model's
        # command verbatim -- `| tail -15` scrolled the FAIL
        # lines out of the captured window before extraction.
        # Pass-after: machinery runs the B3-normalized core
        # command with full capture, and the record stamps what
        # actually executed.
        (self.root / "tests" / "test_preexisting.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_broken(self):\n"
            "        self.assertTrue(False)\n")
        (self.root / "tests" / "test_thing.py").write_text(
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n")
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "fixture")
        suite = {"commands": [
            "python3 -m unittest discover -s tests "
            "-p 'test_*.py' 2>&1 | tail -3"]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("run_commands", suite)]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
        ]
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        with mock.patch.dict(os.environ, env):
            runner = self._runner(turns, config=ToolLoopConfig(
                streak_nudge_turns=10_000, streak_refuse_turns=10_000,
                endgame_turn=10_000, test_streak_cap=10_000,
                test_plateau_repeats=10_000))
            result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(len(s["baseline_comparisons"]), 1)
        baseline = s["baseline_comparisons"][0]
        self.assertTrue(baseline["available"])
        self.assertEqual(
            baseline["executed_command"],
            "python3 -m unittest discover -s tests -p 'test_*.py'")
        self.assertEqual(baseline["capture"], "full")
        self.assertTrue(any(
            "test_broken" in name
            for name in baseline["preexisting_failures"]))
        tool_results = [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
        ]
        self.assertIn("full output capture", tool_results[3])


class ToolLoopRoundDTest(unittest.TestCase):
    """Round D mechanics (Round C report 2026-12-24): contract-
    coverage verification at submit.

    The wall, from runs 78/81: own contract tests 20/20 and 19/19
    green, scorer 5/22 and 4/22 -- the model verifies against
    tests written from its own reading of the spec, and the
    reading under-pins the wire contract. Pass-after: the first
    submit is held once, the machinery returns the clauses it
    extracted from the spec, and the confirming submit's summary
    is parsed for a per-clause citation mapping -- cited,
    declared untested, or uncited (the machinery's signal).
    CPU-only, stub transport, like the classes above.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(
            "# spec\n"
            "POST /items accepts an application/json request body.\n"
            "The response status is 201 with a JSON payload.\n"
            "GET /items returns status 200.\n"
            '  "id": 1\n')

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _clause_ids(self):
        probe = self._runner([])
        return [c["id"] for c in probe._contract_clauses()]

    def _write_impl(self):
        return {"content": "", "tool_calls": [_call("write_file", {
            "path": "freetalon/thing.py", "content": "x = 1\n"})]}

    def _mapping(self, ids, ref="tests/test_thing.py::test_items"):
        return "; ".join(f"{cid}: {ref}" for cid in ids)

    # -- extraction: enumerated, deduped, sourced -----------------

    def test_clause_extraction_enumerates_spec_lines(self):
        clauses = self._runner([])._contract_clauses()
        self.assertGreaterEqual(len(clauses), 4)
        self.assertEqual(
            [c["id"] for c in clauses],
            [f"C{i}" for i in range(1, len(clauses) + 1)])
        self.assertTrue(all(
            c["source"].startswith(("SPEC.md:", "goal:"))
            for c in clauses))
        self.assertTrue(any(
            "POST /items" in c["text"] for c in clauses))
        # The flat excerpt view is the same lines, pre-Round-D shape.
        excerpts = self._runner([])._spec_wire_excerpts()
        self.assertEqual(len(excerpts), len(clauses))

    # -- the hold fires once; a full mapping is accepted ----------

    def test_coverage_hold_full_mapping_accepted(self):
        ids = self._clause_ids()
        turns = [
            self._write_impl(),
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": self._mapping(ids)})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertTrue(s["coverage_hold_fired"])
        self.assertEqual(s["coverage_hold_turn"], 2)
        self.assertEqual(s["coverage_clause_count"], len(ids))
        self.assertEqual(s["coverage_cited"], ids)
        self.assertEqual(s["coverage_declared_untested"], [])
        self.assertEqual(s["coverage_uncited"], [])
        self.assertFalse(s["coverage_confirmed_anyway"])
        self.assertEqual(s["coverage_final_submit"], "submitted")
        self.assertEqual(s["submit_gate_verify_refusals"], 0)
        hold_results = [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
            and "contract-coverage check" in m["content"]
        ]
        self.assertEqual(len(hold_results), 1)
        self.assertIn("C1", hold_results[0])
        trace = [json.loads(line) for line in
                 Path(self._tmp.name + "-trace", "trace.jsonl")
                 .read_text().splitlines()]
        events = [e["event"] for e in trace]
        self.assertEqual(events.count("coverage_hold"), 1)
        self.assertIn("coverage_report", events)

    # -- confirm anyway: partial mapping, uncited stamped ---------

    def test_coverage_confirm_anyway_stamps_uncited(self):
        ids = self._clause_ids()
        self.assertGreaterEqual(len(ids), 2)
        turns = [
            self._write_impl(),
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": f"{ids[0]}: untested"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(s["coverage_cited"], [])
        self.assertEqual(s["coverage_declared_untested"], [ids[0]])
        self.assertEqual(s["coverage_uncited"], ids[1:])
        self.assertEqual(s["coverage_post_hold_test_executions"], 0)
        self.assertTrue(s["coverage_confirmed_anyway"])
        self.assertEqual(s["submit_gate_verify_refusals"], 0)

    # -- answer with work: tests after the hold -------------------

    def test_coverage_answered_with_post_hold_tests(self):
        ids = self._clause_ids()
        turns = [
            self._write_impl(),
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_thing.py",
                "content": (
                    "import unittest\n\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_items(self):\n"
                    "        self.assertTrue(True)\n")})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_thing"]})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": self._mapping(ids)})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertGreaterEqual(
            s["coverage_post_hold_test_executions"], 1)
        self.assertEqual(s["coverage_cited"], ids)
        self.assertEqual(s["coverage_uncited"], [])
        self.assertFalse(s["coverage_confirmed_anyway"])

    # -- held but never confirmed: everything stays uncited -------

    def test_coverage_hold_unconfirmed_stamps_all_uncited(self):
        ids = self._clause_ids()
        turns = [
            self._write_impl(),
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                  {"reason": "stuck"})]},
        ]
        result = self._runner(turns).run()
        s = result.summary
        self.assertEqual(result.model_terminal, "give_up")
        self.assertTrue(s["coverage_hold_fired"])
        self.assertEqual(s["coverage_uncited"], ids)
        self.assertEqual(s["coverage_cited"], [])
        self.assertEqual(
            s["coverage_final_submit"], "held_not_confirmed")


_WIDGET_STORE = '''\
import json
from pathlib import Path


class WidgetStore:
    def __init__(self, path):
        self.path = Path(path)
        self.records = []
        if self.path.exists():
            self.records = json.loads(self.path.read_text())

    def add(self, record):
        view = {
            "id": len(self.records) + 1,
            "name": record["name"],
            "size": float(record["size"]),
            "kind": record["kind"],
        }
        self.records.append(view)
        self.path.write_text(json.dumps(self.records))
        return view

    def count(self):
        return len(self.records)
'''

_WIDGET_SERVER_HEAD = '''\
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if length > 1024:
                self._send(413, {"error": "too large"})
                return None
            try:
                return json.loads(raw.decode() or "null")
            except ValueError:
                self._send(400, {"error": "bad json"})
                return None

'''

_WIDGET_SERVER_CORRECT = _WIDGET_SERVER_HEAD + '''\
        def _wrong_method(self):
            if self.path in ("/health", "/stats", "/widgets") or \
                    self.path.startswith("/widgets/"):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "not found"})

        do_DELETE = _wrong_method
        do_PUT = _wrong_method

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "count": store.count()})
            elif self.path == "/stats":
                self._send(200, {"count": store.count(),
                                 "total_size": 0.0, "first_name": None})
            elif self.path == "/widgets":
                self._send(405, {"error": "method not allowed"})
            elif self.path.startswith("/widgets/"):
                ident = self.path[len("/widgets/"):]
                if not ident.isdigit():
                    self._send(400, {"error": "bad id"})
                else:
                    self._send(200, {"id": int(ident), "name": "probe",
                                     "size": 0.0, "kind": "SMALL"})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path == "/widgets":
                body = self._body()
                if body is None:
                    return
                if not isinstance(body, dict) or "record" not in body:
                    self._send(400, {"error": "invalid record"})
                    return
                record = body["record"]
                if not isinstance(record, dict) or not record.get("name"):
                    self._send(400, {"error": "invalid record"})
                    return
                self._send(201, store.add(record))
            elif self.path in ("/health", "/stats") or \\
                    self.path.startswith("/widgets/"):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "not found"})

    return ThreadingHTTPServer((host, port), Handler)
'''

# The run-88 disease, transplanted: an invented {"ok": ...}
# envelope on /health, a miscapitalized 404 body, and a 200
# where the contract pins 201 -- while the store underneath is
# fine. Self-written tests written against this server pass;
# machinery probes must not.
_WIDGET_SERVER_BUGGY = _WIDGET_SERVER_HEAD + '''\
        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"ok": True, "status": "ready"})
            elif self.path == "/stats":
                self._send(200, {"count": store.count(),
                                 "total_size": 0.0, "first_name": None})
            elif self.path == "/widgets":
                self._send(405, {"error": "method not allowed"})
            elif self.path.startswith("/widgets/"):
                ident = self.path[len("/widgets/"):]
                if not ident.isdigit():
                    self._send(400, {"error": "bad id"})
                else:
                    self._send(200, {"id": int(ident), "name": "probe",
                                     "size": 0.0, "kind": "SMALL"})
            else:
                self._send(404, {"error": "Not Found"})

        def do_POST(self):
            if self.path == "/widgets":
                body = self._body()
                if body is None:
                    return
                if not isinstance(body, dict) or "record" not in body:
                    self._send(400, {"error": "invalid record"})
                    return
                record = body["record"]
                if not isinstance(record, dict) or not record.get("name"):
                    self._send(400, {"error": "invalid record"})
                    return
                self._send(200, store.add(record))
            elif self.path in ("/health", "/stats") or \\
                    self.path.startswith("/widgets/"):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "Not Found"})

    return ThreadingHTTPServer((host, port), Handler)
'''


class ToolLoopRoundFTest(unittest.TestCase):
    """Round F mechanics (rotations 82-89 evidence): machinery-
    executed contract probes.

    The wall, from runs 83/88: the coverage hold asks the model
    to CLAIM coverage and the claim is written from the same
    reading as the code -- own tests 20/20 and 18/18 green
    against scorers at 4/22 and 13/22, every miss in the HTTP
    layer (invented envelopes, wrong error bodies, a 400 where
    413 is pinned). Pass-after: probe_contract compiles the
    spec's pinned requests and expectations itself, constructs
    the implementation fresh in a subprocess, executes real
    HTTP, and returns per-clause actual-vs-expected detail.
    CPU-only, stub transport, like the classes above; the probe
    subprocess runs the fixture implementation for real.
    """

    SPEC = (
        "# Widget service -- module contract\n"
        "\n"
        "## Records\n"
        "\n"
        "A record is a JSON object with exactly these keys:\n"
        "\n"
        "| field | required | rule |\n"
        "|-------|----------|------|\n"
        "| `name` | yes | string, non-empty |\n"
        "| `size` | yes | an int or float (not a bool), >= 0 |\n"
        "| `kind` | yes | exactly one of the kind strings below |\n"
        "\n"
        "Kind vocabulary (exact strings): `SMALL`, `MEDIUM`, `LARGE`.\n"
        "\n"
        "## Public view\n"
        "\n"
        "| field | type | notes |\n"
        "|-------|------|-------|\n"
        "| `id` | int | sequence number |\n"
        "| `name` | str | as stored |\n"
        "| `size` | float | as stored |\n"
        "| `kind` | str | one of the kinds |\n"
        "\n"
        "## Aggregate shape (`stats`)\n"
        "\n"
        "```json\n"
        '{"count": 0, "total_size": 0.0, "first_name": null}\n'
        "```\n"
        "\n"
        "## HTTP API\n"
        "\n"
        "Stdlib http.server. Request bodies are capped at 1024 "
        "bytes (`413` above that); unparseable JSON is `400`. "
        "Responses are JSON.\n"
        "\n"
        "| route | success | errors |\n"
        "|-------|---------|--------|\n"
        '| `GET /health` | `200` `{"status": "ok", "count": <int>}` | |\n'
        "| `POST /widgets` | `201` -> public view | `400` invalid record |\n"
        "| `GET /stats` | `200` -> the aggregate | |\n"
        "| `GET /widgets/<id>` | `200` -> public view | `400` id not a number |\n"
        "\n"
        "`POST /widgets` takes `{\"record\": {...}}`. A `400` from "
        "`POST /widgets` carries `{\"error\": \"invalid record\"}`.\n"
        "\n"
        "Unknown routes -> `404 {\"error\": \"not found\"}`. A known "
        "path with the wrong method -> `405 {\"error\": \"method "
        "not allowed\"}`.\n"
    )

    GOAL = (
        "Build the widget service per SPEC.md: "
        "freetalon/widgets/store.py providing WidgetStore and "
        "freetalon/widgets/server.py providing make_server."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "widgets"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(self.SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, server_source):
        package = self.root / "freetalon" / "widgets"
        (package / "store.py").write_text(_WIDGET_STORE)
        (package / "server.py").write_text(server_source)

    def _clause_ids(self):
        probe = self._runner([])
        return [c["id"] for c in probe._contract_clauses()]

    def _mapping(self, ids):
        return "; ".join(
            f"{cid}: tests/test_widgets.py::test_surface"
            for cid in ids
        )

    def _probe_turns(self):
        ids = self._clause_ids()
        return [
            {"content": "", "tool_calls": [_call("probe_contract", {})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                  {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": self._mapping(ids)})]},
        ], ids

    def _probe_results(self, runner):
        return [
            m["content"] for m in runner.messages
            if m.get("role") == "tool"
            and m.get("tool_name") == "probe_contract"
        ]

    # -- the compiler: executable plan from spec text -----------

    def test_probe_compiler_builds_executable_plan(self):
        self._write_impl(_WIDGET_SERVER_CORRECT)
        runner = self._runner([])
        plan = tool_loop._compile_probes(
            runner._spec_sources(), runner._contract_clauses())
        self.assertEqual(
            plan["record"],
            {"name": "probe", "size": 0, "kind": "SMALL"})
        probes = {(p["kind"], p["method"], p["path"]): p
                  for p in plan["probes"]}
        health = probes[("route_success", "GET", "/health")]
        self.assertEqual(health["expect_status"], 200)
        self.assertEqual(
            health["template"],
            {"status": "ok", "count": {"$probe": "int"}})
        create = probes[("route_success", "POST", "/widgets")]
        self.assertEqual(create["expect_status"], 201)
        self.assertEqual(
            create["body"],
            {"kind": "json",
             "data": {"record": {"name": "probe", "size": 0,
                                 "kind": "SMALL"}}})
        self.assertEqual(
            create["expect_values"],
            {"name": "probe", "size": 0, "kind": "SMALL"})
        unknown = probes[("unknown_route", "GET",
                          tool_loop._PROBE_UNKNOWN_PATH)]
        self.assertEqual(unknown["expect_status"], 404)
        self.assertEqual(unknown["template"], {"error": "not found"})
        self.assertIn(("wrong_method", "POST", "/health"), probes)
        self.assertIn(("wrong_method", "GET", "/widgets"), probes)
        self.assertIn(("bad_json", "POST", "/widgets"), probes)
        self.assertIn(("envelope_missing", "POST", "/widgets"), probes)
        invalid = probes[("invalid_record", "POST", "/widgets")]
        self.assertEqual(
            invalid["template"], {"error": "invalid record"})
        oversized = probes[("oversized_body", "POST", "/widgets")]
        self.assertEqual(oversized["expect_status"], 413)
        self.assertGreater(
            len(oversized["body"]["data"].encode()), 1024)
        self.assertIn(
            ("param_invalid", "GET", "/widgets/abc"), probes)
        target = runner._probe_target()
        self.assertEqual(
            target,
            {"server_module": "freetalon.widgets.server",
             "factory": "make_server",
             "store_module": "freetalon.widgets.store",
             "store_class": "WidgetStore"})

    # -- execution: a correct implementation passes -------------

    def test_probe_tool_all_pass_on_correct_impl(self):
        self._write_impl(_WIDGET_SERVER_CORRECT)
        turns, _ids = self._probe_turns()
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        # H4-D1: this fixture's generated set (17 wire, 0 store,
        # all passing) now reaches the relative arming bar, so
        # the machinery schedules and executes its own second
        # completion (one extra auto-probe) and submits itself --
        # pre-D1 the absolute 23/16 bar left probe_invocations
        # at 1 and the model submitted on its own turns.
        self.assertEqual(s["probe_invocations"], 2)
        self.assertEqual(s["machinery_submit_count"], 1)
        self.assertGreaterEqual(s["probe_generated_count"], 10)
        self.assertEqual(s["probe_last_failed"], 0)
        self.assertEqual(
            s["probe_last_passed"], s["probe_generated_count"])
        self.assertTrue(s["probe_construction"]["ok"])
        results = self._probe_results(runner)
        self.assertEqual(len(results), 1)
        self.assertIn("probes passed", results[0])
        self.assertNotIn("FAIL ", results[0])
        trace = [json.loads(line) for line in
                 Path(self._tmp.name + "-trace", "trace.jsonl")
                 .read_text().splitlines()]
        events = [e["event"] for e in trace]
        # H4-D1: model probe run + machinery second-completion
        # auto-probe run.
        self.assertEqual(events.count("probe_run"), 2)

    # -- execution: the invented-envelope disease is caught -----

    def test_probe_tool_reports_wire_mismatches(self):
        self._write_impl(_WIDGET_SERVER_BUGGY)
        turns, _ids = self._probe_turns()
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "submit")
        self.assertGreaterEqual(s["probe_last_failed"], 3)
        results = self._probe_results(runner)
        self.assertEqual(len(results), 1)
        text = results[0]
        # /health: invented envelope, wrong literal, missing key.
        self.assertIn("'ready'", text)
        self.assertIn("missing pinned key 'count'", text)
        self.assertIn("key 'ok' is not in the pinned shape", text)
        # 404 body: miscapitalized error string.
        self.assertIn("'Not Found'", text)
        # Ingest: 200 where the contract pins 201.
        self.assertIn("status 200 != pinned 201", text)
        outcomes = {
            (o["kind"], o["method"], o["path"]): o["outcome"]
            for o in s["probe_last_outcomes"]
        }
        self.assertEqual(
            outcomes[("route_success", "GET", "/health")], "fail")
        self.assertEqual(
            outcomes[("route_success", "POST", "/widgets")], "fail")
        self.assertEqual(
            outcomes[("route_success", "GET", "/stats")], "pass")

    # -- probes never count as a loop failure -------------------

    def test_probe_outcomes_never_count_as_failures(self):
        self._write_impl(_WIDGET_SERVER_BUGGY)
        turns, _ids = self._probe_turns()
        runner = self._runner(turns)
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(runner._consecutive_failures, 0)
        self.assertEqual(result.summary["refusal_count"], 0)

    # -- construction failure is reported, not fatal ------------

    def test_probe_construction_failure_is_reported(self):
        package = self.root / "freetalon" / "widgets"
        (package / "store.py").write_text(_WIDGET_STORE)
        (package / "server.py").write_text(
            "raise RuntimeError('boom at import')\n")
        turns = [
            {"content": "", "tool_calls": [_call("probe_contract", {})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                  {"reason": "no impl"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(result.model_terminal, "give_up")
        self.assertEqual(s["probe_invocations"], 1)
        self.assertFalse(s["probe_construction"]["ok"])
        self.assertIn("boom", s["probe_construction"]["error"])
        results = self._probe_results(runner)
        self.assertIn("Construction FAILED", results[0])


_LOGSTREAM_SPEC = (
    "# Log stream -- module contract\n"
    "\n"
    "## Records\n"
    "\n"
    "A record is a JSON object with exactly these keys:\n"
    "\n"
    "| field | required | rule |\n"
    "|-------|----------|------|\n"
    "| `ts` | yes | epoch seconds: an int or float (a bool is not a number), finite, >= 0 |\n"
    "| `source` | yes | string, non-empty after stripping, at most 64 chars; stored stripped |\n"
    "| `level` | yes | exactly one of the level strings below |\n"
    "| `message` | yes | string, at most 1024 chars |\n"
    "| `value` | no | absent or null -> stored null; otherwise a number stored as float |\n"
    "\n"
    "Level vocabulary (exact strings): `DEBUG`, `INFO`, `WARN`, `ERROR`.\n"
    "\n"
    "## Clock seam\n"
    "\n"
    "`LogStreamStore(path, now_fn=time.time, window_seconds=60)`. "
    "Every wall-clock read goes through `now_fn`. `window_seconds` "
    "must be an int >= 1, else `InvalidRecord`.\n"
    "\n"
    "## Store API (`store.py`)\n"
    "\n"
    "All errors derive from `LogStreamError`; a corrupt file raises "
    "`StoreCorruptError`.\n"
    "\n"
    "- `ingest(record)` -> the public view. Invalid -> `InvalidRecord`.\n"
    "- `ingest_text(text)` -> outcome with accepted and rejected.\n"
    "- `stats(source=None)` -> the aggregate dict.\n"
    "- `window(window_start)` -> the aggregate for one window.\n"
    "- `windows()` -> sorted list of window starts.\n"
    "- `recent(limit=10)` -> public views, most recent first.\n"
    "\n"
    "## HTTP API (`server.py`)\n"
    "\n"
    "Stdlib http.server. Request bodies are capped at 65536 bytes "
    "(`413` above that); unparseable JSON is `400`.\n"
    "\n"
    "| route | success | errors |\n"
    "|-------|---------|--------|\n"
    "| `GET /health` | `200` `{\"status\": \"ok\", \"count\": <int>}` | |\n"
    "| `POST /ingest` | `201` -> public view | `400` invalid record |\n"
    "| `GET /stats` | `200` -> the aggregate | |\n"
    "\n"
    "`POST /ingest` takes `{\"record\": {...}}`. A `400` from "
    "`POST /ingest` carries `{\"error\": \"invalid record\"}`.\n"
    "\n"
    "Unknown routes -> `404 {\"error\": \"not found\"}`. A known path "
    "with the wrong method -> `405 {\"error\": \"method not allowed\"}`.\n"
)

_LOGSTREAM_STORE = '''\
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass, field as _dc_field
from pathlib import Path

LEVEL_DEBUG = "DEBUG"
LEVEL_INFO = "INFO"
LEVEL_WARN = "WARN"
LEVEL_ERROR = "ERROR"
LEVELS = (LEVEL_DEBUG, LEVEL_INFO, LEVEL_WARN, LEVEL_ERROR)
REQUIRE_VALUE = False


class LogStreamError(Exception):
    pass


class InvalidRecord(LogStreamError, ValueError):
    pass


class StoreCorruptError(LogStreamError):
    pass


@dataclass(frozen=True)
class TextIngestOutcome:
    accepted: list = _dc_field(default_factory=list)
    rejected: list = _dc_field(default_factory=list)


def _aggregate(records, source_marker, base=None):
    agg = dict(base or {})
    agg["count"] = len(records)
    by_level = {lvl: 0 for lvl in LEVELS}
    values = []
    for r in records:
        by_level[r["level"]] += 1
        if r["value"] is not None:
            values.append(r["value"])
    agg["by_level"] = by_level
    agg["value_count"] = len(values)
    agg["value_sum"] = float(sum(values)) if values else 0.0
    agg["value_min"] = min(values) if values else None
    agg["value_max"] = max(values) if values else None
    if source_marker is not ...:
        agg["source"] = source_marker
        agg["first_ts"] = min((r["ts"] for r in records), default=None)
        agg["last_ts"] = max((r["ts"] for r in records), default=None)
    return agg


class LogStreamStore:
    def __init__(self, path, now_fn=time.time, window_seconds=60):
        if isinstance(window_seconds, bool) or not isinstance(window_seconds, int) or window_seconds < 1:
            raise InvalidRecord("window_seconds must be an int >= 1")
        self._path = Path(path)
        self._now_fn = now_fn
        self.window_seconds = window_seconds
        self._records = []
        self._next_seq = 1
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                self._records = list(data["records"])
                self._next_seq = int(data["next_seq"])
            except Exception as exc:
                raise StoreCorruptError(str(exc)) from exc

    def _save(self):
        payload = {"version": 1, "next_seq": self._next_seq,
                   "records": self._records}
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _validate(self, record):
        if not isinstance(record, dict):
            raise InvalidRecord("record must be an object")
        keys = set(record)
        required = {"ts", "source", "level", "message"}
        allowed = required | {"value"}
        if REQUIRE_VALUE:
            required = allowed
        if not required <= keys or not keys <= allowed:
            raise InvalidRecord("record keys invalid")
        ts = record["ts"]
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts < 0:
            raise InvalidRecord("ts invalid")
        source = record["source"]
        if not isinstance(source, str) or not source.strip() or len(source.strip()) > 64:
            raise InvalidRecord("source invalid")
        if record["level"] not in LEVELS:
            raise InvalidRecord("level invalid")
        message = record["message"]
        if not isinstance(message, str) or len(message) > 1024:
            raise InvalidRecord("message invalid")
        value = record.get("value")
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise InvalidRecord("value invalid")
            value = float(value)
        return {"ts": float(ts), "source": source.strip(),
                "level": record["level"], "message": message,
                "value": value}

    def ingest(self, record):
        clean = self._validate(record)
        view = {"seq": self._next_seq, **clean,
                "ingested_at": float(self._now_fn())}
        self._next_seq += 1
        self._records.append(view)
        self._save()
        return dict(view)

    def ingest_text(self, text):
        if not isinstance(text, str):
            raise InvalidRecord("text must be a str")
        accepted, rejected = [], []
        for n, line in enumerate(text.split("\\n"), start=1):
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                rejected.append({"line": n, "error": "invalid json"})
                continue
            try:
                accepted.append(self.ingest(parsed))
            except InvalidRecord:
                rejected.append({"line": n, "error": "invalid record"})
        return TextIngestOutcome(accepted=accepted, rejected=rejected)

    def stats(self, source=None):
        if source is not None and not isinstance(source, str):
            raise InvalidRecord("source must be a str")
        records = [r for r in self._records
                   if source is None or r["source"] == source]
        return _aggregate(records, source)

    def window(self, window_start):
        if isinstance(window_start, bool) or not isinstance(window_start, (int, float)):
            raise InvalidRecord("window_start invalid")
        if window_start < 0 or window_start % self.window_seconds != 0:
            raise InvalidRecord("window_start not aligned")
        start = float(window_start)
        records = [r for r in self._records
                   if start <= r["ts"] < start + self.window_seconds]
        agg = _aggregate(records, ...)
        agg["window_start"] = start
        agg["window_seconds"] = self.window_seconds
        return agg

    def windows(self):
        return sorted({float(int(r["ts"] // self.window_seconds) * self.window_seconds)
                       for r in self._records})

    def recent(self, limit=10):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidRecord("limit must be an int in 1..100")
        return [dict(r) for r in reversed(self._records)][:limit]
'''

_LOGSTREAM_SERVER = '''\
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok",
                                 "count": store.stats()["count"]})
            elif self.path == "/stats":
                self._send(200, store.stats())
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/ingest":
                self._send(405, {"error": "method not allowed"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                self._send(413, {"error": "too large"})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode())
                view = store.ingest(body["record"])
            except Exception:
                self._send(400, {"error": "invalid record"})
                return
            self._send(201, view)

    return ThreadingHTTPServer((host, port), Handler)
'''


class ToolLoopRoundGTest(unittest.TestCase):
    """Round G mechanics (Round F diagnosis 2026-12-25): G1
    machinery-executed auto-probes at named loop points, and G3
    direct store-semantics probes.

    Fail-before (at 913a897): the machinery offered probe_contract
    but never executed it itself -- runs 90/93 invoked it zero
    times -- and the probe set contained zero direct-store
    probes, so the value-absent misreading that broke 3/4 stores
    in Round F was invisible in-run. Pass-after: auto-probes fire
    at the first test after the first implementation write, at
    the first failing test after an edit (debounced, capped), on
    an 8-turn no-edit streak, and pre-submit; the store battery
    is green on a known-good store and red on each transplanted
    Round F defect (value-absent rejection in 90/91/92, the
    renamed pinned method in 93).
    """

    GOAL = (
        "Build the log stream service per SPEC.md: "
        "freetalon/logstream/store.py providing LogStreamStore and "
        "freetalon/logstream/server.py providing make_server."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, store_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(_LOGSTREAM_SERVER)

    # -- G3: the compiler ---------------------------------------

    def test_store_probe_compiler_builds_plan(self):
        self._write_impl()
        runner = self._runner([])
        plan = tool_loop._compile_store_probes(runner._spec_sources())
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan["probes"]), 16)
        self.assertEqual(plan["value_field"], "value")
        self.assertEqual(
            set(plan["methods"]),
            {"ingest", "ingest_text", "stats", "window", "windows",
             "recent"})
        self.assertNotIn("value", plan["record"])

    # -- G3: execution ------------------------------------------

    def test_store_probes_pass_on_correct_store(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_store_probe()
        self.assertEqual(runner._store_probe_last_failed, 0)
        self.assertEqual(runner._store_probe_last_passed, 16)

    def test_store_probes_red_on_value_absent_defect(self):
        buggy = _LOGSTREAM_STORE.replace(
            "REQUIRE_VALUE = False", "REQUIRE_VALUE = True")
        self._write_impl(store_source=buggy)
        runner = self._runner([])
        runner._tool_store_probe()
        outcomes = {o["id"]: o for o in runner._store_probe_last_outcomes}
        self.assertEqual(outcomes["S2"]["outcome"], "fail")
        self.assertGreater(runner._store_probe_last_failed, 0)

    def test_store_probes_red_on_method_surface_defect(self):
        buggy = _LOGSTREAM_STORE.replace(
            "    def ingest(self, record):",
            "    def append(self, record):")
        self._write_impl(store_source=buggy)
        runner = self._runner([])
        runner._tool_store_probe()
        outcomes = {o["id"]: o for o in runner._store_probe_last_outcomes}
        self.assertEqual(outcomes["S1"]["outcome"], "fail")
        self.assertIn("ingest", outcomes["S1"]["detail"])

    # -- G1: trigger points --------------------------------------

    def test_auto_probe_fires_at_first_test(self):
        self._write_impl()
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/extra.py",
                "content": "X = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest discover -s tests"]})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                 {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertGreaterEqual(s["probe_auto_invocations"], 1)
        self.assertEqual(s["probe_auto_triggers"][0], "first_test")
        self.assertEqual(
            len(s["probe_pass_trajectory"]),
            s["probe_auto_invocations"])
        notes = [m["content"] for m in runner.messages
                 if m.get("role") == "user"
                 and "auto-probe" in m.get("content", "")]
        self.assertTrue(notes)
        self.assertIn("Machinery store probes", notes[0])

    def test_auto_probe_failure_point_debounced(self):
        self._write_impl()
        test_file = (
            "import unittest\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_fails(self):\n"
            "        self.assertTrue(False)\n")
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/extra.py",
                "content": "X = 1\n"})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "tests/test_probe_g.py",
                "content": test_file})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_probe_g"]})]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/logstream/extra.py",
                "old_text": "X = 1", "new_text": "X = 2"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest tests.test_probe_g"]})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                 {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertEqual(
            s["probe_auto_triggers"],
            ["first_test", "first_failing_test_after_edit"])
        self.assertEqual(s["probe_auto_invocations"], 2)

    def test_auto_probe_idle_streak(self):
        self._write_impl()
        turns = [
            {"content": "", "tool_calls": [_call("search_codebase", {
                "pattern": f"pattern{i}"})]}
            for i in range(9)
        ]
        turns.append({"content": "", "tool_calls": [
            _call("give_up", {"reason": "done"})]})
        runner = self._runner(turns)
        result = runner.run()
        self.assertIn("idle_streak", result.summary["probe_auto_triggers"])

    def test_auto_probe_pre_submit(self):
        self._write_impl()
        probe = self._runner([])
        ids = [c["id"] for c in probe._contract_clauses()]
        mapping = "; ".join(
            f"{cid}: tests/test_probe_g.py::test_fails" for cid in ids)
        turns = [
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                 {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit",
                                                 {"summary": "done"})]},
            {"content": "", "tool_calls": [_call("submit_and_exit", {
                "summary": mapping})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertIn("pre_submit", s["probe_auto_triggers"])
        self.assertEqual(result.model_terminal, "submit")
        notes = [m["content"] for m in runner.messages
                 if m.get("role") == "tool"
                 and "submit paused by machinery" in m.get("content", "")]
        self.assertEqual(len(notes), 1)


class ToolLoopRoundHTest(unittest.TestCase):
    """Round H mechanics (Round G report 2026-12-25, sections
    4.1/5): G5 probe-runner strictness and G2 widened
    (construction-mismatch note + forced re-probe covering BOTH
    the server factory and the store constructor).

    Fail-before (at e1b745b): the store runner's construct()
    caught TypeError and retried without now_fn=, so run 96's
    renamed-clock store scored store-probe 14/16 while the
    scorer zeroed it; construction failures carried no named
    mismatch and armed no re-probe (Round G priced fraction
    followed by a machinery re-probe at 0/2). Pass-after: the
    same store produces a named constructor-mismatch failure
    with zero probes passed, and a construction failure arms a
    forced re-probe on the next edit to the implicated file
    even when a G1 one-shot trigger is already spent.
    """

    GOAL = (
        "Build the log stream service per SPEC.md: "
        "freetalon/logstream/store.py providing LogStreamStore and "
        "freetalon/logstream/server.py providing make_server."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, store_source=None, server_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER if server_source is None
            else server_source)

    # -- G5: store runner strictness ---------------------------

    def test_g5_store_probe_named_failure_on_clock_rename(self):
        renamed = _LOGSTREAM_STORE.replace("now_fn", "clock")
        self._write_impl(store_source=renamed)
        runner = self._runner([])
        text = runner._tool_store_probe()
        self.assertEqual(runner._store_probe_last_passed, 0)
        self.assertEqual(runner._store_probe_last_failed, 16)
        self.assertIn("constructor mismatch", text)
        self.assertIn("now_fn", text)
        outcomes = {o["id"]: o for o in runner._store_probe_last_outcomes}
        self.assertEqual(outcomes["S6"]["outcome"], "fail")
        self.assertIn("constructor mismatch", outcomes["S6"]["detail"])

    def test_g5_wire_probe_names_constructor_mismatch(self):
        bad_server = _LOGSTREAM_SERVER.replace(
            'def make_server(store, host="127.0.0.1", port=0):',
            'def make_server(store, token, host="127.0.0.1", port=0):')
        self.assertNotEqual(bad_server, _LOGSTREAM_SERVER)
        self._write_impl(server_source=bad_server)
        runner = self._runner([])
        text = runner._tool_probe({})
        self.assertFalse(runner._probe_construction.get("ok"))
        self.assertEqual(
            runner._probe_construction.get("failure"),
            "constructor_mismatch")
        self.assertIn("token", runner._probe_construction["error"])
        self.assertIn("construction-mismatch", text)
        self.assertIn("token", text)

    # -- G2 widened: forced re-probe, server direction ---------

    def test_g2_wire_reprobe_after_one_shot_spent(self):
        bad_server = _LOGSTREAM_SERVER.replace(
            'def make_server(store, host="127.0.0.1", port=0):',
            'def make_server(store, token, host="127.0.0.1", port=0):')
        self._write_impl(server_source=bad_server)
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/extra.py",
                "content": "X = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest discover -s tests"]})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/server.py",
                "content": _LOGSTREAM_SERVER})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                 {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        # first_test spent its one-shot AND found the failure;
        # the forced re-probe still fired on the server.py edit.
        self.assertEqual(s["probe_auto_triggers"][0], "first_test")
        self.assertIn("construction_repair_reprobe",
                      s["probe_auto_triggers"])
        self.assertGreaterEqual(s["construction_failure_count"], 1)
        wire_failures = [
            f for f in s["construction_failures"]
            if f["source"] == "wire"]
        self.assertTrue(wire_failures)
        self.assertIn("token", wire_failures[0]["mismatch"] or "")
        self.assertEqual(s["construction_reprobes"], 1)

    # -- G2 widened: forced re-probe, store direction ----------

    def test_g2_store_reprobe_and_mismatch_note(self):
        renamed = _LOGSTREAM_STORE.replace("now_fn", "clock")
        self._write_impl(store_source=renamed)
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/extra.py",
                "content": "X = 1\n"})]},
            {"content": "", "tool_calls": [_call("run_commands", {
                "commands": ["python3 -m unittest discover -s tests"]})]},
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/logstream/store.py",
                "content": _LOGSTREAM_STORE})]},
            {"content": "", "tool_calls": [_call("give_up",
                                                 {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        s = result.summary
        self.assertIn("construction_repair_reprobe",
                      s["probe_auto_triggers"])
        store_failures = [
            f for f in s["construction_failures"]
            if f["source"] == "store"]
        self.assertTrue(store_failures)
        self.assertIn("now_fn", store_failures[0]["mismatch"] or "")
        self.assertEqual(s["construction_reprobes"], 1)



class ToolLoopRoundITest(unittest.TestCase):
    """Round I mechanics (Round H report 2026-12-25, section 6):
    G4 compaction hysteresis + spec pinning, re-targeted on
    run 101's trace.

    Fail-before (at 941894f): CONTRACT.md was yielded in 22/22,
    21/21, 8/20, 16/23 compactions across runs 98-101 -- a
    goal-named, unread pin has _pin_age -1 (oldest) and yields
    first under any reduced cap -- and a compaction landed just
    under the 16,000 trigger, re-firing within 1-3 turns
    (20-23 compactions/run; run 101: 7 events in turns 30-35).
    Pass-after: CONTRACT.md is in NO compaction's yielded set at
    any pin cap (including 0), and one budgeted compaction event
    lands at or below the 12,000 compact-to target.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (package / "CONTRACT.md").write_text(
            "# contract\nPINNED-CONTRACT-LINE\n" + "c" * 3_000 + "\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root,
            "Implement freetalon/logstream per "
            "freetalon/logstream/CONTRACT.md",
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    # -- G4a: spec pinning --------------------------------------

    def test_g4_contract_never_yields_at_any_pin_cap(self):
        for name in ("fa", "fb"):
            (self.root / "freetalon" / f"{name}.py").write_text(
                f"# {name}\n" + "x" * 3_000 + "\n")
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        for name in ("fa", "fb"):
            runner._tool_read({"paths": [f"freetalon/{name}.py"]})
            runner._tool_read({"paths": [f"freetalon/{name}.py"]})
        contract = "freetalon/logstream/CONTRACT.md"
        self.assertIn(contract, runner._working_set())
        for cap in (16_384, 6_500, 3_500, 1_000, 0):
            text, included, yielded = runner._pinned_section(cap)
            self.assertIn(contract, included, f"cap={cap}")
            self.assertNotIn(contract, yielded, f"cap={cap}")
            self.assertIn("PINNED-CONTRACT-LINE", text, f"cap={cap}")

    def test_g4_contract_survives_escape_valve_compaction(self):
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        runner._tool_read(
            {"paths": ["freetalon/logstream/CONTRACT.md"]})
        for i in range(20):
            runner.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            runner.messages.append({
                "role": "tool", "tool_name": "read_files",
                "content": "y" * 4_000 + f" {i}"})
            runner._activity.append(f"turn {i}: read_files -> bytes")
        runner._compact(hard=True, pin_cap_bytes=0, keep_recent=0)
        compactions = [e for e in self._trace(runner)
                       if e["event"] == "compaction"]
        self.assertEqual(len(compactions), 1)
        self.assertIn("freetalon/logstream/CONTRACT.md",
                      compactions[0]["working_set_pinned"])
        self.assertNotIn("freetalon/logstream/CONTRACT.md",
                         compactions[0]["working_set_yielded"])
        self.assertIn("PINNED-CONTRACT-LINE",
                      json.dumps(runner.messages))

    # -- G4b: compaction hysteresis -----------------------------

    def test_g4_one_compaction_lands_at_target_not_trigger(self):
        runner = self._runner([])
        runner.messages = runner._opening_messages()
        for i in range(30):
            runner.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [_call("read_files", {"paths": ["x"]})]})
            runner.messages.append({
                "role": "tool", "tool_name": "read_files",
                "content": "y" * 4_000 + f" {i}"})
            runner._activity.append(f"turn {i}: read_files -> bytes")
        before = runner._estimate_tokens(
            runner.messages, TOOL_DEFINITIONS)
        self.assertGreater(before, runner.config.compact_at_tokens)
        target = getattr(runner.config, "compact_to_tokens", 12_000)
        estimate = runner._budgeted_messages()
        compactions = [e for e in self._trace(runner)
                       if e["event"] == "compaction"]
        # Hysteresis is ONE event that lands at/below the target,
        # not a burst of events each landing under the trigger.
        self.assertEqual(len(compactions), 1)
        self.assertLessEqual(compactions[0]["tokens_after"], target)
        self.assertLessEqual(estimate, target)
        self.assertEqual(compactions[0].get("target_tokens"), target)
        # A small follow-on turn does not immediately re-trigger.
        runner.messages.append({
            "role": "tool", "tool_name": "read_files",
            "content": "small follow-on result"})
        runner._budgeted_messages()
        compactions = [e for e in self._trace(runner)
                       if e["event"] == "compaction"]
        self.assertEqual(len(compactions), 1)



class ToolLoopRoundJTest(unittest.TestCase):
    """Round J mechanics (Round I report 2026-12-25, section 5):
    G6a passing-state submit point, G6b own-test-vs-probe
    divergence note, G2b return-shape mismatch naming, T1
    truncated-tool-call transport class.

    Fail-before (at 7cb84a4): no submit_point_armed event or
    machinery exists (runs 102/104 reached wire 22/23 + store
    16/16 and never submitted, 0 attempts in 16 runs); no
    verdict_divergence note (run 104 owed 1, fired 0); a
    factory returning a tuple carried mismatch: null (run 98's
    shape); the truncated write_file JSON error folded into
    generic "server" with one perturbed retry and a silent
    tool substitution on retry success (run 103 turn 10).
    """

    GOAL = (
        "Build the log stream service per SPEC.md: "
        "freetalon/logstream/store.py providing LogStreamStore and "
        "freetalon/logstream/server.py providing make_server."
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    def _write_impl(self, store_source=None, server_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER if server_source is None
            else server_source)

    # -- G6a: passing-state submit point ------------------------

    def test_g6a_arms_once_on_threshold_crossing(self):
        runner = self._runner([])
        runner._tests_since_write = 1
        note = runner._maybe_arm_submit_point(22, 1, 16, 0)
        self.assertIsNotNone(note)
        self.assertIn("submit_and_exit", note)
        self.assertIn("22/23", note)
        self.assertIn("16/16", note)
        events = [e for e in self._trace(runner)
                  if e["event"] == "submit_point_armed"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["wire_passed"], 22)
        self.assertEqual(events[0]["store_passed"], 16)
        # Still above threshold: no second arming.
        self.assertIsNone(runner._maybe_arm_submit_point(22, 1, 16, 0))
        self.assertEqual(len(runner.submit_point_events), 1)

    def test_g6a_no_arm_below_threshold_and_rearm_after_drop(self):
        runner = self._runner([])
        runner._tests_since_write = 1
        self.assertIsNone(runner._maybe_arm_submit_point(21, 2, 16, 0))
        self.assertIsNone(runner._maybe_arm_submit_point(22, 1, 15, 1))
        self.assertEqual(runner.submit_point_events, [])
        self.assertIsNotNone(runner._maybe_arm_submit_point(22, 1, 16, 0))
        # Drop below threshold, then re-cross: second arming.
        self.assertIsNone(runner._maybe_arm_submit_point(20, 3, 16, 0))
        self.assertIsNotNone(runner._maybe_arm_submit_point(23, 0, 16, 0))
        self.assertEqual(len(runner.submit_point_events), 2)

    def test_g6a_requires_test_execution_since_last_edit(self):
        runner = self._runner([])
        runner._tests_since_write = 0
        self.assertIsNone(runner._maybe_arm_submit_point(22, 1, 16, 0))
        self.assertEqual(runner.submit_point_events, [])

    # -- G6b: own-test-vs-probe divergence note -----------------

    def test_g6b_divergence_note_carries_both_numbers(self):
        runner = self._runner([])
        runner._probe_last_passed, runner._probe_last_failed = 22, 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0
        runner.probe_invocations = 1
        runner._last_task_test_verdict = {
            "ran": 23, "failures": 5, "errors": 0, "turn": 60,
            "command": "python3 -m unittest tests.test_logstream",
        }
        note = runner._check_verdict_divergence()
        self.assertIsNotNone(note)
        self.assertIn("23", note)
        self.assertIn("5 failures", note)
        self.assertIn("22/23", note)
        self.assertIn("16/16", note)
        events = [e for e in self._trace(runner)
                  if e["event"] == "verdict_divergence"]
        self.assertEqual(len(events), 1)
        # Same verdict + same probe state: no duplicate note.
        self.assertIsNone(runner._check_verdict_divergence())

    def test_g6b_clean_verdict_below_threshold_diverges(self):
        runner = self._runner([])
        runner._probe_last_passed, runner._probe_last_failed = 10, 13
        runner._store_probe_last_passed = 9
        runner._store_probe_last_failed = 7
        runner.probe_invocations = 1
        runner._last_task_test_verdict = {
            "ran": 25, "failures": 0, "errors": 0, "turn": 58,
            "command": "python3 -m unittest tests.test_logstream",
        }
        note = runner._check_verdict_divergence()
        self.assertIsNotNone(note)
        self.assertIn("0 failures", note)
        self.assertIn("10/23", note)

    def test_g6b_convergent_verdict_no_note(self):
        runner = self._runner([])
        runner._probe_last_passed, runner._probe_last_failed = 22, 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0
        runner.probe_invocations = 1
        runner._last_task_test_verdict = {
            "ran": 22, "failures": 0, "errors": 0, "turn": 58,
            "command": "python3 -m unittest tests.test_logstream",
        }
        self.assertIsNone(runner._check_verdict_divergence())
        self.assertEqual(runner.verdict_divergences, [])

    # -- G2b: return-shape mismatch naming ----------------------

    def test_g2b_tuple_factory_result_names_serve_forever(self):
        tuple_server = _LOGSTREAM_SERVER.replace(
            "return ThreadingHTTPServer((host, port), Handler)",
            "return ThreadingHTTPServer((host, port), Handler), store")
        self.assertNotEqual(tuple_server, _LOGSTREAM_SERVER)
        self._write_impl(server_source=tuple_server)
        runner = self._runner([])
        text = runner._tool_probe({})
        self.assertFalse(runner._probe_construction.get("ok"))
        self.assertIn("serve_forever", text)
        failures = [f for f in runner.construction_failures
                    if f["source"] == "wire"]
        self.assertTrue(failures)
        self.assertIn("serve_forever", failures[0]["mismatch"] or "")
        self.assertIn("tuple", failures[0]["mismatch"] or "")

    # -- T1: truncated tool-call transport class ----------------

    TRUNCATED = (
        'LLM request failed with HTTP 500: {"error":"llama-server '
        'returned invalid tool call arguments for "write_file": '
        'unexpected end of JSON input"}'
    )

    def test_t1_classification_is_its_own_class(self):
        self.assertEqual(
            _classify_transport_error(Exception(self.TRUNCATED)),
            "truncated_tool_call")

    def test_t1_recovers_after_two_truncations_with_split_note(self):
        calls = {"n": 0}

        def flaky(messages, tools, settings):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise Exception(self.TRUNCATED)
            if calls["n"] == 3:
                return {"content": "", "tool_calls": [
                    _call("write_file", {
                        "path": "freetalon/logstream/extra.py",
                        "content": "X = 1\n"})]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]}

        runner = self._runner([], chat_fn=flaky)
        result = runner.run()
        self.assertNotEqual(result.model_terminal, "error")
        retries = [e for e in self._trace(runner)
                   if e["event"] == "transport_retry"]
        self.assertEqual(len(retries), 2)
        for event in retries:
            self.assertEqual(event["error_class"],
                             "truncated_tool_call")
            # Round K (K4) supersedes the J size assertion: the
            # figure is now the retry payload/request size with a
            # named basis, never a history max -- and never a
            # sub-1000B figure claimed for a truncated write_file.
            self.assertEqual(event["failed_tool"], "write_file")
            estimate = event["failed_call_argument_size_estimate"]
            self.assertTrue(estimate is None or estimate >= 1000
                            or event["size_basis"] == "retry_request")
        notes = [m.get("content", "") for m in runner.messages
                 if m.get("role") == "user"]
        self.assertTrue(any("split" in n for n in notes))

    def test_t1_three_consecutive_truncations_terminal_class(self):
        # Round N (N3) supersedes the J/K expectation below: after
        # the machinery split directive, transport exhaustion on a
        # truncated write_file terminates as a budget-preserving
        # partial state, NOT a run error (Round M: error terminals
        # 2/4). The original J/K assertions (terminal "error",
        # transport_error trace) are retained in git history.
        def always(messages, tools, settings):
            raise Exception(self.TRUNCATED)

        runner = self._runner([], chat_fn=always)
        result = runner.run()
        self.assertEqual(result.model_terminal, "budget")
        self.assertIn("partial state preserved", result.terminal_detail)
        events = [e for e in self._trace(runner)
                  if e["event"] == "truncated_split_exhaustion"]
        self.assertEqual(len(events), 1)

    def test_t1_retry_substitution_is_named_not_silent(self):
        calls = {"n": 0}

        def substituting(messages, tools, settings):
            calls["n"] += 1
            if calls["n"] == 1:
                raise Exception(self.TRUNCATED)
            if calls["n"] == 2:
                return {"content": "", "tool_calls": [
                    _call("run_commands", {"commands": ["true"]})]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]}

        runner = self._runner([], chat_fn=substituting)
        result = runner.run()
        self.assertNotEqual(result.model_terminal, "error")
        subs = [e for e in self._trace(runner)
                if e["event"] == "retry_substituted_call"]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["failed_tool"], "write_file")
        self.assertEqual(subs[0]["returned_tools"], ["run_commands"])
        self.assertEqual(len(runner.retry_substituted_calls), 1)


_WRAPPER_SERVER = (
    "class _Wrapper:\n"
    "    def __init__(self, httpd):\n"
    "        self._httpd = httpd\n"
    "    def serve_forever(self, *a, **k):\n"
    "        return self._httpd.serve_forever(*a, **k)\n"
    "\n\n"
    + _LOGSTREAM_SERVER.replace(
        "    return ThreadingHTTPServer((host, port), Handler)",
        "    return _Wrapper(ThreadingHTTPServer((host, port), Handler))")
)


class ToolLoopRoundKTest(unittest.TestCase):
    """Round K mechanics (Round J report 2026-12-25, section 8):
    K1 machinery-executed submit, K2 construction-shape closure,
    K3 probe-pinned own-test gate, K4 T1 instrumentation honesty.

    Fail-before (at bc94f6a, measured in J): G6a armed 0/4 -- its
    only call site was inside _auto_probe, while run 109 attained
    wire 22/23 + store 16/16 via model-invoked probe_contract and
    wasted 10 turns at the passing state (submits 0/20 runs F-J);
    run 107's wrapper lacking server_address carried mismatch:
    null and zeroed server 8/8; run 108's own suite passed 18/18
    while store probes read 5/16 and no probe case ever entered
    its test loop (injection 0/2); T1 failed_tool was null 5/5 and
    its size figure was a history max (103B claimed for a
    truncated call).
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    def _write_impl(self, store_source=None, server_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER if server_source is None
            else server_source)

    def _stamp_threshold(self, runner):
        runner._tests_since_write = 1
        runner._probe_last_passed, runner._probe_last_failed = 22, 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0

    # -- K1: machinery-executed submit --------------------------

    def test_k1_second_consecutive_crossing_submits_by_machinery(self):
        runner = self._runner([])
        self._stamp_threshold(runner)
        note = runner._post_probe_hook("model")
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.submit_point_events), 1)
        self.assertFalse(runner._machinery_submit_requested)
        note2 = runner._post_probe_hook("model")
        self.assertIsNone(note2)
        self.assertTrue(runner._machinery_submit_requested)
        self.assertEqual(len(runner.machinery_submits), 1)
        event = runner.machinery_submits[0]
        self.assertEqual(event["plan_status"], "submitted_by_machinery")
        self.assertEqual(event["wire_passed"], 22)
        self.assertEqual(event["store_passed"], 16)
        events = [e for e in self._trace(runner)
                  if e["event"] == "machinery_submit"]
        self.assertEqual(len(events), 1)
        checks = [e for e in self._trace(runner)
                  if e["event"] == "submit_point_check"]
        self.assertEqual(len(checks), 2)

    def test_k1_drop_below_threshold_resets_consecutive_count(self):
        runner = self._runner([])
        self._stamp_threshold(runner)
        self.assertIsNotNone(runner._post_probe_hook("auto"))
        runner._probe_last_passed = 20
        runner._probe_last_failed = 3
        self.assertIsNone(runner._post_probe_hook("auto"))
        self.assertFalse(runner._machinery_submit_requested)
        self._stamp_threshold(runner)
        self.assertIsNotNone(runner._post_probe_hook("model"))
        self.assertFalse(runner._machinery_submit_requested)
        self.assertIsNone(runner._post_probe_hook("model"))
        self.assertTrue(runner._machinery_submit_requested)

    def test_k1_machinery_submit_ends_the_run(self):
        self._write_impl()
        runner = self._runner([])

        def chat(messages, tools, settings):
            self._stamp_threshold(runner)
            runner._post_probe_hook("model")
            runner._post_probe_hook("model")
            return {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]}

        runner.chat_fn = chat
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertIn("submitted_by_machinery", result.terminal_detail)
        self.assertEqual(
            result.summary["machinery_submit_count"], 1)
        self.assertEqual(
            result.summary["plan_status"], "submitted_by_machinery")

    def test_k1_hook_runs_on_model_invoked_probe_completions(self):
        self._write_impl()
        turns = [
            {"content": "", "tool_calls": [_call("probe_contract", {})]},
            {"content": "", "tool_calls": [_call("probe_contract", {})]},
            {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        result = runner.run()
        self.assertGreaterEqual(
            result.summary["submit_point_check_count"], 2)
        sources = [e["source"] for e in self._trace(runner)
                   if e["event"] == "submit_point_check"]
        self.assertIn("model", sources)

    # -- K2: construction-shape closure -------------------------

    def test_k2_wrapper_missing_surface_is_reported_in_full(self):
        self._write_impl(server_source=_WRAPPER_SERVER)
        runner = self._runner([])
        runner._tool_probe({})
        self.assertFalse(runner._probe_construction.get("ok"))
        failures = [f for f in runner.construction_failures
                    if f["source"] == "wire"]
        self.assertTrue(failures)
        missing = failures[0].get("missing_surface") or []
        self.assertIn("server_address", missing)
        self.assertIn("shutdown", missing)
        self.assertIn("server_address", failures[0]["mismatch"] or "")

    def test_k2_gate_refuses_non_edit_until_implicated_edit(self):
        self._write_impl(server_source=_WRAPPER_SERVER)
        turns = [
            {"content": "", "tool_calls": [_call("probe_contract", {})]},
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]},
            {"content": "", "tool_calls": [
                _call("run_commands", {"commands": ["true"]})]},
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/logstream/server.py",
                "old_text": "return _Wrapper("
                            "ThreadingHTTPServer((host, port), Handler))",
                "new_text": "return ThreadingHTTPServer("
                            "(host, port), Handler)"})]},
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]},
            {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]},
        ]
        runner = self._runner(turns)
        runner.run()
        gate_refusals = [r for r in runner.refusals
                         if r["kind"] == "construction_gate"]
        self.assertEqual(len(gate_refusals), 2)
        tool_texts = [m.get("content", "") for m in runner.messages
                      if m.get("role") == "tool"]
        self.assertTrue(any(
            "server_address" in t and "refused" in t for t in tool_texts))
        self.assertIn("SPEC.md", runner._files_read)

    # -- K3: probe-pinned own-test gate -------------------------

    def _divergence_runner(self):
        buggy = _LOGSTREAM_STORE.replace(
            "REQUIRE_VALUE = False", "REQUIRE_VALUE = True")
        self._write_impl(store_source=buggy)
        runner = self._runner([])
        runner._tool_store_probe()
        # Wire stamps below threshold, stamped directly: the
        # fixture's wire probes carry two pre-existing
        # compiler/server divergences (P3 template, P9 404-vs-405)
        # unrelated to the store defect under test.
        runner._probe_last_passed, runner._probe_last_failed = 10, 13
        runner.probe_invocations = 1
        runner._last_task_test_verdict = {
            "ran": 18, "failures": 0, "errors": 0, "turn": 22,
            "command": "python3 -m unittest tests.test_logstream",
        }
        return runner

    def test_k3_second_clean_divergence_injects_probe_tests(self):
        runner = self._divergence_runner()
        self.assertGreater(runner._store_probe_last_failed, 0)
        self.assertIsNotNone(runner._check_verdict_divergence())
        self.assertEqual(runner.probe_test_injections, [])
        runner._last_task_test_verdict = {
            "ran": 18, "failures": 0, "errors": 0, "turn": 32,
            "command": "python3 -m unittest tests.test_logstream",
        }
        note = runner._check_verdict_divergence()
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.probe_test_injections), 1)
        injected = self.root / "tests" / "test_probe_pinned.py"
        self.assertTrue(injected.is_file())
        content = injected.read_text()
        failing_ids = [o["id"] for o in runner._store_probe_last_outcomes
                       if o["outcome"] != "pass"]
        self.assertTrue(failing_ids)
        for pid in failing_ids:
            self.assertIn(pid, content)
        events = [e for e in self._trace(runner)
                  if e["event"] == "probe_test_injection"]
        self.assertEqual(len(events), 1)
        # A third divergence does not inject twice.
        runner._last_task_test_verdict = {
            "ran": 18, "failures": 0, "errors": 0, "turn": 44,
            "command": "python3 -m unittest tests.test_logstream",
        }
        runner._check_verdict_divergence()
        self.assertEqual(len(runner.probe_test_injections), 1)

    def test_k3_injected_tests_fail_on_defect_and_pass_on_fix(self):
        runner = self._divergence_runner()
        runner._check_verdict_divergence()
        runner._last_task_test_verdict = {
            "ran": 18, "failures": 0, "errors": 0, "turn": 32,
            "command": "python3 -m unittest tests.test_logstream",
        }
        runner._check_verdict_divergence()
        self.assertEqual(len(runner.probe_test_injections), 1)
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_probe_pinned"],
            cwd=self.root, capture_output=True, text=True, timeout=300)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._write_impl()
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_probe_pinned"],
            cwd=self.root, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    # -- K4: T1 instrumentation honesty -------------------------

    TRUNCATED_ESCAPED = (
        'LLM request failed with HTTP 500: {"error":"llama-server '
        'returned invalid tool call arguments for \\"write_file\\": '
        'unexpected end of JSON input"}'
    )

    def test_k4_failed_tool_parsed_from_escaped_error(self):
        self.assertEqual(
            tool_loop._failed_tool_from_error(self.TRUNCATED_ESCAPED),
            "write_file")
        self.assertEqual(
            tool_loop._failed_tool_from_error(
                ToolLoopRoundJTest.TRUNCATED),
            "write_file")
        self.assertIsNone(
            tool_loop._failed_tool_from_error("HTTP 500: boom"))

    def test_k4_retry_record_carries_failed_tool_and_retry_size(self):
        calls = {"n": 0}
        retry_args = {"path": "freetalon/logstream/extra.py",
                      "content": "X = 1\n"}

        def flaky(messages, tools, settings):
            calls["n"] += 1
            if calls["n"] == 1:
                raise Exception(self.TRUNCATED_ESCAPED)
            if calls["n"] == 2:
                return {"content": "", "tool_calls": [
                    _call("write_file", retry_args)]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]}

        runner = self._runner([], chat_fn=flaky)
        result = runner.run()
        self.assertNotEqual(result.model_terminal, "error")
        retries = [e for e in self._trace(runner)
                   if e["event"] == "transport_retry"]
        self.assertEqual(len(retries), 1)
        event = retries[0]
        self.assertEqual(event["failed_tool"], "write_file")
        expected = len(json.dumps(retry_args, default=str))
        self.assertEqual(event["retry_call_argument_size"], expected)
        estimate = event["failed_call_argument_size_estimate"]
        # A sub-1000B figure is never recorded as the size estimate
        # of a truncated write_file call (J: 103B claimed).
        self.assertTrue(estimate is None or estimate >= 1000)


_LOGSTREAM_SPEC_L = _LOGSTREAM_SPEC + (
    "`GET /stats` accepts one query parameter, `source`; any other "
    "query parameter is ignored.\n"
)

_LOGSTREAM_SERVER_CORRECTED = '''\\
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _not_allowed(self):
            if urlparse(self.path).path in (
                    "/health", "/ingest", "/stats"):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "not found"})

        do_DELETE = _not_allowed
        do_PUT = _not_allowed

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send(200, {"status": "ok",
                                 "count": store.stats()["count"]})
            elif parsed.path == "/stats":
                source = parse_qs(parsed.query).get(
                    "source", [None])[0]
                self._send(200, store.stats(source=source))
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/ingest":
                self._send(405, {"error": "method not allowed"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                self._send(413, {"error": "too large"})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode())
                view = store.ingest(body["record"])
            except Exception:
                self._send(400, {"error": "invalid record"})
                return
            self._send(201, view)

    return ThreadingHTTPServer((host, port), Handler)
'''


class ToolLoopRoundLTest(unittest.TestCase):
    """Round L mechanics (Round K report 2026-12-25, section 7):
    L1 closed-method-set + stats-query probe closure, L2
    machinery-forced confirmation probe, L3 post-budget final
    probe, L4 retry-size rider.

    Fail-before (at e1a1242, measured in K): the wire battery
    never sent a non-GET/POST verb (scorer unknown-route failed
    4/4 while P15-P22 read 8/8) and never exercised /stats?source=
    over HTTP (scorer failed 2/4 while P2 read 4/4); arm->submit
    latency was 14/7/never turns; budget runs carried probe
    states up to 20 turns stale; run 112 attempt 1 recorded basis
    "retry_request" with the retry payload size null.
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_L)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    def _write_impl(self, server_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER if server_source is None
            else server_source)

    def _plan(self, runner):
        return tool_loop._compile_probes(
            runner._spec_sources(), runner._contract_clauses())

    # -- L1: probe closure ---------------------------------------

    def test_l1_compiler_adds_closed_set_and_stats_query_probes(self):
        runner = self._runner([])
        plan = self._plan(runner)
        probes = {(p["kind"], p["method"], p["path"]): p
                  for p in plan["probes"]}
        delete_health = probes[("wrong_method_closed_set",
                                "DELETE", "/health")]
        self.assertEqual(delete_health["expect_status"], 405)
        self.assertEqual(delete_health["template"],
                         {"error": "method not allowed"})
        put_stats = probes[("wrong_method_closed_set",
                            "PUT", "/stats")]
        self.assertEqual(put_stats["expect_status"], 405)
        unknown = probes[("unknown_route_closed_set", "DELETE",
                          tool_loop._PROBE_UNKNOWN_PATH)]
        self.assertEqual(unknown["expect_status"], 404)
        self.assertEqual(unknown["template"], {"error": "not found"})
        filtered = probes[("query_filter", "GET",
                           "/stats?source=probe")]
        self.assertEqual(filtered["expect_values"],
                         {"count": 1, "source": "probe"})
        ignored = probes[("query_unknown_ignored", "GET",
                          "/stats?__contract_probe_unknown_param__=1")]
        self.assertEqual(ignored["expect_values"],
                         {"count": 1, "source": None})

    def test_l1_new_probes_fail_on_k_buggy_server_pass_on_corrected(self):
        runner = self._runner([])
        plan = self._plan(runner)
        new_ids = [p["id"] for p in plan["probes"] if p["kind"] in (
            "wrong_method_closed_set", "unknown_route_closed_set",
            "query_filter", "query_unknown_ignored")]
        self.assertEqual(len(new_ids), 5)
        # The K fixture server has no do_DELETE/do_PUT and drops
        # the /stats query string: every new probe must fail.
        self._write_impl()
        runner._tool_probe({})
        outcomes = {o["id"]: o["outcome"]
                    for o in runner._probe_last_outcomes}
        for pid in new_ids:
            self.assertEqual(outcomes[pid], "fail", pid)
        # The corrected server passes the whole new set.
        self._write_impl(server_source=_LOGSTREAM_SERVER_CORRECTED)
        runner._tool_probe({})
        outcomes = {o["id"]: o["outcome"]
                    for o in runner._probe_last_outcomes}
        for pid in new_ids:
            self.assertEqual(outcomes[pid], "pass", pid)

    def test_l1_threshold_counts_new_probes_in_wire_total(self):
        runner = self._runner([])
        runner._tests_since_write = 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0
        # 27/28: within one of the L battery -- arms.
        runner._probe_last_passed, runner._probe_last_failed = 27, 1
        self.assertIsNotNone(runner._post_probe_hook("auto"))
        # 26/28: two short of the full battery -- no arm.
        runner2 = self._runner([])
        runner2._tests_since_write = 1
        runner2._store_probe_last_passed = 16
        runner2._store_probe_last_failed = 0
        runner2._probe_last_passed, runner2._probe_last_failed = 26, 2
        self.assertIsNone(runner2._post_probe_hook("auto"))
        self.assertEqual(runner2.submit_point_events, [])

    # -- L2: confirmation probe ----------------------------------

    def _stamp(self, runner, passed=22, failed=1):
        runner._tests_since_write = 1
        runner._probe_last_passed = passed
        runner._probe_last_failed = failed
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0

    def test_l2_arming_schedules_confirmation_and_drop_disarms(self):
        runner = self._runner([])
        self._stamp(runner)
        self.assertIsNotNone(runner._post_probe_hook("model"))
        self.assertTrue(runner._submit_confirmation_pending)
        self.assertEqual(runner.submit_confirmation_scheduled, 1)
        # A drop below threshold before the confirmation disarms.
        self._stamp(runner, passed=10, failed=13)
        self.assertIsNone(runner._post_probe_hook("auto"))
        self.assertFalse(runner._submit_confirmation_pending)

    def test_l2_confirmation_probe_submits_next_turn(self):
        self._write_impl(
            server_source=_LOGSTREAM_SERVER_CORRECTED)
        runner = self._runner([])

        def confirming_auto_probe(trigger):
            self.assertEqual(trigger, "submit_confirmation")
            return runner._post_probe_hook("auto") or ""

        runner._auto_probe = confirming_auto_probe

        def chat(messages, tools, settings):
            if not runner.submit_point_events:
                self._stamp(runner)
                runner._post_probe_hook("model")
                return {"content": "", "tool_calls": [
                    _call("read_files", {"paths": ["SPEC.md"]})]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "should not reach"})]}

        runner.chat_fn = chat
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(result.summary["machinery_submit_count"], 1)
        self.assertEqual(
            result.summary["submit_confirmation_probe_count"], 1)
        event = runner.machinery_submits[0]
        self.assertLessEqual(
            event["turn"] - event["armed_turn"], 2)

    # -- L3: post-budget final probe ------------------------------

    def test_l3_budget_run_records_fresh_post_budget_probe(self):
        self._write_impl(
            server_source=_LOGSTREAM_SERVER_CORRECTED)
        turns = [
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]},
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]},
        ]
        runner = self._runner(
            turns, config=ToolLoopConfig(max_turns=2))
        result = runner.run()
        self.assertEqual(result.model_terminal, "budget")
        final = result.summary["final_probe_state"]
        self.assertIsNotNone(final)
        self.assertEqual(final["label"], "post_budget")
        self.assertFalse(final["counted_toward_submit"])
        self.assertEqual(final["turn"], 2)
        self.assertEqual(result.summary["final_probe_turn"], 2)
        # The post-budget battery never submits.
        self.assertEqual(result.summary["machinery_submit_count"], 0)
        events = [e for e in self._trace(runner)
                  if e["event"] == "final_probe_post_budget"]
        self.assertEqual(len(events), 1)

    # -- L4: retry size rider --------------------------------------

    def test_l4_every_attempt_stamped_or_no_call_basis(self):
        calls = {"n": 0}
        retry_args = {"path": "freetalon/logstream/extra.py",
                      "content": "X = 1\n"}

        def flaky(messages, tools, settings):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise Exception(
                    ToolLoopRoundKTest.TRUNCATED_ESCAPED)
            if calls["n"] == 3:
                return {"content": "", "tool_calls": [
                    _call("write_file", retry_args)]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "done"})]}

        runner = self._runner([], chat_fn=flaky)
        result = runner.run()
        self.assertNotEqual(result.model_terminal, "error")
        retries = [e for e in self._trace(runner)
                   if e["event"] == "transport_retry"]
        self.assertEqual(len(retries), 2)
        first, second = retries
        self.assertEqual(first["attempt"], 1)
        self.assertIsNone(first["retry_call_argument_size"])
        self.assertIsNone(first["failed_call_argument_size_estimate"])
        self.assertEqual(first["size_basis"], "no_call_returned")
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(
            second["retry_call_argument_size"],
            len(json.dumps(retry_args, default=str)))
        self.assertIn(second["size_basis"], (
            "retry_payload",
            "retry_payload_below_write_file_truncation_minimum"))
        for event in retries:
            self.assertTrue(
                event["retry_call_argument_size"] is not None
                or event["size_basis"] == "no_call_returned")


_LOGSTREAM_SPEC_M = _LOGSTREAM_SPEC + (
    "\n"
    "| route | success | errors |\n"
    "|-------|---------|--------|\n"
    "| `POST /ingest/text` | `200` `{\"accepted\": <int>, "
    "\"rejected\": [{\"line\": n, \"error\": str}]}` | `400` body not "
    "an object with a string `text` |\n"
    "| `GET /windows` | `200` `{\"windows\": [<starts>]}` | |\n"
    "| `GET /windows/<start>` | `200` -> the window aggregate | "
    "`400` start not a number |\n"
    "| `GET /records/recent` | `200` `{\"records\": [public views]}` "
    "| `400` bad `limit` |\n"
    "\n"
    "Request bodies: `POST /ingest` takes `{\"record\": {...}}`. "
    "`POST\n"
    "/ingest/text` takes `{\"text\": \"...\"}`.\n"
    "\n"
    "`GET /stats` accepts one query\n"
    "parameter, `source`; any other query parameter is ignored. "
    "`GET /records/recent` accepts one query parameter, `limit` "
    "(a decimal integer); any other query parameter is ignored.\n"
)

_LOGSTREAM_SERVER_M = '''\
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_server(store, host="127.0.0.1", port=0):
    KNOWN = ("/health", "/ingest", "/ingest/text", "/stats",
             "/windows", "/records/recent")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _known(self, path):
            return path in KNOWN or path.startswith("/windows/")

        def _not_allowed(self):
            if self._known(urlparse(self.path).path):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "not found"})

        do_DELETE = _not_allowed
        do_PUT = _not_allowed

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/health":
                self._send(200, {"status": "ok",
                                 "count": store.stats()["count"]})
            elif path == "/stats":
                source = parse_qs(parsed.query).get(
                    "source", [None])[0]
                self._send(200, store.stats(source=source))
            elif path == "/windows":
                self._send(200, {"windows": store.windows()})
            elif path.startswith("/windows/"):
                try:
                    start = float(path[len("/windows/"):])
                    self._send(200, store.window(start))
                except Exception:
                    self._send(400, {"error": "invalid window"})
            elif path == "/records/recent":
                raw = parse_qs(parsed.query).get("limit", [None])[0]
                try:
                    limit = 10 if raw is None else int(raw)
                    self._send(200, {"records": store.recent(limit)})
                except Exception:
                    self._send(400, {"error": "invalid limit"})
            elif self._known(path):
                self._send(405, {"error": "method not allowed"})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if path not in ("/ingest", "/ingest/text"):
                if self._known(path):
                    self._send(405, {"error": "method not allowed"})
                else:
                    self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                self._send(413, {"error": "too large"})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode())
            except Exception:
                self._send(400, {"error": "invalid record"})
                return
            try:
                if path == "/ingest":
                    view = store.ingest(body["record"])
                    self._send(201, view)
                else:
                    if not isinstance(body, dict) or not isinstance(
                            body.get("text"), str):
                        self._send(400, {"error": "invalid record"})
                        return
                    outcome = store.ingest_text(body["text"])
                    self._send(200, {
                        "accepted": len(outcome.accepted),
                        "rejected": outcome.rejected})
            except Exception:
                self._send(400, {"error": "invalid record"})

    return ThreadingHTTPServer((host, port), Handler)
'''


class ToolLoopRoundMTest(unittest.TestCase):
    """Round M mechanics (Round L report 2026-12-25, section 7):
    M1 joint-generation arming, M2 compiler honesty against the
    live contract, M3 P10 reconciliation, M4 final-probe
    bookkeeping on machinery submits.

    Fail-before (at 304cc8d, measured in L): run 116, a 22/22
    tree, never armed -- its t39 submit-point check composed
    fresh wire 25/26 with store 5/16 from 8 turns earlier, and
    the one joint fresh reading (the t60 post-budget probe) was
    hook-excluded by design; the stats-query probes were
    generated 0/4 live because query_param()'s literal-space
    regex cannot match the live contract's line-broken
    "query\\nparameter,"; P10 failed 4/4 probe-side in three
    consecutive rotations while the scorer's text-ingest test
    disagreed 3/4 of the time; the one submitted run (117)
    carried final_probe_state=None.
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    def _write_impl(self, server_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_M if server_source is None
            else server_source)

    def _plan(self, runner):
        return tool_loop._compile_probes(
            runner._spec_sources(), runner._contract_clauses())

    # -- M1a: mixed-generation check re-probes the stale half ----

    def test_m1_mixed_generation_check_reprobes_stale_half(self):
        self._write_impl()
        runner = self._runner([])
        runner.turn = 5
        runner._tool_probe({})
        # Fresh passing wire at t5; store still stamped with a
        # stale failing reading from t2 (run 116's shape).
        runner._probe_last_passed = 25
        runner._probe_last_failed = 1
        runner._wire_probe_turn = 5
        runner._store_probe_last_passed = 5
        runner._store_probe_last_failed = 11
        runner._store_probe_turn = 2
        runner._tests_since_write = 1
        note = runner._post_probe_hook("model")
        # The machinery re-measured the store in the same turn
        # and armed on the joint fresh state.
        self.assertEqual(runner.joint_reprobes, 1)
        reprobes = [e for e in self._trace(runner)
                    if e["event"] == "joint_generation_reprobe"]
        self.assertEqual(len(reprobes), 1)
        self.assertEqual(reprobes[0]["stale_half"], "store")
        checks = [e for e in self._trace(runner)
                  if e["event"] == "submit_point_check"]
        self.assertNotEqual(checks[-1]["store_passed"], 5)
        self.assertTrue(checks[-1]["at_threshold"])
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.submit_point_events), 1)

    # -- M1b: first test after a post-probe edit re-probes -------

    def test_m1_first_test_after_edit_schedules_joint_reprobe(self):
        runner = self._runner([])
        captured = []
        runner._auto_probe = (
            lambda trigger: captured.append(trigger) or "")
        runner._auto_probe_available = lambda: True
        runner._auto_first_test_fired = True
        runner._first_impl_write_turn = 1
        runner._auto_failure_armed = False
        runner._edits_since_probe = 1
        runner._last_joint_probe_turn = 3
        runner._last_edit_turn = 5
        runner._maybe_auto_probe(
            "run_commands",
            {"commands": ["python -m unittest discover -s tests"]},
            "ok", True, [0])
        self.assertEqual(captured, ["first_test_after_edit"])
        # Debounced: a second test in the same edit episode does
        # not re-fire.
        runner._maybe_auto_probe(
            "run_commands",
            {"commands": ["python -m unittest discover -s tests"]},
            "ok", True, [0])
        self.assertEqual(captured, ["first_test_after_edit"])

    # -- M1c: the post-budget final probe can arm + submit -------

    def test_m1_post_budget_final_probe_can_submit(self):
        self._write_impl()
        turns = [
            {"content": "", "tool_calls": [
                _call("run_commands", {
                    "commands": [
                        "python -m unittest discover -s tests"]})]},
            {"content": "", "tool_calls": [
                _call("read_files", {"paths": ["SPEC.md"]})]},
        ]
        runner = self._runner(
            turns, config=ToolLoopConfig(max_turns=2))
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertEqual(result.summary["machinery_submit_count"], 1)
        event = runner.machinery_submits[0]
        self.assertEqual(event["label"], "post_budget_confirmation")
        final = result.summary["final_probe_state"]
        self.assertIsNotNone(final)
        self.assertTrue(final["counted_toward_submit"])
        self.assertEqual(final["label"], "submit_confirmation")

    # -- M2: compiler honesty against the live contract ----------

    def test_m2_compiler_matches_live_contract_text(self):
        candidates = [
            Path.home() / "freetalon-workspace" / "tools"
            / "heldout" / "CONTRACT-C.md",
            Path("/home/seeker/freetalon-workspace/tools/heldout"
                 "/CONTRACT-C.md"),
        ]
        contract_path = next(
            (p for p in candidates if p.is_file()), None)
        if contract_path is None:
            self.skipTest("live held-out CONTRACT-C.md not present")
        sources = [("CONTRACT.md",
                    contract_path.read_text(encoding="utf-8"))]
        plan = tool_loop._compile_probes(sources, [])
        kinds = [p["kind"] for p in plan["probes"]]
        self.assertIn("query_filter", kinds)
        self.assertIn("query_unknown_ignored", kinds)
        self.assertTrue(any(
            p["kind"] == "query_success"
            and p["path"].startswith("/stats?source=")
            for p in plan["probes"]))
        self.assertGreaterEqual(len(plan["probes"]), 28)
        self.assertEqual(
            tool_loop._probe_coverage_gaps(sources, plan), [])

    def test_m2_line_broken_query_param_compiles(self):
        runner = self._runner([])
        plan = self._plan(runner)
        kinds = [p["kind"] for p in plan["probes"]]
        self.assertIn("query_filter", kinds)
        self.assertIn("query_unknown_ignored", kinds)

    def test_m2_coverage_gaps_name_missing_kinds(self):
        runner = self._runner([])
        sources = runner._spec_sources()
        plan = self._plan(runner)
        stripped = {
            "probes": [p for p in plan["probes"]
                       if p["kind"] not in (
                           "query_filter", "query_unknown_ignored")],
            "record": plan["record"], "skipped": plan["skipped"],
        }
        gaps = tool_loop._probe_coverage_gaps(sources, stripped)
        self.assertIn("query_filter", gaps)
        self.assertIn("query_unknown_ignored", gaps)
        self.assertEqual(
            tool_loop._probe_coverage_gaps(sources, plan), [])

    # -- M3: P10 reconciliation -----------------------------------

    def test_m3_p10_body_is_text_envelope_from_wrapped_contract(self):
        runner = self._runner([])
        plan = self._plan(runner)
        p10 = next(p for p in plan["probes"]
                   if p["kind"] == "route_success"
                   and p["method"] == "POST"
                   and p["path"] == "/ingest/text")
        self.assertEqual(set(p10["body"]["data"]), {"text"})
        self.assertEqual(
            p10["expect_values"],
            {"accepted": 1, "rejected_lines": [2, 3]})
        lines = p10["body"]["data"]["text"].split("\n")
        self.assertEqual(len(lines), 3)
        json.loads(lines[0])
        with self.assertRaises(ValueError):
            json.loads(lines[1])
        self.assertEqual(json.loads(lines[2]), {})

    def test_m3_p10_agrees_with_scorer_on_correct_and_wrong(self):
        runner = self._runner([])
        plan = self._plan(runner)
        p10 = next(p for p in plan["probes"]
                   if p["kind"] == "route_success"
                   and p["method"] == "POST"
                   and p["path"] == "/ingest/text")
        # The contract-correct server: the probe passes, exactly
        # as the scorer's test_ingest_text_over_http passes.
        self._write_impl()
        runner._tool_probe({})
        outcomes = {o["id"]: o["outcome"]
                    for o in runner._probe_last_outcomes}
        self.assertEqual(outcomes[p10["id"]], "pass")
        # Run 117's shape (201 for /ingest/text): both the probe
        # and the scorer fail it -- agreement in both directions.
        wrong = _LOGSTREAM_SERVER_M.replace(
            'self._send(200, {\n                        '
            '"accepted": len(outcome.accepted),',
            'self._send(201, {\n                        '
            '"accepted": len(outcome.accepted),')
        self.assertNotEqual(wrong, _LOGSTREAM_SERVER_M)
        self._write_impl(server_source=wrong)
        runner._tool_probe({})
        outcomes = {o["id"]: o["outcome"]
                    for o in runner._probe_last_outcomes}
        self.assertEqual(outcomes[p10["id"]], "fail")

    # -- M4: submit records carry a final probe state -------------

    def test_m4_machinery_submit_records_final_probe_state(self):
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_L)
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_CORRECTED)
        runner = self._runner([])

        def stamp(passed=22, failed=1):
            runner._tests_since_write = 1
            runner._probe_last_passed = passed
            runner._probe_last_failed = failed
            runner._store_probe_last_passed = 16
            runner._store_probe_last_failed = 0

        def confirming_auto_probe(trigger):
            self.assertEqual(trigger, "submit_confirmation")
            return runner._post_probe_hook("auto") or ""

        runner._auto_probe = confirming_auto_probe

        def chat(messages, tools, settings):
            if not runner.submit_point_events:
                stamp()
                runner._post_probe_hook("model")
                return {"content": "", "tool_calls": [
                    _call("read_files", {"paths": ["SPEC.md"]})]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "should not reach"})]}

        runner.chat_fn = chat
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        final = result.summary["final_probe_state"]
        self.assertIsNotNone(final)
        self.assertEqual(final["label"], "submit_confirmation")
        self.assertTrue(final["counted_toward_submit"])
        self.assertEqual(
            final["turn"], runner.machinery_submits[0]["turn"])
        self.assertEqual(
            result.summary["final_probe_turn"], final["turn"])


_DEAD_SERVER_N = '''
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass


def make_server(store, host="127.0.0.1", port=0):
    probe = ThreadingHTTPServer((host, 0), _H)
    addr = probe.server_address
    probe.server_close()

    class _Dead:
        server_address = addr

        def serve_forever(self, *a, **k):
            raise RuntimeError("serve_forever died")

        def shutdown(self):
            pass

        def server_close(self):
            pass

    return _Dead()
'''


class ToolLoopRoundNTest(unittest.TestCase):
    """Round N mechanics (Round M report 2026-12-25, section 7):
    N5 P28/P29 pin reconciliation (CPU rider, built first), N1
    unreconciled probes excluded from arming, N2 repeated
    store-signature repair gate, N3 truncated write_file split,
    N4 construction health check.

    Fail-before (at 2ff407c, measured in M): run 120, scorer
    21/22 + store 16/16, never armed -- wire 26/29 vs a 28/29
    threshold, 2 of the 3 failures from P28/P29 whose aggregate
    template pinned the contract's EMPTY-store example literals
    against a post-ingest state; the exact-keys store signature
    sat unrepaired 41 turns in run 121; error terminals 2/4 on
    second truncations of the same write_file call; run 121's
    wire server died at construction with no server-side
    exception recorded anywhere.
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _trace(self, runner):
        return [json.loads(line) for line in
                Path(self._tmp.name + "-trace", "trace.jsonl")
                .read_text().splitlines()]

    def _write_impl(self, server_source=None, store_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_M if server_source is None
            else server_source)

    def _plan(self, runner):
        return tool_loop._compile_probes(
            runner._spec_sources(), runner._contract_clauses())

    # -- N5: pin reconciliation on the reference server ---------

    def test_n5_reference_battery_29_of_29(self):
        runner = self._runner([])
        plan = self._plan(runner)
        self.assertEqual(len(plan["probes"]), 29)
        self._write_impl()
        runner._tool_probe({})
        outcomes = runner._probe_last_outcomes
        self.assertEqual(len(outcomes), 29)
        failing = [o["id"] for o in outcomes if o["outcome"] != "pass"]
        self.assertEqual(failing, [])

    def test_n5_query_probes_shape_only_template_values_pinned(self):
        runner = self._runner([])
        plan = self._plan(runner)
        for kind in ("query_filter", "query_unknown_ignored"):
            probe = next(p for p in plan["probes"] if p["kind"] == kind)
            # No literal scalar survives in the template: shape only.
            self.assertEqual(
                probe["template"],
                tool_loop._shape_only_template(probe["template"]))
            leaves = []

            def walk(node):
                if isinstance(node, dict):
                    if "$probe" in node:
                        return
                    for v in node.values():
                        walk(v)
                elif isinstance(node, list):
                    for v in node:
                        walk(v)
                else:
                    leaves.append(node)

            if probe["template"] is not None:
                walk(probe["template"])
            self.assertEqual(leaves, [])
        filtered = next(p for p in plan["probes"]
                        if p["kind"] == "query_filter")
        # The value pin is the machinery-known ingested count:
        # POST /ingest + POST /ingest/text accepted = 2 records,
        # both carrying the synthesized record's source.
        self.assertEqual(filtered["expect_values"],
                         {"count": 2, "source": "probe"})
        ignored = next(p for p in plan["probes"]
                       if p["kind"] == "query_unknown_ignored")
        self.assertEqual(ignored["expect_values"],
                         {"count": 2, "source": None})

    # -- N1: unreconciled kinds excluded from arming ------------

    def _stamp_120_shape(self, runner):
        outcomes = []
        for i in range(26):
            outcomes.append({"id": f"P{i+1}", "kind": "route_success",
                             "outcome": "pass", "detail": ""})
        outcomes.append({"id": "PX", "kind": "route_success",
                         "outcome": "fail", "detail": "P24 family"})
        outcomes.append({"id": "P28", "kind": "query_filter",
                         "outcome": "fail", "detail": "unreconciled"})
        outcomes.append({"id": "P29", "kind": "query_unknown_ignored",
                         "outcome": "fail", "detail": "unreconciled"})
        runner._probe_last_outcomes = outcomes
        runner._probe_last_passed = 26
        runner._probe_last_failed = 3
        runner._probe_core_passed = 26
        runner._probe_core_failed = 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0
        runner._tests_since_write = 1

    def test_n1_120_shaped_state_arms_and_submits_on_core(self):
        runner = self._runner([])
        self._stamp_120_shape(runner)
        self.assertEqual(runner._core_wire_counts(), (26, 1))
        note = runner._post_probe_hook("auto")
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.submit_point_events), 1)
        check = [e for e in self._trace(runner)
                 if e["event"] == "submit_point_check"][-1]
        self.assertTrue(check["at_threshold"])
        self.assertEqual(check["wire_full_passed"], 26)
        self.assertEqual(check["wire_full_failed"], 3)
        # Second consecutive core crossing: machinery submits.
        self._stamp_120_shape(runner)
        runner._post_probe_hook("auto")
        self.assertEqual(len(runner.machinery_submits), 1)

    def test_n1_core_below_bar_does_not_arm(self):
        runner = self._runner([])
        self._stamp_120_shape(runner)
        runner._probe_core_passed = 24
        runner._probe_core_failed = 3
        self.assertIsNone(runner._post_probe_hook("auto"))
        self.assertEqual(runner.submit_point_events, [])

    # -- N2: repeated store signature -> injection + gate --------

    def test_n2_repeated_store_signature_injects_and_gates(self):
        buggy = _LOGSTREAM_STORE.replace(
            "REQUIRE_VALUE = False", "REQUIRE_VALUE = True")
        self.assertNotEqual(buggy, _LOGSTREAM_STORE)
        self._write_impl(store_source=buggy)
        runner = self._runner([])
        runner._tool_store_probe()
        self.assertEqual(runner.store_signature_gates, [])
        self.assertEqual(runner._construction_gate_files, set())
        runner._tool_store_probe()
        self.assertEqual(len(runner.store_signature_gates), 1)
        gate = runner.store_signature_gates[0]
        self.assertTrue(gate["injected"])
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/store.py"})
        self.assertTrue(
            (self.root / "tests" / "test_probe_pinned.py").is_file())
        self.assertEqual(len(runner.probe_test_injections), 1)
        # The gate clears on an edit to the implicated file, and
        # the repair re-probe is armed for the next test run.
        runner._tool_edit({
            "path": "freetalon/logstream/store.py",
            "old_text": "REQUIRE_VALUE = True",
            "new_text": "REQUIRE_VALUE = False"})
        self.assertEqual(runner._construction_gate_files, set())
        self.assertTrue(runner._store_gate_repair_pending)
        captured = []
        runner._auto_probe = (
            lambda trigger: captured.append(trigger) or "")
        runner._auto_probe_available = lambda: True
        runner._maybe_auto_probe(
            "run_commands",
            {"commands": ["python -m unittest discover -s tests"]},
            "ok", True, [0])
        self.assertEqual(captured, ["store_gate_repair"])

    # -- N3: truncated write_file split + partial exhaustion -----

    def test_n3_split_payload_halves_join_at_line_boundary(self):
        content = "".join(f"line {i}\n" for i in range(20))
        first, second = tool_loop._split_write_payload(content)
        self.assertEqual(first + second, content)
        self.assertTrue(first.endswith("\n"))
        self.assertTrue(second)

    TRUNCATED_N = (
        'LLM request failed with HTTP 500: {"error":"llama-server '
        'returned invalid tool call arguments for "write_file": '
        'unexpected end of JSON input"}'
    )

    def test_n3_exhaustion_is_partial_budget_not_error(self):
        seen_notes = []

        def always(messages, tools, settings):
            seen_notes.append(
                str(messages[-1].get("content", ""))
                if messages else "")
            raise Exception(self.TRUNCATED_N)

        runner = self._runner([], chat_fn=always)
        result = runner.run()
        self.assertEqual(result.model_terminal, "budget")
        self.assertIn("partial state preserved", result.terminal_detail)
        self.assertEqual(len(runner.truncated_split_exhaustions), 1)
        retries = [e for e in self._trace(runner)
                   if e["event"] == "transport_retry"]
        self.assertEqual(len(retries), 2)
        self.assertEqual(retries[0]["payload_cap_fraction"], 0.5)
        self.assertTrue(retries[0]["split_directive"])
        self.assertTrue(retries[1]["split_directive"])
        self.assertTrue(any("HALF" in n for n in seen_notes))
        self.assertTrue(any("SECOND truncation" in n for n in seen_notes))

    # -- N4: construction health check ---------------------------

    def test_n4_dead_construction_named_and_gated(self):
        self._write_impl(server_source=_DEAD_SERVER_N)
        runner = self._runner([])
        runner._tool_probe({})
        construction = runner._probe_construction
        self.assertFalse(construction["ok"])
        self.assertEqual(construction["failure"],
                         "construction_health_check")
        self.assertIn("serve_forever died",
                      construction["server_exception"])
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/server.py"})
        self.assertIn("health check", runner._gate_reason)
        failures = [e for e in self._trace(runner)
                    if e["event"] == "construction_gate_armed"]
        self.assertTrue(any(e.get("health_check") for e in failures))



class ToolLoopRoundNPlus1Test(unittest.TestCase):
    """Round N+1 mechanics (Round N report 2026-12-25 residuals
    R1-R4 + N5 follow-on): N+1.1 wire-signature repair gate,
    N+1.2 mid-battery disconnect containment, N+1.3 /ingest/text
    shape gate, N+1.4 edit-only restriction on the second
    store-gate firing, N+1.5 deterministic P28/P29 adjudication
    (nested-null pin rewrite; kinds formally retired from
    arming), N+1.6 stagnation termination.

    Fail-before at 90edc98 is recorded in the Round N+1 build
    report (2026-12-25): every test here errors or fails there
    (no wire gate, no containment, no ingest/text gate, no
    edit-only state, nested nulls pinned literally, no
    stagnation machinery).
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, server_source=None, store_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_M if server_source is None
            else server_source)

    # -- N+1.5: pin rewrite + formal retirement ------------------

    def test_nplus15_nested_null_becomes_any_marker(self):
        out = tool_loop._shape_only_template(
            {"first_ts": None, "count": 0, "nested": {"last_ts": None}})
        self.assertEqual(out["first_ts"], {"$probe": "any"})
        self.assertEqual(out["nested"]["last_ts"], {"$probe": "any"})
        self.assertEqual(out["count"], {"$probe": "int"})
        self.assertIsNone(tool_loop._shape_only_template(None))

    def test_nplus15_query_probes_have_no_null_leaf_and_kinds_retired(self):
        runner = self._runner([])
        plan = tool_loop._compile_probes(
            runner._spec_sources(), runner._contract_clauses())
        for kind in ("query_filter", "query_unknown_ignored"):
            probe = next(p for p in plan["probes"] if p["kind"] == kind)
            leaves = []

            def walk(node):
                if isinstance(node, dict):
                    if "$probe" in node:
                        return
                    for v in node.values():
                        walk(v)
                elif isinstance(node, list):
                    for v in node:
                        walk(v)
                else:
                    leaves.append(node)

            if probe["template"] is not None:
                walk(probe["template"])
            self.assertNotIn(None, leaves)
            self.assertIn(kind, tool_loop.UNRECONCILED_PROBE_KINDS)
        adjudication = tool_loop.PROBE_KIND_ADJUDICATION_NPLUS1
        self.assertEqual(adjudication["decision"],
                         "formally retired from arming; execute + report only")

    def test_nplus15_reference_battery_still_29_of_29(self):
        runner = self._runner([])
        self._write_impl()
        runner._tool_probe({})
        failing = [o["id"] for o in runner._probe_last_outcomes
                   if o["outcome"] != "pass"]
        self.assertEqual(failing, [])

    # -- N+1.1: wire-signature gate -------------------------------

    def test_nplus11_wire_signature_repeat_injects_and_gates_server(self):
        self._write_impl()
        runner = self._runner([])
        failing = [
            {"id": "P17", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
            {"id": "P18", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
        ]
        runner._probe_last_outcomes = failing
        self.assertIsNone(runner._note_wire_signature_repeat(failing))
        self.assertEqual(runner.wire_signature_gates, [])
        note = runner._note_wire_signature_repeat(failing)
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.wire_signature_gates), 1)
        self.assertTrue(runner.wire_signature_gates[0]["injected"])
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/server.py"})

    # -- N+1.2: mid-battery containment ---------------------------

    def test_nplus12_disconnect_reprobes_once_then_gates(self):
        self._write_impl()
        runner = self._runner([])
        outcomes = [{"id": "P12", "kind": "route_success",
                     "outcome": "fail",
                     "detail": "probe execution error: "
                               "RemoteDisconnected: Remote end closed"}]
        first = runner._note_mid_battery_disconnect(outcomes)
        self.assertEqual(first[0], "reprobe")
        self.assertEqual(runner._construction_gate_files, set())
        runner._mid_battery_reprobe_done = True
        second = runner._note_mid_battery_disconnect(outcomes)
        self.assertEqual(second[0], "gated")
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/server.py"})
        self.assertIn("RemoteDisconnected", runner._gate_reason)
        self.assertEqual(len(runner.mid_battery_disconnects), 2)

    # -- N+1.3: ingest/text shape gate ----------------------------

    def test_nplus13_ingest_text_shape_gates_then_clears_on_pass(self):
        self._write_impl()
        runner = self._runner([])
        failing = [{"id": "P11", "kind": "route_success",
                    "method": "POST", "path": "/ingest/text",
                    "outcome": "fail",
                    "detail": "status 201 != pinned 200; body is "
                              "list, pinned object shape"}]
        runner._probe_last_outcomes = failing
        note = runner._note_ingest_text_shape(failing)
        self.assertIsNotNone(note)
        self.assertTrue(runner._ingest_text_gate_active)
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/server.py"})
        passing = [dict(failing[0], outcome="pass",
                        detail="status 200 as pinned")]
        cleared = runner._note_ingest_text_shape(passing)
        self.assertIsNotNone(cleared)
        self.assertFalse(runner._ingest_text_gate_active)
        self.assertEqual(runner._construction_gate_files, set())

    # -- N+1.4: edit-only on second store-gate firing -------------

    def test_nplus14_second_store_gate_firing_is_edit_only(self):
        self._write_impl()
        runner = self._runner([])
        failing = [{"id": "S13", "kind": "ingest_text_mixed",
                    "outcome": "fail",
                    "detail": "rejected is tuple, pinned list"}]
        runner._store_probe_last_outcomes = failing
        runner._note_store_signature_repeat(failing)
        runner._note_store_signature_repeat(failing)
        self.assertEqual(runner._store_gate_fire_count, 1)
        self.assertIsNone(runner._edit_only_file)
        # Gate cleared by an edit (signature state reset), then
        # the same signature repeats at two probe points again.
        runner._store_gate_signature = None
        runner._note_store_signature_repeat(failing)
        self.assertEqual(runner._store_gate_fire_count, 2)
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/store.py")
        # The edit the restriction waits for lifts it.
        runner._record_write(
            self.root / "freetalon" / "logstream" / "store.py",
            _LOGSTREAM_STORE + "\n# repair\n", "ok",
            before=_LOGSTREAM_STORE)
        self.assertIsNone(runner._edit_only_file)

    # -- N+1.6: stagnation termination ----------------------------

    def test_nplus16_flat_core_three_points_terminates_and_banks(self):
        runner = self._runner([])
        for turn in (5, 9, 14):
            runner.turn = turn
            fired = runner._note_stagnation(20, False)
        self.assertTrue(fired)
        terminal = runner._stagnation_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertIn("partial state banked", terminal[1])
        self.assertIn("flat at 20", terminal[1])

    def test_nplus16_moving_core_does_not_terminate(self):
        runner = self._runner([])
        for turn, total in ((5, 18), (9, 20), (14, 22)):
            runner.turn = turn
            self.assertFalse(runner._note_stagnation(total, False))
        self.assertIsNone(runner._stagnation_terminal())

    # -- H4-D2: stagnation exemption at flat-at-maximum -----------
    # Diagnosis h4-draw2-diagnosis-2026-12-31.md Slice 2: for a
    # finished small task, flat-at-maximum (core_total == the
    # generated probe set's total, every generated core probe
    # passing) is the steady state, not stuck. The terminator
    # must exempt it exactly as it exempts at_threshold; flat
    # BELOW the maximum still terminates.

    def test_h4d2_flat_at_maximum_all_green_does_not_terminate(self):
        runner = self._runner([])
        for turn in (5, 9, 14):
            runner.turn = turn
            fired = runner._note_stagnation(5, False, generated_total=5)
            self.assertFalse(fired)
        self.assertIsNone(runner._stagnation_terminal())
        self.assertEqual(runner.stagnation_events, [])

    def test_h4d2_flat_below_maximum_still_terminates(self):
        runner = self._runner([])
        for turn in (5, 9, 14):
            runner.turn = turn
            fired = runner._note_stagnation(4, False, generated_total=5)
        self.assertTrue(fired)
        terminal = runner._stagnation_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertIn("flat at 4", terminal[1])

    def test_h4d2_flat_at_zero_with_no_generated_probes_still_terminates(self):
        # An empty generated set (0 == 0) is not "all probes
        # passing": there is nothing to be finished with, so the
        # exemption must not apply.
        runner = self._runner([])
        for turn in (5, 9, 14):
            runner.turn = turn
            fired = runner._note_stagnation(0, False, generated_total=0)
        self.assertTrue(fired)

    def test_h4d2_exemption_not_sticky_after_drop_below_maximum(self):
        runner = self._runner([])
        for turn in (5, 9, 14):
            runner.turn = turn
            self.assertFalse(
                runner._note_stagnation(5, False, generated_total=5))
        for turn in (18, 22, 26):
            runner.turn = turn
            fired = runner._note_stagnation(4, False, generated_total=5)
        self.assertTrue(fired)



class ToolLoopRoundNPlus2Test(unittest.TestCase):
    """Round N+2 mechanics (Round N+2 design 2026-12-25):
    N+2.1 handler-exception capture (run 126's log_message ->
    log_info AttributeError, reproduced in the design), N+2.3
    S13 tuple-vs-list type naming, N+2.2 disconnect escalation
    ladder (L2 edit-only / L3 route isolation / L4 terminal),
    priced against run 127's recorded 7-event sequence.

    Fail-before at b9fe314 is recorded in the Round N+2 build
    report (2026-12-25): every test here fails or errors there
    (server_exception null by construction, S13 detail values
    only, no gate counter / escalations / route map / terminal).
    """

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, server_source=None, store_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_M if server_source is None
            else server_source)

    def _crash_server(self):
        src = _LOGSTREAM_SERVER_M.replace(
            "def log_message(self, fmt, *args):\n            pass",
            "def log_message(self, fmt, *args):\n"
            "            self.log_info(\"%s %s %s\", self.command, "
            "self.path, self._status)")
        self.assertNotEqual(src, _LOGSTREAM_SERVER_M)
        return src

    def _tuple_store(self):
        src = _LOGSTREAM_STORE.replace(
            "return TextIngestOutcome(accepted=accepted, "
            "rejected=rejected)",
            "return TextIngestOutcome(accepted=tuple(accepted), "
            "rejected=tuple(rejected))")
        self.assertNotEqual(src, _LOGSTREAM_STORE)
        return src

    # -- N+2.1: handler-exception capture -------------------------

    def test_nplus21_handler_crash_named_in_construction(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        construction = runner._probe_construction
        self.assertFalse(construction["ok"])
        self.assertEqual(construction["failure"],
                         "construction_health_check")
        exc = construction["server_exception"]
        self.assertIsNotNone(exc)
        self.assertIn("AttributeError", exc)
        self.assertIn("log_info", exc)
        self.assertGreaterEqual(
            construction["handler_exception_count"], 1)
        self.assertEqual(
            len(construction["handler_exceptions"]),
            construction["handler_exception_count"])
        self.assertLessEqual(len(exc), 4000)
        self.assertIn("runner_stderr_tail", construction)
        # The gate reason names the class + the implicated frame.
        self.assertIn("AttributeError", runner._gate_reason)
        self.assertIn("server.py", runner._gate_reason)
        self.assertEqual(runner._construction_gate_files,
                         {"freetalon/logstream/server.py"})

    def test_nplus21_construction_repro_pinned_case_injected(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        pinned = self.root / "tests" / "test_probe_pinned.py"
        self.assertTrue(pinned.is_file())
        content = pinned.read_text()
        self.assertIn("test_wire_construction_health", content)
        self.assertIn("GET /health", content)
        self.assertTrue(any(
            e.get("construction_repro")
            for e in runner.probe_test_injections))

    def test_nplus21_clean_handler_guard(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_probe({})
        construction = runner._probe_construction
        self.assertTrue(construction["ok"])
        self.assertIsNone(construction.get("server_exception"))

    def test_nplus21_serve_forever_crash_still_captured(self):
        self._write_impl(server_source=_DEAD_SERVER_N)
        runner = self._runner([])
        runner._tool_probe({})
        construction = runner._probe_construction
        self.assertFalse(construction["ok"])
        self.assertIn("serve_forever died",
                      construction["server_exception"])

    # -- N+2.3: S13 type naming ------------------------------------

    def test_nplus23_tuple_store_s13_detail_names_type(self):
        self._write_impl(store_source=self._tuple_store())
        runner = self._runner([])
        runner._tool_store_probe()
        s13 = next(o for o in runner._store_probe_last_outcomes
                   if o["id"] == "S13")
        self.assertEqual(s13["outcome"], "fail")
        self.assertIn("type=tuple (expected list)", s13["detail"])

    def test_nplus23_gate_names_representation_and_pins_types(self):
        self._write_impl(store_source=self._tuple_store())
        runner = self._runner([])
        runner._tool_store_probe()
        runner._tool_store_probe()
        self.assertEqual(len(runner.store_signature_gates), 1)
        gate = runner.store_signature_gates[0]
        self.assertIn("tuple", gate["representation_defect"])
        self.assertIn("representation defect", runner._gate_reason)
        self.assertIn("type=tuple", runner._gate_reason)
        pinned = self.root / "tests" / "test_probe_pinned.py"
        content = pinned.read_text()
        self.assertIn(
            "assertIsInstance(outcome.rejected, list)", content)
        self.assertIn(
            "assertIsInstance(outcome.accepted, list)", content)

    def test_nplus23_list_store_s13_passes_guard(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_store_probe()
        s13 = next(o for o in runner._store_probe_last_outcomes
                   if o["id"] == "S13")
        self.assertEqual(s13["outcome"], "pass")

    def test_nplus23_keyerror_store_reports_exception_not_type(self):
        src = _LOGSTREAM_STORE.replace(
            "return TextIngestOutcome(accepted=accepted, "
            "rejected=rejected)",
            "raise KeyError('value')")
        self.assertNotEqual(src, _LOGSTREAM_STORE)
        self._write_impl(store_source=src)
        runner = self._runner([])
        runner._tool_store_probe()
        s13 = next(o for o in runner._store_probe_last_outcomes
                   if o["id"] == "S13")
        self.assertEqual(s13["outcome"], "fail")
        self.assertIn("KeyError", s13["detail"])
        self.assertNotIn("type=tuple", s13["detail"])

    # -- N+2.2: disconnect escalation ladder ------------------------

    def _disc(self, ids=("P24", "P25", "P26")):
        return [{"id": pid, "kind": "route_success",
                 "outcome": "fail",
                 "detail": "probe execution error: "
                           "RemoteDisconnected: Remote end closed"}
                for pid in ids]

    def _gated_runner(self):
        self._write_impl()
        runner = self._runner([])
        first = runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(first[0], "reprobe")
        runner._mid_battery_reprobe_done = True
        return runner

    def test_nplus22_l2_second_gate_is_edit_only_on_server(self):
        runner = self._gated_runner()
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 1)
        self.assertIsNone(runner._edit_only_file)
        self.assertEqual(runner.mid_battery_escalations, [])
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 2)
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/server.py")
        esc = runner.mid_battery_escalations[-1]
        self.assertEqual(esc["level"], "edit_only")
        self.assertEqual(esc["gate_count"], 2)
        self.assertIsNone(esc["displaced_edit_only_file"])
        # The server edit the restriction waits for lifts it.
        runner._record_write(
            self.root / "freetalon" / "logstream" / "server.py",
            _LOGSTREAM_SERVER_M + "\n# repair\n", "ok",
            before=_LOGSTREAM_SERVER_M)
        self.assertIsNone(runner._edit_only_file)

    def test_nplus22_l3_third_gate_route_isolation(self):
        runner = self._gated_runner()
        for _ in range(3):
            runner._note_mid_battery_disconnect(self._disc())
        esc = runner.mid_battery_escalations[-1]
        self.assertEqual(esc["level"], "route_isolation")
        self.assertEqual(esc["gate_count"], 3)
        route_map = runner._disconnect_route_map
        self.assertTrue(route_map)
        self.assertEqual(esc["route_map"], route_map)
        # The reference server answers every pinned route.
        self.assertTrue(all(
            v.get("outcome") == "ok" for v in route_map.values()))

    def test_nplus22_l4_sixth_gate_terminal(self):
        runner = self._gated_runner()
        for _ in range(5):
            runner._note_mid_battery_disconnect(self._disc())
        self.assertIsNone(runner._disconnect_terminal())
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 6)
        terminal = runner._disconnect_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertIn("disconnect_escalation_exhausted", terminal[1])

    def test_nplus22_single_disconnect_negative_control(self):
        self._write_impl()
        runner = self._runner([])
        first = runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(first[0], "reprobe")
        self.assertEqual(runner._mid_battery_gate_count, 0)
        self.assertEqual(runner.mid_battery_escalations, [])
        self.assertIsNone(runner._disconnect_terminal())

    def test_nplus22_store_edit_only_displaced_is_recorded(self):
        runner = self._gated_runner()
        runner._edit_only_file = "freetalon/logstream/store.py"
        runner._note_mid_battery_disconnect(self._disc())
        runner._note_mid_battery_disconnect(self._disc())
        esc = runner.mid_battery_escalations[-1]
        self.assertEqual(esc["level"], "edit_only")
        self.assertEqual(esc["displaced_edit_only_file"],
                         "freetalon/logstream/store.py")
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/server.py")

    def test_nplus22_replay_run127_sequence(self):
        # Run 127's recorded mid_battery_disconnects (result JSON
        # c-13ffb97-run127): 1 rebuild_reprobe_once + 6 gate_server
        # events at turns 21/21/30/36/48/51/60.
        recorded = [
            (21, ["P24", "P25", "P26"]),
            (21, ["P24", "P25", "P26"]),
            (30, ["P24", "P25", "P26"]),
            (36, ["P10", "P11", "P14", "P24", "P25", "P26"]),
            (48, ["P10", "P11", "P14", "P24", "P25", "P26"]),
            (51, ["P24", "P25", "P26"]),
            (60, ["P24", "P25", "P26"]),
        ]
        self._write_impl()
        runner = self._runner([])
        for turn, ids in recorded:
            runner.turn = turn
            result = runner._note_mid_battery_disconnect(
                self._disc(tuple(ids)))
            if result is not None and result[0] == "reprobe":
                # The caller performs the rebuild re-probe; the
                # disconnect survived it in run 127.
                runner._mid_battery_reprobe_done = True
        self.assertEqual(runner._mid_battery_gate_count, 6)
        levels = [(e["gate_count"], e["level"])
                  for e in runner.mid_battery_escalations]
        # SUPERSEDED in part by N+4.4 (Round N+4): the gate
        # CLOCK terminates the run at the first post-t45 gate
        # (gate 4, turn 48) instead of waiting for gate 6;
        # later gates still count but the terminal level is
        # terminal_first_late_gate. Gate count and the budget
        # terminal itself are unchanged.
        self.assertEqual(levels, [(2, "edit_only"),
                                  (3, "route_isolation"),
                                  (4, "terminal_first_late_gate")])
        terminal = runner._disconnect_terminal()
        self.assertIsNotNone(terminal)
        self.assertIn("disconnect_escalation_exhausted", terminal[1])



class ToolLoopRoundNplus3Test(unittest.TestCase):
    """Round N+3 mechanics (Round N+3 design in the Round N+2
    rotation report 2026-12-25): ACTS-only -- N+3.1 write-time
    attribute-existence refusal/revert, N+3.2 single-cause
    store-signature collapse, N+3.3 budget-aware escalation,
    N+3.4 construction-repeat prohibition, N+3.5 per-id
    signature splitting. Fail-before at a24b164 is recorded in
    the Round N+3 build report (2026-12-25): no attr refusals,
    no collapse, gate 2 carried no route map, no construction
    block, no split signatures there."""

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, server_source=None, store_source=None):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(
            _LOGSTREAM_STORE if store_source is None else store_source)
        (package / "server.py").write_text(
            _LOGSTREAM_SERVER_M if server_source is None
            else server_source)

    def _server_path(self):
        return self.root / "freetalon" / "logstream" / "server.py"

    def _store_path(self):
        return self.root / "freetalon" / "logstream" / "store.py"

    # -- N+3.1: write-time attribute-existence act ----------------

    def test_nplus31_undefined_self_attr_edit_refused_and_reverted(self):
        self._write_impl()
        runner = self._runner([])
        before = self._server_path().read_text()
        result = runner._tool_edit({
            "path": "freetalon/logstream/server.py",
            "old_text": "        def log_message(self, fmt, *args):\n            pass",
            "new_text": "        def log_message(self, fmt, *args):\n            self._log(fmt)",
        })
        self.assertIn("refused and reverted by machinery", result)
        self.assertIn("_log", result)
        # Reverted: the file on disk is byte-identical.
        self.assertEqual(self._server_path().read_text(), before)
        self.assertEqual(len(runner.attr_write_refusals), 1)
        ev = runner.attr_write_refusals[0]
        self.assertEqual(ev["attrs"], ["_log"])
        self.assertEqual(ev["edit_only_target"], "_log")
        self.assertEqual(runner._attr_edit_only_target["attr"], "_log")

    def test_nplus31_server_attr_edit_refused(self):
        # Run 130's shape: handler delegating to self.server.<attr>
        # the stdlib server does not carry.
        self._write_impl()
        runner = self._runner([])
        before = self._server_path().read_text()
        result = runner._tool_edit({
            "path": "freetalon/logstream/server.py",
            "old_text": "        def log_message(self, fmt, *args):\n            pass",
            "new_text": "        def log_message(self, fmt, *args):\n            self.server.log_message(fmt)",
        })
        self.assertIn("refused and reverted by machinery", result)
        self.assertIn("server.log_message", result)
        self.assertEqual(self._server_path().read_text(), before)

    def test_nplus31_defined_and_stdlib_attrs_allowed(self):
        self._write_impl()
        runner = self._runner([])
        # self._send is defined on the class; self.log_message is
        # defined on the class itself. Both edits land.
        r1 = runner._tool_edit({
            "path": "freetalon/logstream/server.py",
            "old_text": "        def log_message(self, fmt, *args):\n            pass",
            "new_text": "        def log_message(self, fmt, *args):\n            self._send(200, {})",
        })
        self.assertNotIn("refused", r1)
        self.assertEqual(runner.attr_write_refusals, [])
        # A full write of the clean reference server also lands.
        r2 = runner._tool_write({
            "path": "freetalon/logstream/server.py",
            "content": _LOGSTREAM_SERVER_M,
        })
        self.assertNotIn("refused", r2)
        self.assertEqual(runner.attr_write_refusals, [])

    def test_nplus31_fix_defining_attr_lands(self):
        self._write_impl()
        runner = self._runner([])
        result = runner._tool_edit({
            "path": "freetalon/logstream/server.py",
            "old_text": "        def log_message(self, fmt, *args):\n            pass",
            "new_text": ("        def _log(self, fmt, *args):\n"
                         "            pass\n\n"
                         "        def log_message(self, fmt, *args):\n"
                         "            self._log(fmt)"),
        })
        self.assertNotIn("refused", result)
        self.assertIn("def _log", self._server_path().read_text())
        self.assertEqual(runner.attr_write_refusals, [])

    # -- N+3.2: single-cause store-signature collapse -------------

    def _keyerror_outcomes(self, n=11):
        return [{"id": f"S{i}", "kind": "store", "outcome": "fail",
                 "detail": "ingest_text probe raised KeyError: 'value'"}
                for i in range(2, 2 + n)]

    def test_nplus32_collapse_on_four_plus_identical(self):
        self._write_impl()
        runner = self._runner([])
        note = runner._note_store_signature_repeat(
            self._keyerror_outcomes())
        self.assertIsNotNone(note)
        self.assertIn("collapse", note)
        collapsed = runner._collapsed_store_signature
        self.assertIsNotNone(collapsed)
        self.assertEqual(collapsed["exception"], "KeyError: 'value'")
        self.assertEqual(collapsed["file"],
                         "freetalon/logstream/store.py")
        self.assertEqual(collapsed["expires_turn"], runner.turn + 6)
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/store.py")
        self.assertTrue(runner._store_gate_repair_pending)
        self.assertEqual(len(runner.store_collapse_events), 1)

    def test_nplus32_three_identical_do_not_collapse(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes(3))
        self.assertIsNone(runner._collapsed_store_signature)
        self.assertEqual(runner.store_collapse_events, [])

    def test_nplus32_other_file_edit_refused_store_edit_lands(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        refused = runner._tool_write({
            "path": "freetalon/logstream/server.py",
            "content": _LOGSTREAM_SERVER_M + "\n# elsewhere\n",
        })
        self.assertIn("collapsed store signature", refused)
        landed = runner._tool_write({
            "path": "freetalon/logstream/store.py",
            "content": _LOGSTREAM_STORE + "\n# repair\n",
        })
        self.assertNotIn("refused", landed)

    def test_nplus32_collapse_clears_on_passing_probes(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        self.assertIsNotNone(runner._collapsed_store_signature)
        runner._note_store_signature_repeat(
            [{"id": "S2", "kind": "store", "outcome": "pass",
              "detail": ""}])
        # A passing (non-failing) probe set clears the collapse
        # only via the empty-failing path; feed an all-pass set.
        runner._note_store_signature_repeat(
            [{"id": "S2", "kind": "store", "outcome": "pass",
              "detail": ""},
             {"id": "S3", "kind": "store", "outcome": "pass",
              "detail": ""}])
        self.assertIsNone(runner._collapsed_store_signature)

    def test_nplus32_wire_displacement_refused(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        failing = [
            {"id": "P17", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
            {"id": "P18", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
        ]
        runner._note_wire_signature_repeat(failing)
        note = runner._note_wire_signature_repeat(failing)
        self.assertIsNotNone(note)
        self.assertIn("displacement", note)
        self.assertIn("refused", note)
        self.assertEqual(runner.wire_signature_gates, [])
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/store.py")
        self.assertTrue(any(
            e.get("action") == "wire_displacement_refused"
            for e in runner.store_collapse_events))

    def test_nplus32_ladder_displacement_refused(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        disc = [{"id": "P24", "kind": "route_success",
                 "outcome": "fail",
                 "detail": "probe execution error: "
                           "RemoteDisconnected: Remote end closed"}]
        first = runner._note_mid_battery_disconnect(disc)
        self.assertEqual(first[0], "reprobe")
        runner._mid_battery_reprobe_done = True
        runner._note_mid_battery_disconnect(disc)
        runner._note_mid_battery_disconnect(disc)
        self.assertEqual(runner._mid_battery_gate_count, 2)
        # The ladder did NOT take edit-only away from the store.
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/store.py")
        self.assertTrue(any(
            e.get("action") == "ladder_displacement_refused"
            for e in runner.store_collapse_events))

    # -- N+3.3: budget-aware escalation ---------------------------

    def _disc(self, ids=("P24", "P25", "P26")):
        return [{"id": pid, "kind": "route_success",
                 "outcome": "fail",
                 "detail": "probe execution error: "
                           "RemoteDisconnected: Remote end closed"}
                for pid in ids]

    def _gated_runner(self):
        self._write_impl()
        runner = self._runner([])
        first = runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(first[0], "reprobe")
        runner._mid_battery_reprobe_done = True
        return runner

    def test_nplus33_gate2_delivers_route_map_with_edit_only(self):
        runner = self._gated_runner()
        runner._note_mid_battery_disconnect(self._disc())
        self.assertIsNone(runner._disconnect_route_map)
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 2)
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/server.py")
        route_map = runner._disconnect_route_map
        self.assertTrue(route_map)
        esc = [e for e in runner.mid_battery_escalations
               if e["level"] == "edit_only"][-1]
        self.assertEqual(esc["route_map"], route_map)
        self.assertTrue(all(
            v.get("outcome") == "ok" for v in route_map.values()))

    def test_nplus33_late_gate2_terminates_banking_state(self):
        # SUPERSEDED in part by N+4.4 (Round N+4): the first
        # post-t45 disconnect gate now terminates at gate
        # count 1, before gate 2 can fire. The N+3.3 terminal
        # outcome (budget terminal, state banked) is preserved;
        # the firing level is terminal_first_late_gate.
        runner = self._gated_runner()
        runner.turn = 50
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 1)
        terminal = runner._disconnect_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertTrue(any(
            e["level"] == "terminal_first_late_gate"
            for e in runner.mid_battery_escalations))

    def test_nplus33_early_gate2_does_not_terminate(self):
        runner = self._gated_runner()
        runner.turn = 20
        runner._note_mid_battery_disconnect(self._disc())
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 2)
        self.assertIsNone(runner._disconnect_terminal())
        self.assertFalse(any(
            e["level"] == "terminal_late_gate"
            for e in runner.mid_battery_escalations))

    # -- N+3.4: construction-repeat prohibition -------------------

    def _crash_server(self):
        src = _LOGSTREAM_SERVER_M.replace(
            "def log_message(self, fmt, *args):\n            pass",
            "def log_message(self, fmt, *args):\n"
            "            self.log_info(\"%s\", self.command)")
        self.assertNotEqual(src, _LOGSTREAM_SERVER_M)
        return src

    def test_nplus34_second_identical_construction_failure_blocks(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        self.assertIsNone(runner._construction_blocked)
        runner._tool_probe({})
        blocked = runner._construction_blocked
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["file"],
                         "freetalon/logstream/server.py")
        self.assertIn("AttributeError", blocked["exception"])
        self.assertIn("log_info", blocked["exception"])
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/server.py")
        self.assertEqual(len(runner.construction_repeat_events), 1)

    def test_nplus34_reprobe_without_edit_executes_zero_times(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        runner._tool_probe({})
        self.assertIsNotNone(runner._construction_blocked)
        runner._construction_reprobe_pending.add(
            "freetalon/logstream/server.py")
        before = runner.probe_auto_invocations
        result = runner._maybe_construction_reprobe(True)
        self.assertIsNone(result)
        self.assertEqual(runner.probe_auto_invocations, before)
        self.assertEqual(
            runner._construction_blocked["blocked_reprobes"], 1)

    def test_nplus34_edit_to_implicated_file_lifts_block(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        runner._tool_probe({})
        self.assertIsNotNone(runner._construction_blocked)
        runner._record_write(
            self._server_path(),
            self._crash_server() + "\n# repair\n", "ok",
            before=self._crash_server())
        self.assertIsNone(runner._construction_blocked)

    def test_nplus34_single_failure_does_not_block(self):
        self._write_impl(server_source=self._crash_server())
        runner = self._runner([])
        runner._tool_probe({})
        self.assertIsNone(runner._construction_blocked)
        self.assertEqual(runner.construction_repeat_events, [])

    # -- N+3.5: per-id signature splitting ------------------------

    def _bundle(self):
        return [{"id": pid, "kind": "store", "outcome": "fail",
                 "detail": "missing required key(s): value"}
                for pid in ("S2", "S4", "S5", "S6")]

    def test_nplus35_second_bundle_repeat_splits_per_id(self):
        self._write_impl()
        runner = self._runner([])
        bundle = self._bundle()
        runner._note_store_signature_repeat(bundle)
        runner._note_store_signature_repeat(bundle)
        self.assertEqual(runner.split_signatures, [])
        runner._note_store_signature_repeat(bundle)
        self.assertEqual(len(runner.split_signatures), 4)
        ids = sorted(e["id"] for e in runner.split_signatures)
        self.assertEqual(ids, ["S2", "S4", "S5", "S6"])
        for entry in runner.split_signatures:
            self.assertEqual(entry["edit_only_file"],
                             "freetalon/logstream/store.py")
            self.assertEqual(entry["pinned_test"], entry["id"])
            self.assertEqual(entry["kind"], "store")

    def test_nplus35_first_occurrence_does_not_split(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._bundle())
        self.assertEqual(runner.split_signatures, [])

    def test_nplus35_wire_bundle_splits_too(self):
        self._write_impl()
        runner = self._runner([])
        failing = [
            {"id": "P17", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
            {"id": "P18", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
            {"id": "P19", "kind": "wrong_method", "outcome": "fail",
             "detail": "status 404 != pinned 405"},
        ]
        for _ in range(3):
            runner._note_wire_signature_repeat(failing)
        # Three occurrences of the same bundle = first sighting
        # plus two repeats: the split fires on the second repeat.
        self.assertEqual(len(runner.split_signatures), 3)
        self.assertTrue(all(
            e["kind"] == "wire" for e in runner.split_signatures))
        self.assertTrue(all(
            e["edit_only_file"] == "freetalon/logstream/server.py"
            for e in runner.split_signatures))


class ToolLoopRoundNplus4Test(unittest.TestCase):
    """Round N+4 (N+4.1-N+4.5): ACTS-only follow-through.
    Fail-before at 4b61deb is recorded in the Round N+4 build
    report (2026-12-25): no collapse execution events or watch,
    no refusal breaker, arming counted wrong-method probes
    per-probe, late termination waited for gate count 2, and a
    repeated store bundle kept gating as a bundle there."""

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(_LOGSTREAM_SERVER_M)

    def _store_path(self):
        return self.root / "freetalon" / "logstream" / "store.py"

    def _keyerror_outcomes(self, n=11):
        return [{"id": f"S{i}", "kind": "store", "outcome": "fail",
                 "detail": "ingest_text probe raised KeyError: 'value'"}
                for i in range(2, 2 + n)]

    # -- N+4.1: collapse executes --------------------------------

    def test_nplus41_collapse_stamps_execution_and_watch(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        collapsed = runner._collapsed_store_signature
        self.assertIsNotNone(collapsed)
        self.assertIn("line_range", collapsed)
        self.assertEqual(len(runner.collapse_execution_events), 1)
        ev = runner.collapse_execution_events[0]
        self.assertEqual(ev["action"], "collapse_executed")
        self.assertEqual(ev["window_turns"], 3)
        self.assertIsNotNone(runner._collapse_watch)
        self.assertEqual(runner._collapse_watch["file"],
                         "freetalon/logstream/store.py")

    def test_nplus41_no_edit_within_3_turns_terminates(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        runner.turn = 2
        self.assertIsNone(runner._collapse_terminal())
        runner.turn = 3
        terminal = runner._collapse_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertIn("collapse-window termination", terminal[1])
        self.assertTrue(runner._collapse_terminated)

    def test_nplus41_repair_edit_inside_window_prevents_termination(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        runner.turn = 1
        runner._record_write(
            self._store_path(), _LOGSTREAM_STORE + "\n# repair\n",
            "ok", before=_LOGSTREAM_STORE)
        self.assertIsNone(runner._collapse_watch)
        runner.turn = 10
        self.assertIsNone(runner._collapse_terminal())

    def test_nplus41_collapse_does_not_expire_unused(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        runner.turn = 7  # past the 6-turn expiry
        self.assertIsNone(runner._collapse_active())  # restriction lifts
        terminal = runner._collapse_terminal()  # but the run ends
        self.assertIsNotNone(terminal)

    # -- N+4.2: refusal-loop breaker ------------------------------

    def _breaker_runner(self):
        self._write_impl()
        runner = self._runner([])
        runner._edit_only_file = "freetalon/logstream/store.py"
        calls = []
        runner._tool_store_probe = lambda: calls.append("store") or "ok"
        runner._tool_probe = lambda args: calls.append("wire") or "ok"
        return runner, calls

    def test_nplus42_third_identical_refusal_fires_breaker(self):
        runner, calls = self._breaker_runner()
        for _ in range(2):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(runner.refusal_breaker_events, [])
        runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        self.assertEqual(calls, ["store", "wire"])
        self.assertEqual(runner._breaker_file,
                         "freetalon/logstream/store.py")
        self.assertEqual(runner._breaker_until_turn, runner.turn + 3)

    def test_nplus42_differing_calls_do_not_fire_breaker(self):
        # SUPERSEDED in part by Round N+6 (N+6.1), 2026-12-25:
        # the N+4.2 premise "differing calls never fire the
        # breaker" is exactly the run-142 residual N+6.1 prices
        # -- the GLOBAL consecutive-refusal streak now attempts
        # the breaker at >= 3 regardless of key identity. What
        # survives of the original premise: the PER-KEY path
        # does not fire on differing calls. The single event
        # below is the global attempt (trigger stamped), aimed
        # at the standing edit-only file.
        runner, calls = self._breaker_runner()
        runner._refuse("repeat_call", "x", call_hash="a")
        runner._refuse("repeat_call", "x", call_hash="b")
        runner._refuse("repeat_call", "x", call_hash="a")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(
            event["trigger"], "global_consecutive_streak")
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(calls, ["store", "wire"])

    def test_nplus42_no_restriction_no_breaker(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_store_probe = lambda: "ok"
        runner._tool_probe = lambda args: "ok"
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(runner.refusal_breaker_events, [])
        self.assertIsNone(runner._breaker_file)

    # -- N+4.3: per-test arming for the wrong-method class --------

    def _arming_runner(self, outcomes, core_passed, core_failed):
        self._write_impl()
        runner = self._runner([])
        runner._probe_last_outcomes = outcomes
        runner._probe_core_passed = core_passed
        runner._probe_core_failed = core_failed
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0
        return runner

    def test_nplus43_seven_wrong_method_probes_count_as_one_test(self):
        outcomes = (
            [{"id": f"P{i}", "kind": "route_success",
              "outcome": "pass", "detail": ""} for i in range(20)]
            + [{"id": f"P{i}", "kind": "wrong_method",
                "outcome": "fail",
                "detail": "status 404 != pinned 405"}
               for i in range(17, 24)])
        runner = self._arming_runner(outcomes, 20, 7)
        self.assertEqual(runner._core_wire_counts(), (20, 1))
        self.assertEqual(runner._wrong_method_failed_probes, 7)

    def test_nplus43_sole_wrong_method_fail_arms(self):
        # Run 137's shape: 25 passed / 2 failed, both failures
        # the one wrong-method test -- missed arming by 1 probe
        # at 4b61deb; per-test accounting arms it.
        outcomes = (
            [{"id": f"P{i}", "kind": "route_success",
              "outcome": "pass", "detail": ""} for i in range(25)]
            + [{"id": "P24", "kind": "wrong_method",
                "outcome": "fail", "detail": "status 404 != 405"},
               {"id": "P25", "kind": "unknown_route",
                "outcome": "fail", "detail": "status 404 != 405"}])
        runner = self._arming_runner(outcomes, 25, 2)
        self.assertEqual(runner._core_wire_counts(), (25, 1))
        self.assertTrue(runner._probe_state_at_threshold())

    # -- H4-D1: relative submit-point arming bar ----------------

    def _threshold_runner(self, wire_passed, wire_failed,
                          store_passed, store_failed):
        runner = self._runner([])
        runner._probe_last_outcomes = []
        runner._probe_last_passed = wire_passed
        runner._probe_last_failed = wire_failed
        runner._store_probe_last_passed = store_passed
        runner._store_probe_last_failed = store_failed
        return runner

    def test_h4d1_wire3_store0_arms(self):
        # r3 shape from H4 draw 2: wire 3/3, no store probes
        # generated. The absolute 23/16 bar returned False.
        runner = self._threshold_runner(3, 0, 0, 0)
        self.assertTrue(runner._probe_state_at_threshold())

    def test_h4d1_wire4_of5_does_not_arm(self):
        # t2 negative control: wire 4/5 must NOT arm.
        runner = self._threshold_runner(4, 1, 0, 0)
        self.assertFalse(runner._probe_state_at_threshold())

    def test_h4d1_large_set_still_arms(self):
        runner = self._threshold_runner(23, 0, 16, 0)
        self.assertTrue(runner._probe_state_at_threshold())
        runner = self._threshold_runner(22, 1, 16, 0)
        self.assertTrue(runner._probe_state_at_threshold())

    def test_h4d1_failing_store_blocks_arming(self):
        runner = self._threshold_runner(23, 0, 15, 1)
        self.assertFalse(runner._probe_state_at_threshold())
        runner = self._threshold_runner(3, 0, 2, 1)
        self.assertFalse(runner._probe_state_at_threshold())

    def test_h4d1_zero_wire_does_not_arm(self):
        runner = self._threshold_runner(0, 0, 0, 0)
        self.assertFalse(runner._probe_state_at_threshold())

    def test_h4d1_submit_point_hook_arms_small_set(self):
        runner = self._runner([])
        runner._tests_since_write = 1
        note = runner._maybe_arm_submit_point(3, 0, 0, 0)
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.submit_point_events), 1)

    # -- H4-E1: test-verdict fallback for probe-less tasks -------
    # Diagnosis h4-followup-e-diagnosis-2026-12-31.md: probe-keyed
    # submit machinery is blind to the probe-less task class (CLI
    # contracts pin no server/store, so _probe_target() is None,
    # zero probes are generated, and D1/D2 are unreachable). E1
    # adds a test-verdict fallback active ONLY when
    # _probe_target() is None: two consecutive green verdicts arm
    # then machinery-submit; a flat failing verdict plus a
    # repeat-refusal / no-write streak banks an early budget
    # terminal instead of burning to max_turns.

    def _probeless_runner(self):
        runner = self._runner([])
        runner._probe_target = lambda: None
        runner._tests_since_write = 1
        return runner

    @staticmethod
    def _verdict(ran, failures, errors=0, exit_code=0, turn=1):
        return {"ran": ran, "failures": failures,
                "errors": errors, "exit_code": exit_code,
                "turn": turn, "command": "python -m unittest"}

    def test_h4e_probeless_two_green_verdicts_machinery_submit(self):
        runner = self._probeless_runner()
        runner.turn = 5
        runner._last_task_test_verdict = self._verdict(14, 0, turn=5)
        self.assertTrue(runner._test_verdict_at_threshold())
        note = runner._probeless_test_verdict_hook("test")
        self.assertIsNotNone(note)
        self.assertEqual(len(runner.submit_point_events), 1)
        self.assertEqual(runner.machinery_submits, [])
        runner.turn = 6
        runner._last_task_test_verdict = self._verdict(14, 0, turn=6)
        runner._probeless_test_verdict_hook("test")
        self.assertEqual(len(runner.machinery_submits), 1)
        self.assertEqual(
            runner.machinery_submits[0]["plan_status"],
            "submitted_by_machinery")
        terminal = runner._machinery_submit_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "submit")

    def test_h4e_probeless_failing_verdict_never_arms(self):
        # Negative control, the exact d1 run3 shape: ran 18,
        # failures 1 -- fed twice it must NEVER arm or submit.
        runner = self._probeless_runner()
        for turn in (22, 23):
            runner.turn = turn
            runner._last_task_test_verdict = self._verdict(
                18, 1, exit_code=1, turn=turn)
            self.assertFalse(runner._test_verdict_at_threshold())
            runner._probeless_test_verdict_hook("test")
        self.assertEqual(runner.submit_point_events, [])
        self.assertEqual(runner.machinery_submits, [])
        self.assertIsNone(runner._machinery_submit_terminal())

    def test_h4e_probeless_repeat_refusal_streak_banks_early_budget(self):
        runner = self._probeless_runner()
        runner._record_write(
            self.root / "freetalon" / "logstream" / "store.py",
            "x = 1\n", "ok")
        for turn in (10, 14, 18):
            runner.turn = turn
            runner._last_task_test_verdict = self._verdict(
                18, 1, exit_code=1, turn=turn)
            runner._probeless_test_verdict_hook("test")
        runner.turn = 20
        runner._consecutive_refusals = 34
        terminal = runner._probeless_budget_terminal()
        self.assertIsNotNone(terminal)
        self.assertEqual(terminal[0], "budget")
        self.assertIn("partial state banked", terminal[1])
        self.assertIn("probe-less", terminal[1])
        self.assertLess(runner.turn, runner.config.max_turns)

    def test_h4e_probe_target_present_unchanged(self):
        runner = self._runner([])
        runner._probe_target = lambda: {
            "server_module": "freetalon.logstream.server",
            "store_module": "freetalon.logstream.store"}
        runner._tests_since_write = 1
        for turn in (5, 6):
            runner.turn = turn
            runner._last_task_test_verdict = self._verdict(
                14, 0, turn=turn)
            self.assertIsNone(
                runner._probeless_test_verdict_hook("test"))
        self.assertEqual(runner.submit_point_events, [])
        self.assertEqual(runner.machinery_submits, [])
        self.assertEqual(runner.probeless_verdict_checks, 0)

    def test_nplus43_second_failing_test_still_blocks(self):
        outcomes = (
            [{"id": f"P{i}", "kind": "route_success",
              "outcome": "pass", "detail": ""} for i in range(25)]
            + [{"id": "P24", "kind": "wrong_method",
                "outcome": "fail", "detail": "status 404 != 405"},
               {"id": "P25", "kind": "wrong_method",
                "outcome": "fail", "detail": "status 404 != 405"},
               {"id": "P26", "kind": "route_success",
                "outcome": "fail", "detail": "status 500"}])
        runner = self._arming_runner(outcomes, 25, 3)
        self.assertEqual(runner._core_wire_counts(), (25, 2))
        self.assertFalse(runner._probe_state_at_threshold())

    # -- N+4.4: gate clock, not gate count -------------------------

    def _disc(self, ids=("P24", "P25", "P26")):
        return [{"id": pid, "kind": "route_success",
                 "outcome": "fail",
                 "detail": "probe execution error: "
                           "RemoteDisconnected: Remote end closed"}
                for pid in ids]

    def _gated_runner(self):
        self._write_impl()
        runner = self._runner([])
        first = runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(first[0], "reprobe")
        runner._mid_battery_reprobe_done = True
        return runner

    def test_nplus44_first_post_t45_gate_terminates(self):
        runner = self._gated_runner()
        runner.turn = 50
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 1)
        self.assertIsNotNone(runner._disconnect_terminal())
        self.assertTrue(any(
            e["level"] == "terminal_first_late_gate"
            for e in runner.mid_battery_escalations))

    def test_nplus44_pre_t45_gate_does_not_terminate(self):
        runner = self._gated_runner()
        runner.turn = 45
        runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(runner._mid_battery_gate_count, 1)
        self.assertIsNone(runner._disconnect_terminal())

    # -- N+4.5: split executes on the store bundle -----------------

    def _bundle(self):
        return [{"id": pid, "kind": "store", "outcome": "fail",
                 "detail": "missing required key(s): value"}
                for pid in ("S2", "S4", "S5", "S6")]

    def test_nplus45_bundle_repeat_auto_collapses_and_ungates(self):
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._bundle())
        runner._note_store_signature_repeat(self._bundle())
        # Bundle gate removed the same turn; single-cause
        # collapse auto-invoked by the repeat itself.
        self.assertIsNone(runner._store_gate_signature)
        self.assertEqual(len(runner.bundle_gate_removals), 1)
        collapsed = runner._collapsed_store_signature
        self.assertIsNotNone(collapsed)
        self.assertEqual(collapsed["ids"], ["S2", "S4", "S5", "S6"])
        self.assertEqual(collapsed["file"],
                         "freetalon/logstream/store.py")
        self.assertTrue(collapsed["auto_from_bundle"])
        self.assertEqual(runner._edit_only_file,
                         "freetalon/logstream/store.py")

    def test_nplus45_bundle_gate_does_not_rearm(self):
        self._write_impl()
        runner = self._runner([])
        for _ in range(3):
            runner._note_store_signature_repeat(self._bundle())
        self.assertIsNone(runner._store_gate_signature)
        # The bundle arm is pre-empted by the N+4.5 guard in
        # the same turn it would fire: it never persists.
        self.assertEqual(runner._store_gate_fire_count, 1)

    def test_nplus45_first_occurrence_still_gates_as_before(self):
        # N+3 semantics preserved: a first sighting neither
        # gates (the gate needs a consecutive repeat) nor
        # collapses nor removes anything.
        self._write_impl()
        runner = self._runner([])
        runner._note_store_signature_repeat(self._bundle())
        self.assertIsNone(runner._store_gate_signature)
        self.assertIsNone(runner._collapsed_store_signature)
        self.assertEqual(runner.bundle_gate_removals, [])


class ToolLoopRoundNplus5Test(unittest.TestCase):
    """Round N+5 (N+5.1-N+5.3): priced residuals of rotation
    138-141 only. Fail-before at 13e3e86 is recorded in the
    Round N+5 build report (2026-12-25): the breaker disarmed
    itself after its first no-file miss, a counted completion
    with no model test execution never scheduled a second, and
    late acts expired past the budget."""

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(_LOGSTREAM_SERVER_M)

    def _store_path(self):
        return self.root / "freetalon" / "logstream" / "store.py"

    def _server_path(self):
        return self.root / "freetalon" / "logstream" / "server.py"

    def _probed_runner(self):
        self._write_impl()
        runner = self._runner([])
        calls = []
        runner._tool_store_probe = lambda: calls.append("store") or "ok"
        runner._tool_probe = lambda args: calls.append("wire") or "ok"
        return runner, calls

    # -- N+5.1: breaker fires on >=3, cannot disarm itself ------

    def test_nplus51_breaker_fires_above_three(self):
        runner, calls = self._probed_runner()
        runner._edit_only_file = "freetalon/logstream/store.py"
        runner._refusal_key_streak = 5
        runner._last_refusal_key = "abc"
        runner._fire_refusal_breaker("abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        self.assertEqual(calls, ["store", "wire"])
        self.assertEqual(runner._refusal_key_streak, 0)

    def test_nplus51_no_file_attempt_resets_streak_and_rearms(self):
        runner, calls = self._probed_runner()
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        # No gate ever stood, nothing written: no file can be
        # derived, but the attempt itself resets the streak --
        # at 13e3e86 the streak climbed past 3 and the == 3
        # guard could never fire again.
        self.assertEqual(runner.refusal_breaker_events, [])
        self.assertEqual(
            len(runner.refusal_breaker_no_file_attempts), 1)
        self.assertEqual(runner._refusal_key_streak, 0)
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(
            len(runner.refusal_breaker_no_file_attempts), 2)
        self.assertEqual(runner._refusal_key_streak, 0)
        self.assertEqual(calls, [])

    def test_nplus51_breaker_derives_file_from_most_recent_gate(self):
        runner, calls = self._probed_runner()
        runner.wire_signature_gates.append({
            "turn": 10, "signature_ids": ["P24"],
            "implicated_files": ["freetalon/logstream/store.py"],
            "injected": False})
        runner.ingest_text_gates.append({
            "turn": 23, "probe_id": "P11",
            "implicated_files": ["freetalon/logstream/server.py"],
            "injected": False})
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(event["file"],
                         "freetalon/logstream/server.py")
        self.assertEqual(event["derived_from"], "ingest_text_gate")
        self.assertEqual(runner._breaker_file,
                         "freetalon/logstream/server.py")
        self.assertEqual(calls, ["store", "wire"])

    def test_nplus51_breaker_falls_back_to_most_edited_file(self):
        runner, calls = self._probed_runner()
        # A gate stood but carried no implicated files.
        runner.store_signature_gates.append({
            "turn": 3, "signature_ids": ["S2"],
            "implicated_files": [], "injected": False})
        runner._record_write(
            self._store_path(), _LOGSTREAM_STORE, "ok")
        runner._record_write(
            self._server_path(), _LOGSTREAM_SERVER_M, "ok")
        runner._record_write(
            self._store_path(), _LOGSTREAM_STORE + "\n# x\n", "ok",
            before=_LOGSTREAM_STORE)
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(event["file"],
                         "freetalon/logstream/store.py")
        self.assertEqual(event["derived_from"], "most_edited_file")

    # -- N+5.2: machinery runs its own second completion --------

    def _stamp_threshold(self, runner, tests=0):
        runner._tests_since_write = tests
        runner._probe_last_passed, runner._probe_last_failed = 26, 1
        runner._store_probe_last_passed = 16
        runner._store_probe_last_failed = 0

    def test_nplus52_first_completion_schedules_machinery_second(self):
        runner = self._runner([])
        self._stamp_threshold(runner, tests=0)
        # Run 141 t19 shape: counted check at the passing state,
        # no model test execution since the last write. At
        # 13e3e86 the hook returned silently and nothing was
        # scheduled; the second completion arrived post-budget.
        self.assertIsNone(runner._post_probe_hook("auto"))
        self.assertTrue(runner._machinery_second_pending)
        self.assertEqual(runner.machinery_second_scheduled, 1)
        self.assertEqual(runner._submit_point_consecutive, 1)
        self.assertEqual(runner.submit_point_events, [])
        self.assertFalse(runner._machinery_submit_requested)

    def test_nplus52_machinery_executes_second_and_submits(self):
        runner = self._runner([])
        self._stamp_threshold(runner, tests=0)
        runner._post_probe_hook("auto")

        def wire(args):
            runner._probe_last_passed = 26
            runner._probe_last_failed = 1
            return "ok"

        def store():
            runner._store_probe_last_passed = 16
            runner._store_probe_last_failed = 0
            return "ok"

        runner._tool_probe = wire
        runner._tool_store_probe = store
        runner.turn = 20
        runner._execute_machinery_second_completion()
        self.assertEqual(runner.machinery_second_executed, 1)
        self.assertFalse(runner._machinery_second_pending)
        self.assertTrue(runner._machinery_submit_requested)
        self.assertEqual(len(runner.machinery_submits), 1)

    def test_h4r4_machinery_second_submit_stamps_submit_point(self):
        # H4-R4, the exact h4-r3 draw-3 shape (result JSON
        # h4-r3-d458bbd8-run3): turn 8 idle-streak auto-probe reads
        # wire 3/3 + store 0/0 with test_executions 0, so the first
        # counted completion takes the N+5.2 machinery-second path
        # (schedules its own confirmation, stamps NO submit-point
        # event); turn 9 the machinery executes the second
        # completion and submits. At 5780ab9 the record carried
        # machinery_submit_count=1 with submit_point_armed_count=0
        # and submit_point_events=[] -- the submit fired with no
        # arming event stamped. After the fix the machinery submit
        # stamps the arming event (turn = the first completion's
        # turn, 8) so armed count and submit count agree.
        runner = self._runner([])
        runner.turn = 8
        runner._tests_since_write = 0
        runner._probe_last_passed, runner._probe_last_failed = 3, 0
        runner._store_probe_last_passed = 0
        runner._store_probe_last_failed = 0
        self.assertIsNone(runner._post_probe_hook("auto"))
        self.assertTrue(runner._machinery_second_pending)
        self.assertEqual(runner.submit_point_events, [])

        def wire(args):
            runner._probe_last_passed = 3
            runner._probe_last_failed = 0
            return "ok"

        def store():
            runner._store_probe_last_passed = 0
            runner._store_probe_last_failed = 0
            return "ok"

        runner._tool_probe = wire
        runner._tool_store_probe = store
        runner.turn = 9
        runner._execute_machinery_second_completion()
        self.assertEqual(len(runner.machinery_submits), 1)
        self.assertEqual(len(runner.submit_point_events), 1)
        event = runner.submit_point_events[0]
        self.assertEqual(event["turn"], 8)
        self.assertEqual(event["wire_passed"], 3)
        self.assertEqual(event["wire_failed"], 0)
        self.assertEqual(event["store_passed"], 0)
        self.assertEqual(event["store_failed"], 0)
        self.assertEqual(
            runner.machinery_submits[0]["armed_turn"], 8)
        self.assertEqual(
            len(runner.submit_point_events),
            len(runner.machinery_submits))

    def test_nplus52_second_completion_submits_in_run_loop(self):
        self._write_impl()
        runner = self._runner([])

        def fake_auto_probe(trigger):
            self.assertEqual(trigger, "machinery_second_completion")
            return runner._post_probe_hook("auto") or ""

        runner._auto_probe = fake_auto_probe

        def chat(messages, tools, settings):
            if not runner.machinery_second_completion_events:
                self._stamp_threshold(runner, tests=0)
                runner._post_probe_hook("auto")
                return {"content": "", "tool_calls": [
                    _call("read_files", {"paths": ["SPEC.md"]})]}
            return {"content": "", "tool_calls": [
                _call("give_up", {"reason": "should not reach"})]}

        runner.chat_fn = chat
        result = runner.run()
        self.assertEqual(result.model_terminal, "submit")
        self.assertIn("submitted_by_machinery",
                      result.terminal_detail)
        self.assertEqual(runner.machinery_second_executed, 1)

    def test_nplus52_drop_below_threshold_cancels_second(self):
        runner = self._runner([])
        self._stamp_threshold(runner, tests=0)
        runner._post_probe_hook("auto")
        self.assertTrue(runner._machinery_second_pending)
        self._stamp_threshold(runner, tests=0)
        runner._probe_last_passed, runner._probe_last_failed = 20, 7
        runner._post_probe_hook("auto")
        self.assertFalse(runner._machinery_second_pending)
        self.assertEqual(runner._submit_point_consecutive, 0)

    # -- N+5.3: late acts land inside the budget ----------------

    def _late_runner(self):
        return self._runner(
            [], config=ToolLoopConfig(max_turns=60))

    def _keyerror_outcomes(self, n=11):
        return [{"id": f"S{i}", "kind": "store", "outcome": "fail",
                 "detail": "ingest_text probe raised KeyError: 'value'"}
                for i in range(2, 2 + n)]

    def test_nplus53_late_collapse_executes_at_fire_time(self):
        self._write_impl()
        runner = self._late_runner()
        runner.turn = 58  # collapse window would expire at t64
        runner._note_store_signature_repeat(
            self._keyerror_outcomes())
        self.assertIsNotNone(runner._collapsed_store_signature)
        self.assertEqual(len(runner.late_act_events), 1)
        self.assertEqual(runner.late_act_events[0]["act"],
                         "collapse_watch")
        self.assertIsNotNone(runner._late_terminal_result)
        self.assertTrue(runner._collapse_terminated)

    def test_nplus53_mid_budget_collapse_does_not_execute_early(self):
        self._write_impl()
        runner = self._late_runner()
        runner.turn = 10
        runner._note_store_signature_repeat(
            self._keyerror_outcomes())
        self.assertEqual(runner.late_act_events, [])
        self.assertIsNone(runner._late_terminal_result)
        self.assertIsNotNone(runner._collapse_watch)

    def test_nplus53_late_bundle_collapse_executes_at_fire_time(self):
        self._write_impl()
        runner = self._late_runner()
        runner.turn = 58
        bundle = [{"id": pid, "kind": "store", "outcome": "fail",
                   "detail": "missing required key(s): value"}
                  for pid in ("S2", "S4", "S5", "S6")]
        runner._note_store_signature_repeat(bundle)
        runner._note_store_signature_repeat(bundle)
        self.assertEqual(len(runner.bundle_gate_removals), 1)
        self.assertIsNotNone(runner._collapsed_store_signature)
        self.assertTrue(any(
            e["act"] == "bundle_auto_collapse"
            for e in runner.late_act_events))
        self.assertIsNotNone(runner._late_terminal_result)

    def _disc(self, ids=("P24", "P25", "P26")):
        return [{"id": pid, "kind": "route_success",
                 "outcome": "fail",
                 "detail": "probe execution error: "
                           "RemoteDisconnected: Remote end closed"}
                for pid in ids]

    def test_nplus53_late_gate_executes_at_fire_time(self):
        self._write_impl()
        runner = self._late_runner()
        first = runner._note_mid_battery_disconnect(self._disc())
        self.assertEqual(first[0], "reprobe")
        runner._mid_battery_reprobe_done = True
        runner.turn = 58  # first post-t45 gate, 2 turns remain
        runner._note_mid_battery_disconnect(self._disc())
        self.assertTrue(runner._disconnect_terminated)
        self.assertTrue(any(
            e["act"] == "late_gate_termination"
            for e in runner.late_act_events))
        self.assertIsNotNone(runner._late_terminal_result)
        self.assertEqual(runner._late_terminal_result,
                         runner._disconnect_terminal())

    def test_nplus53_gate_with_budget_remaining_not_immediate(self):
        self._write_impl()
        runner = self._late_runner()
        runner._note_mid_battery_disconnect(self._disc())
        runner._mid_battery_reprobe_done = True
        runner.turn = 50  # post-t45 gate, 10 turns remain
        runner._note_mid_battery_disconnect(self._disc())
        self.assertTrue(runner._disconnect_terminated)
        self.assertEqual(runner.late_act_events, [])
        self.assertIsNone(runner._late_terminal_result)



if __name__ == "__main__":
    unittest.main()
_LOGSTREAM_SERVER_NPLUS6_BROKEN = _LOGSTREAM_SERVER_M.replace(
    "        def log_message(self, fmt, *args):\n"
    "            pass",
    "        def log_message(self, fmt, *args):\n"
    "            sys.stderr.write(fmt % args)")


class ToolLoopRoundNplus6Test(unittest.TestCase):
    """Round N+6 (N+6.1-N+6.3): priced residuals of rotation
    142-145 only. Fail-before at 89984e8 is recorded in the
    Round N+6 build report (2026-12-25): the breaker keyed
    per identical call stayed silent while run 142's global
    refusal streak hit 3; run 143's breaker restricted
    server.py while its standing collapse demanded store.py;
    run 145's wire probes ran 0 tests at consecutive probe
    points and the machinery priced the state as wire 0/0."""

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self, server=_LOGSTREAM_SERVER_M):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(server)

    def _probed_runner(self):
        self._write_impl()
        runner = self._runner([])
        calls = []
        runner._tool_store_probe = lambda: calls.append("store") or "ok"
        runner._tool_probe = lambda args: calls.append("wire") or "ok"
        return runner, calls

    def _keyerror_outcomes(self, n=11):
        return [{"id": f"S{i}", "kind": "store", "outcome": "fail",
                 "detail": "ingest_text probe raised KeyError: 'value'"}
                for i in range(2, 2 + n)]

    # -- N+6.1: breaker attempts on the global streak -----------

    def test_nplus61_global_streak_fires_on_distinct_calls(self):
        runner, calls = self._probed_runner()
        runner.ingest_text_gates.append({
            "turn": 23, "probe_id": "P11",
            "implicated_files": ["freetalon/logstream/server.py"],
            "injected": False})
        runner._refuse("repeat_run", "x", call_hash="h1")
        runner._refuse("repeat_run", "x", call_hash="h2")
        self.assertEqual(runner.refusal_breaker_events, [])
        # Run 142 t34 shape: the third DISTINCT refused call
        # takes the global consecutive count to 3. At 89984e8
        # the per-key streak never reached 3 and the breaker
        # stayed silent.
        runner._refuse("repeat_run", "x", call_hash="h3")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(
            event["trigger"], "global_consecutive_streak")
        self.assertEqual(
            event["file"], "freetalon/logstream/server.py")
        self.assertEqual(event["derived_from"], "ingest_text_gate")
        self.assertEqual(
            runner._breaker_file, "freetalon/logstream/server.py")
        self.assertEqual(calls, ["store", "wire"])

    def test_nplus61_global_no_file_attempt_recorded_and_rearms(self):
        runner, calls = self._probed_runner()
        for i in range(3):
            runner._refuse("repeat_run", "x", call_hash=f"g{i}")
        # No gate ever stood: the attempt is a no-file attempt,
        # stamped with the global trigger, and the global streak
        # restarts so the next 3 distinct refusals attempt again.
        self.assertEqual(runner.refusal_breaker_events, [])
        self.assertEqual(
            len(runner.refusal_breaker_no_file_attempts), 1)
        attempt = runner.refusal_breaker_no_file_attempts[0]
        self.assertEqual(
            attempt["trigger"], "global_consecutive_streak")
        self.assertEqual(runner._global_refusal_streak, 0)
        for i in range(3, 6):
            runner._refuse("repeat_run", "x", call_hash=f"g{i}")
        self.assertEqual(
            len(runner.refusal_breaker_no_file_attempts), 2)
        self.assertEqual(calls, [])

    def test_nplus61_per_key_attempt_restarts_global_streak(self):
        runner, calls = self._probed_runner()
        runner._edit_only_file = "freetalon/logstream/store.py"
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        # The identical-call attempt consumed the streak: no
        # second (global) attempt on the same refusal.
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        self.assertEqual(
            runner.refusal_breaker_events[0]["trigger"],
            "identical_call")
        self.assertEqual(runner._global_refusal_streak, 0)
        runner._refuse("repeat_call", "x", call_hash="abc")
        runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        # The third refusal since the per-key attempt is a
        # distinct call: the global streak reaches 3 and the
        # breaker attempts again, on the global trigger.
        runner._refuse("repeat_call", "x", call_hash="xyz")
        self.assertEqual(len(runner.refusal_breaker_events), 2)
        self.assertEqual(
            runner.refusal_breaker_events[1]["trigger"],
            "global_consecutive_streak")

    # -- N+6.2: breaker / collapse file coherence ---------------

    def test_nplus62_breaker_coheres_with_standing_collapse_watch(self):
        runner, calls = self._probed_runner()
        runner.ingest_text_gates.append({
            "turn": 23, "probe_id": "P11",
            "implicated_files": ["freetalon/logstream/server.py"],
            "injected": False})
        # Run 143 shape: the collapse watch stands (created the
        # same turn) while the signature slot the old breaker
        # read does not carry it; gate derivation alone would
        # aim the breaker at server.py.
        runner._collapse_watch = {
            "turn": runner.turn,
            "file": "freetalon/logstream/store.py",
            "exception": "KeyError: 'value'",
        }
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(
            event["derived_from"], "collapsed_signature")
        self.assertEqual(
            runner._breaker_file, "freetalon/logstream/store.py")

    def test_nplus62_collapse_created_same_turn_repoints_breaker(self):
        runner, calls = self._probed_runner()
        runner.ingest_text_gates.append({
            "turn": 23, "probe_id": "P11",
            "implicated_files": ["freetalon/logstream/server.py"],
            "injected": False})
        for _ in range(3):
            runner._refuse("repeat_call", "x", call_hash="abc")
        self.assertEqual(
            runner._breaker_file, "freetalon/logstream/server.py")
        # The collapse is created later in the same turn; the
        # standing breaker restriction re-points at the
        # collapsed file instead of expiring aimed elsewhere.
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        self.assertEqual(
            runner._breaker_file, "freetalon/logstream/store.py")
        self.assertEqual(len(runner.breaker_coherence_events), 1)
        coherence = runner.breaker_coherence_events[0]
        self.assertEqual(
            coherence["breaker_file"],
            "freetalon/logstream/server.py")
        self.assertEqual(
            coherence["collapse_file"],
            "freetalon/logstream/store.py")
        event = runner.refusal_breaker_events[0]
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(
            event["cohered_from_file"],
            "freetalon/logstream/server.py")

    # -- N+6.3: probe starvation is a defect ---------------------

    def test_nplus63_second_starved_probe_point_fires_defect(self):
        # Run 145 shape: server.py's handler references sys
        # without importing it -- every request raises, the
        # construction cannot answer, and the wire probes run
        # zero of the generated tests.
        self._write_impl(server=_LOGSTREAM_SERVER_NPLUS6_BROKEN)
        runner = self._runner([])
        runner._tool_probe({})
        self.assertEqual(runner.probe_history[-1]["run"], 0)
        self.assertGreater(runner.probe_history[-1]["generated"], 0)
        self.assertEqual(runner.probe_starvation_events, [])
        text = runner._tool_probe({})
        self.assertEqual(runner.probe_history[-1]["run"], 0)
        self.assertEqual(len(runner.probe_starvation_events), 1)
        event = runner.probe_starvation_events[0]
        self.assertEqual(event["defect"], "probe_starvation")
        self.assertEqual(
            event["file"], "freetalon/logstream/server.py")
        self.assertEqual(event["consecutive_starved_points"], 2)
        self.assertEqual(
            runner._edit_only_file, "freetalon/logstream/server.py")
        self.assertIn("probe-starvation defect", text)

    def test_nplus63_healthy_probes_never_starve(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_probe({})
        runner._tool_probe({})
        self.assertGreater(runner.probe_history[-1]["run"], 0)
        self.assertEqual(runner.probe_starvation_events, [])
class ToolLoopRoundNplus7Test(unittest.TestCase):
    """Round N+7 (N+7.1): priced residuals of rotation 146-149
    only. Run 147's collapse was created FIRST (store.py) and
    the per-key breaker fired ~0.7s later on server.py
    (derived_from="ingest_text_gate") -- the fire-time
    resolution in _fire_refusal_breaker ran BEFORE the
    breaker's own store reprobe created the collapse, so the
    stamped event never saw it. Run 149's probe-starvation
    restriction pinned server.py at t15 and the t15 collapse
    demanding store.py never re-pointed it, because the only
    collapse-creation coherence path covered the breaker."""

    GOAL = ToolLoopRoundJTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC_M)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    def _write_impl(self):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        (package / "server.py").write_text(_LOGSTREAM_SERVER_M)

    def _keyerror_outcomes(self, n=11):
        return [{"id": f"S{i}", "kind": "store", "outcome": "fail",
                 "detail": "ingest_text probe raised KeyError: 'value'"}
                for i in range(2, 2 + n)]

    def _starve(self, runner):
        runner.construction_failures.append({
            "source": "wire",
            "implicated_files": ["freetalon/logstream/server.py"],
            "error": "construction health check failed",
            "server_exception": "boom",
        })
        runner._append_probe_history(
            {"run": 0, "generated": 29, "turn": runner.turn})
        return runner._append_probe_history(
            {"run": 0, "generated": 29, "turn": runner.turn})

    # -- N+7.1 (a): run 147 ordering ----------------------------

    def test_nplus71_breaker_reprobe_created_collapse_governs_fire(self):
        self._write_impl()
        runner = self._runner([])
        runner.ingest_text_gates.append({
            "turn": 23, "probe_id": "P11",
            "implicated_files": ["freetalon/logstream/server.py"],
            "injected": False})

        def store_probe():
            # Run 147 trace lines 90-93: the collapse is created
            # DURING the breaker's own store reprobe, after the
            # pre-reprobe file resolution has already run.
            runner._note_store_signature_repeat(
                self._keyerror_outcomes())
            return "ok"

        runner._tool_store_probe = store_probe
        runner._tool_probe = lambda args: "ok"
        for _ in range(3):
            runner._refuse("construction_gate", "x", call_hash="abc")
        self.assertEqual(len(runner.refusal_breaker_events), 1)
        event = runner.refusal_breaker_events[0]
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(
            event["derived_from"], "collapsed_signature")
        self.assertEqual(
            runner._breaker_file, "freetalon/logstream/store.py")
        self.assertEqual(len(runner.restriction_coherence_events), 1)
        coherence = runner.restriction_coherence_events[0]
        self.assertEqual(coherence["source"], "refusal_breaker")
        self.assertEqual(
            coherence["from_file"], "freetalon/logstream/server.py")
        self.assertEqual(
            coherence["collapse_file"], "freetalon/logstream/store.py")

    # -- N+7.1 (b): run 149 ordering ----------------------------

    def test_nplus71_collapse_repoints_standing_starvation_restriction(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_store_probe = lambda: "ok"
        runner._tool_probe = lambda args: "ok"
        self._starve(runner)
        self.assertEqual(len(runner.probe_starvation_events), 1)
        self.assertEqual(
            runner._edit_only_file, "freetalon/logstream/server.py")
        # The collapse is created later in the same turn (run
        # 149: starvation line 50, collapse line 58); the
        # standing starvation restriction re-points with it.
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        self.assertEqual(
            runner._edit_only_file, "freetalon/logstream/store.py")
        event = runner.probe_starvation_events[0]
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(
            event["cohered_from_file"],
            "freetalon/logstream/server.py")
        self.assertEqual(len(runner.restriction_coherence_events), 1)
        coherence = runner.restriction_coherence_events[0]
        self.assertEqual(coherence["source"], "probe_starvation")
        self.assertEqual(
            coherence["collapse_file"], "freetalon/logstream/store.py")

    def test_nplus71_starvation_fires_onto_standing_collapse(self):
        self._write_impl()
        runner = self._runner([])
        runner._tool_store_probe = lambda: "ok"
        runner._tool_probe = lambda args: "ok"
        runner._note_store_signature_repeat(self._keyerror_outcomes())
        self.assertEqual(
            runner._standing_collapse_file(),
            "freetalon/logstream/store.py")
        self._starve(runner)
        self.assertEqual(len(runner.probe_starvation_events), 1)
        event = runner.probe_starvation_events[0]
        self.assertEqual(
            event["file"], "freetalon/logstream/store.py")
        self.assertEqual(
            event["cohered_from_file"],
            "freetalon/logstream/server.py")
        self.assertEqual(
            runner._edit_only_file, "freetalon/logstream/store.py")
        self.assertEqual(len(runner.restriction_coherence_events), 1)

class ToolLoopH4D4ProbeSalienceTest(unittest.TestCase):
    """H4-D4 (draw-2 diagnosis slice 4): a machinery probe that
    records a connection drop (RemoteDisconnected -- the server
    accepted the connection and closed it without responding)
    must be surfaced to the model as a NAMED defect signal in the
    probe note text, not left as one generic FAIL line among many.
    Draw-2 evidence: h4-t2's wire probe P1 recorded
    RemoteDisconnected from turn 9 onward and the model never
    acted on it for 16 turns.

    Fail-before (at 0a569c9): no _connection_drop_probe_note
    exists and neither _tool_probe nor _auto_probe renders a
    connection-drop signal. Pass-after: the signal names the
    dropped probe(s), says handler crash / not a status mismatch,
    and ordinary probe failures get no such signal (negative
    control)."""

    GOAL = ToolLoopRoundGTest.GOAL

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        package = self.root / "freetalon" / "logstream"
        package.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(_LOGSTREAM_SPEC)

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, turns, **kw):
        return ToolLoopRunner(
            self.root, self.GOAL,
            settings=LLMSettings(model="stub"),
            chat_fn=kw.pop("chat_fn", None) or _scripted(turns),
            trace_path=Path(self._tmp.name + "-trace") / "trace.jsonl",
            **kw,
        )

    _DROP_OUTCOME = {
        "id": "P1", "method": "GET", "path": "/stats",
        "outcome": "fail",
        "detail": "probe execution error: RemoteDisconnected: "
                  "Remote end closed connection without response",
    }

    def test_connection_drop_note_names_defect(self):
        runner = self._runner([])
        note = runner._connection_drop_probe_note([self._DROP_OUTCOME])
        self.assertIsNotNone(note)
        self.assertIn("CONNECTION-DROP DEFECT SIGNAL", note)
        self.assertIn("P1", note)
        self.assertIn("RemoteDisconnected", note)
        self.assertIn("dropped it without responding", note)
        self.assertIn("handler crash", note)
        self.assertIn("not a status mismatch", note)

    def test_connection_drop_note_negative_control(self):
        runner = self._runner([])
        ordinary = [
            {"id": "P1", "method": "GET", "path": "/stats",
             "outcome": "fail", "detail": "status 500 != pinned 200"},
            {"id": "P2", "method": "GET", "path": "/health",
             "outcome": "fail",
             "detail": "body.count: 1 != pinned 2"},
            {"id": "P3", "method": "GET", "path": "/health",
             "outcome": "pass", "detail": "status 200 as pinned"},
        ]
        self.assertIsNone(runner._connection_drop_probe_note(ordinary))
        self.assertIsNone(runner._connection_drop_probe_note([]))

    def _stub_auto_probe(self, runner, outcomes):
        def fake_wire(args):
            runner._probe_last_outcomes = outcomes
            runner._probe_last_passed = 0
            runner._probe_last_failed = len(outcomes)
            lines = ["Machinery contract probes -- stubbed wire text"]
            for o in outcomes:
                if o["outcome"] != "pass":
                    lines.append(
                        f"FAIL {o['id']} {o['method']} {o['path']} "
                        f"-- {o['detail']}")
            return "\n".join(lines)
        runner._tool_probe = fake_wire
        runner._tool_store_probe = lambda: "Machinery store probes -- ok"
        runner._store_probe_last_passed = 0
        runner._store_probe_last_failed = 0
        runner._post_probe_hook = lambda source: None

    def test_auto_probe_surfaces_connection_drop_signal(self):
        runner = self._runner([])
        self._stub_auto_probe(runner, [dict(self._DROP_OUTCOME)])
        text = runner._auto_probe("first_test")
        self.assertIn("CONNECTION-DROP DEFECT SIGNAL", text)
        self.assertIn("handler crash", text)

    def test_auto_probe_no_signal_for_ordinary_failure(self):
        runner = self._runner([])
        ordinary = [{"id": "P1", "method": "GET", "path": "/stats",
                     "outcome": "fail",
                     "detail": "status 500 != pinned 200"}]
        self._stub_auto_probe(runner, ordinary)
        text = runner._auto_probe("first_test")
        self.assertNotIn("CONNECTION-DROP", text)

    def test_tool_probe_end_to_end_handler_crash(self):
        package = self.root / "freetalon" / "logstream"
        (package / "store.py").write_text(_LOGSTREAM_STORE)
        crashing = _LOGSTREAM_SERVER.replace(
            "        def do_GET(self):\n",
            "        def do_GET(self):\n"
            "            if self.path != '/health':\n"
            "                raise RuntimeError('handler boom')\n")
        self.assertNotEqual(crashing, _LOGSTREAM_SERVER)
        (package / "server.py").write_text(crashing)
        runner = self._runner([])
        text = runner._tool_probe({})
        self.assertIn("RemoteDisconnected", text)
        self.assertIn("CONNECTION-DROP DEFECT SIGNAL", text)
        self.assertIn("not a status mismatch", text)
