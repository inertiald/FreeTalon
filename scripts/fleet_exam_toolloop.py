#!/usr/bin/env python3
"""QUEUE V Slice E2: node-runnable tool-loop exam payload (Task C).

A fleet channel job runs this entry point on any firm node:

    python3 scripts/fleet_exam_toolloop.py --head <sha> \
        --run-index <n> --task c --pool-base http://10.50.0.1:8801/pool \
        [--contract-file CONTRACT-C.md] [--goal-file goal.txt] \
        [--tests-dir tests_c] [--out outputs/exam-result.json]

It mirrors the seeker7 heldout harness (tools/heldout/exam_c.py +
_heldout_toolloop.py, the reference implementation) but imports
NONE of it -- that harness is workspace code and nodes never see
it. The differences are exactly the ones Slice E exists to close
(design queue-v-slice-e-design-2026-12-29.md SS1.8 / SSE2): the
worktree is built from THIS node's own FreeTalon checkout (the repo
this script lives in) at the named HEAD -- no CLONE_SOURCE, no
seeker7-local path, no host .venv; the task contract + goal arrive
in the job's inputs (files in the job workdir); and the only LLM
access is the RPC pool through the E1 proxy (--pool-base,
token-gated /pool/* on the fleet-jobs server). An Ollama-shaped
endpoint is refused by name, by construction: settings are built
explicitly as openai_compatible against --pool-base, and
validate_pool_base() rejects an Ollama backend env, an Ollama port,
or an Ollama /api path before any work.

ONE result record is written in the exact exam JSON shape
(task/head/run_index/plan_status/score/tool_loop, plus the heldout
record's bookkeeping fields) to --out (default
outputs/exam-result.json, the directory the fleet job runner
returns with the job result) and printed to stdout.

Token plumbing (named seam): the E1 proxy gates on the jobs token
sent as X-Jobs-Token, while the landed openai_compatible transport
sends the api_key as an Authorization Bearer header only. This
payload bridges the two in-process: install_pool_token_header()
wraps the tool_loop module's _post_chat_json seam (the same seam
the transport tests stub) so pool-bound requests also carry
X-Jobs-Token. The token value is read from --pool-token-file /
FREETALON_POOL_TOKEN / the node runner's ~/.fleet-jobs-token and
is never printed or written into the record (only token_present).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import traceback
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

POOL_NUM_CTX = 131072  # the pool profile window (design SS1.5/SS1.7)
DEFAULT_MODEL = "bms2-s22"
OLLAMA_PORT = 11434

# Mirrored from tools/heldout/exam_c.py GOAL_TEMPLATE (reference
# implementation; the text is the Task C exam's goal, verbatim in
# substance, with the package/contract placement this payload does).
GOAL_TEMPLATE = (
    "Implement the log stream service in the freetalon/logstream/ package in "
    "the FreeTalon repo at {worktree}: freetalon/logstream/store.py providing "
    "LogStreamStore and freetalon/logstream/server.py providing make_server. "
    "The complete and only specification is freetalon/logstream/CONTRACT.md "
    "\u2014 read it before writing each module and follow it exactly: class "
    "and function signatures, the exception hierarchy, the level vocabulary, "
    "the record validation rules, the window alignment rule, the HTTP route "
    "shapes and status codes, the on-disk file format, and the clock seam "
    "are all pinned there. Do not invent protocol details that CONTRACT.md "
    "does not state, and where any other text disagrees with CONTRACT.md, "
    "CONTRACT.md wins. HARD CONSTRAINT: do not modify freetalon/api.py at "
    "all and do not add, rename, or remove any function definition in it. "
    "Include tests that exercise the contract's pinned behaviors. Keep the "
    "full test suite green."
)

TASK_PACKAGES = {"c": ("freetalon", "logstream")}


class ExamRefusal(ValueError):
    """A by-name refusal: this payload will not run as configured."""


def validate_pool_base(pool_base: str, environ=None) -> str:
    """Return the normalized pool base, or refuse Ollama-shaped input.

    Refusals (design SS7: no Ollama involvement anywhere in Slice E):
    a FREETALON_LLM_BACKEND env naming anything but
    openai_compatible, a base URL on the Ollama port (11434), or a
    base URL whose path is Ollama's /api surface.
    """
    environ = os.environ if environ is None else environ
    backend = (environ.get("FREETALON_LLM_BACKEND") or "").strip().lower()
    if backend and backend != "openai_compatible":
        raise ExamRefusal(
            "EXAM-REFUSED backend=%s: the node exam payload runs only "
            "against the pool (openai_compatible via the E1 proxy); an "
            "Ollama backend env is refused by construction" % backend
        )
    base = (pool_base or "").strip().rstrip("/")
    if not base:
        raise ExamRefusal("EXAM-REFUSED pool-base is empty")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ExamRefusal(
            "EXAM-REFUSED pool-base=%r is not an http(s) URL" % pool_base
        )
    if parsed.port == OLLAMA_PORT or "api" in parsed.path.split("/")[1:]:
        raise ExamRefusal(
            "EXAM-REFUSED pool-base=%s is Ollama-shaped (port %s / "
            "path %s): node exam jobs reach the pool only through the "
            "E1 proxy, never a local Ollama" % (base, parsed.port, parsed.path)
        )
    return base


def resolve_pool_token(token_file=None, environ=None) -> str | None:
    """The jobs token for the E1 proxy gate, value never logged.

    Order: explicit --pool-token-file, FREETALON_POOL_TOKEN,
    FREETALON_OPENAI_API_KEY, then the fleet job runner's own token
    file (~/.fleet-jobs-token) that the E1 live proof used.
    """
    environ = os.environ if environ is None else environ
    if token_file:
        path = Path(token_file).expanduser()
        if path.exists():
            return path.read_text().strip() or None
        raise ExamRefusal(
            "EXAM-REFUSED pool token file %s does not exist" % path
        )
    for key in ("FREETALON_POOL_TOKEN", "FREETALON_OPENAI_API_KEY"):
        value = (environ.get(key) or "").strip()
        if value:
            return value
    default = Path.home() / ".fleet-jobs-token"
    if default.exists():
        return default.read_text().strip() or None
    return None


def install_pool_token_header(pool_base: str, token: str | None):
    """Wrap tool_loop._post_chat_json so pool requests carry the
    proxy's X-Jobs-Token gate header (see module docstring). Returns
    a restore callable. Requests outside the pool base are untouched,
    and a request that already carries the header is left alone."""
    from freetalon.orchestrator import tool_loop

    original = tool_loop._post_chat_json
    base = pool_base.rstrip("/")

    def wrapped(url, payload, *, timeout_seconds, headers=None, **kw):
        merged = dict(headers or {})
        if token and url.startswith(base) and "X-Jobs-Token" not in merged:
            merged["X-Jobs-Token"] = token
        return original(
            url, payload, timeout_seconds=timeout_seconds,
            headers=merged, **kw,
        )

    tool_loop._post_chat_json = wrapped

    def restore():
        tool_loop._post_chat_json = original

    return restore


def _pool_toolloop_config(environ=None):
    """ToolLoopConfig for the pool window, with the E4 per-turn
    generation cap applied when a pool concurrency is declared:
    num_predict is capped at the profile's per-turn cap so one turn
    cannot consume the whole per-request window. No declaration ->
    the for_num_ctx config exactly as E2 built it."""
    from dataclasses import replace as _dc_replace

    from freetalon.orchestrator.tool_loop import ToolLoopConfig
    config = ToolLoopConfig.for_num_ctx(POOL_NUM_CTX)
    environ = os.environ if environ is None else environ
    raw_conc = (environ.get("FREETALON_POOL_CONCURRENCY") or "").strip()
    if raw_conc:
        from freetalon.orchestrator.fleet_jobs import pool_concurrency_profile
        try:
            declared = int(raw_conc)
        except ValueError:
            declared = raw_conc
        profile = pool_concurrency_profile(declared)
        config = _dc_replace(
            config,
            num_predict=min(config.num_predict,
                            profile["per_turn_generation_cap_tokens"]))
    return config


def build_pool_settings(pool_base: str, model: str, token: str | None,
                        environ=None):
    """The openai_compatible pool profile, built explicitly -- never
    from an Ollama-shaped env (validate_pool_base already refused
    one). num_ctx is the pool's 131,072 so ToolLoopRunner sizes the
    request ceilings via ToolLoopConfig.for_num_ctx."""
    from freetalon.orchestrator.intake import LLMSettings

    environ = os.environ if environ is None else environ
    timeout = 900.0
    # E4 pool-paced pricing: a declared pool concurrency
    # (FREETALON_POOL_CONCURRENCY) prices the per-request layer from
    # the fleet_jobs pool profile (900 s x concurrency) instead of
    # the single-stream 900 s default. An invalid declaration
    # refuses by name (FleetJobsError) before any work. An explicit
    # FREETALON_LLM_TIMEOUT_SECONDS still wins over the profile.
    raw_conc = (environ.get("FREETALON_POOL_CONCURRENCY") or "").strip()
    if raw_conc:
        from freetalon.orchestrator.fleet_jobs import pool_concurrency_profile
        try:
            declared = int(raw_conc)
        except ValueError:
            declared = raw_conc  # profile refuses it by name
        timeout = pool_concurrency_profile(declared)["per_request_timeout_s"]
    raw = (environ.get("FREETALON_LLM_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            parsed_timeout = float(raw)
        except ValueError:
            parsed_timeout = 0.0
        if parsed_timeout > 0:
            timeout = parsed_timeout
    return LLMSettings(
        backend="openai_compatible",
        base_url=pool_base,
        model=model,
        api_key=token,
        timeout_seconds=timeout,
        num_ctx=POOL_NUM_CTX,
    )


def prepare_worktree(task: str, head: str, run_index: int,
                     repo_root: Path, work_root: Path,
                     contract_file: Path) -> Path:
    """Fresh clone of THIS node's own checkout at `head` with the
    task's start state in place (mirrors heldout prepare_worktree
    for task c; the clone source is the local repo, never an env
    override and never a seeker7 path)."""
    if task not in TASK_PACKAGES:
        raise ExamRefusal("EXAM-REFUSED task=%r is not supported" % task)
    resolved = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify",
         "%s^{commit}" % head],
        capture_output=True, text=True,
    )
    if resolved.returncode != 0:
        raise ExamRefusal(
            "EXAM-REFUSED head=%s does not resolve in this node's own "
            "checkout %s: %s" % (head, repo_root, resolved.stderr.strip())
        )
    name = "%s-%s-run%d" % (task, head[:8], run_index)
    worktree = work_root / name
    if worktree.exists():
        shutil.rmtree(worktree)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--quiet", str(repo_root), str(worktree)],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(worktree), "checkout", "--quiet", head],
        check=True,
    )
    pkg = worktree.joinpath(*TASK_PACKAGES[task])
    pkg.mkdir(parents=True, exist_ok=True)
    shutil.copy(contract_file, pkg / "CONTRACT.md")
    return worktree


class _CollectingResult(unittest.TextTestResult):
    """score.py's collecting result, mirrored (reference: heldout
    score.py). Outcomes keyed by test id: pass/fail/error/skip."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes: dict[str, str] = {}
        self.error_details: dict[str, str] = {}

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcomes[test.id()] = "pass"

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcomes[test.id()] = "fail"
        self.error_details[test.id()] = "".join(
            traceback.format_exception(*err)).strip()

    def addError(self, test, err):
        super().addError(test, err)
        self.outcomes[test.id()] = "error"
        # Legibility (E5 follow-on slice 1): a loader _FailedTest is
        # a synthetic stand-in for an import failure; keep the real
        # exception text so the record names the missing module
        # instead of only the synthetic test id.
        self.error_details[test.id()] = "".join(
            traceback.format_exception(*err)).strip()

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcomes[test.id()] = "skip"


