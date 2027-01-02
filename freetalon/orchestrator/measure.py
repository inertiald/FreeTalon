"""Deterministic measurement of executed plan nodes (loop Stage 4).

Measurement is a separate component from execution: it runs after a node
finishes and evaluates the criteria written in the plan against the result
envelope and the artifacts on disk. The language model plans and interprets,
but verdicts come from deterministic checks on real artifacts — exit codes,
files, numbers, test results.

Verdicts (design doc, measurement contract):
- ``PASS`` — every criterion passed.
- ``FAIL`` — any criterion failed (including a non-zero exit code).
- ``UNMEASURABLE`` — an artifact or metric a criterion needs is missing.
  Treated as failure for progress, but recorded distinctly: it usually
  means the plan was underspecified, which is itself a finding.

A node is COMPLETED only when its handler finished AND its measurement is
PASS. A script that exits non-zero can therefore never surface as success:
the executor demotes its own COMPLETED to an input of this module.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

# Verdict constants.
VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_UNMEASURABLE = "UNMEASURABLE"
# Goal-level verdicts (campaign build #3): a run whose plan carried
# a frozen contract-clause list can end PARTIAL — some clauses
# verified, the run over — or INCONCLUSIVE — the run ended (budget
# / escalation) before verification completed, with no clause
# proven failed. Node/criterion verdicts never use these; they are
# goal verdicts only, assigned by the loop's clause adjustment.
VERDICT_PARTIAL = "PARTIAL"
VERDICT_INCONCLUSIVE = "INCONCLUSIVE"

# Criterion types.
CRITERION_EXIT_CODE = "exit_code"
CRITERION_FILE_EXISTS = "file_exists"
CRITERION_FILE_MATCHES = "file_matches"
CRITERION_METRIC = "metric"
CRITERION_TESTS_PASS = "tests_pass"
CRITERION_CUSTOM_CHECK = "custom_check"

# The default time budget for an exit_code criterion's own "command"
# (see _eval_exit_code): a criterion command is a quick probe the
# measurement step runs itself (a curl, a grep, nvidia-smi), never a
# job of work — a test-suite run attached to a criterion can only
# time out here, which is why the planner rejects that shape at
# planning time (cycle 12) and the prompts publish this budget,
# derived from this constant (prompts._criterion_command_budget_text).
CRITERION_COMMAND_TIMEOUT_S = 60.0

# A custom checker receives (envelope, workdir) and returns
# (passed: bool, detail: str). Checkers are pre-registered by name — never
# code generated during the same run, which would let the system grade
# itself with a ruler it just drew.
CustomChecker = Callable[[dict[str, Any], Path], tuple[bool, str]]

_CUSTOM_CHECKERS: dict[str, CustomChecker] = {}


def register_checker(name: str, checker: CustomChecker) -> None:
    """Register a named custom checker available to ``custom_check`` criteria."""
    _CUSTOM_CHECKERS[name] = checker


def custom_checkers() -> dict[str, CustomChecker]:
    """Return a copy of the registered custom checkers."""
    return dict(_CUSTOM_CHECKERS)


def _resolve(path_value: str, workdir: Path) -> Path:
    path = Path(path_value)
    return path if path.is_absolute() else workdir / path


def _compare(op: str, measured: float, expected: float) -> bool:
    if op == "<":
        return measured < expected
    if op == "<=":
        return measured <= expected
    if op == "==":
        return measured == expected
    if op == ">=":
        return measured >= expected
    if op == ">":
        return measured > expected
    raise ValueError(f"Unknown comparison operator: {op!r}")


def _result(
    criterion: dict[str, Any],
    *,
    passed: bool,
    measured: bool,
    detail: str,
    timed_out: bool = False,
) -> dict[str, Any]:
    record = {
        "criterion": criterion,
        "passed": passed,
        "measured": measured,
        "detail": detail,
    }
    if timed_out:
        # Verdict layer (2026-12-27): a timeout is a structured
        # fact, not a substring to sniff. It means the check
        # produced NO evidence about the tree — downstream
        # verdict machinery must not read it as a failure of the
        # work (the 900s auxiliary-suite timeouts that stamped
        # passing trees FAILED).
        record["timed_out"] = True
    return record


def measurement_timed_out_only(measurement: dict[str, Any] | None) -> bool:
    """True when every measured failure in the record is a timeout.

    Such a measurement carries no evidence against the tree: the
    check never finished. Clause accounting and the judge treat
    it as inconclusive evidence, never as a failed verifier.
    Records written before the structured flag existed fall back
    to the detail text the timeout paths have always emitted.
    """
    if not measurement:
        return False
    results = measurement.get("results") or []
    failures = [
        r for r in results if isinstance(r, dict) and not r.get("passed") and r.get("measured")
    ]
    if not failures:
        return False
    def _timed_out(result: dict[str, Any]) -> bool:
        if "timed_out" in result:
            return bool(result["timed_out"])
        return "timed out" in str(result.get("detail") or "")

    return all(_timed_out(r) for r in failures)


# QUEUE W5 (2027-01-01): a verifier command that is invalid as
# authored fails BEFORE exercising the clause it was meant to
# check -- wrong-arity calls, plan-invented modules, imports of
# names that do not exist, attribute references on a module that
# has no such attribute. Its exit_code 1 is evidence about the
# COMMAND, not about the tree: Task B run 277 (HEAD c709d6d)
# shipped a 17/17 tree whose final version's C06 verifier ran
# `s.make_server()` with no argument and raised
# "TypeError: make_server() missing 1 required positional
# argument: 'store'"; clause accounting read that as a FAILED
# clause, the goal verdict went PARTIAL, and the restored-tree
# seam exemption (build18 pin) then blocked the correction pass.
# The patterns are deliberately narrow: they name interpreter
# errors in the verifier's own invocation, never an assertion or
# a test outcome. A tests_pass failure is a suite that actually
# ran and exercised behaviour -- it is never verifier-invalid,
# however its output reads.
_VERIFIER_INVALID_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"TypeError: .*missing \d+ required positional arguments?\b"), "wrong-arity call"),
    (re.compile(r"TypeError: .*got an unexpected keyword argument\b"), "unexpected keyword argument"),
    (re.compile(r"TypeError: .*takes \d+ positional arguments? but \d+ (?:was|were) given\b"), "wrong-arity call"),
    (re.compile(r"ModuleNotFoundError: No module named\b"), "module not found"),
    (re.compile(r"ImportError: cannot import name\b"), "import of a name that does not exist"),
    (re.compile(r"AttributeError: module '[^']+' has no attribute\b"), "attribute that does not exist on the module"),
)


def verifier_invalid_kind(measurement: dict[str, Any] | None, command: str | None = None) -> str | None:
    """The verifier-invalid class of a measurement, or None.

    Reads the failing node's preserved stderr tail (``stderr_tail``
    on the measurement record; ``stderr`` accepted for records
    built by hand in tests/fixtures). Returns None when the
    measurement is not a failure, when any measured failure is a
    tests_pass suite result (the suite ran and exercised the
    clause), when the failure is timeout-only (that class has its
    own predicate above), or when no invalid-as-authored pattern
    matches.
    """
    if not measurement:
        return None
    results = measurement.get("results") or []
    failures = [
        r for r in results if isinstance(r, dict) and not r.get("passed") and r.get("measured")
    ]
    if not failures:
        return None
    if measurement_timed_out_only(measurement):
        return None
    for result in failures:
        criterion = result.get("criterion") or {}
        if isinstance(criterion, dict) and criterion.get("type") == "tests_pass":
            return None
    text = str(measurement.get("stderr_tail") or measurement.get("stderr") or "")
    if not text:
        return None
    for pattern, kind in _VERIFIER_INVALID_PATTERNS:
        if pattern.search(text):
            return kind
    if command is not None:
        return _assert_hasattr_kind(text, command)
    return None


_ASSERT_HASATTR_KIND = "attribute asserted but does not exist (assert hasattr)"
_BARE_ASSERTION_RE = re.compile(r"(?:^|\n)AssertionError\s*$")
_STRING_FRAME_RE = re.compile(r'File "<string>", line 1\b')
_FRAME_ANY_RE = re.compile(r'File "([^"]+)", line \d+')


def _assert_hasattr_kind(text: str, command: str) -> str | None:
    """W7 (run 342): assert-hasattr form of verifier-invalid.

    ALL must hold: the node command is a ``python -c`` snippet
    containing ``assert hasattr(``; stderr is a bare ``AssertionError``
    (no message) whose only frame is ``File "<string>", line 1``.
    The command condition keeps this narrow: a bare AssertionError
    from any other command shape stays genuine evidence.
    """
    if not isinstance(command, str) or "assert hasattr(" not in command:
        return None
    if not re.search(r"\s-c(?:\s|[\"'])", command):
        # require a python -c snippet; the run-342 command carries
        # ``python -c "..."`` (possibly via ./.venv/bin/python)
        return None
    if not _BARE_ASSERTION_RE.search(text.strip()):
        return None
    frames = _FRAME_ANY_RE.findall(text)
    if frames != ["<string>"] or not _STRING_FRAME_RE.search(text):
        return None
    return _ASSERT_HASATTR_KIND


def verifier_invalid_kind_for_node(measurement, command=None):
    """Command-aware verifier-invalid kind (W5 + W7 assert-hasattr)."""
    return verifier_invalid_kind(measurement, command=command)


def measurement_verifier_invalid_for_node(measurement, command=None) -> bool:
    return verifier_invalid_kind_for_node(measurement, command) is not None



# Run 326 (W6): a generated test suite whose own helper is buggy
# fails with errors inside the test file itself, not in product
# code. Example: helper `resp.read` bound-method truthiness parses
# a correct DELETE 204 empty body, raising JSONDecodeError.
# Narrow predicate: suite ran >0, errors only, every error
# traceback originates in a test file with a harness error class.
_HARNESS_ERROR_PATTERNS = (
    (re.compile(r"json\.decoder\.JSONDecodeError: Expecting value: line 1 column 1 \(char 0\)"), "JSONDecodeError on empty body"),
    (re.compile(r"(?:^|\n)JSONDecodeError: Expecting value: line 1 column 1 \(char 0\)"), "JSONDecodeError on empty body"),
)
_RAN_RE = re.compile(r"Ran (\d+) tests")
_ERROR_BLOCK_RE = re.compile(r"={10,}\s*\nERROR: .*?\n-{10,}\n(.*?)(?=\n={10,}|\nRan \d+ tests|\Z)", re.S)
_FRAME_RE = re.compile(r'File "([^"]+)", line \d+')
_TEST_FILE_RE = re.compile(r"(^|/)tests/test_[^/]*\.py$")

def _is_stdlib_frame(path: str) -> bool:
    n = path.replace("\\", "/")
    return "/python3." in n or n.startswith("/usr/lib/python") or "/lib/python" in n

def suite_harness_error_kind(measurement):
    if not measurement:
        return None
    results = measurement.get("results") or []
    failures = [r for r in results if isinstance(r, dict) and not r.get("passed") and r.get("measured")]
    if not failures:
        return None
    if measurement_timed_out_only(measurement):
        return None
    text = str(measurement.get("stderr_tail") or measurement.get("stderr") or "")
    if not text:
        return None
    ran = _RAN_RE.findall(text)
    if not ran or int(ran[-1]) <= 0:
        return None
    if "\nFAIL: " in text:
        return None
    m = re.search(r"FAILED \(errors=(\d+)\)", text)
    m2 = re.search(r"FAILED \(failures=0, errors=(\d+)\)", text)
    if m:
        err_count = int(m.group(1))
    elif m2:
        err_count = int(m2.group(1))
    else:
        return None
    if err_count < 1:
        return None
    blocks = _ERROR_BLOCK_RE.findall(text)
    if not blocks or len(blocks) != err_count:
        return None
    kind_found = None
    for block in blocks:
        matched = None
        for pat, kind in _HARNESS_ERROR_PATTERNS:
            if pat.search(block):
                matched = kind
                break
        if matched is None:
            return None
        kind_found = matched
        frames = _FRAME_RE.findall(block)
        if not frames:
            return None
        app_frames = [f for f in frames if not _is_stdlib_frame(f)]
        if not app_frames:
            return None
        last = app_frames[-1].replace("\\", "/")
        if not _TEST_FILE_RE.search(last):
            return None
    return kind_found

def measurement_suite_harness_error(measurement):
    """True when a suite failure is a generated-test harness error.

    Such a measurement carries no evidence against product code:
    the suite ran, failed with errors only, and every error
    traceback originates in the test file itself with a narrow
    harness error class. Clause accounting treats it like a
    timeout / verifier-invalid measurement: UNVERIFIED, never
    FAILED. Genuine assertion failures and errors raised from
    product code still fail.
    """
    return suite_harness_error_kind(measurement) is not None


def measurement_verifier_invalid(measurement: dict[str, Any] | None, command: str | None = None) -> bool:
    """True when the verifier command itself was invalid as authored.

    Such a measurement carries no evidence against the tree: the
    check never exercised the clause. Clause accounting treats it
    exactly like a timeout for failure purposes -- the clause is
    UNVERIFIED, never FAILED -- while a genuine assertion/exit
    failure from a command that actually ran still fails.
    """
    return verifier_invalid_kind(measurement, command=command) is not None


def _eval_exit_code(
    criterion: dict[str, Any], envelope: dict[str, Any], workdir: Path | None = None
) -> dict[str, Any]:
    """Evaluate an exit_code criterion.

    Retry #23: a criterion with a `command` measures THAT command —
    the command runs here (shell, in the node workdir) and its return
    code is compared to `equals`. The old code ignored the command
    field entirely and compared the NODE's exit code, so v1 node-1
    "passed" a `curl -sf` criterion because the scaffold write exited
    0 — no live curl ever executed. A bare criterion (no command)
    measures the node command's exit code — that is the explicit
    default. A criterion command that times out or fails to start is
    a measured failure, not unmeasurable: the measurement ran.
    """
    expected = criterion.get("equals", 0)
    command = criterion.get("command")
    if isinstance(command, str) and command.strip():
        timeout = _criterion_timeout_s(
            criterion, default=CRITERION_COMMAND_TIMEOUT_S
        )
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return _result(
                criterion,
                passed=False,
                measured=True,
                detail=f"criterion command timed out after {_fmt_timeout(timeout)}",
                timed_out=True,
            )
        except OSError as exc:
            return _result(
                criterion,
                passed=False,
                measured=True,
                detail=f"criterion command failed to start: {exc}",
            )
        if proc.returncode == expected:
            return _result(
                criterion,
                passed=True,
                measured=True,
                detail=f"criterion command exit code {proc.returncode} == {expected}",
            )
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"criterion command exit code {proc.returncode} != {expected}",
        )
    exit_code = envelope.get("exit_code")
    if exit_code is None:
        return _result(
            criterion, passed=False, measured=False, detail="no exit code reported"
        )
    if exit_code == expected:
        return _result(
            criterion, passed=True, measured=True, detail=f"exit_code == {expected}"
        )
    return _result(
        criterion,
        passed=False,
        measured=True,
        detail=f"exit_code {exit_code} != {expected}",
    )


def _criterion_timeout_s(criterion: dict[str, Any], default: float) -> float:
    """Timeout for a criterion command, coerced from timeout_s (default 60s)."""
    timeout = criterion.get("timeout_s", default)
    try:
        timeout_f = float(timeout)
    except (TypeError, ValueError):
        return default
    return timeout_f if timeout_f > 0 else default


def _fmt_timeout(timeout: float) -> str:
    """Render a timeout as seconds, e.g. 60s or 2.5s."""
    if float(timeout).is_integer():
        return f"{int(timeout)}s"
    return f"{timeout}s"


def _eval_file_exists(
    criterion: dict[str, Any], workdir: Path
) -> dict[str, Any]:
    raw_path = criterion.get("path", "")
    path = _resolve(str(raw_path), workdir)
    if path.exists():
        return _result(
            criterion, passed=True, measured=True, detail=f"{path} exists"
        )
    # A missing artifact is UNMEASURABLE, not FAIL: the plan asked for
    # something the run never produced, which is a finding for the re-planner.
    return _result(
        criterion, passed=False, measured=False, detail=f"{path} does not exist"
    )


def _eval_file_matches(
    criterion: dict[str, Any], workdir: Path
) -> dict[str, Any]:
    """Evaluate a file_matches criterion against the file on disk.

    One match key decides the verdict; when several are present
    they are tried in the order below (the order the planner
    validator has always used):

    - ``sha256``: the file's bytes must hash to the given hex
      digest.
    - ``json_keys``: the file must parse as a JSON object holding
      every listed key.
    - ``pattern``: the file's text must contain at least one
      match of the given regular expression (Python ``re``
      syntax, applied with ``re.search`` over the whole
      content — the pattern is NOT implicitly anchored and no
      flags are added; a pattern that wants line anchors or
      dotall says so itself, with (?m) / (?s)). The file is
      decoded as UTF-8 with errors="replace", so undecodable
      bytes become U+FFFD and simply fail to match ordinary
      patterns — the verdict stays deterministic for binary
      content. An invalid regex is a measured failure here;
      the planner validator rejects it at planning time, so
      this is only the backstop.

    A missing file is UNMEASURABLE under every key (passed=
    False, measured=False): the plan asked for an artifact the
    run never produced, which is a finding for the re-planner,
    not a verdict on content.
    """
    raw_path = criterion.get("path", "")
    path = _resolve(str(raw_path), workdir)
    if not path.exists():
        return _result(
            criterion, passed=False, measured=False, detail=f"{path} does not exist"
        )
    if "sha256" in criterion:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        expected = str(criterion["sha256"]).lower()
        if digest == expected:
            return _result(
                criterion, passed=True, measured=True, detail=f"sha256 {digest[:12]}… matches"
            )
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"sha256 {digest[:12]}… != expected {expected[:12]}…",
        )
    if "json_keys" in criterion:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return _result(
                criterion, passed=False, measured=True, detail=f"not valid JSON: {exc}"
            )
        if not isinstance(data, dict):
            return _result(
                criterion, passed=False, measured=True, detail="JSON is not an object"
            )
        missing = [k for k in criterion["json_keys"] if k not in data]
        if not missing:
            return _result(
                criterion,
                passed=True,
                measured=True,
                detail=f"all required keys present: {criterion['json_keys']}",
            )
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"missing JSON keys: {missing}",
        )
    if "pattern" in criterion:
        pattern = criterion["pattern"]
        try:
            regex = re.compile(pattern)
        except (re.error, TypeError) as exc:
            return _result(
                criterion,
                passed=False,
                measured=True,
                detail=f"invalid 'pattern' regular expression: {exc}",
            )
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            return _result(
                criterion,
                passed=False,
                measured=True,
                detail=f"cannot read file: {exc}",
            )
        match = regex.search(text)
        if match is not None:
            return _result(
                criterion,
                passed=True,
                measured=True,
                detail=f"pattern {pattern!r} matches at offset {match.start()}",
            )
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"pattern {pattern!r} not found in {path}",
        )
    return _result(
        criterion,
        passed=False,
        measured=False,
        detail="file_matches needs 'sha256', 'json_keys' or 'pattern'",
    )


def _eval_metric(
    criterion: dict[str, Any], envelope: dict[str, Any]
) -> dict[str, Any]:
    name = str(criterion.get("name", ""))
    metrics = envelope.get("metrics") or {}
    if name not in metrics:
        return _result(
            criterion, passed=False, measured=False, detail=f"metric {name!r} not reported"
        )
    raw = metrics[name]
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"metric {name!r} is not numeric: {raw!r}",
        )
    op = str(criterion.get("op", ">="))
    expected = criterion.get("value")
    if not isinstance(expected, (int, float)) or isinstance(expected, bool):
        return _result(
            criterion,
            passed=False,
            measured=False,
            detail=f"metric criterion {name!r} has no numeric 'value'",
        )
    try:
        passed = _compare(op, float(raw), float(expected))
    except ValueError as exc:
        return _result(criterion, passed=False, measured=False, detail=str(exc))
    return _result(
        criterion,
        passed=passed,
        measured=True,
        detail=f"{name} {raw} {op} {expected}",
    )


def _eval_tests_pass(
    criterion: dict[str, Any], workdir: Path
) -> dict[str, Any]:
    raw_suite = criterion.get("suite", "")
    suite = _resolve(str(raw_suite), workdir)
    # Track M slice S2 (2026-12-22): the criterion path gets the
    # same floor the executor already applies to suite COMMAND
    # nodes (_SUITE_NODE_TIMEOUT_S = 900 in executor.py — imported
    # at call time; the executor imports this module). Track L's
    # diagnosis: every oracle v1 plan carried a tests_pass criterion
    # with no timeout_s, so the criterion ran the ~13-minute suite
    # under the 120s default and manufactured a "test suite timed
    # out after 120.0s" failure in every run — a budget the suite
    # cannot fit by construction, recorded as a test verdict. An
    # explicit timeout_s ABOVE the floor is honoured as declared.
    from .executor import _SUITE_NODE_TIMEOUT_S

    timeout_s = max(
        float(criterion.get("timeout_s", 120)), _SUITE_NODE_TIMEOUT_S
    )
    if not suite.exists():
        return _result(
            criterion,
            passed=False,
            measured=False,
            detail=f"test suite {suite} does not exist",
        )
    if suite.is_dir():
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(suite)]
        pattern = criterion.get("pattern")
        if isinstance(pattern, str) and pattern:
            cmd += ["-p", pattern]
    else:
        cmd = [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            str(suite.parent),
            "-p",
            suite.name,
        ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s, cwd=str(workdir)
        )
    except subprocess.TimeoutExpired:
        return _result(
            criterion,
            passed=False,
            measured=True,
            detail=f"test suite timed out after {timeout_s}s",
            timed_out=True,
        )
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
    if proc.returncode == 0:
        return _result(
            criterion, passed=True, measured=True, detail="suite passed: " + " | ".join(tail)
        )
    return _result(
        criterion,
        passed=False,
        measured=True,
        detail="suite failed: " + " | ".join(tail),
    )


def _eval_custom_check(
    criterion: dict[str, Any],
    envelope: dict[str, Any],
    workdir: Path,
    checkers: dict[str, CustomChecker] | None,
) -> dict[str, Any]:
    name = str(criterion.get("name", ""))
    available = checkers if checkers is not None else _CUSTOM_CHECKERS
    checker = available.get(name)
    if checker is None:
        return _result(
            criterion,
            passed=False,
            measured=False,
            detail=f"unknown custom checker: {name!r}",
        )
    passed, detail = checker(envelope, workdir)
    return _result(criterion, passed=bool(passed), measured=True, detail=str(detail))


def evaluate_criterion(
    criterion: dict[str, Any],
    envelope: dict[str, Any],
    workdir: Path,
    checkers: dict[str, CustomChecker] | None = None,
) -> dict[str, Any]:
    """Evaluate one criterion deterministically against an envelope."""
    ctype = str(criterion.get("type", ""))
    if ctype == CRITERION_EXIT_CODE:
        return _eval_exit_code(criterion, envelope, workdir)
    if ctype == CRITERION_FILE_EXISTS:
        return _eval_file_exists(criterion, workdir)
    if ctype == CRITERION_FILE_MATCHES:
        return _eval_file_matches(criterion, workdir)
    if ctype == CRITERION_METRIC:
        return _eval_metric(criterion, envelope)
    if ctype == CRITERION_TESTS_PASS:
        return _eval_tests_pass(criterion, workdir)
    if ctype == CRITERION_CUSTOM_CHECK:
        return _eval_custom_check(criterion, envelope, workdir, checkers)
    return _result(
        criterion,
        passed=False,
        measured=False,
        detail=f"unknown criterion type: {ctype!r}",
    )


def build_envelope(
    node_id: str,
    handler_result: dict[str, Any] | None,
    *,
    duration_s: float,
    status: str = "completed",
    stdout: str = "",
    stderr: str = "",
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the structured result envelope for a finished node.

    The handler return value is only one field of the envelope — the
    executor assembles the rest from the process and the filesystem, so a
    handler cannot accidentally (or optimistically) hide a failure.
    """
    result = handler_result or {}
    exit_code = result.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        exit_code = None
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list):
        artifacts = []
    return {
        "node_id": node_id,
        "status": status,
        "exit_code": exit_code,
        "duration_s": round(float(duration_s), 3),
        "stdout": result.get("stdout", stdout) if isinstance(result.get("stdout", stdout), str) else stdout,
        "stderr": result.get("stderr", stderr) if isinstance(result.get("stderr", stderr), str) else stderr,
        "artifacts": artifacts,
        "metrics": metrics,
        "error": error,
    }


