"""CLI entry point for FreeTalon's content-addressed storage domain (Phase 1).

Usage::

    python3 -m freetalon.storage --root /path/to/cas put FILE --tenant freetalon --schema freetalon.artifact/v1
    python3 -m freetalon.storage --root /path/to/cas verify <sha256>
    python3 -m freetalon.storage --root /path/to/cas list [--tenant freetalon] [--storage-class cold]
    python3 -m freetalon.storage --root /path/to/cas manifest --tenant freetalon --endpoint storage://artifacts
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .backend import LocalCASBackend
from .migrator import verify_and_migrate_keep_set


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.storage",
        description="FreeTalon content-addressed artifact storage domain (Phase 1).",
    )
    parser.add_argument(
        "--root",
        required=True,
        help="Path to the local_disk CAS root directory.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_put = sub.add_parser("put", help="Store a file in the content-addressed store.")
    p_put.add_argument("file", help="Source file path to ingest.")
    p_put.add_argument("--tenant", required=True, help="Logical tenant name.")
    p_put.add_argument("--schema", required=True, help="Declared schema URI.")
    p_put.add_argument("--logical-name", default=None, help="Logical artifact name.")
    p_put.add_argument(
        "--storage-class", default="hot", choices=("hot", "cold"), help="Declared tier."
    )

    p_verify = sub.add_parser("verify", help="Verify an artifact's SHA-256 on disk.")
    p_verify.add_argument("sha256", help="SHA-256 digest to verify.")

    p_list = sub.add_parser("list", help="List stored artifacts.")
    p_list.add_argument("--tenant", default=None)
    p_list.add_argument("--storage-class", default=None, choices=("hot", "cold"))

    p_manifest = sub.add_parser("manifest", help="Export a lineage manifest JSON.")
    p_manifest.add_argument("--tenant", required=True)
    p_manifest.add_argument("--endpoint", required=True)

    p_migrate = sub.add_parser(
        "migrate", help="Non-destructively migrate a keep-set of files into CAS."
    )
    p_migrate.add_argument("files", nargs="+", help="Keep-set file paths.")
    p_migrate.add_argument("--tenant", required=True)
    p_migrate.add_argument("--endpoint", required=True)
    p_migrate.add_argument("--schema", required=True)
    p_migrate.add_argument("--storage-class", default="cold", choices=("hot", "cold"))
    p_migrate.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    backend = LocalCASBackend(args.root)

    if args.command == "put":
        src = Path(args.file).expanduser().resolve()
        rec = backend.put(
            src.read_bytes(),
            tenant=args.tenant,
            logical_name=args.logical_name or src.name,
            schema_uri=args.schema,
            storage_class=args.storage_class,
        )
        print(json.dumps(rec.to_dict(), indent=2, sort_keys=True))
        return 0

    if args.command == "verify":
        ok = backend.verify(args.sha256)
        print(json.dumps({"sha256": args.sha256, "verified": ok}, sort_keys=True))
        return 0 if ok else 1

    if args.command == "list":
        records = backend.list_artifacts(
            tenant=args.tenant, storage_class=args.storage_class
        )
        print(json.dumps([r.to_dict() for r in records], indent=2, sort_keys=True))
        return 0

    if args.command == "manifest":
        mf = backend.export_manifest(tenant=args.tenant, endpoint=args.endpoint)
        print(json.dumps(mf.to_dict(), indent=2, sort_keys=True))
        return 0

    if args.command == "migrate":
        rep = verify_and_migrate_keep_set(
            args.files,
            backend,
            tenant=args.tenant,
            endpoint=args.endpoint,
            schema_uri=args.schema,
            storage_class=args.storage_class,
            dry_run=args.dry_run,
        )
        print(json.dumps(rep.to_dict(), indent=2, sort_keys=True))
        return 0 if rep.all_verified else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
