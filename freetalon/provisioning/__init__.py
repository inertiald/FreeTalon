"""Provisioning product source (assets + OS-image renderer).

The provisioning tree that used to live only in an operator
workspace now lives here. ``assets/`` mirrors the served tree
(templates are the source of truth; rendered payloads sit beside
them). Operator-local material -- secrets, real node MACs, ISO and
TFTP binaries, sandbox/evidence output -- is deliberately NOT here;
see README.md in this package.
"""
from pathlib import Path

def assets_root() -> Path:
    return Path(__file__).parent / "assets"
