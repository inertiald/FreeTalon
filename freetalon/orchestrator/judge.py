"""The judge (loop Stage 5, M1): four decisions, all from measurements.

After each executor pass the judge looks at what was measured — never at
the model's recollection — and decides:

- ``CONTINUE`` — every node succeeded; the run proceeds to goal evaluation.
- ``RETRY`` — a failure looks transient (a timeout) and retries remain.
- ``REPLAN`` — a failure is informative (a criterion missed, a hypothesis
  refuted); the planner gets a structured brief, not a fresh prompt.
- ``ESCALATE`` — budget spent, stop condition hit, repeated UNMEASURABLE,
  no progress across re-plans, or a missing tool. The run ends honestly
  with its full attempt history.

Anti-self-deception rule (design doc): the judge may not lower a
threshold, edit a criterion, or reclassify a FAIL to keep a run alive.
Changing the contract is a human act, done between runs, in the open.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import sysconfig
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .branches import branch_verdicts as _branch_verdicts
from .branches import build_registry as _build_registry
from .contract_clauses import (
    PROBE_RESULTS_METADATA_KEY,
    WAIVERS_METADATA_KEY,
    clause_system_facts,
    clauses_from_metadata,
    landed_clause_ids,
    node_clause_declaration,
    uncovered_clauses,
)
from .critic import deterministic_hollow_evidence
from .measure import VERDICT_UNMEASURABLE
from .memory import (
    approach_for,
    approach_payload,
    approach_signature,
    describe_signature,
    node_payload,
    normalize_payload,
    write_targets_for_node,
    write_targets_for_nodes,
)
from .models import ExecutionPlan, GoalContract, PlanNode, PlanStatus, RunBudget
from .substitutions import substitution_declaration_error


class Decision(str, Enum):
    """The judge's four decisions."""

    CONTINUE = "continue"
    RETRY = "retry"
    REPLAN = "replan"
    ESCALATE = "escalate"


@dataclass
class JudgeDecision:
    """One judge decision, with the reason recorded for the audit trail."""

    decision: Decision
    reason: str
    retry_node_ids: list[str] = field(default_factory=list)
    # BACKLOG #160 (F5): per-node varied commands for a RETRY —
    # a timed-out verify node is never re-executed byte-identically
    # (see _varied_timeout_retry_command). The loop applies an
    # override when it resets the node; nodes absent from the map
    # retry exactly as before.
    retry_command_overrides: dict[str, str] = field(default_factory=dict)
    replan_brief: dict[str, Any] | None = None
    # Campaign build #6: the named failure class of an ESCALATE —
    # the cause the loop's escalation-to-re-plan conversion keys
    # on (see loop._CONVERTIBLE_FAILURE_CLASSES and the design
    # note in the build log). Empty for non-escalation decisions.
    failure_class: str = ""


@dataclass
class BranchDecision:
    """One branch's decision from a finished pass (BACKLOG #167,
    per-branch decide): the whole-plan ladder of ``Judge.decide``,
    scoped to the failures of a single branch, against that
    branch's own re-plan budget and stall counter."""

    branch_id: str
    decision: JudgeDecision
    failed_node_ids: list[str] = field(default_factory=list)


@dataclass
class BranchDecisionSet:
    """``Judge.decide_branches``' return: either one run-level
    decision (``run_decision`` set, ``branches`` empty) — the
    outcomes that stay run-level: a completed plan, a missing
    capability, the wall clock, a parked-only plan, an
    underspecified plan — or one decision per branch that carries
    failures in this pass."""

    run_decision: JudgeDecision | None = None
    branches: list[BranchDecision] = field(default_factory=list)


class ProgressTracker:
    """The progress rule: re-plans must earn new passing criteria.

    If no criterion anywhere has newly passed after a set number of
    re-plans, the run escalates instead of continuing — this bounds
    endless re-planning and budget burn with no progress.

    BACKLOG #167 (per-branch decide): the stall rule is also kept
    per branch — a branch stalls when its own re-plans stop
    producing newly passed criteria among its own nodes'
    measurements (measurements carry node ids, so attribution is
    mechanical). The run-wide set and counter above stay as they
    are: the record keeps them, and the whole-plan ``decide`` still
    reads them. A branch with no attributed measurements yet has
    never progressed, exactly like a fresh run-wide tracker.
    """

    STALL_LIMIT = 2

    def __init__(self) -> None:
        self.passed_signatures: set[str] = set()
        self.stale_replans = 0
        self.passed_signatures_by_branch: dict[str, set[str]] = {}
        self.stale_replans_by_branch: dict[str, int] = {}

    def observe(self, measurements: list[dict[str, Any]]) -> bool:
        """Record newly passing criteria. Returns True if any is new."""
        progressed = False
        for measurement in measurements:
            for result in measurement.get("results", []):
                if result.get("passed"):
                    sig = json.dumps(result.get("criterion"), sort_keys=True, default=str)
                    if sig not in self.passed_signatures:
                        self.passed_signatures.add(sig)
                        progressed = True
        return progressed

    def note_replan(self, progressed: bool) -> None:
        """Call after a re-plan: resets the stall count on progress."""
        self.stale_replans = 0 if progressed else self.stale_replans + 1

    def stalled(self) -> bool:
        return self.stale_replans >= self.STALL_LIMIT

    def observe_branch(
        self, branch_key: str, measurements: list[dict[str, Any]]
    ) -> bool:
        """Record one branch's newly passing criteria (its own
        nodes' measurements only). Returns True if any is new to
        that branch."""
        seen = self.passed_signatures_by_branch.setdefault(branch_key, set())
        progressed = False
        for measurement in measurements:
            for result in measurement.get("results", []):
                if result.get("passed"):
                    sig = json.dumps(
                        result.get("criterion"), sort_keys=True, default=str
                    )
                    if sig not in seen:
                        seen.add(sig)
                        progressed = True
        return progressed

    def note_branch_replan(self, branch_key: str, progressed: bool) -> None:
        """Call after a branch's re-plan is charged: resets that
        branch's stall count on progress, increments it otherwise."""
        self.stale_replans_by_branch[branch_key] = (
            0 if progressed else self.stale_replans_by_branch.get(branch_key, 0) + 1
        )

    def branch_stalled(self, branch_key: str) -> bool:
        return (
            self.stale_replans_by_branch.get(branch_key, 0) >= self.STALL_LIMIT
        )


def _is_timeout(node: PlanNode) -> bool:
    measurement = node.measurement or {}
    if measurement.get("envelope_status") == "timeout":
        return True
    return "timed out" in (node.error or "")


# ── BACKLOG #160 (F5): timeout diagnostics + non-verbatim retry ─────
#
# Verification run 1 at 5d2ec08 spent 900.1s of a 1,494.1s run
# re-executing ONE byte-identical unittest command three times
# against a deterministic hang, and the captured output was a
# dots-only progress string, so the re-plan brief carried
# failing_tests=[] and named no test at all. Two repairs: the
# retry VARIES the invocation (per-test verbosity + faulthandler
# first, then isolation of the named hang suspect / a reduced
# module scope), and the timeout diagnostics parse the varied
# output so the brief names the tests it saw — the last one
# started is the hang suspect. Timeout VALUES never change.

_VERBOSE_TEST_LINE_RE = re.compile(
    r"^(test\w+)\s+\(([\w.]+)\)", re.MULTILINE
)

_SHELL_OPERATOR_TOKENS = frozenset({";", "&&", "||", "|", ">", ">>", "<"})


