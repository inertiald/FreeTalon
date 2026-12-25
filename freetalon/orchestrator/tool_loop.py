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
that never emits a request over the ceiling, and deterministic basic
compaction (no summarizer model call) preserving goal + a structured
FILES section + recent turns verbatim.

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
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .intake import (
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

SEARCH_MAX_MATCHES = 50
SEARCH_MAX_BYTES = 4_096
READ_FILE_MAX_BYTES = 8_192
READ_TOTAL_MAX_BYTES = 12_288
# Run 49 returned 190,938 bytes through read_files alone and compacted
# 25 times. The cumulative cap is deliberately much tighter than the
# per-call cap: enough for a contract, one analogous module, and
# targeted re-reads, but not repeated whole-file orientation cycles.
READ_RUN_MAX_BYTES = 65_536
REPO_INDEX_MAX_CHARS = 1_800
RUN_OUTPUT_MAX_BYTES = 6_144
RUN_COMMAND_TIMEOUT = 120

TERMINAL_TOOLS = ("submit_and_exit", "give_up")
CONVERSION_TOOLS = ("write_file", "edit_file", *TERMINAL_TOOLS)

SYSTEM_PROMPT = """\
You are a coding agent working inside a git worktree. You have tools:
search_codebase, read_files, write_file, edit_file, run_commands, and
the terminal tools submit_and_exit / give_up.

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
  specification wire-format excerpts for a final check; edit if
  they expose a mismatch, then submit again to confirm.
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
    max_turns: int = MAX_TURNS
    wall_seconds: float = WALL_SECONDS
    max_request_tokens: int = MAX_REQUEST_TOKENS
    compact_at_tokens: int = COMPACT_AT_TOKENS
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
    (Cline's ``toolCallSignature``)."""
    return hashlib.sha256(
        json.dumps([name, args], sort_keys=True, default=str).encode()
    ).hexdigest()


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
    {"server", "rate_limit", "network"}
)


