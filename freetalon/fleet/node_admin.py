"""Signed-bundle node-admin payload schema, verifier, and atomic applier.

Implements the ``node-admin.v1`` signed-bundle channel extension resolved under
Ask 0l (signature-or-nothing, zero interactive sudo on fleet nodes), covering
all three downstream legs:

1. ``ntp_config`` — fleet clock sync via bundle-delivered timesyncd/chrony drop-in.
2. ``systemd_unit`` — durable system units (e.g., pool-rpc / llama-server) surviving reboot.
3. ``framebuffer_capture`` — bounded read-only console framebuffer snapshot with
   fresh per-bundle ``capture_detail`` (structurally preventing stale capture bleed).

Pure Python standard library; standalone-safe.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = "node-admin.v1"
ALLOWED_KINDS = ("ntp_config", "systemd_unit", "framebuffer_capture")
ALLOWED_UNIT_ACTIONS = ("daemon-reload", "enable", "restart", "reload")
MAX_UNIT_CONTENT_BYTES = 65_536
MAX_CAPTURE_BYTES = 33_554_432  # 32 MiB hard cap

_SAFE_CONF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.conf$")
_SAFE_UNIT_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,120}\.(service|timer|socket|target)$"
)
_SAFE_DROPIN_UNIT_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,120}\.(service|timer|socket|target)\.d/[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.conf$"
)
_SAFE_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_SAFE_FB_DEVICE_RE = re.compile(r"^/dev/fb[0-9]{1,2}$")
_SAFE_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


class NodeAdminError(Exception):
    """Base error for signed-bundle node-admin validation or application."""


class SignatureVerificationError(NodeAdminError):
    """Raised when a bundle is unsigned, malformed, or fails signature check."""


class ReplayError(NodeAdminError):
    """Raised when a bundle sequence is not strictly greater than last applied."""


class ValidationError(NodeAdminError):
    """Raised when bundle envelope or operation parameters violate allowlists."""


class TargetMismatchError(NodeAdminError):
    """Raised when a bundle does not target the current node."""


@dataclass(frozen=True)
class NodeAdminOperation:
    kind: str
    params: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "NodeAdminOperation":
        if not isinstance(data, Mapping):
            raise ValidationError("operation must be a mapping")
        kind = data.get("kind")
        params = data.get("params")
        if not isinstance(kind, str) or kind not in ALLOWED_KINDS:
            raise ValidationError(f"unsupported operation kind: {kind!r}")
        if not isinstance(params, Mapping):
            raise ValidationError(f"operation {kind!r} params must be a mapping")
        return cls(kind=kind, params=dict(params))


@dataclass(frozen=True)
class BundleSignature:
    algorithm: str
    key_id: str
    sig_hex: str

    def to_dict(self) -> dict[str, str]:
        return {
            "algorithm": self.algorithm,
            "key_id": self.key_id,
            "sig_hex": self.sig_hex,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BundleSignature":
        if not isinstance(data, Mapping):
            raise SignatureVerificationError("bundle signature is missing or invalid")
        algo = data.get("algorithm")
        key_id = data.get("key_id")
        sig_hex = data.get("sig_hex")
        if not all(isinstance(v, str) and v.strip() for v in (algo, key_id, sig_hex)):
            raise SignatureVerificationError("bundle signature fields must be non-empty strings")
        return cls(algorithm=algo, key_id=key_id, sig_hex=sig_hex)


@dataclass(frozen=True)
class NodeAdminBundle:
    schema_version: str
    bundle_id: str
    sequence: int
    issued_at_utc: str
    target_nodes: tuple[str, ...]
    operations: tuple[NodeAdminOperation, ...]
    expires_at_utc: str | None = None
    payload_sha256: str = ""
    signature: BundleSignature | None = None

    def unsigned_payload_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "bundle_id": self.bundle_id,
            "sequence": self.sequence,
            "issued_at_utc": self.issued_at_utc,
            "target_nodes": list(self.target_nodes),
            "operations": [op.to_dict() for op in self.operations],
        }
        if self.expires_at_utc is not None:
            payload["expires_at_utc"] = self.expires_at_utc
        return payload

    def to_dict(self) -> dict[str, Any]:
        data = self.unsigned_payload_dict()
        data["payload_sha256"] = self.payload_sha256 or compute_payload_sha256(self)
        if self.signature is not None:
            data["signature"] = self.signature.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "NodeAdminBundle":
        if not isinstance(data, Mapping):
            raise ValidationError("bundle must be a JSON object")
        schema_version = data.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise ValidationError(f"unsupported schema_version: {schema_version!r}")
        bundle_id = data.get("bundle_id")
        if not isinstance(bundle_id, str) or not _SAFE_OUTPUT_NAME_RE.match(bundle_id):
            raise ValidationError(f"invalid bundle_id: {bundle_id!r}")
        sequence = data.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise ValidationError(f"sequence must be a positive integer, got {sequence!r}")
        issued_at = data.get("issued_at_utc")
        if not isinstance(issued_at, str) or not issued_at.strip():
            raise ValidationError("issued_at_utc is required")
        _parse_utc(issued_at)
        expires_at = data.get("expires_at_utc")
        if expires_at is not None:
            if not isinstance(expires_at, str) or not expires_at.strip():
                raise ValidationError("expires_at_utc must be an ISO-8601 UTC string when set")
            _parse_utc(expires_at)
        raw_targets = data.get("target_nodes")
        if not isinstance(raw_targets, list) or not raw_targets or not all(
            isinstance(t, str) and t.strip() for t in raw_targets
        ):
            raise ValidationError("target_nodes must be a non-empty list of node IDs or ['*']")
        raw_ops = data.get("operations")
        if not isinstance(raw_ops, list) or not raw_ops:
            raise ValidationError("operations must be a non-empty list")
        ops = tuple(NodeAdminOperation.from_dict(item) for item in raw_ops)
        payload_sha256 = str(data.get("payload_sha256") or "")
        sig_raw = data.get("signature")
        sig = BundleSignature.from_dict(sig_raw) if sig_raw is not None else None
        return cls(
            schema_version=schema_version,
            bundle_id=bundle_id,
            sequence=sequence,
            issued_at_utc=issued_at,
            expires_at_utc=expires_at,
            target_nodes=tuple(raw_targets),
            operations=ops,
            payload_sha256=payload_sha256,
            signature=sig,
        )


@dataclass(frozen=True)
class OperationApplyResult:
    kind: str
    status: str
    target_path: str
    commands: tuple[tuple[str, ...], ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "target_path": self.target_path,
            "commands": [list(c) for c in self.commands],
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class BundleApplyResult:
    bundle_id: str
    sequence: int
    node_id: str
    applied_at_utc: str
    operations: tuple[OperationApplyResult, ...]
    capture_detail: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "sequence": self.sequence,
            "node_id": self.node_id,
            "applied_at_utc": self.applied_at_utc,
            "operations": [op.to_dict() for op in self.operations],
            "capture_detail": dict(self.capture_detail) if self.capture_detail is not None else None,
        }


def _utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValidationError(f"invalid UTC timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        raise ValidationError(f"timestamp must include timezone: {ts!r}")
    return dt.astimezone(timezone.utc)


def canonical_bundle_payload(bundle: NodeAdminBundle) -> bytes:
    """Serialize the unsigned bundle envelope into deterministic UTF-8 JSON."""
    return json.dumps(
        bundle.unsigned_payload_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def compute_payload_sha256(bundle: NodeAdminBundle) -> str:
    """Compute SHA-256 hex digest of the canonical unsigned bundle payload."""
    return hashlib.sha256(canonical_bundle_payload(bundle)).hexdigest()


def sign_bundle_hmac(
    bundle: NodeAdminBundle,
    secret: bytes | str,
    *,
    key_id: str,
) -> NodeAdminBundle:
    """Return a signed copy of *bundle* using HMAC-SHA256 over ``payload_sha256``."""
    if not key_id or not key_id.strip():
        raise ValidationError("key_id must be non-empty")
    key_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if not key_bytes:
        raise ValidationError("signing secret must be non-empty")
    digest = compute_payload_sha256(bundle)
    sig_hex = hmac.new(key_bytes, digest.encode("ascii"), hashlib.sha256).hexdigest()
    return NodeAdminBundle(
        schema_version=bundle.schema_version,
        bundle_id=bundle.bundle_id,
        sequence=bundle.sequence,
        issued_at_utc=bundle.issued_at_utc,
        expires_at_utc=bundle.expires_at_utc,
        target_nodes=bundle.target_nodes,
        operations=bundle.operations,
        payload_sha256=digest,
        signature=BundleSignature(algorithm="hmac-sha256", key_id=key_id, sig_hex=sig_hex),
    )


def make_hmac_verifier(keyring: Mapping[str, bytes | str]) -> Callable[[NodeAdminBundle, str], None]:
    """Build a signature-or-nothing HMAC-SHA256 verifier backed by *keyring*."""
    normalized: dict[str, bytes] = {}
    for k, v in keyring.items():
        if isinstance(k, str) and k.strip():
            vb = v.encode("utf-8") if isinstance(v, str) else bytes(v)
            if vb:
                normalized[k] = vb

    def _verify(bundle: NodeAdminBundle, computed_digest: str) -> None:
        sig = bundle.signature
        if sig is None:
            raise SignatureVerificationError("unsigned bundle rejected (signature-or-nothing)")
        if sig.algorithm != "hmac-sha256":
            raise SignatureVerificationError(f"unsupported signature algorithm: {sig.algorithm!r}")
        secret = normalized.get(sig.key_id)
        if secret is None:
            raise SignatureVerificationError(f"unknown signing key_id: {sig.key_id!r}")
        expected = hmac.new(secret, computed_digest.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig.sig_hex.lower()):
            raise SignatureVerificationError("bundle signature mismatch")

    return _verify


def verify_bundle_signature(
    bundle: NodeAdminBundle,
    verifier: Callable[[NodeAdminBundle, str], None],
) -> str:
    """Enforce signature-or-nothing and canonical digest integrity on *bundle*."""
    if bundle.signature is None:
        raise SignatureVerificationError("unsigned bundle rejected (signature-or-nothing)")
    computed = compute_payload_sha256(bundle)
    if not bundle.payload_sha256 or not hmac.compare_digest(computed, bundle.payload_sha256.lower()):
        raise SignatureVerificationError("payload_sha256 does not match canonical bundle payload")
    verifier(bundle, computed)
    return computed


def _is_valid_ntp_host(value: str) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return bool(_SAFE_HOSTNAME_RE.match(value))


def validate_ntp_config_op(op: NodeAdminOperation) -> tuple[str, str, str, bool]:
    """Validate an ``ntp_config`` operation and return (dest_path, content, service, reload)."""
    p = op.params
    daemon = p.get("daemon", "timesyncd")
    if daemon not in ("timesyncd", "chrony"):
        raise ValidationError(f"ntp_config daemon must be 'timesyncd' or 'chrony', got {daemon!r}")
    filename = p.get("filename")
    if not isinstance(filename, str) or not _SAFE_CONF_NAME_RE.match(filename):
        raise ValidationError(f"invalid ntp_config filename: {filename!r}")
    servers = p.get("servers")
    if not isinstance(servers, list) or not servers or not all(_is_valid_ntp_host(s) for s in servers):
        raise ValidationError("ntp_config servers must be a non-empty list of valid hostnames/IPs")
    fallback = p.get("fallback_servers", [])
    if not isinstance(fallback, list) or not all(_is_valid_ntp_host(s) for s in fallback):
        raise ValidationError("ntp_config fallback_servers must be a list of valid hostnames/IPs")
    reload_service = bool(p.get("reload_service", True))

    if daemon == "timesyncd":
        dest = f"/etc/systemd/timesyncd.conf.d/{filename}"
        lines = [
            "# Managed by FreeTalon node-admin signed bundle (ntp_config)",
            "[Time]",
            f"NTP={' '.join(servers)}",
        ]
        if fallback:
            lines.append(f"FallbackNTP={' '.join(fallback)}")
        service = "systemd-timesyncd.service"
    else:
        dest = f"/etc/chrony/conf.d/{filename}"
        lines = ["# Managed by FreeTalon node-admin signed bundle (ntp_config)"]
        for srv in servers:
            lines.append(f"server {srv} iburst")
        for srv in fallback:
            lines.append(f"pool {srv} iburst")
        service = "chrony.service"
    return dest, "\n".join(lines) + "\n", service, reload_service


def validate_systemd_unit_op(op: NodeAdminOperation) -> tuple[str, str, str, tuple[str, ...]]:
    """Validate a ``systemd_unit`` operation and return (dest_path, content, unit_name, actions)."""
    p = op.params
    unit_name = p.get("unit_name")
    if not isinstance(unit_name, str) or (
        not _SAFE_UNIT_NAME_RE.match(unit_name) and not _SAFE_DROPIN_UNIT_RE.match(unit_name)
    ):
        raise ValidationError(f"invalid systemd unit_name: {unit_name!r}")
    content = p.get("content")
    if not isinstance(content, str) or not content.strip() or "\x00" in content:
        raise ValidationError("systemd_unit content must be non-empty text without null bytes")
    if len(content.encode("utf-8")) > MAX_UNIT_CONTENT_BYTES:
        raise ValidationError(f"systemd_unit content exceeds {MAX_UNIT_CONTENT_BYTES} bytes")
    if unit_name.endswith(".service") and ("/" not in unit_name):
        if "[Unit]" not in content or "[Service]" not in content:
            raise ValidationError("systemd .service unit must declare [Unit] and [Service] sections")
    raw_actions = p.get("actions", ["daemon-reload", "enable", "restart"])
    if not isinstance(raw_actions, list) or not all(
        isinstance(a, str) and a in ALLOWED_UNIT_ACTIONS for a in raw_actions
    ):
        raise ValidationError(f"invalid systemd_unit actions: {raw_actions!r}")
    # Deterministic ordering: daemon-reload always first if present.
    ordered: list[str] = []
    for candidate in ("daemon-reload", "enable", "reload", "restart"):
        if candidate in raw_actions:
            ordered.append(candidate)
    dest = f"/etc/systemd/system/{unit_name}"
    base_unit = unit_name.split(".d/", 1)[0] if ".d/" in unit_name else unit_name
    normalized_content = content if content.endswith("\n") else content + "\n"
    return dest, normalized_content, base_unit, tuple(ordered)


def validate_framebuffer_capture_op(op: NodeAdminOperation) -> tuple[str, int, str]:
    """Validate a ``framebuffer_capture`` operation and return (device, max_bytes, output_name)."""
    p = op.params
    device = p.get("device", "/dev/fb0")
    if not isinstance(device, str) or not _SAFE_FB_DEVICE_RE.match(device):
        raise ValidationError(f"framebuffer_capture device must match /dev/fbN, got {device!r}")
    max_bytes = p.get("max_bytes", 8_388_608)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not (1 <= max_bytes <= MAX_CAPTURE_BYTES):
        raise ValidationError(f"framebuffer_capture max_bytes must be 1..{MAX_CAPTURE_BYTES}")
    output_name = p.get("output_name", "fb0.raw")
    if not isinstance(output_name, str) or not _SAFE_OUTPUT_NAME_RE.match(output_name):
        raise ValidationError(f"invalid framebuffer_capture output_name: {output_name!r}")
    return device, max_bytes, output_name


def validate_operation(op: NodeAdminOperation) -> None:
    if op.kind == "ntp_config":
        validate_ntp_config_op(op)
    elif op.kind == "systemd_unit":
        validate_systemd_unit_op(op)
    elif op.kind == "framebuffer_capture":
        validate_framebuffer_capture_op(op)
    else:
        raise ValidationError(f"unsupported operation kind: {op.kind!r}")


def build_ntp_config_operation(
    *,
    servers: Sequence[str],
    daemon: str = "timesyncd",
    filename: str = "50-freetalon-fleet.conf",
    fallback_servers: Sequence[str] = (),
    reload_service: bool = True,
) -> NodeAdminOperation:
    op = NodeAdminOperation(
        kind="ntp_config",
        params={
            "daemon": daemon,
            "filename": filename,
            "servers": list(servers),
            "fallback_servers": list(fallback_servers),
            "reload_service": bool(reload_service),
        },
    )
    validate_ntp_config_op(op)
    return op


def build_systemd_unit_operation(
    *,
    unit_name: str,
    content: str,
    actions: Sequence[str] = ("daemon-reload", "enable", "restart"),
) -> NodeAdminOperation:
    op = NodeAdminOperation(
        kind="systemd_unit",
        params={
            "unit_name": unit_name,
            "content": content,
            "actions": list(actions),
        },
    )
    validate_systemd_unit_op(op)
    return op


def build_framebuffer_capture_operation(
    *,
    device: str = "/dev/fb0",
    max_bytes: int = 8_388_608,
    output_name: str = "fb0.raw",
) -> NodeAdminOperation:
    op = NodeAdminOperation(
        kind="framebuffer_capture",
        params={
            "device": device,
            "max_bytes": max_bytes,
            "output_name": output_name,
        },
    )
    validate_framebuffer_capture_op(op)
    return op


def create_bundle(
    *,
    bundle_id: str,
    sequence: int,
    operations: Sequence[NodeAdminOperation],
    target_nodes: Sequence[str] = ("*",),
    issued_at_utc: str | None = None,
    expires_at_utc: str | None = None,
) -> NodeAdminBundle:
    bundle = NodeAdminBundle(
        schema_version=SCHEMA_VERSION,
        bundle_id=bundle_id,
        sequence=sequence,
        issued_at_utc=issued_at_utc or _utc_now_iso(),
        expires_at_utc=expires_at_utc,
        target_nodes=tuple(target_nodes),
        operations=tuple(operations),
    )
    # Validate round-trip envelope and every operation before returning.
    parsed = NodeAdminBundle.from_dict(bundle.to_dict())
    for op in parsed.operations:
        validate_operation(op)
    return parsed


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _default_command_runner(cmd: Sequence[str]) -> None:
    subprocess.run(list(cmd), check=True, capture_output=True, text=True)


class NodeAdminApplier:
    """Verifies and applies signed ``node-admin.v1`` bundles on a fleet node."""

    def __init__(
        self,
        *,
        node_id: str,
        verifier: Callable[[NodeAdminBundle, str], None],
        state_path: Path | str,
        root_dir: Path | str = "/",
        command_runner: Callable[[Sequence[str]], None] | None = None,
    ) -> None:
        if not node_id or not node_id.strip():
            raise ValidationError("node_id must be non-empty")
        self.node_id = node_id
        self.verifier = verifier
        self.state_path = Path(state_path)
        self.root_dir = Path(root_dir)
        self.command_runner = command_runner or _default_command_runner

    def _stage_path(self, abs_unix_path: str) -> Path:
        rel = abs_unix_path.lstrip("/")
        return self.root_dir / rel

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {
                "node_id": self.node_id,
                "last_sequence": 0,
                "last_bundle_id": None,
                "capture_detail": None,
            }
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def apply(
        self,
        bundle: NodeAdminBundle,
        *,
        now_utc: datetime | None = None,
    ) -> BundleApplyResult:
        # 1. Signature-or-nothing FIRST — zero disk or command side effects before this passes.
        verify_bundle_signature(bundle, self.verifier)

        # 2. Target node match.
        if "*" not in bundle.target_nodes and self.node_id not in bundle.target_nodes:
            raise TargetMismatchError(
                f"bundle {bundle.bundle_id!r} targets {bundle.target_nodes!r}, not {self.node_id!r}"
            )

        # 3. Expiration check.
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if bundle.expires_at_utc is not None:
            if now > _parse_utc(bundle.expires_at_utc):
                raise ValidationError(
                    f"bundle {bundle.bundle_id!r} expired at {bundle.expires_at_utc}"
                )

        # 4. Validate ALL operations up front before mutating anything.
        for op in bundle.operations:
            validate_operation(op)

        # 5. Strictly monotonic anti-replay sequence check.
        state = self.load_state()
        last_seq = int(state.get("last_sequence") or 0)
        if bundle.sequence <= last_seq:
            raise ReplayError(
                f"bundle sequence {bundle.sequence} <= last_sequence {last_seq} (replay rejected)"
            )

        # 6. Apply operations; capture_detail ALWAYS starts fresh (None) for this bundle.
        applied_at = _utc_now_iso(now)
        op_results: list[OperationApplyResult] = []
        fresh_capture_detail: dict[str, Any] | None = None

        for op in bundle.operations:
            if op.kind == "ntp_config":
                dest, content, service, reload_service = validate_ntp_config_op(op)
                staged = self._stage_path(dest)
                _atomic_write_bytes(staged, content.encode("utf-8"))
                cmds: list[tuple[str, ...]] = []
                if reload_service:
                    cmd = ("systemctl", "restart", service)
                    self.command_runner(cmd)
                    cmds.append(cmd)
                op_results.append(
                    OperationApplyResult(
                        kind=op.kind,
                        status="applied",
                        target_path=str(staged),
                        commands=tuple(cmds),
                        detail={"service": service, "reload_service": reload_service},
                    )
                )
            elif op.kind == "systemd_unit":
                dest, content, base_unit, actions = validate_systemd_unit_op(op)
                staged = self._stage_path(dest)
                _atomic_write_bytes(staged, content.encode("utf-8"))
                cmds = []
                for action in actions:
                    cmd = (
                        ("systemctl", "daemon-reload")
                        if action == "daemon-reload"
                        else ("systemctl", action, base_unit)
                    )
                    self.command_runner(cmd)
                    cmds.append(cmd)
                op_results.append(
                    OperationApplyResult(
                        kind=op.kind,
                        status="applied",
                        target_path=str(staged),
                        commands=tuple(cmds),
                        detail={"unit": base_unit, "actions": list(actions)},
                    )
                )
            elif op.kind == "framebuffer_capture":
                device, max_bytes, output_name = validate_framebuffer_capture_op(op)
                staged_dev = self._stage_path(device)
                if not staged_dev.exists():
                    raise ValidationError(f"framebuffer device not found: {staged_dev}")
                with staged_dev.open("rb") as fb:
                    raw = fb.read(max_bytes)
                capture_dest = f"/run/freetalon/captures/{bundle.bundle_id}-{output_name}"
                staged_out = self._stage_path(capture_dest)
                _atomic_write_bytes(staged_out, raw)
                fresh_capture_detail = {
                    "bundle_id": bundle.bundle_id,
                    "device": device,
                    "output_path": str(staged_out),
                    "bytes_captured": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "captured_at_utc": applied_at,
                }
                op_results.append(
                    OperationApplyResult(
                        kind=op.kind,
                        status="applied",
                        target_path=str(staged_out),
                        detail=dict(fresh_capture_detail),
                    )
                )

        result = BundleApplyResult(
            bundle_id=bundle.bundle_id,
            sequence=bundle.sequence,
            node_id=self.node_id,
            applied_at_utc=applied_at,
            operations=tuple(op_results),
            capture_detail=fresh_capture_detail,
        )

        # 7. Atomically commit new state with fresh capture_detail (None if no capture ran).
        new_state = {
            "node_id": self.node_id,
            "last_sequence": bundle.sequence,
            "last_bundle_id": bundle.bundle_id,
            "last_applied_at_utc": applied_at,
            "capture_detail": fresh_capture_detail,
        }
        _atomic_write_bytes(
            self.state_path,
            (json.dumps(new_state, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        return result


def run_demo() -> dict[str, Any]:
    """Run an end-to-end hermetic staging demo across all three node-admin legs."""
    with tempfile.TemporaryDirectory(prefix="freetalon-node-admin-demo-") as tmp:
        root = Path(tmp) / "root"
        fb_path = root / "dev" / "fb0"
        fb_path.parent.mkdir(parents=True, exist_ok=True)
        fb_path.write_bytes(b"FREETALON_FB_DEMO_FRAME_0001")

        secret = "demo-ephemeral-signing-key"
        keyring = {"demo-key-1": secret}
        recorded_cmds: list[list[str]] = []

        bundle = create_bundle(
            bundle_id="2027.01.01-demo-all-legs",
            sequence=1,
            target_nodes=("node-demo",),
            operations=(
                build_ntp_config_operation(servers=("10.99.0.1",), daemon="timesyncd"),
                build_systemd_unit_operation(
                    unit_name="freetalon-pool-rpc.service",
                    content=(
                        "[Unit]\nDescription=FreeTalon Pool RPC Server\nAfter=network-online.target\n\n"
                        "[Service]\nType=simple\nExecStart=/usr/local/bin/rpc-server --host 0.0.0.0\n"
                        "Restart=always\n\n[Install]\nWantedBy=multi-user.target\n"
                    ),
                ),
                build_framebuffer_capture_operation(device="/dev/fb0", max_bytes=1024, output_name="demo.raw"),
            ),
        )
        signed = sign_bundle_hmac(bundle, secret, key_id="demo-key-1")
        applier = NodeAdminApplier(
            node_id="node-demo",
            verifier=make_hmac_verifier(keyring),
            state_path=Path(tmp) / "applied_state.json",
            root_dir=root,
            command_runner=lambda cmd: recorded_cmds.append(list(cmd)),
        )
        res = applier.apply(signed)
        return {"status": "ok", "result": res.to_dict(), "commands": recorded_cmds}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.fleet.node_admin",
        description="Signed-bundle node-admin payload verifier & applier (node-admin.v1).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="Run hermetic 3-leg staging demo")

    p_verify = sub.add_parser("verify", help="Verify a signed node-admin bundle JSON file")
    p_verify.add_argument("--bundle", required=True, help="Path to signed bundle JSON")
    p_verify.add_argument("--key-id", required=True, help="Key ID in keyring")
    p_verify.add_argument("--secret-env", required=True, help="Env var holding HMAC secret")

    args = parser.parse_args(argv)
    if args.cmd == "demo":
        print(json.dumps(run_demo(), indent=2, sort_keys=True))
        return 0
    if args.cmd == "verify":
        secret = os.environ.get(args.secret_env, "")
        if not secret:
            print(f"error: env var {args.secret_env!r} is empty", file=sys.stderr)
            return 2
        raw = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
        bundle = NodeAdminBundle.from_dict(raw)
        digest = verify_bundle_signature(bundle, make_hmac_verifier({args.key_id: secret}))
        print(json.dumps({"verified": True, "bundle_id": bundle.bundle_id, "payload_sha256": digest}))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
