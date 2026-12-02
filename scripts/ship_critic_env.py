#!/usr/bin/env python3
"""Build / verify a per-host critic.env copy (portability slice S6).

Repo-code successor to the operator precedent ``ship-critic-env.sh``:
filters the production critic.env for ONE host (destination resolved
from that host's S1 profile, never hardwired), refuses credential-like
entries by name, and sha-verifies delivered copies. Reports carry
names, counts and digests ONLY -- flag values are never printed.

No live env file is touched and no network transport happens here:
``build`` writes only the ``--out`` path it is handed (mode 0600);
moving that file to the host (fleet SSH/scp, as in the precedent) is
an operator step whose result is checked with ``verify``.

Usage:
  ship_critic_env.py plan --profile PROFILE.env
  ship_critic_env.py build --source CRITIC_ENV --profile PROFILE.env --out COPY
  ship_critic_env.py build --source CRITIC_ENV --host-id HOST --out COPY
  ship_critic_env.py verify COPY --source CRITIC_ENV [--host-id HOST]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.screening.critic_env import (  # noqa: E402
    build_node_copy,
    plan_delivery,
    verify_delivered_file,
    write_node_copy,
)
from freetalon.screening.host_profile import load_host_profile  # noqa: E402


def _host_id(args: argparse.Namespace) -> str:
    if getattr(args, "profile", None):
        return load_host_profile(args.profile).host_id
    return args.host_id or "seeker7"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--profile", required=True)

    p_build = sub.add_parser("build")
    p_build.add_argument("--source", required=True)
    p_build.add_argument("--profile")
    p_build.add_argument("--host-id")
    p_build.add_argument("--out", required=True)

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("copy")
    p_verify.add_argument("--source", required=True)
    p_verify.add_argument("--profile")
    p_verify.add_argument("--host-id")
    p_verify.add_argument(
        "--no-require-production-flags", action="store_true"
    )

    args = parser.parse_args(argv)
    if args.cmd == "plan":
        plan = plan_delivery(load_host_profile(args.profile))
        print(json.dumps(plan.report(), indent=2, sort_keys=True))
        return 0
    if args.cmd == "build":
        built = build_node_copy(
            Path(args.source).read_text(encoding="utf-8"), _host_id(args)
        )
        write_node_copy(built, Path(args.out))
        print(json.dumps(built.report(), indent=2, sort_keys=True))
        return 0
    if args.cmd == "verify":
        built = build_node_copy(
            Path(args.source).read_text(encoding="utf-8"), _host_id(args)
        )
        result = verify_delivered_file(
            Path(args.copy),
            built,
            require_production_flags=not args.no_require_production_flags,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
