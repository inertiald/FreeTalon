"""Application-layer root-need escalation & standing trust modes.

Implements Pat's 2026-12-15 design sketch (``BOARD.md`` §5 BACKLOG:
*Root-need escalation as an APPLICATION path*):

1. **Surface-to-user path (NOT a gate):** When a fleet job needs root
   privileges (either declared explicitly or detected from a permission
   failure), the application records a structured :class:`RootNeedRequest`
   and evaluates the user's standing :class:`TrustPolicy` immediately
   without blocking or inventing approval ceremony.
2. **Standing trust mode spectrum:**
   - ``surface_only`` (default): surface every root need to the server-side
     user inbox; never auto-authorize.
   - ``allowlisted_ops``: auto-authorize only user-allowlisted closed-vocabulary
     ``node-admin`` operations; surface everything else.
   - ``signed_auto``: auto-authorize any closed-vocabulary ``node-admin``
     operation; surface unrestricted/raw-shell requests.
   - ``root_yolo`` (**very red setting**): requires explicit
     ``acknowledge_red_warning=True`` to activate; auto-authorizes all root
     operations (including ``raw_shell``) while emitting ``red_warning=True``
     and logging every event to the append-only audit trail.

Pure Python stdlib, zero third-party dependencies, and strictly layer-rule
compliant (``INTAKE #21``: zero project- or domain-specific identifiers).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from enum import Enum
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence
import uuid


# Closed vocabulary of structured node-admin operations eligible for
# non-YOLO auto-authorization (aligned with signed node-admin bundles).
CLOSED_NODE_ADMIN_OPS: frozenset[str] = frozenset(
    {
        "ntp_config",
        "systemd_unit",
        "framebuffer_capture",
        "sysctl_dropin",
        "package_install",
    }
)

# Explicit unrestricted op kind — only auto-authorized under ROOT_YOLO.
RAW_SHELL_OP = "raw_shell"

_FORBIDDEN_SECRET_KEY_RE = re.compile(
    r"(password|passwd|secret|token|api_key|apikey|private_key|credential|auth_header)",
    re.IGNORECASE,
)

_OP_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")

_PERMISSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("permission_error", re.compile(r"\bPermissionError\b")),
    ("eacces_eperm", re.compile(r"\b(?:EACCES|EPERM)\b")),
    ("operation_not_permitted", re.compile(r"Operation not permitted", re.IGNORECASE)),
    ("permission_denied", re.compile(r"Permission denied", re.IGNORECASE)),
    ("sudo_password_required", re.compile(r"sudo:\s+a password is required", re.IGNORECASE)),
    ("interactive_auth_required", re.compile(r"Interactive authentication required", re.IGNORECASE)),
    ("must_be_root", re.compile(r"\bmust be (?:run as )?root\b", re.IGNORECASE)),
)


class TrustMode(str, Enum):
    """Standing user setting governing how fleet root needs are handled."""

    SURFACE_ONLY = "surface_only"
    ALLOWLISTED_OPS = "allowlisted_ops"
    SIGNED_AUTO = "signed_auto"
    ROOT_YOLO = "root_yolo"


class NeedStatus(str, Enum):
    """Lifecycle status of a root-need escalation record."""

    SURFACED = "surfaced"
    AUTO_AUTHORIZED = "auto_authorized"
    USER_APPROVED = "user_approved"
    USER_DISMISSED = "user_dismissed"
    APPLIED = "applied"
    REJECTED_INVALID = "rejected_invalid"


class EscalationError(ValueError):
    """Raised on invalid trust policy configuration or illegal state transitions."""


@dataclass(frozen=True)
class TrustBadge:
    """UI presentation metadata for a trust mode."""

    level: str  # "NEUTRAL" | "INFO" | "AMBER" | "RED_DANGER"
    label: str
    is_red_setting: bool
    warning: str


@dataclass(frozen=True)
class TrustPolicy:
    """Standing user trust policy for application-layer root escalation."""

    mode: TrustMode = TrustMode.SURFACE_ONLY
    allowlisted_ops: tuple[str, ...] = ()
    yolo_acknowledged: bool = False
    updated_at_s: float = 0.0
    updated_by: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.mode, TrustMode):
            object.__setattr__(self, "mode", TrustMode(str(self.mode)))
        normalized_ops = tuple(sorted({str(op).strip() for op in self.allowlisted_ops if str(op).strip()}))
        for op in normalized_ops:
            if op not in CLOSED_NODE_ADMIN_OPS:
                raise EscalationError(
                    f"allowlisted op {op!r} is not in closed node-admin vocabulary: "
                    f"{sorted(CLOSED_NODE_ADMIN_OPS)}"
                )
        object.__setattr__(self, "allowlisted_ops", normalized_ops)
        if self.mode == TrustMode.ROOT_YOLO and not self.yolo_acknowledged:
            raise EscalationError(
                "TrustMode.ROOT_YOLO is a critical red setting and requires "
                "yolo_acknowledged=True (explicit acknowledgment)."
            )

    def ui_badge(self) -> TrustBadge:
        """Return explicit UI badge metadata (ROOT_YOLO is a red danger setting)."""
        if self.mode == TrustMode.SURFACE_ONLY:
            return TrustBadge(
                level="NEUTRAL",
                label="Surface Only",
                is_red_setting=False,
                warning="",
            )
        if self.mode == TrustMode.ALLOWLISTED_OPS:
            return TrustBadge(
                level="INFO",
                label="Allowlisted Ops",
                is_red_setting=False,
                warning=f"Auto-authorizes only: {', '.join(self.allowlisted_ops) or '(none)'}.",
            )
        if self.mode == TrustMode.SIGNED_AUTO:
            return TrustBadge(
                level="AMBER",
                label="Signed Auto (Closed Ops)",
                is_red_setting=False,
                warning="Auto-authorizes all closed-vocabulary signed node-admin ops.",
            )
        return TrustBadge(
            level="RED_DANGER",
            label="ROOT YOLO",
            is_red_setting=True,
            warning=(
                "DANGER: Standing ROOT YOLO mode auto-authorizes ALL root escalations "
                "(including raw_shell) without surfacing first. All actions remain audited."
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "allowlisted_ops": list(self.allowlisted_ops),
            "yolo_acknowledged": self.yolo_acknowledged,
            "updated_at_s": self.updated_at_s,
            "updated_by": self.updated_by,
            "badge": asdict(self.ui_badge()),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TrustPolicy":
        return cls(
            mode=TrustMode(str(data.get("mode", TrustMode.SURFACE_ONLY.value))),
            allowlisted_ops=tuple(data.get("allowlisted_ops", ())),
            yolo_acknowledged=bool(data.get("yolo_acknowledged", False)),
            updated_at_s=float(data.get("updated_at_s", 0.0)),
            updated_by=str(data.get("updated_by", "default")),
        )


@dataclass(frozen=True)
class PermissionFailureSignal:
    """Result of scanning a failed command's exit code and stderr for privilege errors."""

    detected: bool
    matched_rule: str = ""
    excerpt: str = ""


