"""QUEUE S tool-loop mechanics tests (CPU-only, stub transport).

These prove the loop machinery -- budgeter, compactor, caps, trace,
terminal accounting -- with a scripted model. Live pricing is the
held-out exam rotation, not this file.
"""

from __future__ import annotations

import copy
import json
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
        # comparison so variants still plateau.
        self._thing_and_test()
        run = lambda pat: {"content": "", "tool_calls": [_call(
            "run_commands", {"commands": [
                "python3 -m unittest tests.test_thing 2>&1 "
                f"| grep {pat}"]})]}
        turns = [
            {"content": "", "tool_calls": [_call("write_file", {
                "path": "freetalon/thing.py", "content": "x = 1\n"})]},
            run("OK"), run("-E OK"), run("'^OK'"),
            run("-c OK"),  # plateau: refused before executing
            {"content": "", "tool_calls": [_call("edit_file", {
                "path": "freetalon/thing.py",
                "old_text": "x = 1", "new_text": "x = 2"})]},
            run("OK"),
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
        self.assertEqual(result.terminal_detail, "confirmed")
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
        self.assertEqual(result.terminal_detail, "verified now")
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


if __name__ == "__main__":
    unittest.main()