def _node_output_text(node: PlanNode) -> str:
    """The node's captured output (stderr preferred, then stdout)."""
    inputs = node.inputs or {}
    for key in ("stderr", "stdout"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return _failure_diagnostics(node)


def _named_tests_in_output(text: str) -> list[str]:
    """Test ids a verbose unittest run named, in start order.

    Verbose lines read ``test_x (module.Class) ...``; the id is
    the class path plus the method name. Non-verbose (dots) output
    names nothing and yields [].
    """
    if not text:
        return []
    return [
        f"{match.group(2)}.{match.group(1)}"
        for match in _VERBOSE_TEST_LINE_RE.finditer(text)
    ]


def _hanging_test(node: PlanNode) -> str | None:
    """The last test a timed-out node started — its hang suspect.

    In verbose output every started test prints its line before
    it runs; the test that never finished is the last one named.
    None when the output names no test (the pre-#160 dots shape).
    """
    named = _named_tests_in_output(_node_output_text(node))
    return named[-1] if named else None


def _unittest_invocation(command: str) -> tuple[list[str], list[str]] | None:
    """Split a plain ``python -m unittest`` command, or None.

    Returns (head, targets): the tokens through ``unittest`` and
    the positional targets that followed (flags dropped — the
    varied forms supply their own). Anything with shell operators,
    env prefixes, or a non-unittest shape returns None: such a
    command is not this function's to rewrite.
    """
    if not command or any(op in command for op in (";", "|", ">", "<", "`")):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if any(token in _SHELL_OPERATOR_TOKENS for token in tokens):
        return None
    for index in range(len(tokens) - 2):
        if tokens[index] in ("-m",) and tokens[index + 1] == "unittest":
            head = tokens[: index + 2]
            targets = [
                token
                for token in tokens[index + 2 :]
                if not token.startswith("-")
            ]
            return head, targets
    return None


def _varied_timeout_retry_command(
    node: PlanNode, retry_number: int
) -> str | None:
    """The varied command for a timed-out node's retry, or None.

    Retry 1 varies the DIAGNOSTICS: per-test verbosity (-v) plus
    PYTHONFAULTHANDLER=1, same targets — a second timeout then
    names the hanging test instead of dots. Retry 2+ varies the
    SCOPE: when the previous (verbose) output names a hang
    suspect, that single test runs isolated; otherwise, with two
    or more module targets, only the first module runs. A command
    that is not a plain unittest invocation, or one already in
    the varied form the stage would produce, yields None (the
    node retries unchanged — the judge never invents a command
    it cannot derive from the node's own).
    """
    inputs = node.inputs or {}
    command = inputs.get("command") or inputs.get("cmd")
    if not isinstance(command, str) or not command:
        return None
    parsed = _unittest_invocation(command)
    if parsed is None:
        return None
    head, targets = parsed
    if retry_number <= 1:
        if "-v" in command or "--verbose" in command:
            # Already verbose: vary scope instead (fall through).
            pass
        else:
            varied = " ".join(head + ["-v"] + targets)
            if "PYTHONFAULTHANDLER" not in command:
                varied = f"PYTHONFAULTHANDLER=1 {varied}"
            return varied if varied != command else None
    suspect = _hanging_test(node)
    if suspect and suspect not in targets:
        varied = " ".join(head + ["-v", suspect])
        if "PYTHONFAULTHANDLER" not in command:
            varied = f"PYTHONFAULTHANDLER=1 {varied}"
        return varied if varied != command else None
    if len(targets) >= 2:
        varied = " ".join(head + ["-v", targets[0]])
        if "PYTHONFAULTHANDLER" not in command:
            varied = f"PYTHONFAULTHANDLER=1 {varied}"
        return varied if varied != command else None
    return None


def _is_environment_failure(node: PlanNode) -> bool:
    """True when the node's failure is its command never starting.

    Campaign build #21: a bash node whose interpreter/binary does
    not exist dies with exit 127 and a shell not-found line naming
    the missing token (dash: "/bin/sh: 1: ./.venv/bin/python: not
    found"; bash: "<token>: No such file or directory") — an
    environment failure, not evidence about the work, and the
    held-out task-B runs spent their whole re-plan budget on exactly
    this shape while the shipped work passed every hidden test. The
    signature is deliberately narrow: the exit code must be exactly
    127, and the not-found subject must be a token of the node's own
    command (the thing that could not start), so a test failure that
    merely mentions a missing file cannot qualify. The raw
    measurement is never altered — this only classifies it.
    """
    measurement = node.measurement or {}
    exit_code = measurement.get("exit_code", node.exit_code)
    if exit_code != 127:
        return False
    diagnostics = _failure_diagnostics(node)
    if not diagnostics:
        return False
    inputs = node.inputs or {}
    command = inputs.get("command") or inputs.get("cmd")
    if not isinstance(command, str) or not command:
        return False
    try:
        command_tokens = set(shlex.split(command))
    except ValueError:
        return False
    for token in command_tokens:
        if (
            f"{token}: not found" in diagnostics
            or f"{token}: No such file or directory" in diagnostics
            or f"{token}: command not found" in diagnostics
        ):
            return True
    return False


def _is_unmeasurable(node: PlanNode) -> bool:
    return (node.measurement or {}).get("verdict") == VERDICT_UNMEASURABLE


def timeout_diagnostics(
    plan: ExecutionPlan, judge: "Judge"
) -> list[dict[str, Any]]:
    """Per-node timeout evidence for a re-plan brief (build #6).

    One record per FAILED node whose failure is a timeout: the
    node, what it was running (its command input, when it has
    one), the criteria it is judged against, the timeout it ran
    under, how long the timed-out attempt actually ran, and how
    many attempts the node has had in this run (the initial
    execution plus the judge-granted retries). Computed from the
    plan and the judge's own bookkeeping — never from model
    output — so a brief built from it states the wall the run hit
    as fact. Arm #15's version of this record: node-11, a test-run
    command, 120s, 2 attempts — against a server that hung.
    """
    records: list[dict[str, Any]] = []
    for node in plan.nodes:
        if node.status != PlanStatus.FAILED or not _is_timeout(node):
            continue
        measurement = node.measurement or {}
        inputs = node.inputs or {}
        records.append(
            {
                "node_id": node.id,
                "objective": node.objective,
                "command": inputs.get("command"),
                "criteria": [dict(c) for c in node.criteria or []],
                "timeout_s": node.timeout_s,
                "observed_duration_s": measurement.get("duration_s"),
                "attempts": judge.retries_by_node.get(node.id, 0) + 1,
                # BACKLOG #93: the diagnostics excerpt (partial output
                # the handler captured before the kill, or the
                # executor's timeout note) and the node's error text.
                # Without these the record named the wall but carried
                # nothing a re-plan could act on.
                "diagnostics": _failure_diagnostics(node),
                "error": node.error,
                # BACKLOG #160 (F5): the tests the node's output
                # names (verbose runs only) and the hang suspect —
                # the last test started. Both empty/None for the
                # dots-only shape, so a brief built from pre-#160
                # output is exactly the brief of before.
                "named_tests": _named_tests_in_output(
                    _node_output_text(node)
                ),
                "hanging_test": _hanging_test(node),
            }
        )
    return records


# Bounds for the diagnostic excerpt a re-plan brief carries per failed
# node (see _failure_diagnostics): the tail of the node's captured
# output, where test runners put the failure block and the assertion.
_DIAGNOSTIC_TAIL_LINES = 12
_DIAGNOSTIC_LINE_CHARS = 300
_DIAGNOSTIC_MAX_CHARS = 1500


_TRACEBACK_FRAME_RE_J = re.compile(r'File "(?P<path>[^"]+\.py)", line (?P<line>\d+)')


def _is_test_path_j(path: str) -> bool:
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    base = parts[-1]
    return base.startswith("test_") or base.endswith("_test.py") or "tests" in parts[:-1]


_STDLIB_FRAME_MARKERS = (
    "/lib/python3",
    "/lib64/python3",
    "/site-packages/",
    "/dist-packages/",
)


def _is_implementation_frame(
    path: str,
    worktree_root: Any = None,
    produced_files: Any = None,
) -> bool:
    """True when a traceback frame path names run implementation code.

    BACKLOG #149 Fix E: #147's extractor accepted any non-test .py
    frame, including stdlib frames -- Task C run 1 at 470f8fa was
    handed socketserver / http.server frames and the client's
    RemoteDisconnected line instead of server.py:88's
    UnboundLocalError. Only worktree frames count: with a worktree
    root, an absolute frame must live under it (a relative frame
    is worktree-relative by construction); with produced files,
    the frame must name one; with neither, frames under a Python
    library tree (stdlib / site-packages) are excluded.
    """
    if _is_test_path_j(path):
        return False
    normalized = str(path).replace("\\", "/")
    if worktree_root:
        root = str(worktree_root).replace("\\", "/").rstrip("/")
        if normalized.startswith("/"):
            return normalized == root or normalized.startswith(root + "/")
        return True
    if produced_files:
        for produced in produced_files:
            candidate = str(produced).replace("\\", "/")
            if normalized == candidate or normalized.endswith("/" + candidate):
                return True
        return False
    # BACKLOG #148/#150: also exclude frames under the RUNNING
    # interpreter's stdlib root (sysconfig), whose layout varies
    # by host and need not match the marker spellings above.
    stdlib_root = (sysconfig.get_path("stdlib") or "").replace("\\", "/").rstrip("/")
    if stdlib_root and (
        normalized == stdlib_root or normalized.startswith(stdlib_root + "/")
    ):
        return False
    return not any(marker in normalized for marker in _STDLIB_FRAME_MARKERS)


def implementation_traceback(
    node: PlanNode,
    worktree_root: Any = None,
    produced_files: Any = None,
) -> str:
    """The implementation traceback in a failed node's full output (#147).

    Task C runs 3+4 at e96a252: the brief carried only the unittest
    tail (12 lines), so the actionable frame -- ``AttributeError:
    'LogStreamStore' object has no attribute 'records'`` at
    ``server.py`` line 125, raised inside the handler while the test
    client saw RemoteDisconnected -- lived only in node stderr and
    neither the seam nor the re-planner ever reasoned from it. This
    extracts, from the node's FULL captured output (not the tail):
    every traceback frame in a non-test .py file, plus the first
    exception line that follows such frames. Bounded; "" when the
    output carries no implementation frame.

    BACKLOG #149 Fix E: frames are restricted to the run's own
    code (see _is_implementation_frame) and the exception line is
    the one that follows the DEEPEST worktree frame -- the frame
    that actually raised. At 470f8fa run 1 the old extractor
    returned only stdlib frames (socketserver, http/server) and
    the client's RemoteDisconnected symptom, because the server
    frames were never distinguished from library frames and the
    exception was read off the first frame's neighbourhood.
    """
    inputs = node.inputs or {}
    text = ""
    for key in ("stderr", "stdout"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            text += value + "\n"
    if not text:
        return ""
    lines = text.splitlines()
    picked: list[str] = []
    frame_lines: list[int] = []
    # Merge of #148/#150 and #149 Fix E: frames are classified by
    # _is_implementation_frame, which excludes library frames
    # (stdlib by marker and by the running interpreter's sysconfig
    # root, plus site/dist-packages), so a handler block's leading
    # stdlib frames can neither crowd the exercised module's frame
    # out of the bounded excerpt (#148) nor be returned as
    # implementation frames themselves (#149). The exception line
    # is read off the deepest implementation frame (#149), and the
    # scan does not stop at a frame's source line, which sits
    # between the frame and its exception line in a handler block
    # (#148); it does stop at a new traceback block header, so a
    # later block's exception is never attributed to this frame.
    for idx, line in enumerate(lines):
        match = _TRACEBACK_FRAME_RE_J.search(line)
        if match and _is_implementation_frame(
            match.group("path"), worktree_root, produced_files
        ):
            frame = line.strip()
            if frame not in picked:
                picked.append(frame)
                frame_lines.append(idx)
    if not picked:
        return ""
    exception = ""
    for start in reversed(frame_lines):
        for follow in lines[start + 1: start + 8]:
            follow = follow.strip()
            if _TRACEBACK_FRAME_RE_J.search(follow) or follow.startswith("File "):
                continue
            if follow.startswith("Traceback") or follow.startswith(
                "Exception occurred"
            ):
                break
            if "Error" in follow or "RemoteDisconnected" in follow:
                exception = follow
                break
        if exception:
            break
    out = picked[-4:]
    if exception and exception not in out:
        out.append(exception)
    joined = "\n".join(out)
    return joined[:800]


def _test_id_class_and_method(test_id: str) -> tuple[str | None, str | None]:
    """(class, method) a failing-test identifier names, in either
    the dotted form the unittest output produces or the ``::``
    form. (None, None) when the identifier names neither."""
    if "::" in test_id:
        parts = [part for part in test_id.split("::") if part]
        if not parts:
            return None, None
        method = parts[-1]
        klass = parts[-2] if len(parts) >= 3 else None
        return klass, method
    parts = str(test_id).split(".")
    for idx, part in enumerate(parts[:-1]):
        if part.startswith("test_") or part.endswith("_test"):
            rest = parts[idx + 1:]
            if len(rest) >= 2:
                return rest[-2], rest[-1]
            if len(rest) == 1:
                return None, rest[-1]
            return None, None
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    return None, parts[-1] if parts else None


def _failing_test_definition_hashes(
    plan: ExecutionPlan, failing_tests: list[str]
) -> dict[str, str]:
    """Per-failing-test DEFINITION hashes from the current tree
    (BACKLOG #151, Fix C of the 470f8fa diagnosis).

    The hash covers the test method's own source segment -- the
    AST source segment of its FunctionDef inside its class (or
    at module level) -- read from the plan's recorded repo root,
    which is the tree the brief answers. Two versions of a run
    brief the same failing test with different hashes exactly
    when the last change edited the definition itself, however
    the file around it moved. A test whose file or method cannot
    be located is ABSENT from the mapping: absence is not
    evidence of identity, and the stagnation gate treats a
    missing pair as unknown, never as proven-identical.
    """
    root_value = (plan.metadata or {}).get("repo_root")
    if not root_value:
        return {}
    root = Path(str(root_value))
    hashes: dict[str, str] = {}
    texts: dict[str, str | None] = {}
    trees: dict[str, ast.Module | None] = {}
    for test_id in failing_tests:
        rel = _test_file_from_test_id_j(test_id)
        if rel is None:
            continue
        if rel not in texts:
            try:
                texts[rel] = (root / rel).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                texts[rel] = None
            if texts[rel] is not None:
                try:
                    trees[rel] = ast.parse(texts[rel])
                except SyntaxError:
                    trees[rel] = None
            else:
                trees[rel] = None
        text, tree = texts[rel], trees[rel]
        if text is None or tree is None:
            continue
        klass, method = _test_id_class_and_method(test_id)
        if method is None:
            continue
        target: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and (
                klass is None or node.name == klass
            ):
                for sub in node.body:
                    if (
                        isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and sub.name == method
                    ):
                        target = sub
                        break
            if target is not None:
                break
        if target is None and klass is None:
            for node in tree.body:
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == method
                ):
                    target = node
                    break
        if target is None:
            continue
        segment = ast.get_source_segment(text, target)
        if segment is None:
            continue
        hashes[test_id] = hashlib.sha256(segment.encode("utf-8")).hexdigest()
    return hashes


def _test_file_from_test_id_j(test_id: str) -> str | None:
    """The test file a failing-test identifier names (judge-side twin
    of the planner's deriver; kept local so the judge does not
    import the planner)."""
    if "::" in test_id:
        head = test_id.split("::", 1)[0]
        return head if head.endswith(".py") else None
    parts = str(test_id).split(".")
    for idx, part in enumerate(parts[:-1]):
        if part.startswith("test_") or part.endswith("_test"):
            return "/".join(parts[: idx + 1]) + ".py"
    return None


def _delta_test_write_error(
    brief: dict[str, Any], new_nodes: list[PlanNode]
) -> str | None:
    """BACKLOG #149 Fix B, defence in depth at the judge's delta gate.

    The planner-side delta validator (test_write_in_delta) judges
    the parse; this is the failing-file backstop on the acceptance
    path the loop actually takes -- validate_delta_plan -- read
    off write_targets_for_nodes: a delta node that writes the very
    test file a brief failing test lives in must declare the
    repair under "implements" or carry a system repair note
    (differs_by). That is the 470f8fa shape exactly (runs 3+4
    rewrote tests/test_logstream_store.py, home of the failing
    tests, under verify labels). Test repairs stay legal when the
    plan owns them (an "implements" declaration); the verify
    label on a rewrite of the failing measurement is what is
    forbidden.
    """
    failing_files = {
        derived
        for derived in (
            _test_file_from_test_id_j(str(t))
            for t in brief.get("failing_tests") or []
        )
        if derived
    }
    if not failing_files:
        return None
    for node in new_nodes:
        targets = [
            target
            for target in write_targets_for_node(node)
            if _is_test_path_j(target)
            and any(
                target == derived
                or target.endswith("/" + derived)
                or derived.endswith("/" + target)
                for derived in failing_files
            )
        ]
        if not targets:
            continue
        implements, _verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        return (
            f"re-plan delta node '{node.id}' writes test file "
            f"'{targets[0]}' -- the file named by the brief's "
            "failing tests -- while declaring no \"implements\" "
            "clauses and carrying no system repair note -- a "
            "verify-labelled node may not rewrite the failing "
            "tests in a delta (#149 Fix B); declare the test "
            "repair under \"implements\" or carry a system "
            "repair note"
        )
    return None


def _delta_test_write_no_sibling_error(
    new_nodes: list[PlanNode],
) -> str | None:
    """BACKLOG #152: plan-level ownership backstop at the delta gate.

    Keeper-adjudicated form of diagnosis check 3: a verify-labelled
    (implements=[]) node that writes a test file is legal only when
    a sibling node in the same delta implements at least one of the
    clauses that test verifies (the campaign authoring shape). With
    NO implementing sibling the write is rejected here regardless
    of new/existing and regardless of the brief's failing_tests --
    the 34121c8 run-1 shape escaped the #149 judge limb precisely
    because its brief carried failing_tests=[] (a timeout-shaped
    failure): its verify-labelled node authored
    tests/test_logstream_server_fast.py, no sibling implemented the
    verified clauses, and the run COMPLETED on that test-only diff.
    Existing-file rewrites under implements=[] stay banned outright
    by the #149 limbs (planner + the failing-file backstop above);
    this limb adds the sibling fact those limbs cannot see. A node
    carrying a system repair note (differs_by) is the system's own
    splice, not a model-authored plan, and stays exempt as in #149.
    """
    for node in new_nodes:
        targets = [
            target
            for target in write_targets_for_node(node)
            if _is_test_path_j(target)
        ]
        if not targets:
            continue
        implements, verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        if not verifies:
            # Unlabelled node: outside check 3's scope (see the
            # planner-side #152 limb) -- no clause is claimed
            # verified, so there is nothing for a sibling to own.
            continue
        sibling_implements: set[str] = set()
        for other in new_nodes:
            if other is node:
                continue
            imp, _ver, err = node_clause_declaration(other)
            if err is None:
                sibling_implements.update(imp)
        if set(verifies) & sibling_implements:
            continue
        return (
            f"re-plan delta node '{node.id}' writes test file "
            f"'{targets[0]}' while declaring no \"implements\" "
            "clauses, and no sibling node in the same plan "
            "implements any of the clause(s) it verifies "
            f"{sorted(verifies)} -- a verify-labelled node may "
            "author a test file only alongside a sibling "
            "implementing the verified clause(s) (#152 plan-level "
            "ownership); add the implementing sibling to the plan "
            "or declare the test work under \"implements\""
        )
    return None


def _delta_declared_implements_error(
    new_nodes: list[PlanNode],
    landed_clauses: set[str] | None = None,
) -> str | None:
    """BACKLOG #155: declared-vs-actual backstop at the delta gate.

    Mirror of the planner-side declared_implements_no_impl_write
    limb, read off write_targets_for_node: a delta in which the
    implements-declaring nodes' written-path union contains no
    non-test file is rejected -- declarations alone never owned a
    test-only diff (the f4b8b61 run-1 v004 shape COMPLETED on
    exactly that). A declaring node carrying a system repair note
    (differs_by) is excluded from the declaring set: the note is
    written only by the repair path and parse strips any
    model-emitted value, so the waiver is bound to the system's
    own stamped channel and cannot be planner-minted. The #149
    owned test repair stays legal when it arrives carrying that
    note; the same shape without one is rejected here.
    """
    declaring: list[PlanNode] = []
    # QUEUE W4 Slice A1 (2026-12-30): mirror of the planner-side
    # fix in planner._delta_declared_implements_errors -- the
    # written-path union is computed over ALL implements-declaring
    # nodes BEFORE the landed-clause exclusion, so an excused
    # node's real implementation write is not erased (run 236
    # attempt 2 / run 240 call 2 shape).
    all_declaring_written: set[str] = set()
    for node in new_nodes:
        implements, _verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            all_declaring_written.update(write_targets_for_node(node))
            if getattr(node, "differs_by", ""):
                continue
            if landed_clauses and set(implements) <= landed_clauses:
                # Delta legality (2026-12-21): every clause this
                # node declares already landed and PASSed in an
                # earlier version (clause_system_facts), so the
                # node is satisfied / verify-only -- it does not
                # owe a fresh implementation write.
                continue
            declaring.append(node)
    if not declaring:
        return None
    written: set[str] = set()
    for node in declaring:
        written.update(write_targets_for_node(node))
    if any(not _is_test_path_j(path) for path in written):
        return None
    if any(not _is_test_path_j(path) for path in all_declaring_written):
        # A1: an excused declaring node still wrote an
        # implementation file in this delta.
        return None
    if (
        len(declaring) == 1
        and (declaring[0].assigned_claw or "") in ("bash", "shell_exec")
        and not write_targets_for_node(declaring[0])
    ):
        # QUEUE W4 Slice A2 (mirror): the sole declaring node is a
        # non-writing bash verifier and another node in the same
        # delta writes a non-test file -- attribute the
        # declaration to the writing node instead of rejecting.
        # A bash-only declaration with no writing node anywhere,
        # or a sibling writing only a test file, still rejects.
        for node in new_nodes:
            if node is declaring[0]:
                continue
            if any(
                not _is_test_path_j(path)
                for path in write_targets_for_node(node)
            ):
                return None
    ids = ", ".join(sorted(node.id for node in declaring))
    paths = ", ".join(sorted(written)) or "no written paths"
    return (
        "re-plan delta declares \"implements\" clauses on node(s) "
        f"{ids} but the written paths of every "
        f"implements-declaring node are test-only or empty "
        f"({paths}) -- a delta that claims implementation must "
        "write at least one non-test (implementation) file "
        "(declared_implements_no_impl_write, #155); a genuine "
        "test-only repair is legal only through the system's own "
        "repair note (differs_by), which the planner cannot mint"
    )


# ── BACKLOG #163: the materialized-diff backstop ─────────────────────
#
# The three limbs above judge a delta by its DECLARED written paths.
# Verification #6 run 30 (diagnosis B) showed the seam between the
# declaration and the fact: its v003/v004 deltas declared a mixed
# diff (a sibling scaffold node "wrote" freetalon/logstream/
# server.py), but that node's fill reproduced the standing file
# byte-for-byte (content_equals_existing), so the transitions were
# test-only in materialized fact while every declared-form gate
# passed. The keeper's adjudication (TRACKER #162/#163): #155's
# accepted split shape differs from run 30's exactly here — a
# genuine note AND a REAL sibling change — so the acceptance gate
# must judge the materialized diff, not only the declaration.
#
# The materialized diff is computable at this gate: the planner's
# fills complete before a delta reaches validate_delta_plan (parse
# materializes edit-form nodes to full content against the standing
# tree, and the fill loop finishes every prose node), so each
# scaffold node's final content is on the node, and the tree the
# delta would land on is the tree on disk. A scaffold target whose
# composed final content differs from the standing bytes — or that
# does not exist yet — materializes; one whose composed content is
# byte-identical does not. Writes whose content this layer cannot
# prove statically (bash heredocs / redirects / copies, scoped-edit
# payloads the executor applies) count as materialized: the gate
# fires only on a fully provable no-op, never on a guess.

_UNKNOWN_CONTENT = object()


def _tree_bytes(root: Path, target: str) -> bytes | None:
    """The standing bytes of one declared target (None = absent).

    Resolved against the repo root exactly as the loop's version
    snapshots resolve them; an unreadable or non-file path reads
    as absent, the same stance _snapshot_version_tree takes.
    """
    try:
        resolved = root / target
        if resolved.is_file():
            return resolved.read_bytes()
    except OSError:
        pass
    return None


def _node_final_content(node: PlanNode) -> Any:
    """A write node's final content bytes, or _UNKNOWN_CONTENT.

    Only scaffold / file_writer nodes carry their materialized
    content on the node (parse + the fill loop see to that); every
    other form's bytes are the executor's to apply, so this layer
    cannot prove them and must not pretend to.
    """
    if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
        return _UNKNOWN_CONTENT
    content = (node.inputs or {}).get("content")
    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, bytes):
        return content
    return _UNKNOWN_CONTENT


def _materialized_delta_paths(
    new_nodes: list[PlanNode], repo_root: str | Path
) -> tuple[set[str], set[str]]:
    """(declared targets, materialized targets) for one delta.

    Declared targets are the same write_targets_for_node set the
    declared-form limbs judge. Materialization composes the delta
    in node order over the standing tree — an earlier node's write
    is the next node's baseline, mirroring _materialize_plan_edits'
    sources — and a target materializes when its composed final
    state differs from the standing bytes (or cannot be proven
    byte-identical). The net is what the version's tree diff will
    show; intermediate writes that a later node in the same delta
    undoes do not count.
    """
    root = Path(str(repo_root))
    declared: set[str] = set()
    standing: dict[str, bytes | None] = {}
    composed: dict[str, Any] = {}
    for node in new_nodes:
        for target in write_targets_for_node(node):
            key = target.replace("\\", "/")
            if key.startswith("./"):
                key = key[2:]
            declared.add(key)
            if key not in standing:
                standing[key] = _tree_bytes(root, key)
                composed[key] = standing[key]
            content = _node_final_content(node)
            composed[key] = content
    materialized = {
        key
        for key in declared
        if composed[key] is _UNKNOWN_CONTENT or composed[key] != standing[key]
    }
    return declared, materialized


