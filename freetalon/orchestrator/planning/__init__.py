"""Decomposed orchestrator planner package (T-005)."""
from __future__ import annotations

from . import (
    types as _types,
    parsing as _parsing,
    scaffolding as _scaffolding,
    validators_paths as _validators_paths,
    validators_quality as _validators_quality,
    validators_contract as _validators_contract,
    prompt_formatting as _prompt_formatting,
    repair_loop as _repair_loop,
    content_fill as _content_fill,
    entry as _entry,
    local_repair as _local_repair,
)

_SUBMODULES = (
    _types,
    _parsing,
    _scaffolding,
    _validators_paths,
    _validators_quality,
    _validators_contract,
    _prompt_formatting,
    _repair_loop,
    _content_fill,
    _entry,
    _local_repair,
)


def _wire_submodules() -> dict[str, object]:
    """Share cross-module symbols across planning submodules after load."""
    merged: dict[str, object] = {}
    for mod in _SUBMODULES:
        for k, v in mod.__dict__.items():
            if k.startswith("__") and k.endswith("__"):
                continue
            merged[k] = v
    for mod in _SUBMODULES:
        for k, v in merged.items():
            mod.__dict__[k] = v
    return merged


_EXPORTED = _wire_submodules()
globals().update(_EXPORTED)
__all__ = sorted(_EXPORTED.keys())
