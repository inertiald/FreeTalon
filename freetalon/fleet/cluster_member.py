"""Standalone cluster-config member daemon (option B, slice 2).

Runs one member's replica server for the replicated cluster config:
a tiny stdlib HTTP server holding that member's Replica, optionally
persisted to a state file. Any host that can run Python can be a
member; there is no leader and nothing member-specific in the code.

Usage:
    python -m freetalon.fleet.cluster_member \\
        --host 0.0.0.0 --port 18711 --state-file /path/cluster-config.json

Unauthenticated by design for the trusted fleet segment only; TLS/auth
between members remain deferred (see the slice-2 design note).
"""
from __future__ import annotations

import argparse
from pathlib import Path

from freetalon.fleet.cluster_config import ReplicaStore, serve_replica


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-file", default=None)
    args = parser.parse_args(argv)
    store = ReplicaStore(Path(args.state_file) if args.state_file else None)
    server = serve_replica(store, args.host, args.port)
    print(f"cluster member serving on {args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