def _delta_materialized_implements_error(
    new_nodes: list[PlanNode],
    repo_root: str | Path | None,
    landed_clauses: set[str] | None = None,
) -> str | None:
    """BACKLOG #163 (B1): a delta whose MATERIALIZED diff is
    test-only must meet the declared test-only bar.

    Runs after the declared-form limbs in validate_delta_plan and
    fires only on the shape they cannot see: the delta's declared
    written paths include a non-test (implementation) file — the
    claim that carried it past #155 — but that write materializes
    as a byte-identical no-op (content_equals_existing), so the
    only changes the version would actually make are test files.
    Such a delta is legal only on the same terms as a declared
    test-only delta: every node materially writing a test file
    carries the system's repair note (differs_by — the #156 /
    repair-splice channel, which the planner cannot mint). A delta
    that declares no non-test write at all is the declared limbs'
    case, not this one's, and a delta whose materialized diff is
    empty changes nothing and is not a test-only diff.
    """
    if not repo_root:
        return None
    if landed_clauses:
        # Delta legality (2026-12-21, runs 58/59 at bb8925c): when
        # every clause the delta declares as implemented already
        # landed and PASSed in an earlier version, the byte-
        # identical implementation writes (content_equals_existing)
        # are satisfied, and the materialized test-only diff is a
        # verify-only delta -- legal, not a #163 violation. A delta
        # declaring any clause that never landed keeps the full
        # #163 bar below, unchanged.
        declared_impl: set[str] = set()
        for node in new_nodes:
            imp, _ver, decl_err = node_clause_declaration(node)
            if decl_err is None:
                declared_impl.update(imp)
        if declared_impl and declared_impl <= landed_clauses:
            return None
    declared, materialized = _materialized_delta_paths(new_nodes, repo_root)
    if not materialized:
        return None
    if any(not _is_test_path_j(path) for path in materialized):
        return None
    noop_impl = sorted(
        path
        for path in declared
        if not _is_test_path_j(path) and path not in materialized
    )
    if not noop_impl:
        return None
    unnoted_writers = [
        node
        for node in new_nodes
        if not getattr(node, "differs_by", "")
        and any(
            target.replace("\\", "/").removeprefix("./") in materialized
            for target in write_targets_for_node(node)
        )
    ]
    if not unnoted_writers:
        return None
    ids = ", ".join(sorted(node.id for node in unnoted_writers))
    tests = ", ".join(sorted(materialized))
    return (
        "re-plan delta's declared implementation write(s) "
        f"{', '.join(noop_impl)} are byte-identical to the standing "
        "tree (content_equals_existing), so the delta's materialized "
        f"diff is test-only ({tests}) while node(s) {ids} materially "
        "write test files carrying no system repair note -- a delta "
        "whose materialized diff is test-only must meet the same "
        "bar as a declared test-only delta: a system repair note "
        "(differs_by) on the test-writing node(s), or an "
        "implementation write that actually changes the file "
        "(materialized_test_only_delta, #163)"
    )


def _suspect_path_match(target: str, suspect: str) -> bool:
    """Path equality in the #156 stamp's terms: exact, or one a
    "/"-suffixed tail of the other (repo-relative vs absolute
    spellings of the same file)."""
    normalized = target.replace("\\", "/").removeprefix("./")
    key = suspect.replace("\\", "/").removeprefix("./")
    return (
        normalized == key
        or normalized.endswith("/" + key)
        or key.endswith("/" + normalized)
    )


def _node_command(node: PlanNode) -> str:
    """A node's shell command input, whitespace-normalized ('' if none)."""
    inputs = node.inputs or {}
    raw = inputs.get("command") or inputs.get("cmd") or ""
    return " ".join(str(raw).split())


_UNITTEST_VALUE_FLAGS = {"-k", "--pattern"}


def _unittest_targets(command: str) -> list[str]:
    """Positional targets of every ``python -m unittest`` invocation in
    a shell command. A ``discover`` invocation contributes none (it
    names a start directory and a pattern, not a module target), and
    non-unittest commands contribute none."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    targets: list[str] = []
    i = 0
    while i < len(tokens):
        if (
            tokens[i] == "-m"
            and i + 1 < len(tokens)
            and tokens[i + 1] == "unittest"
        ):
            j = i + 2
            segment: list[str] = []
            while j < len(tokens) and tokens[j] not in {
                "&&",
                "||",
                ";",
                "|",
                "&",
            }:
                segment.append(tokens[j])
                j += 1
            if not segment or segment[0] != "discover":
                k = 0
                while k < len(segment):
                    tok = segment[k]
                    if tok.startswith("-"):
                        k += 2 if tok in _UNITTEST_VALUE_FLAGS else 1
                        continue
                    targets.append(tok)
                    k += 1
            i = j
        else:
            i += 1
    return targets


def _unittest_target_resolves(target: str, root: Path) -> bool:
    """Whether a unittest target resolves against the standing tree.

    A dotted target resolves when walking it component by component
    through the tree lands on a module file or a package directory;
    components after a module file are a class / test-method tail and
    must be shaped like one (``Module.Class[.test_method]``). A path
    target (``*.py`` or containing ``/``) resolves when the file
    exists. Anything not shaped like a module path or a path is not
    this check's business and resolves.
    """
    if target.endswith(".py") or "/" in target:
        candidate = Path(target)
        if candidate.is_absolute():
            return candidate.exists()
        return (root / candidate).exists()
    parts = target.split(".")
    if any(not part.isidentifier() for part in parts):
        return True
    current = root
    for idx, part in enumerate(parts):
        if (current / f"{part}.py").is_file():
            rest = parts[idx + 1:]
            if not rest:
                return True
            return (
                len(rest) <= 2
                and (rest[0][:1].isupper() or rest[0].startswith("Test"))
                and (len(rest) == 1 or rest[1].startswith("test"))
            )
        if (current / part).is_dir():
            current = current / part
            continue
        return False
    return True


def _kept_command_nodes(
    brief: dict[str, Any],
    new_nodes: list[PlanNode],
) -> tuple[list[PlanNode], list[dict[str, str]]]:
    """The command nodes the command-repair salvage would keep:
    non-write command nodes whose command changed against a failing
    command node from the brief, plus new command nodes whose
    command is not a failing command. Shared by the salvage itself
    and by command_repair_grounding_rejection, so the refusal probe
    re-derives exactly the kept set the salvage grounded."""
    failing: list[tuple[str, str]] = []
    for entry in brief.get("failed_nodes") or []:
        if not isinstance(entry, dict):
            continue
        inputs = entry.get("inputs") or {}
        raw = inputs.get("command") or inputs.get("cmd") or ""
        command = " ".join(str(raw).split())
        if command:
            failing.append((str(entry.get("id") or ""), command))
    if not failing:
        return [], []
    failing_commands = {command for _fid, command in failing}
    kept: list[PlanNode] = []
    changed: list[dict[str, str]] = []
    for node in new_nodes:
        command = _node_command(node)
        if not command or write_targets_for_node(node):
            continue
        matched = [
            (fid, fcmd)
            for fid, fcmd in failing
            if fid and (node.id == fid or node.responds_to == fid)
        ]
        if matched:
            old = matched[0][1]
            if command == old:
                continue
            kept.append(node)
            changed.append(
                {"node": node.id, "from": old, "to": command}
            )
        elif command not in failing_commands:
            kept.append(node)
            changed.append(
                {"node": node.id, "from": "", "to": command}
            )
    return kept, changed


def command_repair_delta_nodes(
    brief: dict[str, Any],
    new_nodes: list[PlanNode],
    repo_root: str | Path | None,
) -> tuple[list[PlanNode], dict[str, Any]] | None:
    """Command-repair salvage for a #163 materialized rejection.

    Diagnosis 2026-12-19 (cdprefix smoke, runs 22/24): the v1 fills
    had already written correct implementation files, and the
    failures that triggered re-planning were command/module-path
    failures on command nodes (ModuleNotFoundError, "Ran 0 tests").
    The re-plan re-emitted the impl files byte-identical to the
    standing tree plus a test file, so #163 correctly rejected the
    delta as materialized-test-only -- and the actual repair, a
    changed command on the failing command node, died with it.

    This salvage applies only to that exact shape: the delta IS
    rejected by the materialized limb (which by construction means
    every declared non-test write is a byte-identical no-op and the
    only materialized writes are test files), AND the delta carries
    a changed command for a failing command node from the brief.
    It returns the delta reduced to the changed command node(s)
    alone -- the no-op impl writes and the un-noted test writes are
    dropped, not materialized -- plus a record of the reduction.
    Any other shape returns None and the #163 rejection stands
    exactly as before. The record carries the #163 rejection text it
    salvaged from (salvaged_from_rejection): before 2026-12-19 a
    successful salvage erased its own trigger from the record.

    Grounding (2026-12-19): a kept command whose unittest module
    target does not resolve to an existing file/module in the tree
    also returns None -- the model's invented module paths
    (freetalon.notes.test_notes, freetalon.notes.tests) were the
    exact failure the smoke batch measured downstream.
    """
    if not repo_root:
        return None
    materialized_error = _delta_materialized_implements_error(
        new_nodes, repo_root
    )
    if materialized_error is None:
        return None
    declared, materialized = _materialized_delta_paths(new_nodes, repo_root)
    noop_impl = sorted(
        path
        for path in declared
        if not _is_test_path_j(path) and path not in materialized
    )
    if not noop_impl:
        return None
    kept, changed = _kept_command_nodes(brief, new_nodes)
    if not kept:
        return None
    # Command grounding (2026-12-19, command-repair smoke diagnosis):
    # the salvage faithfully carried the model's changed command, and
    # in 3 of 4 firings that command named a unittest module that does
    # not exist in the tree (freetalon.notes.test_notes /
    # freetalon.notes.tests, while the generated tests sat at
    # tests/test_*.py) -- every repaired command re-failed
    # ModuleNotFound / "Ran 0 tests". Ground before acceptance: a kept
    # command whose unittest target does not resolve against the
    # standing tree rejects the salvage (None), so the original #163
    # rejection stands exactly as before. Non-unittest commands and
    # discover invocations are untouched. Rejection was chosen over
    # substituting a tree-resolved path: it is deterministic and
    # never guesses which test file the model meant.
    root = Path(str(repo_root))
    for node in kept:
        for target in _unittest_targets(_node_command(node)):
            if not _unittest_target_resolves(target, root):
                return None
    kept_ids = {node.id for node in kept}
    stripped: list[PlanNode] = []
    for node in kept:
        clone = node.model_copy(deep=True)
        clone.depends_on = [d for d in clone.depends_on if d in kept_ids]
        stripped.append(clone)
    record = {
        "kind": "command_repair_delta",
        "salvaged_from_rejection": materialized_error,
        "dropped_impl_paths": noop_impl,
        "dropped_node_ids": sorted(
            node.id for node in new_nodes if node.id not in kept_ids
        ),
        "command_changes": changed,
    }
    return stripped, record


def command_repair_grounding_rejection(
    brief: dict[str, Any],
    new_nodes: list[PlanNode],
    repo_root: str | Path | None,
) -> dict[str, Any] | None:
    """Why tree-grounding refused a command-repair salvage, if it did.

    Command-grounding feedback (2026-12-20, commandgrounding smoke
    diagnosis): at dd5ab23 a grounding refusal returned a bare None
    with no trace -- the 4/4 refusals in runs 28/29 were a
    reconstruction from delta/brief pairs, not a counter. This probe
    re-derives the salvage's own preconditions (materialized #163
    shape, a byte-identical no-op impl write, a non-empty kept
    command set) and returns a record ONLY when a kept command's
    unittest target does not resolve against the standing tree --
    i.e. exactly when grounding, and nothing else, refused the
    salvage. Every other salvage-None shape returns None here too.
    It changes nothing about what the salvage accepts or rejects.

    The record also carries a candidate derived from the delta's
    OWN test-write set: a test file the delta itself wrote,
    converted to a dotted module target (e.g. the delta wrote
    tests/test_notes_change_request.py ->
    tests.test_notes_change_request). The candidate is kept when
    that target resolves against the standing tree OR when the
    write's parent directory stands in the tree -- the file itself
    need not stand, because this probe fires on a delta that was
    rejected before materialization, so its new test file cannot
    stand in the pre-delta tree (feedback-smoke diagnosis
    2026-12-20: requiring it made the candidate structurally ""
    in exactly the shape the probe exists for, 5/5 events). No
    candidate is invented beyond the delta's own writes: a write
    whose dotted form IS the unresolved target is not an
    alternative, and a write whose parent directory does not stand
    in the tree yields "".
    """
    if not repo_root:
        return None
    if _delta_materialized_implements_error(new_nodes, repo_root) is None:
        return None
    declared, materialized = _materialized_delta_paths(new_nodes, repo_root)
    noop_impl = sorted(
        path
        for path in declared
        if not _is_test_path_j(path) and path not in materialized
    )
    if not noop_impl:
        return None
    kept, _changed = _kept_command_nodes(brief, new_nodes)
    if not kept:
        return None
    root = Path(str(repo_root))
    unresolved: tuple[str, str, str] | None = None
    for node in kept:
        command = _node_command(node)
        for target in _unittest_targets(command):
            if not _unittest_target_resolves(target, root):
                unresolved = (node.id, command, target)
                break
        if unresolved is not None:
            break
    if unresolved is None:
        return None
    candidate_target = ""
    candidate_path = ""
    for node in new_nodes:
        for target in write_targets_for_node(node):
            normalized = target.replace("\\", "/").removeprefix("./")
            if not _is_test_path_j(normalized) or not normalized.endswith(
                ".py"
            ):
                continue
            dotted = normalized[:-3].replace("/", ".")
            if dotted == unresolved[2]:
                continue
            if _unittest_target_resolves(dotted, root) or (
                root / normalized
            ).parent.is_dir():
                candidate_target = dotted
                candidate_path = normalized
                break
        if candidate_target:
            break
    return {
        "node": unresolved[0],
        "kept_command": unresolved[1],
        "unresolved_target": unresolved[2],
        "candidate_target": candidate_target,
        "candidate_path": candidate_path,
    }


def _delta_suspect_binding_error(
    brief: dict[str, Any], new_nodes: list[PlanNode]
) -> str | None:
    """BACKLOG #164 (A-3): a standing test-suspect determination
    binds the repair aim to the test.

    The brief's suspect map is the system's own determination,
    computed by the re-planner from this run's measurements
    (_replan_diagnostics): an entry carrying test_suspect judges
    the named generated test defective and names it the repair
    target (the #156 note channel exists to authorize exactly
    that repair). Verification #7 run 17 spent ~15 planner
    attempts editing the exercised IMPLEMENTATION against the
    same defect shape another run's determination had judged
    test-suspect -- the determination, when made, was advisory
    text the planner could walk past. This limb makes it bind at
    the acceptance gate, in the same shape as the planner-side
    limb of the same name: a delta that writes implementation
    files but does NOT write any recorded suspect test file is
    rejected. A delta that includes a suspect file (with or
    without implementation writes) is the determined repair and
    passes this limb; a delta writing no implementation file is
    the other limbs' case.

    Scope, stated plainly: the map rides the brief only when
    replan_from_brief stamped it (its diagnostics computed it for
    this brief), so seam-produced deltas -- validated against a
    judge-built brief carrying no map -- are untouched. The
    determination's expiry is the next brief: every brief
    recomputes it from the run's newest measurements, and
    evidence that clears the test (no test_suspect entry) ends
    the binding there. There is no in-brief override -- that is
    what binding means.
    """
    suspect_map = brief.get("suspect_map")
    if not isinstance(suspect_map, dict):
        return None
    suspects: dict[str, str] = {}
    for entry in suspect_map.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("test_suspect") and entry.get("file"):
            suspects[str(entry["file"])] = str(
                entry.get("test_suspect_reason") or ""
            )
    if not suspects:
        return None
    targets = {
        target.replace("\\", "/").removeprefix("./")
        for target in write_targets_for_nodes(new_nodes)
    }
    if any(
        _suspect_path_match(target, suspect)
        for target in targets
        for suspect in suspects
    ):
        return None
    impl_targets = sorted(
        target for target in targets if not _is_test_path_j(target)
    )
    if not impl_targets:
        return None
    files = ", ".join(sorted(suspects))
    reasons = "; ".join(
        sorted({reason for reason in suspects.values() if reason})
    )
    return (
        "re-plan delta writes implementation file(s) "
        f"{', '.join(impl_targets)} but does not write {files}, "
        "which this brief's standing test-suspect determination "
        "names as the repair target"
        + (f" ({reasons})" if reasons else "")
        + " -- the determination binds the repair aim to the "
        "test: include the suspect test file's repair in the "
        "delta, or leave the implementation alone "
        "(suspect_determination_binding, #164); the determination "
        "is recomputed from the run's newest measurements on the "
        "next brief, and evidence that clears the test ends the "
        "binding there"
    )



def _failure_diagnostics(node: PlanNode) -> str:
    """The bounded tail of a failed node's captured output.

    The executor merges the handler's result into the node's inputs,
    so a bash node's own stderr (else stdout) is on the node at brief
    time. That text is where the substance of an executed failure
    lives — the assertion a test raised, the error a tool printed —
    while the measurement itself records only the criterion's shape
    ("exit_code 1 != 0"). The excerpt is the output's last lines
    (test runners print the failure block and its assertion at the
    tail), each line and the whole capped, so a full-suite dump
    cannot flood the re-plan prompt. Returns "" when the node
    captured no output; the brief then renders exactly as it did
    before diagnostics existed.
    """
    inputs = node.inputs or {}
    text = ""
    for key in ("stderr", "stdout"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            text = value
            break
    if not text:
        # BACKLOG #93: a node that captured no output (a timeout whose
        # handler never returned, an executor-recorded failure) still
        # carries its failure reason on node.error. Falling back to it
        # keeps such a node diagnosable -- r2-01's node-8 reached the
        # local-repair gate as "no diagnostics excerpt" while its
        # error field already said it had timed out.
        error = getattr(node, "error", None)
        if (
            isinstance(error, str)
            and error.strip()
            and "timed out" in error.lower()
        ):
            text = error
        else:
            return ""
    lines = [line.rstrip() for line in text.strip("\n").splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    excerpt = lines[-_DIAGNOSTIC_TAIL_LINES:]
    excerpt = [
        line
        if len(line) <= _DIAGNOSTIC_LINE_CHARS
        else line[: _DIAGNOSTIC_LINE_CHARS - 3] + "..."
        for line in excerpt
    ]
    while len(excerpt) > 1 and len("\n".join(excerpt)) > _DIAGNOSTIC_MAX_CHARS:
        excerpt.pop(0)
    tail = "\n".join(excerpt)
    # BACKLOG #147: the implementation traceback rides the excerpt
    # even when the tail cut it away -- it is the actionable part.
    impl = implementation_traceback(node)
    if impl and impl not in tail:
        return (impl + "\n" + tail)[: _DIAGNOSTIC_MAX_CHARS + 800]
    return tail


def _diagnostic_fingerprint(diagnostics: str) -> str | None:
    """The identity of a failure for repeat detection: its Error line.

    The last line of the excerpt naming an error (AssertionError,
    ValueError, ...) is the failure's substance in one line — the
    same assertion raised again by a later plan version is the same
    failure, whatever the surrounding steps were. Returns None when
    the excerpt names no error; such failures are carried in the
    brief but not tracked for repeats.
    """
    fingerprint: str | None = None
    for line in diagnostics.splitlines():
        if "Error" in line:
            fingerprint = line.strip()
    return fingerprint



# ── Re-plan brief payload bound (run 69 / run 26 overflow) ─────────
#
# A blowup plan version makes the NEXT re-plan un-callable: run 26
# (2026-12-19) emitted a 50-node plan, the next brief serialized at
# 256,975 bytes (failed_nodes 103,334 chars) and the re-plan skeleton
# calls overflowed the window; run 69 (2026-12-21) recurred verbatim
# at a larger margin — 50 failed nodes, brief 279,986 bytes
# (failed_nodes 115,328 chars + memory 85,437 chars), two
# replan_skeleton calls rejected at 28,616 / 28,685 tokens against
# the 24,576-token window. Nothing bounded the payload the brief
# construction fed forward, so one bad emission compounded.
#
# The bound lives HERE, at brief construction — the seam that
# produced replan-brief-v004.json in run 69 — not in the prompt
# renderer: the persisted brief, the skeleton prompt built from it,
# and every other brief consumer then all see the same bounded
# payload. It engages ONLY above the caps: a brief at or under them
# is byte-identical to the brief of before (no stamp keys, no copied
# or trimmed entries).
#
# What the run-69 brief actually carried, and what is preserved:
# - All 50 failed nodes shared ONE diagnostic fingerprint
#   (ModuleNotFoundError: No module named 'freetalon.notes.tests'):
#   the failure SIGNATURES are the decision-relevant content, the
#   49 repeats of the same diagnostics are not. Distinct-signature
#   entries keep full detail first; a repeated signature's later
#   entries keep an empty diagnostics with ``diagnostic_same_as``
#   naming the node that carries the text.
# - The failed entries' raw inputs bulk was captured execution
#   OUTPUT (inputs.stderr alone was 33,850 of 115,328 chars).
#   stderr/stdout/exit_code/duration_s are execution outputs, never
#   approach identity — memory._OUTPUT_INPUT_KEYS excludes exactly
#   these from approach signatures, and the bounded diagnostics
#   already carry the output's tail — so bounded copies drop them
#   from ``inputs``; signatures, payloads (command/content), and the
#   clause declarations ride unchanged.
# - Entries that still do not fit as full entries are SUMMARIZED
#   (at most _REPLAN_SUMMARY_MAX_ENTRIES of them), not dropped:
#   id, objective/hypothesis (truncated), claw, error,
#   the diagnostic fingerprint, the signature-bearing inputs
#   (long string values truncated), and a measurement reduced to
#   node/verdict/exit_code. Only when even summaries cannot fit
#   are the lowest-priority summaries omitted, and their ids are
#   recorded in the brief's ``failed_nodes_bound`` stamp — no
#   failure is ever silently lost.
# - Memory arrives newest-first (ExperimentStore
#   .experiments_for_goal orders by id DESC): bounded memory keeps
#   that priority, drops the raw captured output inside
#   approach.key_params (the same output keys; the prose renderer
#   describes parameter values by kind and never quotes them, and
#   the record's lesson/measurement carry the substance), and keeps
#   the newest records that fit.
#
# Caps: failed_nodes 36,000 + memory 12,000 serialized chars bound
# the two payloads that carried 200,765 of run 69's 279,986 brief
# bytes to at most 48,000 — the rendered brief section drops from
# ~200K chars (~57K tokens at the planner's chars/3.5 estimate) to
# ~14K tokens worst case, inside the 24,576 window with margin for
# the skeleton prompt's system/spec/context sections (which the
# skeleton budget gate already compacts separately).

_REPLAN_FAILED_NODES_MAX_CHARS = 36_000
_REPLAN_MEMORY_MAX_CHARS = 12_000
_REPLAN_SUMMARY_MAX_ENTRIES = 25
_REPLAN_SUMMARY_TEXT_CHARS = 80
_REPLAN_SUMMARY_INPUT_VALUE_CHARS = 512

# Execution-output input keys (memory._OUTPUT_INPUT_KEYS): captured
# results the executor merged into a node's inputs, never part of
# the approach the node took.
_BRIEF_OUTPUT_INPUT_KEYS = ("stderr", "stdout", "exit_code", "duration_s")


def _serialized_chars(value: Any) -> int:
    """Serialized size of a brief payload, as the brief file carries it."""
    return len(json.dumps(value, default=str))


def _brief_truncate_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else str(value or "")
    if len(text) <= limit:
        return text
    marker = "... [truncated by the re-plan brief payload bound]"
    if limit <= len(marker):
        return text[:limit]
    return text[: limit - len(marker)] + marker


def _brief_summary_entry(
    entry: dict[str, Any], fingerprint: str | None
) -> dict[str, Any]:
    """The compact form of one failed-node entry under the bound.

    Keeps everything a brief consumer decides from — the node's
    identity, its (truncated) objective/hypothesis, its error, its
    failure signature, the signature-bearing inputs (clause
    declarations and command ride verbatim; any long string value,
    e.g. a write payload, is truncated — a truncated payload reads
    as no payload evidence to the repeat gate, whose documented
    fallback on missing evidence is the conservative veto) — and a
    measurement reduced to its verdict shape.
    """
    inputs: dict[str, Any] = {}
    for key, value in (entry.get("inputs") or {}).items():
        if key in _BRIEF_OUTPUT_INPUT_KEYS:
            continue
        if isinstance(value, str) and len(value) > _REPLAN_SUMMARY_INPUT_VALUE_CHARS:
            value = _brief_truncate_text(value, _REPLAN_SUMMARY_INPUT_VALUE_CHARS)
        inputs[key] = value
    measurement = entry.get("measurement")
    summary_measurement: dict[str, Any] = {}
    if isinstance(measurement, dict):
        for key in ("node_id", "verdict", "exit_code"):
            if key in measurement:
                summary_measurement[key] = measurement[key]
    summary: dict[str, Any] = {
        "id": entry.get("id", ""),
        "objective": _brief_truncate_text(
            entry.get("objective", ""), _REPLAN_SUMMARY_TEXT_CHARS
        ),
        "hypothesis": _brief_truncate_text(
            entry.get("hypothesis", ""), _REPLAN_SUMMARY_TEXT_CHARS
        ),
        "assigned_claw": entry.get("assigned_claw", ""),
        "inputs": inputs,
        "measurement": summary_measurement,
        "error": entry.get("error"),
        "diagnostics": "",
        "implementation_traceback": _brief_truncate_text(
            entry.get("implementation_traceback", ""), 200
        ),
        "summarized_by_brief_bound": True,
    }
    if fingerprint:
        summary["diagnostic_fingerprint"] = fingerprint
    if entry.get("repeated_diagnostic"):
        summary["repeated_diagnostic"] = entry["repeated_diagnostic"]
        summary["repeated_from_version"] = entry.get("repeated_from_version")
    if entry.get("diagnostic_same_as"):
        summary["diagnostic_same_as"] = entry["diagnostic_same_as"]
    return summary


def _bound_failed_entries(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Bound the brief's failed_nodes payload (see the section note).

    Returns (entries, None) unchanged at or under the cap — the
    brief is then byte-identical to before. Above the cap returns
    (bounded entries in the original order, stamp) where the stamp
    records exactly what the bound did, including any omitted
    node ids.
    """
    original_chars = _serialized_chars(entries)
    if original_chars <= _REPLAN_FAILED_NODES_MAX_CHARS:
        return entries, None
    # Step 1+2: drop captured-output keys from the inputs copies and
    # de-duplicate diagnostics by failure signature — the first
    # entry carrying a signature keeps its diagnostics verbatim;
    # later entries with the same signature point at it.
    prepared: list[dict[str, Any]] = []
    fingerprints: list[str | None] = []
    seen_signatures: dict[str, str] = {}
    for entry in entries:
        bounded = dict(entry)
        inputs = dict(bounded.get("inputs") or {})
        for key in _BRIEF_OUTPUT_INPUT_KEYS:
            inputs.pop(key, None)
        bounded["inputs"] = inputs
        diagnostics = bounded.get("diagnostics")
        fingerprint = (
            _diagnostic_fingerprint(diagnostics)
            if isinstance(diagnostics, str) and diagnostics
            else None
        )
        if fingerprint is not None:
            first_node = seen_signatures.get(fingerprint)
            if first_node is not None:
                bounded["diagnostics"] = ""
                bounded["diagnostic_same_as"] = first_node
            else:
                seen_signatures[fingerprint] = str(bounded.get("id", ""))
        prepared.append(bounded)
        fingerprints.append(fingerprint)
    # Priority: entries whose diagnostics survived de-duplication
    # (each distinct failure signature, in plan order) first, then
    # the de-duplicated repeats in plan order.
    priority = [i for i, e in enumerate(prepared) if e.get("diagnostics")]
    priority += [i for i, e in enumerate(prepared) if not e.get("diagnostics")]
    summaries = [
        _brief_summary_entry(prepared[i], fingerprints[i])
        for i in range(len(prepared))
    ]
    full_sizes = [_serialized_chars(e) for e in prepared]
    summary_sizes = [_serialized_chars(s) for s in summaries]
    # Step 3: greedy selection in priority order — an entry is kept
    # in full while the cap allows, else as one of at most
    # _REPLAN_SUMMARY_MAX_ENTRIES summaries, else omitted (its id
    # recorded in the stamp). Distinct signatures therefore keep
    # full detail even when they arrive after dozens of repeats,
    # and the result fits the cap by construction.
    is_full = [False] * len(prepared)
    is_summary = [False] * len(prepared)
    omitted: list[str] = []
    total = 2  # JSON list brackets
    kept_count = 0
    summary_count = 0
    for i in priority:
        # Every kept entry after the first also carries one comma
        # separator in the serialized list; count it in the greedy
        # total or the result can exceed the cap by up to
        # (kept_entries - 1) chars (run76 v003: 36,007 vs 36,000).
        separator = 1 if kept_count else 0
        if total + separator + full_sizes[i] <= _REPLAN_FAILED_NODES_MAX_CHARS:
            is_full[i] = True
            total += separator + full_sizes[i]
            kept_count += 1
        elif (
            summary_count < _REPLAN_SUMMARY_MAX_ENTRIES
            and total + separator + summary_sizes[i]
            <= _REPLAN_FAILED_NODES_MAX_CHARS
        ):
            is_summary[i] = True
            summary_count += 1
            total += separator + summary_sizes[i]
            kept_count += 1
        else:
            omitted.append(str(prepared[i].get("id", "")))
    result = [
        prepared[i] if is_full[i] else summaries[i]
        for i in range(len(prepared))
        if is_full[i] or is_summary[i]
    ]
    stamp = {
        "original_chars": original_chars,
        "original_count": len(entries),
        "full_entries": sum(1 for flag in is_full if flag),
        "summarized_entries": sum(1 for flag in is_summary if flag),
        "omitted_node_ids": omitted,
    }
    return result, stamp