def detect_permission_failure(exit_code: int, stderr: str) -> PermissionFailureSignal:
    """Deterministically detect OS/privilege permission failures from command output.

    Returns ``detected=False`` whenever ``exit_code == 0`` or no known
    privilege-denial signature appears in ``stderr``.
    """
    if exit_code == 0 or not stderr:
        return PermissionFailureSignal(detected=False)
    for rule_name, pattern in _PERMISSION_PATTERNS:
        m = pattern.search(stderr)
        if m:
            start = max(0, m.start() - 40)
            end = min(len(stderr), m.end() + 80)
            excerpt = stderr[start:end].replace("\n", " ").strip()
            return PermissionFailureSignal(
                detected=True,
                matched_rule=rule_name,
                excerpt=excerpt,
            )
    return PermissionFailureSignal(detected=False)


def _check_no_secret_keys(obj: Any, path: str = "") -> None:
    """Reject payload dicts containing credential/secret-like keys."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_s = str(k)
            full_path = f"{path}.{key_s}" if path else key_s
            if _FORBIDDEN_SECRET_KEY_RE.search(key_s):
                raise EscalationError(
                    f"Forbidden secret-like key in root-need payload: {full_path!r}"
                )
            _check_no_secret_keys(v, full_path)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_no_secret_keys(item, f"{path}[{idx}]")


@dataclass
class RootNeedRequest:
    """Structured root-privilege request emitted by an unprivileged fleet job."""

    request_id: str
    job_id: str
    node_id: str
    op_kind: str
    reason: str
    evidence: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    created_at_s: float = 0.0
    status: NeedStatus = NeedStatus.SURFACED
    status_reason: str = ""
    resolved_by: str = ""
    resolved_at_s: float | None = None
    bundle_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "job_id": self.job_id,
            "node_id": self.node_id,
            "op_kind": self.op_kind,
            "reason": self.reason,
            "evidence": self.evidence,
            "payload": self.payload,
            "created_at_s": self.created_at_s,
            "status": self.status.value,
            "status_reason": self.status_reason,
            "resolved_by": self.resolved_by,
            "resolved_at_s": self.resolved_at_s,
            "bundle_id": self.bundle_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RootNeedRequest":
        return cls(
            request_id=str(data["request_id"]),
            job_id=str(data["job_id"]),
            node_id=str(data["node_id"]),
            op_kind=str(data["op_kind"]),
            reason=str(data["reason"]),
            evidence=str(data.get("evidence", "")),
            payload=dict(data.get("payload", {})),
            created_at_s=float(data.get("created_at_s", 0.0)),
            status=NeedStatus(str(data.get("status", NeedStatus.SURFACED.value))),
            status_reason=str(data.get("status_reason", "")),
            resolved_by=str(data.get("resolved_by", "")),
            resolved_at_s=(
                float(data["resolved_at_s"])
                if data.get("resolved_at_s") is not None
                else None
            ),
            bundle_id=str(data.get("bundle_id", "")),
        )


@dataclass(frozen=True)
class EscalationDecision:
    """Immediate non-blocking outcome returned when a root need is submitted."""

    action: str  # "surfaced" | "auto_authorize_bundle" | "rejected_invalid"
    request: RootNeedRequest
    trust_mode: TrustMode
    red_warning: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "request": self.request.to_dict(),
            "trust_mode": self.trust_mode.value,
            "red_warning": self.red_warning,
            "detail": self.detail,
        }


def _atomic_write_json(path: Path, data: Mapping[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class RootEscalationStore:
    """Durable atomic-JSON store + append-only JSONL audit log for root escalations."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / "state.json"
        self.audit_path = self.state_dir / "audit.jsonl"

    def _load_raw(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {
                "policy": TrustPolicy().to_dict(),
                "requests": {},
            }
        with self.state_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise EscalationError(f"Corrupted root escalation state at {self.state_path}")
        raw.setdefault("policy", TrustPolicy().to_dict())
        raw.setdefault("requests", {})
        return raw

    def _save_raw(self, raw: Mapping[str, Any]) -> None:
        _atomic_write_json(self.state_path, raw, mode=0o600)

    def append_audit(self, event: str, details: Mapping[str, Any], *, now_s: float | None = None) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "ts_s": time.time() if now_s is None else float(now_s),
            "event": event,
            **dict(details),
        }
        line = json.dumps(record, sort_keys=True) + "\n"
        fd = os.open(str(self.audit_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def read_audit(self) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        entries: list[dict[str, Any]] = []
        with self.audit_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    entries.append(json.loads(s))
        return entries

    def get_policy(self) -> TrustPolicy:
        raw = self._load_raw()
        return TrustPolicy.from_dict(raw["policy"])

    def set_policy(self, policy: TrustPolicy, *, now_s: float | None = None) -> TrustPolicy:
        ts = time.time() if now_s is None else float(now_s)
        stamped = TrustPolicy(
            mode=policy.mode,
            allowlisted_ops=policy.allowlisted_ops,
            yolo_acknowledged=policy.yolo_acknowledged,
            updated_at_s=ts,
            updated_by=policy.updated_by,
        )
        raw = self._load_raw()
        raw["policy"] = stamped.to_dict()
        self._save_raw(raw)
        self.append_audit(
            "policy_updated",
            {
                "mode": stamped.mode.value,
                "allowlisted_ops": list(stamped.allowlisted_ops),
                "yolo_acknowledged": stamped.yolo_acknowledged,
                "is_red_setting": stamped.ui_badge().is_red_setting,
                "updated_by": stamped.updated_by,
            },
            now_s=ts,
        )
        return stamped

    def save_request(self, req: RootNeedRequest) -> None:
        raw = self._load_raw()
        raw["requests"][req.request_id] = req.to_dict()
        self._save_raw(raw)

    def get_request(self, request_id: str) -> RootNeedRequest:
        raw = self._load_raw()
        if request_id not in raw["requests"]:
            raise EscalationError(f"Unknown root-need request_id: {request_id!r}")
        return RootNeedRequest.from_dict(raw["requests"][request_id])

    def list_requests(self, *, status: NeedStatus | None = None) -> list[RootNeedRequest]:
        raw = self._load_raw()
        items = [RootNeedRequest.from_dict(v) for v in raw["requests"].values()]
        if status is not None:
            items = [item for item in items if item.status == status]
        items.sort(key=lambda r: (r.created_at_s, r.request_id))
        return items


class RootEscalationRouter:
    """Evaluates fleet root-privilege needs against the standing user TrustPolicy.

    Surfacing is strictly non-blocking (never a modal gate): every call to
    :meth:`submit_need` persists the request, appends an audit record, and
    returns an immediate :class:`EscalationDecision`.
    """

    def __init__(self, store: RootEscalationStore) -> None:
        self.store = store

    def get_policy(self) -> TrustPolicy:
        return self.store.get_policy()

    def set_trust_mode(
        self,
        mode: TrustMode | str,
        *,
        allowlisted_ops: Sequence[str] = (),
        acknowledge_red_warning: bool = False,
        updated_by: str = "user",
        now_s: float | None = None,
    ) -> TrustPolicy:
        resolved_mode = mode if isinstance(mode, TrustMode) else TrustMode(str(mode))
        policy = TrustPolicy(
            mode=resolved_mode,
            allowlisted_ops=tuple(allowlisted_ops),
            yolo_acknowledged=bool(acknowledge_red_warning),
            updated_by=updated_by,
        )
        return self.store.set_policy(policy, now_s=now_s)

    def submit_need(
        self,
        *,
        job_id: str,
        node_id: str,
        op_kind: str,
        reason: str,
        evidence: str = "",
        payload: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        now_s: float | None = None,
    ) -> EscalationDecision:
        ts = time.time() if now_s is None else float(now_s)
        req_id = request_id or f"rootneed-{uuid.uuid4().hex[:12]}"
        job_s = str(job_id).strip()
        node_s = str(node_id).strip()
        op_s = str(op_kind).strip()
        reason_s = str(reason).strip()
        payload_dict = dict(payload or {})

        if not job_s or not node_s or not reason_s:
            raise EscalationError("job_id, node_id, and reason must be non-empty.")
        if not _OP_KIND_RE.match(op_s):
            raise EscalationError(
                f"Invalid op_kind {op_s!r}: must match {_OP_KIND_RE.pattern}."
            )
        _check_no_secret_keys(payload_dict)

        policy = self.store.get_policy()
        red_warning = False

        if policy.mode == TrustMode.SURFACE_ONLY:
            status = NeedStatus.SURFACED
            action = "surfaced"
            detail = "Standing mode is surface_only; queued in user inbox (non-blocking)."
        elif policy.mode == TrustMode.ALLOWLISTED_OPS:
            if op_s in policy.allowlisted_ops:
                status = NeedStatus.AUTO_AUTHORIZED
                action = "auto_authorize_bundle"
                detail = f"op_kind={op_s!r} matched standing allowlisted_ops policy."
            else:
                status = NeedStatus.SURFACED
                action = "surfaced"
                detail = (
                    f"op_kind={op_s!r} not in allowlisted_ops "
                    f"{list(policy.allowlisted_ops)}; queued in user inbox."
                )
        elif policy.mode == TrustMode.SIGNED_AUTO:
            if op_s in CLOSED_NODE_ADMIN_OPS:
                status = NeedStatus.AUTO_AUTHORIZED
                action = "auto_authorize_bundle"
                detail = f"op_kind={op_s!r} in closed node-admin vocabulary under signed_auto."
            else:
                status = NeedStatus.SURFACED
                action = "surfaced"
                detail = (
                    f"op_kind={op_s!r} is outside closed node-admin vocabulary; "
                    "signed_auto will not auto-authorize unrestricted ops — queued in user inbox."
                )
        else:  # TrustMode.ROOT_YOLO
            status = NeedStatus.AUTO_AUTHORIZED
            action = "auto_authorize_bundle"
            red_warning = True
            detail = (
                f"ROOT_YOLO standing mode auto-authorized op_kind={op_s!r} "
                "(red danger setting active; audited)."
            )

        req = RootNeedRequest(
            request_id=req_id,
            job_id=job_s,
            node_id=node_s,
            op_kind=op_s,
            reason=reason_s,
            evidence=str(evidence),
            payload=payload_dict,
            created_at_s=ts,
            status=status,
            status_reason=detail,
            resolved_by=(f"policy:{policy.mode.value}" if action == "auto_authorize_bundle" else ""),
            resolved_at_s=(ts if action == "auto_authorize_bundle" else None),
        )
        self.store.save_request(req)
        self.store.append_audit(
            "need_submitted",
            {
                "request_id": req.request_id,
                "job_id": req.job_id,
                "node_id": req.node_id,
                "op_kind": req.op_kind,
                "action": action,
                "status": req.status.value,
                "trust_mode": policy.mode.value,
                "red_warning": red_warning,
            },
            now_s=ts,
        )
        return EscalationDecision(
            action=action,
            request=req,
            trust_mode=policy.mode,
            red_warning=red_warning,
            detail=detail,
        )

    def list_surfaced(self) -> list[RootNeedRequest]:
        """Return all root needs currently surfaced in the user inbox."""
        return self.store.list_requests(status=NeedStatus.SURFACED)

    def resolve_need(
        self,
        request_id: str,
        *,
        decision: str,
        actor: str = "user",
        note: str = "",
        now_s: float | None = None,
    ) -> RootNeedRequest:
        """Resolve a surfaced root need (``approve`` or ``dismiss``)."""
        ts = time.time() if now_s is None else float(now_s)
        req = self.store.get_request(request_id)
        if req.status != NeedStatus.SURFACED:
            raise EscalationError(
                f"Cannot resolve request {request_id!r} in status {req.status.value!r}; "
                "only 'surfaced' requests can be resolved."
            )
        dec = decision.strip().lower()
        if dec == "approve":
            req.status = NeedStatus.USER_APPROVED
            req.status_reason = note or "Approved via user inbox."
        elif dec == "dismiss":
            req.status = NeedStatus.USER_DISMISSED
            req.status_reason = note or "Dismissed via user inbox."
        else:
            raise EscalationError(f"Unsupported decision {decision!r}; expected 'approve' or 'dismiss'.")
        req.resolved_by = actor
        req.resolved_at_s = ts
        self.store.save_request(req)
        self.store.append_audit(
            "need_resolved",
            {
                "request_id": req.request_id,
                "decision": dec,
                "status": req.status.value,
                "actor": actor,
            },
            now_s=ts,
        )
        return req

    def mark_applied(
        self,
        request_id: str,
        *,
        bundle_id: str,
        now_s: float | None = None,
    ) -> RootNeedRequest:
        """Record that an authorized root need was fulfilled by a signed node-admin bundle."""
        ts = time.time() if now_s is None else float(now_s)
        bundle_s = str(bundle_id).strip()
        if not bundle_s:
            raise EscalationError("bundle_id must be non-empty.")
        req = self.store.get_request(request_id)
        if req.status not in (NeedStatus.AUTO_AUTHORIZED, NeedStatus.USER_APPROVED):
            raise EscalationError(
                f"Cannot mark request {request_id!r} applied from status {req.status.value!r}; "
                "must be 'auto_authorized' or 'user_approved'."
            )
        req.status = NeedStatus.APPLIED
        req.bundle_id = bundle_s
        req.status_reason = f"Applied via signed bundle {bundle_s}."
        self.store.save_request(req)
        self.store.append_audit(
            "need_applied",
            {
                "request_id": req.request_id,
                "bundle_id": bundle_s,
                "status": req.status.value,
            },
            now_s=ts,
        )
        return req


def run_demo() -> dict[str, Any]:
    """Run a self-contained in-tempdir demonstration across all four trust modes."""
    with tempfile.TemporaryDirectory(prefix="freetalon-root-esc-demo-") as td:
        store = RootEscalationStore(Path(td))
        router = RootEscalationRouter(store)

        d1 = router.submit_need(
            job_id="job-001",
            node_id="node-a",
            op_kind="ntp_config",
            reason="Fleet clock skew exceeds 500ms",
            payload={"servers": ["10.50.0.1"]},
        )
        router.set_trust_mode(TrustMode.ALLOWLISTED_OPS, allowlisted_ops=["ntp_config"])
        d2 = router.submit_need(
            job_id="job-002",
            node_id="node-b",
            op_kind="ntp_config",
            reason="Sync clock drop-in",
        )
        router.set_trust_mode(TrustMode.SIGNED_AUTO)
        d3 = router.submit_need(
            job_id="job-003",
            node_id="node-c",
            op_kind=RAW_SHELL_OP,
            reason="Ad-hoc kernel parameter probe",
        )
        router.set_trust_mode(TrustMode.ROOT_YOLO, acknowledge_red_warning=True)
        d4 = router.submit_need(
            job_id="job-004",
            node_id="node-d",
            op_kind=RAW_SHELL_OP,
            reason="Emergency diagnostic command",
        )
        return {
            "surface_only_action": d1.action,
            "allowlisted_action": d2.action,
            "signed_auto_raw_shell_action": d3.action,
            "root_yolo_action": d4.action,
            "root_yolo_red_warning": d4.red_warning,
            "inbox_count": len(router.list_surfaced()),
            "audit_events": len(store.read_audit()),
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.fleet.root_escalation",
        description="Application-layer root-need escalation inbox & trust policy CLI.",
    )
    parser.add_argument("--state-dir", default=".", help="Directory holding state.json and audit.jsonl")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("policy", help="Show current standing trust policy")

    p_set = sub.add_parser("set-mode", help="Update standing trust policy")
    p_set.add_argument("mode", choices=[m.value for m in TrustMode])
    p_set.add_argument("--allow-op", action="append", default=[], help="Allowlisted op (for allowlisted_ops)")
    p_set.add_argument("--acknowledge-red-warning", action="store_true", help="Required for root_yolo")
    p_set.add_argument("--actor", default="user")

    p_sub = sub.add_parser("submit", help="Submit a root-need escalation request")
    p_sub.add_argument("--job-id", required=True)
    p_sub.add_argument("--node-id", required=True)
    p_sub.add_argument("--op-kind", required=True)
    p_sub.add_argument("--reason", required=True)
    p_sub.add_argument("--evidence", default="")

    sub.add_parser("inbox", help="List currently surfaced root needs")

    p_res = sub.add_parser("resolve", help="Approve or dismiss a surfaced root need")
    p_res.add_argument("request_id")
    p_res.add_argument("decision", choices=["approve", "dismiss"])
    p_res.add_argument("--actor", default="user")
    p_res.add_argument("--note", default="")

    sub.add_parser("demo", help="Run a self-contained demonstration in a temp directory")

    args = parser.parse_args(argv)
    if args.cmd == "demo":
        out = run_demo()
        print(json.dumps(out, indent=2, sort_keys=True) if args.as_json else f"Demo OK: {out}")
        return 0

    router = RootEscalationRouter(RootEscalationStore(Path(args.state_dir)))
    if args.cmd == "policy":
        pol = router.get_policy().to_dict()
        print(json.dumps(pol, indent=2, sort_keys=True) if args.as_json else f"mode={pol['mode']} badge={pol['badge']['level']}")
        return 0
    if args.cmd == "set-mode":
        pol = router.set_trust_mode(
            args.mode,
            allowlisted_ops=args.allow_op,
            acknowledge_red_warning=args.acknowledge_red_warning,
            updated_by=args.actor,
        ).to_dict()
        print(json.dumps(pol, indent=2, sort_keys=True) if args.as_json else f"Updated mode={pol['mode']}")
        return 0
    if args.cmd == "submit":
        dec = router.submit_need(
            job_id=args.job_id,
            node_id=args.node_id,
            op_kind=args.op_kind,
            reason=args.reason,
            evidence=args.evidence,
        ).to_dict()
        print(json.dumps(dec, indent=2, sort_keys=True) if args.as_json else f"{dec['request']['request_id']}: {dec['action']}")
        return 0
    if args.cmd == "inbox":
        items = [r.to_dict() for r in router.list_surfaced()]
        print(json.dumps(items, indent=2, sort_keys=True) if args.as_json else f"surfaced={len(items)}")
        return 0
    if args.cmd == "resolve":
        req = router.resolve_need(
            args.request_id,
            decision=args.decision,
            actor=args.actor,
            note=args.note,
        ).to_dict()
        print(json.dumps(req, indent=2, sort_keys=True) if args.as_json else f"{req['request_id']}: {req['status']}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
