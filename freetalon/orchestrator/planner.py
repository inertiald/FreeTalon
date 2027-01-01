"""Backwards-compatibility re-export shim for freetalon.orchestrator.planning.

Decomposed in T-005 into ``freetalon.orchestrator.planning/`` (11 cohesive
modules). Re-exports every public and private symbol (including all 29
calibration registry gates ``PV-01``..``PV-31``) and propagates
``mock.patch`` / ``mock.patch.object`` mutations across all submodules.
"""
from __future__ import annotations

import sys as _sys
import types as _types

from . import planning as _planning
from .planning import _EXPORTED, _SUBMODULES

globals().update(_EXPORTED)
__all__ = list(_planning.__all__)


class _PlannerShimModule(_types.ModuleType):
    """Module subclass that propagates test patches to all planning submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if not (name.startswith("__") and name.endswith("__")):
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if not (name.startswith("__") and name.endswith("__")):
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    delattr(mod, name)


_orig_mod = _sys.modules[__name__]
_shim = _PlannerShimModule(__name__, __doc__)
_shim.__dict__.update(_orig_mod.__dict__)
_sys.modules[__name__] = _shim