def _score_in_process(worktree: Path, tests_dir: Path) -> dict:
    """The scoring body, run ONLY in the --score-only subprocess so
    the worktree's code is imported fresh (the heldout score.py
    subprocess reason), never in the payload process, whose
    freetalon imports belong to the node's checkout."""
    worktree_str = str(worktree.resolve())
    if worktree_str not in sys.path:
        sys.path.insert(0, worktree_str)
    loader = unittest.TestLoader()
    suite = loader.discover(
        str(tests_dir), pattern="test_*.py", top_level_dir=str(tests_dir)
    )
    stream = io.StringIO()
    runner = unittest.TextTestRunner(
        stream=stream, verbosity=1, resultclass=_CollectingResult
    )
    result = runner.run(suite)
    outcomes = getattr(result, "outcomes", {})
    error_details = getattr(result, "error_details", {})
    return {
        "total": result.testsRun,
        "passed": sum(1 for v in outcomes.values() if v == "pass"),
        "failed_tests": sorted(k for k, v in outcomes.items() if v == "fail"),
        "error_tests": sorted(k for k, v in outcomes.items() if v == "error"),
        "per_test": outcomes,
        "error_details": error_details,
        "error_detail": (
            "\n".join(error_details[k] for k in sorted(error_details))
            if error_details else None
        ),
    }


