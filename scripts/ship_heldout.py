#!/usr/bin/env python3
"""Ship the held-out set to a fleet host (portability slice S3).

Builds / verifies / extracts the bundle defined by
freetalon.screening.heldout_distribution. Default placement is
exam-only: hidden tests and the scorer are NOT shipped unless
--include-hidden-tests is passed explicitly (a held-out-hygiene
decision, recorded in the manifest). No Ollama/GPU contact, no exam
run, and no decision about where the model lives (audit S0).

Usage:
  ship_heldout.py build --heldout DIR --out BUNDLE [--pinned-head SHA]
                        [--include-hidden-tests]
  ship_heldout.py verify BUNDLE
  ship_heldout.py extract BUNDLE --dest DIR
  ship_heldout.py check-head --repo DIR --head SHA
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.screening.heldout_distribution import (  # noqa: E402
    check_pinned_head,
    extract_bundle,
    verify_bundle,
    write_bundle,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build")
    p_build.add_argument("--heldout", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--pinned-head")
    p_build.add_argument("--include-hidden-tests", action="store_true")

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("bundle")

    p_extract = sub.add_parser("extract")
    p_extract.add_argument("bundle")
    p_extract.add_argument("--dest", required=True)

    p_head = sub.add_parser("check-head")
    p_head.add_argument("--repo", required=True)
    p_head.add_argument("--head", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "build":
        if args.pinned_head:
            # Refuse to stamp a head the SOURCE repo context cannot
            # name is out of scope; the target check is check-head.
            pass
        manifest = write_bundle(
            Path(args.heldout),
            Path(args.out),
            include_hidden_tests=args.include_hidden_tests,
            pinned_head=args.pinned_head,
        )
    elif args.cmd == "verify":
        manifest = verify_bundle(Path(args.bundle))
    elif args.cmd == "extract":
        manifest = extract_bundle(Path(args.bundle), Path(args.dest))
    else:
        full = check_pinned_head(Path(args.repo), args.head)
        print(f"PINNED_HEAD_OK {full}")
        return 0
    print(
        json.dumps(
            {
                "placement": manifest["placement"],
                "pinned_head": manifest["pinned_head"],
                "files": len(manifest["files"]),
                "bundle_sha256": manifest["bundle_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
