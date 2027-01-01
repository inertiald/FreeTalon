"""Standalone cluster-config member daemon (option B, slices 2 & 3).

Runs one member's replica server for the replicated cluster config:
a tiny stdlib HTTP server holding that member's Replica, optionally
persisted to a state file and optionally protected by HMAC-SHA256
shared-secret authentication (never passed directly on argv).

Usage:
    python -m freetalon.fleet.cluster_member \\
        --host 0.0.0.0 --port 18711 --state-file /path/cluster-config.json \\
        [--auth-secret-env FREETALON_CLUSTER_AUTH_SECRET] \\
        [--auth-secret-file /etc/freetalon/cluster-auth.key]
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from freetalon.fleet.cluster_config import (
    DEFAULT_MAX_CLOCK_SKEW_S,
    ReplicaStore,
    serve_replica,
)


def load_auth_secret(
    *,
    secret_env: str | None = None,
    secret_file: str | Path | None = None,
) -> str | None:
    """Resolve optional inter-member HMAC secret from env var or file."""
    if secret_env and secret_file:
        raise ValueError("specify at most one of secret_env or secret_file")
    if secret_env:
        val = os.environ.get(secret_env, "").strip()
        if not val:
            raise ValueError(f"auth secret env var {secret_env!r} is unset or empty")
        return val
    if secret_file:
        text = Path(secret_file).read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"auth secret file {secret_file!r} is empty")
        return text
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-file", default=None)
    parser.add_argument(
        "--auth-secret-env",
        default=None,
        help="Environment variable name holding the shared HMAC-SHA256 secret.",
    )
    parser.add_argument(
        "--auth-secret-file",
        default=None,
        help="Path to a file holding the shared HMAC-SHA256 secret.",
    )
    parser.add_argument(
        "--max-clock-skew",
        type=float,
        default=DEFAULT_MAX_CLOCK_SKEW_S,
        help="Max allowed timestamp skew in seconds for HMAC auth.",
    )
    args = parser.parse_args(argv)
    auth_secret = load_auth_secret(
        secret_env=args.auth_secret_env,
        secret_file=args.auth_secret_file,
    )
    store = ReplicaStore(Path(args.state_file) if args.state_file else None)
    server = serve_replica(
        store,
        args.host,
        args.port,
        auth_secret=auth_secret,
        max_clock_skew_s=args.max_clock_skew,
    )
    auth_note = " (HMAC auth enabled)" if auth_secret else ""
    print(f"cluster member serving on {args.host}:{args.port}{auth_note}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