def _brief_truncate_strings(value: Any, limit: int) -> Any:
    """A deep copy of a memory record with every string truncated."""
    if isinstance(value, str):
        return _brief_truncate_text(value, limit)
    if isinstance(value, dict):
        return {k: _brief_truncate_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_brief_truncate_strings(v, limit) for v in value]
    return value


def _bound_memory(
    memory: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Bound the brief's memory payload (see the section note).

    Returns (memory, None) unchanged at or under the cap. Above it:
    the raw captured output inside approach.key_params is dropped
    (output keys, never approach identity), then the newest records
    — memory arrives newest-first — are kept while they fit.
    """
    original_chars = _serialized_chars(memory)
    if original_chars <= _REPLAN_MEMORY_MAX_CHARS:
        return memory, None
    prepared: list[dict[str, Any]] = []
    for record in memory:
        if not isinstance(record, dict):
            prepared.append(record)
            continue
        bounded = dict(record)
        approach = bounded.get("approach")
        if isinstance(approach, dict):
            approach = dict(approach)
            key_params = approach.get("key_params")
            if isinstance(key_params, dict):
                approach["key_params"] = {
                    k: v
                    for k, v in key_params.items()
                    if k not in _BRIEF_OUTPUT_INPUT_KEYS
                }
            bounded["approach"] = approach
        prepared.append(bounded)
    kept: list[dict[str, Any]] = []
    total = 2
    for record in prepared:
        size = _serialized_chars(record) + 1
        if total + size <= _REPLAN_MEMORY_MAX_CHARS:
            kept.append(record)
            total += size
    if not kept and prepared:
        # A single newest record larger than the whole cap: keep it
        # with its strings truncated rather than losing it whole.
        record = prepared[0]
        for limit in (1024, 512, 256, 128, 64):
            record = _brief_truncate_strings(record, limit)
            if _serialized_chars([record]) <= _REPLAN_MEMORY_MAX_CHARS:
                break
        kept = [record]
    stamp = {
        "original_chars": original_chars,
        "original_count": len(memory),
        "kept_records": len(kept),
        "omitted_records": len(memory) - len(kept),
    }
    return kept, stamp


# ── Failing tests + stagnation (re-plan anchoring, 2026-11-23) ──────
#
# The brief used to carry a failed test-run node only as a criterion
# line ("exit_code 1 != 0") plus a bounded diagnostics tail. Exam
# re-arm #8 showed what that costs: the same three tests failed in
# all four plan versions, every re-plan rewrote the one file it had
# already rewritten, and nothing in the brief ever said the failure
# set had not moved. The judge therefore names the failing tests
# themselves — extracted mechanically from the failed nodes' captured
# output — and tracks the set across the briefs it issues, so
# stagnation is a computed fact in the brief, not a pattern the
# planner is left to notice. (The cross-model consultation of
# 2026-11-23 ranked this signal first, near-unanimously.)

_UNITTEST_FAILURE_RE = re.compile(
    r"^(?:FAIL|ERROR):\s+(\w+)\s+\(([^)]+)\)", re.MULTILINE
)
_UNITTEST_BARE_FAILURE_RE = re.compile(
    r"^(?:FAIL|ERROR):\s+(\w+)\s*$", re.MULTILINE
)
# A pytest nodeid always carries "::"; requiring it keeps
# unittest's own summary line ("FAILED (failures=2)") out of the set.
_PYTEST_FAILURE_RE = re.compile(r"^FAILED\s+(\S+::\S+)", re.MULTILINE)

# A failing-test set is evidence, not a transcript: cap it so a
# catastrophic run cannot flood the brief. The set is sorted before
# the cap, so the cap is deterministic.
_FAILING_TESTS_CAP = 50


def _failing_test_ids(node: PlanNode) -> set[str]:
    """Failing test identifiers in a node's captured output.

    unittest prints a header per failure — "FAIL: test_x
    (pkg.mod.Class.test_x)" — whose parenthesised part is the
    test's dotted identity (module and class alone in older shapes,
    completed here with the method name); pytest's short summary
    prints "FAILED path::test", already an identity. A bare unittest
    header (no parenthesised class) contributes the method name
    alone, and is read only when no fuller form matched. Returns an
    empty set when the node captured no test-runner output: such
    failures ride the brief exactly as before, untracked here.
    """
    inputs = node.inputs or {}
    text = ""
    for key in ("stderr", "stdout"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            text += value + "\n"
    ids: set[str] = set()
    for match in _UNITTEST_FAILURE_RE.finditer(text):
        method, qualified = match.group(1), match.group(2)
        # The parenthesised form is usually the full dotted id,
        # method included ("pkg.mod.Class.test_x"); when it names
        # only module and class, the method completes it.
        ids.add(
            qualified
            if qualified.endswith("." + method)
            else f"{qualified}.{method}"
        )
    for match in _PYTEST_FAILURE_RE.finditer(text):
        ids.add(match.group(1))
    if not ids:
        for match in _UNITTEST_BARE_FAILURE_RE.finditer(text):
            ids.add(match.group(1))
    return ids


# ── Check states (campaign build #18) ───────────────────────────────
#
# A "check" is one mechanically recorded outcome with a stable
# identity across plan versions: a contract probe record (clause /
# probe / flow) or one measured criterion result of one node (node
# id + the criterion's own JSON). States derive only from records
# the system wrote — measurements and probe results — never from
# model output. Two consumers share this machinery: the judge's
# re-plan brief (regression facts: a check green in an earlier
# version and red in the latest is named, with the version that had
# it green) and the loop's best-version shipping (the same
# comparison between the shipped and the final version). A check
# absent from a version's records is unobserved there, not red:
# plans rename nodes and re-shape probes across versions, and
# absence is not evidence.

# A regression list is evidence, not a transcript: cap it like the
# failing-test set (sorted first, so the cap is deterministic).
_REGRESSION_FACTS_CAP = 12

_CHECK_LABEL_CAP = 200


def check_states(
    measurements: list[dict[str, Any]],
    probe_results: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Check states from one version's records.

    Returns {key: {"ok": bool, "label": str, "detail": str}}.
    Measurement criteria count only when they were measured (an
    unmeasured criterion is no evidence either way); later records
    for the same key overwrite earlier ones, so a re-executed
    version's newest outcome stands. Probe records carry their own
    ok flag verbatim.
    """
    states: dict[str, dict[str, Any]] = {}
    for measurement in measurements or []:
        node_id = str(measurement.get("node_id", ""))
        for result in measurement.get("results") or []:
            if not isinstance(result, dict) or not result.get("measured"):
                continue
            try:
                rendered = json.dumps(
                    result.get("criterion"), sort_keys=True, default=str
                )
            except (TypeError, ValueError):
                rendered = str(result.get("criterion"))
            key = f"node:{node_id}:{rendered}"
            states[key] = {
                "ok": bool(result.get("passed")),
                "label": f"node {node_id} criterion {rendered}"[:_CHECK_LABEL_CAP],
                "detail": str(result.get("detail", "")),
            }
    for record in probe_results or []:
        if not isinstance(record, dict):
            continue
        clause_id = str(record.get("clause_id", ""))
        probe = str(record.get("probe", ""))
        flow = record.get("flow")
        key = f"probe:{clause_id}:{probe}"
        label = f"contract probe {clause_id} [{probe}]"
        if flow:
            key += f":{flow}"
            label += f" flow {flow}"
        states[key] = {
            "ok": bool(record.get("ok")),
            "label": label[:_CHECK_LABEL_CAP],
            "detail": str(record.get("detail", "")),
        }
    return states


