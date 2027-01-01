"""Schema and declaration primitives for FreeTalon's storage product domain.

Storage is a first-class FreeTalon domain (Pat's 2026-12-18 directive):
- Needs are declared via endpoint + schema URI — NEVER machine names.
- Artifacts are content-addressed by SHA-256.
- Manifests integrate with FreeTalon's deterministic artifact lineage.
- Backends are user-configured bolt-ons (single disk, fleet pool, user bucket;
  never an ephemeral operator/Muse VM).
- Hot/cold tiering is explicit by declaration.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from urllib.parse import urlparse

MANIFEST_SCHEMA_VERSION = "freetalon.storage.manifest/v1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_HOST_RE = re.compile(
    r"(^|[/.:@-])(seeker\d+|freetalon-[0-9a-f]{4,}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})($|[/.:@-])",
    re.IGNORECASE,
)
_FORBIDDEN_VM_PATH_RE = re.compile(
    r"(^|/)(home/hatch|muse[-_]?vm|stewbert[-_]?vm)(/|$)",
    re.IGNORECASE,
)


class StorageError(Exception):
    """Base error for FreeTalon storage domain operations."""


class DeclarationError(StorageError):
    """Raised when a storage need, endpoint, or backend config violates domain rules."""


class IntegrityError(StorageError):
    """Raised when stored artifact bytes do not match their declared SHA-256 digest."""


class StorageClass(str, Enum):
    """Declared temperature tier for an artifact."""

    HOT = "hot"
    COLD = "cold"


class BackendKind(str, Enum):
    """Supported user-configured storage backend types."""

    LOCAL_DISK = "local_disk"
    FLEET_POOL = "fleet_pool"
    USER_BUCKET = "user_bucket"


def validate_storage_class(value: StorageClass | str) -> StorageClass:
    """Validate and normalize a declared hot/cold storage class."""
    if isinstance(value, StorageClass):
        return value
    raw = str(value or "").strip().lower()
    try:
        return StorageClass(raw)
    except ValueError as exc:
        raise DeclarationError(
            f"Unsupported storage_class {value!r}; expected 'hot' or 'cold'."
        ) from exc


def validate_sha256(digest: str) -> str:
    """Validate a lowercase hex SHA-256 digest."""
    norm = str(digest or "").strip().lower()
    if not _SHA256_RE.match(norm):
        raise DeclarationError(f"Invalid SHA-256 digest: {digest!r}")
    return norm


def _reject_machine_name(label: str, value: str) -> None:
    if _FORBIDDEN_HOST_RE.search(value):
        raise DeclarationError(
            f"{label} must declare a logical endpoint/name, never a machine name or LAN IP: {value!r}"
        )


def validate_endpoint_uri(endpoint: str) -> str:
    """Validate a logical storage endpoint URI (no machine names or LAN IPs)."""
    raw = str(endpoint or "").strip()
    if not raw:
        raise DeclarationError("Storage endpoint URI must be non-empty.")
    _reject_machine_name("endpoint", raw)
    parsed = urlparse(raw)
    if parsed.scheme not in ("storage", "cas", "s3", "file", "https"):
        raise DeclarationError(
            f"Unsupported endpoint scheme {parsed.scheme!r}; use logical URI (storage://, cas://, s3://, https://, file://)."
        )
    if not parsed.netloc and not parsed.path:
        raise DeclarationError(f"Storage endpoint URI lacks target: {raw!r}")
    return raw


def validate_schema_uri(schema_uri: str) -> str:
    """Validate a declared schema identifier for stored artifacts."""
    raw = str(schema_uri or "").strip()
    if not raw:
        raise DeclarationError("Storage schema_uri must be non-empty.")
    _reject_machine_name("schema_uri", raw)
    if "/" not in raw and ":" not in raw:
        raise DeclarationError(
            f"schema_uri must be versioned/namespaced (e.g. 'freetalon.artifact/v1'): {raw!r}"
        )
    return raw


def validate_backend_config(config: dict[str, Any]) -> tuple[BackendKind, dict[str, Any]]:
    """Validate user-configured bolt-on backend config and reject ephemeral VM targets."""
    if not isinstance(config, dict):
        raise DeclarationError("Backend config must be a dict.")
    raw_kind = str(config.get("kind") or "").strip().lower()
    try:
        kind = BackendKind(raw_kind)
    except ValueError as exc:
        raise DeclarationError(
            f"Unsupported backend kind {raw_kind!r}; expected one of {[k.value for k in BackendKind]}."
        ) from exc

    for key in ("root", "path", "endpoint", "bucket", "uri"):
        val = config.get(key)
        if val is not None and _FORBIDDEN_VM_PATH_RE.search(str(val)):
            raise DeclarationError(
                f"Backend config {key!r} targets a forbidden ephemeral VM path: {val!r}"
            )

    if kind == BackendKind.LOCAL_DISK:
        root = str(config.get("root") or "").strip()
        if not root:
            raise DeclarationError("local_disk backend requires non-empty 'root' path.")
    elif kind == BackendKind.FLEET_POOL:
        ep = str(config.get("endpoint") or "").strip()
        validate_endpoint_uri(ep)
    elif kind == BackendKind.USER_BUCKET:
        bucket = str(config.get("bucket") or "").strip()
        if not bucket:
            raise DeclarationError("user_bucket backend requires non-empty 'bucket'.")
        _reject_machine_name("bucket", bucket)

    return kind, dict(config)


@dataclass(frozen=True)
class StorageNeed:
    """Declared storage need expressed purely by logical endpoint + schema."""

    tenant: str
    endpoint: str
    schema_uri: str
    storage_class: StorageClass = StorageClass.HOT
    retention_days: int | None = None

    def __post_init__(self) -> None:
        tenant = str(self.tenant or "").strip()
        if not tenant:
            raise DeclarationError("StorageNeed.tenant must be non-empty.")
        _reject_machine_name("tenant", tenant)
        object.__setattr__(self, "tenant", tenant)
        object.__setattr__(self, "endpoint", validate_endpoint_uri(self.endpoint))
        object.__setattr__(self, "schema_uri", validate_schema_uri(self.schema_uri))
        object.__setattr__(
            self, "storage_class", validate_storage_class(self.storage_class)
        )
        if self.retention_days is not None and self.retention_days <= 0:
            raise DeclarationError("retention_days must be a positive integer when set.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "endpoint": self.endpoint,
            "schema_uri": self.schema_uri,
            "storage_class": self.storage_class.value,
            "retention_days": self.retention_days,
        }


@dataclass(frozen=True)
class ArtifactRecord:
    """Content-addressed metadata for one stored artifact."""

    sha256: str
    size_bytes: int
    tenant: str
    logical_name: str
    schema_uri: str
    storage_class: StorageClass = StorageClass.HOT
    media_type: str = "application/octet-stream"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    tags: tuple[str, ...] = ()
    provenance: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sha256", validate_sha256(self.sha256))
        if int(self.size_bytes) < 0:
            raise DeclarationError("size_bytes must be >= 0.")
        object.__setattr__(self, "size_bytes", int(self.size_bytes))
        tenant = str(self.tenant or "").strip()
        if not tenant:
            raise DeclarationError("ArtifactRecord.tenant must be non-empty.")
        _reject_machine_name("tenant", tenant)
        object.__setattr__(self, "tenant", tenant)
        logical_name = str(self.logical_name or "").strip()
        if not logical_name:
            raise DeclarationError("ArtifactRecord.logical_name must be non-empty.")
        object.__setattr__(self, "logical_name", logical_name)
        object.__setattr__(self, "schema_uri", validate_schema_uri(self.schema_uri))
        object.__setattr__(
            self, "storage_class", validate_storage_class(self.storage_class)
        )
        object.__setattr__(self, "tags", tuple(sorted({str(t).strip() for t in self.tags if str(t).strip()})))
        object.__setattr__(
            self,
            "provenance",
            {str(k): str(v) for k, v in (self.provenance or {}).items()},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "tenant": self.tenant,
            "logical_name": self.logical_name,
            "schema_uri": self.schema_uri,
            "storage_class": self.storage_class.value,
            "media_type": self.media_type,
            "created_at": self.created_at,
            "tags": list(self.tags),
            "provenance": dict(self.provenance),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactRecord:
        return cls(
            sha256=data["sha256"],
            size_bytes=data["size_bytes"],
            tenant=data["tenant"],
            logical_name=data["logical_name"],
            schema_uri=data["schema_uri"],
            storage_class=data.get("storage_class", StorageClass.HOT),
            media_type=data.get("media_type", "application/octet-stream"),
            created_at=data.get("created_at", ""),
            tags=tuple(data.get("tags") or ()),
            provenance=dict(data.get("provenance") or {}),
        )


@dataclass(frozen=True)
class ArtifactManifest:
    """Deterministic lineage manifest over a set of content-addressed artifacts."""

    tenant: str
    endpoint: str
    entries: tuple[ArtifactRecord, ...]
    schema_version: str = MANIFEST_SCHEMA_VERSION
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    def __post_init__(self) -> None:
        tenant = str(self.tenant or "").strip()
        if not tenant:
            raise DeclarationError("ArtifactManifest.tenant must be non-empty.")
        _reject_machine_name("tenant", tenant)
        object.__setattr__(self, "tenant", tenant)
        object.__setattr__(self, "endpoint", validate_endpoint_uri(self.endpoint))
        sorted_entries = tuple(
            sorted(
                self.entries,
                key=lambda r: (r.logical_name, r.sha256, r.storage_class.value),
            )
        )
        object.__setattr__(self, "entries", sorted_entries)

    def manifest_sha256(self) -> str:
        """Order-independent SHA-256 over the manifest's entries (lineage-compatible)."""
        lines = [
            f"{e.logical_name}={e.sha256}:{e.storage_class.value}:{e.schema_uri}"
            for e in self.entries
        ]
        payload = f"{self.schema_version}\n{self.tenant}\n{self.endpoint}\n" + "\n".join(
            lines
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def total_bytes(self) -> int:
        return sum(e.size_bytes for e in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tenant": self.tenant,
            "endpoint": self.endpoint,
            "generated_at": self.generated_at,
            "manifest_sha256": self.manifest_sha256(),
            "artifact_count": len(self.entries),
            "total_bytes": self.total_bytes(),
            "entries": [e.to_dict() for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactManifest:
        return cls(
            tenant=data["tenant"],
            endpoint=data["endpoint"],
            entries=tuple(ArtifactRecord.from_dict(e) for e in (data.get("entries") or ())),
            schema_version=data.get("schema_version", MANIFEST_SCHEMA_VERSION),
            generated_at=data.get("generated_at", ""),
        )
