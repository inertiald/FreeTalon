"""BACKLOG #153: Fix D quote-split leak (Task C run 3 at f4b8b61).

Run 3's ACCEPTED plan-v002 node-3 carried the bare probe

    python3 -c "import freetalon.logstream.server as s; assert
    hasattr(s, 'make_server'); assert hasattr(s, 'LogStreamHandler');
    print('OK')"

It executed under the system interpreter and failed
ModuleNotFoundError: pydantic. The delta validator
(_delta_verify_command_errors) and the interpreter normalizer both
split the command on ';' BEFORE shlex, so the semicolons inside the
quoted -c argument shattered the command into fragments with
unbalanced quotes; shlex failed on the fragment carrying the
interpreter token and the segment was silently skipped.

These tests replay that exact plan shape: the validator must flag
the shape directly (backstop), and a full delta parse must never
accept a plan whose bash command still names a bare interpreter
(the normalizer rewrites the token to the worktree venv form).
"""

from __future__ import annotations

import json
import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.models import PlanNode

RUN3_PROBE = (
    'python3 -c "import freetalon.logstream.server as s; '
    "assert hasattr(s, 'make_server'); "
    "assert hasattr(s, 'LogStreamHandler'); print('OK')\""
)

CLAUSES = [
    {"id": "C08-http-api-server-py", "heading": "http api"},
    {"id": "C09-server-construction-server-py", "heading": "server construction"},
    {"id": "C10-configuration-env-only", "heading": "configuration"},
]
ALL_CLAUSES = [c["id"] for c in CLAUSES]


def _bash_node(command, node_id="node-3"):
    return PlanNode(
        id=node_id, objective="verify", assigned_claw="bash",
        inputs={"command": command},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


class TestDeltaVerifyQuoteSplit153(unittest.TestCase):
    def test_run3_exact_probe_is_flagged(self):
        errors = planner_module._delta_verify_command_errors(
            [_bash_node(RUN3_PROBE)])
        self.assertEqual(len(errors), 1)
        self.assertIn("'python3'", errors[0])

    def test_single_quoted_probe_is_flagged(self):
        errors = planner_module._delta_verify_command_errors(
            [_bash_node("python3 -c 'import os; print(1)'")])
        self.assertEqual(len(errors), 1)

    def test_absolute_interpreter_quoted_probe_is_flagged(self):
        errors = planner_module._delta_verify_command_errors(
            [_bash_node('/usr/bin/python3 -c "import os; print(1)"')])
        self.assertEqual(len(errors), 1)

    def test_venv_probe_with_quoted_semicolons_passes(self):
        errors = planner_module._delta_verify_command_errors(
            [_bash_node('./.venv/bin/python -c "import os; print(1)"')])
        self.assertEqual(errors, [])

    def test_quoted_semicolons_in_other_commands_pass(self):
        errors = planner_module._delta_verify_command_errors([_bash_node(
            'echo "a; b" && ./.venv/bin/python -m unittest tests.x')])
        self.assertEqual(errors, [])

    def test_second_segment_interpreter_is_flagged(self):
        errors = planner_module._delta_verify_command_errors(
            [_bash_node('echo ok; python3 tests/test_x.py')])
        self.assertEqual(len(errors), 1)

    def test_normalizer_rewrites_run3_probe(self):
        normalized = planner_module._normalize_bash_interpreters(RUN3_PROBE)
        self.assertTrue(
            normalized.startswith('./.venv/bin/python -c "import freetalon'))
        # The quoted body survives byte-identically.
        self.assertEqual(normalized.split(" ", 1)[1],
                         RUN3_PROBE.split(" ", 1)[1])

    def test_bash_interpreter_errors_quoted_semicolon(self):
        errors = planner_module._bash_interpreter_errors(
            'python -c "import os; print(1)"', ".")
        self.assertEqual(len(errors), 1)

    def test_delta_parse_never_accepts_bare_probe(self):
        content = (
            "import os\n\n\n"
            "def make_server(host=None, port=None):\n"
            "    return (host or os.environ.get('HOST', '127.0.0.1'),"
            " port or 8080)\n\n\n"
            "class LogStreamHandler:\n    pass\n"
        )
        nodes = [
            {"id": "step_1", "objective": "write server module",
             "depends_on": [], "assigned_claw": "scaffold",
             "inputs": {"file_path": "freetalon/logstream/server.py",
                        "content": content,
                        "clauses": {"implements": ALL_CLAUSES, "verifies": []}},
             "outputs": ["server.py"], "acceptance": ["module written"],
             "criteria": [{"type": "file_exists",
                           "path": "freetalon/logstream/server.py"}],
             "error": None},
            {"id": "step_2", "objective": "probe server module",
             "depends_on": ["step_1"], "assigned_claw": "bash",
             "inputs": {"command": RUN3_PROBE,
                        "clauses": {"implements": [],
                                    "verifies": ["C09-server-construction-server-py"]}},
             "outputs": ["probe"], "acceptance": ["OK printed"],
             "criteria": [{"type": "exit_code", "equals": 0}], "error": None},
            {"id": "step_3", "objective": "run server tests",
             "depends_on": ["step_2"], "assigned_claw": "bash",
             "inputs": {"command": "./.venv/bin/python -m unittest tests.test_logstream_server -v",
                        "clauses": {"implements": [], "verifies": ALL_CLAUSES}},
             "outputs": ["tests"], "acceptance": ["pass"],
             "criteria": [{"type": "exit_code", "equals": 0}], "error": None},
        ]
        parsed, _meta = planner_module.parse_planner_response(
            json.dumps({"nodes": nodes}),
            clauses=CLAUSES, clause_mode="delta", clause_required=ALL_CLAUSES)
        commands = [(n.inputs or {}).get("command") for n in parsed]
        probe = next(c for c in commands if c and "-c" in c)
        self.assertTrue(probe.startswith("./.venv/bin/python -c"))


if __name__ == "__main__":
    unittest.main()