def regressed_checks(
    history: dict[str, dict[int, bool]],
    labels: dict[str, str],
    details: dict[str, str],
    current_version: int,
) -> list[dict[str, Any]]:
    """Checks green in an earlier version and red in the current one.

    ``history`` maps check key -> {plan_version: ok}. A check
    regresses when its state at ``current_version`` is red and some
    earlier version recorded it green; the fact names the MOST
    RECENT green version (the closest evidence of what was lost).
    Facts are sorted by check key and capped, deterministically.
    """
    facts: list[dict[str, Any]] = []
    for key in sorted(history):
        states = history[key]
        if states.get(current_version) is not False:
            continue
        green_versions = [
            version for version, ok in states.items() if ok and version < current_version
        ]
        if not green_versions:
            continue
        facts.append(
            {
                "check": key,
                "label": labels.get(key, key),
                "green_in_version": max(green_versions),
                "current_version": current_version,
                "detail": details.get(key, ""),
            }
        )
    return facts[:_REGRESSION_FACTS_CAP]


@dataclass
class RepeatAssessment:
    """The substance check's verdict on one signature match.

    ``veto`` True: the match is substantively the approach that was
    measured FAIL and the repeat gate's refusal stands. False: the
    match is historical only — the plan proceeds and ``reason`` is
    the warning the caller records (plan metadata / audit log),
    never a silent pass.
    """

    veto: bool
    reason: str


def assess_approach_repeat(
    node: PlanNode, records: list[dict[str, Any]]
) -> RepeatAssessment | None:
    """Adjudicate one node against experiment memory's executed records.

    Returns None when the node is not a repeat at all: no signature
    (plumbing), no executed-FAIL record for its signature, or the
    node carries the system's repair note (``differs_by`` — the
    standing exemption both repeat gates honor). Otherwise the
    signature match escalates to a substance check:

    - A 'command'- or 'params'-form signature IS the approach's
      payload (the full command text / every scalar parameter), so
      a match is substantively identical by construction: veto.
    - A 'write'-form signature names only mechanism + targets. The
      veto then stands only on payload evidence: the candidate's
      payload is convicted by the critic's deterministic confession
      rule (hollow by the standing evidence standard), or it is
      identical — whitespace-normalized, the bash signature's own
      normalization — to a recorded failed payload. A payload that
      differs from every recorded failed payload is a different
      substance: it proceeds with the historical warning, and its
      substance is judged by the machinery that judges substance
      (critic review, execution measurement), not by this gate.
    - When no payload comparison is possible (the candidate or
      every recorded failure carries no payload), memory's verdict
      history decides: a PASS for the signature newer than its
      newest FAIL supersedes the failure (warning); anything else
      keeps the veto — the gate does not guess a difference it
      cannot establish.

    ``records`` are ExperimentStore.executed_approach_records
    entries (oldest first) for the node's goal and domain.
    """
    if node.differs_by:
        return None
    signature = approach_signature(node)
    if signature is None:
        return None
    history = [r for r in records if r.get("signature") == signature]
    failed = [r for r in history if r.get("verdict") == "FAIL"]
    if not failed:
        return None
    described = f"{describe_signature(signature)} (node {node.id})"
    form = str(signature[1]) if len(signature) > 1 else ""
    if form != "write":
        return RepeatAssessment(
            True,
            f"{described} — the signature is the approach's full "
            "substance (command text / recorded parameters), so the "
            "match is the measured-failed approach itself",
        )
    candidate = node_payload(node)
    if candidate is not None:
        confession = deterministic_hollow_evidence(candidate)
        if confession is not None:
            line, marker = confession
            return RepeatAssessment(
                True,
                f"{described} — the plan's payload is hollow by the "
                f"deterministic confession rule ({marker!r}): {line}",
            )
    recorded = [
        (r, payload)
        for r in failed
        for payload in [approach_payload(r.get("approach") or {})]
        if payload is not None
    ]
    if candidate is not None and recorded:
        normalized = normalize_payload(candidate)
        for record, payload in recorded:
            if normalized == normalize_payload(payload):
                return RepeatAssessment(
                    True,
                    f"{described} — the plan's payload is identical to "
                    "the payload already measured FAIL for this goal "
                    f"(run {record.get('run_id')})",
                )
        return RepeatAssessment(
            False,
            f"warning: {described} repeats the mechanism and targets "
            "of an approach measured FAIL for this goal "
            f"({'; '.join(str(r.get('lesson', '')) for r in failed)}), "
            "but its payload differs from every recorded failed "
            "payload and carries no deterministic hollow evidence; "
            "proceeding — the historical failure rides as this "
            "warning, and the new payload is measured on its own",
        )
    # No payload comparison possible: fall back to verdict history.
    newest = history[-1] if history else None
    if newest is not None and newest.get("verdict") == "PASS":
        return RepeatAssessment(
            False,
            f"warning: {described} matches an approach measured FAIL "
            f"for this goal (run {failed[-1].get('run_id')}), but the "
            "same approach was later measured PASS "
            f"(run {newest.get('run_id')}); the failure is superseded "
            "in experiment memory — proceeding with this warning",
        )
    return RepeatAssessment(
        True,
        f"{described} — no payload evidence distinguishes the plan "
        "from the approach measured FAIL for this goal "
        f"(run {failed[-1].get('run_id')})",
    )


