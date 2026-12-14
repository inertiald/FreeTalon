"""Regression tests for the two planner code causes of holdout
r2-02 run 5's failure (diagnosis:
stewbert/tracking/r2-02-run5-diagnosis-2026-12-13.md).

Run 5 (main 664c2c8) shipped a half-repaired v2 and closed
FAILED/PARTIAL because all three of its re-plans died inside
planning calls, on two deterministic code causes:

1. file_matches `pattern` fixation — the model repeatedly emitted
   {"type": "file_matches", "path": ".../server.py",
    "pattern": "except DuplicateWaitlistEntry"}; the validator
   accepted only 'sha256'/'json_keys', the repair loop re-emitted
   the identical block, and the stuck detector burned the replan
   (cycles A and C). Fix: `pattern` is a first-class file_matches
   key — the planner validator accepts it (with shape checks) and
   measure._eval_file_matches evaluates it deterministically
   (regex search over the file's content).

2. module_contract defines omitting real names — Replan B
   produced the correct fix and died at plan assembly: the pinned
   contract said server.py defines only ["make_server"], while
   CONTRACT.md requires server.main(), the module defines main(),
   and __main__.py importing main was rejected as undeclared.
   Fix: at contract construction (parse), each entry's defines
   are unioned with the module's actual top-level public names
   (AST-derived from its effective content — the plan's write, or
   the file on disk). Declared defines are never removed;
   assembly still rejects an import of a name the module does
   not define (the negative control below).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.measure import evaluate_criterion
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _usable_criterion_error,
    parse_planner_response,
)


def _envelope() -> dict:
    return {
        "node_id": "n1",
        "status": "completed",
        "exit_code": 0,
        "duration_s": 0.1,
        "stdout": "",
        "stderr": "",
        "artifacts": [],
        "metrics": {},
        "error": None,
    }


# The shipped v2 server shape from run 5: the POST handler maps
# InvalidWaitlistEntry -> 400 and WaitlistError -> 500, with NO
# DuplicateWaitlistEntry handler (the 500 != 409 defect).
SERVER_WITHOUT_HANDLER = '''"""Waitlist HTTP server."""

from freetalon.waitlist.store import (
    InvalidWaitlistEntry,
    WaitlistError,
)


class _Handler:
    def _join(self) -> None:
        ...

    def do_POST(self) -> None:
        try:
            self._join()
        except InvalidWaitlistEntry:
            self._send(400, {"error": "invalid entry"})
        except WaitlistError:
            self._send(500, {"error": "internal"})
'''

# Replan B's fix, as recorded in run 5's fill records: the
# DuplicateWaitlistEntry handler inserted ahead of the generic
# WaitlistError handler.
SERVER_WITH_HANDLER = SERVER_WITHOUT_HANDLER.replace(
    "        except InvalidWaitlistEntry:",
    "        except DuplicateWaitlistEntry as e:\n"
    '            self._send(409, {"error": "duplicate email"})\n'
    "        except InvalidWaitlistEntry:",
).replace(
    "from freetalon.waitlist.store import (\n    InvalidWaitlistEntry,",
    "from freetalon.waitlist.store import (\n    DuplicateWaitlistEntry,\n"
    "    InvalidWaitlistEntry,",
)

# Run 5's exact stuck criterion (planner_attempts idx 14/15,
# verbatim): file_matches + pattern on the waitlist server.
RUN5_CRITERION = {
    "type": "file_matches",
    "path": "freetalon/waitlist/server.py",
    "pattern": "except DuplicateWaitlistEntry",
}


class TestFileMatchesPatternMeasure(unittest.TestCase):
    """Cause 1 at the executor: measure._eval_file_matches."""

    def _workdir(self, tmp: str, content: str) -> Path:
        workdir = Path(tmp)
        target = workdir / "freetalon" / "waitlist" / "server.py"
        target.parent.mkdir(parents=True)
        target.write_text(content, encoding="utf-8")
        return workdir

    def test_pattern_passes_when_except_line_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = self._workdir(tmp, SERVER_WITH_HANDLER)
            result = evaluate_criterion(RUN5_CRITERION, _envelope(), workdir)
            self.assertTrue(result["passed"], result["detail"])
            self.assertTrue(result["measured"])

    def test_pattern_fails_when_except_line_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = self._workdir(tmp, SERVER_WITHOUT_HANDLER)
            result = evaluate_criterion(RUN5_CRITERION, _envelope(), workdir)
            self.assertFalse(result["passed"])
            # The file exists and was searched: a measured failure,
            # not an unmeasurable artifact.
            self.assertTrue(result["measured"])

    def test_pattern_missing_file_is_unmeasurable(self) -> None:
        # Consistent with sha256/json_keys: a file the run never
        # produced is UNMEASURABLE, not a content verdict.
        with tempfile.TemporaryDirectory() as tmp:
            result = evaluate_criterion(RUN5_CRITERION, _envelope(), Path(tmp))
            self.assertFalse(result["passed"])
            self.assertFalse(result["measured"])

    def test_pattern_invalid_regex_is_measured_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = self._workdir(tmp, SERVER_WITH_HANDLER)
            criterion = dict(RUN5_CRITERION, pattern="([unclosed")
            result = evaluate_criterion(criterion, _envelope(), workdir)
            self.assertFalse(result["passed"])
            self.assertTrue(result["measured"])
            self.assertIn("invalid 'pattern'", result["detail"])


class TestFileMatchesPatternValidator(unittest.TestCase):
    """Cause 1 at the planner validator: _usable_criterion_error."""

    def _node(self) -> PlanNode:
        return PlanNode(
            id="step_2",
            objective="Verify the duplicate handler is in server.py",
            assigned_claw="bash",
            inputs={
                "command": (
                    "grep -n DuplicateWaitlistEntry "
                    "freetalon/waitlist/server.py"
                )
            },
            criteria=[RUN5_CRITERION],
        )

    def test_run5_pattern_criterion_is_usable(self) -> None:
        # The exact criterion whose rejection, three times in a
        # row, burned replan cycles A and C in run 5.
        error = _usable_criterion_error(
            RUN5_CRITERION, self._node(), repo_root="."
        )
        self.assertIsNone(error)

    def test_pattern_must_be_nonempty_string(self) -> None:
        for bad in ("", 123):
            error = _usable_criterion_error(
                dict(RUN5_CRITERION, pattern=bad), self._node(), repo_root="."
            )
            self.assertIsNotNone(error, bad)
            self.assertIn("'pattern' must be a non-empty string", error)

    def test_pattern_must_compile(self) -> None:
        error = _usable_criterion_error(
            dict(RUN5_CRITERION, pattern="([unclosed"),
            self._node(),
            repo_root=".",
        )
        self.assertIsNotNone(error)
        self.assertIn("not a valid regular expression", error)

    def test_keyless_file_matches_still_rejected(self) -> None:
        error = _usable_criterion_error(
            {"type": "file_matches", "path": "freetalon/waitlist/server.py"},
            self._node(),
            repo_root=".",
        )
        self.assertIsNotNone(error)
        self.assertIn("'sha256', 'json_keys' or 'pattern'", error)


# Run 5 Replan B's assembly case. server.py defines make_server
# AND main (plus a class whose method a contract may legitimately
# declare); the run's pinned contract declared only make_server.
SERVER_MODULE = '''"""Waitlist HTTP server (the shipped v2 shape)."""

from freetalon.waitlist.store import WaitlistStore


class ServerHandle:
    """A running server and its lifecycle."""

    def serve(self) -> None:
        """Serve forever (a method: declared, not top-level)."""


def make_server(host: str, port: int):
    """Build the HTTP server around a store."""
    return (host, port, WaitlistStore())


def main() -> None:
    """Run the server: python -m freetalon.waitlist."""
    make_server("127.0.0.1", 8765)


if __name__ == "__main__":
    main()
'''

MAIN_ENTRY = '''"""Run the waitlist server: python -m freetalon.waitlist."""

from freetalon.waitlist.server import main

if __name__ == "__main__":
    main()
'''

MAIN_ENTRY_BOGUS = '''"""Run the waitlist server: python -m freetalon.waitlist."""

from freetalon.waitlist.server import main, serve_forever_please

if __name__ == "__main__":
    main()
'''

CONSUMER = '''"""A consumer of the server factory only."""

from freetalon.waitlist.server import make_server


def build_default():
    return make_server("127.0.0.1", 8765)
'''

PIN_MAKE_SERVER_ONLY = [
    {
        "module": "freetalon/waitlist/server.py",
        "defines": ["make_server"],
        "statuses": [],
    }
]

GOAL = (
    "Add a __main__ entry point so python -m freetalon.waitlist "
    "runs server.main()."
)


def _scaffold(node_id: str, target: Path, content: str, deps: list[str]) -> dict:
    return {
        "id": node_id,
        "objective": f"Write {target.name}",
        "depends_on": deps,
        "assigned_claw": "scaffold",
        "inputs": {"file_path": str(target), "content": content},
        "outputs": [str(target)],
        "criteria": [{"type": "file_exists", "path": str(target)}],
    }


class TestContractDefinesGroundTruth(unittest.TestCase):
    """Cause 2: defines reconciled with the module's real names."""

    def _repo(self, tmp: str) -> Path:
        root = Path(tmp)
        server = root / "freetalon" / "waitlist" / "server.py"
        server.parent.mkdir(parents=True)
        server.write_text(SERVER_MODULE, encoding="utf-8")
        return root

    def _delta_payload(self, root: Path, main_content: str) -> str:
        pkg = root / "freetalon" / "waitlist"
        nodes = [
            _scaffold("step_1", pkg / "server.py", SERVER_MODULE, []),
            _scaffold("step_2", pkg / "__main__.py", main_content, ["step_1"]),
        ]
        return json.dumps({"nodes": nodes, "metadata": {}})

    def test_delta_importing_main_accepted(self) -> None:
        # Run 5, Replan B: the pinned contract declares only
        # make_server; the delta's __main__.py imports main, which
        # server.py truly defines and CONTRACT.md requires. Before
        # the fix this parse died at assembly with
        # contract_incoherence ("does not declare it (declares:
        # make_server)") and the correct fix never executed.
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            nodes, metadata = parse_planner_response(
                self._delta_payload(root, MAIN_ENTRY),
                goal_text=GOAL,
                repo_root=root,
                pinned_contract=PIN_MAKE_SERVER_ONLY,
            )
            self.assertEqual(len(nodes), 2)
            defines = metadata["module_contract"][0]["defines"]
            self.assertIn("make_server", defines)
            self.assertIn("main", defines)

    def test_delta_importing_undefined_name_still_rejected(self) -> None:
        # Negative control: augmentation adds only names the
        # module truly defines — an import of a name it does NOT
        # define is still a contract_incoherence rejection.
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            with self.assertRaises(LLMResponseError) as caught:
                parse_planner_response(
                    self._delta_payload(root, MAIN_ENTRY_BOGUS),
                    goal_text=GOAL,
                    repo_root=root,
                    pinned_contract=PIN_MAKE_SERVER_ONLY,
                )
            codes = {r.code for r in caught.exception.plan_errors}
            self.assertIn("contract_incoherence", codes)
            joined = "\n".join(
                r.message for r in caught.exception.plan_errors
            )
            self.assertIn("serve_forever_please", joined)

    def test_first_plan_pin_carries_module_truth(self) -> None:
        # The construction half: a first plan whose declared
        # contract names only the reliance set (make_server) pins
        # an augmented contract, so a later re-plan inherits the
        # module's real names instead of the omission.
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            pkg = root / "freetalon" / "waitlist"
            nodes = [
                _scaffold("step_1", pkg / "server.py", SERVER_MODULE, []),
                _scaffold("step_2", pkg / "consumer.py", CONSUMER, ["step_1"]),
            ]
            payload = json.dumps(
                {
                    "nodes": nodes,
                    "metadata": {},
                    "contract": PIN_MAKE_SERVER_ONLY,
                }
            )
            _nodes, metadata = parse_planner_response(
                payload, goal_text=GOAL, repo_root=root
            )
            defines = metadata["module_contract"][0]["defines"]
            self.assertIn("make_server", defines)
            self.assertIn("main", defines)

    def test_declared_defines_are_never_removed(self) -> None:
        # Metadata may add requirements: a declared name that is
        # defined by the module but is NOT a top-level public name
        # (here the ServerHandle.serve method) survives
        # augmentation untouched.
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            pin = [
                {
                    "module": "freetalon/waitlist/server.py",
                    "defines": ["make_server", "serve"],
                    "statuses": [],
                }
            ]
            _nodes, metadata = parse_planner_response(
                self._delta_payload(root, MAIN_ENTRY),
                goal_text=GOAL,
                repo_root=root,
                pinned_contract=pin,
            )
            defines = metadata["module_contract"][0]["defines"]
            self.assertIn("serve", defines)
            self.assertIn("make_server", defines)
            self.assertIn("main", defines)


if __name__ == "__main__":
    unittest.main()
