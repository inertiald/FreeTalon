#!/usr/bin/env python3
"""Deliver a pinned screening HEAD to a fleet profile repo (BACKLOG #75).

Builds / verifies / delivers the package defined by
freetalon.screening.pinned_head_delivery. Delivery is the explicit
transport step S3 lacks by design: S3's check-head never fetches.
Delivery fetches only from the verified local bundle, into
refs/pinned-head-delivery/<sha>; it touches no branch, HEAD, working
tree or remote, and check-head passes only after delivery verifies
the fetched sha equals the pin.

Usage:
  ship_pinned_head.py build --repo DIR --head SHA --out PACKAGE
  ship_pinned_head.py verify PACKAGE
  ship_pinned_head.py deliver PACKAGE --repo DIR [--head SHA] [--create]
  ship_pinned_head.py check-head --repo DIR --head SHA
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from freetalon.screening.heldout_distribution import check_pinned_head  # noqa: E402
from freetalon.screening.pinned_head_delivery import build_package, deliver_package, verify_package  # noqa: E402

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("--repo", required=True); b.add_argument("--head", required=True); b.add_argument("--out", required=True)
    v = sub.add_parser("verify"); v.add_argument("package")
    d = sub.add_parser("deliver"); d.add_argument("package"); d.add_argument("--repo", required=True); d.add_argument("--head"); d.add_argument("--create", action="store_true")
    c = sub.add_parser("check-head"); c.add_argument("--repo", required=True); c.add_argument("--head", required=True)
    a = p.parse_args(argv)
    if a.cmd == "build":
        m = build_package(Path(a.repo), a.head, Path(a.out)); print(json.dumps(m, sort_keys=True)); return 0
    if a.cmd == "verify":
        m = verify_package(Path(a.package)); print(json.dumps(m, sort_keys=True)); return 0
    if a.cmd == "deliver":
        full = deliver_package(Path(a.package), Path(a.repo), expected_head=a.head, create=a.create); print(f"PINNED_HEAD_DELIVERED {full}"); return 0
    full = check_pinned_head(Path(a.repo), a.head); print(f"PINNED_HEAD_OK {full}"); return 0

if __name__ == "__main__":
    raise SystemExit(main())
