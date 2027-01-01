"""Agentic tool-loop harness prototype (QUEUE S, 2026-12-24).

The plan-first harness (planner.py + LoopRunner) asks the model to emit
a whole plan sight-unseen; its named failure class is invented files
and test modules -- a model guessing at a filesystem it cannot look
at. This module is the alternative shape, priced side by side against
the same exams: the model holds a small fixed tool surface
(search/read/write/edit/run), reacts to real output turn by turn, and
signals completion through a terminal tool. Deterministic machinery
keeps its jobs: tool execution is confined and capped here, and the
verdict (scorer + judge + gates) stays outside the loop entirely --
``model_terminal`` records what the model claimed, never what passed.

Context discipline is the centerpiece (clinefix evidence: the loop
shape works on bms2-s22; context overflow is what killed runs):
lean system prompt, hard tool-result caps, a pre-send token budgeter
that compacts every request under the ceiling -- degrading context
through a stamped escape valve (pins yield, window narrows) rather
than ever terminating a run on compaction failure -- and
deterministic basic compaction (no summarizer model call) preserving
goal + a structured FILES section + recent turns verbatim.

Additive only: nothing in the plan-first stack is modified or reused
beyond the intake transport/settings and the repo index.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .intake import (
    LLMBackendError,
    LLMSettings,
    LLMTimeoutError,
    _normalize_base_url,
    _post_chat_json,
    _record_transport_metadata,
    last_transport_metadata,
    preflight_model_fit,
)
from .repo_index import build_repo_index

# ---------------------------------------------------------------------------
# Budgets and caps (design section 1.2/1.3 -- all hard, all logged)
# ---------------------------------------------------------------------------

MAX_TURNS = 60
WALL_SECONDS = 45 * 60
NUM_CTX = 24576
NUM_PREDICT = 4096
MAX_REQUEST_TOKENS = 20_000  # ceiling vs the 24,576 window
COMPACT_AT_TOKENS = 16_000
# G4 hysteresis (Round I): a compaction triggered at COMPACT_AT_TOKENS
# must land at or below this target, not merely back under the
# trigger, so the lane gets several turns of headroom per event.
COMPACT_TO_TOKENS = 12_000

SEARCH_MAX_MATCHES = 50
SEARCH_MAX_BYTES = 4_096
READ_FILE_MAX_BYTES = 8_192
READ_TOTAL_MAX_BYTES = 12_288
# Run 49 returned 190,938 bytes through read_files alone and compacted
# 25 times. The cumulative cap is deliberately much tighter than the
# per-call cap: enough for a contract, one analogous module, and
# targeted re-reads, but not repeated whole-file orientation cycles.
READ_RUN_MAX_BYTES = 65_536
# Total bytes of pinned working-set content one compaction injects
# (B5). Under token pressure the budgeter's escape valve lowers
# this cap rung by rung and the oldest pins yield first (Round C).
PINNED_SECTION_MAX_BYTES = 16_384
REPO_INDEX_MAX_CHARS = 1_800
RUN_OUTPUT_MAX_BYTES = 6_144
RUN_COMMAND_TIMEOUT = 120

TERMINAL_TOOLS = ("submit_and_exit", "give_up")
CONVERSION_TOOLS = ("write_file", "edit_file", *TERMINAL_TOOLS)

SYSTEM_PROMPT = """\
You are a coding agent working inside a git worktree. You have tools:
search_codebase, read_files, write_file, edit_file, run_commands,
probe_contract, and the terminal tools submit_and_exit / give_up.

Rules:
- Look before you write, but keep orientation bounded: read the
  specification and at most one analogous module, then write a first
  version by about turn 8. Never invent a file, module, or API you
  have not seen. Re-read only targeted line ranges; whole-file
  re-reads consume a cumulative read budget and crowd out building.
- Write complete files with write_file; use edit_file for small
  anchored changes. After writing code, run it: execute the relevant
  tests with run_commands and react to the real output. A failing
  test is information -- read it, fix the cause, re-run.
- Only run test modules you have confirmed exist (search or ls
  first). If a command reports ModuleNotFound, correct the module
  name from the filesystem instead of retrying the same command.
  The grading tests are not in this worktree; do not search for
  them. Verify against the specification by writing and running
  your own tests. python3 on PATH is the project interpreter with
  dependencies installed; run your tests with it, e.g.
  python3 -m unittest <module>.
- Before submitting, re-read the specification's exact wire
  formats -- routes, request body shapes, content types, status
  codes, response fields -- and make your own tests exercise each
  named surface through the real interface in the literal format
  the specification pins, not a shape you invent. A test that
  passes against your own invented envelope proves nothing.
- probe_contract is machinery, not your tests: it constructs
  your implementation fresh, executes the specification's pinned
  HTTP requests against it, and reports per-clause actual vs
  expected status and body shape. Run it after your own tests
  pass and before you submit. If your tests are green and the
  probes are red, your tests encode your reading of the spec --
  fix the implementation until both are green. Probe results
  are information, never a gate: submitting remains your call.
- Repeating an identical command without editing a file in between
  is refused by the machinery, as is prolonged exploration after
  your first write. The same refusal applies to every tool: an
  identical call that keeps returning the identical result is
  refused across all tools. Test re-runs are also bounded: after
  several test executions with no edit between them, or repeated
  identical test results, further test commands are refused until
  you edit a file or submit. The productive cycle is edit, test,
  edit. Machinery counts consecutive refusals and, separately,
  consecutive failures of any kind; past either limit, only
  write_file, edit_file, submit_and_exit, and give_up are offered
  until you write. A tool call whose arguments are not valid JSON
  is never executed -- the parse error comes back as the result.
  And submit_and_exit is refused on any turn where another tool
  call already failed: fix or re-verify first, then submit on a
  later turn. Work-destroying git commands (stash
  except read-only list/show, checkout --, restore, reset --hard,
  clean) are refused. Your
  first submit_and_exit may be held once while machinery returns
  the contract clauses it extracted from the specification, each
  numbered. Your confirming submit's summary must answer the
  coverage demand: for each clause Cn, cite the test you ran that
  pins it (file and test name, e.g. 'C1: tests/test_x.py::test_y')
  or state 'Cn: untested'. Or add the missing tests, run them,
  then submit with the mapping. A clause you neither cite nor
  mark untested is recorded as uncovered. After a held submit,
  the confirming resubmit must follow an executed run of your
  own tests, a substantive edit, or the coverage mapping itself
  -- re-reading alone does not verify. Whole-suite runs (unittest discover over the
  repo, pytest over all of tests/) are refused after the first in
  a stretch without edits; machinery instead offers a one-shot
  baseline comparison naming the failures that pre-date your
  changes -- re-issue the suite command to run it. Docstring-only
  or comment-only edits do not clear machinery restriction or
  refusal counts; only substantive code changes do. Write your
  tests in your own new test file: edits to pre-existing test
  files that are not yours are refused.
- Never add suppression markers to code you produce -- no linter,
  type-checker, or coverage suppression: no # noqa, no
  # type: ignore, no # pylint: disable, no pragma: no cover,
  and no warnings.filterwarnings or filterwarnings( calls.
  Fix the code instead of silencing a check. This ban applies
  explicitly to http.server handler names, which must keep
  their exact names without any suppression marker: do_GET,
  do_POST, do_PUT, do_DELETE, do_PATCH, do_HEAD, and log_message.
- Keep commands non-interactive and inside the worktree. No network,
  no package installs, no sudo.
- Do not restate the specification back. Act.
- The run is not complete until you call a terminal tool. Call
  submit_and_exit only after you have run tests that exercise what
  you built and they pass (or you have honestly reached the limit of
  what you can fix). Call give_up with a concrete reason if you are
  stuck. Budget: 60 turns.
"""

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_codebase",
            "description": "Search the worktree for a regex pattern (ripgrep). Returns file:line matches, capped.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "description": "Optional subpath inside the worktree."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_files",
            "description": "Read files inside the worktree. Each file capped at 8KB, each call at 12KB, and all reads in the run share a 64KB cumulative budget; pass ranges ([start,end] line pairs, aligned with paths) to read specific line ranges of longer files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "ranges": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                },
                "required": ["paths"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a complete file inside the worktree (creating parent dirs). Python files are compile-checked immediately and the result is returned.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact old_text occurrence with new_text in a worktree file. On no-match, returns nearest-match context so you can correct your aim.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_commands",
            "description": "Run shell commands in the worktree (bash, 120s timeout each). Output capped head+tail; exit code always reported.",
            "parameters": {
                "type": "object",
                "properties": {
                    "commands": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["commands"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "probe_contract",
            "description": "Machinery-executed contract probes: the machinery constructs your implementation fresh (spec-pinned store + server factory, ephemeral port), executes the specification's pinned HTTP requests against it, and reports per-clause PASS/FAIL with actual vs expected status and body shape. Not your tests -- the requests and expectations are derived from the specification by the machinery. Takes no arguments.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_and_exit",
            "description": "Terminal: claim the goal is complete. The machinery scorer/judge decides the verdict.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "give_up",
            "description": "Terminal: honestly report being stuck, with the concrete reason.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
]

# While refusal escalation is latched, non-conversion tools are not
# merely refused after the model calls them: they are absent from
# the request. Run 65 absorbed 39 escalation refusals re-issuing
# one pytest command; changing only the refusal text cannot break
# that loop. A successful write/edit clears the latch and restores
# the full surface on the next request.
RESTRICTED_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    definition
    for definition in TOOL_DEFINITIONS
    if definition["function"]["name"] in CONVERSION_TOOLS
]


@dataclass
class ToolLoopConfig:
    @classmethod
    def for_num_ctx(cls, num_ctx: int) -> "ToolLoopConfig":
        """Config sized for a window larger than the Ollama default.

        QUEUE V leg-2 (pool profile): the defaults are sized to the
        24,576 window (request ceiling 4,576 under num_ctx, compact
        trigger 4,000 under the ceiling, compact target 4,000 under
        the trigger). A larger window -- e.g. the pool's 131,072 --
        keeps the same margins instead of inheriting the 24,576
        ceilings, which would price the small window, not the pool's.
        A num_ctx at or below the default returns the defaults
        unchanged.
        """
        if num_ctx <= NUM_CTX:
            return cls(num_ctx=num_ctx)
        max_request = num_ctx - (NUM_CTX - MAX_REQUEST_TOKENS)
        compact_at = max_request - (MAX_REQUEST_TOKENS - COMPACT_AT_TOKENS)
        compact_to = compact_at - (COMPACT_AT_TOKENS - COMPACT_TO_TOKENS)
        return cls(
            num_ctx=num_ctx,
            max_request_tokens=max_request,
            compact_at_tokens=compact_at,
            compact_to_tokens=compact_to,
        )

    max_turns: int = MAX_TURNS
    wall_seconds: float = WALL_SECONDS
    max_request_tokens: int = MAX_REQUEST_TOKENS
    compact_at_tokens: int = COMPACT_AT_TOKENS
    compact_to_tokens: int = COMPACT_TO_TOKENS
    num_ctx: int = NUM_CTX
    num_predict: int = NUM_PREDICT
    read_run_max_bytes: int = READ_RUN_MAX_BYTES
    # Revision-behavior machinery (rotation 50-53 evidence): after the
    # first write, a no-write streak first nudges, then refuses
    # non-test exploration commands; the endgame turn applies the
    # same refusal regardless of streak.
    streak_nudge_turns: int = 8
    streak_refuse_turns: int = 14
    endgame_turn: int = 50
    # Test-channel bounds (rotation 54-57 evidence): exploration
    # refusal routed runs 54/57 into test re-runs instead -- 22 and
    # 15 test executions in one no-write streak, run 54 returning
    # byte-identical results turns 50-60, neither submitting.
    # Healthy submit runs (55/56) used at most 4 test executions
    # per streak. Cap the streak and refuse on a result plateau;
    # any write/edit re-arms both.
    test_streak_cap: int = 6
    test_plateau_repeats: int = 3
    # Refusal-loop bounds (rotation 58-61 evidence): run 61 burned
    # 35 identical test_streak refusals, run 60 burned 23, run 58
    # ended on 9 repeat_run refusals; healthy submit runs 55/56
    # had zero refusals. Three refusals since the last successful
    # write is therefore already outside the healthy shape: from
    # there only write/edit/submit/give_up are offered (run 65
    # burned 39 refusals when they were merely the only tools
    # accepted after the fact).
    refusal_escalation_threshold: int = 3
    # Round A machinery (steal-list 2026-12-24, steals #2/#3/#5/#7):
    # one consecutive-failure counter over every failure class
    # (Cline MistakeTracker, host default 6) feeding the same
    # escalation latch as refusals, so shape-rotation between
    # failure classes cannot evade it the way runs 54/57 rotated
    # between per-shape caps; per-signature identical-result
    # streaks over all tools (Cline loop-detection) refuse the
    # repeat at this streak; output-truncation recoveries are
    # bounded per consecutive streak (Cline's limit 3); the token
    # estimator's calibration factor is capped (Cline's 4x).
    failure_escalation_threshold: int = 6
    signature_repeat_threshold: int = 3
    truncation_recovery_limit: int = 3
    token_calibration_max_factor: float = 4.0
    edit_diff_max_lines: int = 40
    run_command_timeout: float = RUN_COMMAND_TIMEOUT
    # Round B (diagnosis 2026-12-24): the submit gate never fires
    # inside the deadline window -- a hold with fewer turns left
    # than this is a refusal in disguise (run 73's gate fired at
    # turn 59 of 60 and the run died on the re-read).
    submit_gate_deadline_turns: int = 5
    # Round F (rotation 82-89 evidence): the probe subprocess --
    # server construction plus the full probe set -- gets one
    # bounded window per probe_contract call; a hang in model
    # code under probe is a timeout outcome, never a stuck loop.
    probe_timeout_seconds: float = 90.0
    # Round G (G1): machinery-executed auto-probes at named loop
    # points. Hard cap on auto-probes per run; the idle-streak
    # point fires after this many turns without an edit while no
    # probe has run yet.
    auto_probe_cap: int = 6
    auto_probe_idle_turns: int = 8


@dataclass
class ToolLoopResult:
    model_terminal: str  # submit | give_up | budget | wall | error
    terminal_detail: str
    turns_used: int
    summary: dict[str, Any] = field(default_factory=dict)


def estimate_tokens(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """Conservative pre-send token estimate for a chat request.

    ~3 chars/token for code-heavy JSON (denser than prose), plus a
    fixed overhead. The budgeter's job is a hard ceiling, so the
    estimate errs high: a request it calls 20k is never larger on
    the wire in any way that matters against a 24,576 window.
    """
    blob = json.dumps({"messages": messages, "tools": tools}, default=str)
    return int(len(blob) / 3.0) + 256


def _parse_tool_arguments(
    name: str, raw_args: Any
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse one tool call's arguments (Round A steal #1).

    Returns (args, None) on success, (None, error_result) when the
    arguments are malformed. A malformed call is NEVER executed:
    the parse error itself becomes the tool result, so the model
    learns its JSON was malformed instead of watching the tool run
    with silently substituted empty arguments (the run 58/64 hole;
    Cline's ``parseToolInput`` records the parse error per call and
    ``prepareToolExecution`` turns it into the skip reason).
    """
    if raw_args is None:
        return {}, None
    if isinstance(raw_args, dict):
        return dict(raw_args), None
    if isinstance(raw_args, str):
        if not raw_args.strip():
            return {}, None
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            return None, (
                f"ERROR: tool call {name} emitted invalid JSON "
                f"arguments: {exc}. The call was NOT executed. "
                "Re-emit the call with valid JSON arguments."
            )
        if isinstance(parsed, dict):
            return parsed, None
        return None, (
            f"ERROR: tool call {name} arguments must be a JSON "
            f"object, got {type(parsed).__name__}. The call was "
            "NOT executed. Re-emit the call with a JSON object."
        )
    return None, (
        f"ERROR: tool call {name} arguments must be a JSON object, "
        f"got {type(raw_args).__name__}. The call was NOT "
        "executed. Re-emit the call with a JSON object."
    )


def _call_signature(name: str, args: dict[str, Any]) -> str:
    """Canonical signature of a tool call: name + sorted-key args
    (Cline's ``toolCallSignature``).

    Round B (B3): a ``run_commands`` signature is computed over
    the NORMALIZED commands -- output-shaping suffixes stripped --
    so the identical-result streak counts the goal of the command,
    not its byte shape. Run 72 mutated one core command across
    ``| tail`` / ``| grep`` / ``> file`` suffixes for 15 turns and
    every mutation was a fresh signature with a fresh streak.
    Other tools keep byte-exact signatures.
    """
    if name == "run_commands":
        commands = args.get("commands") or []
        if isinstance(commands, str):
            commands = [commands]
        args = {
            **args,
            "commands": [
                _normalize_run_command(str(c)) for c in commands
            ],
        }
    return hashlib.sha256(
        json.dumps([name, args], sort_keys=True, default=str).encode()
    ).hexdigest()


# Output-shaping pipe targets (B3): a pipe into one of these only
# reshapes how a result is displayed; it is not a new command.
_OUTPUT_SHAPER_RE = re.compile(
    r"\|\s*(?:tail|head|grep|sort|uniq|wc|tee|cat|less|more)\b"
)
# Post-processing segment verbs after ; or && (B3): reading back a
# result file is part of the previous command's display, not a new
# goal. The FIRST segment is never dropped -- a command that IS a
# grep is a real command.
_SEGMENT_SHAPER_VERBS = frozenset(
    {"echo", "grep", "cat", "head", "tail"}
)
_REDIRECT_RE = re.compile(r"\d*>>?\s*\S+")


def _normalize_run_command(command: str) -> str:
    """Strip output shaping from a shell command (B3).

    Removes a pipe into an output shaper, trailing post-processing
    segments (``; grep -n FAIL /tmp/out``), and redirections
    (``> file``, ``2>&1``), then collapses whitespace. What
    remains is the command's goal: the program and its real
    arguments.
    """
    text = command.strip()
    match = _OUTPUT_SHAPER_RE.search(text)
    if match:
        text = text[: match.start()]
    segments = re.split(r";|&&", text)
    kept = [segments[0]]
    for segment in segments[1:]:
        stripped = segment.strip()
        verb = stripped.split(None, 1)[0] if stripped else ""
        if verb in _SEGMENT_SHAPER_VERBS:
            break
        kept.append(segment)
    text = ";".join(kept)
    text = _REDIRECT_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _strip_command_echo(result: str, commands: list[str]) -> str:
    """Remove the ``$ <command>`` header lines from a run result.

    The identical-result streak for a normalized signature (B3)
    must compare outcomes, not echoes: two suffix variants of one
    core command echo different headers over the same body. The
    test-plateau hash in ``_tool_run`` already excludes the echoed
    command line for the same reason.
    """
    for command in commands:
        result = result.replace(f"$ {command}\n", "", 1)
    return result


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    if not parts:
        return False
    name = parts[-1]
    return (
        "tests" in parts
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _program_dump(source: str) -> str | None:
    """AST dump of a Python source with docstrings removed.

    Two sources with equal dumps differ only in docstrings,
    comments, and formatting -- the B1 definition of a cosmetic
    change. None when the source does not parse.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in list(ast.walk(tree)):
        if not isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef,
             ast.AsyncFunctionDef),
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] if len(body) > 1 else [ast.Pass()]
    return ast.dump(tree)


def _write_is_substantive(
    rel: str, before: str | None, after: str
) -> bool:
    """Whether a successful write/edit is SUBSTANTIVE (B1).

    Substantive = a real change to a non-test file, or any change
    whose parsed program changes once docstrings are removed.
    Run 72 answered eight restriction turns with docstring-only
    edits to its own test file; under the old rule every one
    cleared the escalation latch and both consecutive counters.
    A no-op write (content unchanged) is never substantive.
    """
    if before == after:
        return False
    if not _is_test_path(rel):
        return True
    if rel.endswith(".py"):
        before_dump = _program_dump(before or "")
        after_dump = _program_dump(after)
        if before_dump is not None and after_dump is not None:
            return before_dump != after_dump
    changed = set((before or "").splitlines()) ^ set(
        after.splitlines()
    )
    return any(
        line.strip() and not line.strip().startswith("#")
        for line in changed
    )


_PYTEST_OPTS_WITH_VALUE = frozenset({
    "-p", "-k", "-m", "-o", "-c", "--maxfail", "--rootdir",
    "--confcutdir", "--timeout", "--deselect", "--ignore",
    "--basetemp", "--junitxml", "--log-file",
})


def _is_full_suite_command(command: str) -> bool:
    """Whether a command runs the WHOLE repo suite (B2).

    Full = unittest discover over the tests root with the default
    pattern, or a pytest invocation whose only positional targets
    are the tests root (or nothing). Any module/file/pattern
    restriction makes it task-scoped, never full.
    """
    text = command.strip()
    if re.search(r"\bunittest\s+discover\b", text):
        start_match = re.search(
            r"(?:-s|--start-directory)(?:\s+|=)(\S+)", text)
        start = (
            start_match.group(1).strip("'\"") if start_match else "."
        )
        pattern_match = re.search(
            r"(?:-p|--pattern)(?:\s+|=)(\S+)", text)
        pattern = (
            pattern_match.group(1).strip("'\"")
            if pattern_match
            else "test*.py"
        )
        return start in (".", "./", "tests", "tests/", "./tests") \
            and pattern in ("test*.py", "test_*.py")
    for segment in re.split(r";|&&|\|", text):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        index: int | None = None
        for i, token in enumerate(tokens):
            if token in ("pytest", "py.test"):
                index = i
                break
            if (
                token == "-m"
                and i + 1 < len(tokens)
                and tokens[i + 1] == "pytest"
            ):
                index = i + 1
                break
        if index is None:
            continue
        positionals: list[str] = []
        skip_next = False
        for token in tokens[index + 1:]:
            if skip_next:
                skip_next = False
                continue
            if token in _PYTEST_OPTS_WITH_VALUE:
                skip_next = True
                continue
            if token.startswith("-"):
                continue
            positionals.append(token.strip("'\""))
        if not positionals:
            return True
        return all(
            p in ("tests", "tests/", ".", "./") for p in positionals
        )
    return False


_TEST_VERDICT_UNITTEST_RE = re.compile(r"Ran (\d+) tests?")
_TEST_VERDICT_FAILED_RE = re.compile(
    r"FAILED \(failures=(\d+)(?:, errors=(\d+))?\)")
_TEST_VERDICT_ERRORS_RE = re.compile(
    r"FAILED \(errors=(\d+)(?:, failures=(\d+))?\)")


def _parse_test_verdict(
    body: str, exit_code: int
) -> dict[str, Any] | None:
    """Pass/fail counts from an executed test run's output (B6).

    The machinery's own reading of the last task-scoped test
    execution, so a submit summary is printed next to an executed
    count -- run 71's summary claimed "all 17 tests pass" over a
    scorer verdict of 8 FAILs + 1 ERROR, and nothing in the loop
    contradicted it.
    """
    match = _TEST_VERDICT_UNITTEST_RE.search(body)
    if match:
        failures = errors = 0
        failed = _TEST_VERDICT_FAILED_RE.search(body)
        errors_first = _TEST_VERDICT_ERRORS_RE.search(body)
        if failed:
            failures = int(failed.group(1))
            errors = int(failed.group(2) or 0)
        elif errors_first:
            errors = int(errors_first.group(1))
            failures = int(errors_first.group(2) or 0)
        return {
            "ran": int(match.group(1)),
            "failures": failures,
            "errors": errors,
            "exit_code": exit_code,
        }
    passed = re.search(r"(\d+) passed", body)
    failed = re.search(r"(\d+) failed", body)
    if passed or failed:
        passed_n = int(passed.group(1)) if passed else 0
        failed_n = int(failed.group(1)) if failed else 0
        errors_match = re.search(r"(\d+) errors?\b", body)
        errors_n = int(errors_match.group(1)) if errors_match else 0
        return {
            "ran": passed_n + failed_n + errors_n,
            "failures": failed_n,
            "errors": errors_n,
            "exit_code": exit_code,
        }
    return None


def _call_failed(result: str, exit_codes: list[int]) -> bool:
    """Whether an executed call's outcome is a failure.

    The unified failure counter's per-call test (Round A steal
    #2): an ERROR result, a syntax-error compile verdict, or any
    nonzero exit code. Refusals never reach this test -- ``_refuse``
    accounts for them itself.
    """
    if any(code != 0 for code in exit_codes):
        return True
    if result.startswith("ERROR"):
        return True
    if "\nERROR:" in result:
        return True
    return "py_compile: SYNTAX ERROR" in result


def _line_diff(before: str, after: str, max_lines: int) -> str:
    """Bounded line diff of a file change (Round A steal #4, Cline
    editor ``createLineDiff``).

    Unified diff with one line of context, so the common
    prefix/suffix stays out; capped at ``max_lines`` diff lines.
    An edit's result carries this so the model can verify what its
    change actually did without spending read budget.
    """
    if before == after or max_lines <= 0:
        return ""
    diff = list(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm="", n=1
        )
    )
    body = diff[2:] if len(diff) > 2 else []
    if len(body) > max_lines:
        body = body[:max_lines] + [
            f"[... diff truncated: {len(body) - max_lines} more "
            "diff lines ...]"
        ]
    return "\n".join(body)


_HTTP_STATUS_RE = re.compile(r"\bHTTP (\d{3})\b")
# Serving-layer wording for a request that exceeded the context
# window (llama-server / Ollama 400 bodies).
_OVERFLOW_MARKERS = (
    "exceeds the available context",
    "context size",
    "context length",
    "context window",
    "input is too long",
    "prompt is too long",
)
# Transport classes worth one perturbed retry (Round A steal #9,
# Cline's provider-retry classification): transient classes only --
# never auth, never other client errors, never overflow (overflow
# has its own compaction recovery, steal #6).
RETRYABLE_TRANSPORT_CLASSES = frozenset(
    {"server", "rate_limit", "network", "truncated_tool_call"}
)

# Round J (T1): the serving layer rejects a model tool call whose
# arguments are truncated JSON ("unexpected end of JSON input").
# This is a length-shaped failure, not a transient server error:
# it gets its own class, its own retry policy (split-write notes,
# up to 3 attempts), and named substitution recording.
_TRUNCATED_TOOL_CALL_MARKERS = (
    "invalid tool call arguments",
    "unexpected end of json input",
)
_FAILED_TOOL_RE = re.compile(
    r'invalid tool call arguments for \"(\w+)\"')
# Round K (K4): the serving layer's error text reaches the loop
# JSON-escaped (for \"write_file\") or single-quoted as often as
# plain-quoted, and the plain-quote regex alone landed failed_tool
# null in 5/5 live truncation records (Round J). Parse tolerantly:
# escaped/plain/single quotes, then a known-tool-name scan.
_FAILED_TOOL_RES = (
    re.compile(r'invalid tool call arguments for \\?"(\w+)\\?"'),
    re.compile(r"invalid tool call arguments for \\?'(\w+)\\?'"),
    re.compile(r"invalid tool call arguments for (\w+)"),
)


def _failed_tool_from_error(text: str) -> str | None:
    """The tool named by a truncated-tool-call serving error, or
    None when the error names none. Round K (K4)."""
    for pattern in _FAILED_TOOL_RES:
        match = pattern.search(text)
        if match:
            return match.group(1)
    lowered = text.lower()
    if "invalid tool call" in lowered or "truncated" in lowered:
        for definition in TOOL_DEFINITIONS:
            name = definition["function"]["name"]
            if name in text:
                return name
    return None


def _classify_transport_error(exc: BaseException) -> str:
    """Classify a transport exception into a retry-policy class.

    Replaces matching the literal string "HTTP 500": the intake
    transport raises LLMBackendError with the status in its
    message, LLMTimeoutError for timeouts, and a bare
    "LLM request failed: ..." for connection-level failures.
    """
    text = str(exc)
    lowered = text.lower()
    if all(m in lowered for m in _TRUNCATED_TOOL_CALL_MARKERS):
        return "truncated_tool_call"
    match = _HTTP_STATUS_RE.search(text)
    if match:
        code = int(match.group(1))
        if code == 400 and any(m in lowered for m in _OVERFLOW_MARKERS):
            return "overflow"
        if code in (401, 403):
            return "auth"
        if code == 429:
            return "rate_limit"
        if 500 <= code <= 599:
            return "server"
        return "client"
    if isinstance(exc, LLMTimeoutError) or "timed out" in lowered:
        return "network"
    if text.startswith("LLM request failed:"):
        return "network"
    if any(m in lowered for m in _OVERFLOW_MARKERS):
        return "overflow"
    return "unknown"


# Destructive / egress command denylist for the prototype (design
# section 2: worktree-confined run_commands; gates.py integration is
# the product seam, not prototype scope).
_DENY_PATTERNS = [
    re.compile(r"\bsudo\b"),
    re.compile(r"\b(curl|wget|nc|ncat|ssh|scp|sftp|telnet|ftp)\b"),
    re.compile(r"\b(pip|pip3)\s+install\b"),
    re.compile(r"\b(apt|apt-get|dnf|yum|pacman|brew)\s+(install|remove|purge)\b"),
    re.compile(r"\bgit\s+push\b"),
    # Work-destroying git (run 61's refused command began with
    # `git stash -u`; had it executed it would have stashed the
    # model's own work). The loop edits files directly; it never
    # needs to move HEAD or discard worktree state.
    # Read-only `git stash list|show` is allowed (runs 62/64 were
    # false positives); every other stash verb remains denied,
    # including a destructive stash later in a compound command.
    re.compile(r"\bgit\s+stash\b(?!\s+(?:list|show)\b)"),
    re.compile(r"\bgit\s+checkout\s+--(?:\s|$)"),
    re.compile(r"\bgit\s+restore\b"),
    re.compile(r"\bgit\s+reset\b[^|;&]*--hard\b"),
    re.compile(r"\bgit\s+clean\b"),
    re.compile(r"\b(shutdown|reboot|poweroff|halt|mkfs\S*)\b"),
    re.compile(r"\bdd\b[^|;&]*\bof=/dev/"),
    re.compile(r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*\s+|--recursive\s+)(/|~|\.\.|\$HOME)"),
    re.compile(r">\s*/(etc|usr|var|boot|sys|proc)/"),
]

# A test execution is a runner invocation, not any command that
# mentions a test file: run 52's stamp read 46 "test executions"
# because its repeated `grep -rln "test_logstream" tests/` matched
# the old bare test_\w+\.py alternative. Tightened so the stamp and
# the exploration-refusal gate both mean the same real thing.
_TEST_COMMAND_RE = re.compile(
    r"(-m\s+(unittest|pytest)\b"
    r"|(^|[;&|]\s*)(pytest|py\.test)\b"
    r"|unittest\s+discover"
    r"|\bpython3?\s+(\S*/)?test_\w+\.py\b)"
)
_MODULE_ARG_RE = re.compile(r"-m\s+([\w.]+)")
_UNITTEST_TARGET_RE = re.compile(
    r"-m\s+unittest\s+(?!discover\b)((?:[\w.]+\s*)+)"
)


def _command_modules(command: str) -> list[str]:
    """Dotted modules a command names: ``-m pkg.mod`` plus unittest
    targets (``-m unittest pkg.test_mod`` -- the invented-module
    shape that killed plan-first Task C runs)."""
    modules = [
        m for m in _MODULE_ARG_RE.findall(command) if m not in ("unittest", "pytest")
    ]
    match = _UNITTEST_TARGET_RE.search(command)
    if match:
        for token in match.group(1).split():
            if re.fullmatch(r"[\w.]+", token) and "." in token:
                modules.append(token)
    return modules


def _cap_head_tail(text: str, cap: int) -> str:
    raw = text.encode("utf-8", "replace")
    if len(raw) <= cap:
        return text
    head = raw[: cap // 2].decode("utf-8", "replace")
    tail = raw[-(cap // 2) :].decode("utf-8", "replace")
    return (
        head
        + f"\n[... truncated {len(raw) - cap} bytes of output ...]\n"
        + tail
    )


# ---------------------------------------------------------------------------
# Contract probes (Round F, rotation 82-89 evidence)
#
# Rotations 82-89 priced the coverage hold: it asks the MODEL to
# claim coverage, and the claim is written from the same reading
# that produced the code -- run 83 cited 7 of 17 clauses and
# submitted own-tests 20/20 against a scorer at 4/22; the
# incumbent cited 0 of 4 holds. Across 41 runs and two models the
# scorer's misses concentrate in the server/HTTP layer (server
# 6/8/8/6 of 7-9 misses per run in 86-89) while the store layer
# passes: invented response envelopes, wrong error bodies, a
# missing route, a 400 where the contract pins 413. Every one of
# those is visible only by EXECUTING the pinned requests against
# the implementation -- which is machinery work, not model work.
#
# So the probe surface executes instead of asking. The compiler
# below turns spec text into executable probes with the same
# generic extraction family as the clause list (route rows,
# status codes, body templates, field tables) -- no exam
# specifics, no scorer knowledge: every expectation is a line
# the spec itself pins. A standalone runner (a source string,
# executed in a subprocess against the worktree) constructs the
# implementation through the construction the spec/goal pins
# (store class + server factory), serves it on an ephemeral
# port, and issues real HTTP requests. Probes report; the model
# decides; submit stays the model's call.
# ---------------------------------------------------------------------------

_PROBE_MARKER_KEY = "$probe"
_PROBE_TOKEN_RE = re.compile(r"@@probe:(\w+)@@")
_PROBE_UNKNOWN_PATH = "/__contract_probe_no_such_route__"


def _probe_marker(kind: str) -> dict[str, str]:
    return {_PROBE_MARKER_KEY: kind}


def _template_from_snippet(snippet: str) -> Any | None:
    """Lenient-parse a spec body snippet into a match template.

    Specs write shapes like ``{"status": "ok", "count": <int>}``
    or ``{"record": {...}}`` -- not valid JSON. Placeholders
    become marker dicts: ``<int>`` an integer, ``<float>`` /
    ``<number>`` a number, ``<str>`` / ``<string>`` a string, any
    other ``<...>`` any value, ``{...}`` the synthesized record
    (request side), ``"..."`` synthesized text. Bare placeholder
    values in value position (``n``, ``str``, ``int``, ``float``,
    ``bool``) map the same way. Returns None when the snippet
    carries no object shape.
    """
    start = snippet.find("{")
    if start < 0:
        return None
    depth = 0
    end = -1
    in_str = False
    escaped = False
    for i in range(start, len(snippet)):
        ch = snippet[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return None
    text = snippet[start : end + 1]

    def _angle(match: re.Match) -> str:
        inner = match.group(1).strip().lower()
        if "int" in inner:
            kind = "int"
        elif "float" in inner or "number" in inner:
            kind = "number"
        elif "str" in inner:
            kind = "str"
        elif "bool" in inner:
            kind = "bool"
        else:
            kind = "any"
        return f'"@@probe:{kind}@@"'

    text = re.sub(r"<([^<>]*)>", _angle, text)
    text = text.replace("{...}", '"@@probe:record@@"')
    text = re.sub(r'"\.\.\."', '"@@probe:text@@"', text)
    bare_kinds = {
        "n": "int",
        "str": "str",
        "int": "int",
        "float": "number",
        "bool": "bool",
    }
    text = re.sub(
        r":\s*(n|str|int|float|bool)\s*([,}\]])",
        lambda m: f': "@@probe:{bare_kinds[m.group(1)]}@@"{m.group(2)}',
        text,
    )
    try:
        parsed = json.loads(text)
    except ValueError:
        return None

    def _convert(node: Any) -> Any:
        if isinstance(node, str):
            match = _PROBE_TOKEN_RE.fullmatch(node)
            if match:
                return _probe_marker(match.group(1))
            return node
        if isinstance(node, dict):
            return {k: _convert(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_convert(v) for v in node]
        return node

    return _convert(parsed)


def _short_value(value: Any) -> str:
    if isinstance(value, str):
        text = repr(value)
    else:
        text = json.dumps(value, default=str)
    return text[:80]


def _template_mismatches(
    template: Any, actual: Any, path: str = "body"
) -> list[str]:
    """Actual-vs-expected detail lines for a response body
    against a parsed spec template. Key sets are exact (an
    invented envelope key fails), literal values must be equal,
    typed placeholders check the JSON type. This is the check
    the model's own tests never ran in rotations 49-89."""
    out: list[str] = []
    if isinstance(template, dict) and _PROBE_MARKER_KEY in template:
        kind = template[_PROBE_MARKER_KEY]
        if kind == "int":
            if not (isinstance(actual, int) and not isinstance(actual, bool)):
                out.append(
                    f"{path}: expected an integer, got {_short_value(actual)}"
                )
        elif kind == "number":
            if not (
                isinstance(actual, (int, float))
                and not isinstance(actual, bool)
            ):
                out.append(
                    f"{path}: expected a number, got {_short_value(actual)}"
                )
        elif kind == "number_or_null":
            if actual is not None and not (
                isinstance(actual, (int, float))
                and not isinstance(actual, bool)
            ):
                out.append(
                    f"{path}: expected a number or null, got "
                    f"{_short_value(actual)}"
                )
        elif kind == "str":
            if not isinstance(actual, str):
                out.append(
                    f"{path}: expected a string, got {_short_value(actual)}"
                )
        elif kind == "bool":
            if not isinstance(actual, bool):
                out.append(
                    f"{path}: expected a boolean, got {_short_value(actual)}"
                )
        # "any" / "record" / "text": no assertion.
        return out
    if isinstance(template, dict):
        if not isinstance(actual, dict):
            return [
                f"{path}: expected a JSON object, got {_short_value(actual)}"
            ]
        for key in template:
            if key not in actual:
                out.append(f"{path}: missing pinned key {key!r}")
        for key in actual:
            if key not in template:
                out.append(f"{path}: key {key!r} is not in the pinned shape")
        for key, sub in template.items():
            if key in actual:
                out.extend(_template_mismatches(sub, actual[key], f"{path}.{key}"))
        return out
    if isinstance(template, list):
        if not isinstance(actual, list):
            return [
                f"{path}: expected a JSON array, got {_short_value(actual)}"
            ]
        if template and actual:
            for i, item in enumerate(actual[:8]):
                out.extend(
                    _template_mismatches(template[0], item, f"{path}[{i}]")[:2]
                )
        return out
    if isinstance(template, bool) or isinstance(actual, bool):
        if template is not actual:
            out.append(f"{path}: {_short_value(actual)} != pinned {template!r}")
    elif template != actual:
        out.append(f"{path}: {_short_value(actual)} != pinned {template!r}")
    return out


def _table_cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return all(set(c) <= set("-: ") and c for c in cells) and bool(cells)


def _first_json_span(text: str) -> str | None:
    """First backticked span carrying an object shape."""
    for span in re.findall(r"`([^`]+)`", text):
        if "{" in span:
            return span
    return None



def _prose_record_schema(
    sources: list[tuple[str, str]],
) -> list[dict[str, Any]] | None:
    """H4-R5-2: prose fallback for _record_schema, used only when
    no markdown field table exists. The house prose style pins a
    record by (i) a keys sentence ("A record has exactly the keys
    `a`, `b`, ...") plus per-field required sentences ("`x` is a
    required string"), and (ii) CHANGE_REQUEST items of the form
    "Records gain an `X` field: string|integer, optional, default
    ..." -- those become optional fields, stamped change=True.
    Computed gains ("field equal to `a * b`") and read-only gains
    ("field starting at 0") are stamped too, so the change-variant
    synthesis can pin them without ever sending them in a body."""
    keys: list[str] | None = None
    for _label, text in sources:
        flat = re.sub(r"\s+", " ", text)
        match = re.search(
            r"[Aa] record has exactly the keys\s+([^.]+)\.", flat)
        if match:
            found = re.findall(r"`([\w-]+)`", match.group(1))
            if found:
                keys = found
                break
    if not keys:
        return None
    full = re.sub(
        r"\s+", " ", "\n".join(text for _label, text in sources))
    rows: list[dict[str, Any]] = []
    for name in keys:
        match = re.search(
            r"`%s`\s+is a required\s+(\w+)" % re.escape(name), full)
        if match:
            rows.append({"name": name, "required": True,
                         "rule": match.group(1)})
        else:
            rows.append({"name": name, "required": False, "rule": ""})
    seen = {row["name"] for row in rows}
    for _label, text in sources:
        flat = re.sub(r"\s+", " ", text)
        for match in re.finditer(
            r"Records gain an?\s+(?:computed\s+)?`([\w-]+)`\s+field"
            r"\s+equal to\s+`([^`]+)`", flat):
            name = match.group(1)
            if name not in seen:
                seen.add(name)
                rows.append({"name": name, "required": False,
                             "rule": "computed", "change": True,
                             "computed_expr": match.group(2).strip()})
        for match in re.finditer(
            r"Records gain a read-only\s+`([\w-]+)`\s+field"
            r"\s+starting\s+at\s+(\d+)", flat):
            name = match.group(1)
            if name not in seen:
                seen.add(name)
                rows.append({"name": name, "required": False,
                             "rule": "read-only integer",
                             "change": True,
                             "initial": int(match.group(2))})
        for match in re.finditer(
            r"Records gain an?\s+`([\w-]+)`\s+field:\s*([^.;]+)",
            flat):
            name, segment = match.group(1), match.group(2).strip()
            if name in seen:
                continue
            seen.add(name)
            row: dict[str, Any] = {"name": name, "required": False,
                                   "rule": segment, "change": True}
            default = re.search(r"default\s+`?(\S+)", segment)
            if default:
                raw = default.group(1).strip("`,")
                if raw.startswith('"'):
                    row["default"] = raw.strip('"')
                else:
                    try:
                        row["default"] = int(raw)
                    except ValueError:
                        pass
            rows.append(row)
    return rows


def _synthesize_change_record(
    schema: list[dict[str, Any]],
    base: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """H4-R5-2: a second, change-variant record: the baseline
    synthesized record plus the CHANGE_REQUEST gain fields, with
    machinery-known expected response values (the sent gain
    values, the computed field evaluated from the change text's
    own expression, and each read-only field at its pinned
    initial value). Required string values are varied so the
    variant create cannot collide with the baseline create on a
    unique field; numeric operands of a computed expression are
    set non-zero so the computed pin is not the default in
    disguise. None when the schema carries no change fields."""
    if base is None:
        return None
    change = [e for e in schema if e.get("change")]
    if not change:
        return None
    sendable = [e for e in change
                if "computed_expr" not in e and "initial" not in e]
    record = dict(base)
    expr_fields: set[str] = set()
    for entry in change:
        if "computed_expr" in entry:
            expr_fields.update(
                re.findall(r"[A-Za-z_][\w-]*",
                           entry["computed_expr"]))
    for entry in schema:
        if not entry["required"]:
            continue
        name = entry["name"]
        value = record.get(name)
        if isinstance(value, str):
            record[name] = value + "-change"
        elif (name in expr_fields and isinstance(value, (int, float))
              and not isinstance(value, bool)):
            record[name] = 3
    values: dict[str, Any] = {}
    for entry in sendable:
        rule = entry["rule"].lower()
        if any(t in rule for t in ("int", "float", "number")):
            record[entry["name"]] = 2
        elif "bool" in rule:
            record[entry["name"]] = True
        else:
            record[entry["name"]] = "probe"
        values[entry["name"]] = record[entry["name"]]
    for entry in change:
        if "computed_expr" in entry:
            expr = entry["computed_expr"]
            ok = True
            for fname in sorted(expr_fields, key=len, reverse=True):
                value = record.get(fname)
                if (not isinstance(value, (int, float))
                        or isinstance(value, bool)):
                    ok = False
                    break
                expr = re.sub(r"\b" + re.escape(fname) + r"\b",
                              str(value), expr)
            if ok and re.fullmatch(r"[\d\s\*\+\-\.\(\)/]+", expr):
                try:
                    values[entry["name"]] = eval(
                        expr, {"__builtins__": {}}, {})
                except Exception:
                    pass
        if "initial" in entry:
            values[entry["name"]] = entry["initial"]
    return record, values


def _record_schema(
    sources: list[tuple[str, str]],
) -> list[dict[str, Any]] | None:
    """The spec's record field table (field | required | rule),
    when one exists. Generic markdown-table shape; the rules are
    the spec's own words, used only to synthesize one valid
    record instance for probing."""
    for _label, text in sources:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if "|" not in line:
                continue
            cells = [
                c.strip().strip("`").lower() for c in _table_cells(line)
            ]
            if "field" not in cells or "required" not in cells:
                continue
            rows: list[dict[str, Any]] = []
            for row_line in lines[i + 1 :]:
                if "|" not in row_line:
                    break
                rcells = _table_cells(row_line)
                if _is_separator_row(rcells):
                    continue
                name = rcells[0].strip("` ").strip()
                if not name or name.lower() == "field":
                    continue
                required = (
                    len(rcells) > 1
                    and rcells[1].strip().lower()
                    in ("yes", "required", "true", "y")
                )
                rule = " ".join(rcells[2:]) if len(rcells) > 2 else ""
                rows.append(
                    {"name": name, "required": required, "rule": rule}
                )
            if rows:
                return rows
    return _prose_record_schema(sources)


def _enum_values(
    sources: list[tuple[str, str]], field: str
) -> list[str]:
    """Backticked ALL-CAPS vocabulary values for an enum field:
    the line carrying the most such tokens whose own text or the
    three lines above it name the field or a vocabulary."""
    best: list[str] = []
    for _label, text in sources:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            tokens = [
                t
                for t in re.findall(r"`([^`]+)`", line)
                if re.fullmatch(r"[A-Z][A-Z0-9_]{1,}", t)
            ]
            if len(tokens) < 2:
                continue
            context = "\n".join(lines[max(0, i - 3) : i + 1]).lower()
            if field.lower() in context or "vocabular" in context:
                if len(tokens) > len(best):
                    best = tokens
    return best


def _synthesize_record(
    schema: list[dict[str, Any]], sources: list[tuple[str, str]]
) -> dict[str, Any] | None:
    """One minimal valid record from the field table: required
    fields only, values synthesized from each field's own rule
    text (enum -> first vocabulary value, string -> "probe",
    numeric -> 0). None when an enum field's vocabulary cannot
    be found -- the machinery does not guess a vocabulary."""
    record: dict[str, Any] = {}
    for entry in schema:
        if not entry["required"]:
            continue
        rule = entry["rule"].lower()
        name = entry["name"]
        if "one of" in rule:
            values = _enum_values(sources, name)
            if not values:
                return None
            record[name] = values[0]
        elif "string" in rule or re.search(r"\bstr\b", rule):
            record[name] = "probe"
        elif any(
            token in rule
            for token in (
                "int", "float", "number", "epoch", "seconds", "numeric",
            )
        ):
            # Numeric before bool: validation rules routinely
            # mention bool only to exclude it ("an int or float
            # (not a bool)").
            record[name] = 0
        elif "bool" in rule and "not a bool" not in rule:
            record[name] = True
        else:
            record[name] = "probe"
    return record or None


def _public_view_template(
    sources: list[tuple[str, str]],
) -> dict[str, Any] | None:
    """The pinned public-view shape as a template: field names
    and types from the spec's Public view table."""
    type_kinds = {
        "int": "int",
        "float": "number",
        "str": "str",
        "string": "str",
        "bool": "bool",
    }
    for _label, text in sources:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if "public view" not in line.lower():
                continue
            template: dict[str, Any] = {}
            for row_line in lines[i + 1 :]:
                if "|" not in row_line:
                    if template:
                        break
                    continue
                cells = _table_cells(row_line)
                if _is_separator_row(cells):
                    continue
                name = cells[0].strip("` ").strip()
                if not name or name.lower() == "field":
                    continue
                if not template and (
                    name.lower() == "route" or " " in name
                ):
                    # Round N (N5): the first table after a
                    # "public view" MENTION is not necessarily
                    # the public-view table -- the fixture spec
                    # carries no public-view field table at all,
                    # and the parser scavenged the ROUTE table,
                    # pinning keys 'route', 'GET /health', ...
                    # as the public-view shape (reference battery
                    # 28/29: P10 failed a contract-correct server
                    # while live P10 passed, because the live
                    # contract HAS a field-headed public-view
                    # table). A non-field first row means this
                    # mention names no table: abandon it.
                    break
                type_text = cells[1].strip().lower() if len(cells) > 1 else ""
                base = type_text.split("|")[0].strip()
                if base in type_kinds:
                    marker: Any = _probe_marker(type_kinds[base])
                elif "float" in type_text and "null" in type_text:
                    marker = _probe_marker("number_or_null")
                else:
                    marker = _probe_marker("any")
                template[name] = marker
            if template:
                return template
    return None


def _aggregate_template(
    sources: list[tuple[str, str]],
) -> dict[str, Any] | None:
    """The pinned aggregate shape: the fenced JSON example that
    follows the spec's aggregate-shape statement."""
    for _label, text in sources:
        idx = text.lower().find("aggregate shape")
        if idx < 0:
            continue
        fence = text.find("```", idx)
        if fence < 0:
            continue
        close = text.find("```", fence + 3)
        if close < 0:
            continue
        block = text[fence + 3 : close]
        template = _template_from_snippet(block)
        if isinstance(template, dict):
            return template
    return None


def _window_template(
    sources: list[tuple[str, str]],
    aggregate: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The window aggregate: the aggregate shape minus/plus the
    fields the spec's own delta sentence names."""
    if aggregate is None:
        return None
    for _label, text in sources:
        lowered = text.lower()
        idx = lowered.find("minus")
        while idx >= 0:
            # Scope to the delta sentence itself: the removals
            # are the names between "minus" and "plus" in THIS
            # sentence -- a wider window sweeps in unrelated
            # backticked fields from the aggregate prose above
            # it (the run-89 audit's false window failures).
            segment = text[idx : idx + 500]
            context = lowered[max(0, idx - 300) : idx + 50]
            if "window" in context and "plus" in segment.lower():
                minus_part, plus_part = segment.split("plus", 1)
                removed = re.findall(r"`([\w-]+)`", minus_part)
                added: dict[str, Any] = {}
                for name, hint in re.findall(
                    r"[`\"]*([\w-]+)[`\"]*\s*\((?:a|an)\s+([\w ]+)\)",
                    plus_part[:250],
                ):
                    if "int" in hint:
                        added[name] = _probe_marker("int")
                    elif "float" in hint:
                        added[name] = _probe_marker("number")
                    else:
                        added[name] = _probe_marker("any")
                if removed or added:
                    template = {
                        k: v for k, v in aggregate.items() if k not in removed
                    }
                    template.update(added)
                    return template
            idx = lowered.find("minus", idx + 1)
    return None


_ROUTE_RE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+`?(/[\w./{}<>~-]*)`?"
)
_NUMERIC_PARAM_NAMES = {
    "id", "start", "n", "seq", "index", "offset", "page", "count",
    "limit", "window", "ts",
}


def _parse_routes(
    sources: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Route declarations from spec text: method, path template,
    pinned success status, response template or shape reference,
    pinned error statuses -- all from the declaration line
    itself (a route table row, or a method+path line)."""
    routes: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for label, text in sources:
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _ROUTE_RE.search(line)
            if not match:
                continue
            method = match.group(1)
            path = match.group(2).rstrip("`|,")
            key = (method, path)
            if key in seen:
                continue
            seen.add(key)
            rest = line[match.end() :]
            status_match = re.search(r"\b([1-5]\d\d)\b", rest)
            success = int(status_match.group(1)) if status_match else None
            errors = [
                int(s)
                for s in re.findall(r"\b([45]\d\d)\b", rest)
                if success is None or int(s) != success
            ]
            template = None
            span = _first_json_span(line)
            if span is not None:
                template = _template_from_snippet(span)
            low = line.lower()
            shape = None
            wrap_key = None
            if template is None and span is not None:
                wrapped = re.search(
                    r'"(\w+)":\s*\[\s*public views?\s*\]', span
                )
                if wrapped:
                    shape = "public_view_list"
                    wrap_key = wrapped.group(1)
            if template is None and shape is None:
                if "public view" in low:
                    shape = "public_view"
                elif "aggregate" in low:
                    shape = "aggregate"
            routes.append(
                {
                    "method": method,
                    "path": path,
                    "success": success,
                    "errors": errors,
                    "template": template,
                    "shape": shape,
                    "wrap_key": wrap_key,
                    "source": f"{label}:{lineno}",
                    "line": line.strip(),
                }
            )
    return routes


def _route_envelope(
    sources: list[tuple[str, str]], route: dict[str, Any]
) -> dict[str, Any] | None:
    """The request-body envelope a spec pins for a route:
    a ``takes`` statement with a body template. Returns
    {"key": ..., "inner": "record"|"text"} or {"bare": True}
    when a template exists without an envelope key, else None."""
    path_re = re.compile(re.escape(route["path"]) + r"(?![\w/-])")
    for _label, text in sources:
        for line in text.splitlines():
            if not path_re.search(line) or "takes" not in line.lower():
                continue
            span = _first_json_span(line)
            if span is None:
                continue
            template = _template_from_snippet(span)
            if not isinstance(template, dict):
                continue
            for key, value in template.items():
                if isinstance(value, dict) and _PROBE_MARKER_KEY in value:
                    kind = value[_PROBE_MARKER_KEY]
                    if kind in ("record", "text"):
                        return {"key": key, "inner": kind}
            return {"bare": True}
    # Round M (M3): line-wrapped contracts split the route
    # mention itself across lines ("`POST\n/ingest/text` takes
    # ..."), which breaks the per-line backtick pairing above:
    # the live /ingest/text envelope read as None, P10 sent a
    # bare record, and every contract-correct server 400s it
    # (probe/scorer agreement 1/4 across Rounds J-L). Retry
    # against whitespace-normalized text, where the wrapped
    # mention is one line again.
    for _label, text in sources:
        flat = re.sub(r"\s+", " ", text)
        for match in re.finditer(
            re.escape(route["path"]) + r"(?![\w/-])"
            r".{0,40}?takes\s*`(\{[^`]*\})`",
            flat,
        ):
            template = _template_from_snippet(match.group(1))
            if not isinstance(template, dict):
                continue
            for key, value in template.items():
                if isinstance(value, dict) and _PROBE_MARKER_KEY in value:
                    kind = value[_PROBE_MARKER_KEY]
                    if kind in ("record", "text"):
                        return {"key": key, "inner": kind}
            return {"bare": True}
    return None


def _global_error_statements(
    sources: list[tuple[str, str]],
) -> dict[str, Any]:
    """Spec-wide pinned error behavior: unknown-route and
    wrong-method bodies, the request-body cap, the unparseable-
    body status. Each expectation is the spec's own line."""
    found: dict[str, Any] = {}
    for _label, text in sources:
        for line in text.splitlines():
            low = line.lower()
            if "unknown route" in low and "unknown" not in found:
                # Slice from the phrase: one spec line can carry
                # several error statements (unknown-route and
                # wrong-method share a line in real contracts),
                # and each owns the status/body that follow it.
                tail = line[low.find("unknown route") :]
                status = re.search(r"\b([1-5]\d\d)\b", tail)
                span = _first_json_span(tail)
                found["unknown"] = {
                    "status": int(status.group(1)) if status else 404,
                    "template": (
                        _template_from_snippet(span) if span else None
                    ),
                }
            if (
                "wrong method" in low or "method not allowed" in low
            ) and "wrong_method" not in found:
                at = low.find("wrong method")
                if at < 0:
                    at = low.find("method not allowed")
                tail = line[at:]
                status = re.search(r"\b([1-5]\d\d)\b", tail)
                span = _first_json_span(tail)
                if status:
                    found["wrong_method"] = {
                        "status": int(status.group(1)),
                        "template": (
                            _template_from_snippet(span) if span else None
                        ),
                    }
            if "unparseable" in low and "unparseable" not in found:
                tail = line[low.find("unparseable") :]
                status = re.search(r"\b([1-5]\d\d)\b", tail)
                found["unparseable"] = (
                    int(status.group(1)) if status else 400
                )
        cap = re.search(r"capped at ([\d,]+) bytes", text)
        if cap and "body_cap" not in found:
            after = text[cap.start() : cap.start() + 300]
            status = re.search(r"\b(413)\b", after)
            found["body_cap"] = {
                "bytes": int(cap.group(1).replace(",", "")),
                "status": int(status.group(1)) if status else 413,
            }
    return found


def _route_error_template(
    sources: list[tuple[str, str]], route: dict[str, Any]
) -> Any | None:
    """A pinned error body for one route: a ``carries``
    statement naming the route ("A `400` from `POST /x` carries
    `{...}`")."""
    path_re = re.compile(re.escape(route["path"]) + r"(?![\w/-])")
    for _label, text in sources:
        for line in text.splitlines():
            if "carries" not in line.lower():
                continue
            if not path_re.search(line):
                continue
            # Slice from "carries": a takes template for the same
            # route can share the line, earlier.
            span = _first_json_span(line[line.lower().find("carries") :])
            if span is not None:
                return _template_from_snippet(span)
    return None


def _compile_probes(
    sources: list[tuple[str, str]],
    clauses: list[dict[str, str]],
) -> dict[str, Any]:
    """Compile spec text into an executable probe plan.

    Returns {"probes": [...], "record": {...}|None, "skipped":
    [...]}. Each probe: id, clause id (when its declaration line
    is one of the extracted clauses), kind, method, concrete
    path, body ({"kind": "json", "data": ...} | {"kind": "raw",
    "data": str} | None), expect_status, response template,
    expect_values (machinery-known response values, e.g. the
    accepted count of a text ingest the machinery composed).
    Probes are ordered so state-free reads run against the
    fresh store before the writes that change it.
    """
    routes = _parse_routes(sources)
    schema = _record_schema(sources)
    record = _synthesize_record(schema, sources) if schema else None
    view_template = _public_view_template(sources)
    aggregate = _aggregate_template(sources)
    window = _window_template(sources, aggregate)
    globals_ = _global_error_statements(sources)
    full_text = "\n".join(text for _label, text in sources)

    def clause_for(route: dict[str, Any]) -> str | None:
        needle = f"{route['method']} {route['path']}"
        for clause in clauses:
            if needle in clause["text"] or route["path"] in clause["text"]:
                return clause["id"]
        return None

    def resolve_template(route: dict[str, Any]) -> Any | None:
        if route["template"] is not None:
            return route["template"]
        if route["shape"] == "public_view":
            return view_template
        if route["shape"] == "public_view_list":
            if view_template is None or not route.get("wrap_key"):
                return None
            return {route["wrap_key"]: [view_template]}
        if route["shape"] == "aggregate":
            if "<" in route["path"] and window is not None:
                return window
            return aggregate
        return None

    probes: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    # H4-A: get-one probes (a route parameter named id) are
    # deferred until after the POST success probes and seeded
    # with a battery-created record's id (see the runner's
    # seeded_id handling); pinning the success status for the
    # placeholder id on a fresh, empty store is unsatisfiable
    # for prefixed ids (ob-%06d). Aggregate param routes (the
    # window shape) keep their fresh-store placeholder pin.
    deferred_seeded: list[dict[str, Any]] = []
    deferred_actions: list[dict[str, Any]] = []

    def add(probe: dict[str, Any]) -> None:
        probe["id"] = f"P{len(probes) + 1}"
        probes.append(probe)

    def concrete_path(route: dict[str, Any], bad: bool = False) -> str:
        def _sub(match: re.Match) -> str:
            name = match.group(1).strip().lower()
            if bad:
                return "abc"
            return "0" if name in _NUMERIC_PARAM_NAMES else "0"

        return re.sub(r"<([\w-]+)>", _sub, route["path"])

    def query_param(route: dict[str, Any]) -> str | None:
        # Round M (M2): whitespace-tolerant -- the live contract
        # phrases the stats parameter across a line break
        # ("query\nparameter,"), which Round L's literal-space
        # pattern could never match, so the stats-query probes
        # were generated 0/4 live while the fixture test passed.
        pattern = re.compile(
            re.escape(route["path"])
            + r".{0,60}?query\s+parameter,?\s*`(\w+)`",
            re.DOTALL,
        )
        match = pattern.search(full_text)
        return match.group(1) if match else None

    # 1. GET success probes (fresh store: aggregate literals hold).
    for route in routes:
        if route["method"] != "GET" or route["success"] is None:
            continue
        _get_probe = {
            "clause": clause_for(route),
            "kind": "route_success",
            "method": "GET",
            "path": concrete_path(route),
            "body": None,
            "expect_status": route["success"],
            "template": resolve_template(route),
            "expect_values": None,
        }
        _param_names = [
            n.strip().lower()
            for n in re.findall(r"<([\w-]+)>", route["path"])
        ]
        if (
            route["shape"] != "aggregate"
            and any(
                n == "id" or n.endswith("_id")
                for n in _param_names
            )
        ):
            _get_probe["seeded_id"] = True
            _get_probe["seeded_path"] = route["path"]
            _get_probe["seeded_fallback_status"] = (
                route["errors"][0] if route["errors"]
                else route["success"]
            )
            deferred_seeded.append(_get_probe)
        else:
            add(_get_probe)
        param = query_param(route)
        if param:
            value = "10" if param in _NUMERIC_PARAM_NAMES else "probe"
            add(
                {
                    "clause": clause_for(route),
                    "kind": "query_success",
                    "method": "GET",
                    "path": f"{concrete_path(route)}?{param}={value}",
                    "body": None,
                    "expect_status": route["success"],
                    "template": resolve_template(route),
                    "expect_values": None,
                }
            )
            if param in _NUMERIC_PARAM_NAMES and route["errors"]:
                add(
                    {
                        "clause": clause_for(route),
                        "kind": "query_invalid",
                        "method": "GET",
                        "path": f"{concrete_path(route)}?{param}=abc",
                        "body": None,
                        "expect_status": route["errors"][0],
                        "template": None,
                        "expect_values": None,
                    }
                )
        if "<" in route["path"] and route["errors"]:
            add(
                {
                    "clause": clause_for(route),
                    "kind": "param_invalid",
                    "method": "GET",
                    "path": concrete_path(route, bad=True),
                    "body": None,
                    "expect_status": route["errors"][0],
                    "template": None,
                    "expect_values": None,
                }
            )

    # 2. POST success probes (need a synthesized valid record).
    post_routes = [r for r in routes if r["method"] == "POST"]
    for route in post_routes:
        if route["success"] is None:
            continue
        if "<" in route["path"]:
            # H4-R5-2: a POST action route (POST /x/<id>/align) is
            # seeded exactly as H4-A seeds get-one: it runs after
            # the POST success probes, against a battery-created
            # id, and pins the read-only gain field's incremented
            # value when the change text names one. With no seed
            # the runner falls back to the not-found status.
            _action_values: dict[str, Any] | None = None
            for _entry in schema or []:
                if _entry.get("change") and "initial" in _entry:
                    _action_values = {
                        _entry["name"]: _entry["initial"] + 1}
                    break
            _action_probe = {
                "clause": clause_for(route),
                "kind": "route_success",
                "method": "POST",
                "path": concrete_path(route),
                "body": None,
                "expect_status": route["success"],
                "template": None,
                "expect_values": _action_values,
            }
            _action_probe["seeded_id"] = True
            _action_probe["seeded_path"] = route["path"]
            _action_probe["seeded_fallback_status"] = (
                route["errors"][0] if route["errors"]
                else route["success"]
            )
            deferred_actions.append(_action_probe)
            continue
        envelope = _route_envelope(sources, route)
        body: dict[str, Any] | None = None
        expect_values: dict[str, Any] | None = None
        if envelope and envelope.get("inner") == "text":
            if record is None:
                skipped.append(
                    {
                        "kind": "route_success",
                        "route": f"POST {route['path']}",
                        "reason": "no record could be synthesized "
                        "from the spec's field table",
                    }
                )
                continue
            ndjson = "\n".join(
                [
                    json.dumps(record),
                    "this line is not json",
                    json.dumps({}),
                ]
            )
            body = {"kind": "json", "data": {envelope["key"]: ndjson}}
            expect_values = {"accepted": 1, "rejected_lines": [2, 3]}
        elif envelope and envelope.get("inner") == "record":
            if record is None:
                skipped.append(
                    {
                        "kind": "route_success",
                        "route": f"POST {route['path']}",
                        "reason": "no record could be synthesized "
                        "from the spec's field table",
                    }
                )
                continue
            body = {"kind": "json", "data": {envelope["key"]: record}}
        elif record is not None:
            body = {"kind": "json", "data": record}
        else:
            skipped.append(
                {
                    "kind": "route_success",
                    "route": f"POST {route['path']}",
                    "reason": "no record could be synthesized "
                    "from the spec's field table",
                }
            )
            continue
        template = resolve_template(route)
        values = dict(expect_values) if expect_values else None
        if (
            route["shape"] == "public_view"
            and record is not None
            and not (envelope and envelope.get("inner") == "text")
        ):
            # The machinery knows the record it sent; the pinned
            # public view must echo its fields.
            values = values or {}
            for key, sent in record.items():
                values.setdefault(key, sent)
        add(
            {
                "clause": clause_for(route),
                "kind": "route_success",
                "method": "POST",
                "path": concrete_path(route),
                "body": body,
                "expect_status": route["success"],
                "template": template,
                "expect_values": values,
            }
        )
        # H4-R5-2: one change-variant create probe -- the same
        # create route with the CHANGE_REQUEST gain fields sent
        # and their computed/default shape pinned as expected
        # values. Only for plain (non-envelope) create routes
        # whose schema carries change fields.
        if not envelope:
            _variant = _synthesize_change_record(
                schema, record) if schema else None
            if _variant is not None:
                _vrec, _vvals = _variant
                add(
                    {
                        "clause": clause_for(route),
                        "kind": "route_success",
                        "method": "POST",
                        "path": concrete_path(route),
                        "body": {"kind": "json", "data": _vrec},
                        "expect_status": route["success"],
                        "template": template,
                        "expect_values": _vvals,
                        "change_variant": True,
                    }
                )

    # 2b. H4-A seeded get-one probes: run after the POST success
    # probes have created a record whose id the runner seeds in.
    for _seeded_probe in deferred_seeded:
        add(_seeded_probe)
    for _action_probe in deferred_actions:
        add(_action_probe)

    # 3. POST error probes: unparseable body, missing envelope,
    # invalid record -- the wire shapes self-written tests invent.
    for route in post_routes:
        error_status = route["errors"][0] if route["errors"] else 400
        if "unparseable" in globals_:
            add(
                {
                    "clause": clause_for(route),
                    "kind": "bad_json",
                    "method": "POST",
                    "path": concrete_path(route),
                    "body": {"kind": "raw", "data": "{not json"},
                    "expect_status": globals_["unparseable"],
                    "template": None,
                    "expect_values": None,
                }
            )
        envelope = _route_envelope(sources, route)
        if envelope and envelope.get("inner") == "record":
            add(
                {
                    "clause": clause_for(route),
                    "kind": "envelope_missing",
                    "method": "POST",
                    "path": concrete_path(route),
                    "body": {"kind": "json", "data": {}},
                    "expect_status": error_status,
                    "template": None,
                    "expect_values": None,
                }
            )
            add(
                {
                    "clause": clause_for(route),
                    "kind": "invalid_record",
                    "method": "POST",
                    "path": concrete_path(route),
                    "body": {
                        "kind": "json",
                        "data": {envelope["key"]: {}},
                    },
                    "expect_status": error_status,
                    "template": _route_error_template(sources, route),
                    "expect_values": None,
                }
            )

    # 4. Global error probes: unknown route, wrong method.
    if "unknown" in globals_:
        add(
            {
                "clause": None,
                "kind": "unknown_route",
                "method": "GET",
                "path": _PROBE_UNKNOWN_PATH,
                "body": None,
                "expect_status": globals_["unknown"]["status"],
                "template": globals_["unknown"]["template"],
                "expect_values": None,
            }
        )
    if "wrong_method" in globals_:
        by_path: dict[str, set[str]] = {}
        for route in routes:
            by_path.setdefault(route["path"], set()).add(route["method"])
        for path, allowed in by_path.items():
            if allowed == {"GET"}:
                probe_method = "POST"
            elif allowed == {"POST"}:
                probe_method = "GET"
            elif "DELETE" not in allowed:
                probe_method = "DELETE"
            else:
                continue
            add(
                {
                    "clause": None,
                    "kind": "wrong_method",
                    "method": probe_method,
                    "path": re.sub(r"<([\w-]+)>", "0", path),
                    "body": None,
                    "expect_status": globals_["wrong_method"]["status"],
                    "template": globals_["wrong_method"]["template"],
                    "expect_values": None,
                }
            )

    # 4b. Round L (L1): the closed method set. The contract pins
    # "a known path with the wrong method -> 405" as a closed
    # statement, but the swap probes above only ever send GET or
    # POST. A tree with no do_DELETE/do_PUT falls through to the
    # stdlib 501 page on those verbs, and the scorer tests exactly
    # that (Round K report section 4: fails 4/4 while P15-P22 read
    # 8/8). Probe a non-GET/POST verb on a known path (DELETE on
    # the first path that does not allow it, PUT on the aggregate
    # path when one is pinned), and a non-GET/POST verb on the
    # unknown path (404, not 405).
    if "wrong_method" in globals_:
        existing = {(pr["method"], pr["path"]) for pr in probes}
        by_path_l: dict[str, set[str]] = {}
        for route in routes:
            by_path_l.setdefault(route["path"], set()).add(route["method"])
        delete_path = None
        for path, allowed in by_path_l.items():
            if "DELETE" not in allowed:
                delete_path = re.sub(r"<([\w-]+)>", "0", path)
                break
        if delete_path and ("DELETE", delete_path) not in existing:
            add(
                {
                    "clause": None,
                    "kind": "wrong_method_closed_set",
                    "method": "DELETE",
                    "path": delete_path,
                    "body": None,
                    "expect_status": globals_["wrong_method"]["status"],
                    "template": globals_["wrong_method"]["template"],
                    "expect_values": None,
                }
            )
        put_route = next(
            (r for r in routes if r["shape"] == "aggregate"), None)
        put_path = None
        if put_route is not None and "PUT" not in by_path_l.get(
                put_route["path"], set()):
            put_path = re.sub(r"<([\w-]+)>", "0", put_route["path"])
        else:
            for path, allowed in by_path_l.items():
                cand = re.sub(r"<([\w-]+)>", "0", path)
                if "PUT" not in allowed and cand != delete_path:
                    put_path = cand
                    break
        if put_path and ("PUT", put_path) not in existing:
            add(
                {
                    "clause": None,
                    "kind": "wrong_method_closed_set",
                    "method": "PUT",
                    "path": put_path,
                    "body": None,
                    "expect_status": globals_["wrong_method"]["status"],
                    "template": globals_["wrong_method"]["template"],
                    "expect_values": None,
                }
            )
    if "unknown" in globals_:
        existing = {(pr["method"], pr["path"]) for pr in probes}
        if ("DELETE", _PROBE_UNKNOWN_PATH) not in existing:
            add(
                {
                    "clause": None,
                    "kind": "unknown_route_closed_set",
                    "method": "DELETE",
                    "path": _PROBE_UNKNOWN_PATH,
                    "body": None,
                    "expect_status": globals_["unknown"]["status"],
                    "template": globals_["unknown"]["template"],
                    "expect_values": None,
                }
            )

    # 5. Oversized body against the pinned cap.
    if "body_cap" in globals_ and post_routes:
        cap = globals_["body_cap"]["bytes"]
        add(
            {
                "clause": None,
                "kind": "oversized_body",
                "method": "POST",
                "path": concrete_path(post_routes[0]),
                "body": {
                    "kind": "raw",
                    "data": '{"pad": "' + "x" * (cap + 64) + '"}',
                },
                "expect_status": globals_["body_cap"]["status"],
                "template": None,
                "expect_values": None,
            }
        )

    # 6. Round L (L1): the aggregate query parameter over HTTP.
    # The contract pins GET /stats accepting one query parameter
    # (`source`); any other parameter is ignored. The section-1
    # query probe reads a fresh store and cannot see a handler
    # that drops the query string (Round K section 5: the scorer
    # failed 2/4 while P2 read 4/4). These probes run last, after
    # the POST success probes have ingested a known number of
    # copies of the synthesized record, so the filtered aggregate
    # has pinned values: the filter value selects exactly those
    # records, and an unknown parameter is ignored (unfiltered).
    if record is not None:
        ingested = sum(
            1 for pr in probes
            if pr["kind"] == "route_success" and pr["method"] == "POST"
        )
        if ingested:
            for route in routes:
                if route["method"] != "GET" or route["shape"] != "aggregate":
                    continue
                param = query_param(route)
                if not param or param not in record:
                    continue
                base = concrete_path(route)
                add(
                    {
                        "clause": clause_for(route),
                        "kind": "query_filter",
                        # Round N (N5): shape-only template -- see
                        # _shape_only_template.
                        "method": "GET",
                        "path": f"{base}?{param}={record[param]}",
                        "body": None,
                        "expect_status": route["success"],
                        "template": _shape_only_template(
                            resolve_template(route)),
                        "expect_values": {
                            "count": ingested, param: record[param]},
                    }
                )
                add(
                    {
                        "clause": clause_for(route),
                        "kind": "query_unknown_ignored",
                        # Round N (N5): shape-only template.
                        "method": "GET",
                        "path": f"{base}?__contract_probe_unknown_param__=1",
                        "body": None,
                        "expect_status": route["success"],
                        "template": _shape_only_template(
                            resolve_template(route)),
                        "expect_values": {"count": ingested, param: None},
                    }
                )
                break

    return {"probes": probes, "record": record, "skipped": skipped}


def _shape_only_template(template: Any, _nested: bool = False) -> Any:
    """Round N (N5): a shape-only copy of a response template --
    every literal scalar becomes a type marker, key sets and
    structure are kept. The aggregate example in the contract is
    an EMPTY-store example (count 0, by_level zeros, first_ts
    null); its literals are state-dependent values, valid only
    on the fresh store the section-1 probes run against. The
    section-6 query probes run AFTER the POST probes have
    ingested, so pinning those literals there made P28/P29 fail
    every surviving run of rotation 118-121 in inconsistent
    directions (pinned count 0 in runs 118/120, 2 in run 119)
    while the scorer's stats test passed the same tree. The
    value pin for those probes is expect_values (machinery-known
    ingested counts); the template pins shape only."""
    if template is None:
        # Round N+1 (N+1.5): a NESTED null is a state-dependent
        # literal (the empty-store example pins first_ts/last_ts
        # null; after ingests the same fields carry event times --
        # run 123's P28/P29 failed on exactly this: pinned None vs
        # actual 0.0, while the scorer's stats test passed). Nested
        # nulls become the "any" marker; only a whole-template None
        # (no template at all) stays None.
        return _probe_marker("any") if _nested else None
    if isinstance(template, dict):
        if _PROBE_MARKER_KEY in template:
            return template
        return {k: _shape_only_template(v, True) for k, v in template.items()}
    if isinstance(template, list):
        return [_shape_only_template(v, True) for v in template]
    if isinstance(template, bool):
        return _probe_marker("bool")
    if isinstance(template, int):
        return _probe_marker("int")
    if isinstance(template, float):
        return _probe_marker("number")
    if isinstance(template, str):
        return _probe_marker("str")
    return _probe_marker("any")


# Round N (N1): probe kinds whose pins are NOT yet reconciled
# against the scorer. They execute and are reported, but are
# excluded from the arming threshold's wire total -- machinery
# acts on settled measurements and merely records unsettled
# ones. A kind leaves this set only after a rotation in which
# its probe/scorer agreement is >=3/4 (the promotion is a dated
# edit here, never an inference). N5's reference-battery output
# (2026-12-25) reconciled the PIN DERIVATION for these two kinds
# (shape-only template; expect_values is the value pin), but
# under the N1 rule they stay unreconciled until a live rotation
# prices their agreement -- so rotation 122-125 runs with them
# excluded from arming.
UNRECONCILED_PROBE_KINDS = frozenset(
    {"query_filter", "query_unknown_ignored"})

# Round N+4 (N+4.3): the wrong-method / unknown-route probe
# kinds. All of them pin ONE scorer test
# (test_unknown_route_and_wrong_method); for arming accounting
# they count as that single failing test, not per-probe.
WRONG_METHOD_ARMING_KINDS = frozenset(
    {"wrong_method", "wrong_method_closed_set",
     "unknown_route", "unknown_route_closed_set"})

# Round N+1 (N+1.5) DETERMINISTIC ADJUDICATION, 2026-12-25 (CPU,
# before rotation 126-129): the expected post-ingest stats
# semantics were derived from the contract fixture and the
# scorer's stats test (first_ts/last_ts are EVENT times of the
# ingested records; count is the machinery-known ingested count).
# The pin was wrong, not the servers: _shape_only_template kept
# nested null literals, so P28/P29 pinned first_ts/last_ts=None
# (the empty-store example) against a post-ingest state -- run
# 123 detail verbatim: "body.first_ts: 0.0 != pinned None" while
# its scorer stats test passed. The pin is rewritten above
# (nested null -> "any" marker; expect_values remains the value
# pin). Live probe/scorer agreement in rotation 122-125 was 2/4
# (probe fail in all four; scorer stats pass in 123/125, fail in
# 122/124 on independent server defects), below the N1 >=3/4
# promotion bar, so the kinds are FORMALLY RETIRED from arming:
# they stay in UNRECONCILED_PROBE_KINDS by dated decision here,
# execute and are reported every run, and may re-enter the core
# only by a new dated adjudication after a rotation prices their
# agreement at >=3/4 with the fixed pin.
PROBE_KIND_ADJUDICATION_NPLUS1 = {
    "date": "2026-12-25",
    "kinds": ["query_filter", "query_unknown_ignored"],
    "pin_rewritten": "nested null in shape-only template -> any marker",
    "live_agreement_rotation_122_125": "2/4",
    "decision": "formally retired from arming; execute + report only",
}


def _split_write_payload(content: str) -> tuple[str, str]:
    """Round N (N3): split a write_file payload at a line
    boundary into two near-equal halves. The first half is
    emitted as the write_file; the second is appended with an
    edit_file anchored on the first half's last line. Splitting
    at a line boundary keeps both halves valid text."""
    lines = content.splitlines(keepends=True)
    if len(lines) <= 1:
        mid = max(1, len(content) // 2)
        return content[:mid], content[mid:]
    total = sum(len(line) for line in lines)
    acc = 0
    cut = 1
    for i, line in enumerate(lines[:-1], start=1):
        acc += len(line)
        cut = i
        if acc >= total / 2:
            break
    return "".join(lines[:cut]), "".join(lines[cut:])


def _probe_coverage_gaps(
    sources: list[tuple[str, str]],
    plan: dict[str, Any],
) -> list[str]:
    """Round M (M2): the contract-named probe kinds a compiled
    battery is missing. A battery missing a contract-named kind
    is a named preflight failure, not a silent 26-instead-of-28
    (Round L: the stats-query closure never existed live while
    the fixture test asserting it passed)."""
    kinds = {p.get("kind") for p in plan.get("probes") or []}
    missing: list[str] = []
    globals_ = _global_error_statements(sources)
    if "wrong_method" in globals_ and \
            "wrong_method_closed_set" not in kinds:
        missing.append("wrong_method_closed_set")
    if "unknown" in globals_ and \
            "unknown_route_closed_set" not in kinds:
        missing.append("unknown_route_closed_set")
    full_text = "\n".join(text for _label, text in sources)
    for route in _parse_routes(sources):
        if route["method"] != "GET" or route["shape"] != "aggregate":
            continue
        pattern = re.compile(
            re.escape(route["path"])
            + r".{0,60}?query\s+parameter,?\s*`(\w+)`",
            re.DOTALL,
        )
        if not pattern.search(full_text):
            continue
        for kind in ("query_filter", "query_unknown_ignored"):
            if kind not in kinds:
                missing.append(kind)
        break
    return missing


# The standalone probe runner: executed in a subprocess with the
# worktree on sys.path. It imports ONLY the implementation under
# test (never the harness package), constructs it through the
# pinned construction, and executes the compiled probes over real
# HTTP. Its template matcher mirrors _template_mismatches over
# the serialized template form -- the two must agree, and the
# mechanics tests exercise this source directly.
_PROBE_RUNNER_SOURCE = '''\
import http.client
import importlib
import re
import inspect
import json
import sys
import tempfile
import threading
import traceback


def _short(value):
    if isinstance(value, str):
        text = repr(value)
    else:
        text = json.dumps(value, default=str)
    return text[:80]


def _mismatches(template, actual, path="body"):
    out = []
    if isinstance(template, dict) and "$probe" in template:
        kind = template["$probe"]
        if kind == "int":
            if not (isinstance(actual, int) and not isinstance(actual, bool)):
                out.append(f"{path}: expected an integer, got {_short(actual)}")
        elif kind == "number":
            if not (isinstance(actual, (int, float)) and not isinstance(actual, bool)):
                out.append(f"{path}: expected a number, got {_short(actual)}")
        elif kind == "number_or_null":
            if actual is not None and not (
                isinstance(actual, (int, float)) and not isinstance(actual, bool)
            ):
                out.append(f"{path}: expected a number or null, got {_short(actual)}")
        elif kind == "str":
            if not isinstance(actual, str):
                out.append(f"{path}: expected a string, got {_short(actual)}")
        elif kind == "bool":
            if not isinstance(actual, bool):
                out.append(f"{path}: expected a boolean, got {_short(actual)}")
        return out
    if isinstance(template, dict):
        if not isinstance(actual, dict):
            return [f"{path}: expected a JSON object, got {_short(actual)}"]
        for key in template:
            if key not in actual:
                out.append(f"{path}: missing pinned key {key!r}")
        for key in actual:
            if key not in template:
                out.append(f"{path}: key {key!r} is not in the pinned shape")
        for key, sub in template.items():
            if key in actual:
                out.extend(_mismatches(sub, actual[key], f"{path}.{key}"))
        return out
    if isinstance(template, list):
        if not isinstance(actual, list):
            return [f"{path}: expected a JSON array, got {_short(actual)}"]
        if template and actual:
            for i, item in enumerate(actual[:8]):
                out.extend(_mismatches(template[0], item, f"{path}[{i}]")[:2])
        return out
    if isinstance(template, bool) or isinstance(actual, bool):
        if template is not actual:
            out.append(f"{path}: {_short(actual)} != pinned {template!r}")
    elif template != actual:
        out.append(f"{path}: {_short(actual)} != pinned {template!r}")
    return out


def main():
    with open(sys.argv[1], encoding="utf-8") as handle:
        cfg = json.load(handle)
    out = {"construction": None, "results": []}
    sys.path.insert(0, cfg["worktree"])
    server = None
    try:
        store_mod = importlib.import_module(cfg["store_module"])
        store_cls = getattr(store_mod, cfg["store_class"])
        tmp = tempfile.mkdtemp(prefix="probe-store-")
        store_path = tmp + "/store.json"
        # Round H (G5): strict pinned construction -- a TypeError
        # is a named construction failure, never retried without
        # the pinned path argument.
        store = store_cls(store_path)
        server_mod = importlib.import_module(cfg["server_module"])
        factory = getattr(server_mod, cfg["factory"])
        params = inspect.signature(factory).parameters
        if "host" in params or "port" in params:
            server = factory(store, host="127.0.0.1", port=0)
        elif len(params) >= 3:
            server = factory(store, "127.0.0.1", 0)
        else:
            server = factory(store)
        # Round K (K2): probe the FULL pinned surface the scorer
        # uses (serve_forever + server_address + shutdown), not
        # serve_forever alone -- run 107's wrapper carried
        # serve_forever, lacked server_address, and zeroed the
        # server half 0/8 with the gap carried as mismatch: null.
        missing = [attr for attr in
                   ("serve_forever", "server_address", "shutdown")
                   if not hasattr(server, attr)]
        if missing:
            out["construction"] = {
                "ok": False,
                "error": ("the pinned factory's result is missing "
                          "pinned surface attribute(s): "
                          + ", ".join(missing)),
                "missing_surface": missing,
            }
            print(json.dumps(out))
            return
        port = server.server_address[1]
        # Round N (N4): the server thread's exception is captured,
        # not lost -- run 121's server accepted construction and
        # dropped every connection, and no record anywhere held
        # the server-side error.
        thread_errors = []
        # Round N+2 (N+2.1): handler exceptions never reach
        # serve_forever -- ThreadingHTTPServer routes them to
        # Server.handle_error(). Capture at that seam, with a
        # threading.excepthook backstop, so a handler that kills
        # every connection (run 126: log_message calling a
        # nonexistent log_info) is NAMED, not a bare disconnect.
        handler_errors = []

        def _capture(request, client_address):
            try:
                handler_errors.append(traceback.format_exc()[:4000])
            except Exception:
                pass

        def _thread_hook(args):
            try:
                handler_errors.append(
                    "".join(traceback.format_exception(
                        args.exc_type, args.exc_value,
                        args.exc_traceback))[:4000])
            except Exception:
                pass

        threading.excepthook = _thread_hook
        try:
            server.handle_error = _capture
        except Exception:
            pass

        def _serve():
            try:
                server.serve_forever()
            except Exception:
                thread_errors.append(traceback.format_exc()[:4000])

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        # Round N (N4): construction must answer ONE real request
        # before the battery runs. A construction that cannot
        # answer GET /health is a named construction failure at
        # turn ~0, not a 0/29 battery discovered at turn 19.
        health_error = None
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", port, timeout=10)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
        except Exception as exc:
            health_error = f"{type(exc).__name__}: {exc}"[:300]
        if health_error is not None:
            import time as _time
            for _ in range(10):
                if thread_errors or handler_errors:
                    break
                _time.sleep(0.1)
            captured = handler_errors or thread_errors
            out["construction"] = {
                "ok": False,
                "failure": "construction_health_check",
                "error": (
                    "construction health check failed: GET /health "
                    f"-> {health_error}"),
                "server_exception": (
                    captured[0] if captured else None),
                "handler_exceptions": list(handler_errors),
                "handler_exception_count": len(handler_errors),
            }
            print(json.dumps(out))
            return
        out["construction"] = {
            "ok": True,
            "server_module": cfg["server_module"],
            "factory": cfg["factory"],
            "store_module": cfg["store_module"],
            "store_class": cfg["store_class"],
            "port": port,
        }
        if handler_errors:
            out["construction"]["server_exception"] = handler_errors[0]
            out["construction"]["handler_exceptions"] = list(
                handler_errors)
            out["construction"]["handler_exception_count"] = len(
                handler_errors)
        if cfg.get("isolate_routes"):
            # Round N+2 (N+2.2 L3): one request per pinned route,
            # sequentially, recording the per-route outcome and
            # any captured handler exception per route.
            route_map = {}
            for probe in cfg["probes"]:
                key = probe["id"]
                try:
                    rbody = None
                    rheaders = {}
                    if probe["body"] is not None:
                        if probe["body"]["kind"] == "json":
                            rbody = json.dumps(
                                probe["body"]["data"]).encode()
                        else:
                            rbody = probe["body"]["data"].encode()
                        rheaders["Content-Type"] = "application/json"
                    before = len(handler_errors)
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=10)
                    conn.request(probe["method"], probe["path"],
                                 body=rbody, headers=rheaders)
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    exc_name = None
                    if len(handler_errors) > before:
                        tail = handler_errors[before].strip().splitlines()
                        exc_name = tail[-1] if tail else None
                    route_map[key] = {
                        "outcome": "ok", "status": resp.status,
                        "path": probe["path"],
                        "exception": exc_name}
                except Exception as exc:
                    route_map[key] = {
                        "outcome": "disconnect",
                        "path": probe["path"],
                        "exception": f"{type(exc).__name__}: {exc}"}
            out["route_map"] = route_map
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            print(json.dumps(out))
            return
    except Exception as exc:
        out["construction"] = {
            "ok": False,
            "failure": ("constructor_mismatch"
                        if isinstance(exc, TypeError)
                        else "construction_error"),
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
        print(json.dumps(out))
        return
    created_id = None
    for probe in cfg["probes"]:
        result = {"id": probe["id"], "outcome": "fail", "detail": ""}
        path = probe["path"]
        expect_status = probe["expect_status"]
        template = probe["template"]
        expect_values = probe["expect_values"]
        if probe.get("seeded_id"):
            if created_id is not None:
                _seeded = probe.get("seeded_path") or path
                path = "/".join(
                    created_id
                    if seg.startswith("<") and seg.endswith(">")
                    else seg
                    for seg in _seeded.split("/"))
            else:
                # No battery-created record to seed from: the
                # placeholder id names nothing on a fresh store,
                # so pin the not-found status instead of 200.
                expect_status = probe.get(
                    "seeded_fallback_status", expect_status)
                template = None
                expect_values = None
        try:
            body = None
            headers = {}
            if probe["body"] is not None:
                if probe["body"]["kind"] == "json":
                    body = json.dumps(probe["body"]["data"]).encode()
                else:
                    body = probe["body"]["data"].encode()
                headers["Content-Type"] = "application/json"
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(probe["method"], path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            status = resp.status
            try:
                parsed = json.loads(raw.decode("utf-8", "replace")) if raw else None
            except ValueError:
                parsed = None
            problems = []
            if status != expect_status:
                problems.append(
                    f"status {status} != pinned {expect_status}"
                )
            if template is not None and parsed is not None:
                problems.extend(_mismatches(template, parsed))
            elif template is not None and parsed is None:
                problems.append(
                    f"body is not JSON: {_short(raw.decode('utf-8', 'replace'))}"
                )
            for key, expected in (
                (expect_values or {}) if status == expect_status else {}
            ).items():
                if key == "rejected_lines":
                    lines = []
                    if isinstance(parsed, dict) and isinstance(parsed.get("rejected"), list):
                        lines = [e.get("line") for e in parsed["rejected"] if isinstance(e, dict)]
                    if lines != expected:
                        problems.append(
                            f"body.rejected lines {lines} != pinned {expected}"
                        )
                elif not isinstance(parsed, dict) or parsed.get(key) != expected:
                    got = parsed.get(key) if isinstance(parsed, dict) else parsed
                    problems.append(
                        f"body.{key}: {_short(got)} != pinned {_short(expected)}"
                    )
            if created_id is None and isinstance(parsed, dict) \
                    and status == probe["expect_status"]:
                cand = parsed.get("id")
                if isinstance(cand, bool) or not isinstance(cand, (str, int)):
                    cand = None
                    for _v in parsed.values():
                        if isinstance(_v, dict) and isinstance(
                                _v.get("id"), (str, int)) and not isinstance(
                                _v.get("id"), bool):
                            cand = _v["id"]
                            break
                if cand is not None:
                    created_id = str(cand)
            if problems:
                result["detail"] = "; ".join(problems)[:400]
            else:
                result["outcome"] = "pass"
                result["detail"] = f"status {status} as pinned"
                if probe["template"] is not None:
                    result["detail"] += "; body matches the pinned shape"
        except Exception as exc:
            result["detail"] = f"probe execution error: {type(exc).__name__}: {exc}"[:300]
        out["results"].append(result)
    try:
        server.shutdown()
        server.server_close()
    except Exception:
        pass
    print(json.dumps(out))


main()
'''

# The standalone store-probe runner: executed in a subprocess with
# the worktree on sys.path. It imports ONLY the implementation
# under test, constructs the store directly (no HTTP) through the
# pinned construction with an injected fake clock, and executes
# the compiled store-semantics battery (Round G, G3). Each check
# is independent: a missing pinned method fails the checks that
# need it and names the method, it does not abort the battery.
_STORE_PROBE_RUNNER_SOURCE = '''\
import importlib
import json
import sys
import tempfile


class _Clock:
    def __init__(self, t=1700000000.0):
        self.t = t

    def __call__(self):
        return self.t


def main():
    with open(sys.argv[1], encoding="utf-8") as handle:
        cfg = json.load(handle)
    plan = cfg["plan"]
    out = {"construction": None, "results": []}
    sys.path.insert(0, cfg["worktree"])
    results = {}

    def record(pid, ok, detail=""):
        results[pid] = {
            "id": pid, "outcome": "pass" if ok else "fail",
            "detail": str(detail)[:300],
        }

    try:
        mod = importlib.import_module(cfg["store_module"])
        cls = getattr(mod, cfg["store_class"])
    except Exception as exc:
        out["construction"] = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
        for probe in plan["probes"]:
            record(probe["id"], False,
                   "store construction failed; see construction error")
        out["results"] = [results[p["id"]] for p in plan["probes"]]
        print(json.dumps(out))
        return
    invalid = getattr(mod, plan.get("invalid_error") or "InvalidRecord", None)
    corrupt = getattr(mod, plan.get("corrupt_error") or "StoreCorruptError", None)
    tmp = tempfile.mkdtemp(prefix="store-probe-")
    clock = _Clock()

    def construct(path, **kw):
        # Round H (G5): construct EXACTLY as the contract pins --
        # now_fn= included. A TypeError from this construction is
        # a named construction failure reported through the
        # construction result; it is NEVER retried without the
        # pinned argument. (The Round G fallback masked run 96's
        # now_fn rename and printed 14/16 over a scorer-zero
        # store.)
        return cls(path, now_fn=clock, **kw)

    def raises(fn, kinds):
        try:
            fn()
        except Exception as exc:
            return any(k is not None and isinstance(exc, k) for k in kinds)
        return False

    base = dict(plan["record"])
    value_field = plan.get("value_field")
    levels = plan.get("levels") or []
    ws = int(plan.get("window_seconds") or 60)

    def rec(ts=None, with_value=False, **over):
        r = dict(base)
        if ts is not None and "ts" in r:
            r["ts"] = ts
        if with_value and value_field:
            r[value_field] = over.pop("value", 1.5)
        r.update(over)
        return r

    store = None
    try:
        store = construct(tmp + "/main.json")
        out["construction"] = {"ok": True,
                               "store_module": cfg["store_module"],
                               "store_class": cfg["store_class"]}
    except Exception as exc:
        mismatch = isinstance(exc, TypeError)
        out["construction"] = {
            "ok": False,
            "failure": ("constructor_mismatch" if mismatch
                        else "construction_error"),
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
        for probe in plan["probes"]:
            record(probe["id"], False,
                   "store construction failed: constructor mismatch "
                   "(pinned construction rejected); see construction "
                   "error" if mismatch else
                   "store construction failed; see construction error")
        out["results"] = [results[p["id"]] for p in plan["probes"]]
        print(json.dumps(out))
        return

    methods = plan.get("methods") or []
    known = [m for m in methods
             if m in ("ingest", "ingest_text", "stats", "window",
                      "windows", "recent")]
    missing = [m for m in known if not hasattr(store, m)]
    record("S1", not missing,
           "missing pinned store methods: " + ", ".join(missing)
           if missing else "pinned method surface complete")

    def need(pid, names):
        absent = [n for n in names if not hasattr(store, n)]
        if absent:
            record(pid, False,
                   "missing pinned store method(s): " + ", ".join(absent))
            return False
        return True

    # S2/S3/S4/S5/S6 share one store, in seq order.
    if need("S2", ["ingest"]):
        try:
            view = store.ingest(rec(ts=120))
            ok = value_field is None or view.get(value_field) is None
            record("S2", ok,
                   f"value-absent ingest stored {value_field}="
                   f"{view.get(value_field)!r}, expected None"
                   if not ok else "value-absent record ingested, value None")
        except Exception as exc:
            record("S2", False,
                   f"value-absent ingest raised {type(exc).__name__}: {exc}")
    if "S3" not in results:
        if need("S3", ["ingest"]):
            try:
                view = store.ingest(rec(ts=121, with_value=True, value=3))
                got = view.get(value_field) if value_field else None
                record("S3", got == 3.0,
                       f"value-present ingest stored {got!r}, expected 3.0")
            except Exception as exc:
                record("S3", False,
                       f"value-present ingest raised {type(exc).__name__}: {exc}")
    if need("S4", ["ingest"]):
        try:
            seqs = [store.ingest(rec(ts=122 + i)).get("seq") for i in range(2)]
            prior = results.get("S2") and store
            ok = seqs[0] is not None and seqs[1] == seqs[0] + 1
            record("S4", bool(ok), f"seqs {seqs} not consecutive/increasing")
        except Exception as exc:
            record("S4", False, f"seq probe raised {type(exc).__name__}: {exc}")
    if need("S5", ["ingest"]):
        try:
            view = store.ingest(rec(ts=130, source="  api  ")) \
                if "source" in base else store.ingest(rec(ts=130))
            got = view.get("source", "api")
            record("S5", got == "api",
                   f"source stored as {got!r}, expected stripped 'api'")
        except Exception as exc:
            record("S5", False,
                   f"source-strip probe raised {type(exc).__name__}: {exc}")
    if need("S6", ["ingest"]):
        try:
            v1 = store.ingest(rec(ts=131))
            t1 = clock.t
            clock.t += 7
            v2 = store.ingest(rec(ts=132))
            ok = v1.get("ingested_at") == t1 and v2.get("ingested_at") == clock.t
            record("S6", bool(ok),
                   f"ingested_at {v1.get('ingested_at')!r}/{v2.get('ingested_at')!r} "
                   f"!= injected clock {t1!r}/{clock.t!r}")
        except Exception as exc:
            record("S6", False,
                   f"clock probe raised {type(exc).__name__}: {exc}")
    # S7 persistence roundtrip on its own store file.
    if need("S7", ["ingest", "stats"]):
        try:
            path = tmp + "/persist.json"
            s1 = construct(path)
            s1.ingest(rec(ts=0, with_value=True))
            s1.ingest(rec(ts=61))
            s2 = construct(path)
            count = s2.stats()["count"]
            view = s2.ingest(rec(ts=62))
            record("S7", count == 2 and view.get("seq") == 3,
                   f"reopened count={count}, next seq={view.get('seq')}, "
                   "expected 2 and 3")
        except Exception as exc:
            record("S7", False,
                   f"persistence probe raised {type(exc).__name__}: {exc}")
    if need("S8", ["ingest", "recent"]):
        try:
            s = construct(tmp + "/recent.json")
            for i in range(3):
                s.ingest(rec(ts=i))
            order = [v["seq"] for v in s.recent()]
            limited = [v["seq"] for v in s.recent(2)]
            bad = raises(lambda: s.recent(0), [invalid])
            record("S8", order == [3, 2, 1] and limited == [3, 2] and bad,
                   f"recent order {order}, recent(2) {limited}, "
                   f"recent(0) rejected={bad}")
        except Exception as exc:
            record("S8", False,
                   f"recent probe raised {type(exc).__name__}: {exc}")
    if need("S9", ["ingest", "stats"]):
        try:
            s = construct(tmp + "/stats.json")
            for i, src in enumerate(["api", "api", "db"]):
                s.ingest(rec(ts=10 + i, source=src))
            total = s.stats()
            filtered = s.stats(source="api")
            zero = s.stats(source="nope")
            bad = raises(lambda: s.stats(source=42), [invalid])
            ok = (total["count"] == 3 and filtered["count"] == 2
                  and zero["count"] == 0 and bad)
            record("S9", bool(ok),
                   f"stats total={total['count']} api={filtered['count']} "
                   f"unknown={zero['count']} non-str rejected={bad}")
        except Exception as exc:
            record("S9", False,
                   f"stats probe raised {type(exc).__name__}: {exc}")
    if need("S10", ["ingest", "stats"]):
        try:
            s = construct(tmp + "/agg.json")
            s.ingest(rec(ts=0, with_value=True, value=1.5))
            s.ingest(rec(ts=1))
            s.ingest(rec(ts=2, with_value=True, value=2.25))
            st = s.stats()
            ok = (st["value_count"] == 2 and st["value_sum"] == 3.75
                  and st["value_min"] == 1.5 and st["value_max"] == 2.25)
            record("S10", bool(ok),
                   f"value aggregates count={st['value_count']} "
                   f"sum={st['value_sum']} min={st['value_min']} "
                   f"max={st['value_max']}, expected 2/3.75/1.5/2.25 "
                   "(nulls skipped)")
        except Exception as exc:
            record("S10", False,
                   f"aggregate probe raised {type(exc).__name__}: {exc}")
    if need("S11", ["ingest", "window"]):
        try:
            s = construct(tmp + "/win.json")
            s.ingest(rec(ts=0, with_value=True, value=1.5))
            s.ingest(rec(ts=ws - 0.1))
            s.ingest(rec(ts=ws))
            w0 = s.window(0)
            unaligned = ws // 2 if ws > 1 else 1
            bad = raises(lambda: s.window(unaligned), [invalid])
            custom = construct(tmp + "/win2.json", window_seconds=300)
            custom.ingest(rec(ts=299))
            cok = custom.window(300 - 300)["window_seconds"] == 300
            ok = w0["count"] == 2 and s.window(ws)["count"] == 1 and bad and cok
            record("S11", bool(ok),
                   f"window(0) count={w0['count']} window({ws}) "
                   f"count={s.window(ws)['count']} unaligned rejected={bad} "
                   f"custom window_seconds ok={cok}")
        except Exception as exc:
            record("S11", False,
                   f"window probe raised {type(exc).__name__}: {exc}")
    if need("S12", ["ingest", "windows"]):
        try:
            s = construct(tmp + "/wins.json")
            for ts in (125, 0, 61):
                s.ingest(rec(ts=ts))
            got = s.windows()
            expect = sorted({float((ts // ws) * ws) for ts in (125, 0, 61)})
            record("S12", got == expect,
                   f"windows() {got} != expected sorted {expect}")
        except Exception as exc:
            record("S12", False,
                   f"windows probe raised {type(exc).__name__}: {exc}")
    if need("S13", ["ingest_text"]):
        try:
            import json as _json
            s = construct(tmp + "/text.json")
            good1 = _json.dumps(rec(ts=0))
            good2 = _json.dumps(rec(ts=70))
            bad_rec = dict(rec(ts=1))
            bad_rec["ts"] = "bad"
            text = "\\n".join([good1, "", "{not json", good2,
                               _json.dumps(bad_rec), "   "])
            outcome = s.ingest_text(text)
            acc = [v["seq"] for v in outcome.accepted]
            rej = outcome.rejected
            ok = (acc == [1, 2] and rej == [
                {"line": 3, "error": "invalid json"},
                {"line": 5, "error": "invalid record"}])
            detail = f"ingest_text accepted seqs {acc}, rejected {rej}"
            if not ok and (
                    not isinstance(rej, list)
                    or not isinstance(outcome.accepted, list)):
                # Round N+2 (N+2.3): name the representation
                # defect in the first failing record -- run 124 /
                # run 127's tuple-vs-list S13 was legible only by
                # a human reading repr punctuation across runs.
                detail += (
                    f"; rejected type={type(rej).__name__} "
                    "(expected list); accepted type="
                    f"{type(outcome.accepted).__name__} "
                    "(expected list)")
            record("S13", bool(ok), detail)
        except Exception as exc:
            record("S13", False,
                   f"ingest_text probe raised {type(exc).__name__}: {exc}")
    # S14 corrupt file.
    try:
        path = tmp + "/corrupt.json"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        ok = raises(lambda: construct(path), [corrupt, Exception])
        named = False
        try:
            construct(path)
        except Exception as exc:
            named = corrupt is not None and isinstance(exc, corrupt)
        record("S14", bool(named),
               "corrupt store file did not raise the pinned corrupt error"
               if not named else "corrupt file raises the pinned error")
    except Exception as exc:
        record("S14", False, f"corrupt probe error: {type(exc).__name__}: {exc}")
    if need("S15", ["ingest"]):
        try:
            s = construct(tmp + "/invalid.json")
            missing = raises(lambda: s.ingest({}), [invalid])
            extra = dict(rec(ts=0))
            extra["unknown_key"] = 1
            unknown = raises(lambda: s.ingest(extra), [invalid])
            record("S15", bool(missing and unknown),
                   f"empty record rejected={missing}, unknown key "
                   f"rejected={unknown}")
        except Exception as exc:
            record("S15", False,
                   f"invalid-record probe raised {type(exc).__name__}: {exc}")
    # S16 window_seconds validation.
    try:
        ok = raises(lambda: construct(tmp + "/ws.json", window_seconds=0),
                    [invalid])
        record("S16", bool(ok),
               "window_seconds=0 was accepted, expected the pinned error")
    except Exception as exc:
        record("S16", False,
               f"window_seconds probe raised {type(exc).__name__}: {exc}")
    out["results"] = [results[p["id"]] for p in plan["probes"]
                      if p["id"] in results]
    print(json.dumps(out))


main()
'''


_STORE_PROBE_KINDS = [
    ("method_surface", "every spec-named store method exists with the pinned name"),
    ("value_absent_ingest", "ingest with the optional field absent stores null"),
    ("value_present_ingest", "ingest with the optional field present stores it as a float"),
    ("seq_monotonic", "seq assignment is consecutive and increasing"),
    ("source_stripping", "source is stored stripped of surrounding whitespace"),
    ("ingested_at_clock", "ingested_at comes from the injected clock"),
    ("persistence_roundtrip", "reopen persists records and seq continues"),
    ("recent_order_limits", "recent is most-recent-first and limit is validated"),
    ("stats_totals_source_filter", "stats totals, source filter, unknown source zero aggregate"),
    ("value_aggregates_skip_nulls", "value aggregates skip null values"),
    ("window_assignment_alignment", "window assignment, alignment rejection, custom window_seconds"),
    ("windows_listing_order", "windows() lists window starts sorted ascending"),
    ("ingest_text_mixed", "ingest_text mixed valid/invalid lines with per-line rejections"),
    ("corrupt_file_error", "a corrupt store file raises the pinned error"),
    ("invalid_record_rejected", "missing-required and unknown-key records are rejected"),
    ("window_seconds_validation", "window_seconds below 1 is rejected at construction"),
]


def _compile_store_probes(
    sources: list[tuple[str, str]],
) -> dict[str, Any] | None:
    """Compile the direct-store probe plan (Round G, G3).

    The wire probe set (Round F) exercises the store only through
    HTTP, so it can see a symptom (a 400 on a valueless record)
    but never name the mechanism. This plan is compiled from the
    contract's Records / Public view / store-API sections: the
    record schema (which fields are optional), the level
    vocabulary, the pinned store method surface named in the
    spec's API bullets, the default window size, and the pinned
    error names. Returns None when the spec carries no record
    table or no store-API surface to compile against -- the
    machinery does not guess a store contract.
    """
    schema = _record_schema(sources)
    if not schema:
        return None
    record = _synthesize_record(schema, sources)
    if record is None:
        return None
    text = "\n".join(t for _label, t in sources)
    methods: list[str] = []
    for match in re.finditer(r"-\s+`(\w+)\(", text):
        name = match.group(1)
        if name in ("ingest", "ingest_text", "stats", "window",
                    "windows", "recent") and name not in methods:
            methods.append(name)
    if not methods:
        return None
    optional = [e["name"] for e in schema if not e["required"]]
    value_field = (
        "value" if "value" in {e["name"] for e in schema}
        else (optional[0] if optional else None)
    )
    window_match = re.search(r"window_seconds\s*=\s*(\d+)", text)
    probes = [
        {"id": f"S{i + 1}", "kind": kind, "name": name}
        for i, (kind, name) in enumerate(_STORE_PROBE_KINDS)
    ]
    return {
        "probes": probes,
        "record": record,
        "value_field": value_field,
        "levels": _enum_values(sources, "level"),
        "methods": methods,
        "window_seconds": int(window_match.group(1)) if window_match else 60,
        "invalid_error": "InvalidRecord" if "InvalidRecord" in text else None,
        "corrupt_error": (
            "StoreCorruptError" if "StoreCorruptError" in text else None
        ),
    }


def _probe_pinned_test_source(
    wire_cfg: dict[str, Any],
    store_cfg: dict[str, Any],
    wire_ids: list[str],
    store_ids: list[str],
) -> str:
    """K3: the machinery-written test file injected into a run's
    worktree. Self-contained: it embeds the probe runner sources
    and the compiled probe configs, re-executes them against the
    worktree, and asserts each injected probe case passes."""
    def _methods(kind: str, ids: list[str]) -> str:
        lines = []
        for pid in ids:
            safe = re.sub(r"\W", "_", str(pid))
            lines.append(
                f"    def test_{kind}_{safe}(self):\n"
                f"        outcome = _run({kind!r}).get({pid!r}, "
                f"('fail', 'probe did not execute'))\n"
                f"        self.assertEqual(outcome[0], 'pass', "
                f"f'{pid}: ' + str(outcome[1]))"
            )
        return "\n\n".join(lines)

    parts = [
        '"""Machinery-injected probe-pinned tests (Round K, K3).\n'
        "\n"
        "Written by the tool-loop machinery from its own probe\n"
        "generators after the run's own tests read clean against\n"
        "failing probes twice. Each test re-runs the machinery\n"
        "probe runner and asserts the named probe case passes.\n"
        '"""\n',
        "import json\nimport subprocess\nimport sys\n"
        "import tempfile\nimport unittest\nfrom pathlib import Path\n",
        "ROOT = Path(__file__).resolve().parent.parent\n",
        f"WIRE_RUNNER = {_PROBE_RUNNER_SOURCE!r}\n",
        f"STORE_RUNNER = {_STORE_PROBE_RUNNER_SOURCE!r}\n",
        f"WIRE_CFG = {wire_cfg!r}\n",
        f"STORE_CFG = {store_cfg!r}\n",
        "_cache = {}\n\n\n"
        "def _run(kind):\n"
        "    if kind in _cache:\n"
        "        return _cache[kind]\n"
        "    if kind == 'wire':\n"
        "        source, cfg = WIRE_RUNNER, dict(WIRE_CFG)\n"
        "    else:\n"
        "        source, cfg = STORE_RUNNER, dict(STORE_CFG)\n"
        "    cfg['worktree'] = str(ROOT)\n"
        "    tmp = Path(tempfile.mkdtemp(prefix='probe-pinned-'))\n"
        "    (tmp / 'runner.py').write_text(source, encoding='utf-8')\n"
        "    (tmp / 'cfg.json').write_text(json.dumps(cfg), "
        "encoding='utf-8')\n"
        "    proc = subprocess.run(\n"
        "        [sys.executable, str(tmp / 'runner.py'), "
        "str(tmp / 'cfg.json')],\n"
        "        cwd=str(ROOT), capture_output=True, text=True, "
        "timeout=120)\n"
        "    payload = None\n"
        "    for line in reversed((proc.stdout or '').splitlines()):\n"
        "        line = line.strip()\n"
        "        if line.startswith('{'):\n"
        "            try:\n"
        "                payload = json.loads(line)\n"
        "            except ValueError:\n"
        "                payload = None\n"
        "            break\n"
        "    outcomes = {}\n"
        "    if payload is not None:\n"
        "        for entry in payload.get('results') or []:\n"
        "            outcomes[entry.get('id')] = (\n"
        "                entry.get('outcome'), entry.get('detail', ''))\n"
        "        construction = payload.get('construction') or {}\n"
        "        if not construction.get('ok'):\n"
        "            for pid in outcomes:\n"
        "                outcomes[pid] = (\n"
        "                    'fail', 'construction failed: '\n"
        "                    + str(construction.get('error', '')))\n"
        "    _cache[kind] = outcomes\n"
        "    return outcomes\n",
    ]
    if wire_ids:
        parts.append(
            "\n\nclass TestProbePinnedWire(unittest.TestCase):\n"
            + _methods("wire", wire_ids) + "\n")
    if store_ids:
        parts.append(
            "\n\nclass TestProbePinnedStore(unittest.TestCase):\n"
            + _methods("store", store_ids) + "\n")
    parts.append(
        '\n\nif __name__ == "__main__":\n    unittest.main()\n')
    return "".join(parts)


def _captured_exception_summary(text):
    """Round N+2 (N+2.1): parse a captured traceback into a
    one-line summary naming the exception class and the last
    implicated frame ('AttributeError: ... (at server.py:34)').
    Returns None when nothing parseable is present."""
    if not text:
        return None
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    if not lines:
        return None
    exc_line = None
    for ln in reversed(lines):
        if re.match(r"^[A-Za-z_][\w.]*(\.[A-Za-z_][\w.]*)*:\s", ln):
            exc_line = ln
            break
    if exc_line is None:
        exc_line = lines[-1]
    frame = None
    for ln in reversed(lines):
        m = re.match(r'File "([^"]+)", line (\d+)', ln)
        if m:
            frame = f"{m.group(1)}:{m.group(2)}"
            break
    if frame and frame not in exc_line:
        return f"{exc_line} (at {frame})"
    return exc_line


_CONSTRUCTION_REPRO_TEST_SOURCE = """

class TestProbePinnedConstruction(unittest.TestCase):
    def test_wire_construction_health(self):
        # Machinery construction-repro (Round N+2, N+2.1): the
        # wire runner performs one real GET /health against the
        # pinned construction before its battery; a construction
        # whose handler kills every connection (run 126) yields
        # no outcomes at all.
        outcomes = _run('wire')
        self.assertTrue(
            outcomes,
            'wire construction produced no probe outcomes: the '
            'construction health check (GET /health) failed')
"""


_S13_TYPE_TEST_SOURCE = """

class TestProbePinnedS13Types(unittest.TestCase):
    def test_store_S13_outcome_types(self):
        # Machinery type pin (Round N+2, N+2.3): the S13 defect
        # class is a representation defect -- tuple where the
        # contract pins a list. Assert the TYPES, not the values.
        import importlib
        sys.path.insert(0, str(ROOT))
        mod = importlib.import_module(STORE_CFG['store_module'])
        cls = getattr(mod, STORE_CFG['store_class'])
        plan = STORE_CFG['plan']
        base = dict(plan['record'])

        def rec(ts=None):
            r = dict(base)
            if ts is not None and 'ts' in r:
                r['ts'] = ts
            return r

        tmp = tempfile.mkdtemp(prefix='s13-types-')
        store = cls(tmp + '/s13.json', now_fn=lambda: 1700000000.0)
        bad_rec = rec(ts=1)
        if 'ts' in bad_rec:
            bad_rec['ts'] = 'bad'
        text = "\\n".join([json.dumps(rec(ts=0)), '', '{not json',
                           json.dumps(rec(ts=70)),
                           json.dumps(bad_rec), '   '])
        outcome = store.ingest_text(text)
        self.assertIsInstance(outcome.rejected, list)
        self.assertIsInstance(outcome.accepted, list)
"""



# -- Round N+3 helpers -------------------------------------------------

_RAISED_EXC_RE = re.compile(
    r"raised\s+([A-Za-z_][\w.]*)\s*:\s*'([^']+)'")
_BARE_EXC_RE = re.compile(
    r"\b(KeyError|ValueError|TypeError|AttributeError|IndexError)\s*:\s*'([^']+)'")


def _raised_exception_key(detail):
    """Round N+3 (N+3.2/N+3.5): the (exception class, key) a probe
    detail raises, or None. Two details share a cause exactly when
    their keys are equal."""
    text = str(detail or "")
    m = _RAISED_EXC_RE.search(text) or _BARE_EXC_RE.search(text)
    if not m:
        return None
    return (m.group(1).split(".")[-1], m.group(2))


def _stdlib_base_attrs(base_name):
    """Attribute names a stdlib base class actually carries
    (introspected, never guessed). Empty when unresolvable."""
    import http.server as _hs
    cls = getattr(_hs, base_name, None)
    if cls is None:
        return set()
    return set(dir(cls))


def _class_defined_names(class_node, module_classes):
    """Names defined on a class: its methods, its class-level
    assignments, every ``self.<name> =`` assignment in its methods,
    and (recursively) the same for in-file bases."""
    names = set()
    for item in class_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(item.name)
            for sub in ast.walk(item):
                if (isinstance(sub, ast.Attribute)
                        and isinstance(sub.value, ast.Name)
                        and sub.value.id == "self"
                        and isinstance(sub.ctx, ast.Store)):
                    names.add(sub.attr)
        elif isinstance(item, ast.Assign):
            for t in item.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(item, ast.AnnAssign) and isinstance(
                item.target, ast.Name):
            names.add(item.target.id)
    for base in class_node.bases:
        base_name = None
        if isinstance(base, ast.Name):
            base_name = base.id
        elif isinstance(base, ast.Attribute):
            base_name = base.attr
        if base_name and base_name in module_classes:
            names |= _class_defined_names(
                module_classes[base_name], module_classes)
    return names


def _handler_attr_violations(source_text):
    """Round N+3 (N+3.1): ``self.<attr>(...)`` calls inside a
    handler class whose attribute is defined neither on the class
    (or its in-file bases) nor on the stdlib base it subclasses;
    plus ``self.server.<attr>(...)`` calls the stdlib server
    classes do not carry. Returns the sorted violating names
    (server calls are reported as ``server.<attr>``)."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return []
    module_classes = {
        node.name: node for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)}
    server_names = set()
    for name in ("ThreadingHTTPServer", "HTTPServer",
                 "ThreadingMixIn", "TCPServer"):
        server_names |= _stdlib_base_attrs(name)
    for cname, cnode in module_classes.items():
        if "Server" in cname:
            server_names |= _class_defined_names(cnode, module_classes)
    violations = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        base_names = []
        for base in node.bases:
            if isinstance(base, ast.Name):
                base_names.append(base.id)
            elif isinstance(base, ast.Attribute):
                base_names.append(base.attr)
        if "Handler" not in node.name and not any(
                "Handler" in b for b in base_names):
            continue
        defined = _class_defined_names(node, module_classes)
        for b in base_names:
            defined |= _stdlib_base_attrs(b)
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "self"):
                if func.attr not in defined:
                    violations.add(func.attr)
            elif (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "self"
                    and func.value.attr == "server"):
                if func.attr not in server_names:
                    violations.add("server." + func.attr)
    return sorted(violations)


def _construction_exception_key(construction):
    """Round N+3 (N+3.4): the repeat key of a construction
    failure -- captured exception summary when N+2.1 captured one,
    else the runner error string."""
    exc = construction.get("server_exception")
    summary = _captured_exception_summary(
        exc if isinstance(exc, str) else None)
    if summary:
        return summary
    return str(construction.get("error", "unknown"))


class ToolLoopRunner:
    """One tool-loop run against a worktree.

    ``chat_fn`` is the model transport seam: called with
    (messages, tools, settings) and returns the assistant message
    dict ({content, tool_calls}). The default transport is Ollama
    native function calling via the intake client; tests inject a
    scripted stub (the CPU-only mechanics test).
    """

    def __init__(
        self,
        worktree: str | Path,
        goal: str,
        *,
        settings: LLMSettings | None = None,
        chat_fn: Callable[..., dict[str, Any]] | None = None,
        trace_path: str | Path | None = None,
        audit_logger: Any | None = None,
        config: ToolLoopConfig | None = None,
    ) -> None:
        self.worktree = Path(worktree).resolve()
        self.goal = goal
        base = settings or LLMSettings.from_env()
        if config is not None:
            self.config = config
        elif base.num_ctx:
            # Context plumbing (QUEUE V leg-2): a settings/env
            # num_ctx above the default (FREETALON_LLM_NUM_CTX on a
            # pool profile) sizes the request/compact ceilings to
            # that window; an explicit config always wins, and the
            # no-num_ctx path keeps the defaults exactly as before.
            self.config = ToolLoopConfig.for_num_ctx(base.num_ctx)
        else:
            self.config = ToolLoopConfig()
        self.settings = replace(
            base,
            num_ctx=self.config.num_ctx,
            num_predict=self.config.num_predict,
            format_mode="unconstrained",
        )
        if chat_fn is not None:
            self.chat_fn = chat_fn
        elif self.settings.backend == "openai_compatible":
            self.chat_fn = self._openai_chat
        else:
            self.chat_fn = self._ollama_chat
        self.trace_path = Path(trace_path) if trace_path else None
        self.audit_logger = audit_logger

        self.messages: list[dict[str, Any]] = []
        self.turn = 0
        self._started = 0.0
        self._preflight_done = False

        # Instrumentation (design section 4.3 -- criteria judged from
        # these stamps, not narrative).
        self.tool_histogram: Counter[str] = Counter()
        self.first_write_turn: int | None = None
        self.test_executions = 0
        self.invented_module_events: list[dict[str, Any]] = []
        self.peak_request_tokens = 0
        self.request_token_estimates: list[int] = []
        self.compaction_count = 0
        self.nudges_fired: list[dict[str, Any]] = []
        self._failed_command_counts: Counter[str] = Counter()
        self._nudged_commands: set[str] = set()
        self._no_write_nudge_stages: set[int] = set()
        self._read_bytes_total = 0
        # Revision-behavior state (rotation 50-53): run 52 issued one
        # identical grep 39 times; run 50 drifted ~26 turns paging
        # unrelated source through run_commands after its last write.
        # Advisory nudges did not break either shape; refusals do.
        self._last_write_turn: int | None = None
        self._last_run_hash: str | None = None
        self._write_since_run: bool = True
        self.refusals: list[dict[str, Any]] = []
        self._streak_nudged_episodes: set[int] = set()
        self._endgame_nudged: bool = False
        self._max_no_write_streak: int = 0
        # Test-channel state (rotation 54-57): test executions and
        # their result hashes since the last write/edit.
        self._tests_since_write: int = 0
        self._max_tests_since_write: int = 0
        self._test_result_hashes: list[str] = []
        # Refusal-loop state (rotation 58-61): refusals since the
        # last successful write, escalation latch, refused hashes.
        self._consecutive_refusals: int = 0
        self._max_consecutive_refusals: int = 0
        self._refusal_escalation_active: bool = False
        self._refusal_escalations: int = 0
        self._tool_restriction_turns: list[int] = []
        self._refused_call_hashes: set[str] = set()
        self._submit_gate_fired: bool = False
        self._submit_gate_turn: int | None = None
        self._submit_gate_excerpt_lines: int = 0
        # Round D state (Round C report 2026-12-24): the coverage
        # hold -- clauses extracted at the first submit, the
        # model's citation mapping parsed at the confirming
        # submit, and the test executions that land after the
        # hold (the evidence the model answered it with work
        # rather than words).
        self._coverage_hold_fired: bool = False
        self._coverage_hold_turn: int | None = None
        self._coverage_clauses: list[dict[str, str]] = []
        self._coverage_test_execs_at_hold: int = 0
        self._coverage_report: dict[str, Any] | None = None
        self._transport_retries: list[dict[str, Any]] = []
        # Round A state (steal-list 2026-12-24): one consecutive-
        # failure counter over every failure class feeding the
        # escalation latch; per-signature identical-result streaks
        # over all tools; malformed-call records; token-estimator
        # calibration from the server's prompt_eval_count; the
        # last response's done_reason; overflow recovery (once per
        # run); output-truncation recovery streak.
        self._consecutive_failures: int = 0
        self._max_consecutive_failures: int = 0
        self._signature_results: dict[str, dict[str, Any]] = {}
        self.malformed_tool_calls: list[dict[str, Any]] = []
        self._token_calibration_factor: float = 1.0
        self._token_calibration_samples: int = 0
        self._last_actual_input_tokens: int | None = None
        self._last_done_reason: str | None = None
        self._overflow_recovery_attempted: bool = False
        self._overflow_recoveries: list[dict[str, Any]] = []
        self._truncation_recovery_streak: int = 0
        self._truncation_recoveries: int = 0
        self._activity: list[str] = []
        self._files_read: dict[str, str] = {}
        self._files_written: dict[str, dict[str, Any]] = {}
        self._write_counts: Counter[str] = Counter()
        # Round B state (diagnosis 2026-12-24): cosmetic-edit
        # stamps (B1); the full-suite streak and its one-shot
        # baseline (B2); the submit gate's verification contract
        # (B4); per-file read counts for the compaction working
        # set (B5); task-target accounting -- own test files,
        # off-target stamps, the executed test verdict (B6).
        self.cosmetic_edits: list[dict[str, Any]] = []
        self._read_counts: Counter[str] = Counter()
        self._full_suite_streak_key: int | None = None
        self._full_suite_count_in_streak: int = 0
        self._full_suite_offered: bool = False
        self._full_suite_baseline: dict[str, Any] | None = None
        self.full_suite_runs: list[dict[str, Any]] = []
        self.baseline_comparisons: list[dict[str, Any]] = []
        self._submit_gate_verified: bool = False
        self._submit_gate_verify_refused: bool = False
        self.submit_gate_verify_refusals: int = 0
        self._own_test_files: set[str] = set()
        self._off_target_write_refused: set[str] = set()
        self._off_target_stamped: set[str] = set()
        self.off_target_events: list[dict[str, Any]] = []
        self._last_task_test_verdict: dict[str, Any] | None = None
        # Round C state (Round B report 2026-12-24): budgeter
        # escape-valve events -- pin yields and recent-window
        # narrowings that kept a run alive under token pressure.
        # Run 77 died at turn 31 when hard compaction bottomed out
        # at 21,940 against the 20,000 ceiling and the budgeter
        # had no rung left; the valve degrades context instead.
        self.budget_escape_events: list[dict[str, Any]] = []
        self._budget_breaches: int = 0
        # Round F state: machinery-executed contract probes --
        # invocations, the compiled plan size, per-probe outcomes
        # of the most recent invocation, and how the
        # implementation was constructed for probing.
        self.probe_invocations: int = 0
        self.probe_history: list[dict[str, Any]] = []
        self._probe_generated_count: int = 0
        # H4-R5-1: skipped entries from the most recent compiled
        # wire plan; a skipped route_success probe blocks
        # machinery-submit arming (see _arming_threshold).
        self._probe_skipped: list[dict[str, Any]] = []
        self._probe_total_run: int = 0
        self._probe_last_outcomes: list[dict[str, Any]] = []
        self._probe_last_passed: int = 0
        self._probe_last_failed: int = 0
        self._probe_construction: dict[str, Any] | None = None
        self._probe_target_failure: dict[str, Any] | None = None
        # Round G state (G1/G3): auto-probe invocations with their
        # triggers and pass trajectory; per-trigger arming state;
        # store-probe stamps from the most recent auto-probe.
        self.probe_auto_invocations: int = 0
        self.probe_auto_history: list[dict[str, Any]] = []
        self._auto_first_test_fired: bool = False
        self._auto_failure_armed: bool = False
        self._auto_idle_fired: bool = False
        self._pre_submit_probe_fired: bool = False
        self._edits_since_probe: int = 0
        self._last_edit_turn: int = 0
        self._first_impl_write_turn: int | None = None
        self._store_probe_last_outcomes: list[dict[str, Any]] = []
        self._store_probe_last_passed: int = 0
        self._store_probe_last_failed: int = 0
        self._store_probe_generated: int = 0
        # Round H state (G2 widened): construction/signature
        # failures named by the machinery, the files they
        # implicate, and the forced re-probes they arm. A
        # construction failure arms a forced re-probe on the next
        # substantive edit to an implicated file, even when
        # another trigger has already spent its one-shot.
        self.construction_failures: list[dict[str, Any]] = []
        self._construction_armed: set[str] = set()
        self._construction_reprobe_pending: set[str] = set()
        # Round J state (Round I report 2026-12-25, section 5):
        # G6a submit-point armings, G6b verdict-divergence notes,
        # T1 retry-substitution records, and machinery notes
        # pending delivery to the model on the next turn.
        self.submit_point_events: list[dict[str, Any]] = []
        self._submit_point_armed: bool = False
        self.verdict_divergences: list[dict[str, Any]] = []
        self._divergence_last_key: tuple | None = None
        self.retry_substituted_calls: list[dict[str, Any]] = []
        self._pending_machinery_notes: list[str] = []
        # Round K state (Round J report 2026-12-25, section 8):
        # K1 -- the post-probe hook's check count, consecutive
        # at-threshold crossings, and machinery-executed submits;
        # K2 -- the construction-shape gate (implicated files +
        # missing surface attributes) armed by a surface failure;
        # K3 -- clean-own/failing-probe divergence count and the
        # probe-test injections it triggers.
        self.submit_point_checks: int = 0
        self._submit_point_consecutive: int = 0
        # H4-E1 state: probe-less test-verdict fallback (see
        # _probeless_test_verdict_hook). Verdict evaluations are
        # deduped by verdict-object identity so the per-turn
        # re-check in run() never double-counts one execution.
        self.probeless_verdict_checks: int = 0
        self.probeless_early_bank_events: list[dict[str, Any]] = []
        self._probeless_verdict_history: list[dict[str, Any]] = []
        self._probeless_evaluated_verdict_id: int | None = None
        self._probeless_early_banked: bool = False
        # Round L (L2/L3) state.
        self._submit_confirmation_pending: bool = False
        self.submit_confirmation_scheduled: int = 0
        self.submit_confirmation_probes: int = 0
        self._final_probe_state: dict[str, Any] | None = None
        # Round M (M1/M2/M4) state: per-half probe generation
        # stamps (the turn each half was last measured), the
        # last joint-generation probe turn, the edit episode a
        # joint re-probe was last scheduled for, joint re-probe
        # accounting, the probe-kind census / coverage gaps
        # (M2), and the final-probe arming phase flag (M1c).
        self._wire_probe_turn: int | None = None
        self._store_probe_turn: int | None = None
        self._last_joint_probe_turn: int | None = None
        self._edit_reprobe_stamp: int | None = None
        self.joint_reprobes: int = 0
        self._probe_kind_census: dict[str, int] = {}
        self._probe_missing_kinds: list[str] = []
        self._final_probe_phase: bool = False
        # Round N state: N1 core (reconciled-only) wire counts
        # from the most recent probe run; N2 store-signature
        # repetition tracking + gate events; N3 truncated
        # write_file split/exhaustion accounting; N4 health-check
        # construction failures ride construction_failures.
        self._probe_core_passed: int = 0
        self._probe_core_failed: int = 0
        self._store_last_signature: tuple | None = None
        self._store_gate_signature: tuple | None = None
        self.store_signature_gates: list[dict[str, Any]] = []
        # Round N+1 state: N+1.1 wire-signature gate, N+1.2
        # mid-battery disconnect containment, N+1.3 ingest/text
        # shape gate, N+1.4 edit-only restriction on the second
        # store-gate firing, N+1.6 stagnation termination.
        self._wire_last_signature: tuple | None = None
        self._wire_gate_signature: tuple | None = None
        self.wire_signature_gates: list[dict[str, Any]] = []
        self._store_gate_fire_count: int = 0
        self._edit_only_file: str | None = None
        self.mid_battery_disconnects: list[dict[str, Any]] = []
        self._mid_battery_reprobe_done: bool = False
        # Round N+2 state: N+2.2 disconnect escalation ladder
        # (monotonic gate counter, escalation events, route map,
        # terminal latch); N+2.3 representation-defect naming.
        self._mid_battery_gate_count: int = 0
        self.mid_battery_escalations: list[dict[str, Any]] = []
        self._disconnect_route_map: dict[str, Any] | None = None
        self._disconnect_terminated: bool = False
        self._representation_defect: str | None = None
        # Round N+3 state: N+3.1 write-time attribute refusals;
        # N+3.2 collapsed store signature (+ expiry turn);
        # N+3.4 construction-repeat block; N+3.5 bundle-split
        # bookkeeping (per-kind occurrence counts + split sigs).
        self.attr_write_refusals: list[dict[str, Any]] = []
        self._attr_edit_only_target: dict[str, Any] | None = None
        self.store_collapse_events: list[dict[str, Any]] = []
        self._collapsed_store_signature: dict[str, Any] | None = None
        self.construction_repeat_events: list[dict[str, Any]] = []
        self._construction_exc_counts: dict[str, int] = {}
        self._construction_blocked: dict[str, Any] | None = None
        self._bundle_signature_counts: dict[str, int] = {}
        self.split_signatures: list[dict[str, Any]] = []
        self._split_bundle_keys: set[str] = set()
        # Round N+4 state: N+4.1 collapse execution watch +
        # termination latch; N+4.2 refusal-loop breaker (per-key
        # refusal streaks, machinery re-probe events, restricted
        # surface window); N+4.3 wrong-method arming accounting;
        # N+4.5 bundle-gate removals.
        self.collapse_execution_events: list[dict[str, Any]] = []
        self._collapse_watch: dict[str, Any] | None = None
        self._collapse_terminated: bool = False
        self.refusal_breaker_events: list[dict[str, Any]] = []
        self._last_refusal_key: str | None = None
        self._refusal_key_streak: int = 0
        self._breaker_file: str | None = None
        self._breaker_until_turn: int = 0
        self._wrong_method_failed_probes: int = 0
        self.bundle_gate_removals: list[dict[str, Any]] = []
        self._bundle_gate_removed_signature: tuple | None = None
        # Round N+5 state: N+5.1 breaker file derivation source
        # stamp; N+5.2 machinery-executed second completion
        # (pending flag, first-completion turn, events, counters);
        # N+5.3 late-act immediate execution (events + the
        # terminal result executed at fire time).
        self.refusal_breaker_no_file_attempts: list[dict[str, Any]] = []
        self.machinery_second_completion_events: list[dict[str, Any]] = []
        self._machinery_second_pending: bool = False
        self._machinery_second_first_turn: int | None = None
        self._machinery_second_inflight: bool = False
        self.machinery_second_scheduled: int = 0
        self.machinery_second_executed: int = 0
        self.late_act_events: list[dict[str, Any]] = []
        self._late_terminal_result: tuple[str, str] | None = None
        # Round N+6 state: N+6.1 global consecutive-refusal
        # breaker streak (refusals counted toward a global
        # attempt since the last breaker attempt of either path
        # or the last write reset); N+6.2 breaker / collapse
        # file-coherence events; N+6.3 probe-starvation defect
        # (consecutive run=0 probe points + fired latch).
        self._global_refusal_streak: int = 0
        self.breaker_coherence_events: list[dict[str, Any]] = []
        # Round N+7 state: N+7.1 restriction/collapse coherence
        # at fire time for EVERY restriction source (events +
        # the file a standing probe-starvation restriction is
        # currently aimed at, so a later collapse can re-point
        # it the turn it is created).
        self.restriction_coherence_events: list[dict[str, Any]] = []
        self._starvation_restriction_file: str | None = None
        self.probe_starvation_events: list[dict[str, Any]] = []
        self._probe_starvation_streak: int = 0
        self._probe_starvation_fired: bool = False
        self.ingest_text_gates: list[dict[str, Any]] = []
        self._ingest_text_gate_active: bool = False
        self._core_count_history: list[dict[str, Any]] = []
        self.stagnation_events: list[dict[str, Any]] = []
        self._stagnation_terminated: bool = False
        self._store_gate_repair_pending: bool = False
        self._gate_reason: str | None = None
        self.truncated_split_exhaustions: list[dict[str, Any]] = []
        self.machinery_submits: list[dict[str, Any]] = []
        self._machinery_submit_requested: bool = False
        self._construction_gate_files: set[str] = set()
        self._construction_gate_missing: list[str] = []
        self._clean_divergence_count: int = 0
        self.probe_test_injections: list[dict[str, Any]] = []

    # -- transport -----------------------------------------------------

    def _ollama_chat(self, messages, tools, settings) -> dict[str, Any]:
        if not self._preflight_done:
            preflight_model_fit(settings)
            self._preflight_done = True
        payload: dict[str, Any] = {
            "model": settings.model,
            "stream": False,
            "messages": messages,
            "tools": tools,
            "options": {
                "temperature": settings.temperature,
                "num_ctx": settings.num_ctx or NUM_CTX,
                "num_predict": settings.num_predict or NUM_PREDICT,
            },
        }
        if settings.think is not None:
            payload["think"] = settings.think
        response = _post_chat_json(
            f"{_normalize_base_url(settings.base_url)}/api/chat",
            payload,
            timeout_seconds=settings.timeout_seconds,
        )
        _record_transport_metadata(response)
        metadata = last_transport_metadata()
        self._last_done_reason = metadata.get("done_reason")
        actual = metadata.get("prompt_eval_count")
        if isinstance(actual, int):
            self._calibrate_token_estimate(
                actual, estimate_tokens(messages, tools)
            )
        message = response.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("Ollama response did not include a message object.")
        return message

    # -- OpenAI-compatible transport (QUEUE V leg-2) ------------------
    # Prior art: intake._call_openai_compatible. Reused: the
    # _normalize_base_url + _post_chat_json helpers, the Bearer
    # api_key header pattern, and _record_transport_metadata (fed a
    # translated dict, below). NOT reused: _call_openai_compatible
    # itself -- it takes (system, user) string prompts and returns
    # content text, raising on empty content; a tool-loop turn is a
    # full message list whose valid answer is often empty content
    # plus tool_calls, and its base is assumed to already end in /v1
    # (the pool base, http://127.0.0.1:8081, does not).

    @staticmethod
    def _openai_chat_url(base_url: str) -> str:
        base = _normalize_base_url(base_url)
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    @staticmethod
    def _openai_messages(messages):
        """Translate loop messages to the OpenAI wire shape.

        Loop assistant turns carry tool_calls in the Ollama shape
        ({function:{name, arguments}}) and loop tool results are
        {role: tool, tool_name, content} with no call id. On the
        wire: arguments become a JSON string, each call gains
        type=function and keeps its id, and a tool result takes the
        id of the earliest unmatched preceding call of the same
        name as its tool_call_id.
        """
        sent = []
        pending: dict[str, list[str]] = {}
        for message in messages:
            role = message.get("role")
            if role == "assistant" and message.get("tool_calls"):
                calls = []
                for call in message["tool_calls"]:
                    fn = call.get("function") or {}
                    args = fn.get("arguments")
                    if not isinstance(args, str):
                        args = json.dumps(args or {})
                    wire_call = {
                        "type": "function",
                        "function": {"name": fn.get("name", ""), "arguments": args},
                    }
                    if call.get("id"):
                        wire_call["id"] = call["id"]
                        pending.setdefault(str(fn.get("name", "")), []).append(
                            str(call["id"])
                        )
                    calls.append(wire_call)
                sent.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        "tool_calls": calls,
                    }
                )
            elif role == "tool":
                wire = {"role": "tool", "content": message.get("content") or ""}
                ids = pending.get(str(message.get("tool_name", "")), [])
                if ids:
                    wire["tool_call_id"] = ids.pop(0)
                sent.append(wire)
            else:
                sent.append(
                    {"role": role, "content": message.get("content") or ""}
                )
        return sent

    def _openai_chat(self, messages, tools, settings) -> dict[str, Any]:
        # preflight_model_fit is skipped DELIBERATELY here: it is an
        # Ollama-shaped probe (/api/ps + /api/tags via model_fit.py)
        # and already returns None for non-Ollama backends; the pool
        # implements neither endpoint. No preflight state is faked --
        # self._preflight_done is simply never consulted on this path.
        headers: dict[str, str] = {}
        if settings.api_key:
            headers["Authorization"] = "Bearer " + settings.api_key
        payload: dict[str, Any] = {
            "model": settings.model,
            "temperature": settings.temperature,
            "max_tokens": settings.num_predict or NUM_PREDICT,
            "messages": self._openai_messages(messages),
            "tools": tools,
        }
        response = _post_chat_json(
            self._openai_chat_url(settings.base_url),
            payload,
            timeout_seconds=settings.timeout_seconds,
            headers=headers,
        )
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMBackendError(
                "OpenAI-compatible response did not include choices."
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        raw_message = choice.get("message")
        if not isinstance(raw_message, dict):
            raise LLMBackendError(
                "OpenAI-compatible response did not include "
                "choices[0].message."
            )
        # Transport metadata in the keys the loop calibrates from:
        # usage.prompt_tokens -> prompt_eval_count,
        # usage.completion_tokens -> eval_count, finish_reason ->
        # done_reason (verbatim: "length" keeps the truncation
        # recovery meaning; "tool_calls"/"stop" are recorded as-is).
        usage = response.get("usage") or {}
        _record_transport_metadata(
            {
                "done_reason": choice.get("finish_reason"),
                "eval_count": usage.get("completion_tokens"),
                "prompt_eval_count": usage.get("prompt_tokens"),
            }
        )
        metadata = last_transport_metadata()
        self._last_done_reason = metadata.get("done_reason")
        actual = metadata.get("prompt_eval_count")
        if isinstance(actual, int):
            self._calibrate_token_estimate(
                actual, estimate_tokens(messages, tools)
            )
        # Map back to the loop's message dict: content plus
        # tool_calls in the {function:{name, arguments}} shape the
        # loop consumes; arguments stay the JSON string the server
        # sent (_parse_tool_arguments already tolerates strings),
        # and the call id is preserved for the next request's
        # tool_call_id matching.
        message: dict[str, Any] = {"content": raw_message.get("content") or ""}
        tool_calls = []
        for call in raw_message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            mapped: dict[str, Any] = {
                "function": {
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments"),
                }
            }
            if call.get("id"):
                mapped["id"] = call["id"]
            tool_calls.append(mapped)
        if tool_calls:
            message["tool_calls"] = tool_calls
        return message

    def _calibrate_token_estimate(
        self, actual_tokens: int, sent_estimate: int
    ) -> None:
        """Correct the char-based estimator from the server's count.

        Round A steal #5 (Cline compaction.ts): the factor is the
        server's actual previous input-token count over our
        estimate for that same request, floored at 1 (calibration
        never loosens the budget) and capped so one odd sample
        cannot collapse it. Intake already records
        prompt_eval_count on every response; the loop now reads it.
        """
        if actual_tokens <= 0 or sent_estimate <= 0:
            return
        self._token_calibration_factor = min(
            max(1.0, actual_tokens / sent_estimate),
            self.config.token_calibration_max_factor,
        )
        self._token_calibration_samples += 1
        self._last_actual_input_tokens = actual_tokens

    def _estimate_tokens(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> int:
        """Calibrated pre-send estimate for this runner's requests."""
        raw = estimate_tokens(messages, tools)
        if self._token_calibration_factor > 1.0:
            return math.ceil(raw * self._token_calibration_factor)
        return raw

    # -- trace / audit --------------------------------------------------

    def _trace(self, event: str, **fields: Any) -> None:
        entry = {"ts": time.time(), "turn": self.turn, "event": event, **fields}
        if self.trace_path is not None:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trace_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        if self.audit_logger is not None:
            try:
                self.audit_logger.log(f"tool_loop.{event}", **fields)
            except Exception:
                pass

    # -- context ---------------------------------------------------------

    def _goal_named_paths(self) -> list[str]:
        """Paths the goal text itself names (files and dirs)."""
        paths: list[str] = []
        for match in re.finditer(
            r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+\.(?:py|md)|(?:[\w.-]+/)+)"
            r"(?![\w/-]|\.(?=[A-Za-z]))",
            self.goal,
        ):
            path = match.group(1).rstrip(".,:;)")
            if path not in paths and self._resolve_inside(path) is not None:
                paths.append(path)
        return paths

    def _goal_named_dirs(self) -> list[str]:
        """Directories the goal names, directly or as a named
        file's parent -- the task's implementation package (B6)."""
        dirs: list[str] = []
        for path in self._goal_named_paths():
            directory = (
                path.rstrip("/")
                if path.endswith("/")
                else str(Path(path).parent)
            )
            if directory and directory != "." \
                    and directory not in dirs:
                dirs.append(directory)
        return dirs

    def _own_test_candidates(self) -> set[str]:
        """The run's own test file(s), derived from the task (B6):
        test files the goal names, plus the conventional contract
        test for each goal-named package."""
        candidates: set[str] = set()
        for path in self._goal_named_paths():
            if _is_test_path(path):
                candidates.add(path)
        for directory in self._goal_named_dirs():
            package = Path(directory).name
            if package:
                candidates.add(f"tests/test_{package}_contract.py")
                candidates.add(f"tests/test_{package}.py")
        return candidates

    def _compact_repo_index(self) -> str:
        """Goal-aware orientation map, not the planner's repo briefing.

        Run 49's opening carried ~5.4k chars of routes, documents, and
        an alphabetical module inventory; the model then spent its
        first turns reading the highlighted api/installpath modules.
        The tool loop only needs area shape plus whether paths named
        by the goal already exist -- contents are one tool call away.
        """
        lines = ["Repo map (Python module counts by area):"]
        goal_paths = self._goal_named_paths()
        if goal_paths:
            lines.append("Goal-named paths:")
            for path in goal_paths[:12]:
                state = "present" if (self.worktree / path).exists() else "not present"
                lines.append(f"- {path} ({state})")
        try:
            index = build_repo_index(self.worktree)
        except Exception:
            lines.append("- (module map unavailable; use search_codebase)")
        else:
            counts: Counter[str] = Counter()
            for rel in index.files:
                parts = Path(rel).parts
                if len(parts) >= 3:
                    area = "/".join(parts[:2])
                elif len(parts) == 2:
                    area = parts[0]
                else:
                    area = "(root)"
                counts[area] += 1
            for area, count in sorted(
                counts.items(), key=lambda item: (-item[1], item[0])
            )[:20]:
                lines.append(f"- {area}: {count} modules")
        text = "\n".join(lines)
        if len(text) > REPO_INDEX_MAX_CHARS:
            marker = "\n[... repo map truncated ...]"
            text = text[: REPO_INDEX_MAX_CHARS - len(marker)].rstrip() + marker
        return text

    def _opening_messages(self) -> list[dict[str, Any]]:
        tree = self._compact_repo_index()
        user = (
            f"GOAL:\n{self.goal}\n\n"
            f"Worktree: {self.worktree}\n\n"
            f"Compact repo map (look at real files with tools):\n{tree}"
        )
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ]

    def _files_section(self) -> str:
        lines = ["FILES (recorded operations, preserved across compaction):"]
        for path in sorted(self._files_read):
            lines.append(f"- read {path}")
        for path in sorted(self._files_written):
            info = self._files_written[path]
            lines.append(
                f"- wrote {path} sha256={info['sha256'][:12]} "
                f"compile={info['compile']} bytes={info['bytes']}"
            )
        if len(lines) == 1:
            lines.append("- (none yet)")
        return "\n".join(lines)

    # -- compaction working set (B5, steals #11/#12 reduced) --------

    def _working_set(self) -> list[str]:
        """Files compaction must not evict (B5): the task's
        contract/spec files (by name, or named by the goal), and
        any file read two or more times. Run 70 compacted 9 times
        and re-read CONTRACT.md in sed fragments after every
        compaction because the FILES section preserved the file's
        NAME while its content was folded away."""
        names: list[str] = []
        for rel in sorted(set(self._files_read) | set(self._read_counts)):
            base = Path(rel).name.upper()
            if any(
                token in base
                for token in ("CONTRACT", "SPEC", "REQUIREMENT",
                              "PROTOCOL")
            ) or self._read_counts.get(rel, 0) >= 2:
                names.append(rel)
        for rel in self._goal_named_paths():
            if rel.lower().endswith(".md") and rel not in names:
                resolved = self._resolve_inside(rel)
                if resolved is not None and resolved.is_file():
                    names.append(rel)
        return sorted(names)

    def _pin_age(self, rel: str) -> int:
        """Pin age for yield order (Round C): the position of the
        pin's first read in this run. A pin the model never read
        (pinned by name only -- a goal-named spec file) is the
        oldest: its content was never actually consumed, so it
        yields before content the run demonstrably works from."""
        if rel in self._files_read:
            return list(self._files_read).index(rel)
        return -1

    @staticmethod
    def _is_permanent_pin(rel: str) -> bool:
        """G4 spec pinning (Round I): CONTRACT.md is a permanent
        pin -- it is never in any compaction's yielded set, at any
        pin cap (including the escape valve's zero cap). H priced
        the defect: CONTRACT yielded in 22/22, 21/21, 8/20, 16/23
        compactions across runs 98-101 (it is goal-named and often
        unread, so _pin_age made it the OLDEST pin and the first
        to yield)."""
        return "CONTRACT" in Path(rel).name.upper()

    def _pinned_section(
        self, pin_cap_bytes: int | None = None
    ) -> tuple[str, list[str], list[str]]:
        """Working-set contents, re-read from disk and re-injected
        on every compaction, so the content survives verbatim
        instead of being re-fetched through tool calls.

        Returns (section text, included pins, yielded pins). When
        the set fits the cap every pin is included, as before.
        When it does not fit -- always the case under the escape
        valve's reduced caps -- the OLDEST pins yield first
        (Round C): the most recently read pins that fit are kept.
        """
        cap = (
            PINNED_SECTION_MAX_BYTES
            if pin_cap_bytes is None else pin_cap_bytes
        )
        entries: list[tuple[str, str]] = []
        for rel in self._working_set():
            resolved = self._resolve_inside(rel)
            if resolved is None or not resolved.is_file():
                continue
            try:
                text = resolved.read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                continue
            entries.append((rel, text[:READ_FILE_MAX_BYTES]))
        total = sum(len(body.encode()) for _, body in entries)
        if total <= cap:
            included = [rel for rel, _ in entries]
            yielded: list[str] = []
            kept = dict(entries)
        else:
            # Permanent pins (CONTRACT.md) are kept first and are
            # exempt from the cap; the remaining cap is filled by
            # the other pins newest-first, oldest yielding first.
            kept = {}
            used = 0
            for rel, body in entries:
                if self._is_permanent_pin(rel):
                    kept[rel] = body
                    used += len(body.encode())
            remaining = max(0, cap - used)
            used = 0
            newest_first = sorted(
                (e for e in entries
                 if not self._is_permanent_pin(e[0])),
                key=lambda entry: self._pin_age(entry[0]),
                reverse=True,
            )
            for rel, body in newest_first:
                size = len(body.encode())
                if used + size > remaining:
                    continue
                used += size
                kept[rel] = body
            included = [rel for rel, _ in entries if rel in kept]
            yielded = [rel for rel, _ in entries if rel not in kept]
        if not included:
            return "", [], yielded
        parts = [
            f"=== {rel} ===\n{kept[rel]}" for rel in included
        ]
        return (
            "\n\nWORKING SET (pinned across compaction by "
            "machinery -- contents current as of this compaction):\n"
            + "\n\n".join(parts),
            included,
            yielded,
        )

    def _prune_duplicate_results(self) -> int:
        """Prune stale tool results before folding (steal #11,
        reduced): a tool result byte-identical to a LATER result
        from the same tool is superseded; its content is replaced
        in place by a one-line placeholder (message structure is
        preserved). Returns the number pruned."""
        seen: dict[tuple[str, str], int] = {}
        pruned = 0
        for i in range(len(self.messages) - 1, -1, -1):
            message = self.messages[i]
            if message.get("role") != "tool":
                continue
            key = (
                str(message.get("tool_name", "")),
                str(message.get("content", "")),
            )
            if key[1].startswith("[duplicate tool result pruned"):
                continue
            if key in seen:
                message["content"] = (
                    "[duplicate tool result pruned by machinery: "
                    "an identical result from the same tool appears "
                    "later in this run]"
                )
                pruned += 1
            else:
                seen[key] = i
        if pruned:
            self._trace("prune_duplicate_results", pruned=pruned)
        return pruned

    def _compact(
        self,
        hard: bool = False,
        tools: list[dict[str, Any]] | None = None,
        pin_cap_bytes: int | None = None,
        keep_recent: int | None = None,
        target_tokens: int | None = None,
    ) -> None:
        """Deterministic basic compaction (design section 1.4).

        Keeps system + goal verbatim, rebuilds the FILES section and
        an activity summary, re-injects the pinned working set
        (B5), and keeps recent turns verbatim. No summarizer model
        call.

        Round C: ``pin_cap_bytes`` and ``keep_recent`` are the
        escape valve's degradation controls -- a reduced pin cap
        yields the oldest pins, a reduced keep narrows the recent
        window below even the hard-compaction tail.

        G4 hysteresis (Round I): when ``target_tokens`` is given,
        this ONE compaction event selects the largest recent window
        (stepping keep down 12/10/8/6/4/2/0, then a zero non-spec
        pin cap) whose estimated size lands at or below the
        target; if no candidate reaches the target the smallest
        candidate is used. H baseline: 20-23 compactions/run and
        run 101 had 7 events in turns 30-35 because each event
        landed just under the 16,000 trigger and re-fired within
        1-3 turns.
        """
        if len(self.messages) <= 4:
            return
        default_keep = (
            keep_recent if keep_recent is not None
            else 6 if hard else 12
        )
        offered_tools = TOOL_DEFINITIONS if tools is None else tools
        before = self._estimate_tokens(self.messages, offered_tools)

        def build(keep: int, cap: int | None):
            tail_src = self.messages[-keep:] if keep > 0 else []
            tail = list(tail_src)
            # Never start the kept tail on an orphan tool result.
            while tail and tail[0].get("role") == "tool":
                tail = tail[1:]
            if hard:
                tail = [
                    (
                        {**m, "content": _cap_head_tail(str(m.get("content", "")), 2_000)}
                        if m.get("role") == "tool"
                        else m
                    )
                    for m in tail
                ]
            activity = "\n".join(self._activity[-40:])
            pinned_text, pinned_files, yielded_files = (
                self._pinned_section(cap)
            )
            summary_msg = {
                "role": "user",
                "content": (
                    "[Context compacted by machinery. Goal above is unchanged.]\n"
                    f"{self._files_section()}\n\nACTIVITY SO FAR:\n{activity}"
                    f"{pinned_text}"
                ),
            }
            msgs = self.messages[:2] + [summary_msg] + tail
            return msgs, pinned_files, yielded_files, len(tail), cap

        if target_tokens is None:
            candidates = [(default_keep, pin_cap_bytes)]
        else:
            keeps: list[int] = []
            for k in (default_keep, 10, 8, 6, 4, 2, 0):
                if k <= default_keep and k not in keeps:
                    keeps.append(k)
            candidates = [(k, pin_cap_bytes) for k in keeps]
            if pin_cap_bytes != 0:
                candidates.append((0, 0))
        chosen = None
        for keep, cap in candidates:
            cand = build(keep, cap)
            est = self._estimate_tokens(cand[0], offered_tools)
            chosen = (cand, est)
            if target_tokens is None or est <= target_tokens:
                break
        (msgs, pinned_files, yielded_files, kept_n, used_cap), after = chosen
        self.messages = msgs
        self.compaction_count += 1
        self._trace(
            "compaction", hard=hard, tokens_before=before,
            tokens_after=after, working_set_pinned=pinned_files,
            working_set_yielded=yielded_files,
            pin_cap_bytes=(
                PINNED_SECTION_MAX_BYTES
                if used_cap is None else used_cap
            ),
            kept_recent=kept_n,
            target_tokens=target_tokens,
        )

    # Escape-valve rungs (Round C): (pin cap bytes, recent turns
    # kept), most context first. Run 77's irreducible floor was
    # pins at the full 16,384-byte cap plus the hard tail of 6;
    # the ladder yields pins, then narrows the window, and only
    # the final rung sends over the ceiling (stamped as a breach).
    _ESCAPE_RUNGS: tuple[tuple[int, int], ...] = (
        (8_192, 6),
        (4_096, 4),
        (0, 4),
        (0, 2),
        (0, 0),
    )

    def _escape_valve(
        self, offered_tools: list[dict[str, Any]], est: int
    ) -> int:
        """Degrade the request until it fits; never refuse to send.

        Each rung hard-compacts with a smaller pinned set and a
        narrower recent window and is stamped as a budget_escape
        event. If even head + summary alone exceeds the ceiling,
        the request is sent anyway -- the ceiling is machinery's
        own budget, and a run that loses context can still finish,
        while a run terminated by its budgeter cannot (run 77).
        That final send is the valve's one sanctioned breach of
        the nominal ceiling and is stamped as such.
        """
        ceiling = self.config.max_request_tokens
        for pin_cap, keep in self._ESCAPE_RUNGS:
            self._compact(
                hard=True, tools=offered_tools,
                pin_cap_bytes=pin_cap, keep_recent=keep,
            )
            est = self._estimate_tokens(self.messages, offered_tools)
            event = {
                "turn": self.turn,
                "pin_cap_bytes": pin_cap,
                "kept_recent": keep,
                "tokens_after": est,
                "breached": est > ceiling,
            }
            self.budget_escape_events.append(event)
            self._trace("budget_escape", **event)
            if est <= ceiling:
                break
        if est > ceiling:
            self._budget_breaches += 1
            self._trace(
                "request_over_ceiling", estimate=est, breached=True
            )
        return est

    def _budgeted_messages(
        self, tools: list[dict[str, Any]] | None = None
    ) -> int:
        """Compact until the request fits the ceiling.

        Always returns an estimate: when ordinary and hard
        compaction bottom out over the ceiling, the escape valve
        degrades the context (pins yield, window narrows) and, in
        the last resort, sanctions a stamped over-ceiling send.
        A run may lose context; it never terminates here.
        """
        offered_tools = TOOL_DEFINITIONS if tools is None else tools
        est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.compact_at_tokens:
            # Prune before folding (B5): superseded duplicate
            # results leave first; folding is the last resort.
            self._prune_duplicate_results()
            est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.compact_at_tokens:
            self._compact(
                tools=offered_tools,
                target_tokens=self.config.compact_to_tokens,
            )
            est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.max_request_tokens:
            self._compact(hard=True, tools=offered_tools)
            est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.max_request_tokens:
            est = self._escape_valve(offered_tools, est)
        return est

    # -- path confinement -------------------------------------------------

    def _resolve_inside(self, raw: str) -> Path | None:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.worktree / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved == self.worktree or self.worktree in resolved.parents:
            return resolved
        return None

    def _rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.worktree))
        except ValueError:
            return str(path)

    # -- tools -------------------------------------------------------------

    def _tool_search(self, args: dict[str, Any]) -> str:
        pattern = str(args.get("pattern", ""))
        if not pattern:
            return "ERROR: pattern is required"
        sub = str(args.get("path", "") or "")
        target = self._resolve_inside(sub) if sub else self.worktree
        if target is None:
            return f"ERROR: path escapes the worktree: {sub}"
        rg = shutil.which("rg")
        if rg:
            cmd = [
                rg, "-n", "--no-heading", "-m", "5",
                "-g", "!.git", "-g", "!.venv", "-g", "!__pycache__",
                pattern, str(target),
            ]
        else:
            cmd = ["grep", "-rn", "--exclude-dir=.git", "--exclude-dir=.venv",
                   pattern, str(target)]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30,
                cwd=self.worktree,
            )
        except subprocess.TimeoutExpired:
            return "ERROR: search timed out after 30s"
        lines = proc.stdout.splitlines()
        total = len(lines)
        lines = lines[:SEARCH_MAX_MATCHES]
        out = "\n".join(
            line.replace(str(self.worktree) + "/", "") for line in lines
        )
        if total > SEARCH_MAX_MATCHES:
            out += f"\n[... {total - SEARCH_MAX_MATCHES} more matches truncated ...]"
        if not out:
            out = f"(no matches for {pattern!r})"
        return _cap_head_tail(out, SEARCH_MAX_BYTES)

    def _tool_read(self, args: dict[str, Any]) -> str:
        paths = args.get("paths") or []
        if isinstance(paths, str):
            paths = [paths]
        ranges = args.get("ranges") or []
        chunks: list[str] = []
        total = 0
        read_any = False
        for i, raw in enumerate(paths):
            if self._read_bytes_total >= self.config.read_run_max_bytes:
                chunks.append(
                    "[... omitted: cumulative read budget "
                    f"{self.config.read_run_max_bytes} bytes exhausted; "
                    "use search_codebase for targeted snippets, then "
                    "write/test from what you have ...]"
                )
                break
            resolved = self._resolve_inside(str(raw))
            if resolved is None:
                chunks.append(f"=== {raw} ===\nERROR: path escapes the worktree")
                continue
            rel = self._rel(resolved)
            if not resolved.is_file():
                chunks.append(f"=== {rel} ===\nERROR: no such file")
                continue
            try:
                text = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                chunks.append(f"=== {rel} ===\nERROR: {exc}")
                continue
            all_lines = text.splitlines()
            rng = ranges[i] if i < len(ranges) else None
            if rng and len(rng) == 2:
                start = max(1, int(rng[0]))
                end = min(len(all_lines), int(rng[1]))
                shown = all_lines[start - 1 : end]
                header = f"=== {rel} lines {start}-{end} of {len(all_lines)} ==="
                body = "\n".join(
                    f"{start + j}: {line}" for j, line in enumerate(shown)
                )
            else:
                header = f"=== {rel} ({len(all_lines)} lines) ==="
                body = "\n".join(
                    f"{j + 1}: {line}" for j, line in enumerate(all_lines)
                )
                if len(body.encode()) > READ_FILE_MAX_BYTES:
                    body = body.encode()[:READ_FILE_MAX_BYTES].decode(
                        "utf-8", "replace"
                    )
                    shown_lines = body.count("\n") + 1
                    body += (
                        f"\n[... truncated at {READ_FILE_MAX_BYTES} bytes; "
                        f"file has {len(all_lines)} lines; read range "
                        f"{shown_lines + 1}-{len(all_lines)} for the rest ...]"
                    )
            chunk = f"{header}\n{body}"
            chunk_bytes = len(chunk.encode())
            per_call_remaining = READ_TOTAL_MAX_BYTES - total
            run_remaining = (
                self.config.read_run_max_bytes - self._read_bytes_total
            )
            allowed = min(per_call_remaining, run_remaining)
            if chunk_bytes > allowed:
                if allowed < 512:
                    if run_remaining <= per_call_remaining:
                        chunks.append(
                            f"=== {rel} ===\n[... omitted: cumulative "
                            "read budget "
                            f"{self.config.read_run_max_bytes} bytes "
                            "exhausted; use search_codebase for targeted "
                            "snippets, then write/test from what you "
                            "have ...]"
                        )
                    else:
                        chunks.append(
                            f"=== {rel} ===\n[... omitted: read call cap "
                            f"{READ_TOTAL_MAX_BYTES} bytes reached; read "
                            "it in a separate call ...]"
                        )
                    break
                if run_remaining <= per_call_remaining:
                    notice = (
                        "\n[... truncated: cumulative read budget "
                        f"{self.config.read_run_max_bytes} bytes exhausted; "
                        "use search_codebase for targeted snippets, then "
                        "write/test from what you have ...]"
                    )
                else:
                    notice = (
                        "\n[... truncated: read call cap "
                        f"{READ_TOTAL_MAX_BYTES} bytes reached; read the "
                        "rest in a separate call ...]"
                    )
                body_part = chunk.encode()[
                    : max(0, allowed - len(notice.encode()))
                ].decode("utf-8", "replace")
                while body_part and len((body_part + notice).encode()) > allowed:
                    body_part = body_part[:-16]
                chunk = body_part + notice
                chunk_bytes = len(chunk.encode())
                total += chunk_bytes
                self._read_bytes_total += chunk_bytes
                self._files_read[rel] = "read"
                self._read_counts[rel] += 1
                read_any = True
                chunks.append(chunk)
                break
            total += chunk_bytes
            self._read_bytes_total += chunk_bytes
            self._files_read[rel] = "read"
            self._read_counts[rel] += 1
            read_any = True
            chunks.append(chunk)
        if not chunks:
            return "ERROR: no paths given"
        result = "\n\n".join(chunks)
        if read_any:
            result += (
                f"\n\n[read budget: {self._read_bytes_total}/"
                f"{self.config.read_run_max_bytes} bytes used this run]"
            )
        return result

    def _compile_check(self, path: Path, content: str) -> str:
        if path.suffix != ".py":
            return "n/a"
        try:
            compile(content, str(path), "exec")
            return "ok"
        except SyntaxError as exc:
            return f"SYNTAX ERROR line {exc.lineno}: {exc.msg}"

    def _record_write(
        self,
        resolved: Path,
        content: str,
        compile_status: str,
        before: str | None = None,
    ) -> None:
        rel = self._rel(resolved)
        self._write_counts[rel] += 1
        self._files_written[rel] = {
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "compile": compile_status,
            "bytes": len(content.encode()),
        }
        if self.first_write_turn is None:
            self.first_write_turn = self.turn
        if _is_test_path(rel) and (
            before is None or rel in self._own_test_candidates()
        ):
            self._own_test_files.add(rel)
        if not _write_is_substantive(rel, before, content):
            # B1: a cosmetic write (docstring/comment-only, or a
            # no-op) is recorded, and the disk did change so the
            # repeat tracker re-arms -- but it does NOT clear the
            # escalation latch, does NOT reset the consecutive
            # counters, does NOT re-arm the test channel, and does
            # NOT restart the no-write streak. Run 72's cycle --
            # restriction answered by a docstring edit, eight
            # times -- depended on all four resets.
            self.cosmetic_edits.append(
                {"turn": self.turn, "path": rel}
            )
            self._trace("cosmetic_edit", path=rel)
            self._write_since_run = True
            return
        self._last_write_turn = self.turn
        self._write_since_run = True
        self._tests_since_write = 0
        # Round G (G1): a substantive edit arms the failure-point
        # auto-probe (debounced: at most one per edit) and makes
        # any earlier probe stale for the pre-submit point.
        self._last_edit_turn = self.turn
        self._edits_since_probe += 1
        self._auto_failure_armed = True
        # Round H (G2): a substantive edit to a file implicated
        # by a construction failure makes a forced re-probe due
        # at this turn's trigger evaluation.
        if rel in self._construction_armed:
            self._construction_reprobe_pending.add(rel)
        if (self._construction_blocked is not None
                and rel == self._construction_blocked["file"]):
            # Round N+3 (N+3.4): an edit in the implicated file
            # is exactly what the construction-repeat prohibition
            # waits for; the block lifts.
            self._trace(
                "construction_repeat_block_cleared", path=rel,
                exception=self._construction_blocked["exception"])
            self._construction_blocked = None
        if (self._collapse_watch is not None
                and rel == self._collapse_watch["file"]):
            # Round N+4 (N+4.1): the repair edit the collapse
            # window waits for has landed inside the window.
            self._trace(
                "store_collapse_repair_landed", path=rel,
                turn=self.turn)
            self._collapse_watch = None
        if (self._breaker_file is not None
                and rel == self._breaker_file):
            # Round N+4 (N+4.2): an edit on the implicated file
            # ends the breaker-restricted surface early.
            self._breaker_file = None
            self._breaker_until_turn = 0
            self._trace(
                "refusal_breaker_cleared", path=rel, turn=self.turn)
        if self._edit_only_file is not None and rel == self._edit_only_file:
            # Round N+1 (N+1.4): the edit the edit-only
            # restriction waits for has landed; restriction lifts.
            self._edit_only_file = None
            self._trace("edit_only_restriction_cleared", path=rel)
        if rel in self._construction_gate_files:
            # K2: a substantive edit to the implicated file is
            # the repair the construction gate waits for.
            # Round N+4 (N+4.5): a collapsed signature (incl.
            # one auto-invoked from a removed bundle) is the
            # store gate's successor -- an edit to its file arms
            # the same repair re-probe the gate armed.
            was_store_gate = (
                self._store_gate_signature is not None
                or (self._collapsed_store_signature is not None
                    and rel
                    == self._collapsed_store_signature["file"]))
            self._construction_gate_files = set()
            self._construction_gate_missing = []
            self._gate_reason = None
            if was_store_gate:
                # Round N (N2): the first test execution after
                # this edit forces an auto-probe.
                self._store_gate_signature = None
                self._store_gate_repair_pending = True
            self._trace("construction_gate_cleared", path=rel)
        if not _is_test_path(rel) and self._first_impl_write_turn is None:
            self._first_impl_write_turn = self.turn
        self._test_result_hashes = []
        self._consecutive_refusals = 0
        self._global_refusal_streak = 0
        self._consecutive_failures = 0
        self._refusal_escalation_active = False
        if self._submit_gate_fired:
            # B4: a substantive edit after the gate is one of the
            # two executed verifications the resubmit contract
            # accepts.
            self._submit_gate_verified = True

    def _attr_write_refusal(
        self, rel: str, before: str | None, after: str
    ) -> str | None:
        """Round N+3 (N+3.1): write-time attribute-existence act.
        An edit/write to a handler class that INTRODUCES a call
        to an attribute defined nowhere on the class, its in-file
        bases, or its stdlib base is refused and never lands
        (reverted by construction); the refusal is banked and the
        implicated name stamped as the edit-only target for the
        next edit."""
        if not rel.endswith(".py"):
            return None
        after_v = set(_handler_attr_violations(after))
        if not after_v:
            return None
        before_v = (
            set(_handler_attr_violations(before))
            if before is not None else set())
        new_v = sorted(after_v - before_v)
        if not new_v:
            return None
        event = {
            "turn": self.turn, "path": rel,
            "attrs": new_v, "edit_only_target": new_v[0],
        }
        self.attr_write_refusals.append(event)
        self._attr_edit_only_target = {
            "path": rel, "attr": new_v[0]}
        self._trace("attr_write_refused", **event)
        return (
            "[refused and reverted by machinery: this edit "
            "introduces handler call(s) to attribute(s) that do "
            "not exist on the class, its in-file bases, or its "
            "stdlib base: " + ", ".join(new_v) + " in " + rel
            + ". The file was NOT changed. The implicated name "
            + new_v[0] + " is stamped as the edit-only target: "
            "define that attribute on the class (or call an "
            "attribute that exists) in your next edit.]")

    def _collapse_write_refusal(self, rel: str) -> str | None:
        """Round N+3 (N+3.2): while a collapsed store signature
        stands (until it clears or its 6-turn window passes), no
        file other than the implicated store file may be edited."""
        collapsed = self._collapsed_store_signature
        if collapsed is None:
            return None
        if self.turn > collapsed["expires_turn"]:
            self._collapsed_store_signature = None
            self._trace(
                "store_collapse_expired", turn=self.turn,
                exception=collapsed["exception"])
            return None
        if rel == collapsed["file"]:
            return None
        return (
            "[refused by machinery: a collapsed store signature "
            "(" + collapsed["exception"] + ") is in force -- "
            "edit-only is " + collapsed["file"] + " until the "
            "collapsed signature clears or 6 turns pass. This "
            "edit to " + rel + " was NOT applied.]")

    def _tool_write(self, args: dict[str, Any]) -> str:
        raw = str(args.get("path", ""))
        content = args.get("content")
        if not raw or not isinstance(content, str):
            return "ERROR: path and string content are required"
        resolved = self._resolve_inside(raw)
        if resolved is None:
            return f"ERROR: path escapes the worktree: {raw}"
        before = (
            resolved.read_text(encoding="utf-8", errors="replace")
            if resolved.is_file()
            else None
        )
        rel_w = self._rel(resolved)
        refusal = self._collapse_write_refusal(rel_w)
        if refusal is None:
            refusal = self._attr_write_refusal(rel_w, before, content)
        if refusal is not None:
            return refusal
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        status = self._compile_check(resolved, content)
        self._record_write(resolved, content, status, before)
        result = (
            f"wrote {self._rel(resolved)} ({len(content.encode())} bytes); "
            f"py_compile: {status}"
        )
        if before is not None:
            diff = _line_diff(
                before, content, self.config.edit_diff_max_lines
            )
            if diff:
                result += f"\ndiff of the overwrite:\n{diff}"
        return result

    def _tool_edit(self, args: dict[str, Any]) -> str:
        raw = str(args.get("path", ""))
        old = args.get("old_text")
        new = args.get("new_text")
        if not raw or not isinstance(old, str) or not isinstance(new, str):
            return "ERROR: path, old_text and new_text are required"
        resolved = self._resolve_inside(raw)
        if resolved is None:
            return f"ERROR: path escapes the worktree: {raw}"
        if not resolved.is_file():
            return f"ERROR: no such file: {self._rel(resolved)}"
        text = resolved.read_text(encoding="utf-8", errors="replace")
        count = text.count(old)
        if count == 0:
            # Fuzz feedback: nearest-match context, not a bare failure.
            lines = text.splitlines()
            probe = old.strip().splitlines()[0] if old.strip() else ""
            best_i, best_ratio = -1, 0.0
            for i, line in enumerate(lines):
                ratio = difflib.SequenceMatcher(None, probe, line.strip()).ratio()
                if ratio > best_ratio:
                    best_i, best_ratio = i, ratio
            if best_i >= 0 and best_ratio > 0.4:
                lo, hi = max(0, best_i - 3), min(len(lines), best_i + 4)
                context = "\n".join(
                    f"{j + 1}: {lines[j]}" for j in range(lo, hi)
                )
                return (
                    f"ERROR: old_text not found in {self._rel(resolved)}. "
                    f"Nearest match (ratio {best_ratio:.2f}) context:\n{context}\n"
                    "Re-read the file and anchor on exact text."
                )
            return (
                f"ERROR: old_text not found in {self._rel(resolved)} and no "
                "near match; re-read the file before editing."
            )
        if count > 1:
            return (
                f"ERROR: old_text occurs {count} times in "
                f"{self._rel(resolved)}; include more context to anchor uniquely."
            )
        updated = text.replace(old, new, 1)
        rel_e = self._rel(resolved)
        refusal = self._collapse_write_refusal(rel_e)
        if refusal is None:
            refusal = self._attr_write_refusal(rel_e, text, updated)
        if refusal is not None:
            return refusal
        resolved.write_text(updated, encoding="utf-8")
        status = self._compile_check(resolved, updated)
        self._record_write(resolved, updated, status, text)
        result = f"edited {self._rel(resolved)}; py_compile: {status}"
        diff = _line_diff(text, updated, self.config.edit_diff_max_lines)
        if diff:
            result += f"\ndiff of the change:\n{diff}"
        return result

    def _module_exists(self, dotted: str) -> bool:
        """Whether a dotted command target names a real module.

        Unittest targets may be class/method-qualified
        (``tests.test_thing.T.test_ok``). Resolve the longest
        existing module-file prefix before judging invention; run
        62's three events were exactly that false-positive shape.
        A package prefix alone does not rescue a missing submodule
        (``freetalon.nope_xyz`` remains invented), unless the next
        component is a top-level name defined/imported by the
        package ``__init__``.
        """
        parts = dotted.split(".")
        top = parts[0]
        if top in sys.stdlib_module_names:
            return True
        for prefix_len in range(len(parts), 0, -1):
            candidate = self.worktree.joinpath(*parts[:prefix_len])
            if candidate.with_suffix(".py").is_file():
                return True
            init = candidate / "__init__.py"
            if not init.is_file():
                continue
            if prefix_len == len(parts):
                return True
            try:
                tree = ast.parse(
                    init.read_text(encoding="utf-8", errors="replace")
                )
            except (OSError, SyntaxError):
                continue
            exported: set[str] = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    exported.add(node.name)
                elif isinstance(node, ast.Assign):
                    exported.update(
                        target.id
                        for target in node.targets
                        if isinstance(target, ast.Name)
                    )
                elif isinstance(node, ast.AnnAssign) and isinstance(
                    node.target, ast.Name
                ):
                    exported.add(node.target.id)
                elif isinstance(node, ast.Import):
                    exported.update(
                        alias.asname or alias.name.split(".")[0]
                        for alias in node.names
                    )
                elif isinstance(node, ast.ImportFrom):
                    exported.update(
                        alias.asname or alias.name for alias in node.names
                    )
            if parts[prefix_len] in exported:
                return True
        # Installed / venv modules are knowable only by trying; only
        # project-shaped names (a top-level package dir in the
        # worktree) are judged invented when no module prefix or
        # package export resolves.
        return not (self.worktree / top).is_dir()

    def _no_write_streak(self) -> int | None:
        """Turns since the last write/edit; None before the first write."""
        if self._last_write_turn is None:
            return None
        streak = self.turn - self._last_write_turn
        self._max_no_write_streak = max(self._max_no_write_streak, streak)
        return streak

    def _latch_escalation(self) -> None:
        """Latch tool restriction when either consecutive counter
        reaches its threshold: refusals, or failures of any kind
        (Round A steal #2). A successful write/edit clears the
        latch in _record_write; nothing else does."""
        if self._refusal_escalation_active:
            return
        refusal_threshold = self.config.refusal_escalation_threshold
        failure_threshold = self.config.failure_escalation_threshold
        refusals_hit = (
            refusal_threshold > 0
            and self._consecutive_refusals >= refusal_threshold
        )
        failures_hit = (
            failure_threshold > 0
            and self._consecutive_failures >= failure_threshold
        )
        if not (refusals_hit or failures_hit):
            return
        self._refusal_escalation_active = True
        self._refusal_escalations += 1
        self._trace(
            "refusal_escalation",
            source="refusals" if refusals_hit else "failures",
            consecutive_refusals=self._consecutive_refusals,
            consecutive_failures=self._consecutive_failures,
        )

    def _note_failure(self, kind: str) -> None:
        """One consecutive-failure increment (Round A steal #2:
        Cline's MistakeTracker -- any error class, one counter,
        reset on any success, feeding the escalation latch)."""
        self._consecutive_failures += 1
        self._max_consecutive_failures = max(
            self._max_consecutive_failures, self._consecutive_failures
        )
        self._trace(
            "failure",
            kind=kind,
            consecutive_failures=self._consecutive_failures,
        )
        self._latch_escalation()

    def _note_success(self) -> None:
        self._consecutive_failures = 0

    def _record_malformed(self, name: str, reason: str, result: str) -> None:
        """Stamp a malformed tool call and feed the failure counter
        (steals #1/#2: Cline records invalid_tool_call as a mistake
        class; the call itself never executes)."""
        self.malformed_tool_calls.append(
            {
                "turn": self.turn,
                "tool": name,
                "reason": reason,
                "error": result[:300],
            }
        )
        self._trace(
            "malformed_tool_call",
            tool=name,
            reason=reason,
            error=result[:300],
        )
        self._note_failure("invalid_tool_call")

    def _signature_streak(self, signature: str) -> int:
        """Identical-result streak recorded for a call signature.

        Round A steal #3 (Cline loop-detection scope, OpenCode
        granularity): per-signature across the whole run -- calls
        with other signatures interleaved do not reset it; only a
        differing result for the same signature does.
        """
        entry = self._signature_results.get(signature)
        return int(entry["streak"]) if entry is not None else 0

    def _record_signature_result(self, signature: str, result: str) -> None:
        result_hash = hashlib.sha256(result.encode()).hexdigest()
        entry = self._signature_results.get(signature)
        if entry is not None and entry["result_hash"] == result_hash:
            entry["streak"] = int(entry["streak"]) + 1
        else:
            self._signature_results[signature] = {
                "streak": 1,
                "result_hash": result_hash,
            }

    def _derive_breaker_file(self) -> tuple[str | None, str | None]:
        """Round N+5 (N+5.1): derive the implicated file when
        neither an edit-only restriction nor a collapsed
        signature stands. Sources, in order: the most recent
        gate's implicated files (store / wire / ingest-text /
        mid-battery disconnect gates, latest turn wins; a
        standing construction gate counts as the current gate),
        then the most-edited written file. Returns
        (file, source) or (None, None)."""
        candidates: list[tuple[int, list[str], str]] = []
        for event in self.store_signature_gates:
            files = event.get("implicated_files") or []
            if files:
                candidates.append(
                    (int(event.get("turn", 0)), list(files),
                     "store_gate"))
        for event in self.wire_signature_gates:
            files = event.get("implicated_files") or []
            if files:
                candidates.append(
                    (int(event.get("turn", 0)), list(files),
                     "wire_gate"))
        for event in self.ingest_text_gates:
            files = event.get("implicated_files") or []
            if files:
                candidates.append(
                    (int(event.get("turn", 0)), list(files),
                     "ingest_text_gate"))
        for event in self.mid_battery_disconnects:
            files = event.get("implicated_files") or []
            if files:
                candidates.append(
                    (int(event.get("turn", 0)), list(files),
                     "disconnect_gate"))
        if candidates:
            candidates.sort(key=lambda c: c[0])
            _turn, files, source = candidates[-1]
            return files[0], source
        if self._construction_gate_files:
            return sorted(self._construction_gate_files)[0], \
                "construction_gate"
        # The most-edited fallback applies only once a gate has
        # stood this run (the priced shapes, 138/141, both had
        # gates whose files the chain above reads first). A
        # refusal loop in a run where no gate ever stood has no
        # implicated file to derive: the attempt is recorded as
        # a no-file attempt and the streak resets (N+5.1), but
        # the breaker does not invent a restriction from raw
        # write counts alone.
        gate_stood = bool(
            self.store_signature_gates or self.wire_signature_gates
            or self.ingest_text_gates or self.mid_battery_disconnects
            or self.store_collapse_events or self.bundle_gate_removals)
        if not gate_stood:
            return None, None
        if self._write_counts:
            return self._write_counts.most_common(1)[0][0], \
                "most_edited_file"
        if self._files_written:
            return list(self._files_written)[-1], "most_edited_file"
        return None, None

    def _standing_collapse_file(self) -> str | None:
        """Round N+6 (N+6.2): the file implicated by a standing
        collapsed store signature, in either of its live forms --
        the signature record itself (subject to its expiry act
        in _collapse_active) or the collapse watch armed the
        same turn the collapse was created. Run 143's breaker
        derived server.py from a gate while the collapse that
        terminated the run implicated store.py: the two windows
        ran concurrently (both t23->t26) aimed at different
        files, so neither act could convert."""
        collapsed = self._collapse_active()
        if collapsed is not None:
            return collapsed["file"]
        if self._collapse_watch is not None:
            return self._collapse_watch["file"]
        return None

    def _cohere_breaker_with_collapse(self, collapse_file: str) -> None:
        """Round N+6 (N+6.2): a collapse created while a breaker
        restriction stands on a DIFFERENT file re-points the
        restriction at the collapsed file in the same turn (the
        143 shape when the collapse is created after the breaker
        fired within the turn). The re-point is recorded, and
        the standing breaker event's file is amended with its
        original file stamped as cohered_from_file, so the run
        record never shows a breaker aimed away from the
        collapse that terminated the run."""
        if self._breaker_file is None:
            return
        if self.turn > self._breaker_until_turn:
            return
        if self._breaker_file == collapse_file:
            return
        event = {
            "turn": self.turn,
            "breaker_file": self._breaker_file,
            "collapse_file": collapse_file,
            "action": "breaker_file_cohered_to_collapse",
        }
        self._breaker_file = collapse_file
        if self.refusal_breaker_events:
            last = self.refusal_breaker_events[-1]
            if last.get("file") == event["breaker_file"]:
                last["file"] = collapse_file
                last["cohered_from_file"] = event["breaker_file"]
        self.breaker_coherence_events.append(event)
        self._trace("refusal_breaker_file_cohered", **event)

    def _record_restriction_coherence(
        self, source: str, from_file: str, collapse_file: str,
        action: str,
    ) -> None:
        """Round N+7 (N+7.1): one coherence record for any
        restriction source re-pointed at a standing collapse.
        Run 147's breaker and run 149's starvation restriction
        each held a target that conflicted with the collapse
        that terminated the run; every re-point, whichever
        source fired it, lands in this one ledger (the N+6
        breaker ledger is kept alongside for the breaker)."""
        event = {
            "turn": self.turn,
            "source": source,
            "from_file": from_file,
            "collapse_file": collapse_file,
            "action": action,
        }
        self.restriction_coherence_events.append(event)
        self._trace("restriction_file_cohered", **event)

    def _cohere_restrictions_with_collapse(
        self, collapse_file: str
    ) -> None:
        """Round N+7 (N+7.1): a collapse created while ANY
        restriction stands on a different file re-points that
        restriction the same turn -- the breaker (N+6.2, kept)
        and the probe-starvation restriction (run 149: the
        starvation defect pinned server.py at t15, the t15
        collapse demanded store.py, and only the breaker's
        coherence path existed, so the starvation restriction
        was never re-pointed and the run died at t18)."""
        self._cohere_breaker_with_collapse(collapse_file)
        starved = self._starvation_restriction_file
        if starved is None or starved == collapse_file:
            return
        self._starvation_restriction_file = collapse_file
        if self._edit_only_file == starved:
            self._edit_only_file = collapse_file
        if self.probe_starvation_events:
            last = self.probe_starvation_events[-1]
            if last.get("file") == starved:
                last["file"] = collapse_file
                last["cohered_from_file"] = starved
        self._record_restriction_coherence(
            "probe_starvation", starved, collapse_file,
            "restriction_cohered_to_collapse_at_collapse_creation")

    def _fire_refusal_breaker(
        self, key: str, *, global_trigger: bool = False
    ) -> bool:
        """Round N+4 (N+4.2): refusal-loop breaker. On the 3rd
        consecutive refusal of the IDENTICAL call, the machinery
        substitutes the one permitted act itself: it re-issues
        the implicated file's store + wire re-probes (executed
        here, not offered) and restricts the model's tool
        surface for the next 3 turns to write/edit on the
        implicated file only (enforced in run()'s dispatch).
        136 burned 36 consecutive repeat_call refusals; a loop
        now becomes machinery-executed re-probes at refusal 3.

        Round N+5 (N+5.1): the breaker fires on >= 3, and it
        cannot disarm itself. At 13e3e86 the guard was == 3 and
        the no-implicated-file return left the streak standing,
        so after its first miss the streak climbed 4, 5, ... 31
        and the guard could never be satisfied again (runs 138
        and 141: 65 loop turns, breaker 0). Now the streak is
        reset on EVERY fire attempt -- including a
        no-implicated-file attempt -- and when no restriction
        stands the implicated file is DERIVED (most recent
        gate's implicated files, else the most-edited written
        file), so the priced loop shape always has a file.

        Round N+6 (N+6.1): the breaker ALSO attempts on the
        GLOBAL consecutive-refusal streak (global_trigger=True,
        driven from _refuse): run 142 reached global consecutive
        3 on three DISTINCT repeat_run calls and the
        per-identical-call keying left the breaker silent. The
        global path does not touch the per-key streak. Returns
        True when an attempt was made (event or no-file).

        Round N+6 (N+6.2): when a collapsed store signature
        stands, its file IS the breaker's implicated file --
        ahead of a standing edit-only restriction and ahead of
        gate derivation -- so the breaker window and the
        collapse window never aim at different files."""
        if not global_trigger and self._refusal_key_streak < 3:
            return False
        if not global_trigger:
            # Reset on every attempt, before any return path: a
            # missed attempt re-arms the breaker for the next 3.
            self._refusal_key_streak = 0
            self._last_refusal_key = None
        trigger = (
            "global_consecutive_streak" if global_trigger
            else "identical_call")
        implicated = self._standing_collapse_file()
        derived_from = "collapsed_signature" if implicated else None
        if implicated is None and self._edit_only_file:
            implicated = self._edit_only_file
            derived_from = "edit_only_file"
        if implicated is None:
            implicated, derived_from = self._derive_breaker_file()
        if implicated is None:
            event = {
                "turn": self.turn, "file": None,
                "action": "breaker_attempt_no_implicated_file",
                "key": str(key)[:16],
                "trigger": trigger,
            }
            self.refusal_breaker_no_file_attempts.append(event)
            self._trace("refusal_breaker_no_implicated_file", **event)
            return True
        reprobes = []
        try:
            self._tool_store_probe()
            reprobes.append("store")
        except Exception:
            pass
        try:
            self._tool_probe({})
            reprobes.append("wire")
        except Exception:
            pass
        # Round N+7 (N+7.1): re-resolve at FIRE time, after the
        # reprobes. Run 147's collapse was created BY this
        # breaker's own store reprobe (trace lines 90-93) after
        # the pre-reprobe resolution had already derived
        # server.py from the ingest-text gate, so the stamped
        # event (line 96) aimed the restriction at server.py
        # while the standing collapse demanded store.py. The
        # resolution that governs the fire is the one taken
        # when the restriction actually lands.
        collapse_now = self._standing_collapse_file()
        if collapse_now is not None and collapse_now != implicated:
            self.breaker_coherence_events.append({
                "turn": self.turn,
                "breaker_file": implicated,
                "collapse_file": collapse_now,
                "action": "breaker_file_cohered_to_collapse",
            })
            self._record_restriction_coherence(
                "refusal_breaker", implicated, collapse_now,
                "restriction_cohered_to_collapse_at_fire_time")
            implicated = collapse_now
            derived_from = "collapsed_signature"
        self._breaker_file = implicated
        self._breaker_until_turn = self.turn + 3
        event = {
            "turn": self.turn, "file": implicated,
            "reprobes": reprobes,
            "restricted_until_turn": self._breaker_until_turn,
            "key": str(key)[:16],
            "derived_from": derived_from,
            "trigger": trigger,
        }
        self.refusal_breaker_events.append(event)
        self._trace("refusal_loop_breaker", **event)
        return True

    def _remaining_turns(self) -> int:
        return self.config.max_turns - self.turn

    def _execute_late_act(
        self, act: str, expires_turn: int,
        terminal_fn,
    ) -> bool:
        """Round N+5 (N+5.3): late acts land inside the budget
        or not at all. A collapse watch, bundle auto-collapse,
        or late-gate termination whose window would expire PAST
        the turn budget executes its terminal act immediately
        at fire time when <= 3 turns remain, instead of expiring
        unused beyond the budget (run 138: the N+4.5 collapse
        expired at t66 of a 60-turn budget and the N+4.4
        terminal gate fired on the final turn; both converted
        nothing). The executed result is stored and picked up
        by run()'s terminal chain in the same turn."""
        if self._late_terminal_result is not None:
            return False
        if self._remaining_turns() > 3:
            return False
        if expires_turn <= self.config.max_turns:
            return False
        # The terminal act is executed only now, at fire time:
        # terminal_fn is a callable precisely so a non-late
        # firing never consumes the act it merely names.
        terminal = terminal_fn()
        if terminal is None:
            return False
        self._late_terminal_result = terminal
        event = {
            "turn": self.turn, "act": act,
            "expires_turn": expires_turn,
            "max_turns": self.config.max_turns,
            "action": "late_act_executed_immediately_at_fire",
        }
        self.late_act_events.append(event)
        self._trace("late_act_executed_immediately", **event)
        return True

    def _collapse_terminal(
        self, force: bool = False
    ) -> tuple[str, str] | None:
        """Round N+4 (N+4.1): the (terminal, detail) for a
        collapse window that closed with no repair edit -- the
        run ends banking partial state instead of expiring the
        collapse unused or burning to budget. Round N+5
        (N+5.3): force=True executes the termination at fire
        time when the window would expire past the budget."""
        if self._collapse_watch is None or self._collapse_terminated:
            return None
        if not force and self.turn - self._collapse_watch["turn"] < 3:
            return None
        self._collapse_terminated = True
        watch = self._collapse_watch
        self._collapse_watch = None
        event = {
            "turn": self.turn, "exception": watch["exception"],
            "file": watch["file"],
            "collapse_turn": watch["turn"],
            "action": "collapse_window_terminated",
            "immediate_late_act": bool(force),
        }
        self.collapse_execution_events.append(event)
        self._trace("store_collapse_window_terminated", **event)
        detail = (
            "[machinery collapse-window termination (N+4.1): "
            "the collapsed store signature (" + watch["exception"]
            + ") fired at turn " + str(watch["turn"]) + " and no "
            "edit landed in " + watch["file"] + " within 3 turns; "
            "the collapse does not expire unused -- the run ends "
            "here with partial state banked -- files written: "
            + (", ".join(sorted(self._files_written)) or "(none)")
            + "]")
        return "budget", detail

    def _refuse(
        self,
        kind: str,
        message: str,
        *,
        run_hash: str | None = None,
        call_hash: str | None = None,
    ) -> tuple[str, list[int]]:
        # A refused run_commands call is recorded in the repeat
        # tracker exactly like an executed one. Rotation 58-61 root
        # defect: _last_run_hash was set only on execution, so an
        # identical refused call (run 61, turns 26-60) never became
        # a repeat and looped into 35 refusals.
        if run_hash is not None:
            self._last_run_hash = run_hash
            self._write_since_run = False
            self._refused_call_hashes.add(run_hash)
        if call_hash is not None:
            self._refused_call_hashes.add(call_hash)
        # Round N+4 (N+4.2): per-identical-call refusal streak.
        _rkey = call_hash or run_hash or kind
        if _rkey == self._last_refusal_key:
            self._refusal_key_streak += 1
        else:
            self._last_refusal_key = _rkey
            self._refusal_key_streak = 1
        attempted = False
        if self._refusal_key_streak >= 3:
            attempted = self._fire_refusal_breaker(_rkey)
        self._consecutive_refusals += 1
        # Round N+6 (N+6.1): the breaker also attempts on the
        # GLOBAL consecutive-refusal streak, regardless of key
        # identity. Run 142 reached global consecutive 3 (t34) on
        # three DISTINCT repeat_run calls and the per-key keying
        # left the breaker silent. Any attempt on either path
        # restarts the global streak; a write resets it with the
        # consecutive counter (see _record_write).
        if attempted:
            self._global_refusal_streak = 0
        else:
            self._global_refusal_streak += 1
            if self._global_refusal_streak >= 3:
                self._global_refusal_streak = 0
                self._fire_refusal_breaker(
                    _rkey, global_trigger=True)
        self._max_consecutive_refusals = max(
            self._max_consecutive_refusals, self._consecutive_refusals
        )
        self._note_failure("refusal")
        self.refusals.append(
            {
                "turn": self.turn,
                "kind": kind,
                "consecutive_refusals": self._consecutive_refusals,
                "escalation_active": self._refusal_escalation_active,
            }
        )
        self._trace(
            "refusal",
            kind=kind,
            consecutive_refusals=self._consecutive_refusals,
            escalation_active=self._refusal_escalation_active,
        )
        return message, [126]

    # -- task-target accounting (B6) --------------------------------

    def _write_target_class(
        self, rel: str, before: str | None
    ) -> str:
        """Classify a write/edit target: own_test / on_target /
        off_target_test / off_target.

        On-target = goal-named, inside a goal-named package, a
        file this run already wrote, or a file this call creates.
        What remains is a PRE-EXISTING file the task never named
        -- run 73's drift shape (edits to the look-alike
        tests/test_backlog_155.py). Only pre-existing files can be
        off-target; the run's own new files are its own work by
        construction.
        """
        if rel in self._own_test_files \
                or rel in self._own_test_candidates():
            return "own_test" if _is_test_path(rel) else "on_target"
        if rel in self._files_written or before is None:
            return "on_target"
        if rel in self._goal_named_paths():
            return "on_target"
        for directory in self._goal_named_dirs():
            if rel.startswith(directory.rstrip("/") + "/"):
                return "on_target"
        if _is_test_path(rel):
            return "off_target_test"
        return "off_target"

    def _own_test_display(self) -> str:
        if self._own_test_files:
            return sorted(self._own_test_files)[0]
        candidates = sorted(self._own_test_candidates())
        if candidates:
            return candidates[0]
        return "a new test file of your own under tests/"

    def _off_target_write_gate(
        self, args: dict[str, Any]
    ) -> tuple[str, list[int]] | None:
        """B6(a): the first write/edit to an existing test file
        that is not the run's own test file is refused once, with
        a redirect naming the own-test path; other off-target
        writes are stamped, not refused (reporting, not gating).
        Returns a refusal tuple or None to let the call proceed.
        """
        raw = str(args.get("path", ""))
        if not raw:
            return None
        resolved = self._resolve_inside(raw)
        if resolved is None:
            return None
        rel = self._rel(resolved)
        before: str | None = None
        if resolved.is_file():
            try:
                before = resolved.read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                before = None
        target_class = self._write_target_class(rel, before)
        if target_class == "off_target_test":
            self.off_target_events.append(
                {"turn": self.turn, "kind": "write", "path": rel}
            )
            self._trace("off_target", kind="write", path=rel)
            if rel in self._off_target_write_refused:
                return None
            self._off_target_write_refused.add(rel)
            return self._refuse(
                "off_target_write",
                f"[refused by machinery: {rel} is a pre-existing "
                "test file that is not this task's own test file. "
                "Tests written there overwrite another task's "
                "tests (run 73 wrote its contract tests into "
                "tests/test_backlog_155.py this way). Write your "
                f"tests in {self._own_test_display()} instead. "
                "This refusal fires once per file; later attempts "
                "are stamped off-target, not refused.]",
            )
        if target_class == "off_target" \
                and rel not in self._off_target_stamped:
            self._off_target_stamped.add(rel)
            self.off_target_events.append(
                {"turn": self.turn, "kind": "write", "path": rel}
            )
            self._trace("off_target", kind="write", path=rel)
        return None

    def _test_command_off_target(
        self, command: str
    ) -> str | None:
        """The pre-existing non-own test file a test command
        targets, if any (B6): unittest module targets and direct
        test-file invocations, resolved against the worktree."""
        candidates: list[str] = []
        for dotted in _command_modules(command):
            candidates.append("/".join(dotted.split(".")) + ".py")
        for match in re.finditer(r"[\w./-]*test_\w+\.py", command):
            candidates.append(match.group(0).lstrip("./"))
        own = self._own_test_files | self._own_test_candidates()
        for rel in candidates:
            if rel in own or rel in self._files_written:
                continue
            if not _is_test_path(rel):
                continue
            resolved = self._resolve_inside(rel)
            if resolved is not None and resolved.is_file():
                return rel
        return None

    # -- verification-scope guard (B2) -------------------------------

    def _full_suite_gate(
        self, command: str, run_hash: str
    ) -> tuple[str, list[int]] | None:
        """B2: at most one executed full-suite run per no-write
        streak. The second is refused with the baseline offer;
        the third executes the machinery baseline INSTEAD of the
        suite and returns its named pre-existing failures; later
        ones are refused citing the baseline. None = proceed.
        """
        if self._full_suite_streak_key != self._last_write_turn:
            self._full_suite_streak_key = self._last_write_turn
            self._full_suite_count_in_streak = 0
            self._full_suite_offered = False
            self._full_suite_baseline = None
        baseline = self._full_suite_baseline
        if baseline is not None:
            return self._refuse(
                "full_suite",
                "[refused by machinery: full-suite runs are "
                "closed for the rest of this no-write streak. The "
                "machinery baseline for this streak already ran: "
                f"{baseline['summary_line']} Run your task's own "
                f"tests ({self._own_test_display()}), edit a "
                "file, or submit.]",
                run_hash=run_hash,
            )
        if self._full_suite_count_in_streak >= 1 \
                and self._full_suite_offered:
            return self._execute_baseline(command), [0]
        if self._full_suite_count_in_streak >= 1:
            self._full_suite_offered = True
            return self._refuse(
                "full_suite",
                "[refused by machinery: this is the second "
                "full-suite run in this no-write streak. A "
                "whole-repo result mixes failures that pre-date "
                "your changes with yours and cannot guide the "
                "task. Machinery offers a one-shot baseline "
                "comparison instead: re-issue the same full-suite "
                "command and machinery will run it with your "
                "changes stashed, returning by name the failures "
                "that pre-date your changes. Until then, run your "
                f"task's own tests ({self._own_test_display()}), "
                "edit a file, or submit.]",
                run_hash=run_hash,
            )
        return None

    def _run_env(self) -> dict[str, str]:
        """The environment run_commands and machinery executions
        share: worktree on PYTHONPATH, harness interpreter first
        on PATH (rotation 54-57 evidence)."""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.worktree) + os.pathsep \
            + env.get("PYTHONPATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        interpreter_dir = str(Path(sys.executable).resolve().parent)
        env["PATH"] = interpreter_dir + os.pathsep + env.get("PATH", "")
        return env

    def _execute_baseline(self, command: str) -> str:
        """Machinery-executed baseline comparison (B2): stash the
        run's changes (untracked included), run the suite on the
        untouched tree, restore. The result names the failures
        that pre-date the run's changes. One shot per no-write
        streak; the model's own denylist still forbids the MODEL
        from stashing -- this is machinery, invoked by machinery,
        for attribution.

        Round C: the baseline runs the B3-NORMALIZED core command
        with full capture, never the model's command verbatim.
        Rotation 74-77's baselines all reported 0 pre-existing
        failures because the model's shaping (`| tail -15`) was
        part of the executed command: the FAIL lines scrolled out
        of the captured window before extraction, and a baseline
        whose value is complete output cannot inherit a shaped
        view of it.
        """
        env = self._run_env()
        core_command = _normalize_run_command(command) or command
        record: dict[str, Any] = {
            "turn": self.turn,
            "command": command,
            "executed_command": core_command,
            "capture": "full",
            "available": False,
            "preexisting_failures": [],
            "timed_out": False,
            "restored": True,
        }

        def git(*git_args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["git", "-C", str(self.worktree), *git_args],
                capture_output=True, text=True, env=env, timeout=60,
            )

        def suite_output() -> tuple[str, bool]:
            try:
                proc = subprocess.run(
                    ["bash", "-lc", core_command],
                    cwd=self.worktree, env=env,
                    capture_output=True, text=True,
                    timeout=self.config.run_command_timeout,
                )
                return (proc.stdout or "") + (proc.stderr or ""), False
            except subprocess.TimeoutExpired as exc:
                out = exc.stdout or ""
                err = exc.stderr or ""
                if isinstance(out, bytes):
                    out = out.decode("utf-8", "replace")
                if isinstance(err, bytes):
                    err = err.decode("utf-8", "replace")
                return out + err, True

        try:
            inside = git("rev-parse", "--is-inside-work-tree")
        except (OSError, subprocess.TimeoutExpired):
            inside = None
        if inside is None or inside.stdout.strip() != "true":
            record["reason"] = "worktree is not a git checkout"
            self.baseline_comparisons.append(record)
            self._full_suite_baseline = {
                **record,
                "summary_line": (
                    "baseline unavailable (not a git checkout); "
                    "pre-existing failures cannot be separated "
                    "from yours by machinery."
                ),
            }
            self._trace("baseline_comparison", **record)
            return (
                "[machinery baseline unavailable: this worktree "
                "is not a git checkout, so failures pre-dating "
                "your changes cannot be separated from yours. "
                "Full-suite runs stay refused for this streak; "
                "run your task's own tests instead.]"
            )
        stash = git(
            "stash", "push", "--include-untracked",
            "-m", "freetalon-toolloop-baseline",
        )
        stashed = "No local changes" not in (stash.stdout or "")
        try:
            body, timed_out = suite_output()
        finally:
            if stashed:
                pop = git("stash", "pop")
                record["restored"] = pop.returncode == 0
        names = sorted({
            match.group(1)
            for match in re.finditer(
                r"^(?:FAIL|ERROR): (\S+)", body, re.MULTILINE)
        } | {
            match.group(1)
            for match in re.finditer(
                r"^FAILED (\S+)", body, re.MULTILINE)
        })
        record.update({
            "available": True,
            "preexisting_failures": names[:50],
            "timed_out": timed_out,
        })
        listing = ", ".join(names[:12]) if names else "none"
        if len(names) > 12:
            listing += f" (+{len(names) - 12} more)"
        record["summary_line"] = (
            f"{len(names)} failing tests pre-date your changes: "
            f"{listing}."
        )
        self.baseline_comparisons.append(record)
        self._full_suite_baseline = record
        self._trace("baseline_comparison", **record)
        restore_note = (
            "" if record["restored"]
            else " WARNING: restoring your changes failed; check "
                 "git stash before continuing."
        )
        timeout_note = (
            " (the baseline run hit the command timeout; the "
            "list covers the output produced)" if timed_out else ""
        )
        return (
            "[machinery baseline comparison: your changes were "
            "stashed, the suite's core command ran on the "
            "untouched tree with full output capture "
            "(output-shaping pipes removed), and your changes "
            "were restored. "
            f"{record['summary_line']} Failures NOT in this list "
            "are yours to fix. Full-suite runs are refused for "
            "the rest of this streak; run your task's own tests."
            f"{timeout_note}{restore_note}]"
        )

    def _tool_run(self, args: dict[str, Any]) -> tuple[str, list[int]]:
        commands = args.get("commands") or []
        if isinstance(commands, str):
            commands = [commands]
        commands = [str(c) for c in commands]
        run_hash = hashlib.sha256(
            json.dumps(commands).encode()
        ).hexdigest()
        # Denylist preflight: refuse the whole call before any
        # command executes, so a work-destroying command later in
        # the list cannot ride behind harmless ones (and a compound
        # `git stash && unittest` never partially runs).
        for command in commands:
            denied = next(
                (p.pattern for p in _DENY_PATTERNS if p.search(command)), None
            )
            if denied:
                return self._refuse(
                    "denylist",
                    f"[refused by machinery denylist: {denied} -- "
                    "this command is not available in the loop. Edit "
                    "files directly with edit_file/write_file, run "
                    "tests, or call submit_and_exit / give_up.]",
                    run_hash=run_hash,
                )
        # Verification-scope guard (B2): a call carrying a
        # full-suite command is gated as a whole, like the
        # denylist -- runs 70/72 spent 20+ turns re-running the
        # whole repo suite after one run surfaced pre-existing
        # failures in modules the task never touched.
        full_suite = next(
            (c for c in commands if _is_full_suite_command(c)), None
        )
        if full_suite is not None:
            gated = self._full_suite_gate(full_suite, run_hash)
            if gated is not None:
                return gated
        # Repetition refusal: an identical run_commands call with no
        # intervening write/edit cannot produce new information
        # (run 52: one grep issued 39 times, turns 22-60). Refusal
        # does not reset the tracker, so further repeats refuse too;
        # any write/edit re-arms the command.
        if run_hash == self._last_run_hash and not self._write_since_run:
            return self._refuse(
                "repeat_run",
                "[refused by machinery: identical run_commands call with "
                "no file edited since it last ran -- nothing on disk "
                "changed, so the result cannot change. Edit a file "
                "(edit_file/write_file), run a different check, or call "
                "submit_and_exit / give_up.]",
                run_hash=run_hash,
            )
        # Test-channel refusals (rotation 54-57): with exploration
        # closed, runs 54/57 burned their streaks on test re-runs
        # instead -- 22/15 executions, run 54 byte-identical results
        # turns 50-60, no edit, no submit. A result plateau (last N
        # test results identical) or the per-streak test cap refuses
        # further test commands until a write/edit or submission.
        # Plateau is checked first: it is the more specific signal.
        if any(_TEST_COMMAND_RE.search(c) for c in commands):
            hashes = self._test_result_hashes
            repeats = self.config.test_plateau_repeats
            if (
                repeats > 0
                and len(hashes) >= repeats
                and len(set(hashes[-repeats:])) == 1
            ):
                return self._refuse(
                    "test_plateau",
                    f"[refused by machinery: the last {repeats} test "
                    "executions returned identical results and no file "
                    "has been edited since. Re-running tests cannot "
                    "change the outcome. Edit a file (edit_file/"
                    "write_file) to fix what the results show, or call "
                    "submit_and_exit -- submitting with partial checks "
                    "passing beats exhausting the turn budget.]",
                    run_hash=run_hash,
                )
            if self._tests_since_write >= self.config.test_streak_cap:
                return self._refuse(
                    "test_streak",
                    "[refused by machinery: "
                    f"{self._tests_since_write} test executions since "
                    "your last edit, with no file changed between "
                    "them. The results you have are the information "
                    "available; convert them into an edit_file/"
                    "write_file change, or call submit_and_exit -- "
                    "submitting with partial checks passing beats "
                    "exhausting the turn budget.]",
                    run_hash=run_hash,
                )
        # Exploration refusal: after a long no-write streak (run 50:
        # ~26 turns paging unrelated source via sed/grep after its
        # last write) or in the endgame, non-test commands are
        # refused. The productive cycle is edit, test, edit.
        streak = self._no_write_streak()
        exploration_locked = (
            streak is not None and streak >= self.config.streak_refuse_turns
        ) or self.turn >= self.config.endgame_turn
        if exploration_locked and not any(
            _TEST_COMMAND_RE.search(c) for c in commands
        ):
            written = ", ".join(sorted(self._files_written)) or "(none)"
            return self._refuse(
                "exploration",
                f"[refused by machinery: turn {self.turn} of "
                f"{self.config.max_turns}, "
                + (
                    f"{streak} turns since your last edit. "
                    if streak is not None
                    else ""
                )
                + "Exploration commands are closed for the rest of "
                "this streak. Files you have written: "
                f"{written}. Your next call must be edit_file or "
                "write_file (fix what the tests or specification "
                "say is wrong), a test execution, or "
                "submit_and_exit. Submitting with partial checks "
                "passing beats exhausting the turn budget.]",
                run_hash=run_hash,
            )
        self._last_run_hash = run_hash
        self._write_since_run = False
        outputs: list[str] = []
        exit_codes: list[int] = []
        # Commands inherit the harness interpreter via _run_env:
        # rotation 54-57 runs each burned 4-8 turns discovering
        # that system python3 lacks project dependencies.
        env = self._run_env()
        for command in commands:
            command = str(command)
            is_test = bool(_TEST_COMMAND_RE.search(command))
            is_full_suite = bool(
                is_test and _is_full_suite_command(command)
            )
            off_target_path = (
                self._test_command_off_target(command)
                if is_test and not is_full_suite
                else None
            )
            if off_target_path is not None:
                # B6: a test execution against a pre-existing
                # non-own test file is stamped, not refused.
                self.off_target_events.append({
                    "turn": self.turn,
                    "kind": "test_execution",
                    "path": off_target_path,
                    "command": command,
                })
                self._trace(
                    "off_target", kind="test_execution",
                    path=off_target_path,
                )
            if is_test:
                self.test_executions += 1
                self._tests_since_write += 1
                self._max_tests_since_write = max(
                    self._max_tests_since_write, self._tests_since_write
                )
            if is_full_suite:
                self._full_suite_count_in_streak += 1
                self.full_suite_runs.append(
                    {"turn": self.turn, "command": command}
                )
                self._trace(
                    "full_suite_run", command=command,
                    streak_count=self._full_suite_count_in_streak,
                )
            for dotted in _command_modules(command):
                if not self._module_exists(dotted):
                    self.invented_module_events.append(
                        {"turn": self.turn, "module": dotted, "command": command}
                    )
                    self._trace(
                        "invented_module", module=dotted, command=command
                    )
            remaining = self.config.wall_seconds - (time.time() - self._started)
            timeout = max(
                0.05, min(self.config.run_command_timeout, remaining)
            )
            # Own process group per command: rotation 58-61 full-
            # suite discover timeouts orphaned grandchildren (PPID
            # 1, burning CPU in finished worktrees). On timeout the
            # whole group is killed, not just the shell.
            proc = subprocess.Popen(
                ["bash", "-lc", command],
                cwd=self.worktree,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                body = (stdout or "") + (stderr or "")
                code = proc.returncode
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
                stdout, stderr = proc.communicate()
                body = (stdout or "") + (stderr or "")
                body += f"\n[command timed out after {timeout:.0f}s; process group killed]"
                code = 124
            if "ModuleNotFoundError" in body or "No module named" in body:
                self._trace("module_not_found_observed", command=command)
            if is_test:
                # Plateau signal: result body + exit code, excluding
                # the echoed command line so flag variants of the
                # same run still compare equal.
                self._test_result_hashes.append(
                    hashlib.sha256(
                        f"{code}\n{body}".encode("utf-8", "replace")
                    ).hexdigest()
                )
                if not is_full_suite and off_target_path is None:
                    # B6: the machinery's own verdict from the
                    # last task-scoped test execution, and B4's
                    # executed verification when it lands after
                    # the submit gate fired.
                    verdict = _parse_test_verdict(body, code)
                    if verdict is not None:
                        verdict["turn"] = self.turn
                        verdict["command"] = command
                        self._last_task_test_verdict = verdict
                        divergence_note = (
                            self._check_verdict_divergence())
                        if divergence_note:
                            self._pending_machinery_notes.append(
                                divergence_note)
                        if self._submit_gate_fired:
                            self._submit_gate_verified = True
            if code != 0:
                self._failed_command_counts[command] += 1
            exit_codes.append(code)
            outputs.append(f"$ {command}\n[exit {code}]\n{body.rstrip()}")
        return _cap_head_tail("\n\n".join(outputs), RUN_OUTPUT_MAX_BYTES), exit_codes

    def _test_verdict_line(self) -> str:
        """One-line machinery verdict from the last executed
        task-scoped test run (B6b), or the fact that none ran."""
        verdict = self._last_task_test_verdict
        if verdict is None:
            return "no task-scoped test execution recorded this run"
        return (
            f"last task-scoped test execution turn "
            f"{verdict['turn']} ({verdict['command'][:80]}): "
            f"{verdict['ran']} tests run, "
            f"{verdict['failures']} failures, "
            f"{verdict['errors']} errors"
        )

    # -- submit gate ------------------------------------------------------

    _WIRE_LINE_RES = (
        # METHOD /path
        re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/\S+"),
        # content types / charsets
        re.compile(
            r"(content[- ]type|application/[\w.+-]+|text/plain|charset)",
            re.IGNORECASE,
        ),
        # status codes in response context, either order
        re.compile(
            r"\b(status|responds?|response|returns?|returned)\b[^\n]*"
            r"\b[1-5]\d\d\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b[1-5]\d\d\b[^\n]*"
            r"\b(status|responds?|response|returns?|returned)\b",
            re.IGNORECASE,
        ),
        # named routes / endpoints / paths
        re.compile(
            r"\b(route|endpoint|path|url)\b[^\n]*`?/[\w./{}<>-]+",
            re.IGNORECASE,
        ),
        # payload / body / header / field shape statements
        re.compile(
            r"\b(request body|response body|payload|header|query "
            r"parameter|field)\b[^\n]*[:`]",
            re.IGNORECASE,
        ),
        # JSON example field lines
        re.compile(r'^\s*"[\w-]+":'),
    )

    def _spec_sources(self) -> list[tuple[str, str]]:
        """Spec text sources for extraction: the goal text itself,
        goal-named .md files, and spec-like files the model read."""
        sources: list[tuple[str, str]] = [("goal", self.goal)]
        paths: list[str] = []
        for match in re.finditer(
            r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.md)(?![\w/-])",
            self.goal,
        ):
            if match.group(1) not in paths:
                paths.append(match.group(1))
        for rel in sorted(self._files_read):
            base = Path(rel).name.upper()
            if any(
                token in base
                for token in ("CONTRACT", "SPEC", "REQUIREMENT", "PROTOCOL")
            ) and rel not in paths:
                paths.append(rel)
        for rel in paths[:6]:
            resolved = self._resolve_inside(rel)
            if resolved is None or not resolved.is_file():
                continue
            try:
                text = resolved.read_text(
                    encoding="utf-8", errors="replace"
                )[:200_000]
            except OSError:
                continue
            sources.append((rel, text))
        return sources

    def _contract_clauses(self) -> list[dict[str, str]]:
        """Deterministic contract clauses from spec text (Round D).

        Same generic extraction family as the wire-format
        excerpts -- routes, content types, status codes, payload
        shapes -- but enumerated as a clause list the model must
        answer clause by clause at submit. No exam specifics:
        every clause is a spec line, with its source. Returns []
        when nothing wire-shaped is found, in which case the
        coverage hold does not fire.
        """
        clauses: list[dict[str, str]] = []
        seen: set[str] = set()
        total_chars = 0
        for label, text in self._spec_sources():
            for lineno, raw in enumerate(text.splitlines(), start=1):
                line = raw.strip()
                if not line or len(line) > 400:
                    continue
                if not any(r.search(line) for r in self._WIRE_LINE_RES):
                    continue
                key = re.sub(r"\s+", " ", line.lower())
                if key in seen:
                    continue
                seen.add(key)
                clause = {
                    "id": f"C{len(clauses) + 1}",
                    "source": f"{label}:{lineno}",
                    "text": line[:240],
                }
                clauses.append(clause)
                total_chars += len(clause["text"])
                if len(clauses) >= 48 or total_chars >= 5_000:
                    return clauses
        return clauses

    def _spec_wire_excerpts(self) -> list[str]:
        """Deterministic wire-format excerpts from spec text, as
        flat label:line strings (the pre-Round-D gate's shape)."""
        return [
            f"{clause['source']}: {clause['text']}"
            for clause in self._contract_clauses()
        ]

    _CLAUSE_RANGE_RE = re.compile(
        r"\bC(\d+)\s*[-\u2013]\s*C(\d+)\s*[:\-]?\s*([^\n;]*)"
    )
    _TEST_REF_RE = re.compile(r"[\w./\\-]+\.py|::|\btest_\w+")
    _UNTESTED_RE = re.compile(
        r"untested|not tested|no test|uncovered", re.IGNORECASE
    )

    def _coverage_mapping_present(self, summary: str) -> bool:
        """True when a submit summary answers the coverage demand
        at all -- any clause id cited, ranged, or marked."""
        return bool(re.search(r"\bC\d+\b", summary))

    def _parse_coverage(self, summary: str) -> dict[str, Any]:
        """Parse the confirming submit's coverage mapping.

        Per clause: cited (a test reference follows the id),
        declared untested (the model says so), or uncited (the
        id never appears, or appears with no test reference --
        the machinery's signal). Cited-but-wrong is not judged
        here; that stays the model's problem, by design.
        """
        ranged: dict[str, str] = {}
        for match in self._CLAUSE_RANGE_RE.finditer(summary):
            lo, hi = int(match.group(1)), int(match.group(2))
            if lo <= hi and hi - lo <= 64:
                for n in range(lo, hi + 1):
                    ranged.setdefault(f"C{n}", match.group(3))
        cited: list[str] = []
        untested: list[str] = []
        uncited: list[str] = []
        for clause in self._coverage_clauses:
            cid = clause["id"]
            rest = ranged.get(cid)
            if rest is None:
                match = re.search(
                    rf"\b{cid}\b\s*[:\-]?\s*([^\n;]*)", summary
                )
                rest = match.group(1) if match else None
            if rest is None:
                uncited.append(cid)
            elif self._UNTESTED_RE.search(rest):
                untested.append(cid)
            elif self._TEST_REF_RE.search(rest):
                cited.append(cid)
            else:
                uncited.append(cid)
        post_hold = (
            self.test_executions - self._coverage_test_execs_at_hold
        )
        return {
            "clause_count": len(self._coverage_clauses),
            "cited": cited,
            "declared_untested": untested,
            "uncited": uncited,
            "post_hold_test_executions": post_hold,
            "confirmed_anyway": bool(
                (uncited or untested) and post_hold == 0
            ),
        }

    # -- contract probes (Round F) ----------------------------------

    def _probe_target(self) -> dict[str, str] | None:
        """Locate the construction the spec pins: a store class
        and a server factory, as (module, symbol) pairs.

        Sources, in order: the goal text's own "path providing
        Symbol" declarations (the exam goal's shape); spec text's
        backticked construction calls (``factory(store, ...)``,
        ``Store(path, ...)``) resolved by an AST scan of the
        worktree. Returns None when neither pins a construction
        -- probing then reports why instead of guessing.
        """
        self._probe_target_failure = None
        pairs = re.findall(
            r"([\w./-]+\.py)\s+providing\s+(\w+)", self.goal
        )
        server: tuple[str, str] | None = None
        store: tuple[str, str] | None = None
        for path, symbol in pairs:
            dotted = path[: -len(".py")].replace("/", ".")
            if Path(path).name == "server.py" and server is None:
                server = (dotted, symbol)
            elif Path(path).name == "store.py" and store is None:
                store = (dotted, symbol)
        if server is None or store is None:
            spec_text = "\n".join(
                text for _label, text in self._spec_sources()
            )
            factory_match = re.search(r"`(\w+)\(\s*store\b", spec_text)
            store_match = re.search(r"`(\w+)\(\s*path\b", spec_text)
            wanted: dict[str, str] = {}
            if factory_match:
                wanted["factory"] = factory_match.group(1)
            if store_match:
                wanted["store_class"] = store_match.group(1)
            if wanted:
                found = self._scan_symbols(wanted)
                if server is None and "factory" in found:
                    server = found["factory"]
                if store is None and "store_class" in found:
                    store = found["store_class"]
        if server is None or store is None:
            return None
        # H4-A defence in depth: a server factory and a store
        # class from DIFFERENT packages are a split signature,
        # never a construction -- the factory that accepts any
        # store object would otherwise report ok:true while
        # serving none of the task's routes.
        _server_pkg = (
            server[0].rsplit(".", 1)[0] if "." in server[0] else ""
        )
        _store_pkg = (
            store[0].rsplit(".", 1)[0] if "." in store[0] else ""
        )
        if _server_pkg != _store_pkg:
            self._probe_target_failure = {
                "ok": False,
                "failure": "split_signature",
                "error": (
                    "split signature: server factory "
                    f"{server[1]} resolved to {server[0]} but "
                    f"store class {store[1]} resolved to "
                    f"{store[0]} -- different packages; "
                    "refusing a cross-package construction"
                ),
                "server_module": server[0],
                "factory": server[1],
                "store_module": store[0],
                "store_class": store[1],
            }
            return None
        for dotted, _symbol in (server, store):
            module_path = self.worktree / (
                dotted.replace(".", "/") + ".py"
            )
            package_init = self.worktree / dotted.replace(".", "/") / (
                "__init__.py"
            )
            if not module_path.is_file() and not package_init.is_file():
                return None
        return {
            "server_module": server[0],
            "factory": server[1],
            "store_module": store[0],
            "store_class": store[1],
        }

    def _scan_symbols(
        self, wanted: dict[str, str]
    ) -> dict[str, tuple[str, str]]:
        """AST-scan worktree modules for the wanted top-level
        function/class names. All definitions are collected;
        selection prefers a factory in the same package as the
        resolved store class over the global first match (H4-A:
        a generic name like make_server is defined by several
        packages, and sorted order put freetalon.installpath
        first, splitting the construction)."""
        candidates: dict[str, list[tuple[str, str]]] = {}
        names = {symbol: key for key, symbol in wanted.items()}
        scanned = 0
        for path in sorted(self.worktree.rglob("*.py")):
            if scanned >= 600:
                break
            if len(candidates) == len(wanted):
                # Keep scanning only while a same-package factory
                # could still displace the first factory match.
                _store_cands = candidates.get("store_class") or []
                _factory_cands = candidates.get("factory") or []
                if not _store_cands or not _factory_cands:
                    break
                _store_pkg = _store_cands[0][0].rsplit(".", 1)[0]
                if any(
                    c[0].rsplit(".", 1)[0] == _store_pkg
                    for c in _factory_cands
                ):
                    break
            rel = path.relative_to(self.worktree)
            if any(
                part in (".git", ".venv", "__pycache__")
                for part in rel.parts
            ):
                continue
            scanned += 1
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            dotted = str(rel)[: -len(".py")].replace("/", ".")
            if dotted.endswith(".__init__"):
                dotted = dotted[: -len(".__init__")]
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    key = names.get(node.name)
                    if key:
                        entry = (dotted, node.name)
                        bucket = candidates.setdefault(key, [])
                        if entry not in bucket:
                            bucket.append(entry)
        found: dict[str, tuple[str, str]] = {}
        store_pkg = None
        if candidates.get("store_class"):
            found["store_class"] = candidates["store_class"][0]
            store_pkg = found["store_class"][0].rsplit(".", 1)[0]
        for key, bucket in candidates.items():
            if key in found:
                continue
            chosen = bucket[0]
            if key == "factory" and store_pkg is not None:
                for cand in bucket:
                    if cand[0].rsplit(".", 1)[0] == store_pkg:
                        chosen = cand
                        break
            found[key] = chosen
        return found

    def _tool_probe(self, args: dict[str, Any]) -> str:
        """probe_contract: compile the spec's probes, construct
        the implementation in a subprocess, execute them over
        real HTTP, and return per-clause actual-vs-expected
        detail. A verification surface, never a gate: probe
        outcomes are stamped and reported, and never count as a
        tool failure for the loop's accounting."""
        self.probe_invocations += 1
        self._edits_since_probe = 0
        sources = self._spec_sources()
        clauses = self._contract_clauses()
        plan = _compile_probes(sources, clauses)
        probes = plan["probes"]
        self._probe_generated_count = len(probes)
        self._probe_skipped = plan["skipped"]
        self._wire_probe_turn = self.turn
        # Round M (M2): the kind census + coverage gaps are
        # recorded at generation time; a missing contract-named
        # kind is a named preflight failure.
        self._probe_kind_census = dict(
            Counter(p.get("kind") for p in probes))
        self._probe_missing_kinds = _probe_coverage_gaps(
            sources, plan)
        if self._probe_missing_kinds:
            self._trace(
                "probe_preflight_failure",
                missing_kinds=self._probe_missing_kinds,
                generated=len(probes))
        header = (
            "Machinery contract probes -- executed by the machinery "
            "against a fresh construction of your implementation "
            "(not your tests; the requests and expectations are "
            "derived from the specification by the machinery)."
        )
        if not probes:
            self._probe_last_outcomes = []
            self._probe_last_passed = 0
            self._probe_last_failed = 0
            self._probe_construction = {
                "ok": False,
                "error": "no executable probes could be compiled "
                "from the specification",
            }
            self._append_probe_history(
                {
                    "turn": self.turn,
                    "generated": 0,
                    "run": 0,
                    "passed": 0,
                    "failed": 0,
                }
            )
            self._trace(
                "probe_run", generated=0, run=0, passed=0, failed=0,
                construction=self._probe_construction,
            )
            return (
                header
                + "\nNo executable wire probes could be compiled "
                "from the specification (no route declarations "
                "found), so none were executed."
            )
        target = self._probe_target()
        if target is None:
            self._probe_last_outcomes = []
            self._probe_last_passed = 0
            self._probe_last_failed = 0
            self._probe_construction = (
                self._probe_target_failure
                or {
                    "ok": False,
                    "error": "the machinery could not locate the "
                    "server construction the specification pins "
                    "(store class + server factory)",
                }
            )
            starvation_note = self._append_probe_history(
                {
                    "turn": self.turn,
                    "generated": len(probes),
                    "run": 0,
                    "passed": 0,
                    "failed": 0,
                }
            )
            self._trace(
                "probe_run",
                generated=len(probes),
                run=0,
                passed=0,
                failed=0,
                construction=self._probe_construction,
            )
            return (
                header
                + f"\n{len(probes)} probes were compiled from the "
                "specification, but the machinery could not locate "
                "the server construction the specification pins "
                "(a store class and a server factory), so none "
                "were executed."
                + (
                    f"\nNamed failure: "
                    f"{self._probe_construction.get('error')}"
                    if self._probe_target_failure
                    else ""
                )
                + ("\n" + starvation_note if starvation_note else "")
            )
        tmp = Path(tempfile.mkdtemp(prefix="toolloop-probes-"))
        try:
            config = {
                "worktree": str(self.worktree),
                **target,
                "probes": probes,
            }
            config_path = tmp / "probe-config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            runner_path = tmp / "probe_runner.py"
            runner_path.write_text(_PROBE_RUNNER_SOURCE, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(runner_path), str(config_path)],
                    cwd=self.worktree,
                    env=self._run_env(),
                    capture_output=True,
                    text=True,
                    timeout=self.config.probe_timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                self._probe_construction = {
                    "ok": False,
                    "error": f"probe execution timed out after "
                    f"{self.config.probe_timeout_seconds:.0f}s",
                    **target,
                }
                self._append_probe_history(
                    {
                        "turn": self.turn,
                        "generated": len(probes),
                        "run": 0,
                        "passed": 0,
                        "failed": 0,
                    }
                )
                self._trace(
                    "probe_run",
                    generated=len(probes),
                    run=0,
                    passed=0,
                    failed=0,
                    construction=self._probe_construction,
                )
                return (
                    header
                    + "\nProbe execution timed out -- constructing "
                    "or serving your implementation hung. That is "
                    "itself a contract finding: the pinned "
                    "construction must return a servable server."
                )
            payload: dict[str, Any] | None = None
            for line in reversed((proc.stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        payload = json.loads(line)
                    except ValueError:
                        payload = None
                    break
            if payload is None:
                detail = (proc.stderr or proc.stdout or "")[-300:]
                self._probe_construction = {
                    "ok": False,
                    "error": f"probe runner produced no result: {detail}",
                    **target,
                }
                self._append_probe_history(
                    {
                        "turn": self.turn,
                        "generated": len(probes),
                        "run": 0,
                        "passed": 0,
                        "failed": 0,
                    }
                )
                self._trace(
                    "probe_run",
                    generated=len(probes),
                    run=0,
                    passed=0,
                    failed=0,
                    construction=self._probe_construction,
                )
                return (
                    header
                    + "\nThe probe runner itself failed before "
                    f"executing any probe: {detail}"
                )
            construction = payload.get("construction") or {}
            if not construction.get("ok"):
                # Round N+2 (N+2.1): never discard the runner's
                # stderr on a construction failure -- run 126's
                # naming traceback lived there and was thrown
                # away on all 4 attempts because a valid payload
                # parsed from stdout.
                construction["runner_stderr_tail"] = (
                    proc.stderr or "")[-4000:]
            self._probe_construction = construction
            by_id = {p["id"]: p for p in probes}
            outcomes: list[dict[str, Any]] = []
            for entry in payload.get("results") or []:
                probe = by_id.get(entry.get("id"), {})
                outcomes.append(
                    {
                        "id": entry.get("id"),
                        "clause": probe.get("clause"),
                        "kind": probe.get("kind"),
                        "method": probe.get("method"),
                        "path": probe.get("path"),
                        "outcome": entry.get("outcome"),
                        "detail": entry.get("detail", ""),
                    }
                )
            self._probe_last_outcomes = outcomes
            # Round N (N1): the reconciled core counts -- the
            # only wire counts the arming threshold reads.
            self._probe_core_passed = sum(
                1 for o in outcomes
                if o["outcome"] == "pass"
                and o.get("kind") not in UNRECONCILED_PROBE_KINDS)
            self._probe_core_failed = sum(
                1 for o in outcomes
                if o["outcome"] != "pass"
                and o.get("kind") not in UNRECONCILED_PROBE_KINDS)
            self._probe_total_run += len(outcomes)
            passed = sum(
                1 for o in outcomes if o["outcome"] == "pass"
            )
            failed = len(outcomes) - passed
            self._probe_last_passed = passed
            self._probe_last_failed = failed
            starvation_note = self._append_probe_history(
                {
                    "turn": self.turn,
                    "generated": len(probes),
                    "run": len(outcomes),
                    "passed": passed,
                    "failed": failed,
                }
            )
            self._trace(
                "probe_run",
                generated=len(probes),
                run=len(outcomes),
                passed=passed,
                failed=failed,
                construction=construction,
                outcomes=outcomes,
            )
            lines = [header]
            if construction.get("ok"):
                lines.append(
                    f"Construction: {construction['server_module']}."
                    f"{construction['factory']} over "
                    f"{construction['store_module']}."
                    f"{construction['store_class']} on an ephemeral "
                    "port, fresh temporary store."
                )
                lines.append(
                    f"Result: {passed}/{len(outcomes)} probes passed."
                )
            else:
                lines.append(
                    "Construction FAILED: "
                    + str(construction.get("error", "unknown"))
                    + " -- no probe could execute. The pinned "
                    "construction is part of the contract."
                )
                note = self._note_construction_failure(
                    "wire", construction)
                if note:
                    lines.append(note)
            for outcome in outcomes:
                label = (
                    f"{outcome['id']} {outcome['method']} "
                    f"{outcome['path']}"
                )
                if outcome["clause"]:
                    label += f" [{outcome['clause']}]"
                if outcome["outcome"] == "pass":
                    continue
                lines.append(f"FAIL {label} -- {outcome['detail']}")
            passed_ids = [
                o["id"] for o in outcomes if o["outcome"] == "pass"
            ]
            if passed_ids:
                lines.append("PASS: " + ", ".join(passed_ids))
            for skip in plan["skipped"]:
                lines.append(
                    f"NOT PROBED {skip['route']}: {skip['reason']}."
                )
            # Round N+1: wire-side ACTS machinery -- N+1.1
            # wire-signature gate, N+1.3 ingest/text shape gate,
            # N+1.2 mid-battery disconnect containment.
            drop_note = self._connection_drop_probe_note(outcomes)
            if drop_note:
                lines.append(drop_note)
            wire_note = self._note_wire_signature_repeat(outcomes)
            if wire_note:
                lines.append(wire_note)
            ingest_note = self._note_ingest_text_shape(outcomes)
            if ingest_note:
                lines.append(ingest_note)
            disc = self._note_mid_battery_disconnect(outcomes)
            if disc is not None and disc[0] == "reprobe":
                self._mid_battery_reprobe_done = True
                reprobe_text = self._tool_probe({})
                return _cap_head_tail(
                    disc[1] + "\n--- machinery rebuild re-probe ---\n"
                    + reprobe_text, RUN_OUTPUT_MAX_BYTES)
            if disc is not None:
                lines.append(disc[1])
            if starvation_note:
                lines.append(starvation_note)
            lines.append(
                "Probes are information, not a gate: fix what they "
                "expose, or submit anyway -- the scorer decides."
            )
            return _cap_head_tail("\n".join(lines), RUN_OUTPUT_MAX_BYTES)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def _append_probe_history(
        self, entry: dict[str, Any]
    ) -> str | None:
        """Append one wire probe point and run the N+6.3
        starvation check on it; returns the defect note when
        the check fires, else None."""
        self.probe_history.append(entry)
        return self._check_probe_starvation()

    def _check_probe_starvation(self) -> str | None:
        """Round N+6 (N+6.3): probe starvation is a defect, not
        a 0/0. A probe point that runs 0 of >0 generated probes
        means the machinery priced a dead construction as an
        empty result; at 2 CONSECUTIVE such points the machinery
        acts: it surfaces the standing construction failure as a
        named defect and restricts edits to that failure's
        implicated file. Run 145's wire probes ran 0 of 29
        generated tests at three consecutive probe points while
        server.py raised NameError per request, and the loop
        priced the state as wire 0/0 to the end of the run."""
        if not self.probe_history:
            return None
        last = self.probe_history[-1]
        if (int(last.get("run", 0)) > 0
                or int(last.get("generated", 0)) <= 0):
            self._probe_starvation_streak = 0
            self._probe_starvation_fired = False
            return None
        self._probe_starvation_streak += 1
        if (self._probe_starvation_streak < 2
                or self._probe_starvation_fired):
            return None
        self._probe_starvation_fired = True
        failure = None
        for entry in reversed(self.construction_failures):
            if entry.get("source") == "wire":
                failure = entry
                break
        files: list[str] = []
        error = None
        server_exception = None
        if failure is not None:
            files = list(failure.get("implicated_files") or [])
            error = failure.get("error")
            server_exception = failure.get("server_exception")
        if not files:
            files = self._implicated_files("wire")
        if error is None and isinstance(self._probe_construction, dict):
            error = self._probe_construction.get("error")
        implicated = files[0] if files else None
        cohered_from = None
        if implicated is not None:
            # Round N+7 (N+7.1): fire-time coherence -- if a
            # collapse stands on a different file, the
            # starvation restriction lands on the collapsed
            # file, never beside it (the mirror of run 149,
            # where the collapse landed after the restriction).
            collapse_now = self._standing_collapse_file()
            if collapse_now is not None and collapse_now != implicated:
                cohered_from = implicated
                self._record_restriction_coherence(
                    "probe_starvation", implicated, collapse_now,
                    "restriction_cohered_to_collapse_at_fire_time")
                implicated = collapse_now
            self._edit_only_file = implicated
            self._starvation_restriction_file = implicated
        event = {
            "turn": self.turn,
            "defect": "probe_starvation",
            "generated": int(last.get("generated", 0)),
            "consecutive_starved_points":
                self._probe_starvation_streak,
            "file": implicated,
            "construction_error": error,
            "server_exception": server_exception,
            "action": "construction_failure_surfaced_edit_only",
            "cohered_from_file": cohered_from,
        }
        self.probe_starvation_events.append(event)
        self._trace("probe_starvation_defect", **event)
        note = (
            "Machinery probe-starvation defect (N+6.3): wire "
            "probes have now run 0 of " + str(event["generated"])
            + " generated probes at "
            + str(self._probe_starvation_streak)
            + " consecutive probe points -- that is a named "
            "defect, not a 0/0 result. The standing construction "
            "failure is: " + str(error))
        if implicated is not None:
            note += (
                ". Edits are restricted to " + implicated
                + " until an edit lands there.")
        return note

    def _tool_store_probe(self) -> str:
        """G3: machinery-executed direct-store probes (no HTTP).

        Compiles the store-semantics battery from the contract
        and executes it in a subprocess against the pinned store
        construction with an injected fake clock. Returns the
        machinery-note text; stamps the outcomes. Information,
        never a gate, exactly like the wire probes.
        """
        self._store_probe_turn = self.turn
        header = (
            "Machinery store probes -- executed directly against "
            "the pinned store (no HTTP), with an injected clock."
        )
        sources = self._spec_sources()
        plan = _compile_store_probes(sources)
        if plan is None:
            self._store_probe_generated = 0
            self._store_probe_last_outcomes = []
            return (
                header
                + "\nNo store probe plan could be compiled from "
                "the specification (no record table or store-API "
                "surface found), so none were executed."
            )
        self._store_probe_generated = len(plan["probes"])
        target = self._probe_target()
        if target is None:
            self._store_probe_last_outcomes = []
            self._store_probe_last_passed = 0
            self._store_probe_last_failed = 0
            return (
                header
                + f"\n{len(plan['probes'])} store probes were "
                "compiled, but the machinery could not locate the "
                "pinned store construction, so none were executed."
            )
        tmp = Path(tempfile.mkdtemp(prefix="toolloop-store-probes-"))
        try:
            config = {
                "worktree": str(self.worktree),
                "store_module": target["store_module"],
                "store_class": target["store_class"],
                "plan": plan,
            }
            config_path = tmp / "store-probe-config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            runner_path = tmp / "store_probe_runner.py"
            runner_path.write_text(
                _STORE_PROBE_RUNNER_SOURCE, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(runner_path), str(config_path)],
                    cwd=self.worktree,
                    env=self._run_env(),
                    capture_output=True,
                    text=True,
                    timeout=self.config.probe_timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                self._store_probe_last_outcomes = []
                self._store_probe_last_passed = 0
                self._store_probe_last_failed = len(plan["probes"])
                return (
                    header
                    + "\nStore probe execution timed out -- "
                    "constructing or exercising your store hung."
                )
            payload = None
            for line in reversed((proc.stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        payload = json.loads(line)
                    except ValueError:
                        payload = None
                    break
            if payload is None:
                detail = (proc.stderr or proc.stdout or "")[-300:]
                self._store_probe_last_outcomes = []
                self._store_probe_last_passed = 0
                self._store_probe_last_failed = 0
                return (
                    header
                    + "\nThe store probe runner itself failed: "
                    + detail
                )
            by_id = {p["id"]: p for p in plan["probes"]}
            outcomes = []
            for entry in payload.get("results") or []:
                probe = by_id.get(entry.get("id"), {})
                outcomes.append({
                    "id": entry.get("id"),
                    "kind": probe.get("kind"),
                    "name": probe.get("name"),
                    "outcome": entry.get("outcome"),
                    "detail": entry.get("detail", ""),
                })
            self._store_probe_last_outcomes = outcomes
            passed = sum(1 for o in outcomes if o["outcome"] == "pass")
            self._store_probe_last_passed = passed
            self._store_probe_last_failed = len(outcomes) - passed
            # Round N (N2): a repeated store failure signature
            # arms the repair gate; its note rides this result.
            signature_note = self._note_store_signature_repeat(outcomes)
            construction = payload.get("construction") or {}
            lines = [header]
            if construction.get("ok"):
                lines.append(
                    f"Store result: {passed}/{len(outcomes)} store "
                    "probes passed."
                )
            else:
                named = (
                    " -- named construction failure "
                    "(constructor mismatch): "
                    if construction.get("failure")
                    == "constructor_mismatch"
                    else ": "
                )
                lines.append(
                    "Store construction FAILED" + named
                    + str(construction.get("error", "unknown"))
                )
                note = self._note_construction_failure(
                    "store", construction)
                if note:
                    lines.append(note)
            for outcome in outcomes:
                if outcome["outcome"] == "pass":
                    continue
                lines.append(
                    f"FAIL {outcome['id']} {outcome['kind']} -- "
                    f"{outcome['detail']}"
                )
            passed_ids = [
                o["id"] for o in outcomes if o["outcome"] == "pass"
            ]
            if passed_ids:
                lines.append("PASS: " + ", ".join(passed_ids))
            if signature_note:
                lines.append(signature_note)
            return _cap_head_tail(
                "\n".join(lines), RUN_OUTPUT_MAX_BYTES)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _collapse_active(self) -> dict[str, Any] | None:
        """The standing N+3.2 collapsed store signature, or None
        once its 6-turn window has passed (expiry is an act: the
        suspension lifts and the lapse is traced)."""
        collapsed = self._collapsed_store_signature
        if collapsed is None:
            return None
        if self.turn > collapsed["expires_turn"]:
            self._collapsed_store_signature = None
            self._trace(
                "store_collapse_expired", turn=self.turn,
                exception=collapsed["exception"])
            return None
        return collapsed

    def _split_bundle(
        self, kind: str, failing: tuple, files: list[str]
    ) -> str | None:
        """Round N+3 (N+3.5): a bundled multi-id signature that
        has repeated twice is split at machinery initiative: the
        bundle is replaced by per-cause signatures, each with its
        own edit-only target and pinned test id. The per-id
        outcomes of the repeated bundle ARE the individual
        re-probes (each id was executed on its own probe); the
        bundle may inform, it may no longer gate as a bundle."""
        bkey = kind + ":" + repr(failing)
        if bkey in self._split_bundle_keys or len(failing) < 2:
            return None
        self._split_bundle_keys.add(bkey)
        entries = []
        for pid, detail in failing:
            key = _raised_exception_key(detail)
            entries.append({
                "kind": kind, "id": pid,
                "detail": detail,
                "exception": (
                    f"{key[0]}: '{key[1]}'" if key else None),
                "edit_only_file": files[0] if files else None,
                "pinned_test": pid,
                "turn": self.turn,
            })
        self.split_signatures.extend(entries)
        self._trace(
            "bundle_signature_split", kind=kind,
            signature_ids=[e["id"] for e in entries],
            turn=self.turn)
        return (
            "Machinery signature split (N+3.5): the bundled "
            + kind + " signature repeated twice and is replaced "
            "by per-cause signatures (" + ", ".join(
                e["id"] + " -> " + str(e["edit_only_file"])
                for e in entries)
            + "); each cause gates on its own edit-only target "
            "and pinned test. The bundle no longer gates.")

    def _note_store_signature_repeat(
        self, outcomes: list[dict[str, Any]]
    ) -> str | None:
        """Round N (N2): when the SAME store-probe failure
        signature repeats at 2 consecutive probe points, the
        machinery acts -- it injects the failing store-probe
        cases as a pinned test file (the K3 act) and arms the
        repair gate: non-edit tool calls are refused until an
        edit lands in the implicated store file. Round M's
        exact-keys signature (`missing required key(s): value`,
        S2/S4-S13) sat unrepaired for 41 turns in run 121 and
        ended run 119's scoring; a note-only path was tried for
        three rotations and did not convert either run. The gate
        clears on the edit (see _record_write), and the first
        test execution after it forces an auto-probe (see
        _maybe_auto_probe)."""
        failing = tuple(sorted(
            (str(o.get("id")), str(o.get("detail", "")))
            for o in outcomes if o.get("outcome") != "pass"))
        if not failing:
            self._store_last_signature = None
            if self._collapsed_store_signature is not None:
                # N+3.2: the collapsed signature cleared -- the
                # collapse and its edit-only suspension lift.
                self._trace(
                    "store_collapse_cleared", turn=self.turn,
                    exception=self._collapsed_store_signature[
                        "exception"])
                self._collapsed_store_signature = None
                self._collapse_watch = None
                if self._edit_only_file is not None and any(
                        e["file"] == self._edit_only_file
                        for e in self.store_collapse_events):
                    self._edit_only_file = None
            return None
        # Round N+3 (N+3.5): bundle occurrence counting (the
        # split fires on the second repeat of the same bundle).
        bkey = "store:" + repr(failing)
        self._bundle_signature_counts[bkey] = (
            self._bundle_signature_counts.get(bkey, 0) + 1)
        # Round N+3 (N+3.2): single-cause collapse. >=4 store
        # probes failing with the identical raised exception are
        # ONE cause: collapse the signature to it, edit-only the
        # implicated store file, and arm the auto-re-probe that
        # fires on the next store edit (the repair-pending flag
        # _maybe_auto_probe already honours).
        collapse_note = None
        by_key: dict[tuple, list[str]] = {}
        for pid, detail in failing:
            key = _raised_exception_key(detail)
            if key is not None:
                by_key.setdefault(key, []).append(pid)
        for key, ids in by_key.items():
            if len(ids) < 4:
                continue
            files_c = self._implicated_files("store")
            if not files_c:
                break
            exc_label = f"{key[0]}: '{key[1]}'"
            if (self._collapsed_store_signature is not None
                    and self._collapsed_store_signature[
                        "exception"] == exc_label):
                break
            _detail0 = next(
                (d for pid, d in failing if pid in ids), "")
            _m = re.search(r"line\s+(\d+)", str(_detail0))
            line_range = (
                [int(_m.group(1)), int(_m.group(1))]
                if _m else None)
            self._collapsed_store_signature = {
                "exception": exc_label, "ids": sorted(ids),
                "file": files_c[0], "turn": self.turn,
                "expires_turn": self.turn + 6,
                "line_range": line_range,
            }
            # Round N+4 (N+4.1): the collapse EXECUTES. The
            # store battery that produced these outcomes is the
            # machinery's own re-probe of record; the implicated
            # line range is stamped from the raised exception's
            # detail when it carries a frame line; and a watch
            # is armed -- if no edit to the implicated file
            # lands within 3 turns, _collapse_terminal ends the
            # run banking partial state. The collapse may no
            # longer expire unused.
            self._collapse_watch = {
                "turn": self.turn, "file": files_c[0],
                "exception": exc_label,
            }
            exec_event = {
                "turn": self.turn, "exception": exc_label,
                "file": files_c[0], "line_range": line_range,
                "action": "collapse_executed",
                "window_turns": 3,
            }
            self.collapse_execution_events.append(exec_event)
            self._trace("store_collapse_executed", **exec_event)
            self._edit_only_file = files_c[0]
            self._cohere_restrictions_with_collapse(files_c[0])
            self._store_gate_repair_pending = True
            event = {
                "turn": self.turn, "exception": exc_label,
                "ids": sorted(ids), "file": files_c[0],
                "expires_turn": self.turn + 6,
            }
            self.store_collapse_events.append(event)
            self._trace("store_signature_collapsed", **event)
            self._execute_late_act(
                "collapse_watch",
                self._collapsed_store_signature["expires_turn"],
                lambda: self._collapse_terminal(force=True))
            collapse_note = (
                "Machinery store-signature collapse (N+3.2): "
                + str(len(ids)) + " store probes fail with the "
                "identical raised exception " + exc_label
                + " -- the signature is collapsed to that single "
                "cause. Edit-only is " + files_c[0] + " until the "
                "collapsed signature clears or 6 turns pass; the "
                "next store edit auto-re-probes the store "
                "battery. Wire-gate displacement of this "
                "restriction is refused while it stands.")
            break
        split_note = None
        if self._bundle_signature_counts.get(bkey, 0) >= 3:
            files_sp = self._implicated_files("store")
            if files_sp:
                split_note = self._split_bundle(
                    "store", failing, files_sp)
        previous = self._store_last_signature
        self._store_last_signature = failing
        if previous != failing or self._store_gate_signature == failing:
            return "\n".join(
                n for n in (collapse_note, split_note) if n) or None
        files = self._implicated_files("store")
        if not files:
            return "\n".join(
                n for n in (collapse_note, split_note) if n) or None
        if self._bundle_gate_removed_signature == failing:
            # Round N+4 (N+4.5): the bundle was removed from
            # the gate set this run; it does not re-arm.
            return "\n".join(
                n for n in (collapse_note, split_note) if n) or None
        self._store_gate_signature = failing
        self._store_gate_fire_count += 1
        if self._store_gate_fire_count >= 2 and files:
            # Round N+1 (N+1.4): the SECOND store-gate firing
            # hard-restricts tools to editing the implicated
            # file only (run 124 fired the S13 gate three times
            # while the model spent turns elsewhere; a repeated
            # gate that still permits every tool is a note, not
            # an act).
            self._edit_only_file = files[0]
        ids = [pid for pid, _detail in failing]
        injected = self._inject_probe_tests()
        self._construction_gate_files = set(files)
        self._construction_gate_missing = [
            "repeated store-probe signature: " + ", ".join(ids)]
        self._gate_reason = (
            "the same store-probe failure signature repeated at "
            "2 consecutive probe points (failing: "
            + ", ".join(ids) + "; first failure: "
            + (failing[0][1] if failing else "") + ")")
        representation = None
        if len(failing) == 1 and failing[0][0] == "S13":
            # Round N+2 (N+2.3): a single-id S13 signature whose
            # detail carries a type diff (or the tuple-repr
            # pattern) is a representation defect; name it in
            # the gate reason so the repair targets the type.
            detail0 = failing[0][1]
            if "rejected type=" in detail0:
                representation = detail0[
                    detail0.index("rejected type="):]
            elif "rejected (" in detail0:
                representation = (
                    "rejected type=tuple (expected list)")
            if representation:
                self._representation_defect = representation
                self._gate_reason += (
                    "; representation defect: " + representation)
        event = {
            "turn": self.turn,
            "signature_ids": ids,
            "implicated_files": files,
            "injected": bool(injected),
            "fire_count": self._store_gate_fire_count,
            "edit_only_file": self._edit_only_file,
            "representation_defect": representation,
        }
        self.store_signature_gates.append(event)
        self._trace("store_signature_gate_armed", **event)
        lines = [
            "Machinery store-signature gate: the identical "
            "store-probe failure signature has now repeated at "
            "2 consecutive probe points (failing store probes: "
            + ", ".join(ids) + "). Non-edit tool calls are "
            "refused until an edit lands in "
            + ", ".join(files) + ". The gate clears on that "
            "edit, and the next test execution forces a "
            "machinery re-probe."
        ]
        if representation:
            lines.append(
                "Representation defect named by the machinery: "
                + representation + " -- repair the TYPE in "
                + ", ".join(files)
                + " (the pinned tests now assert the types).")
        if injected:
            lines.append(injected)
        if collapse_note:
            lines.append(collapse_note)
        if split_note:
            lines.append(split_note)
        # Round N+4 (N+4.5): split executes on the store bundle.
        # The gate above armed on this repeat (injection and the
        # gate event stand), but the BUNDLE form is removed from
        # the gate set in this same turn and replaced by the
        # single-cause collapse, auto-invoked by the repeat
        # itself rather than by >=4 raised exceptions. The
        # _bundle_gate_removed_signature guard keeps the bundle
        # from re-arming on later probe points.
        if (self._bundle_signature_counts.get(bkey, 0) >= 2
                and len(failing) >= 2
                and self._bundle_gate_removed_signature != failing
                and self._store_gate_signature == failing):
            self._store_gate_signature = None
            self._bundle_gate_removed_signature = failing
            removal = {
                "turn": self.turn,
                "signature_ids": [pid for pid, _ in failing],
                "replaced_by": "single_cause_collapse",
            }
            self.bundle_gate_removals.append(removal)
            self._trace("store_bundle_gate_removed", **removal)
            lines.append(
                "Machinery bundle replacement (N+4.5): the "
                "repeated store bundle is removed from the gate "
                "set this turn and replaced by the single-cause "
                "collapse; the bundle no longer gates.")
            if self._collapsed_store_signature is None:
                # Cause grouping: identical raised-exception
                # key when the detail carries one, else the
                # raised exception CLASS (real store-probe
                # details prefix per-probe text before the same
                # raised class -- grouping by the full detail
                # string would splinter one cause into
                # singletons), else the identical detail.
                def _cause_label(detail: str) -> str:
                    key_b = _raised_exception_key(detail)
                    if key_b:
                        return f"{key_b[0]}: '{key_b[1]}'"
                    m_b = re.search(
                        r"raised\s+([A-Za-z_][\w.]*)", detail)
                    if m_b:
                        return m_b.group(1)
                    return "signature: " + detail[:80]

                by_cause: dict[str, list[str]] = {}
                for pid, detail in failing:
                    by_cause.setdefault(
                        _cause_label(detail), []).append(pid)
                exc_b, cause_ids = max(
                    by_cause.items(), key=lambda kv: len(kv[1]))
                if len(cause_ids) >= 2:
                    self._collapsed_store_signature = {
                        "exception": exc_b,
                        "ids": sorted(cause_ids),
                        "file": files[0], "turn": self.turn,
                        "expires_turn": self.turn + 6,
                        "line_range": None,
                        "auto_from_bundle": True,
                    }
                    self._edit_only_file = files[0]
                    self._cohere_restrictions_with_collapse(files[0])
                    self._store_gate_repair_pending = True
                    self._collapse_watch = {
                        "turn": self.turn, "file": files[0],
                        "exception": exc_b,
                    }
                    cev = {
                        "turn": self.turn, "exception": exc_b,
                        "ids": sorted(cause_ids),
                        "file": files[0],
                        "expires_turn": self.turn + 6,
                        "action": "bundle_repeat_auto_collapse",
                    }
                    self.store_collapse_events.append(cev)
                    self._trace("store_signature_collapsed", **cev)
                    self._execute_late_act(
                        "bundle_auto_collapse", self.turn + 6,
                        lambda: self._collapse_terminal(force=True))
        return "\n".join(lines)

    def _note_wire_signature_repeat(
        self, outcomes: list[dict[str, Any]]
    ) -> str | None:
        """Round N+1 (N+1.1): mirror of N2's store gate onto the
        wire probes. Round N's residual R1 was a wrong-method /
        closed-set cluster (P17-P23 returning 404 'not found' vs
        pinned 405 'method not allowed'; 20 core wire fails) that
        no slice targeted because wire signatures had no gate.
        The SAME failing wire signature (id+detail set) at 2
        consecutive probe points injects the pinned tests and
        arms the repair gate on the server file; non-edit calls
        are refused until an edit lands there."""
        failing = tuple(sorted(
            (str(o.get("id")), str(o.get("detail", "")))
            for o in outcomes if o.get("outcome") != "pass"))
        if not failing:
            self._wire_last_signature = None
            return None
        bkey_w = "wire:" + repr(failing)
        self._bundle_signature_counts[bkey_w] = (
            self._bundle_signature_counts.get(bkey_w, 0) + 1)
        split_note_w = None
        if self._bundle_signature_counts.get(bkey_w, 0) >= 3:
            files_sw = self._implicated_files("wire")
            if files_sw:
                split_note_w = self._split_bundle(
                    "wire", failing, files_sw)
        previous = self._wire_last_signature
        self._wire_last_signature = failing
        if previous != failing or self._wire_gate_signature == failing:
            return split_note_w
        collapsed = self._collapse_active()
        if collapsed is not None:
            # Round N+3 (N+3.2): wire-gate displacement of a
            # standing collapsed store signature is REFUSED, not
            # recorded -- the wire gate does not arm.
            event = {
                "turn": self.turn,
                "action": "wire_displacement_refused",
                "exception": collapsed["exception"],
                "file": collapsed["file"],
            }
            self.store_collapse_events.append(event)
            self._trace("store_collapse_displacement_refused",
                        **event)
            return (
                "Machinery: wire-signature gate displacement "
                "refused -- a collapsed store signature ("
                + collapsed["exception"] + ") holds edit-only on "
                + collapsed["file"] + " until it clears or 6 "
                "turns pass.")
        files = self._implicated_files("wire")
        if not files:
            return None
        self._wire_gate_signature = failing
        ids = [pid for pid, _detail in failing]
        injected = self._inject_probe_tests()
        self._construction_gate_files = set(files)
        self._construction_gate_missing = [
            "repeated wire-probe signature: " + ", ".join(ids)]
        self._gate_reason = (
            "the same wire-probe failure signature repeated at "
            "2 consecutive probe points (failing: "
            + ", ".join(ids) + "; first failure: "
            + (failing[0][1] if failing else "") + ")")
        event = {
            "turn": self.turn,
            "signature_ids": ids,
            "implicated_files": files,
            "injected": bool(injected),
        }
        self.wire_signature_gates.append(event)
        self._trace("wire_signature_gate_armed", **event)
        lines = [
            "Machinery wire-signature gate: the identical "
            "wire-probe failure signature has now repeated at "
            "2 consecutive probe points (failing wire probes: "
            + ", ".join(ids) + "). Non-edit tool calls are "
            "refused until an edit lands in "
            + ", ".join(files) + "."]
        if injected:
            lines.append(injected)
        if split_note_w:
            lines.append(split_note_w)
        return "\n".join(lines)

    def _note_ingest_text_shape(
        self, outcomes: list[dict[str, Any]]
    ) -> str | None:
        """Round N+1 (N+1.3): a failing /ingest/text wire probe
        (status or body-shape signature -- Round N residual R3:
        a 201 + list-shaped body accepted where the contract
        pins otherwise) injects the pinned contract test and
        edit-gates the server file until a passing re-probe of
        that route clears it. A single firing acts; the shape
        defect is unambiguous, repetition is not required."""
        route = [o for o in outcomes
                 if "/ingest/text" in str(o.get("path", ""))]
        if not route:
            return None
        outcome = route[0]
        if outcome.get("outcome") == "pass":
            if self._ingest_text_gate_active:
                self._ingest_text_gate_active = False
                if self._construction_gate_missing and any(
                        "ingest/text" in m
                        for m in self._construction_gate_missing):
                    self._construction_gate_files = set()
                    self._construction_gate_missing = []
                    self._gate_reason = None
                self._trace(
                    "ingest_text_gate_cleared", turn=self.turn,
                    probe_id=outcome.get("id"))
                return (
                    "Machinery ingest/text shape gate cleared: "
                    "the /ingest/text probe now passes on "
                    "re-probe.")
            return None
        if self._ingest_text_gate_active:
            return None
        files = self._implicated_files("wire")
        if not files:
            return None
        self._ingest_text_gate_active = True
        injected = self._inject_probe_tests()
        self._construction_gate_files = set(files)
        self._construction_gate_missing = [
            "ingest/text shape signature: "
            + str(outcome.get("id")) + " "
            + str(outcome.get("detail", ""))[:200]]
        self._gate_reason = (
            "the /ingest/text probe failed its pinned status/"
            "shape signature (" + str(outcome.get("id")) + ": "
            + str(outcome.get("detail", ""))[:200]
            + "); the server file is edit-gated until a passing "
            "re-probe")
        event = {
            "turn": self.turn,
            "probe_id": outcome.get("id"),
            "detail": str(outcome.get("detail", ""))[:200],
            "implicated_files": files,
            "injected": bool(injected),
        }
        self.ingest_text_gates.append(event)
        self._trace("ingest_text_gate_armed", **event)
        lines = [
            "Machinery ingest/text shape gate: probe "
            + str(outcome.get("id")) + " failed ("
            + str(outcome.get("detail", ""))[:200]
            + "). Non-edit tool calls are refused until an "
            "edit lands in " + ", ".join(files)
            + ", and the gate clears only on a passing "
            "re-probe of /ingest/text."]
        if injected:
            lines.append(injected)
        return "\n".join(lines)

    # H4-D4 (draw-2 diagnosis slice 4): transport markers meaning
    # the server accepted a connection and dropped it without
    # responding -- a handler crash, not a wrong status.
    _CONNECTION_DROP_MARKERS = (
        "RemoteDisconnected",
        "Remote end closed connection without response",
        "ConnectionResetError",
        "Connection reset by peer",
        "BrokenPipeError",
    )

    def _connection_drop_probe_note(
        self, outcomes: list[dict[str, Any]]
    ) -> str | None:
        """H4-D4: surface a connection-drop probe outcome as a
        named defect signal for the model. Draw-2 h4-t2's wire
        probe recorded RemoteDisconnected from turn 9 onward and
        the model never acted on it -- the fact sat buried as one
        generic FAIL line. A drop means the handler died
        mid-request; naming it distinctly (handler crash, not a
        status mismatch) is a salience fix, not a gate: probes
        remain information. Ordinary probe failures (wrong status,
        wrong body) get no signal -- returns None for them."""
        drops = [
            o for o in outcomes
            if o.get("outcome") != "pass"
            and any(
                marker in str(o.get("detail", ""))
                for marker in self._CONNECTION_DROP_MARKERS
            )
        ]
        if not drops:
            return None
        labels = ", ".join(
            "{} {} {}".format(
                o.get("id"), o.get("method") or "", o.get("path") or ""
            ).strip()
            for o in drops
        )
        self._trace(
            "connection_drop_probe_signal",
            turn=self.turn,
            probe_ids=[str(o.get("id")) for o in drops],
        )
        return (
            "CONNECTION-DROP DEFECT SIGNAL -- machinery probe(s) "
            + labels
            + " recorded RemoteDisconnected: your server accepted "
            "the connection and dropped it without responding. "
            "This is a handler crash, not a status mismatch: the "
            "request handler died mid-request (for example an "
            "exception the handler does not catch, raised on the "
            "server thread -- a shared store or other cross-thread "
            "resource error is a common cause). Fix the crash so "
            "the handler returns a response; do not treat this "
            "probe as a wrong-status failure."
        )

    def _note_mid_battery_disconnect(
        self, outcomes: list[dict[str, Any]]
    ) -> tuple[str, str] | None:
        """Round N+1 (N+1.2): mid-battery containment. N4's
        health check sees construction time only; in run 124 the
        server died MID-battery (RemoteDisconnected on P12, P15,
        P24-P27) and every later probe failed against a dead
        server with no containment. First disconnect in a run:
        the machinery rebuilds and re-probes ONCE (the caller
        performs the fresh-construction re-probe). A disconnect
        that survives the rebuild gates the server file with the
        exception named. Returns ("reprobe", note) or
        ("gated", note) or None."""
        disc = [o for o in outcomes
                if "RemoteDisconnected" in str(o.get("detail", ""))]
        if not disc:
            return None
        ids = [str(o.get("id")) for o in disc]
        if not self._mid_battery_reprobe_done:
            event = {
                "turn": self.turn, "probe_ids": ids,
                "action": "rebuild_reprobe_once",
                "exception": "RemoteDisconnected",
            }
            self.mid_battery_disconnects.append(event)
            self._trace("mid_battery_disconnect", **event)
            return (
                "reprobe",
                "Machinery mid-battery containment: "
                "RemoteDisconnected on probe(s) "
                + ", ".join(ids)
                + " -- the server died mid-battery. The "
                "machinery rebuilds the construction and "
                "re-probes once, now.")
        files = self._implicated_files("wire")
        # Round N+2 (N+2.2): the gate counter is monotonic per
        # run and never reset by wire-gate or store-gate
        # activity -- in run 127 the gates interleaved and a
        # shared reset would defeat the ladder.
        self._mid_battery_gate_count += 1
        gate_count = self._mid_battery_gate_count
        event = {
            "turn": self.turn, "probe_ids": ids,
            "action": "gate_server",
            "exception": "RemoteDisconnected",
            "implicated_files": files,
            "gate_count": gate_count,
        }
        self.mid_battery_disconnects.append(event)
        self._trace("mid_battery_disconnect_gated", **event)
        if files:
            self._construction_gate_files = set(files)
            self._construction_gate_missing = [
                "mid-battery RemoteDisconnected on: "
                + ", ".join(ids)]
            self._gate_reason = (
                "mid-battery RemoteDisconnected persisted "
                "after one machinery rebuild/re-probe (probes: "
                + ", ".join(ids)
                + "); exception named: RemoteDisconnected: "
                "Remote end closed connection without response")
        note = (
            "Machinery mid-battery containment: "
            "RemoteDisconnected persisted after one rebuild/"
            "re-probe (probes: " + ", ".join(ids)
            + "). The server file is edit-gated with the "
            "exception named: RemoteDisconnected.")
        if self.turn > 45 and not self._disconnect_terminated:
            # Round N+4 (N+4.4): the gate CLOCK, not the gate
            # count, terminates late runs -- the FIRST
            # mid-battery disconnect gate after turn 45 ends
            # the run at that gate, banking partial state,
            # whatever the count. (136: gate 2 arrived at t60
            # because the count was late; N+3.3 saved 0 turns.)
            self._disconnect_terminated = True
            esc = {
                "turn": self.turn,
                "level": "terminal_first_late_gate",
                "gate_count": gate_count,
            }
            self.mid_battery_escalations.append(esc)
            self._trace("mid_battery_escalation", **esc)
            self._execute_late_act(
                "late_gate_termination", self.config.max_turns + 1,
                self._disconnect_terminal)
            note += (
                " Escalation (N+4.4): first disconnect gate "
                "after turn 45 -- the run terminates at this "
                "gate with partial state banked.")
        if gate_count == 2 and files:
            # L2: edit-only on server.py, reusing N+1.4's exact
            # machinery (the _edit_only_file slot + the run()
            # dispatch refusal). The server restriction WINS
            # over a standing store restriction -- a store edit
            # cannot be observed through a disconnecting server
            # (run 126's lesson); the displaced restriction is
            # recorded on the escalation event.
            # Round N+3 (N+3.2): a standing COLLAPSED store
            # signature is the one restriction the ladder may NOT
            # displace -- displacement is refused, not recorded.
            collapsed = self._collapse_active()
            if collapsed is not None and collapsed["file"] != files[0]:
                cev = {
                    "turn": self.turn,
                    "action": "ladder_displacement_refused",
                    "exception": collapsed["exception"],
                    "file": collapsed["file"],
                }
                self.store_collapse_events.append(cev)
                self._trace(
                    "store_collapse_displacement_refused", **cev)
                note += (
                    " Escalation L2 displacement refused (N+3.2): "
                    "a collapsed store signature ("
                    + collapsed["exception"] + ") holds edit-only "
                    "on " + collapsed["file"] + "; the ladder does "
                    "not displace it.")
            else:
                displaced = None
                if (
                    self._edit_only_file is not None
                    and self._edit_only_file != files[0]
                ):
                    displaced = self._edit_only_file
                self._edit_only_file = files[0]
                # Round N+3 (N+3.3): gate 2 delivers edit-only
                # AND the machinery-executed route-isolation map
                # in the SAME gate -- isolation costs the model
                # no turns, so it no longer waits for gate 3.
                route_map = self._run_route_isolation()
                self._disconnect_route_map = route_map
                esc = {
                    "turn": self.turn, "level": "edit_only",
                    "gate_count": gate_count,
                    "edit_only_file": files[0],
                    "displaced_edit_only_file": displaced,
                    "route_map": route_map,
                }
                self.mid_battery_escalations.append(esc)
                self._trace("mid_battery_escalation", **esc)
                note += (
                    " Escalation L2 (gate 2): edit-only restriction "
                    "on " + files[0] + " -- every other tool call is "
                    "refused until a server edit lands. Route-"
                    "isolation map delivered with this gate "
                    "(N+3.3): "
                    + json.dumps(route_map, default=str)[:600]
                    + ".")
                if displaced:
                    note += (
                        " The standing edit-only restriction on "
                        + displaced + " is displaced by the server "
                        "restriction (recorded on the escalation "
                        "event).")
                if self.turn > 45 and not self._disconnect_terminated:
                    # Round N+3 (N+3.3): gate >=2 first firing
                    # after turn 45 terminates the run AT that
                    # gate, banking partial state -- a map no one
                    # can use is not worth the remaining turns.
                    self._disconnect_terminated = True
                    tesc = {
                        "turn": self.turn,
                        "level": "terminal_late_gate",
                        "gate_count": gate_count,
                        "route_map": route_map,
                    }
                    self.mid_battery_escalations.append(tesc)
                    self._trace("mid_battery_escalation", **tesc)
                    note += (
                        " Escalation (N+3.3): gate 2 first fired "
                        "after turn 45 -- the run terminates at "
                        "this gate with partial state banked "
                        "instead of burning the remaining turns.")
        if gate_count == 3:
            # L3: machinery route-isolation repro -- the
            # machinery itself re-runs the construction in
            # isolation mode (one request per pinned route) and
            # injects the route map + captured exceptions.
            route_map = self._run_route_isolation()
            self._disconnect_route_map = route_map
            esc = {
                "turn": self.turn, "level": "route_isolation",
                "gate_count": gate_count,
                "route_map": route_map,
            }
            self.mid_battery_escalations.append(esc)
            self._trace("mid_battery_escalation", **esc)
            injected = self._inject_probe_tests()
            note += (
                " Escalation L3 (gate 3): machinery "
                "route-isolation repro -- per-route outcomes: "
                + json.dumps(route_map, default=str)[:600]
                + ". Edit-only on the server file stays in "
                "force; repair the disconnecting routes named "
                "in the map.")
            if injected:
                note += " " + injected
        if gate_count >= 6 and not self._disconnect_terminated:
            # L4: budget terminal backstop -- caps the burn in
            # longer budgets and converts an unexplained budget
            # exhaustion into a named terminal (in run 127 it
            # would have fired at t60, the budget turn itself:
            # zero turns saved there, priced honestly).
            self._disconnect_terminated = True
            esc = {
                "turn": self.turn, "level": "terminal",
                "gate_count": gate_count,
                "route_map": self._disconnect_route_map,
            }
            self.mid_battery_escalations.append(esc)
            self._trace("mid_battery_escalation", **esc)
            note += (
                " Escalation L4 (gate 6): disconnect escalation "
                "exhausted -- the run terminates at the next "
                "terminal check with the route map and partial "
                "state banked.")
        return ("gated", note)

    def _run_route_isolation(self) -> dict[str, Any]:
        '''Round N+2 (N+2.2 L3): machinery-executed route
        isolation. Re-runs the pinned construction in the probe
        runner's isolation mode -- one request per pinned route,
        sequentially -- and returns the per-route map
        {probe_id: {outcome, status, path, exception}}. An empty
        map means the machinery could not isolate (no locatable
        construction or no compiled probes).'''
        target = self._probe_target()
        if target is None:
            return {}
        sources = self._spec_sources()
        plan = _compile_probes(sources, self._contract_clauses())
        probes = plan["probes"]
        if not probes:
            return {}
        tmp = Path(tempfile.mkdtemp(prefix="toolloop-isolation-"))
        try:
            config = {
                "worktree": str(self.worktree),
                **target,
                "probes": probes,
                "isolate_routes": True,
            }
            config_path = tmp / "probe-config.json"
            config_path.write_text(
                json.dumps(config), encoding="utf-8")
            runner_path = tmp / "probe_runner.py"
            runner_path.write_text(
                _PROBE_RUNNER_SOURCE, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(runner_path),
                     str(config_path)],
                    cwd=self.worktree,
                    env=self._run_env(),
                    capture_output=True,
                    text=True,
                    timeout=self.config.probe_timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                return {"error": "route isolation timed out"}
            payload: dict[str, Any] | None = None
            for line in reversed((proc.stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        payload = json.loads(line)
                    except ValueError:
                        payload = None
                    break
            if payload is None:
                return {"error": "route isolation produced no result"}
            return payload.get("route_map") or {}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _disconnect_terminal(self) -> tuple[str, str] | None:
        '''The (terminal, detail) for an N+2.2 L4 disconnect
        escalation termination: budget terminal, route map and
        partial state banked, named disconnect_escalation_exhausted.'''
        if not self._disconnect_terminated:
            return None
        detail = (
            "[machinery disconnect escalation termination: "
            "disconnect_escalation_exhausted after "
            f"{self._mid_battery_gate_count} gate_server events; "
            "route map: "
            + json.dumps(
                self._disconnect_route_map or {}, default=str)[:800]
            + "; partial state banked -- files written: "
            + (", ".join(sorted(self._files_written)) or "(none)")
            + "]")
        return "budget", detail

    def _note_stagnation(self, core_total: int, at_threshold: bool,
                         generated_total: int | None = None) -> bool:
        """Round N+1 (N+1.6): stagnation termination. The core
        count (reconciled wire passed + store passed) flat
        across 3 consecutive probe points at DISTINCT turns and
        below the arming threshold means the loop is spending
        budget without moving the measured state (runs 122/124
        burned 60 turns). The machinery terminates the run and
        banks the partial state; it does not wait for budget
        exhaustion. Points at the same turn (joint re-probes,
        mechanics stamps) are one point.

        H4-D2 (diagnosis h4-draw2-diagnosis-2026-12-31.md
        Slice 2): a point whose core count EQUALS the generated
        probe set's total (generated_total > 0 and every
        generated core probe passing) is completion-shaped, not
        stuck -- flat-at-maximum is the steady state of a
        finished task, so such a point is exempt from
        termination exactly as an at-threshold point is. Flat
        BELOW the maximum still terminates as before. Callers
        that do not pass generated_total keep the pre-H4-D2
        behaviour unchanged."""
        if self._core_count_history and (
                self._core_count_history[-1]["turn"] == self.turn):
            return self._stagnation_terminated
        self._core_count_history.append(
            {"turn": self.turn, "core_total": core_total})
        at_maximum = (
            generated_total is not None and generated_total > 0
            and core_total == generated_total)
        if at_threshold or at_maximum or len(self._core_count_history) < 3:
            return self._stagnation_terminated
        last3 = [e["core_total"] for e in self._core_count_history[-3:]]
        if len(set(last3)) == 1 and not self._stagnation_terminated:
            self._stagnation_terminated = True
            event = {
                "turn": self.turn, "core_total": last3[-1],
                "probe_points": [e["turn"]
                                 for e in self._core_count_history[-3:]],
                "files_written": sorted(self._files_written),
            }
            self.stagnation_events.append(event)
            self._trace("stagnation_termination", **event)
        return self._stagnation_terminated

    def _stagnation_terminal(self) -> tuple[str, str] | None:
        """The (terminal, detail) for an N+1.6 stagnation
        termination: budget terminal, partial state banked."""
        if not self._stagnation_terminated or not self.stagnation_events:
            return None
        event = self.stagnation_events[-1]
        detail = (
            "[machinery stagnation termination: core count "
            f"flat at {event['core_total']} across 3 consecutive "
            "probe points (turns "
            + ", ".join(str(t) for t in event["probe_points"])
            + "), below the arming threshold; partial state "
            "banked -- files written: "
            + (", ".join(event["files_written"]) or "(none)")
            + "]")
        return "budget", detail

    def _auto_probe_available(self) -> bool:
        """An auto-probe can only fire when the machinery can
        actually probe: a compiled wire plan and a locatable
        pinned construction. Otherwise the trigger stays armed
        and nothing is stamped -- a silent no-op is not a probe."""
        if self.probe_auto_invocations >= self.config.auto_probe_cap:
            return False
        if self._probe_target() is None:
            return False
        sources = self._spec_sources()
        plan = _compile_probes(sources, self._contract_clauses())
        return bool(plan["probes"])

    def _auto_probe(self, trigger: str) -> str:
        """G1: machinery executes the compiled probe set itself
        (wire probes + G3 store probes) at a named loop point,
        without a model tool call. Results return as machinery
        note text; the invocation is stamped with its trigger
        and the pass trajectory."""
        self.probe_auto_invocations += 1
        self._edits_since_probe = 0
        wire_text = self._tool_probe({})
        store_text = self._tool_store_probe()
        entry = {
            "turn": self.turn,
            "trigger": trigger,
            "wire_passed": self._probe_last_passed,
            "wire_failed": self._probe_last_failed,
            "store_passed": self._store_probe_last_passed,
            "store_failed": self._store_probe_last_failed,
        }
        self.probe_auto_history.append(entry)
        self._trace("probe_auto_run", **entry)
        if (
            self._wire_probe_turn is not None
            and self._wire_probe_turn == self._store_probe_turn
        ):
            self._last_joint_probe_turn = self.turn
        text = (
            f"[machinery auto-probe -- trigger: {trigger}. The "
            "machinery executed the contract probes itself; no "
            "tool call of yours was used.]\n"
            + wire_text + "\n" + store_text
        )
        if "CONNECTION-DROP DEFECT SIGNAL" not in text:
            drop_note = self._connection_drop_probe_note(
                list(self._probe_last_outcomes))
            if drop_note:
                text += "\n" + drop_note
        submit_note = self._post_probe_hook("auto")
        if submit_note:
            text += "\n" + submit_note
        return text

    # -- nudges -------------------------------------------------------------

    def _maybe_auto_probe(
        self,
        name: str,
        args: dict[str, Any],
        result: str,
        executed: bool,
        exit_codes: list[int],
    ) -> str | None:
        """G1 trigger evaluation after an executed tool call.

        Point 1 (first test after the first implementation
        write) and point 2 (first failing test after an edit,
        debounced to one per edit) are evaluated here; points 3
        (idle streak) and 4 (pre-submit) live in run() where
        those events are processed.
        """
        if not executed or name != "run_commands":
            return None
        # H4-E1: probe-less tasks can never auto-probe; evaluate
        # the just-executed test verdict through the fallback
        # instead (a no-op when a probe target exists).
        probeless_note = self._probeless_test_verdict_hook("test")
        if probeless_note:
            return probeless_note
        # Round N (N2): first test execution after a store-gate
        # repair edit forces the re-probe.
        if self._store_gate_repair_pending:
            commands0 = args.get("commands") or []
            if isinstance(commands0, str):
                commands0 = [commands0]
            if any(_TEST_COMMAND_RE.search(str(c)) for c in commands0):
                if self._auto_probe_available():
                    self._store_gate_repair_pending = False
                    return self._auto_probe("store_gate_repair")
                self._store_gate_repair_pending = False
        commands = args.get("commands") or []
        if isinstance(commands, str):
            commands = [commands]
        if not any(
            _TEST_COMMAND_RE.search(str(c)) for c in commands
        ):
            return None
        if (
            not self._auto_first_test_fired
            and self._first_impl_write_turn is not None
        ):
            if self._auto_probe_available():
                self._auto_first_test_fired = True
                return self._auto_probe("first_test")
        if self._auto_failure_armed and _call_failed(result, exit_codes):
            if self._auto_probe_available():
                self._auto_failure_armed = False
                return self._auto_probe("first_failing_test_after_edit")
        # Round M (M1b): the first test execution following any
        # edit that post-dates the last joint probe schedules a
        # joint re-probe -- not only the first FAILING one.
        # Round L run 116's repair completed at t37 and no
        # trigger re-measured the store for 21 turns.
        if (
            self._edits_since_probe > 0
            and self._last_joint_probe_turn is not None
            and self._last_edit_turn > self._last_joint_probe_turn
            and self._edit_reprobe_stamp != self._last_edit_turn
            and self._auto_probe_available()
        ):
            self._edit_reprobe_stamp = self._last_edit_turn
            return self._auto_probe("first_test_after_edit")
        return None

    def _implicated_files(self, source: str) -> list[str]:
        target = self._probe_target()
        if target is None:
            return []
        module = (
            target["server_module"] if source == "wire"
            else target["store_module"]
        )
        return [module.replace(".", "/") + ".py"]

    def _pinned_signature_mismatch(self, source: str) -> str | None:
        """G2 (widened): diff the implicated symbol's actual
        signature against the construction the spec pins.
        Returns a named mismatch note, or None when no diff
        can be stated from the source."""
        target = self._probe_target()
        if target is None:
            return None
        try:
            if source == "wire":
                module = target["server_module"]
                symbol = target["factory"]
                path = self.worktree / (
                    module.replace(".", "/") + ".py")
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in tree.body:
                    if not (
                        isinstance(node, ast.FunctionDef)
                        and node.name == symbol
                    ):
                        continue
                    args = node.args
                    positional = (
                        list(args.posonlyargs) + list(args.args))
                    defaults = (
                        [None] * (len(positional) - len(args.defaults))
                        + list(args.defaults)
                    )
                    named = [
                        a.arg
                        for a, d in zip(positional[1:], defaults[1:])
                        if d is None and a.arg not in ("host", "port")
                    ]
                    named += [
                        a.arg
                        for a, d in zip(
                            args.kwonlyargs, args.kw_defaults)
                        if d is None
                    ]
                    if named:
                        return (
                            "Machinery construction-mismatch note: "
                            f"the pinned construction is "
                            f"{symbol}(store), but {symbol} in "
                            f"{module}.py requires unpinned "
                            "parameter(s): "
                            + ", ".join(named)
                            + ". Remove the unpinned parameter(s) "
                            "or give them defaults so the pinned "
                            "construction works."
                        )
                    return None
                return None
            module = target["store_module"]
            symbol = target["store_class"]
            path = self.worktree / (
                module.replace(".", "/") + ".py")
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if not (
                    isinstance(node, ast.ClassDef)
                    and node.name == symbol
                ):
                    continue
                for item in node.body:
                    if not (
                        isinstance(item, ast.FunctionDef)
                        and item.name == "__init__"
                    ):
                        continue
                    args = item.args
                    params = [
                        a.arg for a in (
                            list(args.posonlyargs)
                            + list(args.args)
                            + list(args.kwonlyargs))
                    ]
                    if "now_fn" in params or args.kwarg is not None:
                        return None
                    return (
                        "Machinery construction-mismatch note: "
                        f"the pinned store construction is "
                        f"{symbol}(path, now_fn=<clock>), but "
                        f"{symbol}.__init__ in {module}.py does "
                        "not accept 'now_fn' (parameters: "
                        + ", ".join(params)
                        + "). Rename the clock parameter to the "
                        "pinned 'now_fn'."
                    )
                return None
            return None
        except (OSError, SyntaxError, UnicodeDecodeError):
            return None

    def _note_construction_failure(
        self, source: str, construction: dict[str, Any]
    ) -> str | None:
        """G2 (widened): record a construction/signature
        failure, name its signature mismatch when one can be
        diffed, and arm a forced re-probe on the next edit to
        the implicated file. Covers BOTH the server factory
        (wire probes) and the store constructor (store
        probes). Returns the machinery-note text."""
        if construction.get("ok"):
            return None
        error = str(construction.get("error", "unknown"))
        files = self._implicated_files(source)
        mismatch = self._pinned_signature_mismatch(source)
        if mismatch is None:
            mismatch = self._return_shape_mismatch(
                source, construction)
        missing_surface = list(construction.get("missing_surface") or [])
        construction_injected: str | None = None
        self.construction_failures.append({
            "turn": self.turn,
            "source": source,
            "error": error,
            "mismatch": mismatch,
            "implicated_files": files,
            "missing_surface": missing_surface,
            "server_exception": construction.get("server_exception"),
            "handler_exception_count": construction.get(
                "handler_exception_count"),
            "runner_stderr_tail": construction.get(
                "runner_stderr_tail"),
        })
        if source == "wire" and missing_surface:
            # K2: a pinned-surface failure arms the construction
            # gate -- non-edit turns are refused until an edit
            # lands in the implicated file (see run()).
            self._construction_gate_files = set(files)
            self._construction_gate_missing = missing_surface
            self._trace(
                "construction_gate_armed",
                missing_surface=missing_surface,
                implicated_files=files,
            )
        if (
            source == "wire"
            and construction.get("failure")
            == "construction_health_check"
        ):
            # Round N (N4): a construction that cannot answer one
            # GET /health arms the same gate, with the captured
            # server-side exception named in the gate reason.
            self._construction_gate_files = set(files)
            server_exc = construction.get("server_exception")
            self._construction_gate_missing = [
                "construction health check: "
                + str(construction.get("error", "unknown"))]
            summary = _captured_exception_summary(
                server_exc if isinstance(server_exc, str) else None)
            self._gate_reason = (
                "construction health check failed -- the "
                "constructed server could not answer GET /health: "
                + str(construction.get("error", "unknown"))
                + (f"; captured exception: {summary}"
                   if summary else "")
                + (f"; server-side exception: {server_exc}"
                   if server_exc else "")
            )
            # Round N+2 (N+2.1): the construction-repro pinned
            # case rides the injection, so the model's own next
            # test run reproduces this failure by name.
            construction_injected = self._inject_probe_tests()
            self._trace(
                "construction_gate_armed",
                health_check=True,
                server_exception=server_exc,
                implicated_files=files,
            )
        # Round N+3 (N+3.4): construction-repeat prohibition.
        # The SECOND construction failure carrying the identical
        # captured exception (class + implicated frame) prohibits
        # further machinery construction re-probes until an edit
        # lands in the implicated file, and sets edit-only to
        # that file. In run 133, failures 3 and 4 re-confirmed an
        # unchanged crash; under this act they execute zero times.
        exc_key = _construction_exception_key(construction)
        self._construction_exc_counts[exc_key] = (
            self._construction_exc_counts.get(exc_key, 0) + 1)
        repeat_note = None
        if (self._construction_exc_counts[exc_key] >= 2
                and self._construction_blocked is None and files):
            self._construction_blocked = {
                "exception": exc_key, "file": files[0],
                "turn": self.turn, "blocked_reprobes": 0,
            }
            self._edit_only_file = files[0]
            rev = {
                "turn": self.turn, "exception": exc_key,
                "file": files[0],
                "count": self._construction_exc_counts[exc_key],
            }
            self.construction_repeat_events.append(rev)
            self._trace("construction_repeat_blocked", **rev)
            repeat_note = (
                "Machinery construction-repeat prohibition "
                "(N+3.4): this captured exception (" + exc_key
                + ") has now failed construction twice with no "
                "intervening edit. Further machinery construction "
                "re-probes are prohibited (executed zero times) "
                "until an edit lands in " + files[0]
                + ", which is now edit-only.")
        self._construction_armed.update(files)
        self._trace(
            "construction_failure",
            source=source,
            error=error,
            mismatch=mismatch,
            implicated_files=files,
        )
        lines = []
        if mismatch:
            lines.append(mismatch)
        lines.append(
            "Machinery note: this construction failure arms a "
            "forced re-probe -- the next substantive edit to "
            + (", ".join(files) or "the implicated file")
            + " triggers a machinery re-probe automatically, "
            "even if another auto-probe trigger has already "
            "spent its one-shot."
        )
        if source == "wire" and missing_surface:
            lines.append(
                "Machinery construction gate: the pinned "
                "factory's result is missing pinned surface "
                "attribute(s): "
                + ", ".join(missing_surface)
                + ". Non-edit tool calls are refused until an "
                "edit lands in "
                + (", ".join(files) or "the implicated file")
                + "."
            )
        if self._gate_reason:
            lines.append(
                "Machinery construction gate: " + self._gate_reason
                + ". Non-edit tool calls are refused until an "
                "edit lands in "
                + (", ".join(files) or "the implicated file")
                + "."
            )
        if construction_injected:
            lines.append(construction_injected)
        if repeat_note:
            lines.append(repeat_note)
        return "\n".join(lines)

    def _maybe_construction_reprobe(
        self, executed: bool
    ) -> str | None:
        """G2: fire the forced re-probe armed by a construction
        failure when an implicated file has just been edited.
        Independent of the G1 one-shot flags; counts against
        the shared auto-probe cap."""
        if not executed or not self._construction_reprobe_pending:
            return None
        if self._construction_blocked is not None:
            # Round N+3 (N+3.4): a re-probe with no intervening
            # edit to the implicated function is executed zero
            # times while the prohibition stands.
            self._construction_blocked["blocked_reprobes"] += 1
            self._trace(
                "construction_reprobe_blocked",
                exception=self._construction_blocked["exception"],
                file=self._construction_blocked["file"],
                blocked_reprobes=self._construction_blocked[
                    "blocked_reprobes"])
            return None
        if not self._auto_probe_available():
            return None
        pending = sorted(self._construction_reprobe_pending)
        self._construction_reprobe_pending.clear()
        self._construction_armed.difference_update(pending)
        return self._auto_probe("construction_repair_reprobe")

    # -- Round J: G6 submit conversion ---------------------------

    def _core_wire_counts(self) -> tuple[int, int]:
        """Round N (N1): the (passed, failed) wire counts over
        the reconciled core battery only. Kinds in
        UNRECONCILED_PROBE_KINDS execute and are reported but
        never count toward arming. When no per-kind outcomes are
        stamped (mechanics tests stamp totals directly), the
        stamped totals are the core counts."""
        if not self._probe_last_outcomes:
            return self._probe_last_passed, self._probe_last_failed
        # Round N+4 (N+4.3): per-TEST arming for the
        # wrong-method class. Every failing probe of a
        # WRONG_METHOD_ARMING_KINDS kind pins the same single
        # scorer test, so the class counts as ONE failing test
        # in the arming leg (137 missed arming by one probe
        # while carrying one failing test; 135 carried 7 probes
        # for the same test). Other kinds keep probe counting;
        # a second failing wire test of any kind still blocks,
        # because the effective failed count rises past 1.
        wm_failed = sum(
            1 for o in self._probe_last_outcomes
            if o.get("outcome") != "pass"
            and o.get("kind") in WRONG_METHOD_ARMING_KINDS
            and o.get("kind") not in UNRECONCILED_PROBE_KINDS)
        self._wrong_method_failed_probes = wm_failed
        if wm_failed > 1:
            return (self._probe_core_passed,
                    self._probe_core_failed - (wm_failed - 1))
        return self._probe_core_passed, self._probe_core_failed

    @staticmethod
    def _arming_threshold(
        wire_passed: int, wire_failed: int,
        store_passed: int, store_failed: int,
        skipped: Any = None,
    ) -> bool:
        """H4-D1: the submit-point arming bar, RELATIVE to the
        generated probe set. At least one wire probe generated;
        the wire leg passes when every generated wire probe
        passes, or -- at large-battery scale (wire_total >= 23,
        the old floor) -- when it is within one of its own
        total, exactly the old large-battery rule. The store
        leg is satisfied when either no store probes were
        generated at all, or every generated store probe
        passes. The old absolute 23-wire / 16-store floors made
        the bar unreachable for small generated sets (H4: 3-5
        wire, 0 store). NOTE on the within-one tolerance: the
        diagnosis (h4-draw2-diagnosis-2026-12-31.md, Slice 1)
        states both the within-one formula AND the negative
        control that wire 4/5 (the t2 shape, one real failure)
        must NOT arm -- at 4/5 the bare formula arms, so the
        two statements only reconcile with the tolerance scoped
        to large batteries: a small set with a failing probe is
        not a passing state, a large battery within one is.
        Single shared helper: _probe_state_at_threshold, the
        submit-point check in _post_probe_hook, and (through
        _probe_state_at_threshold) _check_verdict_divergence
        all read this one definition.

        H4-R5-1: a skipped route_success probe blocks arming.
        For prose-spec brownfield tasks _record_schema returns
        None, so every POST success probe is skipped ("no record
        could be synthesized") and the surviving GET-only battery
        is green over the untouched baseline tree -- draw-3 r3
        machinery-submitted at wire 3/3 with files_written {}.
        A success surface the machinery could not even probe is
        not a passing state for a MACHINERY submit. The model's
        own submit_and_exit is unaffected: it never reads this
        helper."""
        if skipped and any(
            isinstance(s, dict) and s.get("kind") == "route_success"
            for s in skipped
        ):
            return False
        wire_total = wire_passed + wire_failed
        store_total = store_passed + store_failed
        wire_ok = wire_total > 0 and (
            wire_passed == wire_total
            or (wire_total >= 23
                and wire_passed >= wire_total - 1))
        return (
            wire_ok
            and (store_total == 0
                 or (store_passed == store_total
                     and store_failed == 0))
        )

    def _test_verdict_at_threshold(
        self, verdict: dict[str, Any] | None = None,
    ) -> bool:
        """H4-E1: the probe-less arming bar, read off the model's
        own executed test verdict (the latest submit_test_verdict
        the machinery parsed, B6). True iff that verdict ran at
        least one test with zero failures, zero errors, and a
        zero exit code. The d1 run3 shape (ran 18, failures 1,
        exit 1) is NOT at threshold -- this fallback would not
        have submitted d1, correctly: it was 9/14, not green."""
        v = verdict if verdict is not None \
            else self._last_task_test_verdict
        if not v:
            return False
        return (
            int(v.get("ran", 0)) > 0
            and int(v.get("failures", 0)) == 0
            and int(v.get("errors", 0)) == 0
            and int(v.get("exit_code", 0)) == 0
        )

    def _probe_state_at_threshold(self) -> bool:
        """The G6a passing state, Round N (N1): wire within one
        of the RECONCILED CORE battery (unreconciled kinds are
        excluded from the total; run 120's scorer-21/22 state --
        core 26/27 + store 16/16 -- arms under this bar, where
        the full-29 bar rejected it on two unreconciled pins)
        AND the store leg satisfied. H4-D1: the bar itself is
        relative to the generated probe set -- see
        _arming_threshold."""
        wire_passed, wire_failed = self._core_wire_counts()
        return self._arming_threshold(
            wire_passed, wire_failed,
            self._store_probe_last_passed,
            self._store_probe_last_failed,
            skipped=getattr(self, "_probe_skipped", []))

    def _execute_machinery_second_completion(self) -> str | None:
        """Round N+5 (N+5.2): the machinery executes the
        confirmation completion ITSELF. Called by run() at the
        top of the turn after the first counted completion
        scheduled it, and by the final-probe phase if the budget
        ends first. The execution is a machinery auto-probe; the
        hook it runs is stamped in-flight so the confirmation
        counts as the second consecutive completion even though
        no model test execution intervened."""
        if not self._machinery_second_pending:
            return None
        self._machinery_second_pending = False
        self.machinery_second_executed += 1
        event = {
            "turn": self.turn,
            "first_turn": self._machinery_second_first_turn,
            "action": "machinery_second_completion_executed",
        }
        self.machinery_second_completion_events.append(event)
        self._trace("machinery_second_completion_executed", **event)
        self._machinery_second_inflight = True
        try:
            return self._auto_probe("machinery_second_completion")
        finally:
            self._machinery_second_inflight = False

    def _post_probe_hook(self, source: str) -> str | None:
        """K1: the shared post-probe hook. EVERY probe completion
        runs it -- machinery auto-probes (source "auto") and
        model-invoked probe_contract completions (source "model")
        alike. G6a's check lived only inside _auto_probe, so the
        passing states run 109 attained through probe_contract
        (wire 22/23 + store 16/16, held turns 50-60) were never
        checked: armed 0/4, submits 0/20 runs F-J.

        First consecutive at-threshold completion: record the
        armed event (telemetry) and return the submit-point note.
        SECOND consecutive at-threshold completion: the machinery
        itself submits -- it snapshots the worktree state, records
        plan_status=submitted_by_machinery with the probe state
        verbatim, and flags the run to terminate as a submit. No
        note, no model decision. A drop below threshold resets
        the consecutive count and the arming."""
        # Round M (M1): joint-generation arming. Round L's
        # check composed halves measured in DIFFERENT
        # generations (run 116: fresh wire 25/26 with store
        # 5/16 from 8 turns earlier) and never armed a 22/22
        # tree. When the halves come from different turns, the
        # machinery re-probes the stale half in this same turn
        # before judging -- the check never evaluates a
        # mixed-generation state.
        if (
            self._wire_probe_turn != self._store_probe_turn
            and self._probe_target() is not None
        ):
            if (
                self._wire_probe_turn is None
                or (
                    self._store_probe_turn is not None
                    and self._wire_probe_turn < self._store_probe_turn
                )
            ):
                stale = "wire"
                self._tool_probe({})
            else:
                stale = "store"
                self._tool_store_probe()
            self.joint_reprobes += 1
            self._trace(
                "joint_generation_reprobe", source=source,
                stale_half=stale, turn=self.turn,
                wire_passed=self._probe_last_passed,
                store_passed=self._store_probe_last_passed)
            if self._wire_probe_turn == self._store_probe_turn:
                self._last_joint_probe_turn = self.turn
        self.submit_point_checks += 1
        # Round N (N1): arming reads the reconciled CORE wire
        # counts; the full-battery counts ride along in the trace
        # and the notes, excluded kinds named.
        wire_passed, wire_failed = self._core_wire_counts()
        wire_full_passed = self._probe_last_passed
        wire_full_failed = self._probe_last_failed
        store_passed = self._store_probe_last_passed
        store_failed = self._store_probe_last_failed
        wire_total = wire_passed + wire_failed
        store_total = store_passed + store_failed
        at_threshold = self._arming_threshold(
            wire_passed, wire_failed, store_passed, store_failed,
            skipped=getattr(self, "_probe_skipped", []))
        self._trace(
            "submit_point_check",
            source=source,
            wire_passed=wire_passed,
            wire_failed=wire_failed,
            wire_full_passed=wire_full_passed,
            wire_full_failed=wire_full_failed,
            unreconciled_kinds=sorted(UNRECONCILED_PROBE_KINDS),
            store_passed=store_passed,
            store_failed=store_failed,
            at_threshold=at_threshold,
            consecutive=self._submit_point_consecutive,
        )
        # Round N+1 (N+1.6): stagnation accounting on every
        # probe completion (distinct-turn points only).
        self._note_stagnation(
            wire_passed + store_passed, at_threshold,
            generated_total=wire_total + store_total)
        return self._apply_submit_point(
            at_threshold,
            event_counts={
                "wire_passed": wire_passed,
                "wire_failed": wire_failed,
                "wire_full_passed": wire_full_passed,
                "wire_full_failed": wire_full_failed,
                "store_passed": store_passed,
                "store_failed": store_failed,
            },
            state_counts={
                "wire_passed": wire_passed,
                "wire_failed": wire_failed,
                "store_passed": store_passed,
                "store_failed": store_failed,
            },
            note=(
                "Machinery submit-point note: the machinery probes "
                f"now read wire {wire_passed}/{wire_total} (reconciled "
                "core battery; unreconciled kinds excluded from "
                "arming) and store "
                f"{store_passed}/{store_total} -- the passing state. "
                "Call submit_and_exit now, or name the specific "
                "failing check you are working on. Continuing to "
                "explore past a passing state is how the last four "
                "rotations ended: 0 submits in 16 runs."
            ),
        )

    def _apply_submit_point(
        self, at_threshold: bool,
        event_counts: dict[str, Any],
        state_counts: dict[str, Any],
        *, probeless: bool = False,
        note: str | None = None,
    ) -> str | None:
        """The two-consecutive submit-point discipline, shared by
        the probe hook (K1) and the H4-E1 probe-less test-verdict
        fallback: first at-threshold completion arms (records the
        submit_point_events entry + note), second consecutive
        machinery-submits (records machinery_submits +
        final_probe_state). A drop below threshold resets the
        consecutive count and the arming. Extracted from
        _post_probe_hook so the fallback reuses the submit body
        verbatim instead of duplicating it; probe-path callers
        pass their wire/store counts, the fallback passes its
        test-verdict counts. probeless=True suppresses the L2
        confirmation PROBE scheduling (there is no probe to run;
        the confirmation is the model's next test execution,
        evaluated by the fallback hook itself)."""
        if not at_threshold:
            self._submit_point_consecutive = 0
            self._submit_point_armed = False
            self._submit_confirmation_pending = False
            self._machinery_second_pending = False
            self._machinery_second_first_turn = None
            return None
        if self._tests_since_write < 1 \
                and not self._machinery_second_inflight:
            # Round N+5 (N+5.2): a COUNTED submit-point
            # completion at the passing state (store 16/16,
            # effective wire failures <= 1 test) that does not
            # arm because no model test execution has run since
            # the last write is the FIRST of the two required
            # completions -- run 141 read exactly this state at
            # t19 (idle-streak auto-probe, test_executions 0)
            # and the hook returned silently, so the second
            # completion arrived only as the uncounted
            # post-budget probe at t60. The machinery now
            # schedules its OWN confirmation completion for the
            # next turn and executes it itself (see
            # _execute_machinery_second_completion); the model
            # triggering a probe is no longer in the path.
            if not self._final_probe_phase \
                    and not self._machinery_second_pending:
                self._machinery_second_pending = True
                self._machinery_second_first_turn = self.turn
                self._submit_point_consecutive = 1
                self.machinery_second_scheduled += 1
                sevent = {
                    "turn": self.turn,
                    "action": "machinery_second_completion_scheduled",
                    **state_counts,
                }
                self.machinery_second_completion_events.append(sevent)
                self._trace(
                    "machinery_second_completion_scheduled", **sevent)
            return None
        self._submit_point_consecutive += 1
        if self._submit_point_consecutive >= 2:
            self._submit_confirmation_pending = False
            self._machinery_second_pending = False
            if not self._machinery_submit_requested:
                self._machinery_submit_requested = True
                if not self._submit_point_armed:
                    # H4-R4: a machinery submit whose first
                    # counted completion took the N+5.2
                    # machinery-second path never stamped a
                    # submit-point event (h4-r3 draw-3:
                    # machinery_submit_count=1,
                    # submit_point_armed_count=0, events=[]):
                    # that path sets consecutive=1 and schedules
                    # its own confirmation WITHOUT arming. Stamp
                    # the arming event now, at the first
                    # completion's turn, so every machinery
                    # submit carries the arming event its
                    # armed_turn below names.
                    armed_event = {
                        "turn": (
                            self._machinery_second_first_turn
                            if self._machinery_second_first_turn
                            is not None else self.turn),
                        **state_counts,
                    }
                    self.submit_point_events.append(armed_event)
                    self._submit_point_armed = True
                    self._trace("submit_point_armed", **armed_event)
                event = {
                    "turn": self.turn,
                    "armed_turn": (
                        self.submit_point_events[-1]["turn"]
                        if self.submit_point_events else self.turn),
                    **event_counts,
                    "plan_status": "submitted_by_machinery",
                    "label": (
                        "post_budget_confirmation"
                        if self._final_probe_phase
                        else "machinery_submit"),
                    "files_written": sorted(self._files_written),
                }
                self.machinery_submits.append(event)
                # Round M (M4): a machinery submit records the
                # confirming probe state as the record's final
                # probe state. Round L's one submitted run (117)
                # carried final_probe_state=None, so the
                # freshness bar was unverifiable in form for
                # exactly the run that succeeded.
                self._final_probe_state = {
                    "turn": self.turn,
                    "label": (
                        "submit_confirmation"
                        if self.submit_confirmation_probes
                        else "machinery_submit"),
                    "counted_toward_submit": True,
                    **state_counts,
                }
                self._trace("machinery_submit", **event)
            return None
        if self._submit_point_armed:
            return None
        self._submit_point_armed = True
        # Round L (L2): the machinery itself schedules a
        # confirmation probe on the immediately following turn.
        # Round K's two-consecutive rule waited on probe events
        # the model happened to schedule: arm->submit latency was
        # 14 turns (run 111), 7 (112), and never within budget
        # (110, armed t58 of 60). The model keeps the intervening
        # turn; it does not control whether the confirmation runs.
        if not probeless:
            self._submit_confirmation_pending = True
            self.submit_confirmation_scheduled += 1
            self._trace(
                "submit_confirmation_scheduled", turn=self.turn,
                wire_passed=state_counts.get("wire_passed"),
                store_passed=state_counts.get("store_passed"))
        event = {
            "turn": self.turn,
            **state_counts,
        }
        self.submit_point_events.append(event)
        self._trace("submit_point_armed", **event)
        return note

    def _probeless_test_verdict_hook(
        self, source: str,
    ) -> str | None:
        """H4-E1: the probe-less evaluation entry. Active ONLY
        when _probe_target() is None (the CLI task class: no
        pinned server/store, no routes, zero probes by
        construction -- every probe-keyed conversion path, D1
        arming and D2 exemption included, is unreachable there).
        Each NEW executed test verdict is evaluated once
        (deduped by verdict-object identity; run()'s per-turn
        re-check therefore never double-counts): two consecutive
        green verdicts (_test_verdict_at_threshold) arm and then
        machinery-submit through the shared _apply_submit_point
        discipline, reusing submit_point_events /
        machinery_submits. A flat non-green verdict history is
        recorded for the early budget-bank check
        (_check_probeless_early_bank). Returns the arming note
        on the first green verdict, else None."""
        if self._probe_target() is not None:
            return None
        verdict = self._last_task_test_verdict
        if verdict is None:
            return None
        if id(verdict) == self._probeless_evaluated_verdict_id:
            return None
        self._probeless_evaluated_verdict_id = id(verdict)
        self.probeless_verdict_checks += 1
        self.submit_point_checks += 1
        at_threshold = self._test_verdict_at_threshold(verdict)
        counts = {
            "test_ran": int(verdict.get("ran", 0)),
            "test_failures": int(verdict.get("failures", 0)),
            "test_errors": int(verdict.get("errors", 0)),
            "test_exit_code": int(verdict.get("exit_code", 0)),
            "probeless": True,
        }
        self._trace(
            "probeless_submit_point_check",
            source=source, at_threshold=at_threshold,
            consecutive=self._submit_point_consecutive, **counts)
        self._probeless_verdict_history.append({
            "turn": self.turn,
            "signature": (
                counts["test_ran"], counts["test_failures"],
                counts["test_errors"]),
            "at_threshold": at_threshold,
        })
        note = None
        if at_threshold:
            note = self._apply_submit_point(
                True, event_counts=counts, state_counts=counts,
                probeless=True,
                note=(
                    "Machinery submit-point note (probe-less "
                    "fallback): this task pins no probe target, "
                    "so the machinery reads your own executed "
                    f"test verdict -- {counts['test_ran']} tests "
                    "run, 0 failures, 0 errors, exit 0 -- the "
                    "passing state. Call submit_and_exit now, or "
                    "name the specific failing check you are "
                    "working on."))
        else:
            self._apply_submit_point(
                False, event_counts=counts, state_counts=counts,
                probeless=True)
        self._check_probeless_early_bank()
        return note

    def _check_probeless_early_bank(self) -> bool:
        """H4-E1 early budget-bank: a FLAT non-green verdict
        (same ran/failures/errors signature at 3 consecutive
        evaluated verdicts -- the N+1.6 stagnation shape) plus a
        repeat-refusal or no-write streak banks an early budget
        terminal with the partial state named, instead of
        burning the remaining turns in a repeat-call trap (d1
        run3: 34 identical refused edits, turns ~26-60, ended
        only because the 60-turn loop ended)."""
        if self._probeless_early_banked:
            return True
        history = self._probeless_verdict_history
        if len(history) < 3:
            return False
        last3 = history[-3:]
        if any(e["at_threshold"] for e in last3):
            return False
        if len({e["signature"] for e in last3}) != 1:
            return False
        no_write = self._no_write_streak()
        streak_hit = (
            self._consecutive_refusals >= 3
            or (no_write is not None and no_write >= 3)
        )
        if not streak_hit:
            return False
        self._probeless_early_banked = True
        ran, failures, errors = last3[-1]["signature"]
        event = {
            "turn": self.turn,
            "test_ran": ran, "test_failures": failures,
            "test_errors": errors,
            "verdict_turns": [e["turn"] for e in last3],
            "consecutive_refusals": self._consecutive_refusals,
            "no_write_streak": no_write,
            "files_written": sorted(self._files_written),
        }
        self.probeless_early_bank_events.append(event)
        self._trace("probeless_early_bank", **event)
        return True

    def _probeless_budget_terminal(self) -> tuple[str, str] | None:
        """The (terminal, detail) for an H4-E1 early budget-bank,
        once the flat-verdict + streak shape has fired (checked
        here too, so a streak that grows after the last test
        execution still banks at the next per-turn check)."""
        if self._probe_target() is not None:
            return None
        if not self._probeless_early_banked:
            if not self._check_probeless_early_bank():
                return None
        if not self.probeless_early_bank_events:
            return None
        event = self.probeless_early_bank_events[-1]
        detail = (
            "[machinery probe-less early budget bank: test "
            f"verdict flat at ran {event['test_ran']} / failures "
            f"{event['test_failures']} / errors "
            f"{event['test_errors']} across 3 consecutive "
            "evaluated verdicts (turns "
            + ", ".join(str(t) for t in event["verdict_turns"])
            + f"), with a repeat-refusal / no-write streak "
            f"(consecutive refusals "
            f"{event['consecutive_refusals']}, no-write streak "
            f"{event['no_write_streak']}); partial state banked "
            "-- files written: "
            + (", ".join(event["files_written"]) or "(none)")
            + "]")
        return "budget", detail

    def _maybe_arm_submit_point(
        self, wire_passed: int, wire_failed: int,
        store_passed: int, store_failed: int,
    ) -> str | None:
        """G6a arming, retained as a thin stamp-and-check wrapper
        over the K1 post-probe hook (Round J tests call it
        directly)."""
        self._probe_last_passed = wire_passed
        self._probe_last_failed = wire_failed
        self._store_probe_last_passed = store_passed
        self._store_probe_last_failed = store_failed
        return self._post_probe_hook("auto")

    def _machinery_submit_terminal(self) -> tuple[str, str] | None:
        """The (terminal, detail) for a K1 machinery-executed
        submit, once the hook has requested one."""
        if not self._machinery_submit_requested or not self.machinery_submits:
            return None
        event = self.machinery_submits[-1]
        if event.get("probeless"):
            # H4-E1: a probe-less machinery submit carries the
            # test-verdict counts, not wire/store probe counts.
            detail = (
                "[machinery-executed submit: "
                "plan_status=submitted_by_machinery; probe-less "
                "fallback read your own executed test verdict "
                f"({event['test_ran']} tests run, "
                f"{event['test_failures']} failures, "
                f"{event['test_errors']} errors, exit "
                f"{event['test_exit_code']}) green on two "
                "consecutive test executions; worktree snapshot "
                "files: "
                + (", ".join(event["files_written"]) or "(none)")
                + "]"
            )
            return "submit", detail
        wire_total = event["wire_passed"] + event["wire_failed"]
        store_total = event["store_passed"] + event["store_failed"]
        detail = (
            "[machinery-executed submit: "
            "plan_status=submitted_by_machinery; machinery probes "
            f"read wire {event['wire_passed']}/{wire_total} and "
            f"store {event['store_passed']}/{store_total} on two "
            "consecutive probe completions; worktree snapshot "
            "files: "
            + (", ".join(event["files_written"]) or "(none)")
            + "]"
        )
        return "submit", detail

    def _check_verdict_divergence(self) -> str | None:
        """G6b: when the model's own task-test verdict contradicts
        the latest machinery probe state -- verdict failing while
        probes are at/above the G6a threshold, or verdict clean
        while probes are below it -- record a verdict_divergence
        event and return a machinery note carrying BOTH numbers
        verbatim. Run 104 turn 60 owed this note (own 23 ran /
        5 failures vs probes 22/23 + 16/16); 0 fired."""
        verdict = self._last_task_test_verdict
        if verdict is None:
            return None
        if self.probe_invocations + self.probe_auto_invocations == 0:
            return None
        wire_total = self._probe_last_passed + self._probe_last_failed
        store_total = (
            self._store_probe_last_passed + self._store_probe_last_failed)
        if wire_total == 0 and store_total == 0:
            return None
        bad = verdict["failures"] + verdict["errors"]
        at_threshold = self._probe_state_at_threshold()
        divergent = (bad > 0 and at_threshold) or (
            bad == 0 and not at_threshold)
        if not divergent:
            return None
        key = (
            verdict.get("turn"), verdict["ran"], verdict["failures"],
            verdict["errors"], self._probe_last_passed,
            self._store_probe_last_passed,
        )
        if key == self._divergence_last_key:
            return None
        self._divergence_last_key = key
        event = {
            "turn": self.turn,
            "verdict_ran": verdict["ran"],
            "verdict_failures": verdict["failures"],
            "verdict_errors": verdict["errors"],
            "wire_passed": self._probe_last_passed,
            "wire_total": wire_total,
            "store_passed": self._store_probe_last_passed,
            "store_total": store_total,
        }
        self.verdict_divergences.append(event)
        self._trace("verdict_divergence", **event)
        note = (
            "Machinery verdict-divergence note: your own test "
            f"verdict reads {verdict['ran']} ran, "
            f"{verdict['failures']} failures, "
            f"{verdict['errors']} errors, but the machinery "
            f"probes read wire {self._probe_last_passed}/"
            f"{wire_total} and store "
            f"{self._store_probe_last_passed}/{store_total}. "
            "The divergence itself is the object now: trust the "
            "machinery numbers, reconcile the difference (your "
            "tests may not pin the contract), and act on the "
            "probe state."
        )
        if bad == 0 and not at_threshold:
            # K3: a clean own verdict against failing probes is
            # the run-108 shape (own 18/18, store probes 5/16).
            # The SECOND such divergence in a run stops being a
            # note: the machinery injects the failing probe cases
            # themselves into the worktree as a test file, and
            # the run's own-test verdict counts against it from
            # then on.
            self._clean_divergence_count += 1
            if (
                self._clean_divergence_count >= 2
                and not self.probe_test_injections
            ):
                injected = self._inject_probe_tests()
                if injected:
                    note += "\n" + injected
        return note

    def _inject_probe_tests(self) -> str | None:
        """K3: write the currently failing probe cases into the
        worktree as tests/test_probe_pinned.py (machinery-written,
        from the probe generators). Each generated test re-runs
        the machinery probe runner for its battery and asserts
        its probe case passes, so the model's own test loop --
        and its verdict -- now includes the probe cases. Fires
        once per run. Returns the machinery note, or None when
        there is nothing to inject."""
        wire_fail = [
            o["id"] for o in self._probe_last_outcomes
            if o.get("outcome") != "pass" and o.get("id")
        ]
        store_fail = [
            o["id"] for o in self._store_probe_last_outcomes
            if o.get("outcome") != "pass" and o.get("id")
        ]
        # Round N+2 (N+2.1): a construction health-check failure
        # injects even with no failing probe outcomes -- the
        # battery never ran (run 126), so there are no outcomes
        # to inject; the repro case IS the injection.
        construction_repro = bool(
            self._probe_construction
            and not self._probe_construction.get("ok")
            and self._probe_construction.get("failure")
            == "construction_health_check")
        if not wire_fail and not store_fail and not construction_repro:
            return None
        target = self._probe_target()
        if target is None:
            return None
        sources = self._spec_sources()
        wire_cfg: dict[str, Any] = {}
        if wire_fail or construction_repro:
            plan = _compile_probes(sources, self._contract_clauses())
            wire_cfg = {**target, "probes": plan["probes"]}
        store_cfg: dict[str, Any] = {}
        if store_fail:
            store_plan = _compile_store_probes(sources)
            if store_plan is None:
                store_fail = []
            else:
                store_cfg = {
                    "store_module": target["store_module"],
                    "store_class": target["store_class"],
                    "plan": store_plan,
                }
        if not wire_fail and not store_fail and not construction_repro:
            return None
        try:
            content = _probe_pinned_test_source(
                wire_cfg, store_cfg, wire_fail, store_fail)
        except (TypeError, ValueError):
            return None
        if construction_repro:
            content += _CONSTRUCTION_REPRO_TEST_SOURCE
        if "S13" in store_fail:
            # Round N+2 (N+2.3): S13's pinned case carries
            # explicit type assertions on the outcome fields.
            content += _S13_TYPE_TEST_SOURCE
        path = self.worktree / "tests" / "test_probe_pinned.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        rel = "tests/test_probe_pinned.py"
        self._own_test_files.add(rel)
        event = {
            "turn": self.turn,
            "path": rel,
            "wire_ids": wire_fail,
            "store_ids": store_fail,
            "construction_repro": construction_repro,
        }
        self.probe_test_injections.append(event)
        self._trace("probe_test_injection", **event)
        ids = ", ".join(
            wire_fail + store_fail
            + (["construction_health"] if construction_repro else []))
        return (
            "Machinery probe-test injection: your own tests have "
            "read clean against failing machinery probes twice, "
            f"so the machinery has written the failing probe "
            f"cases ({ids}) into {rel} as tests. Run your test "
            "suite including that file: your verdict now counts "
            "against the probe cases themselves. Fix the "
            "implementation until the injected tests pass."
        )

    def _return_shape_mismatch(
        self, source: str, construction: dict[str, Any] | None
    ) -> str | None:
        """G2b rider: name return-shape mismatches -- the pinned
        factory's result lacking the pinned surface (run 98's
        failure: "the pinned factory's result has no
        serve_forever", carried as mismatch: null because the
        signature diff covered parameters only)."""
        error = str((construction or {}).get("error", ""))
        missing_surface = list(
            (construction or {}).get("missing_surface") or [])
        if source == "wire" and missing_surface:
            # K2: name the full missing pinned surface. A tuple
            # return keeps its own sharper note (it explains the
            # shape); any other result gets the missing attribute
            # names verbatim (run 107's wrapper lacked
            # server_address and carried mismatch: null).
            tuple_note = self._tuple_return_note()
            if tuple_note is not None:
                return tuple_note
            return (
                "Machinery construction-mismatch note: the "
                "pinned factory's result is missing pinned "
                "surface attribute(s): "
                + ", ".join(missing_surface)
                + " -- the pinned construction must return the "
                "server object itself, exposing serve_forever, "
                "server_address and shutdown, not a wrapper or "
                "partial object around it."
            )
        if source == "wire" and "serve_forever" in error:
            return (
                "Machinery construction-mismatch note: the "
                "pinned factory's result has no serve_forever "
                "-- returned a tuple? The pinned construction "
                "must return the server object itself (exposing "
                "serve_forever), not a tuple or wrapper around "
                "it."
            )
        if source != "wire":
            return None
        return self._tuple_return_note()

    def _tuple_return_note(self) -> str | None:
        """The G2b tuple note when the pinned factory's source
        returns a tuple, else None."""
        target = self._probe_target()
        if target is None:
            return None
        try:
            module = target["server_module"]
            symbol = target["factory"]
            path = self.worktree / (
                module.replace(".", "/") + ".py")
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if not (
                    isinstance(node, ast.FunctionDef)
                    and node.name == symbol
                ):
                    continue
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Return) and isinstance(
                            sub.value, ast.Tuple):
                        return (
                            "Machinery construction-mismatch "
                            f"note: {symbol} in {module}.py "
                            "returns a tuple -- the pinned "
                            "factory's result has no serve_forever "
                            "on a tuple. Return the server object "
                            "itself."
                        )
                return None
            return None
        except (OSError, SyntaxError, UnicodeDecodeError):
            return None

    def _maybe_nudge(self, name: str, args: dict[str, Any], result: str) -> str | None:
        notes: list[str] = []
        if self.first_write_turn is None:
            # Run 49 first wrote at turn 14 after a turn-12 nudge.
            # Escalate earlier and direct the next action explicitly;
            # stages are non-resetting like every other nudge budget.
            if self.turn >= 8 and 8 not in self._no_write_nudge_stages:
                self._no_write_nudge_stages.add(8)
                notes.append(
                    f"Machinery note: turn {self.turn} of "
                    f"{self.config.max_turns} and no file has been written "
                    "yet. STOP exploring: your next tool call must be "
                    "write_file or edit_file. Write the first module from "
                    "what you have now; targeted reads and revisions come "
                    "after tests expose concrete gaps."
                )
            elif self.turn >= 12 and 12 not in self._no_write_nudge_stages:
                self._no_write_nudge_stages.add(12)
                notes.append(
                    f"Machinery note: turn {self.turn} of "
                    f"{self.config.max_turns} and still no file has been "
                    "written. This is the final write nudge: write an "
                    "incomplete first module on your next tool call, even "
                    "if details remain uncertain. Do not read, search, or "
                    "list files again before that write."
                )
        # No-write streak nudge (once per streak episode): rotation
        # 50-53 never converted test output into an edit; name the
        # written files and the coming refusal while turns remain.
        streak = self._no_write_streak()
        if (
            streak is not None
            and streak >= self.config.streak_nudge_turns
            and self._last_write_turn not in self._streak_nudged_episodes
        ):
            self._streak_nudged_episodes.add(self._last_write_turn)
            written = ", ".join(sorted(self._files_written)) or "(none)"
            notes.append(
                f"Machinery note: {streak} turns since your last edit "
                f"(turn {self.turn} of {self.config.max_turns}). Files "
                f"written: {written}. Convert what you know into an "
                "edit_file/write_file change now, re-run the tests, or "
                "submit. At "
                f"{self.config.streak_refuse_turns} turns without an "
                "edit, exploration commands will be refused."
            )
        if self.turn >= self.config.endgame_turn and not self._endgame_nudged:
            self._endgame_nudged = True
            notes.append(
                f"Machinery note: turn {self.turn} of "
                f"{self.config.max_turns} -- endgame. Exploration "
                "commands are refused from here. Edit, run tests, or "
                "call submit_and_exit; submitting with partial checks "
                "passing beats exhausting the turn budget."
            )
        # Identical-call repetition is no longer an advisory nudge:
        # Round A steal #3 tracks per-signature identical-result
        # streaks over all tools and refuses the repeat outright
        # (the repeat_call refusal in run()).
        if name == "run_commands":
            for command in args.get("commands") or []:
                command = str(command)
                if (
                    self._failed_command_counts[command] >= 3
                    and command not in self._nudged_commands
                ):
                    self._nudged_commands.add(command)
                    notes.append(
                        "Machinery note: this command has failed 3 times "
                        f"unchanged: {command!r}. Fix the cause (read the "
                        "error, check the filesystem) before running it again."
                    )
        if not notes:
            return None
        note = "\n".join(notes)
        self.nudges_fired.append({"turn": self.turn, "note": note})
        self._trace("nudge", note=note)
        return note

    # -- main loop ------------------------------------------------------------

    def run(self) -> ToolLoopResult:
        self._started = time.time()
        self.messages = self._opening_messages()
        self._trace(
            "run_start",
            worktree=str(self.worktree),
            model=self.settings.model,
            max_turns=self.config.max_turns,
        )
        terminal = "budget"
        detail = f"turn budget {self.config.max_turns} exhausted"
        consecutive_no_tool = 0

        for turn in range(1, self.config.max_turns + 1):
            self.turn = turn
            if time.time() - self._started > self.config.wall_seconds:
                terminal, detail = "wall", "wall-clock budget exhausted"
                break
            offered_tools = (
                RESTRICTED_TOOL_DEFINITIONS
                if self._refusal_escalation_active
                else TOOL_DEFINITIONS
            )
            offered_tool_names = [
                definition["function"]["name"]
                for definition in offered_tools
            ]
            if self._refusal_escalation_active:
                self._tool_restriction_turns.append(turn)
                self._trace(
                    "tool_restriction",
                    offered_tools=offered_tool_names,
                )
            # The budgeter always returns an estimate (Round C):
            # the escape valve degrades context rather than
            # terminating the run on compaction failure.
            # Round L (L2): a pending submit confirmation fires
            # FIRST this turn, machinery-invoked, before the model
            # is called. If the state holds it is the second
            # consecutive crossing and the hook submits; if it
            # dropped, the hook has already disarmed.
            if self._machinery_second_pending:
                # Round N+5 (N+5.2): the machinery executes its
                # own confirmation completion FIRST this turn,
                # before the model is called -- whether the
                # model would have triggered a probe is no
                # longer in the conversion path.
                second_text = \
                    self._execute_machinery_second_completion()
                if second_text:
                    self.messages.append(
                        {"role": "user", "content": second_text})
            if self._submit_confirmation_pending:
                self._submit_confirmation_pending = False
                self.submit_confirmation_probes += 1
                self._trace(
                    "submit_confirmation_probe", turn=turn)
                self.messages.append(
                    {"role": "user",
                     "content": self._auto_probe("submit_confirmation")}
                )
            # G1 point 3 (idle streak): 8 turns without an edit
            # while no probe has run yet -- run 90's shape,
            # intercepted by machinery instead of never.
            if (
                not self._auto_idle_fired
                and self.probe_invocations == 0
                and self.probe_auto_invocations == 0
                and turn - self._last_edit_turn
                >= self.config.auto_probe_idle_turns
                and self._auto_probe_available()
            ):
                self._auto_idle_fired = True
                self.messages.append(
                    {"role": "user",
                     "content": self._auto_probe("idle_streak")}
                )
            machinery_terminal = self._machinery_submit_terminal()
            if machinery_terminal is not None:
                terminal, detail = machinery_terminal
                break
            stagnation_terminal = self._stagnation_terminal()
            if stagnation_terminal is not None:
                terminal, detail = stagnation_terminal
                break
            # H4-E1: probe-less early budget-bank, checked per
            # turn so a refusal/no-write streak that grows after
            # the last test execution still banks early. The
            # verdict evaluation itself is deduped inside the
            # hook; this call only reads the bank state.
            probeless_terminal = self._probeless_budget_terminal()
            if probeless_terminal is not None:
                terminal, detail = probeless_terminal
                break
            disconnect_terminal = self._disconnect_terminal()
            if disconnect_terminal is not None:
                terminal, detail = disconnect_terminal
                break
            collapse_terminal = self._collapse_terminal()
            if collapse_terminal is not None:
                terminal, detail = collapse_terminal
                break
            if self._late_terminal_result is not None:
                # Round N+5 (N+5.3): a late act executed its
                # terminal at fire time; it lands here, in the
                # same turn it fired, not past the budget.
                terminal, detail = self._late_terminal_result
                break
            estimate = self._budgeted_messages(offered_tools)
            self.request_token_estimates.append(estimate)
            self.peak_request_tokens = max(self.peak_request_tokens, estimate)
            try:
                message = self.chat_fn(self.messages, offered_tools, self.settings)
            except Exception as exc:
                # Transport recovery by error class (Round A steals
                # #6/#9, Cline's provider-retry classification in
                # place of the literal "HTTP 500" match):
                # - overflow: force one hard compaction and retry
                #   once, only if the request verifiably shrank;
                #   once per run (Cline's overflow path).
                # - transient classes (server, rate limit,
                #   network): one perturbed retry -- never
                #   byte-identical, since run 64 proved the
                #   identical request at temperature 0.0 reproduces
                #   the serving layer's malformed-call 500. The
                #   retry appends a machinery note naming the
                #   failure and raises this one call's temperature
                #   to at least 0.2.
                # - auth, other client errors, unknown classes:
                #   terminal immediately. A second failure on any
                #   recovery path is terminal, recorded as before.
                error_class = _classify_transport_error(exc)
                message = None
                fatal: str | None = None
                if (
                    error_class == "overflow"
                    and not self._overflow_recovery_attempted
                ):
                    self._overflow_recovery_attempted = True
                    tokens_before = self._estimate_tokens(
                        self.messages, offered_tools
                    )
                    self._compact(hard=True, tools=offered_tools)
                    tokens_after = self._estimate_tokens(
                        self.messages, offered_tools
                    )
                    shrank = tokens_after < tokens_before
                    self._overflow_recoveries.append(
                        {
                            "turn": self.turn,
                            "error": str(exc)[:300],
                            "tokens_before": tokens_before,
                            "tokens_after": tokens_after,
                            "shrank": shrank,
                        }
                    )
                    self._trace(
                        "overflow_recovery",
                        error=str(exc)[:300],
                        tokens_before=tokens_before,
                        tokens_after=tokens_after,
                        shrank=shrank,
                    )
                    if shrank:
                        try:
                            message = self.chat_fn(
                                self.messages, offered_tools,
                                self.settings,
                            )
                        except Exception as exc2:
                            fatal = str(exc2)
                        else:
                            estimate = tokens_after
                            self.request_token_estimates.append(
                                tokens_after
                            )
                            self.peak_request_tokens = max(
                                self.peak_request_tokens, tokens_after
                            )
                if (
                    message is None
                    and fatal is None
                    and error_class in RETRYABLE_TRANSPORT_CLASSES
                ):
                    # T1 (Round J): truncated_tool_call is a
                    # length-shaped failure -- a temperature
                    # perturbation cannot shorten it. It gets up
                    # to 3 attempts total, each retry note naming
                    # the failure and instructing a split write.
                    # Other transient classes keep the standing
                    # one perturbed retry. A retry that returns a
                    # different tool than the failed one is a
                    # named retry_substituted_call event, never a
                    # silent success (run 103 turn 10 lost a
                    # write_file that way).
                    truncated = (
                        error_class == "truncated_tool_call")
                    max_retries = 2 if truncated else 1
                    # K4: parse the failed tool name tolerantly
                    # (the serving error reaches the loop
                    # JSON-escaped as often as plain; Round J
                    # recorded failed_tool null 5/5).
                    failed_tool = _failed_tool_from_error(str(exc))
                    # K4: size instrumentation records the RETRY
                    # payload actually sent/returned, never a
                    # history max (Round J recorded 103B as the
                    # size of a truncated call). The record is
                    # stamped after the attempt's outcome is
                    # known, below.
                    attempt = 0
                    last_exc: BaseException = exc
                    while (
                        message is None and fatal is None
                        and attempt < max_retries
                    ):
                        attempt += 1
                        if truncated:
                            # Round N (N3): the first truncated
                            # retry caps the payload at HALF the
                            # failed call's size with a two-part
                            # write instruction; a second
                            # truncation of the same target gets
                            # the machinery split directive (split
                            # at a line boundary into two calls --
                            # _split_write_payload's halves).
                            if attempt <= 1:
                                note_text = (
                                    "Machinery note: the serving "
                                    "layer rejected your previous "
                                    "tool call because its arguments "
                                    "were truncated JSON (unexpected "
                                    "end of JSON input) -- a "
                                    "length-shaped failure, named "
                                    "class truncated_tool_call. Do "
                                    "NOT re-send the same oversized "
                                    "call. CAP: your retry payload "
                                    "must be at most HALF the size "
                                    "of the failed call. Use a "
                                    "two-part write: emit write_file "
                                    "with only the first part of "
                                    "the file (at most half), then "
                                    "append the remaining part with "
                                    "an edit_file call anchored on "
                                    "the last line of part one."
                                )
                            else:
                                note_text = (
                                    "Machinery note: this is the "
                                    "SECOND truncation of the same "
                                    "write_file target. The "
                                    "machinery split directive now "
                                    "applies: split the pending "
                                    "payload at a line boundary "
                                    "into exactly two calls -- "
                                    "write_file carrying the first "
                                    "half of the lines only, then "
                                    "one edit_file appending the "
                                    "second half. Do NOT emit the "
                                    "whole file in one call again; "
                                    "that shape has failed twice."
                                )
                        elif error_class == "server":
                            note_text = (
                                "Machinery note: the serving layer "
                                "rejected your previous response as a "
                                "malformed tool call (HTTP 500). Re-emit "
                                "one complete tool call with valid JSON "
                                "arguments. If a write_file payload is "
                                "too large to emit reliably, write a "
                                "smaller complete file or use edit_file "
                                "for a smaller anchored change."
                            )
                        else:
                            note_text = (
                                "Machinery note: the serving layer "
                                "dropped your previous response to a "
                                f"transient {error_class} error. Re-emit "
                                "one complete tool call with valid JSON "
                                "arguments."
                            )
                        retry_note = {
                            "role": "user", "content": note_text}
                        retry_messages = [
                            *self.messages, retry_note]
                        # K4: the retry REQUEST's payload size --
                        # the fallback figure when the attempt
                        # returns no call at all.
                        size_estimate = len(json.dumps(
                            retry_messages, default=str))
                        size_basis = "retry_request"
                        retry_estimate = self._estimate_tokens(
                            retry_messages, offered_tools
                        )
                        note_included = (
                            retry_estimate
                            <= self.config.max_request_tokens
                        )
                        if not note_included:
                            retry_messages = self.messages
                            retry_estimate = estimate
                        retry_temperature = max(
                            self.settings.temperature, 0.2
                        )
                        retry_settings = replace(
                            self.settings,
                            temperature=retry_temperature
                        )
                        perturbation = (
                            "machinery_note+temperature"
                            if note_included
                            else "temperature_only_request_ceiling"
                        )
                        self.peak_request_tokens = max(
                            self.peak_request_tokens, retry_estimate
                        )
                        candidate = None
                        retry_exc: Exception | None = None
                        try:
                            candidate = self.chat_fn(
                                retry_messages, offered_tools,
                                retry_settings
                            )
                        except Exception as exc2:
                            retry_exc = exc2
                        # K4: stamp the retry record now that the
                        # attempt's outcome is known. On success
                        # the size figure is the retry call's own
                        # argument payload (basis retry_payload);
                        # a sub-1000B payload is never recorded
                        # as the size estimate of a truncated
                        # write_file call -- the estimate is null
                        # instead, with the basis naming why.
                        retry_call_size: int | None = None
                        _retry_calls = (
                            candidate.get("tool_calls") or []
                            if candidate is not None else [])
                        if _retry_calls:
                            retry_call_size = sum(
                                len(json.dumps(
                                    (c.get("function") or {}).get(
                                        "arguments"),
                                    default=str))
                                for c in _retry_calls
                            )
                            if (
                                failed_tool == "write_file"
                                and retry_call_size < 1000
                            ):
                                size_estimate = None
                                size_basis = (
                                    "retry_payload_below_"
                                    "write_file_truncation_minimum")
                            else:
                                size_estimate = retry_call_size
                                size_basis = "retry_payload"
                        else:
                            # Round L (L4 rider): EVERY attempt is
                            # stamped, attempt 1 included. Where
                            # the attempt returns no call (it raised,
                            # or returned content only), the retry
                            # payload size is null and the basis
                            # says so -- Round K's run 112 attempt 1
                            # instead carried the retry REQUEST's
                            # size under basis "retry_request" with
                            # the payload size null and unexplained.
                            retry_call_size = None
                            size_estimate = None
                            size_basis = "no_call_returned"
                        retry_record = {
                            "turn": self.turn,
                            "error": str(last_exc)[:300],
                            "error_class": error_class,
                            "attempt": attempt,
                            # Round N (N3): the payload cap and
                            # split directive carried by this
                            # attempt's retry note.
                            "payload_cap_fraction": (
                                0.5 if truncated else None),
                            "split_directive": bool(truncated),
                            "perturbation": perturbation,
                            "retry_temperature":
                                retry_temperature,
                            "retry_request_tokens_estimate":
                                retry_estimate,
                            "failed_tool": failed_tool,
                            "failed_call_argument_size_estimate":
                                size_estimate,
                            "retry_call_argument_size":
                                retry_call_size,
                            "size_basis": size_basis,
                        }
                        self._transport_retries.append(retry_record)
                        self._trace("transport_retry", **retry_record)
                        if retry_exc is not None:
                            if attempt >= max_retries:
                                fatal = str(retry_exc)
                            else:
                                last_exc = retry_exc
                            continue
                        message = candidate
                        returned_tools = [
                            str(
                                (c.get("function") or {}).get(
                                    "name", "")
                            )
                            for c in (
                                candidate.get("tool_calls") or [])
                        ]
                        if (
                            failed_tool and returned_tools
                            and failed_tool not in returned_tools
                        ):
                            sub = {
                                "turn": self.turn,
                                "failed_tool": failed_tool,
                                "returned_tools": returned_tools,
                                "attempt": attempt,
                            }
                            self.retry_substituted_calls.append(
                                sub)
                            self._trace(
                                "retry_substituted_call", **sub)
                        if note_included:
                            # Keep history identical to the
                            # request that produced the recovered
                            # turn.
                            self.messages.append(retry_note)
                if message is None:
                    if (
                        error_class == "truncated_tool_call"
                        and failed_tool == "write_file"
                    ):
                        # Round N (N3): transport exhaustion
                        # after the split directive terminates
                        # as a budget-preserving partial state,
                        # not a run error -- the worktree keeps
                        # every edit that landed, and the record
                        # names the partial state. Round M lost
                        # runs 118/119 as error terminals at
                        # t49/t38 with 22 turns unspent in 119.
                        event = {
                            "turn": self.turn,
                            "failed_tool": failed_tool,
                            "files_written": sorted(self._files_written),
                        }
                        self.truncated_split_exhaustions.append(event)
                        self._trace(
                            "truncated_split_exhaustion", **event)
                        terminal = "budget"
                        detail = (
                            "transport exhaustion after machinery "
                            "split directive: partial state "
                            "preserved (truncated write_file "
                            "exhausted its retries; worktree "
                            "snapshot files: "
                            + (", ".join(event["files_written"])
                               or "(none)") + ")"
                        )
                        break
                    terminal = "error"
                    detail = (
                        "transport error: "
                        f"{fatal if fatal is not None else exc}"
                    )
                    self._trace(
                        "transport_error",
                        error=detail,
                        error_class=error_class,
                    )
                    break
            self._trace(
                "model_turn",
                request_tokens_estimate=estimate,
                offered_tools=offered_tool_names,
                tool_restriction_active=(
                    turn in self._tool_restriction_turns
                ),
                content_chars=len(str(message.get("content") or "")),
                tool_calls=[
                    (c.get("function") or {}).get("name")
                    for c in (message.get("tool_calls") or [])
                ],
            )
            tool_calls = message.get("tool_calls") or []
            # Preserve the assistant turn as returned (content + calls).
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content") or "",
            }
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            self.messages.append(assistant_msg)

            if not tool_calls:
                if (
                    self._last_done_reason == "length"
                    and self._truncation_recovery_streak
                    < self.config.truncation_recovery_limit
                ):
                    # Steal #7 (Cline
                    # recoverFromIncompleteMaxTokensTurn): the
                    # turn hit the output limit before a usable
                    # call landed -- recover with a conciseness
                    # nudge instead of counting the turn toward
                    # the no-tool death. The streak resets on any
                    # turn that produces a tool call.
                    self._truncation_recovery_streak += 1
                    self._truncation_recoveries += 1
                    self._trace(
                        "truncation_recovery",
                        streak=self._truncation_recovery_streak,
                        limit=self.config.truncation_recovery_limit,
                    )
                    self.messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Machinery note: your previous "
                                "response hit the output-token limit "
                                "before a tool call completed. Be "
                                "concise: emit one complete tool "
                                "call. For a large file, write a "
                                "smaller complete file first or use "
                                "edit_file for anchored changes."
                            ),
                        }
                    )
                    continue
                consecutive_no_tool += 1
                if consecutive_no_tool >= 3:
                    terminal = "error"
                    detail = "model produced no tool call 3 turns in a row"
                    break
                # Steal #8 (Cline's completion reminder): the
                # no-tool note names the terminal tools outright.
                self.messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Machinery note: no tool was called. "
                            "This run is not complete until you "
                            "call one of these terminal tools: "
                            "submit_and_exit, give_up. Continue "
                            "working through the offered tools ("
                            + ", ".join(offered_tool_names)
                            + ") if requirements are not met; if "
                            "the task is complete, call "
                            "submit_and_exit now."
                        ),
                    }
                )
                continue
            consecutive_no_tool = 0
            self._truncation_recovery_streak = 0

            stop = False
            turn_tool_failed = False
            for call in tool_calls:
                fn = call.get("function") or {}
                name = str(fn.get("name", ""))
                self.tool_histogram[name] += 1
                args, parse_error = _parse_tool_arguments(
                    name, fn.get("arguments")
                )
                signature = (
                    _call_signature(name, args)
                    if args is not None and name not in TERMINAL_TOOLS
                    else None
                )
                exit_codes: list[int] = []
                executed = False
                refusals_before = len(self.refusals)
                if not name:
                    # Distinct malformed classes (steal #1):
                    # missing name / invalid arguments never
                    # execute; the error is the tool result.
                    result = (
                        "ERROR: tool call did not name a tool "
                        "(missing function name). The call was NOT "
                        "executed. Re-emit the call naming one of "
                        "the offered tools."
                    )
                    self._record_malformed(name, "missing_name", result)
                    turn_tool_failed = True
                elif parse_error is not None:
                    result = parse_error
                    self._record_malformed(
                        name, "invalid_arguments", result
                    )
                    turn_tool_failed = True
                elif (
                    self._refusal_escalation_active
                    or turn in self._tool_restriction_turns
                ) and name not in CONVERSION_TOOLS:
                    # Refusal-loop escalation (rotation 58-65):
                    # after K refusals with no successful write,
                    # only conversion tools are offered. This is
                    # the backstop for a model emitting an absent
                    # tool anyway (or a later call in the same
                    # assistant turn after the latch fires); it is
                    # refused with that directive, stamped.
                    call_hash = hashlib.sha256(
                        json.dumps(
                            [name, args], sort_keys=True, default=str
                        ).encode()
                    ).hexdigest()
                    run_hash = None
                    if name == "run_commands":
                        commands = args.get("commands") or []
                        if isinstance(commands, str):
                            commands = [commands]
                        run_hash = hashlib.sha256(
                            json.dumps(
                                [str(c) for c in commands]
                            ).encode()
                        ).hexdigest()
                    result, exit_codes = self._refuse(
                        "refusal_escalation",
                        "[refused by machinery: "
                        f"{self._consecutive_refusals} refusals since "
                        "your last successful edit. Only write_file, "
                        "edit_file, submit_and_exit, and give_up are "
                        "offered until you write. Convert what the "
                        "results already show into an edit, or submit "
                        "-- submitting with partial checks passing "
                        "beats exhausting the turn budget.]",
                        run_hash=run_hash,
                        call_hash=call_hash,
                    )
                    turn_tool_failed = True
                elif (
                    signature is not None
                    and self._signature_streak(signature)
                    >= self.config.signature_repeat_threshold
                ):
                    # Steal #3: an identical call (any tool) that
                    # has already returned the identical result
                    # this many times in a row is refused before
                    # it executes; only a differing result for the
                    # same signature resets the streak.
                    result, exit_codes = self._refuse(
                        "repeat_call",
                        "[refused by machinery: this identical "
                        f"{name} call has already returned the "
                        "identical result "
                        f"{self._signature_streak(signature)} times "
                        "across this run, and nothing about it has "
                        "changed. Repeating it cannot produce new "
                        "information. Change the call, edit a file, "
                        "or call submit_and_exit / give_up.]",
                        call_hash=signature,
                    )
                    turn_tool_failed = True
                elif name == "submit_and_exit" and turn_tool_failed:
                    # Steal #8 (Roo's didToolFailInCurrentTurn):
                    # completion is refused when a tool already
                    # failed on this turn -- the submission would
                    # rest on unverified work.
                    result, exit_codes = self._refuse(
                        "submit_after_failure",
                        "[refused by machinery: a tool call "
                        "already failed on this turn, so this "
                        "submission rests on unverified work. Fix "
                        "the failure or re-run the check, then "
                        "submit on a later turn.]",
                    )
                    turn_tool_failed = True
                elif name == "submit_and_exit":
                    # B4(a): the gate never fires inside the
                    # deadline window -- a hold with fewer than
                    # submit_gate_deadline_turns left is a refusal
                    # in disguise (run 73: gate at turn 59 of 60,
                    # the last turn spent re-reading, budget death).
                    in_deadline = (
                        self.turn
                        > self.config.max_turns
                        - self.config.submit_gate_deadline_turns
                    )
                    clauses = (
                        []
                        if self._submit_gate_fired or in_deadline
                        else self._contract_clauses()
                    )
                    pre_submit_note = None
                    if (
                        not self._pre_submit_probe_fired
                        and (
                            self.probe_invocations
                            + self.probe_auto_invocations
                            == 0
                            or self._edits_since_probe > 0
                        )
                        and self._auto_probe_available()
                    ):
                        # G1 point 4 (pre-submit): the first
                        # submit triggers an auto-probe and the
                        # outcomes return once as a machinery
                        # note BEFORE the submit is processed.
                        # Not a pass/fail gate: the model still
                        # decides, on its next submit. Skipped
                        # when a probe already ran against the
                        # current code (nothing new to learn).
                        self._pre_submit_probe_fired = True
                        pre_submit_note = (
                            "[submit paused by machinery: an "
                            "auto-probe ran first; its outcomes "
                            "follow. Your submit was NOT processed. "
                            "Fix what the probes expose, or submit "
                            "again to confirm -- the decision is "
                            "yours.]\n"
                            + self._auto_probe("pre_submit")
                        )
                    if pre_submit_note is not None:
                        result = pre_submit_note
                    elif clauses:
                        # Coverage hold (Round D): the excerpt
                        # gate's re-read demand failed its own
                        # purpose -- runs 78/81 submitted own
                        # tests 20/20 and 19/19 green against a
                        # scorer at 5/22 and 4/22, because the
                        # model's tests were written from its own
                        # reading of the spec and the re-read
                        # changed nothing. Hold the first submit
                        # once and return the extracted clause
                        # list with a coverage demand instead:
                        # per clause, cite the executed test that
                        # pins it, or say it is untested. One hold
                        # only; the confirming submit is accepted
                        # with the mapping parsed and stamped.
                        self._submit_gate_fired = True
                        self._submit_gate_turn = self.turn
                        self._submit_gate_excerpt_lines = len(clauses)
                        self._coverage_hold_fired = True
                        self._coverage_hold_turn = self.turn
                        self._coverage_clauses = clauses
                        self._coverage_test_execs_at_hold = (
                            self.test_executions
                        )
                        self._trace(
                            "submit_gate", excerpt_lines=len(clauses)
                        )
                        self._trace(
                            "coverage_hold",
                            clause_count=len(clauses),
                            clauses=[c["id"] for c in clauses],
                        )
                        listing = "\n".join(
                            f"{c['id']} [{c['source']}] {c['text']}"
                            for c in clauses
                        )
                        result = (
                            "[submit held by machinery for a "
                            "contract-coverage check. The machinery "
                            "extracted these clauses from the "
                            "specification:\n"
                            + listing
                            + "\nYour own tests passing proves only "
                            "that the code matches your reading of "
                            "the spec. For EACH clause above, your "
                            "confirming submit's summary must cite "
                            "the test you ran that pins it -- file "
                            "and test name, e.g. 'C1: "
                            "tests/test_x.py::test_y' -- or state "
                            "'Cn: untested'. A clause you neither "
                            "cite nor mark untested is recorded as "
                            "uncovered. If a clause is untested, "
                            "add the test, run it, then submit with "
                            "the mapping; or submit with the "
                            "mapping as-is to confirm anyway.]"
                        )
                    elif (
                        self._submit_gate_fired
                        and not self._submit_gate_verified
                        and not self._submit_gate_verify_refused
                        and not self._coverage_mapping_present(
                            str(args.get("summary", ""))
                        )
                    ):
                        # B4(b): the gate-to-resubmit contract.
                        # Between the hold and the confirming
                        # resubmit, the loop requires one executed
                        # task-scoped test run or one substantive
                        # edit; run 71's resubmit followed re-reads
                        # only, and the broken wire shape passed
                        # straight through. Refused once.
                        self._submit_gate_verify_refused = True
                        self.submit_gate_verify_refusals += 1
                        self._trace("submit_gate_unverified")
                        result, exit_codes = self._refuse(
                            "submit_gate_unverified",
                            "[refused by machinery: your first "
                            "submit was held for a spec check, and "
                            "since then you have neither run your "
                            "task's tests nor made a substantive "
                            "edit -- the verification the gate "
                            "asked for has not happened. Run your "
                            "task's own tests or edit the "
                            "implementation, then submit again. "
                            "This refusal fires once.]",
                        )
                        turn_tool_failed = True
                    else:
                        if (
                            self._coverage_hold_fired
                            and self._coverage_report is None
                        ):
                            self._coverage_report = (
                                self._parse_coverage(
                                    str(args.get("summary", ""))
                                )
                            )
                            self._trace(
                                "coverage_report",
                                clause_count=self._coverage_report[
                                    "clause_count"
                                ],
                                cited=len(
                                    self._coverage_report["cited"]
                                ),
                                declared_untested=len(
                                    self._coverage_report[
                                        "declared_untested"
                                    ]
                                ),
                                uncited=self._coverage_report[
                                    "uncited"
                                ],
                                post_hold_test_executions=(
                                    self._coverage_report[
                                        "post_hold_test_executions"
                                    ]
                                ),
                                confirmed_anyway=self._coverage_report[
                                    "confirmed_anyway"
                                ],
                            )
                        # B6(b): the machinery's executed test
                        # verdict prefixes the model's summary, so
                        # the claim is never printed without the
                        # count next to it.
                        model_summary = str(args.get("summary", ""))
                        terminal = "submit"
                        detail = (
                            f"[machinery test verdict: "
                            f"{self._test_verdict_line()}]\n"
                            f"{model_summary}"
                        )
                        result = "terminal: submit_and_exit recorded; scorer/judge decides the verdict"
                        stop = True
                elif name == "give_up":
                    terminal, detail = "give_up", str(args.get("reason", ""))
                    result = "terminal: give_up recorded"
                    stop = True
                elif (
                    self._breaker_file is not None
                    and self.turn <= self._breaker_until_turn
                    and not (
                        name in ("write_file", "edit_file")
                        and self._breaker_file
                        in str(args.get("path", ""))
                    )
                ):
                    # Round N+4 (N+4.2): breaker-restricted
                    # surface -- for 3 turns after the breaker
                    # fires, only write/edit on the implicated
                    # file is callable.
                    result, exit_codes = self._refuse(
                        "refusal_loop_breaker",
                        "[refused by machinery: refusal-loop "
                        "breaker (N+4.2) -- the machinery has "
                        "re-probed the store and wire batteries; "
                        "for the next 3 turns only write_file / "
                        "edit_file on " + self._breaker_file
                        + " is accepted.]")
                    turn_tool_failed = True
                elif (
                    self._edit_only_file is not None
                    and not (
                        name == "edit_file"
                        and self._edit_only_file
                        in str(args.get("path", ""))
                    )
                ):
                    # Round N+1 (N+1.4): after the second
                    # store-gate firing, ONLY an edit_file call
                    # on the implicated file is accepted; every
                    # other tool call is refused.
                    result, exit_codes = self._refuse(
                        "edit_only_restriction",
                        "[refused by machinery: edit-only "
                        "restriction -- the store-signature gate "
                        "has fired twice; only edit_file on "
                        + self._edit_only_file
                        + " is accepted until that edit lands.]")
                    turn_tool_failed = True
                elif (
                    self._construction_gate_files
                    and name not in ("write_file", "edit_file")
                ):
                    # K2: the construction gate -- after a
                    # pinned-surface failure, non-edit turns are
                    # refused until an edit lands in the
                    # implicated file. The refusal carries the
                    # missing attribute names.
                    gate_text = (
                        "[refused by machinery: machinery gate -- "
                        + self._gate_reason
                        + ". Until an edit lands in "
                        + ", ".join(sorted(
                            self._construction_gate_files))
                        + ", only edit_file/write_file (and the "
                        "terminal tools) are accepted.]"
                        if self._gate_reason else
                        "[refused by machinery: construction "
                        "gate -- the pinned factory's result is "
                        "missing pinned surface attribute(s): "
                        + ", ".join(self._construction_gate_missing)
                        + ". Until an edit lands in "
                        + ", ".join(sorted(
                            self._construction_gate_files))
                        + ", only edit_file/write_file (and the "
                        "terminal tools) are accepted. Return the "
                        "server object itself, exposing "
                        "serve_forever, server_address and "
                        "shutdown.]"
                    )
                    result, exit_codes = self._refuse(
                        "construction_gate", gate_text)
                    turn_tool_failed = True
                elif name == "search_codebase":
                    result = self._tool_search(args)
                    executed = True
                elif name == "read_files":
                    result = self._tool_read(args)
                    executed = True
                elif name in ("write_file", "edit_file"):
                    blocked = self._off_target_write_gate(args)
                    if blocked is not None:
                        result, exit_codes = blocked
                        turn_tool_failed = True
                    elif name == "write_file":
                        result = self._tool_write(args)
                        executed = True
                    else:
                        result = self._tool_edit(args)
                        executed = True
                elif name == "run_commands":
                    result, exit_codes = self._tool_run(args)
                    executed = True
                elif name == "probe_contract":
                    result = self._tool_probe(args)
                    executed = True
                    # K1: model-invoked probe completions run the
                    # shared post-probe hook too (G6a checked only
                    # the auto-probe path).
                    hook_note = self._post_probe_hook("model")
                    if hook_note:
                        result += "\n" + hook_note
                else:
                    result = f"ERROR: unknown tool {name!r}"
                    executed = True
                # Unified failure accounting (steal #2): refusals
                # (including _tool_run's internal ones) and
                # malformed calls already accounted themselves in
                # _refuse / _record_malformed; executed calls feed
                # the counter by outcome and record their
                # signature's result streak (steal #3).
                if executed:
                    if len(self.refusals) > refusals_before:
                        turn_tool_failed = True
                    else:
                        if signature is not None:
                            sig_result = result
                            if name == "run_commands":
                                # B3: compare outcomes, not the
                                # echoed command headers (see
                                # _strip_command_echo).
                                raw_commands = args.get("commands") or []
                                if isinstance(raw_commands, str):
                                    raw_commands = [raw_commands]
                                sig_result = _strip_command_echo(
                                    result,
                                    [str(c) for c in raw_commands],
                                )
                            self._record_signature_result(
                                signature, sig_result
                            )
                        if name == "probe_contract":
                            # Round F: probe outcomes are
                            # information for the model, never a
                            # loop failure -- a red probe is the
                            # surface working, and counting it
                            # toward escalation would punish the
                            # model for verifying.
                            self._note_success()
                        elif _call_failed(result, exit_codes):
                            self._note_failure(
                                "tool_execution_failed"
                            )
                            turn_tool_failed = True
                        else:
                            self._note_success()
                args_hash = hashlib.sha256(
                    json.dumps(
                        args or {}, sort_keys=True, default=str
                    ).encode()
                ).hexdigest()
                self._activity.append(
                    f"turn {self.turn}: {name} -> {len(result.encode())} bytes"
                    + (f" exits={exit_codes}" if exit_codes else "")
                )
                self._trace(
                    "tool_call",
                    tool=name,
                    args_hash=args_hash,
                    args_truncated=json.dumps(
                        args or {}, default=str
                    )[:500],
                    result_bytes=len(result.encode()),
                    exit_codes=exit_codes,
                )
                self.messages.append(
                    {"role": "tool", "tool_name": name, "content": result}
                )
                nudge = self._maybe_nudge(name, args or {}, result)
                if nudge:
                    self.messages.append({"role": "user", "content": nudge})
                while self._pending_machinery_notes:
                    self.messages.append({
                        "role": "user",
                        "content": self._pending_machinery_notes.pop(0),
                    })
                if not stop:
                    auto_note = self._maybe_auto_probe(
                        name, args or {}, result, executed, exit_codes
                    )
                    if auto_note:
                        self.messages.append(
                            {"role": "user", "content": auto_note}
                        )
                    reprobe_note = self._maybe_construction_reprobe(
                        executed)
                    if reprobe_note:
                        self.messages.append(
                            {"role": "user", "content": reprobe_note}
                        )
                if not stop:
                    machinery_terminal = (
                        self._machinery_submit_terminal())
                    if machinery_terminal is not None:
                        terminal, detail = machinery_terminal
                        stop = True
                    elif self._late_terminal_result is not None:
                        terminal, detail = self._late_terminal_result
                        stop = True
                if stop:
                    break
            if stop:
                break
        else:
            self.turn = self.config.max_turns

        # Round L (L3) + Round M (M1c): one final probe
        # battery at turn-budget exhaustion, before the result
        # record is written. Round K's budget runs carried probe
        # states up to 20 turns stale. Round L fenced the final
        # battery off from the submit hook -- and in run 116
        # that fence is exactly where conversion died (the t60
        # joint reading, wire 25/26 + store 16/16 on a 22/22
        # tree, was recorded and deliberately not acted on).
        # Round M runs the final battery through the hook for
        # ARMING only: a first crossing schedules the L2
        # confirmation, the confirmation probe fires once, and
        # a held state submits at budget end, labelled
        # post_budget_confirmation. Freshness that cannot act
        # is telemetry, not machinery.
        if terminal == "budget" and (
            self._probe_target() is not None
            or self._last_task_test_verdict is not None
        ):
            self._final_probe_phase = True
            try:
                if self._probe_target() is None:
                    # H4-E1: the final budget-phase evaluation
                    # for a probe-less task is the test-verdict
                    # fallback, not a probe battery (there is
                    # nothing to probe). A held green state
                    # submits here, labelled via the shared
                    # machinery-submit record; otherwise the
                    # verdict state is stamped as the final state.
                    self._probeless_test_verdict_hook("final")
                    machinery_terminal = \
                        self._machinery_submit_terminal()
                    if machinery_terminal is not None:
                        terminal, detail = machinery_terminal
                    elif self._last_task_test_verdict is not None:
                        v = self._last_task_test_verdict
                        self._final_probe_state = {
                            "turn": self.turn,
                            "label": "post_budget_probeless",
                            "counted_toward_submit": False,
                            "test_ran": int(v.get("ran", 0)),
                            "test_failures": int(
                                v.get("failures", 0)),
                            "test_errors": int(v.get("errors", 0)),
                            "test_exit_code": int(
                                v.get("exit_code", 0)),
                            "probeless": True,
                        }
                        self._trace(
                            "final_probeless_post_budget",
                            **self._final_probe_state)
                else:
                    self._tool_probe({})
                    self._tool_store_probe()
                    self._post_probe_hook("final")
                    if (
                        self._submit_confirmation_pending
                        and not self._machinery_submit_requested
                    ):
                        self._submit_confirmation_pending = False
                        self.submit_confirmation_probes += 1
                        self._trace(
                            "submit_confirmation_probe", turn=self.turn)
                        self._tool_probe({})
                        self._tool_store_probe()
                        self._post_probe_hook("final")
                    if (
                        self._machinery_second_pending
                        and not self._machinery_submit_requested
                    ):
                        self._execute_machinery_second_completion()
                    machinery_terminal = \
                        self._machinery_submit_terminal()
                    if machinery_terminal is not None:
                        terminal, detail = machinery_terminal
                    else:
                        self._final_probe_state = {
                            "turn": self.turn,
                            "label": "post_budget",
                            "counted_toward_submit": False,
                            "wire_passed": self._probe_last_passed,
                            "wire_failed": self._probe_last_failed,
                            "store_passed":
                                self._store_probe_last_passed,
                            "store_failed":
                                self._store_probe_last_failed,
                        }
                        self._trace(
                            "final_probe_post_budget",
                            **self._final_probe_state)
            except Exception as exc:  # never lose the result record
                self._trace(
                    "final_probe_post_budget_error",
                    error=f"{type(exc).__name__}: {exc}"[:300])
            finally:
                self._final_probe_phase = False

        summary = {
            "model_terminal": terminal,
            "terminal_detail": detail,
            "turns_used": self.turn,
            "tool_histogram": dict(self.tool_histogram),
            "first_write_turn": self.first_write_turn,
            "test_executions": self.test_executions,
            "invented_module_events": self.invented_module_events,
            "invented_module_count": len(self.invented_module_events),
            "peak_request_tokens": self.peak_request_tokens,
            "request_token_estimates": self.request_token_estimates,
            "compaction_count": self.compaction_count,
            "budget_escape_events": self.budget_escape_events,
            "budget_escape_count": len(self.budget_escape_events),
            "budget_breach_count": self._budget_breaches,
            "read_bytes_total": self._read_bytes_total,
            "read_budget_bytes": self.config.read_run_max_bytes,
            "nudges_fired": self.nudges_fired,
            "refusals": self.refusals,
            "refusal_count": len(self.refusals),
            "max_consecutive_refusals": self._max_consecutive_refusals,
            "refusal_escalations": self._refusal_escalations,
            "refusal_escalation_active": self._refusal_escalation_active,
            "tool_restriction_turns": self._tool_restriction_turns,
            "tool_restriction_turn_count": len(
                self._tool_restriction_turns
            ),
            "refused_call_hash_count": len(self._refused_call_hashes),
            "submit_gate_fired": self._submit_gate_fired,
            "submit_gate_turn": self._submit_gate_turn,
            "submit_gate_excerpt_lines": self._submit_gate_excerpt_lines,
            "submit_gate_verify_refusals":
                self.submit_gate_verify_refusals,
            "coverage_hold_fired": self._coverage_hold_fired,
            "coverage_hold_turn": self._coverage_hold_turn,
            "coverage_clauses": self._coverage_clauses,
            "coverage_clause_count": len(self._coverage_clauses),
            "coverage_cited": (
                self._coverage_report["cited"]
                if self._coverage_report else []
            ),
            "coverage_declared_untested": (
                self._coverage_report["declared_untested"]
                if self._coverage_report else []
            ),
            "coverage_uncited": (
                self._coverage_report["uncited"]
                if self._coverage_report
                else [c["id"] for c in self._coverage_clauses]
            ),
            "coverage_post_hold_test_executions": (
                self.test_executions
                - self._coverage_test_execs_at_hold
                if self._coverage_hold_fired else 0
            ),
            "coverage_confirmed_anyway": (
                self._coverage_report["confirmed_anyway"]
                if self._coverage_report else False
            ),
            "coverage_final_submit": (
                "submitted" if self._coverage_report
                else "held_not_confirmed"
                if self._coverage_hold_fired else "no_hold"
            ),
            "probe_invocations": self.probe_invocations,
            "probe_generated_count": self._probe_generated_count,
            "probe_total_run": self._probe_total_run,
            "probe_last_passed": self._probe_last_passed,
            "probe_last_failed": self._probe_last_failed,
            "probe_last_outcomes": self._probe_last_outcomes,
            "probe_construction": self._probe_construction,
            "probe_history": self.probe_history,
            "probe_auto_invocations": self.probe_auto_invocations,
            "probe_auto_history": self.probe_auto_history,
            "probe_auto_triggers": [
                e["trigger"] for e in self.probe_auto_history
            ],
            "probe_pass_trajectory": [
                e["wire_passed"] for e in self.probe_auto_history
            ],
            "store_probe_generated": self._store_probe_generated,
            "store_probe_last_passed": self._store_probe_last_passed,
            "store_probe_last_failed": self._store_probe_last_failed,
            "store_probe_last_outcomes":
                self._store_probe_last_outcomes,
            "store_probe_pass_trajectory": [
                e["store_passed"] for e in self.probe_auto_history
            ],
            "submit_confirmation_scheduled_count":
                self.submit_confirmation_scheduled,
            "submit_confirmation_probe_count":
                self.submit_confirmation_probes,
            "machinery_second_completion_events":
                self.machinery_second_completion_events,
            "machinery_second_completion_scheduled_count":
                self.machinery_second_scheduled,
            "machinery_second_completion_executed_count":
                self.machinery_second_executed,
            "refusal_breaker_no_file_attempts":
                self.refusal_breaker_no_file_attempts,
            "refusal_breaker_no_file_attempt_count": len(
                self.refusal_breaker_no_file_attempts),
            "late_act_events": self.late_act_events,
            "late_act_count": len(self.late_act_events),
            "joint_generation_reprobe_count": self.joint_reprobes,
            "probe_kind_census": self._probe_kind_census,
            "probe_core_last_passed": self._probe_core_passed,
            "probe_core_last_failed": self._probe_core_failed,
            "unreconciled_probe_kinds": sorted(
                UNRECONCILED_PROBE_KINDS),
            "store_signature_gates": self.store_signature_gates,
            "store_signature_gate_count": len(
                self.store_signature_gates),
            "wire_signature_gates": self.wire_signature_gates,
            "wire_signature_gate_count": len(
                self.wire_signature_gates),
            "store_gate_fire_count": self._store_gate_fire_count,
            "edit_only_file": self._edit_only_file,
            "mid_battery_disconnects": self.mid_battery_disconnects,
            "mid_battery_disconnect_count": len(
                self.mid_battery_disconnects),
            "mid_battery_gate_count": self._mid_battery_gate_count,
            "mid_battery_escalations": self.mid_battery_escalations,
            "mid_battery_escalation_count": len(
                self.mid_battery_escalations),
            "disconnect_route_map": self._disconnect_route_map,
            "representation_defect": self._representation_defect,
            "attr_write_refusals": self.attr_write_refusals,
            "attr_write_refusal_count": len(
                self.attr_write_refusals),
            "attr_edit_only_target": self._attr_edit_only_target,
            "store_collapse_events": self.store_collapse_events,
            "collapse_execution_events":
                self.collapse_execution_events,
            "collapse_terminated": self._collapse_terminated,
            "refusal_breaker_events": self.refusal_breaker_events,
            "refusal_breaker_count": len(
                self.refusal_breaker_events),
            "breaker_coherence_events":
                self.breaker_coherence_events,
            "breaker_coherence_count": len(
                self.breaker_coherence_events),
            "probe_starvation_events": self.probe_starvation_events,
            "probe_starvation_count": len(
                self.probe_starvation_events),
            "restriction_coherence_events":
                self.restriction_coherence_events,
            "restriction_coherence_count": len(
                self.restriction_coherence_events),
            "breaker_file": self._breaker_file,
            "bundle_gate_removals": self.bundle_gate_removals,
            "wrong_method_failed_probes":
                self._wrong_method_failed_probes,
            "collapsed_store_signature":
                self._collapsed_store_signature,
            "construction_repeat_events":
                self.construction_repeat_events,
            "construction_blocked": self._construction_blocked,
            "split_signatures": self.split_signatures,
            "split_signature_count": len(self.split_signatures),
            "ingest_text_gates": self.ingest_text_gates,
            "ingest_text_gate_count": len(self.ingest_text_gates),
            "stagnation_events": self.stagnation_events,
            "stagnation_termination_count": len(
                self.stagnation_events),
            "core_count_history": self._core_count_history,
            "probe_kind_adjudication_nplus1":
                PROBE_KIND_ADJUDICATION_NPLUS1,
            "truncated_split_exhaustions":
                self.truncated_split_exhaustions,
            "truncated_split_exhaustion_count": len(
                self.truncated_split_exhaustions),
            "probe_missing_kinds": self._probe_missing_kinds,
            "final_probe_state": self._final_probe_state,
            "final_probe_turn": (
                self._final_probe_state["turn"]
                if self._final_probe_state else None),
            "submit_point_events": self.submit_point_events,
            "submit_point_armed_count": len(self.submit_point_events),
            "submit_point_check_count": self.submit_point_checks,
            "probeless_verdict_checks": self.probeless_verdict_checks,
            "probeless_early_bank_events":
                self.probeless_early_bank_events,
            "probeless_early_bank_count": len(
                self.probeless_early_bank_events),
            "machinery_submits": self.machinery_submits,
            "machinery_submit_count": len(self.machinery_submits),
            "plan_status": (
                "submitted_by_machinery" if self.machinery_submits
                else None
            ),
            "construction_gate_missing":
                self._construction_gate_missing,
            "construction_gate_files": sorted(
                self._construction_gate_files),
            "probe_test_injections": self.probe_test_injections,
            "probe_test_injection_count": len(
                self.probe_test_injections),
            "verdict_divergences": self.verdict_divergences,
            "verdict_divergence_count": len(self.verdict_divergences),
            "retry_substituted_calls": self.retry_substituted_calls,
            "retry_substituted_call_count": len(
                self.retry_substituted_calls),
            "construction_failures": self.construction_failures,
            "construction_failure_count":
                len(self.construction_failures),
            "construction_reprobes": sum(
                1 for e in self.probe_auto_history
                if e["trigger"] == "construction_repair_reprobe"
            ),
            "cosmetic_edits": self.cosmetic_edits,
            "cosmetic_edit_count": len(self.cosmetic_edits),
            "full_suite_runs": self.full_suite_runs,
            "full_suite_run_count": len(self.full_suite_runs),
            "baseline_comparisons": self.baseline_comparisons,
            "off_target_events": self.off_target_events,
            "off_target_write_count": sum(
                1 for e in self.off_target_events
                if e["kind"] == "write"
            ),
            "off_target_test_execution_count": sum(
                1 for e in self.off_target_events
                if e["kind"] == "test_execution"
            ),
            "submit_test_verdict": self._last_task_test_verdict,
            "working_set_files": self._working_set(),
            "transport_retries": self._transport_retries,
            "consecutive_failures": self._consecutive_failures,
            "max_consecutive_failures": self._max_consecutive_failures,
            "malformed_tool_calls": self.malformed_tool_calls,
            "malformed_tool_call_count": len(self.malformed_tool_calls),
            "signature_tracked_count": len(self._signature_results),
            "token_calibration_factor": round(
                self._token_calibration_factor, 3
            ),
            "token_calibration_samples": self._token_calibration_samples,
            "last_actual_input_tokens": self._last_actual_input_tokens,
            "overflow_recoveries": self._overflow_recoveries,
            "overflow_recovery_count": len(self._overflow_recoveries),
            "truncation_recoveries": self._truncation_recoveries,
            "edit_file_uses": self.tool_histogram.get("edit_file", 0),
            "last_write_turn": self._last_write_turn,
            "max_no_write_streak": self._max_no_write_streak,
            "max_tests_since_write": self._max_tests_since_write,
            "files_read": sorted(self._files_read),
            "files_written": self._files_written,
            "wall_seconds": round(time.time() - self._started, 1),
            "trace_path": str(self.trace_path) if self.trace_path else None,
        }
        self._trace("run_end", **{k: v for k, v in summary.items()
                                  if k != "request_token_estimates"})
        return ToolLoopResult(
            model_terminal=terminal,
            terminal_detail=detail,
            turns_used=self.turn,
            summary=summary,
        )