class Judge:
    """Stateful per-run judge: budget accounting, decisions, re-plan briefs."""

    def __init__(self, budget: RunBudget) -> None:
        self.budget = budget
        self.started = time.monotonic()
        self.replans_used = 0
        # BACKLOG #167: per-branch re-plan accounting. The run-global
        # counter above is kept for compatibility, but charges are
        # recorded per branch (root-ancestor key, see branches.py);
        # a parked branch is never charged — parking waits on
        # external input and is not evidence about the work.
        self.replans_by_branch: dict[str, int] = {}
        self.attempts_by_hypothesis: dict[str, int] = {}
        self.retries_by_node: dict[str, int] = {}
        self.unmeasurable_streak: dict[str, int] = {}
        self.progress = ProgressTracker()
        # Diagnostic fingerprints of the briefs this judge has already
        # issued in this run, keyed by fingerprint with the plan
        # version first briefed — a later brief whose failed node
        # reproduces one names the repeat (see build_replan_brief).
        self._briefed_diagnostics: dict[str, int] = {}
        # Re-plan anchoring state (2026-11-23): the failing-test set
        # of the previous brief this judge issued and the plan
        # version that set was first briefed at, plus the run's
        # write history — each declared target's last-writing plan
        # version, and every target ever declared — from which the
        # brief's stagnation record and file lists are computed.
        self._previous_failing_tests: frozenset[str] | None = None
        self._failing_tests_since: int | None = None
        # BACKLOG #151 Fix C: the previous brief's per-failing-test
        # definition hashes (see _failing_test_definition_hashes),
        # the comparison base for the stagnation record's
        # definitions_identical verdict, and the stagnation
        # episodes (failing set + unchanged-since version) that
        # have already spent their one feedback retry.
        self._previous_failing_definitions: dict[str, str] = {}
        self._stagnation_feedback_episodes: set[
            tuple[frozenset[str], Any]
        ] = set()
        self._file_last_written: dict[str, int] = {}
        self._declared_targets: set[str] = set()
        # BACKLOG #164 (A-1): repair no-op records, in the order
        # the loop noted them (one per no-op candidate version).
        self._repair_noops: list[dict[str, Any]] = []
        # Historical warnings from the cross-run substance check in
        # validate_delta_plan: signature matches the check cleared
        # to proceed. The loop drains this list into the accepted
        # delta plan's metadata — a cleared repeat is recorded,
        # never silent (see assess_approach_repeat).
        self.repeat_warnings: list[str] = []
        # Check-state history (campaign build #18): every check
        # this judge has recorded, keyed by check identity with a
        # per-version ok map, plus the label and newest detail of
        # its most recent record — the raw material of the brief's
        # regression facts (see _regression_fields). Fed by
        # build_replan_brief from the measurements and probe
        # results of the version being briefed; a version recorded
        # twice (a retry re-executes it before the re-plan) keeps
        # its newest states.
        self._check_history: dict[str, dict[int, bool]] = {}
        self._check_labels: dict[str, str] = {}
        self._check_details: dict[str, str] = {}
        # Clause implement-facts history (clearance-v2 smoke
        # diagnosis, 2026-12-20): per clause, the implement_nodes /
        # implement_passed from the most recent briefed version that
        # declared implementation nodes for that clause. A verify-only
        # version carries no implementation evidence, so _clause_fields
        # carries these forward instead of resetting them to
        # false/[] (run 56 v004 shape). Updated only from versions
        # that declare implementation nodes for the clause.
        # Landed-facts persistence (2026-12-21, run 64): the carry
        # is per-clause — a version that re-declares other clauses
        # but not this one likewise carries this clause's history
        # forward; only a version whose own implement node for the
        # clause stamps new facts (a FAIL revokes the landing).
        self._clause_implement_history: dict[str, dict[str, Any]] = {}

    # ── Bookkeeping ──────────────────────────────────────────────────────

    def record_pass(self, ran_nodes: list[PlanNode]) -> None:
        """Record one executor pass: count attempts per hypothesis."""
        for node in ran_nodes:
            key = node.hypothesis or node.id
            self.attempts_by_hypothesis[key] = self.attempts_by_hypothesis.get(key, 0) + 1
            if _is_unmeasurable(node):
                self.unmeasurable_streak[node.id] = self.unmeasurable_streak.get(node.id, 0) + 1
            else:
                self.unmeasurable_streak[node.id] = 0

    def wall_clock_exceeded(self) -> bool:
        return (time.monotonic() - self.started) > self.budget.max_wall_clock_s

    def charge_replan(self, plan: ExecutionPlan) -> None:
        """Charge one re-plan: the global counter plus one unit to
        each branch that carries a FAILED node in this plan. Parked
        and waiting branches are never charged (BACKLOG #167)."""
        self.replans_used += 1
        registry = _build_registry(plan)
        charged: set[str] = set()
        for node in plan.nodes:
            if node.status == PlanStatus.FAILED:
                charged.add(registry.branch_key(node.id))
        for key in sorted(charged):
            self.replans_by_branch[key] = self.replans_by_branch.get(key, 0) + 1

    def charge_branch_replan(self, branch_key: str) -> None:
        """Charge one re-plan to exactly one branch (BACKLOG #167,
        per-branch decide): the global counter keeps counting every
        re-plan the run produces, and the branch's own ledger takes
        the unit. The loop calls this when a branch's re-plan is
        actually produced — one branch per plan version — so a
        sibling branch's budget is never spent by this branch's
        failures."""
        self.replans_used += 1
        self.replans_by_branch[branch_key] = (
            self.replans_by_branch.get(branch_key, 0) + 1
        )

    @property
    def run_wide_replan_cap(self) -> int:
        """The run-wide re-plan cap (QUEUE W W2, 2026-12-29): the
        total re-plans this run may spend across ALL branches.

        The verdict-layer follow-up named at the c9ae8b7 landing
        (verdict-layer-fix-2026-12-27.md): under the #167 reading
        max_replans is a per-branch budget, so the run's total
        multiplied by branch count — three branches burned 9
        re-plans against a cap of 3 in h3-t1 draw 1. The cap is
        shared and non-resetting (the shared repair-budget shape
        the verdict-layer design took from Aider/SWE-agent):
        every charge, from any branch, draws the one run-wide
        counter ``replans_used``. Reads as the budget's
        ``max_replans_run_wide`` when set, else ``max_replans``
        itself — that field's documented per-run meaning."""
        if self.budget.max_replans_run_wide is not None:
            return self.budget.max_replans_run_wide
        return self.budget.max_replans

    def run_wide_remaining(self) -> int:
        """Re-plans the whole run still holds under the run-wide cap."""
        return max(self.run_wide_replan_cap - self.replans_used, 0)

    def branch_remaining(self, branch_key: str) -> int:
        """Re-plans one branch can still spend: its per-branch
        remaining (max_replans per branch, design §2) bounded by
        the run-wide remaining (QUEUE W W2) — a branch never
        holds more than the run itself holds."""
        return max(
            min(
                self.budget.max_replans
                - self.replans_by_branch.get(branch_key, 0),
                self.run_wide_remaining(),
            ),
            0,
        )

    def snapshot_state(self) -> dict[str, Any]:
        """The judge's full live state as a JSON-safe dict.

        BACKLOG #167 step 2: the loop persists this into
        run_state.json at every decision point, park, and finish, so
        a later resume can reconcile from the file alone. Sets and
        frozensets become sorted lists; the check history's integer
        version keys become strings. The wall clock is the one field
        that cannot persist as a raw value — a monotonic reading is
        meaningless in another process — so it is stored as the
        elapsed seconds against the budget, which is all a resumer
        needs to reconstruct the remaining budget.
        """
        return {
            "budget": self.budget.model_dump(mode="json"),
            "elapsed_s": time.monotonic() - self.started,
            "replans_used": self.replans_used,
            "replans_by_branch": dict(self.replans_by_branch),
            "attempts_by_hypothesis": dict(self.attempts_by_hypothesis),
            "retries_by_node": dict(self.retries_by_node),
            "unmeasurable_streak": self.unmeasurable_streak,
            "progress": {
                "passed_signatures": sorted(self.progress.passed_signatures),
                "stale_replans": self.progress.stale_replans,
                "passed_signatures_by_branch": {
                    key: sorted(signatures)
                    for key, signatures in sorted(
                        self.progress.passed_signatures_by_branch.items()
                    )
                },
                "stale_replans_by_branch": dict(
                    self.progress.stale_replans_by_branch
                ),
            },
            "briefed_diagnostics": sorted(self._briefed_diagnostics),
            "previous_failing_tests": (
                sorted(self._previous_failing_tests)
                if self._previous_failing_tests is not None
                else None
            ),
            "failing_tests_since": self._failing_tests_since,
            "previous_failing_definitions": dict(
                self._previous_failing_definitions
            ),
            "stagnation_feedback_episodes": [
                {
                    "failing_tests": sorted(failing),
                    "unchanged_since_version": since,
                }
                for failing, since in sorted(
                    self._stagnation_feedback_episodes,
                    key=lambda episode: (episode[1], sorted(episode[0])),
                )
            ],
            "file_last_written": dict(self._file_last_written),
            "declared_targets": sorted(self._declared_targets),
            "repair_noops": [dict(noop) for noop in self._repair_noops],
            "repeat_warnings": list(self.repeat_warnings),
            "check_history": {
                check: {
                    str(version): passed
                    for version, passed in sorted(versions.items())
                }
                for check, versions in sorted(self._check_history.items())
            },
            "check_labels": dict(self._check_labels),
            "check_details": dict(self._check_details),
            "clause_implement_history": {
                clause_id: {
                    "implement_nodes": list(fact.get("implement_nodes") or []),
                    "implement_passed": bool(fact.get("implement_passed")),
                }
                for clause_id, fact in sorted(
                    self._clause_implement_history.items()
                )
            },
        }

    @classmethod
    def from_snapshot(
        cls,
        budget: RunBudget,
        snapshot: dict[str, Any],
        *,
        current_version: int = 1,
    ) -> "Judge":
        """Rebuild a judge from a snapshot_state() dict.

        BACKLOG #167 step 3: resume restores the judge from
        run_state.json instead of starting a fresh one with a full
        budget (one of the two named defects of the old resume_run).
        The budget is the caller's — the contract handed to the
        resume — because contracts change between runs by a human
        act; every counter comes from the snapshot. The wall clock
        accumulates across segments: ``started`` is backdated by
        the persisted elapsed seconds, so wall_clock_exceeded
        compares the run's total against the budget, as the design
        specifies. One field restores conservatively:
        briefed_diagnostics persists as bare fingerprints (the
        snapshot keeps no first-briefed version), so each is
        restored as briefed at ``current_version`` — a later brief
        may cite the resume's version for a diagnostic first
        briefed earlier, never the reverse.
        """
        judge = cls(budget)
        if not snapshot:
            return judge
        judge.started = time.monotonic() - float(snapshot.get("elapsed_s") or 0.0)
        judge.replans_used = int(snapshot.get("replans_used") or 0)
        judge.replans_by_branch = {
            str(key): int(value)
            for key, value in (snapshot.get("replans_by_branch") or {}).items()
        }
        judge.attempts_by_hypothesis = {
            str(key): int(value)
            for key, value in (snapshot.get("attempts_by_hypothesis") or {}).items()
        }
        judge.retries_by_node = {
            str(key): int(value)
            for key, value in (snapshot.get("retries_by_node") or {}).items()
        }
        judge.unmeasurable_streak = {
            str(key): int(value)
            for key, value in (snapshot.get("unmeasurable_streak") or {}).items()
        }
        progress = snapshot.get("progress") or {}
        judge.progress.passed_signatures = set(
            progress.get("passed_signatures") or []
        )
        judge.progress.stale_replans = int(progress.get("stale_replans") or 0)
        # BACKLOG #167 (per-branch decide): the per-branch stall
        # state restores when the snapshot carries it; records
        # written before it existed restore empty — a resumed branch
        # then starts with a fresh stall count, never a spent one.
        judge.progress.passed_signatures_by_branch = {
            str(key): {str(sig) for sig in signatures or []}
            for key, signatures in (
                progress.get("passed_signatures_by_branch") or {}
            ).items()
        }
        judge.progress.stale_replans_by_branch = {
            str(key): int(value)
            for key, value in (
                progress.get("stale_replans_by_branch") or {}
            ).items()
        }
        judge._briefed_diagnostics = {
            str(fingerprint): int(current_version)
            for fingerprint in snapshot.get("briefed_diagnostics") or []
        }
        previous_failing = snapshot.get("previous_failing_tests")
        judge._previous_failing_tests = (
            frozenset(str(test) for test in previous_failing)
            if previous_failing is not None
            else None
        )
        judge._failing_tests_since = snapshot.get("failing_tests_since")
        judge._previous_failing_definitions = {
            str(key): str(value)
            for key, value in (
                snapshot.get("previous_failing_definitions") or {}
            ).items()
        }
        judge._stagnation_feedback_episodes = {
            (
                frozenset(
                    str(test) for test in episode.get("failing_tests") or []
                ),
                episode.get("unchanged_since_version"),
            )
            for episode in snapshot.get("stagnation_feedback_episodes") or []
        }
        judge._file_last_written = {
            str(key): int(value)
            for key, value in (snapshot.get("file_last_written") or {}).items()
        }
        judge._declared_targets = {
            str(target) for target in snapshot.get("declared_targets") or []
        }
        judge._repair_noops = [
            dict(noop) for noop in snapshot.get("repair_noops") or []
        ]
        judge.repeat_warnings = [
            str(warning) for warning in snapshot.get("repeat_warnings") or []
        ]
        judge._check_history = {
            str(check): {
                int(version): bool(ok) for version, ok in versions.items()
            }
            for check, versions in (snapshot.get("check_history") or {}).items()
        }
        judge._check_labels = {
            str(key): str(value)
            for key, value in (snapshot.get("check_labels") or {}).items()
        }
        judge._check_details = {
            str(key): str(value)
            for key, value in (snapshot.get("check_details") or {}).items()
        }
        judge._clause_implement_history = {
            str(clause_id): {
                "implement_nodes": [
                    str(node) for node in fact.get("implement_nodes") or []
                ],
                "implement_passed": bool(fact.get("implement_passed")),
            }
            for clause_id, fact in (
                snapshot.get("clause_implement_history") or {}
            ).items()
            if isinstance(fact, dict)
        }
        return judge

    def branch_verdicts(self, plan: ExecutionPlan) -> dict[str, dict]:
        """Per-branch verdicts for this plan (branches.branch_verdicts),
        each stamped with that branch's re-plan charge so far."""
        verdicts = _branch_verdicts(plan)
        for key, entry in verdicts.items():
            entry["replans_charged"] = self.replans_by_branch.get(key, 0)
        return verdicts

    def remaining_budget(self) -> dict[str, Any]:
        return {
            "replans": self.run_wide_remaining(),
            "wall_clock_s": max(
                self.budget.max_wall_clock_s - (time.monotonic() - self.started), 0.0
            ),
            "max_attempts_per_hypothesis": self.budget.max_attempts_per_hypothesis,
            "max_nodes": self.budget.max_nodes,
            "max_money": self.budget.max_money,
        }

    # ── Decisions ────────────────────────────────────────────────────────

    def _run_level_decision(
        self, plan: ExecutionPlan
    ) -> JudgeDecision | None:
        """The outcomes that stay run-level under per-branch decide
        (design §2: the per-branch ladder plus "the run-level checks
        that stay run-level: wall clock, and the plan-COMPLETED
        case" — and, as landed, a missing capability and a repeated
        UNMEASURABLE, which are verdicts on the plan as specified,
        not on one branch's work). Returns the decision when one of
        them governs this pass, else None: the pass's failures are
        branch business. The constructions are decide()'s own head,
        shared verbatim so the two entry points cannot drift."""
        if plan.status == PlanStatus.COMPLETED:
            return JudgeDecision(Decision.CONTINUE, "all nodes succeeded")

        needs_tool = [n for n in plan.nodes if n.status == PlanStatus.NEEDS_TOOL]
        if needs_tool:
            return JudgeDecision(
                Decision.ESCALATE,
                "missing capability: "
                + ", ".join(n.assigned_claw or n.id for n in needs_tool),
                failure_class="missing_tool",
            )
        if self.wall_clock_exceeded():
            return JudgeDecision(
                Decision.ESCALATE,
                f"wall-clock budget spent ({self.budget.max_wall_clock_s}s)",
                failure_class="wall_clock",
            )

        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not failed:
            # BACKLOG #167: a plan whose only unfinished business is a
            # parked branch (a node waiting on external input, its
            # dependents WAITING) is not an escalation and spends no
            # budget. The walk stops at the parked node; every other
            # branch has already run. Report per-branch and continue.
            parked = [n for n in plan.nodes if n.status == PlanStatus.PARKED]
            if parked:
                return JudgeDecision(
                    Decision.CONTINUE,
                    "branch parked on external input: "
                    + "; ".join(
                        f"{n.id}: {n.park_reason or 'waiting on external input'}"
                        for n in parked
                    ),
                )
            # Plan is not COMPLETED but nothing failed (e.g. cancelled).
            return JudgeDecision(
                Decision.ESCALATE,
                f"plan ended in state {plan.status.value}",
                failure_class="plan_state",
            )

        # Repeated UNMEASURABLE is an escalation, not a re-plan: the plan
        # is underspecified and re-planning the same way will not fix it.
        for node in failed:
            if self.unmeasurable_streak.get(node.id, 0) >= 2:
                return JudgeDecision(
                    Decision.ESCALATE,
                    f"node {node.id!r} unmeasurable twice in a row; "
                    "the plan is underspecified",
                    failure_class="unmeasurable",
                )
        return None

    def decide(
        self, plan: ExecutionPlan, measurements: list[dict[str, Any]]
    ) -> JudgeDecision:
        """Decide the next step from a finished executor pass."""
        run_level = self._run_level_decision(plan)
        if run_level is not None:
            return run_level
        if plan.status == PlanStatus.COMPLETED:
            return JudgeDecision(Decision.CONTINUE, "all nodes succeeded")

        needs_tool = [n for n in plan.nodes if n.status == PlanStatus.NEEDS_TOOL]
        if needs_tool:
            return JudgeDecision(
                Decision.ESCALATE,
                "missing capability: "
                + ", ".join(n.assigned_claw or n.id for n in needs_tool),
                failure_class="missing_tool",
            )
        if self.wall_clock_exceeded():
            return JudgeDecision(
                Decision.ESCALATE,
                f"wall-clock budget spent ({self.budget.max_wall_clock_s}s)",
                failure_class="wall_clock",
            )

        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not failed:
            # BACKLOG #167: a plan whose only unfinished business is a
            # parked branch (a node waiting on external input, its
            # dependents WAITING) is not an escalation and spends no
            # budget. The walk stops at the parked node; every other
            # branch has already run. Report per-branch and continue.
            parked = [n for n in plan.nodes if n.status == PlanStatus.PARKED]
            if parked:
                return JudgeDecision(
                    Decision.CONTINUE,
                    "branch parked on external input: "
                    + "; ".join(
                        f"{n.id}: {n.park_reason or 'waiting on external input'}"
                        for n in parked
                    ),
                )
            # Plan is not COMPLETED but nothing failed (e.g. cancelled).
            return JudgeDecision(
                Decision.ESCALATE,
                f"plan ended in state {plan.status.value}",
                failure_class="plan_state",
            )

        # Repeated UNMEASURABLE is an escalation, not a re-plan: the plan
        # is underspecified and re-planning the same way will not fix it.
        for node in failed:
            if self.unmeasurable_streak.get(node.id, 0) >= 2:
                return JudgeDecision(
                    Decision.ESCALATE,
                    f"node {node.id!r} unmeasurable twice in a row; "
                    "the plan is underspecified",
                    failure_class="unmeasurable",
                )

        # Transient failures only: retry the timed-out nodes, unchanged.
        timeout_nodes = [n for n in failed if _is_timeout(n)]
        # Environment failures (build #21): the node's command never
        # started — its interpreter/binary does not exist here. That
        # is not evidence about the work and re-planning cannot fix
        # it (the planner's commands are grounded deterministically),
        # so such nodes are not informative either; a pass whose only
        # failures are environmental escalates as an environment
        # failure instead of spending the re-plan budget.
        environment_nodes = [n for n in failed if _is_environment_failure(n)]
        informative = [
            n
            for n in failed
            if n not in timeout_nodes and n not in environment_nodes
        ]
        if environment_nodes and not informative and not timeout_nodes:
            return JudgeDecision(
                Decision.ESCALATE,
                "environment failure: "
                + "; ".join(
                    f"{n.id}: {n.error or 'command could not start'}"
                    for n in environment_nodes
                )
                + " — the command's interpreter/binary does not exist "
                "in this environment (exit 127); re-planning cannot fix it",
                failure_class="environment",
            )
        if timeout_nodes and not informative:
            retryable = [
                n
                for n in timeout_nodes
                if self.retries_by_node.get(n.id, 0) < n.max_retries
                and self.attempts_by_hypothesis.get(n.hypothesis or n.id, 0)
                < self.budget.max_attempts_per_hypothesis
            ]
            if retryable:
                # BACKLOG #160 (F5): a retry never replays a
                # timed-out verify command byte-identically —
                # against a deterministic hang that spends the
                # whole retry budget on one outcome (run 1 at
                # 5d2ec08: 3 x 300.0s). Each retryable node gets
                # the varied invocation for its retry number when
                # one can be derived (see
                # _varied_timeout_retry_command); the loop applies
                # the overrides as it resets the nodes.
                overrides: dict[str, str] = {}
                for node in retryable:
                    self.retries_by_node[node.id] = (
                        self.retries_by_node.get(node.id, 0) + 1
                    )
                    varied = _varied_timeout_retry_command(
                        node, self.retries_by_node[node.id]
                    )
                    if varied:
                        overrides[node.id] = varied
                return JudgeDecision(
                    Decision.RETRY,
                    "transient timeout; retries remain",
                    retry_node_ids=[n.id for n in retryable],
                    retry_command_overrides=overrides,
                )
            return JudgeDecision(
                Decision.ESCALATE,
                "timed-out nodes exhausted their retries",
                failure_class="timeout_retries_exhausted",
            )

        # Informative failure: re-plan if budget and progress allow.
        if self.replans_used >= self.run_wide_replan_cap:
            return JudgeDecision(
                Decision.ESCALATE,
                f"re-plan budget spent ({self.run_wide_replan_cap} re-plans)",
                failure_class="replan_budget_spent",
            )
        if self.progress.stalled():
            return JudgeDecision(
                Decision.ESCALATE,
                "no criterion has newly passed across "
                f"{ProgressTracker.STALL_LIMIT} re-plans; stalled",
                failure_class="stalled",
            )
        return JudgeDecision(
            Decision.REPLAN,
            "informative failure: "
            + "; ".join(f"{n.id}: {n.error or 'failed'}" for n in failed),
        )

    def decide_branches(
        self,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        key_fn: Any = None,
    ) -> BranchDecisionSet:
        """Decide the next step per branch (BACKLOG #167, design §2).

        The run-level outcomes are checked first and returned as
        ``run_decision`` (see _run_level_decision). Otherwise the
        pass's FAILED nodes are grouped by branch — ``key_fn`` maps
        a node to its branch key (the loop passes the run's
        effective key: responds_to grouping, then the version's
        provenance branch, then the plan registry's root key; with
        no key_fn the registry key is used) — and each branch gets
        decide()'s own ladder scoped to its failures: its timeouts
        retry within the branch, its environment failures close it
        without a charge, and its informative failures re-plan
        against ITS OWN budget (``replans_by_branch``) and stall
        counter, closing FAILED with cause ``replan_budget_spent``
        or ``stalled`` when either is spent — scoped to itself, so
        a sibling branch's budget and verdict are untouched.
        """
        run_level = self._run_level_decision(plan)
        if run_level is not None:
            return BranchDecisionSet(run_decision=run_level, branches=[])
        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        registry = _build_registry(plan)
        key_of = key_fn or (lambda node: registry.branch_key(node.id))
        groups: dict[str, list[PlanNode]] = {}
        order: list[str] = []
        for node in failed:
            key = key_of(node)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(node)
        # QUEUE W W2: REPLANs granted earlier in THIS pass count
        # against the run-wide cap for the branches decided after
        # them — charges land in the loop after the whole set is
        # decided, so the judge accounts its own grants here or a
        # single pass could mint a full per-branch budget per
        # branch in one decision point.
        branches: list[BranchDecision] = []
        granted = 0
        for key in order:
            branch_decision = self._decide_branch(
                key, groups[key], granted_replans=granted
            )
            if branch_decision.decision.decision == Decision.REPLAN:
                granted += 1
            branches.append(branch_decision)
        return BranchDecisionSet(run_decision=None, branches=branches)

    def _decide_branch(
        self,
        branch_key: str,
        failed: list[PlanNode],
        granted_replans: int = 0,
    ) -> BranchDecision:
        """decide()'s ladder, scoped to one branch's failed nodes.

        The classifications and reason strings are decide()'s own;
        what changes is the scope: retries are this branch's nodes,
        the budget read is this branch's ledger, the stall read is
        this branch's counter, and an ESCALATE here closes this
        branch — the loop, not the judge, decides what the run does
        with the branches that remain.
        """
        failed_ids = [n.id for n in failed]
        # Transient failures only: retry the timed-out nodes, unchanged.
        timeout_nodes = [n for n in failed if _is_timeout(n)]
        # Environment failures (build #21): the node's command never
        # started — its interpreter/binary does not exist here. That
        # is not evidence about the work and re-planning cannot fix
        # it, so such nodes are not informative either; a branch whose
        # only failures are environmental closes as an environment
        # failure instead of spending its re-plan budget.
        environment_nodes = [n for n in failed if _is_environment_failure(n)]
        informative = [
            n
            for n in failed
            if n not in timeout_nodes and n not in environment_nodes
        ]
        if environment_nodes and not informative and not timeout_nodes:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "environment failure: "
                    + "; ".join(
                        f"{n.id}: {n.error or 'command could not start'}"
                        for n in environment_nodes
                    )
                    + " — the command's interpreter/binary does not exist "
                    "in this environment (exit 127); re-planning cannot fix it",
                    failure_class="environment",
                ),
                failed_ids,
            )
        if timeout_nodes and not informative:
            retryable = [
                n
                for n in timeout_nodes
                if self.retries_by_node.get(n.id, 0) < n.max_retries
                and self.attempts_by_hypothesis.get(n.hypothesis or n.id, 0)
                < self.budget.max_attempts_per_hypothesis
            ]
            if retryable:
                # BACKLOG #160 (F5): a retry never replays a
                # timed-out verify command byte-identically (see
                # decide()). Each retryable node gets the varied
                # invocation for its retry number when one can be
                # derived; the loop applies the overrides as it
                # resets the nodes.
                overrides: dict[str, str] = {}
                for node in retryable:
                    self.retries_by_node[node.id] = (
                        self.retries_by_node.get(node.id, 0) + 1
                    )
                    varied = _varied_timeout_retry_command(
                        node, self.retries_by_node[node.id]
                    )
                    if varied:
                        overrides[node.id] = varied
                return BranchDecision(
                    branch_key,
                    JudgeDecision(
                        Decision.RETRY,
                        "transient timeout; retries remain",
                        retry_node_ids=[n.id for n in retryable],
                        retry_command_overrides=overrides,
                    ),
                    failed_ids,
                )
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "timed-out nodes exhausted their retries",
                    failure_class="timeout_retries_exhausted",
                ),
                failed_ids,
            )

        # Informative failure: re-plan if the BRANCH's budget and
        # the BRANCH's progress allow (design §2: max_replans reads
        # as re-plans per branch).
        if self.replans_by_branch.get(branch_key, 0) >= self.budget.max_replans:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    f"re-plan budget spent ({self.budget.max_replans} re-plans)",
                    failure_class="replan_budget_spent",
                ),
                failed_ids,
            )
        # QUEUE W W2 (2026-12-29): the run-wide cap. This branch's
        # own ledger may hold units while the RUN's total is spent
        # — by siblings in earlier passes, or by REPLANs already
        # granted in this pass (granted_replans). Exhaustion is the
        # same named outcome as a per-branch spend, decided here
        # deterministically with no model call: the branch closes
        # replan_budget_spent, and the c9ae8b7 verdict layer reads
        # the closure exactly as it reads a per-branch spend.
        if self.replans_used + granted_replans >= self.run_wide_replan_cap:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "run-wide re-plan budget spent "
                    f"({self.run_wide_replan_cap} re-plans across the run)",
                    failure_class="replan_budget_spent",
                ),
                failed_ids,
            )
        if self.progress.branch_stalled(branch_key):
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "no criterion has newly passed across "
                    f"{ProgressTracker.STALL_LIMIT} re-plans; stalled",
                    failure_class="stalled",
                ),
                failed_ids,
            )
        return BranchDecision(
            branch_key,
            JudgeDecision(
                Decision.REPLAN,
                "informative failure: "
                + "; ".join(f"{n.id}: {n.error or 'failed'}" for n in failed),
            ),
            failed_ids,
        )

    # ── Re-plan briefs ───────────────────────────────────────────────────

    def build_replan_brief(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        memory: list[dict[str, Any]],
        plan_version: int,
        failed_node_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Structured brief for the planner: same goal, new information.

        BACKLOG #167 (per-branch decide): with ``failed_node_ids``
        given, the brief is scoped to those failed nodes — one
        branch's failures, the brief that branch's re-plan decision
        produced. The plan-wide context (clauses, check history,
        regression facts) is unchanged; only the failed-node entries
        and the anchoring built from them narrow. Without it, the
        brief covers every FAILED node in the plan, exactly as
        before."""
        failed = [
            n
            for n in plan.nodes
            if n.status == PlanStatus.FAILED
            and (failed_node_ids is None or n.id in failed_node_ids)
        ]
        failed_entries: list[dict[str, Any]] = []
        new_fingerprints: dict[str, int] = {}
        for n in failed:
            diagnostics = _failure_diagnostics(n)
            entry: dict[str, Any] = {
                "id": n.id,
                "objective": n.objective,
                "hypothesis": n.hypothesis,
                "assigned_claw": n.assigned_claw,
                # The node's inputs ride along so repeat detection
                # (validate_delta_plan) can compute the failed
                # approach's substance signature from what the
                # node actually did, not from its wording. The
                # planner's brief prompt reads only the prose
                # fields and the bounded diagnostics below; the raw
                # inputs are for the judge.
                "inputs": dict(n.inputs or {}),
                "measurement": n.measurement,
                "error": n.error,
                # The failure's substance, from the node's own
                # captured output: the criterion detail alone
                # ("exit_code 1 != 0") tells the planner THAT the
                # node failed, never WHAT failed. Empty when the
                # node captured no output.
                "diagnostics": diagnostics,
                # BACKLOG #147: the implementation-file traceback
                # frames + first exception line from the node's
                # full captured output, so the re-plan brief names
                # the implementation defect, not just the unittest
                # tail. Empty when no impl frame exists.
                "implementation_traceback": implementation_traceback(
                    n,
                    worktree_root=(plan.metadata or {}).get("repo_root"),
                    produced_files=write_targets_for_nodes(plan.nodes),
                ),
            }
            fingerprint = _diagnostic_fingerprint(diagnostics)
            if fingerprint is not None:
                first_version = self._briefed_diagnostics.get(fingerprint)
                if first_version is not None and first_version < plan_version:
                    entry["repeated_diagnostic"] = fingerprint
                    entry["repeated_from_version"] = first_version
                new_fingerprints.setdefault(fingerprint, plan_version)
            failed_entries.append(entry)
        self._briefed_diagnostics.update(new_fingerprints)
        # Re-plan brief payload bound (run 69 / run 26 overflow):
        # cap the two payloads that can make the next re-plan
        # un-callable, at this construction seam. No-ops at or
        # under the caps, so an ordinary brief is byte-identical.
        failed_entries, failed_bound = _bound_failed_entries(failed_entries)
        memory, memory_bound = _bound_memory(memory)
        brief = {
            "goal": contract.model_dump(mode="json"),
            "plan_id": plan.plan_id,
            "plan_version": plan_version,
            "failed_nodes": failed_entries,
            "measurements": measurements,
            "memory": memory,
            "remaining_budget": self.remaining_budget(),
            "instruction": (
                "Produce a delta plan. Do not repeat a recorded failed "
                "approach: repeats are detected structurally, by "
                "capability and targets, never by wording — if you "
                "revisit a failed node's ground, change the mechanism "
                "or the targets. Shrink scope before growing it."
            ),
        }
        if failed_bound is not None:
            brief["failed_nodes_bound"] = failed_bound
        if memory_bound is not None:
            brief["memory_bound"] = memory_bound
        brief.update(self._anchoring_fields(plan, plan_version, failed))
        brief.update(self._clause_fields(plan))
        brief.update(self._timeout_repair_target_fields(plan, brief))
        self._record_check_states(plan, plan_version, measurements)
        brief.update(self._regression_fields(plan_version))
        return brief

    def _record_check_states(
        self,
        plan: ExecutionPlan,
        plan_version: int,
        measurements: list[dict[str, Any]],
    ) -> None:
        """Fold one version's check states into the history.

        Sources: the version's measurements (the brief's own
        argument) and the contract probe results the loop stamped
        into the plan metadata after the version executed — the
        same records _clause_fields reads. Nothing here is model
        output; see check_states.
        """
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        states = check_states(
            measurements,
            probe_results if isinstance(probe_results, list) else [],
        )
        for key, state in states.items():
            self._check_history.setdefault(key, {})[plan_version] = state["ok"]
            self._check_labels[key] = state["label"]
            if state["detail"]:
                self._check_details[key] = state["detail"]

    def _regression_fields(self, plan_version: int) -> dict[str, Any]:
        """The brief's regression facts (campaign build #18).

        Checks that were green in an earlier version of this run
        and are red in the version being briefed — ground an
        earlier version had and the current tree lost (arm #27:
        a v2 seam edit made the wrong-method probe flows green;
        v4's rewrite dropped the handler, the shipped tree
        answered 501, and no brief ever said so). Computed from
        the recorded check history, never from model output.
        Present only when non-empty, so a brief with no
        regressions is exactly the brief of before.
        """
        facts = regressed_checks(
            self._check_history,
            self._check_labels,
            self._check_details,
            plan_version,
        )
        return {"regression_facts": facts} if facts else {}

    def _timeout_repair_target_fields(
        self, plan: ExecutionPlan, brief: dict[str, Any]
    ) -> dict[str, Any]:
        """The brief's F7 repair targets (BACKLOG #160).

        Stamped only for the timeout shape: the brief names no
        failing tests (nothing attributes the failure to any test)
        and at least one failed node timed out. The targets are
        the non-test files written by the nodes that implement
        the brief's uncovered clauses — the implementation files
        the re-plan should repair, named by the system so the
        planner's prompt can steer at them (see the target-
        steering block in planner._format_brief_for_prompt).
        A test-suspect determination cannot arise in this shape:
        the suspect evidence is traceback frames in test files,
        and a timeout's captured output carries none — the run-1
        dots shape is exactly why the brief is blind. Any other
        brief shape returns {} and the brief is unchanged.
        """
        if brief.get("failing_tests"):
            return {}
        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not any(_is_timeout(n) for n in failed):
            return {}
        uncovered_ids = {
            str(entry.get("id"))
            for entry in brief.get("uncovered_clauses") or []
            if isinstance(entry, dict) and entry.get("id")
        }
        if not uncovered_ids:
            return {}
        targets: set[str] = set()
        for node in plan.nodes:
            implements, _verifies, error = node_clause_declaration(node)
            if error is not None or not (set(implements) & uncovered_ids):
                continue
            for target in write_targets_for_node(node):
                if not _is_test_path_j(target):
                    targets.add(target)
        if not targets:
            return {}
        return {"implementation_repair_targets": sorted(targets)}

    def _clause_fields(self, plan: ExecutionPlan) -> dict[str, Any]:
        """The brief's contract-clause record (campaign build #3).

        Computed from the plan's frozen clause list (plan metadata,
        system-stamped at planning), the current plan's coverage
        declarations and node outcomes, and the loop's latest probe
        results — never from model output. Because the brief is
        rebuilt from current state at every version, a clause stays
        listed until it verifies: the re-plan always sees the full
        open obligation set next to the failing tests, including
        obligations no test has ever exercised (the arm-#10/#11
        blindness, where defects outside the loop's own failing
        tests were never targeted). Empty for plans whose goal
        named no contract.
        """
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return {}
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        probe_list = probe_results if isinstance(probe_results, list) else []
        waivers_raw = (plan.metadata or {}).get(WAIVERS_METADATA_KEY)
        # BACKLOG #143 Bundle 2 (diagnosis #142, item C): the
        # re-plan split's system-side classification input,
        # computed here from this plan version's own clause
        # declarations and node outcomes — the planner must not
        # have to trust brief-entry fields or reasons spellings
        # to tell a collateral verify-only clause from a clause
        # that genuinely needs implementing. Carry-forward
        # (clearance-v2 diagnosis, 2026-12-20): a verify-only
        # version inherits implement facts from the most recent
        # version that had them (see clause_system_facts).
        facts = clause_system_facts(
            clauses,
            plan.nodes,
            probe_list,
            previous_facts=self._clause_implement_history or None,
        )
        for clause_id, fact in facts.items():
            if fact.get("implement_nodes"):
                self._clause_implement_history[clause_id] = {
                    "implement_nodes": list(fact["implement_nodes"]),
                    "implement_passed": bool(fact.get("implement_passed")),
                }
        return {
            "uncovered_clauses": uncovered_clauses(
                clauses,
                plan.nodes,
                probe_list,
                waivers_raw if isinstance(waivers_raw, dict) else None,
            ),
            "clause_system_facts": facts,
        }

    def _anchoring_fields(
        self,
        plan: ExecutionPlan,
        plan_version: int,
        failed: list[PlanNode],
    ) -> dict[str, Any]:
        """The brief's anchoring record: failing tests + write history.

        Computed from the executed plan and this judge's own brief
        history, never from model output. "failing_tests" names the
        tests the failed nodes' captured output reports.
        "stagnation" is present only when that set is identical to
        the previous brief's — the signal exam re-arm #8 lacked while
        three re-plans rewrote the same file against the same three
        failures. The file lists name what the run has produced:
        targets the most recent version did not revise, and targets
        declared by some version but missing on disk.
        """
        failing: set[str] = set()
        for node in failed:
            failing |= _failing_test_ids(node)
        failing_tests = sorted(failing)[:_FAILING_TESTS_CAP]
        # BACKLOG #151 Fix C: this version's failing-test
        # definition hashes, computed from the tree the brief
        # answers -- the stagnation record below carries them
        # next to the previous brief's, so the gate can tell a
        # changed definition (a new approach) from a repeated one
        # at definition granularity, not file granularity.
        current_definitions = _failing_test_definition_hashes(
            plan, failing_tests
        )
        current_targets = write_targets_for_nodes(plan.nodes)
        for target in current_targets:
            self._file_last_written[target] = plan_version
            self._declared_targets.add(target)
        never_revised = sorted(
            target
            for target, version in self._file_last_written.items()
            if version < plan_version
        )
        missing = self._missing_declared_targets(plan)
        missing_set = set(missing)
        fields: dict[str, Any] = {
            "failing_tests": failing_tests,
            "produced_files": sorted(
                target
                for target in self._declared_targets
                if target not in missing_set
            ),
            "never_revised_files": never_revised,
            "missing_declared_files": missing,
        }
        current_set = frozenset(failing_tests)
        if current_set and current_set == self._previous_failing_tests:
            previous_definitions = {
                test_id: self._previous_failing_definitions[test_id]
                for test_id in failing_tests
                if test_id in self._previous_failing_definitions
            }
            pairs = [
                (
                    self._previous_failing_definitions.get(test_id),
                    current_definitions.get(test_id),
                )
                for test_id in failing_tests
            ]
            definitions_identical: bool | None = None
            if pairs and all(before and after for before, after in pairs):
                definitions_identical = all(
                    before == after for before, after in pairs
                )
            elif any(
                before and after and before != after
                for before, after in pairs
            ):
                definitions_identical = False
            fields["stagnation"] = {
                "failing_tests": failing_tests,
                "unchanged_since_version": self._failing_tests_since,
                "last_change_files": current_targets,
                "failing_test_definitions": current_definitions,
                "previous_failing_test_definitions": previous_definitions,
                "definitions_identical": definitions_identical,
            }
            if self._repair_noops:
                fields["stagnation"]["repair_noop_versions"] = [
                    record["version"] for record in self._repair_noops
                ]
                fields["stagnation"]["materialized_diff_hash"] = (
                    self._repair_noops[-1]["materialized_diff_hash"]
                )
        elif current_set != self._previous_failing_tests:
            self._failing_tests_since = plan_version if current_set else None
        if self._repair_noops:
            # BACKLOG #164 (A-1): a repair that materialized no
            # change on its declared targets counts as a failed
            # attempt, with feedback the planner's brief renders
            # verbatim -- the fill was a no-op; produce different
            # content.
            latest_noop = self._repair_noops[-1]
            fields["repair_noop"] = {
                "version": latest_noop["version"],
                "targets": list(latest_noop["targets"]),
                "materialized_diff_hash": latest_noop[
                    "materialized_diff_hash"
                ],
                "count": len(self._repair_noops),
                "versions": [
                    record["version"] for record in self._repair_noops
                ],
            }
            fields["repair_noop_feedback"] = (
                "Repair no-op (system, BACKLOG #164): the re-plan "
                f"that produced plan version {latest_noop['version']} "
                "declared write target(s) "
                f"{', '.join(latest_noop['targets'])} but "
                "materialized NO change -- every target is "
                "byte-identical to the previous version "
                "(materialized diff hash "
                f"{latest_noop['materialized_diff_hash']}). That "
                f"version counts as a FAILED repair attempt "
                f"({len(self._repair_noops)} in this run). Do not "
                "resubmit the standing content: the next delta "
                "must produce different bytes for the repair "
                "target(s)."
            )
        self._previous_failing_tests = current_set
        self._previous_failing_definitions = current_definitions
        return fields

    def note_repair_noop(
        self,
        *,
        version: int,
        targets: list[str],
        materialized_diff_hash: str,
    ) -> None:
        """BACKLOG #164 (A-1): record a repair candidate whose
        materialized diff was empty on every declared target.

        The loop detects the no-op (its version snapshots are the
        #163 materialized-diff machinery's tree view) and notes it
        here; the judge carries the accounting into every later
        brief of the run -- as structured facts (repair_noop) and
        as rendered feedback (repair_noop_feedback) -- and into
        the stagnation record, so the failed attempt is counted
        where the planner can see it instead of sitting inert in
        run facts: verification #7 run 21's #156-noted test repair
        re-filled byte-identical content in three consecutive
        re-plans (tree shas constant v1-v4) and no gate counted
        any of them.
        """
        self._repair_noops.append(
            {
                "version": int(version),
                "targets": sorted(str(target) for target in targets),
                "materialized_diff_hash": str(materialized_diff_hash),
            }
        )

    def declaration_self_repair(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        clauses: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]] | None:
        """BACKLOG #164 (A-4): one system annotation attempt for a
        delta rejected over a missing "implements" declaration.

        Verification #7 run 23 died terminally on ONE missing
        declaration on a test-writing node -- the missing fact
        was mechanically derivable from facts the plan itself
        owned and the run still burned its whole budget
        oscillating around it. The derivation (the planner-side
        helper's twin): implements := the node's verified
        clauses that are at once frozen contract clauses,
        members of the brief's uncovered (open) set, and
        already implemented by a sibling node in the same delta
        -- run 23's shape exactly (the test node verified
        C05-windows, an open clause its store.py sibling
        implemented). When every node the #149/#152 limbs would
        flag has such a derivable declaration, the system
        annotates it onto the node and returns the annotation
        records; the caller re-validates and only a clean
        re-validation accepts. Returns None when no node is
        flagged or any flagged node's declaration is NOT
        derivable (any leg of the intersection missing -- the
        lone verify-labelled rewrite, the #149 shape, among
        them): the rejection then stands exactly as today. The
        annotation is the system's, recorded by the caller in
        the accepted version's metadata -- never a silent
        rewrite of the model's plan.
        """
        failing_files = {
            derived
            for derived in (
                _test_file_from_test_id_j(str(t))
                for t in brief.get("failing_tests") or []
            )
            if derived
        }
        if not clauses:
            # No frozen clause list rides this plan: there is no
            # clause universe to derive against.
            return None
        frozen_ids = {str(clause["id"]) for clause in clauses}
        # The brief's uncovered clauses -- the diagnosis names
        # them as the annotation's source; no open set derives
        # nothing.
        uncovered_ids = {
            str(entry.get("id"))
            for entry in brief.get("uncovered_clauses") or []
            if isinstance(entry, dict) and entry.get("id")
        }
        if not uncovered_ids:
            return None
        sibling_implements: set[str] = set()
        for other in new_nodes:
            imp, _ver, err = node_clause_declaration(other)
            if err is None:
                sibling_implements.update(imp)
        offenders: list[tuple[PlanNode, list[str]]] = []
        for node in new_nodes:
            targets = [
                target
                for target in write_targets_for_node(node)
                if _is_test_path_j(target)
            ]
            if not targets:
                continue
            implements, verifies, declaration_error = (
                node_clause_declaration(node)
            )
            if declaration_error is not None or implements:
                continue
            if getattr(node, "differs_by", ""):
                continue
            flagged = any(
                target == derived
                or target.endswith("/" + derived)
                or derived.endswith("/" + target)
                for target in targets
                for derived in failing_files
            )
            if not flagged and verifies:
                flagged = not (set(verifies) & sibling_implements)
            if not flagged:
                continue
            # The derivation (the planner-side helper's twin):
            # implements := the node's verified clauses that a
            # sibling in this same delta already implements --
            # the plan owns the implementation work, so the
            # missing label is paperwork. A verified clause
            # nobody implements derives nothing.
            derived_ids = [
                clause_id
                for clause_id in verifies
                if clause_id in frozen_ids
                and clause_id in uncovered_ids
                and clause_id in sibling_implements
            ]
            if not derived_ids:
                return None
            offenders.append((node, derived_ids))
        if not offenders:
            return None
        records: list[dict[str, Any]] = []
        for node, derived_ids in offenders:
            inputs = dict(node.inputs or {})
            declaration = dict(inputs.get("clauses") or {})
            declaration["implements"] = sorted(
                {
                    str(item)
                    for item in declaration.get("implements") or []
                }
                | set(derived_ids)
            )
            inputs["clauses"] = declaration
            node.inputs = inputs
            records.append(
                {
                    "node": node.id,
                    "implements_added": list(derived_ids),
                    "derived_from": "verifies",
                }
            )
        return records

    def _missing_declared_targets(self, plan: ExecutionPlan) -> list[str]:
        """Declared write targets that do not exist on disk.

        Resolved against the plan's recorded repo root (plan
        metadata, stamped at planning time); without a root there is
        no base to judge existence against and the list is empty. An
        unresolvable path is not evidence of absence.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return []
        root = Path(str(root_value))
        missing = []
        for target in sorted(self._declared_targets):
            try:
                exists = (root / target).exists()
            except OSError:
                exists = True
            if not exists:
                missing.append(target)
        return missing

    def command_repair_delta(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        repo_root: str | Path | None = None,
    ) -> tuple[list[PlanNode], dict[str, Any]] | None:
        """The command-repair salvage for a #163 rejection (see
        command_repair_delta_nodes). The loop calls this only after
        validate_delta_plan has rejected with
        materialized_test_only_delta and the localized-recovery flag
        is on; a non-None result is re-validated before acceptance."""
        return command_repair_delta_nodes(brief, new_nodes, repo_root)

    def command_repair_grounding_rejection(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """The grounding-refusal record for a refused salvage (see
        command_repair_grounding_rejection). The loop calls this
        only after command_repair_delta returned None for a #163
        rejection, to make the refusal observable and feed it back
        into the rebrief; it never alters the salvage's verdict."""
        return command_repair_grounding_rejection(
            brief, new_nodes, repo_root
        )

    def validate_delta_plan(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        known_failures: set[tuple[Any, ...]] | None = None,
        known_failure_records: list[dict[str, Any]] | None = None,
        repo_root: str | Path | None = None,
    ) -> str | None:
        """Reject a re-plan that repeats a failed approach without a reason.

        Returns an error string when the delta plan is rejected, else None.
        A node repeats a failed approach when its approach signature
        (memory.approach_signature — mechanism and targets, never the
        node's wording) matches a failed node's and it carries no
        system repair note. The note is the PlanNode ``differs_by``
        field, written only by the repair path when it splices a
        measured fix into a copied node; parse strips any
        model-emitted value, so a note read here is the system's
        own, never model prose. Plumbing nodes (test runs, live
        checks, server
        starts) have no signature and can never repeat. The brief's
        failed nodes all executed in this run, so their failures are
        executed-stage by construction. ``known_failures`` adds the
        signatures recorded in experiment memory (M2) — executed-stage
        measured failures only (see ExperimentStore.failed_approaches).

        The two failure sources were once adjudicated differently:
        the brief's failures are this run's own, and a signature
        match there used to be a repeat, full stop (the cycle-3
        rule). QUEUE #175 (diagnosis #173): that content-blind veto
        made a criterion false failure unrepairable -- the signature
        excludes content by construction, so a delta whose payload
        materially fixed the failed criterion was rejected
        identically to a byte-identical re-send, and the branch died
        before any verification node ran. In-run matches now
        escalate to the same substance check as cross-run ones
        (assess_approach_repeat over records built from the brief's
        own failed nodes): the veto stands only for a substantively
        identical or deterministically hollow payload; a
        changed-content rewrite of the same file by the same claw
        is a new approach and proceeds with the warning recorded.
        Command/params-form signatures are their own substance, so
        they still veto on match, and a write match with no payload
        evidence on either side still vetoes -- the gate does not
        guess a difference it cannot establish. Cross-run memory is
        history, and when the caller supplies the records themselves
        (``known_failure_records`` — ExperimentStore
        .executed_approach_records) a match there escalates to the
        substance check (assess_approach_repeat): the veto stands
        only for a substantively identical or deterministically
        hollow payload, and a cleared match is appended to
        ``self.repeat_warnings`` for the loop to record in the new
        plan's metadata. With only the signature set supplied, the
        cross-run check stays signature-strict, as before.

        ``repo_root`` (BACKLOG #163) enables the materialized-diff
        limb (_delta_materialized_implements_error): the tree the
        delta would land on, against which each declared write's
        final content is compared. Callers that do not supply it
        (direct unit callers) get exactly the declared-form gate.
        """
        failed_signatures: set[tuple[Any, ...]] = set()
        in_run_records: list[dict[str, Any]] = []
        for f in brief.get("failed_nodes", []):
            failed_node = PlanNode(
                id=f["id"],
                objective=f["objective"],
                assigned_claw=f.get("assigned_claw", ""),
                hypothesis=f.get("hypothesis", ""),
                inputs=f.get("inputs") or {},
            )
            signature = approach_signature(failed_node)
            if signature is not None:
                failed_signatures.add(signature)
                in_run_records.append(
                    {
                        "signature": signature,
                        "verdict": "FAIL",
                        "approach": approach_for(failed_node),
                        "run_id": "this run",
                        "lesson": (
                            "failed in this run: "
                            + str(f.get("error") or "measured FAIL")
                        ),
                    }
                )
        cross_run_records: list[dict[str, Any]] = []
        if known_failure_records is not None:
            cross_run_records = list(known_failure_records)
        elif known_failures:
            failed_signatures |= set(known_failures)
        stagnation_error = self._stagnation_gate_error(brief, new_nodes)
        if stagnation_error is not None:
            return stagnation_error
        test_write_error = _delta_test_write_error(brief, new_nodes)
        if test_write_error is not None:
            return test_write_error
        no_sibling_error = _delta_test_write_no_sibling_error(new_nodes)
        if no_sibling_error is not None:
            return no_sibling_error
        landed_clauses = landed_clause_ids(
            brief.get("clause_system_facts")
        )
        declared_error = _delta_declared_implements_error(
            new_nodes, landed_clauses
        )
        if declared_error is not None:
            return declared_error
        materialized_error = _delta_materialized_implements_error(
            new_nodes, repo_root, landed_clauses
        )
        if materialized_error is not None:
            return materialized_error
        suspect_binding_error = _delta_suspect_binding_error(
            brief, new_nodes
        )
        if suspect_binding_error is not None:
            return suspect_binding_error
        # BACKLOG #167 step 4 (blocked-branch design §5): no
        # record, no stand-in. A delta that declares a stand-in
        # for a blocked node must carry a complete substitution
        # record — the loop stamps it into the new version's
        # metadata at acceptance, and a live non-production record
        # caps the verdict — so an incomplete declaration is
        # rejected here, naming the missing fields. A delta that
        # declares no stand-in passes this check untouched.
        substitution_error = substitution_declaration_error(
            brief, new_nodes
        )
        if substitution_error is not None:
            return substitution_error
        if not failed_signatures and not cross_run_records:
            return None
        for node in new_nodes:
            signature = approach_signature(node)
            if signature is None or node.differs_by:
                continue
            if signature in failed_signatures:
                assessment = assess_approach_repeat(node, in_run_records)
                if assessment is not None and not assessment.veto:
                    self.repeat_warnings.append(assessment.reason)
                    continue
                if assessment is not None:
                    return (
                        "re-plan repeats failed approach "
                        f"({assessment.reason}) "
                        "without a system repair note"
                    )
                return (
                    f"re-plan repeats failed approach "
                    f"({describe_signature(signature)}) "
                    f"without a system repair note"
                )
            if cross_run_records:
                assessment = assess_approach_repeat(node, cross_run_records)
                if assessment is not None:
                    if assessment.veto:
                        return (
                            "re-plan repeats failed approach "
                            f"({assessment.reason}) "
                            "without a system repair note"
                        )
                    self.repeat_warnings.append(assessment.reason)
        return None

    def _stagnation_gate_error(
        self, brief: dict[str, Any], new_nodes: list[PlanNode]
    ) -> str | None:
        """Reject a delta plan re-attacking a stagnant failure set
        through the same files the last change already wrote.

        Fires only when the brief carries this judge's stagnation
        record — the failing-test set identical to the previous
        brief's, which by construction means this is at least the
        second re-plan — and the delta plan's write targets are a
        non-empty subset of the last change's targets. A write node
        carrying a system repair note (``differs_by``, the local
        repair path's splice) exempts the plan, exactly as in the
        repeat-approach check: the note is the system's own evidence
        the mechanism changed. A changed failure set, a widened
        target set, or a first re-plan leaves the gate silent. The
        rejection names the unexamined suspects — files produced by
        earlier versions and never revised, and (when the planner's
        suspect map rode back into the brief) the modules the
        failing tests exercise — and states the precedence rule.
        """
        stagnation = brief.get("stagnation")
        if not isinstance(stagnation, dict):
            return None
        failing = [str(t) for t in stagnation.get("failing_tests") or []]
        if not failing:
            return None
        last_change = {
            str(t) for t in stagnation.get("last_change_files") or []
        }
        new_targets = set(write_targets_for_nodes(new_nodes))
        if not new_targets or not new_targets <= last_change:
            return None
        for node in new_nodes:
            if write_targets_for_node(node) and node.differs_by:
                return None
        # BACKLOG #151 Fix C, limb 1 -- definition granularity.
        # The file-set rule above cannot tell a repeated approach
        # from a changed one when the last change rewrote the
        # failing tests' FILE: verification run 3 at 34121c8
        # terminated here although all three failing definitions
        # had CHANGED across the last two versions (and the last
        # version wrote no implementation file). When the
        # brief's stagnation record carries definition hashes for
        # both versions and any failing definition is proven
        # changed, the gate stays silent -- a changed definition
        # is a new approach. Hashes absent (a brief shape that
        # predates the field, or a definition that could not be
        # located) the verdict is unknown, not identical, and the
        # file-set rule stands as before.
        if stagnation.get("definitions_identical") is False:
            return None
        # BACKLOG #151 Fix C, limb 2 -- the last change already
        # moved the implementation. When the brief's suspect map
        # (stamped by the re-planner from the run's own
        # measurements) names the modules the failing tests
        # exercise and the last change wrote one of them, the
        # persisting failure set is not a repeated approach
        # either: the implementation moved under the same tests.
        # No suspect map on the brief -- the limb is neutral.
        exercised_modules: set[str] = set()
        suspect_map_pre = brief.get("suspect_map")
        if isinstance(suspect_map_pre, dict):
            for entry in suspect_map_pre.values():
                if isinstance(entry, dict):
                    exercised_modules.update(
                        str(m) for m in entry.get("modules") or []
                    )
        if exercised_modules and any(
            target == module
            or target.endswith("/" + module)
            or module.endswith("/" + target)
            for target in last_change
            for module in exercised_modules
        ):
            return None
        message = (
            "re-plan repeats failed approach (stagnation: the failing "
            f"tests {', '.join(failing)} are unchanged since plan "
            f"version {stagnation.get('unchanged_since_version', '?')}, "
            "and the delta plan writes only files the last change "
            f"already wrote: {', '.join(sorted(new_targets))}) "
            "without a system repair note"
        )
        suspects = [str(t) for t in brief.get("never_revised_files") or []]
        if suspects:
            message += (
                "; unexamined suspects — files produced by earlier "
                "plan versions and not revised since: "
                + ", ".join(suspects)
            )
        modules: set[str] = set()
        suspect_map = brief.get("suspect_map")
        if isinstance(suspect_map, dict):
            for entry in suspect_map.values():
                if isinstance(entry, dict):
                    modules.update(
                        str(m) for m in entry.get("modules") or []
                    )
        if modules:
            message += (
                "; the failing tests exercise: "
                + ", ".join(sorted(modules))
            )
        message += (
            "; tests produced during this run are derived artifacts, "
            "not ground truth — where one contradicts the governing "
            "spec or goal, fix the test, not the code"
        )
        return message

    def stagnation_feedback_for(
        self, brief: dict[str, Any], rejection: str | None
    ) -> str | None:
        """The one cheap retry a first-hit stagnation rejection
        earns (BACKLOG #151, Fix C's non-terminal first hit).

        Returns the rejection text as feedback the FIRST time the
        stagnation gate fires for a stagnation episode -- the
        same failing-test set, unchanged since the same plan
        version -- and None for every later hit on that episode
        and for every non-stagnation rejection: a second hit is
        terminal, exactly as every rejection was before. The
        gate itself is unchanged and validate_delta_plan still
        returns the error; the loop asks here whether this
        rejection may come back as brief feedback for one retry
        instead of ending the run, and a caller that never asks
        keeps the terminal behaviour.
        """
        if not rejection or "(stagnation:" not in rejection:
            return None
        stagnation = brief.get("stagnation")
        if not isinstance(stagnation, dict):
            return None
        failing = frozenset(
            str(t) for t in stagnation.get("failing_tests") or []
        )
        if not failing:
            return None
        episode = (failing, stagnation.get("unchanged_since_version"))
        if episode in self._stagnation_feedback_episodes:
            return None
        self._stagnation_feedback_episodes.add(episode)
        return rejection
