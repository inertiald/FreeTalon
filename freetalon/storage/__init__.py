"""FreeTalon Storage Product Domain (Phase 1: Schema + Local CAS + Lineage Manifest)."""

from .backend import LocalCASBackend, StorageBackend, configure_backend
from .migrator import MigratedItem, MigrationReport, verify_and_migrate_keep_set
from .schema import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactManifest,
    ArtifactRecord,
    BackendKind,
    DeclarationError,
    IntegrityError,
    StorageClass,
    StorageError,
    StorageNeed,
    validate_backend_config,
    validate_endpoint_uri,
    validate_schema_uri,
    validate_sha256,
    validate_storage_class,
)

__all__ = [
    "ArtifactManifest",
    "ArtifactRecord",
    "BackendKind",
    "DeclarationError",
    "IntegrityError",
    "LocalCASBackend",
    "MANIFEST_SCHEMA_VERSION",
    "MigratedItem",
    "MigrationReport",
    "StorageBackend",
    "StorageClass",
    "StorageError",
    "StorageNeed",
    "configure_backend",
    "validate_backend_config",
    "validate_endpoint_uri",
    "validate_schema_uri",
    "validate_sha256",
    "validate_storage_class",
    "verify_and_migrate_keep_set",
]