def _classify_transport_error(exc: BaseException) -> str:
    """Classify a transport exception into a retry-policy class.

    Replaces matching the literal string "HTTP 500": the intake
    transport raises LLMBackendError with the status in its
    message, LLMTimeoutError for timeouts, and a bare
    "LLM request failed: ..." for connection-level failures.
    """
    text = str(exc)
    lowered = text.lower()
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
        self.config = config or ToolLoopConfig()
        base = settings or LLMSettings.from_env()
        self.settings = replace(
            base,
            num_ctx=self.config.num_ctx,
            num_predict=self.config.num_predict,
            format_mode="unconstrained",
        )
        self.chat_fn = chat_fn or self._ollama_chat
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

    def _compact_repo_index(self) -> str:
        """Goal-aware orientation map, not the planner's repo briefing.

        Run 49's opening carried ~5.4k chars of routes, documents, and
        an alphabetical module inventory; the model then spent its
        first turns reading the highlighted api/installpath modules.
        The tool loop only needs area shape plus whether paths named
        by the goal already exist -- contents are one tool call away.
        """
        lines = ["Repo map (Python module counts by area):"]
        goal_paths: list[str] = []
        for match in re.finditer(
            r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+\.(?:py|md)|(?:[\w.-]+/)+)"
            r"(?![\w/-]|\.(?=[A-Za-z]))",
            self.goal,
        ):
            path = match.group(1).rstrip(".,:;)")
            if path not in goal_paths and self._resolve_inside(path) is not None:
                goal_paths.append(path)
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

    def _compact(
        self,
        hard: bool = False,
        tools: list[dict[str, Any]] | None = None,
    ) -> None:
        """Deterministic basic compaction (design section 1.4).

        Keeps system + goal verbatim, rebuilds the FILES section and
        an activity summary, and keeps recent turns verbatim. No
        summarizer model call.
        """
        if len(self.messages) <= 4:
            return
        keep = 6 if hard else 12
        head = self.messages[:2]
        tail = self.messages[-keep:]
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
        offered_tools = TOOL_DEFINITIONS if tools is None else tools
        summary_msg = {
            "role": "user",
            "content": (
                "[Context compacted by machinery. Goal above is unchanged.]\n"
                f"{self._files_section()}\n\nACTIVITY SO FAR:\n{activity}"
            ),
        }
        before = self._estimate_tokens(self.messages, offered_tools)
        self.messages = head + [summary_msg] + tail
        self.compaction_count += 1
        after = self._estimate_tokens(self.messages, offered_tools)
        self._trace(
            "compaction", hard=hard, tokens_before=before, tokens_after=after
        )

    def _budgeted_messages(
        self, tools: list[dict[str, Any]] | None = None
    ) -> int | None:
        """Compact until the request fits; None = cannot fit, do not send."""
        offered_tools = TOOL_DEFINITIONS if tools is None else tools
        est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.compact_at_tokens:
            self._compact(tools=offered_tools)
            est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.max_request_tokens:
            self._compact(hard=True, tools=offered_tools)
            est = self._estimate_tokens(self.messages, offered_tools)
        if est > self.config.max_request_tokens:
            self._trace("request_over_ceiling", estimate=est)
            return None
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
                read_any = True
                chunks.append(chunk)
                break
            total += chunk_bytes
            self._read_bytes_total += chunk_bytes
            self._files_read[rel] = "read"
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

    def _record_write(self, resolved: Path, content: str, compile_status: str) -> None:
        rel = self._rel(resolved)
        self._files_written[rel] = {
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "compile": compile_status,
            "bytes": len(content.encode()),
        }
        if self.first_write_turn is None:
            self.first_write_turn = self.turn
        self._last_write_turn = self.turn
        self._write_since_run = True
        self._tests_since_write = 0
        self._test_result_hashes = []
        self._consecutive_refusals = 0
        self._consecutive_failures = 0
        self._refusal_escalation_active = False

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
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        status = self._compile_check(resolved, content)
        self._record_write(resolved, content, status)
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
        resolved.write_text(updated, encoding="utf-8")
        status = self._compile_check(resolved, updated)
        self._record_write(resolved, updated, status)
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
        self._consecutive_refusals += 1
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
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.worktree) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # Commands inherit the harness interpreter: rotation 54-57
        # runs each burned 4-8 turns discovering that system python3
        # lacks project dependencies and hunting for a venv. Putting
        # the harness interpreter's directory first on PATH makes
        # python3 -m pytest just work, in any deployment.
        interpreter_dir = str(Path(sys.executable).resolve().parent)
        env["PATH"] = interpreter_dir + os.pathsep + env.get("PATH", "")
        for command in commands:
            command = str(command)
            is_test = bool(_TEST_COMMAND_RE.search(command))
            if is_test:
                self.test_executions += 1
                self._tests_since_write += 1
                self._max_tests_since_write = max(
                    self._max_tests_since_write, self._tests_since_write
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
            if code != 0:
                self._failed_command_counts[command] += 1
            exit_codes.append(code)
            outputs.append(f"$ {command}\n[exit {code}]\n{body.rstrip()}")
        return _cap_head_tail("\n\n".join(outputs), RUN_OUTPUT_MAX_BYTES), exit_codes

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

    def _spec_wire_excerpts(self) -> list[str]:
        """Deterministic wire-format excerpts from spec text.

        Sources: the goal text itself, goal-named .md files, and
        spec-like files the model read. Generic extraction only --
        routes, content types, status codes, payload shapes -- no
        exam specifics. Returns [] when nothing wire-shaped is
        found, in which case the submit gate does not fire.
        """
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
        excerpts: list[str] = []
        seen: set[str] = set()
        total_chars = 0
        for label, text in sources:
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
                excerpt = f"{label}:{lineno}: {line[:240]}"
                excerpts.append(excerpt)
                total_chars += len(excerpt)
                if len(excerpts) >= 48 or total_chars >= 5_000:
                    return excerpts
        return excerpts

    # -- nudges -------------------------------------------------------------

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
            estimate = self._budgeted_messages(offered_tools)
            if estimate is None:
                terminal = "error"
                detail = "request could not be compacted under the token ceiling; not sent"
                break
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
                    if error_class == "server":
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
                    retry_note = {"role": "user", "content": note_text}
                    retry_messages = [*self.messages, retry_note]
                    retry_estimate = self._estimate_tokens(
                        retry_messages, offered_tools
                    )
                    note_included = (
                        retry_estimate <= self.config.max_request_tokens
                    )
                    if not note_included:
                        retry_messages = self.messages
                        retry_estimate = estimate
                    retry_temperature = max(
                        self.settings.temperature, 0.2
                    )
                    retry_settings = replace(
                        self.settings, temperature=retry_temperature
                    )
                    perturbation = (
                        "machinery_note+temperature"
                        if note_included
                        else "temperature_only_request_ceiling"
                    )
                    self._transport_retries.append(
                        {
                            "turn": self.turn,
                            "error": str(exc)[:300],
                            "error_class": error_class,
                            "perturbation": perturbation,
                            "retry_temperature": retry_temperature,
                            "retry_request_tokens_estimate": retry_estimate,
                        }
                    )
                    self._trace(
                        "transport_retry",
                        error=str(exc)[:300],
                        error_class=error_class,
                        perturbation=perturbation,
                        retry_temperature=retry_temperature,
                        retry_request_tokens_estimate=retry_estimate,
                    )
                    self.peak_request_tokens = max(
                        self.peak_request_tokens, retry_estimate
                    )
                    try:
                        message = self.chat_fn(
                            retry_messages, offered_tools, retry_settings
                        )
                    except Exception as exc2:
                        fatal = str(exc2)
                    else:
                        if note_included:
                            # Keep history identical to the request
                            # that produced the recovered turn.
                            self.messages.append(retry_note)
                if message is None:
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
                    excerpts = (
                        []
                        if self._submit_gate_fired
                        or self.turn >= self.config.max_turns
                        else self._spec_wire_excerpts()
                    )
                    if excerpts:
                        # Submit-time spec re-read gate: the
                        # wire-format check failed 7 straight loaded
                        # runs while the prompt directive sat inert.
                        # Hold the first submit once, return the
                        # spec's own wire-format lines, and require
                        # a confirm-and-resubmit. Never on the last
                        # turn -- a held submit there would convert
                        # a submission into budget death.
                        self._submit_gate_fired = True
                        self._submit_gate_turn = self.turn
                        self._submit_gate_excerpt_lines = len(excerpts)
                        self._trace(
                            "submit_gate", excerpt_lines=len(excerpts)
                        )
                        result = (
                            "[submit held by machinery for a final "
                            "spec check. Re-read these wire-format "
                            "excerpts from the specification and "
                            "verify your implementation and your own "
                            "tests against the literal routes, body "
                            "shapes, content types, status codes, "
                            "and fields they pin -- not a shape you "
                            "invented:\n"
                            + "\n".join(excerpts)
                            + "\nIf anything mismatches, edit it and "
                            "re-run your tests. Then call "
                            "submit_and_exit again to confirm.]"
                        )
                    else:
                        terminal, detail = "submit", str(args.get("summary", ""))
                        result = "terminal: submit_and_exit recorded; scorer/judge decides the verdict"
                        stop = True
                elif name == "give_up":
                    terminal, detail = "give_up", str(args.get("reason", ""))
                    result = "terminal: give_up recorded"
                    stop = True
                elif name == "search_codebase":
                    result = self._tool_search(args)
                    executed = True
                elif name == "read_files":
                    result = self._tool_read(args)
                    executed = True
                elif name == "write_file":
                    result = self._tool_write(args)
                    executed = True
                elif name == "edit_file":
                    result = self._tool_edit(args)
                    executed = True
                elif name == "run_commands":
                    result, exit_codes = self._tool_run(args)
                    executed = True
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
                            self._record_signature_result(
                                signature, result
                            )
                        if _call_failed(result, exit_codes):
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
                if stop:
                    break
            if stop:
                break
        else:
            self.turn = self.config.max_turns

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
