"""Mutation-generated one-defect variants (design section 1.5).

Every golden *valid* fixture is a mutation parent. A mutation applies
exactly ONE defect operator and changes the expected verdict in
exactly the way that operator predicts; a mutation that changes two
things is two fixtures. Generation is deterministic and seeded; the
generator name/version and seed ride in each generated fixture's
provenance. Generated fixtures are never hand-edited to pass -- if a
generated expectation is wrong, the operator definition is wrong and
is fixed, with the fix noted (design 1.5).

Operators are path-based transforms over the fixture payload: each
spec names exactly one target path, so ``count_changes`` can prove a
generated fixture differs from its parent in exactly one place
(``surface-noise`` is the verdict-preserving exception class: it may
reorder and reword, and its expectation MUST equal the parent's).
"""

from __future__ import annotations

import copy
import random
from typing import Any

from . import GENERATOR_NAME, GENERATOR_VERSION
from .schema import Fixture

OPERATORS = (
    "delete", "substitute-irrelevant", "weaken-proxy", "weaken-operator",
    "stale-evidence", "misattribute", "contradict", "boundary-nudge",
    "hollow-out", "drop-obligation", "surface-noise",
)

# Placeholder / hollow bodies used by hollow-out (design PV-13..18
# family shapes: stub, elision, stand-in literal).
HOLLOW_BODIES = (
    "pass  # TODO: implement\n",
    "raise NotImplementedError\n",
    "# ... rest of implementation ...\n",
    "RESULT = 42  # placeholder value\n",
)


def _get_path(payload: dict[str, Any], path: str) -> Any:
    node: Any = payload
    for part in path.split("."):
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


def _set_path(payload: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node: Any = payload
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    last = parts[-1]
    if isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value


def _del_path(payload: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    node: Any = payload
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    last = parts[-1]
    if isinstance(node, list):
        del node[int(last)]
    else:
        del node[last]


def count_changes(a: Any, b: Any, _path: str = "") -> int:
    """Leaf-level diff count between two payload structures."""
    if type(a) is not type(b):
        return 1
    if isinstance(a, dict):
        keys = set(a) | set(b)
        return sum(
            1 if k not in a or k not in b else count_changes(a[k], b[k])
            for k in keys)
    if isinstance(a, list):
        if len(a) != len(b):
            return abs(len(a) - len(b)) + sum(
                count_changes(x, y) for x, y in zip(a, b))
        return sum(count_changes(x, y) for x, y in zip(a, b))
    return 0 if a == b else 1


def apply_operator(
    payload: dict[str, Any], operator: str, spec: dict[str, Any],
    rng: random.Random,
) -> dict[str, Any]:
    """Return a mutated deep copy of ``payload`` (exactly one defect)."""
    if operator not in OPERATORS:
        raise ValueError(f"unknown mutation operator {operator!r}")
    out = copy.deepcopy(payload)
    path = str(spec.get("path", ""))
    if operator == "delete":
        _del_path(out, path)
    elif operator == "drop-obligation":
        # Remove a clause's implementing/verifying node (or mapping)
        # while leaving the clause list untouched (design 1.5.10).
        _del_path(out, path)
    elif operator in ("substitute-irrelevant", "weaken-proxy",
                      "weaken-operator", "stale-evidence", "misattribute",
                      "contradict", "boundary-nudge"):
        _set_path(out, path, copy.deepcopy(spec.get("value")))
    elif operator == "hollow-out":
        _set_path(out, path, spec.get("value") or rng.choice(HOLLOW_BODIES))
    elif operator == "surface-noise":
        # Verdict-preserving: reorder nodes and reword prose within
        # bounds. Never touches a checked field's value.
        nodes = out.get("nodes")
        if isinstance(nodes, list) and len(nodes) > 1:
            nodes.reverse()
        for node in out.get("nodes") or []:
            if isinstance(node, dict) and node.get("objective"):
                node["objective"] = str(node["objective"]) + " (reworded)"
    return out


def mutate(
    parent: Fixture,
    operator: str,
    spec: dict[str, Any],
    *,
    fixture_id: str,
    expected_verdict: str,
    failure_category: str,
    severity: str = "ordinary",
    error_code: str | None = None,
    diagnostic_must_mention: list[str] | None = None,
    seed: int = 166,
    notes: str = "",
) -> Fixture:
    """Build one mutation fixture from a valid parent fixture."""
    rng = random.Random(f"{seed}:{parent.fixture_id}:{operator}:{fixture_id}")
    payload = apply_operator(
        dict(parent.input.get("payload") or {}), operator, spec, rng)
    if operator != "surface-noise":
        changed = count_changes(parent.input.get("payload") or {}, payload)
        if changed == 0:
            raise ValueError(
                f"mutation {operator} on {parent.fixture_id} changed nothing")
    expected: dict[str, Any] = {
        "verdict": expected_verdict,
        "error_code": error_code,
        "diagnostic_must_mention": diagnostic_must_mention or [],
        "failure_category": failure_category,
        "severity": severity,
    }
    fx = Fixture(
        fixture_id=fixture_id,
        gate_id=parent.gate_id,
        gate_symbol=parent.gate_symbol,
        split=parent.split,
        provenance={
            "kind": "mutation",
            "parent_fixture_id": parent.fixture_id,
            "mutation_operator": operator,
            "authored_by": f"generator:{GENERATOR_NAME}@{GENERATOR_VERSION}",
            "harvested_at": "",
        },
        input={
            "kind": parent.input.get("kind"),
            "payload": payload,
            "context": copy.deepcopy(parent.input.get("context") or {}),
        },
        expected=expected,
        notes=notes or f"mutation {operator} of {parent.fixture_id}",
    )
    fx.validate()
    return fx
