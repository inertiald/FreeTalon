"""Non-destructive keep-set migration helper for FreeTalon's storage domain.

Per Pat's 2026-12-18 directive (22:35 PT):
- The storage tier is strictly for what we KEEP.
- Deletion of duplicates/re-derivables proceeds separately; migration NEVER
  deletes or mutates source files.
- Every ingested file is verified by read-back SHA-256 check before reporting
  success.
"""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .backend import StorageBackend
from .schema import (
    ArtifactManifest,
    ArtifactRecord,
    IntegrityError,
    StorageClass,
    validate_endpoint_uri,
    validate_schema_uri,
    validate_storage_class,
)


@dataclass(frozen=True)
class MigratedItem:
    """Per-file outcome from a keep-set migration pass."""

    source_path: str
    logical_name: str
    sha256: str
    size_bytes: int
    verified: bool
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "logical_name": self.logical_name,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "verified": self.verified,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class MigrationReport:
    """Summary of a non-destructive keep-set migration into a storage backend."""

    tenant: str
    endpoint: str
    schema_uri: str
    storage_class: StorageClass
    dry_run: bool
    items: tuple[MigratedItem, ...]
    manifest: ArtifactManifest | None

    @property
    def all_verified(self) -> bool:
        return all(item.verified for item in self.items)

    @property
    def total_bytes(self) -> int:
        return sum(item.size_bytes for item in self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "endpoint": self.endpoint,
            "schema_uri": self.schema_uri,
            "storage_class": self.storage_class.value,
            "dry_run": self.dry_run,
            "item_count": len(self.items),
            "total_bytes": self.total_bytes,
            "all_verified": self.all_verified,
            "manifest_sha256": (
                self.manifest.manifest_sha256() if self.manifest is not None else None
            ),
            "items": [i.to_dict() for i in self.items],
        }


def verify_and_migrate_keep_set(
    source_paths: Iterable[str | Path],
    backend: StorageBackend,
    *,
    tenant: str,
    endpoint: str,
    schema_uri: str,
    storage_class: StorageClass | str = StorageClass.COLD,
    base_dir: str | Path | None = None,
    tags: Iterable[str] = (),
    dry_run: bool = False,
) -> MigrationReport:
    """Ingest a keep-set of files into ``backend`` with read-back SHA-256 verification.

    Source files are NEVER modified or deleted.
    """
    norm_endpoint = validate_endpoint_uri(endpoint)
    norm_schema = validate_schema_uri(schema_uri)
    norm_class = validate_storage_class(storage_class)
    base_path = Path(base_dir).expanduser().resolve() if base_dir is not None else None
    tag_tuple = tuple(tags)

    items: list[MigratedItem] = []
    ingested_records: list[ArtifactRecord] = []

    for raw_path in source_paths:
        src = Path(raw_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Keep-set source is not a regular file: {src}")
        data = src.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if base_path is not None:
            try:
                logical_name = src.relative_to(base_path).as_posix()
            except ValueError:
                logical_name = src.name
        else:
            logical_name = src.name

        media_type, _ = mimetypes.guess_type(src.name)
        media_type = media_type or "application/octet-stream"

        if dry_run:
            items.append(
                MigratedItem(
                    source_path=str(src),
                    logical_name=logical_name,
                    sha256=digest,
                    size_bytes=len(data),
                    verified=True,
                    dry_run=True,
                )
            )
            continue

        record = backend.put(
            data,
            tenant=tenant,
            logical_name=logical_name,
            schema_uri=norm_schema,
            storage_class=norm_class,
            media_type=media_type,
            tags=tag_tuple,
            provenance={"source_filename": src.name},
        )
        if not backend.verify(record.sha256) or record.sha256 != digest:
            raise IntegrityError(
                f"Read-back verification failed after migrating {src} ({digest})."
            )
        ingested_records.append(record)
        items.append(
            MigratedItem(
                source_path=str(src),
                logical_name=logical_name,
                sha256=record.sha256,
                size_bytes=record.size_bytes,
                verified=True,
                dry_run=False,
            )
        )

    manifest = (
        None
        if dry_run
        else ArtifactManifest(
            tenant=tenant, endpoint=norm_endpoint, entries=tuple(ingested_records)
        )
    )
    return MigrationReport(
        tenant=tenant,
        endpoint=norm_endpoint,
        schema_uri=norm_schema,
        storage_class=norm_class,
        dry_run=dry_run,
        items=tuple(items),
        manifest=manifest,
    )
