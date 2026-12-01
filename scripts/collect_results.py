#!/usr/bin/env python3
"""Collect screening results from a fleet host (portability slice S5).

Builds / verifies / ingests the results bundle defined by
freetalon.screening.results_collection, mirroring ship_heldout.py.
The producing host is identified by its S1 host profile (resolved
from the caller environment / FREETALON_HOST_PROFILE, exactly as the
launchers resolve it); the collection point is any directory the
operator chooses -- no host's absolute paths are baked in. No
Ollama/GPU contact and no screening run.

Usage:
  collect_results.py build --results DIR --out BUNDLE [--screening-head SHA]
  collect_results.py verify BUNDLE
  collect_results.py ingest BUNDLE --collection DIR
  collect_results.py aggregate --collection DIR
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.screening.host_profile import load_host_profile  # noqa: E402
from freetalon.screening.results_collection import (  # noqa: E402
    aggregate_collected,
    ingest_bundle,
    verify_results_bundle,
    write_results_bundle,
)


def _summary(manifest: dict) -> str:
    return json.dumps(
        {
            "host_id": manifest["host_id"],
            "screening_head": manifest["screening_head"],
            "files": len(manifest["files"]),
            "bundle_sha256": manifest["bundle_sha256"],
        },
        sort_keys=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build")
    p_build.add_argument("--results", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--screening-head")

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("bundle")

    p_ingest = sub.add_parser("ingest")
    p_ingest.add_argument("bundle")
    p_ingest.add_argument("--collection", required=True)

    p_agg = sub.add_parser("aggregate")
    p_agg.add_argument("--collection", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "build":
        profile = load_host_profile()
        manifest = write_results_bundle(
            Path(args.results),
            Path(args.out),
            profile,
            screening_head=args.screening_head,
        )
        print(_summary(manifest))
    elif args.cmd == "verify":
        print(_summary(verify_results_bundle(Path(args.bundle))))
    elif args.cmd == "ingest":
        print(_summary(ingest_bundle(Path(args.bundle), Path(args.collection))))
    else:
        print(json.dumps(aggregate_collected(Path(args.collection)), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
