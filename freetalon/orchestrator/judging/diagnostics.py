"""Failure, timeout, traceback, and check-regression diagnostics for the judge."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import sysconfig
from pathlib import Path
from typing import Any

from ..measure import VERDICT_UNMEASURABLE
from ..models import ExecutionPlan, PlanNode, PlanStatus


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

