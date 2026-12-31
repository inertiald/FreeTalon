"""Command-node extraction, unittest target resolution, and command-repair deltas."""

from __future__ import annotations

import ast
import shlex
from pathlib import Path
from typing import Any

from ..memory import write_targets_for_node
from ..models import ExecutionPlan, PlanNode
from .delta_validation import (
    _delta_materialized_implements_error,
    _materialized_delta_paths,
)
from .diagnostics import (
    _SHELL_OPERATOR_TOKENS,
    _is_test_path_j,
    _unittest_invocation,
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