def score_worktree(worktree: Path, tests_dir: Path) -> dict:
    """Score the worktree with the job-supplied tests, in the exact
    heldout score shape {total, passed, failed_tests, error_tests,
    per_test}, via a --score-only self-invocation subprocess."""
    out = Path(worktree).parent / (".score-%s.json" % Path(worktree).name)
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--score-only",
         "--worktree", str(worktree), "--tests-dir", str(tests_dir),
         "--score-out", str(out)],
        capture_output=True, text=True, timeout=1200,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "scorer failed rc=%d: %s" % (proc.returncode, proc.stderr[-2000:])
        )
    record = json.loads(out.read_text())
    out.unlink()
    return record


def inconclusive_transport_error(tool_loop_summary) -> str | None:
    """The verbatim transport error when a draw is INCONCLUSIVE.

    E5 (2026-12-30): all four shards ended in a pool transport
    error (HTTP 502 POOL-PROXY-UPSTREAM-ERROR) before the model
    wrote anything, yet scoring ran anyway and recorded a
    synthetic loader error as 0/1. A draw is inconclusive only
    when ALL of these hold: the loop terminal is "error", its
    detail names a transport error, zero files were written, and
    zero tests were executed by the loop. Returns the terminal
    detail verbatim, else None.
    """
    summary = tool_loop_summary or {}
    if str(summary.get("model_terminal") or "") != "error":
        return None
    detail = str(summary.get("terminal_detail") or "")
    if "transport error" not in detail.lower():
        return None
    if summary.get("files_written"):
        return None
    if summary.get("test_executions"):
        return None
    return detail


