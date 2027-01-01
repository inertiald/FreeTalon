"""Content-addressed storage backends for FreeTalon's storage domain.

Phase 1 delivers ``LocalCASBackend`` (pure-stdlib local disk CAS with atomic
writes, SHA-256 read-back verification, and lineage manifest export) plus the
user-configured ``configure_backend()`` factory ready for Phase 2 fleet-pool
and user-bucket bolt-on backends.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Iterable

from .schema import (
    ArtifactManifest,
    ArtifactRecord,
    BackendKind,
    IntegrityError,
    StorageClass,
    StorageError,
    validate_backend_config,
    validate_sha256,
    validate_storage_class,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class StorageBackend(ABC):
    """Abstract interface implemented by all bolt-on storage backends."""

    @abstractmethod
    def put(
        self,
        data: bytes,
        *,
        tenant: str,
        logical_name: str,
        schema_uri: str,
        storage_class: StorageClass | str = StorageClass.HOT,
        media_type: str = "application/octet-stream",
        tags: Iterable[str] = (),
        provenance: dict[str, str] | None = None,
    ) -> ArtifactRecord:
        """Store bytes content-addressed by SHA-256 and return the ArtifactRecord."""

    @abstractmethod
    def get(self, sha256: str, *, verify: bool = True) -> bytes:
        """Retrieve artifact bytes by SHA-256 digest (verifying integrity by default)."""

    @abstractmethod
    def stat(self, sha256: str) -> ArtifactRecord | None:
        """Return metadata for a stored artifact, or None if absent."""

    @abstractmethod
    def verify(self, sha256: str) -> bool:
        """Return True iff the object exists and its on-disk SHA-256 matches."""

    @abstractmethod
    def list_artifacts(
        self,
        *,
        tenant: str | None = None,
        storage_class: StorageClass | str | None = None,
    ) -> list[ArtifactRecord]:
        """List stored artifact records with optional tenant and storage_class filters."""

    @abstractmethod
    def delete(self, sha256: str) -> bool:
        """Delete an artifact by digest. Returns True if it existed."""

    @abstractmethod
    def export_manifest(self, *, tenant: str, endpoint: str) -> ArtifactManifest:
        """Build a deterministic ArtifactManifest for all artifacts of ``tenant``."""


class LocalCASBackend(StorageBackend):
    """Pure-stdlib local-disk content-addressed storage backend (Phase 1).

    Layout under ``root``::

        objects/sha256/<ab>/<cd>/<full_sha256>
        index.json

    Writes use sibling temp files + ``os.replace`` so crashes never leave
    partially written objects or truncated index files.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.objects_dir = self.root / "objects" / "sha256"
        self.index_path = self.root / "index.json"
        self._lock = threading.RLock()
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            self._write_index({})

    def _object_path(self, digest: str) -> Path:
        norm = validate_sha256(digest)
        return self.objects_dir / norm[:2] / norm[2:4] / norm

    def _read_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        raw = self.index_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise StorageError(f"Corrupt CAS index at {self.index_path}")
        return data

    def _write_index(self, index: dict[str, dict[str, Any]]) -> None:
        payload = json.dumps(index, indent=2, sort_keys=True) + "\n"
        self._atomic_write_bytes(self.index_path, payload.encode("utf-8"))

    @staticmethod
    def _atomic_write_bytes(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def put(
        self,
        data: bytes,
        *,
        tenant: str,
        logical_name: str,
        schema_uri: str,
        storage_class: StorageClass | str = StorageClass.HOT,
        media_type: str = "application/octet-stream",
        tags: Iterable[str] = (),
        provenance: dict[str, str] | None = None,
    ) -> ArtifactRecord:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("LocalCASBackend.put requires bytes.")
        raw = bytes(data)
        digest = _sha256_bytes(raw)
        record = ArtifactRecord(
            sha256=digest,
            size_bytes=len(raw),
            tenant=tenant,
            logical_name=logical_name,
            schema_uri=schema_uri,
            storage_class=validate_storage_class(storage_class),
            media_type=media_type,
            tags=tuple(tags),
            provenance=dict(provenance or {}),
        )
        obj_path = self._object_path(digest)
        with self._lock:
            if not obj_path.exists():
                self._atomic_write_bytes(obj_path, raw)
            else:
                # Verify existing deduplicated object has not been corrupted.
                existing_digest = _sha256_bytes(obj_path.read_bytes())
                if existing_digest != digest:
                    raise IntegrityError(
                        f"Existing CAS object {digest} failed integrity check (got {existing_digest})."
                    )
            index = self._read_index()
            index[digest] = record.to_dict()
            self._write_index(index)
        return record

    def get(self, sha256: str, *, verify: bool = True) -> bytes:
        digest = validate_sha256(sha256)
        obj_path = self._object_path(digest)
        if not obj_path.exists():
            raise FileNotFoundError(f"Artifact not found in CAS: {digest}")
        raw = obj_path.read_bytes()
        if verify:
            actual = _sha256_bytes(raw)
            if actual != digest:
                raise IntegrityError(
                    f"Integrity mismatch for artifact {digest}: computed {actual}."
                )
        return raw

    def stat(self, sha256: str) -> ArtifactRecord | None:
        digest = validate_sha256(sha256)
        with self._lock:
            index = self._read_index()
            entry = index.get(digest)
            if entry is None:
                return None
            return ArtifactRecord.from_dict(entry)

    def verify(self, sha256: str) -> bool:
        digest = validate_sha256(sha256)
        obj_path = self._object_path(digest)
        if not obj_path.exists():
            return False
        return _sha256_bytes(obj_path.read_bytes()) == digest

    def list_artifacts(
        self,
        *,
        tenant: str | None = None,
        storage_class: StorageClass | str | None = None,
    ) -> list[ArtifactRecord]:
        target_class = (
            validate_storage_class(storage_class) if storage_class is not None else None
        )
        with self._lock:
            index = self._read_index()
            records = [ArtifactRecord.from_dict(v) for v in index.values()]
        if tenant is not None:
            records = [r for r in records if r.tenant == tenant]
        if target_class is not None:
            records = [r for r in records if r.storage_class == target_class]
        records.sort(key=lambda r: (r.tenant, r.logical_name, r.sha256))
        return records

    def delete(self, sha256: str) -> bool:
        digest = validate_sha256(sha256)
        obj_path = self._object_path(digest)
        with self._lock:
            index = self._read_index()
            existed = digest in index or obj_path.exists()
            index.pop(digest, None)
            if obj_path.exists():
                obj_path.unlink()
            if existed:
                self._write_index(index)
            return existed

    def export_manifest(self, *, tenant: str, endpoint: str) -> ArtifactManifest:
        entries = tuple(self.list_artifacts(tenant=tenant))
        return ArtifactManifest(tenant=tenant, endpoint=endpoint, entries=entries)


def configure_backend(config: dict[str, Any]) -> StorageBackend:
    """Instantiate a user-configured bolt-on storage backend.

    Phase 1 supports ``local_disk``; ``fleet_pool`` and ``user_bucket`` configs
    are validated against domain rules and raise ``NotImplementedError`` until
    Phase 2 lands.
    """
    kind, validated = validate_backend_config(config)
    if kind == BackendKind.LOCAL_DISK:
        return LocalCASBackend(validated["root"])
    raise NotImplementedError(
        f"Storage backend kind {kind.value!r} is validated by Phase 1 schema "
        f"and scheduled for Phase 2 implementation."
    )