def measure_node(
    node: Any,
    envelope: dict[str, Any],
    workdir: Path | str,
    checkers: dict[str, CustomChecker] | None = None,
) -> dict[str, Any]:
    """Measure one executed node against its plan criteria.

    ``node`` needs ``id`` and ``criteria`` attributes (a PlanNode, or any
    object with those attributes). Returns a JSON-safe measurement record.
    """
    workdir = Path(workdir)
    criteria = list(getattr(node, "criteria", []) or [])
    results: list[dict[str, Any]] = []

    # The structural fix for false success: a non-zero exit code fails the
    # node even when the plan wrote no explicit exit_code criterion. When
    # the plan DOES declare an exit_code criterion, that evaluation covers
    # the same ground — the implicit check is skipped to avoid a duplicate.
    exit_code = envelope.get("exit_code")
    has_exit_criterion = any(
        isinstance(c, dict) and c.get("type") == CRITERION_EXIT_CODE
        for c in criteria
    )
    if exit_code is not None and exit_code != 0 and not has_exit_criterion:
        results.append(
            _result(
                {"type": CRITERION_EXIT_CODE, "equals": 0},
                passed=False,
                measured=True,
                detail=f"exit_code {exit_code} != 0",
            )
        )
    if envelope.get("status") not in ("completed", None):
        status = envelope.get("status")
        wording = {
            "timeout": "node timed out",
            "killed": "node was killed",
            "failed": "node failed during execution",
        }.get(str(status), f"node did not complete: status={status}")
        results.append(
            _result(
                {"type": "execution", "status": status},
                passed=False,
                measured=True,
                detail=wording,
                timed_out=(status == "timeout"),
            )
        )

    for criterion in criteria:
        results.append(evaluate_criterion(criterion, envelope, workdir, checkers))

    if any(not r["passed"] and r["measured"] for r in results):
        verdict = VERDICT_FAIL
    elif any(not r["measured"] for r in results):
        verdict = VERDICT_UNMEASURABLE
    else:
        verdict = VERDICT_PASS

    return {
        "node_id": getattr(node, "id", envelope.get("node_id")),
        "verdict": verdict,
        "results": results,
        "exit_code": exit_code,
        "duration_s": envelope.get("duration_s"),
        "metrics": dict(envelope.get("metrics") or {}),
        "envelope_status": envelope.get("status"),
        "measured_at": datetime.now(UTC).isoformat(),
        # W5: the tail of the node's own stderr, preserved on the
        # record so clause accounting can tell a verifier command
        # that was invalid as authored (its traceback lives here)
        # from a genuine failure of the work. Bounded tail: the
        # traceback's final lines are the ones that name the error.
        "stderr_tail": str(envelope.get("stderr") or "")[-4000:],
    }


def measurement_failed_detail(measurement: dict[str, Any]) -> str:
    """One-line human summary of the first failing/unmeasurable criterion."""
    for result in measurement.get("results", []):
        if not result.get("passed"):
            kind = "unmeasurable" if not result.get("measured") else "failed"
            return f"{kind} criterion: {result.get('detail')}"
    return "measurement did not pass"