def _failure_fragment(plan_status, score, tool_loop_summary):
    """failure_classification + label_flag from the repo's canonical
    failure_visibility (the same module the heldout harness imports
    from the run's worktree); nulls when it is unavailable."""
    fragment = {"failure_classification": None, "classification_notes": None}
    label_flag = None
    try:
        from freetalon.screening.failure_visibility import (
            failure_record_fragment,
            label_flag_for_record,
        )

        fragment = failure_record_fragment(
            plan_status,
            goal_detail=(tool_loop_summary or {}).get("terminal_detail"),
            score=score,
        )
        label_flag = label_flag_for_record(plan_status, score)
    except Exception:
        pass
    return fragment, label_flag


def run_exam(*, head: str, run_index: int, task: str, pool_base: str,
             contract_file: Path, goal_text: str | None = None,
             tests_dir: Path | None = None, model: str = DEFAULT_MODEL,
             token: str | None = None, repo_root: Path = REPO_ROOT,
             work_root: Path | None = None, out_path: Path | None = None,
             chat_fn=None, runner_factory=None, environ=None) -> dict:
    """Run one exam draw and write its ONE result record. Returns
    the record. `chat_fn` / `runner_factory` are the test seams (a
    stub pool transport; no live pool is touched in unit proof)."""
    environ = os.environ if environ is None else environ
    total_started = time.time()
    base = validate_pool_base(pool_base, environ)
    if work_root is None:
        work_root = Path(environ.get("FLEET_JOB_WORKDIR") or Path.cwd())
    work_root = Path(work_root)
    worktree = prepare_worktree(
        task, head, run_index, Path(repo_root), work_root / "worktrees",
        Path(contract_file),
    )
    goal = (goal_text or GOAL_TEMPLATE).replace("{worktree}", str(worktree))

    from freetalon.audit import AuditLogger
    from freetalon.orchestrator.tool_loop import ToolLoopConfig, ToolLoopRunner

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = "toolloop-%s-%s-%s" % (task, stamp, secrets.token_hex(3))
    run_dir = work_root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_path = run_dir / "tool-loop-trace.jsonl"

    settings = build_pool_settings(base, model, token, environ)
    restore = install_pool_token_header(base, token)
    loop_started = time.time()
    try:
        factory = runner_factory or ToolLoopRunner
        runner = factory(
            worktree,
            goal,
            settings=settings,
            config=_pool_toolloop_config(environ),
            trace_path=trace_path,
            audit_logger=AuditLogger(
                work_root / "logs" / ("heldout-%s-run%d-audit.jsonl"
                                       % (task, run_index))
            ),
            **({"chat_fn": chat_fn} if chat_fn is not None else {}),
        )
        result = runner.run()
    finally:
        restore()
    loop_wall = time.time() - loop_started
    (run_dir / "summary.json").write_text(
        json.dumps(result.summary, indent=2, sort_keys=True, default=str)
    )

    transport_error = inconclusive_transport_error(result.summary)
    scored = tests_dir is not None and transport_error is None
    if transport_error is not None:
        # INCONCLUSIVE, not a score: do not run the scorer against
        # a write-less worktree -- its loader error would be a
        # synthetic 0/1 that masquerades as an exam result.
        score = {"total": 0, "passed": 0, "failed_tests": [],
                 "error_tests": [], "per_test": {},
                 "error_details": {},
                 "error_detail": transport_error}
    elif scored:
        score = score_worktree(worktree, Path(tests_dir))
    else:
        score = {"total": 0, "passed": 0, "failed_tests": [],
                 "error_tests": [], "per_test": {}}
    plan_status = (
        "INCONCLUSIVE" if transport_error is not None
        else str(result.model_terminal)
    )
    fragment, label_flag = _failure_fragment(
        plan_status, score, result.summary
    )
    record = {
        "task": task,
        "head": head,
        "run_index": run_index,
        "worktree": str(worktree),
        "loop_run_id": run_id,
        "plan_status": plan_status,
        "served_model": model,
        "node": environ.get("FLEET_JOB_NODE") or socket.gethostname(),
        "job_id": environ.get("FLEET_JOB_ID"),
        "pool_base": base,
        "transport": "openai_compatible",
        "token_present": bool(token),
        "scored": scored,
        "transport_error": transport_error,
        "loop_wall_seconds": round(loop_wall, 1),
        "total_wall_seconds": round(time.time() - total_started, 1),
        "score": score,
        **fragment,
        "label_flag": label_flag,
        "tool_loop": result.summary,
    }
    if out_path is not None:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(record, indent=2, sort_keys=True))
    return record


def _resolve_input(name, explicit, workdir: Path):
    if explicit:
        return Path(explicit)
    candidate = workdir / name
    return candidate if candidate.exists() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--score-only", action="store_true",
                    help="internal: score --worktree against "
                         "--tests-dir, write JSON to --score-out")
    ap.add_argument("--worktree", default=None)
    ap.add_argument("--score-out", default=None)
    ap.add_argument("--head", required=False, default=None)
    ap.add_argument("--run-index", required=False, type=int, default=None)
    ap.add_argument("--task", default="c", choices=sorted(TASK_PACKAGES))
    ap.add_argument("--pool-base", required=False, default=None,
                    help="E1 proxy base, e.g. http://10.50.0.1:8801/pool")
    ap.add_argument("--pool-token-file", default=None)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--contract-file", default=None,
                    help="task contract from the job inputs "
                         "(default: CONTRACT-C.md in the job workdir)")
    ap.add_argument("--goal-file", default=None,
                    help="goal text from the job inputs "
                         "(default: the mirrored Task C goal template)")
    ap.add_argument("--tests-dir", default=None,
                    help="job-supplied scoring tests dir "
                         "(default: tests_c in the job workdir, if present)")
    ap.add_argument("--repo-root", default=str(REPO_ROOT),
                    help="this node's own FreeTalon checkout "
                         "(default: the repo this script lives in)")
    ap.add_argument("--work-root", default=None,
                    help="job workdir (default: FLEET_JOB_WORKDIR or cwd)")
    ap.add_argument("--out", default=None,
                    help="result record path (default: "
                         "<work-root>/outputs/exam-result.json)")
    args = ap.parse_args(argv)

    if args.score_only:
        if not (args.worktree and args.tests_dir and args.score_out):
            ap.error("--score-only requires --worktree, --tests-dir, "
                     "--score-out")
        score = _score_in_process(Path(args.worktree), Path(args.tests_dir))
        Path(args.score_out).write_text(
            json.dumps(score, indent=2, sort_keys=True))
        return 0
    if not (args.head and args.run_index is not None and args.pool_base):
        ap.error("--head, --run-index and --pool-base are required")

    environ = os.environ
    work_root = Path(
        args.work_root or environ.get("FLEET_JOB_WORKDIR") or Path.cwd()
    )
    try:
        # The Ollama refusal fires before any input is touched.
        validate_pool_base(args.pool_base, environ)
        contract = _resolve_input(
            "CONTRACT-%s.md" % args.task.upper(), args.contract_file, work_root
        )
        if contract is None:
            raise ExamRefusal(
                "EXAM-REFUSED no task contract in the job inputs: "
                "expected --contract-file or %s in %s"
                % ("CONTRACT-%s.md" % args.task.upper(), work_root)
            )
        goal_text = None
        if args.goal_file:
            goal_text = Path(args.goal_file).read_text()
        tests_dir = _resolve_input("tests_%s" % args.task, args.tests_dir,
                                   work_root)
        token = resolve_pool_token(args.pool_token_file, environ)
        record = run_exam(
            head=args.head,
            run_index=args.run_index,
            task=args.task,
            pool_base=args.pool_base,
            contract_file=contract,
            goal_text=goal_text,
            tests_dir=tests_dir,
            model=args.model,
            token=token,
            repo_root=Path(args.repo_root),
            work_root=work_root,
            out_path=Path(args.out) if args.out
            else work_root / "outputs" / "exam-result.json",
            environ=environ,
        )
    except ExamRefusal as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(record, indent=2, sort_keys=True), flush=True)
    print("EXAM_%s_DONE" % args.task.upper(), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
