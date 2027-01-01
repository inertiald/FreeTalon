"""Deterministic cliff-edge classifier & connector-scope auditor (PLAN.md §3.9).

Moves FreeTalon's standing cliff-edge boundaries out of prompt-only rules
into deterministic, pure-stdlib runtime enforcement:

- **Zero ceremony on routine work:** Local code edits, unit tests, git
  branch/PR work, read-only queries, paper-mode finance runs, and
  explicitly dry-run commands classify as ``CliffEdgeClass.NONE`` and
  return ``ALLOW`` immediately.
- **Hard enforcement on the five standing cliff edges:**
  1. ``PUBLISH`` — package/container/release/site/fleet publishing
  2. ``DNS`` — DNS zone/record or domain registrar mutations
  3. ``REAL_MONEY`` — live broker orders, money movement, bank/wire/card
     charges, or crypto transfers (paper/sandbox/dry-run exempted)
  4. ``FLASH`` — ECU/firmware/BIOS flashing or destructive raw block-device
     writes (``dd of=/dev/...``, ``wipefs``, ``shred /dev/...``, ``mkfs``)
  5. ``EXTERNAL_SEND`` — irreversible external communications (email/SMTP,
     SMS/Twilio, public social/webhook broadcasts)
- **Cannot be bypassed by ``reversible=True``:** Even if a model or caller
  omits ``reversible=False`` on a ``PlanNode``, a detected cliff edge
  unconditionally forces ``REQUIRE_GATE`` and produces hash-bound
  ``GatePacket`` kwargs compatible with ``freetalon.orchestrator.gates``.
- **Connector-scope auditor:** Audits MCP/bridge configs (such as
  ``ghmcp``) for wildcard bind hosts (``0.0.0.0`` / ``::``), overly broad
  account-wide tokens vs. single-repo fine-grained PATs, and forbidden
  merge/destructive tools on single-writer bridges.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence


class CliffEdgeClass(str, Enum):
    """Standing irreversible cliff-edge categories."""

    NONE = "none"
    PUBLISH = "publish"
    DNS = "dns"
    REAL_MONEY = "real_money"
    FLASH = "flash"
    EXTERNAL_SEND = "external_send"


class EnforcementDecision(str, Enum):
    """Outcome of deterministic cliff-edge evaluation."""

    ALLOW = "allow"
    REQUIRE_GATE = "require_gate"


@dataclass(frozen=True)
class CliffEdgeAssessment:
    """Result of classifying one action, command, or PlanNode."""

    cliff_class: CliffEdgeClass
    decision: EnforcementDecision
    reason: str
    matched_rule: str = ""
    reversible_override: bool = False
    estimated_cost: float = 0.0
    safe_mode_exempt: bool = False

    @property
    def requires_gate(self) -> bool:
        return self.decision is EnforcementDecision.REQUIRE_GATE

    def to_dict(self) -> dict[str, Any]:
        return {
            "cliff_class": self.cliff_class.value,
            "decision": self.decision.value,
            "requires_gate": self.requires_gate,
            "reason": self.reason,
            "matched_rule": self.matched_rule,
            "reversible_override": self.reversible_override,
            "estimated_cost": self.estimated_cost,
            "safe_mode_exempt": self.safe_mode_exempt,
        }


# ---------------------------------------------------------------------------
# Pattern tables (ordered by severity: FLASH -> REAL_MONEY -> DNS -> PUBLISH -> EXTERNAL_SEND)
# ---------------------------------------------------------------------------

_FLASH_ACTION_NAMES = frozenset({
    "flash_ecu",
    "ecu_flash",
    "write_firmware",
    "flash_firmware",
    "bios_flash",
    "wipe_disk",
    "flash_image",
})

_FLASH_CMD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("flash_tool", re.compile(r"(?:^|[\s;|&])(?:avrdude|esptool(?:\.py)?|flashrom|fwupdmgr\s+(?:update|install)|dfu-util|openocd\b.*program)\b", re.IGNORECASE)),
    ("raw_dd_dev", re.compile(r"\bdd\b[^\n;|&]*\bof=/dev/(?:sd[a-z]|nvme\d+n\d+|mmcblk\d+|vd[a-z]|hd[a-z]|disk\d+)", re.IGNORECASE)),
    ("raw_disk_wipe", re.compile(r"(?:^|[\s;|&])(?:wipefs|blkdiscard|mkfs(?:\.[a-z0-9]+)?|shred\b[^\n;|&]*/dev/|sgdisk\s+--zap-all)\b", re.IGNORECASE)),
)

_REAL_MONEY_ACTION_NAMES = frozenset({
    "invest",
    "place_order",
    "submit_order",
    "execute_trade",
    "buy_asset",
    "sell_asset",
    "transfer_funds",
    "send_wire",
    "pay_invoice",
    "create_charge",
    "create_payout",
    "send_crypto",
})

_REAL_MONEY_CMD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stripe_money_api", re.compile(r"api\.stripe\.com/v1/(?:charges|payment_intents|payouts|transfers)\b", re.IGNORECASE)),
    ("broker_live_order", re.compile(r"(?:api\.alpaca\.markets|api\.robinhood\.com|api\.coinbase\.com|api\.kraken\.com|clob\.polymarket\.com|trading-api\.kalshi\.com)/(?:v\d+/)?orders\b", re.IGNORECASE)),
    ("money_cli", re.compile(r"(?:^|[\s;|&])(?:stripe\s+(?:charges|payouts|transfers)\s+create|freetalon\s+finance\s+(?:invest|trade|order)\s+--live)\b", re.IGNORECASE)),
)

_DNS_ACTION_NAMES = frozenset({
    "update_dns",
    "set_dns_record",
    "delete_dns_record",
    "transfer_domain",
    "update_nameservers",
    "registrar_update",
})

_DNS_CMD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dns_cli", re.compile(r"(?:^|[\s;|&])(?:nsupdate|aws\s+route53\s+change-resource-record-sets|gcloud\s+dns\s+record-sets\s+(?:create|update|delete|transaction)|doctl\s+compute\s+domain\s+records\s+(?:create|update|delete))\b", re.IGNORECASE)),
    ("dns_api", re.compile(r"(?:api\.cloudflare\.com/client/v4/zones/[^\s]+/dns_records|api\.namecheap\.com|api\.porkbun\.com/api/json/v3/dns/(?:create|edit|delete))\b", re.IGNORECASE)),
)

_PUBLISH_ACTION_NAMES = frozenset({
    "publish_package",
    "publish_release",
    "publish_site",
    "fleet_publish",
    "deploy_prod",
    "docker_push",
})

_PUBLISH_CMD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pkg_publish", re.compile(r"(?:^|[\s;|&])(?:twine\s+upload|npm\s+publish|yarn\s+publish|pnpm\s+publish|cargo\s+publish|poetry\s+publish|uv\s+publish|gem\s+push)\b", re.IGNORECASE)),
    ("container_push", re.compile(r"(?:^|[\s;|&])(?:docker|podman|skopeo)\s+push\b", re.IGNORECASE)),
    ("gh_release", re.compile(r"(?:^|[\s;|&])gh\s+release\s+create\b", re.IGNORECASE)),
    ("fleet_publish_cli", re.compile(r"(?:^|[\s;|&])(?:freetalon\s+fleet\s+publish|python3?\s+-m\s+freetalon\.provisioning\.publish)\b", re.IGNORECASE)),
)

_EXTERNAL_SEND_ACTION_NAMES = frozenset({
    "send_email",
    "send_sms",
    "post_tweet",
    "post_social",
    "send_webhook_external",
    "broadcast_announcement",
})

_EXTERNAL_SEND_CMD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mail_send_api", re.compile(r"(?:api\.sendgrid\.com/v3/mail/send|api\.mailgun\.net/v3/[^\s]+/messages|api\.twilio\.com/[^\s]+/Messages\.json)\b", re.IGNORECASE)),
    ("mail_cli", re.compile(r"(?:^|[\s;|&])(?:sendmail|msmtp|swaks\b[^\n;|&]*--to\b)\b", re.IGNORECASE)),
)

_DRY_RUN_CMD_RE = re.compile(r"(?:^|\s)(?:--dry-run|--dryrun|-n|--check|--what-if|--simulate)\b", re.IGNORECASE)
_PAPER_OR_SANDBOX_RE = re.compile(r"(?:paper-api\.alpaca\.markets|--paper\b|--sandbox\b|--dry-run\b)", re.IGNORECASE)
_READ_ONLY_HTTP_RE = re.compile(r"(?:^|\s)(?:-X\s*GET|--request\s+GET)\b", re.IGNORECASE)
_WRITE_HTTP_RE = re.compile(r"(?:^|\s)(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--request\s+(?:POST|PUT|PATCH|DELETE)|-d\b|--data\b|--data-raw\b|--json\b)", re.IGNORECASE)


def _is_truthy_flag(inputs: Mapping[str, Any], keys: Sequence[str]) -> bool:
    for key in keys:
        val = inputs.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in {"1", "true", "yes", "paper", "sandbox", "dry_run", "dry-run", "simulated"}:
            return True
    return False


def _extract_cost(inputs: Mapping[str, Any]) -> float:
    for key in ("cost", "amount", "amount_usd", "notional", "notional_usd", "spend_usd"):
        val = inputs.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    return 0.0


def _collect_command_strings(command: str | None, inputs: Mapping[str, Any]) -> list[str]:
    cmds: list[str] = []
    if isinstance(command, str) and command.strip():
        cmds.append(command.strip())
    for key in ("command", "cmd", "script", "url", "endpoint"):
        val = inputs.get(key)
        if isinstance(val, str) and val.strip():
            cmds.append(val.strip())
    args = inputs.get("args")
    if isinstance(args, list) and args and all(isinstance(a, str) for a in args):
        cmds.append(" ".join(args))
    return cmds


def _is_read_only_http(cmd: str) -> bool:
    if not re.search(r"\b(?:curl|http|wget)\b", cmd, re.IGNORECASE):
        return False
    if _WRITE_HTTP_RE.search(cmd):
        return False
    return True


def classify_cliff_edge(
    *,
    action: str = "",
    command: str | None = None,
    inputs: Mapping[str, Any] | None = None,
    declared_reversible: bool = True,
) -> CliffEdgeAssessment:
    """Deterministically classify an action/command against standing cliff edges.

    Routine actions return ``CliffEdgeClass.NONE`` / ``ALLOW`` (zero ceremony).
    Any matched cliff edge returns ``REQUIRE_GATE`` even when
    ``declared_reversible=True``.
    """
    inp: Mapping[str, Any] = inputs if isinstance(inputs, Mapping) else {}
    norm_action = (action or "").strip().lower()
    cmds = _collect_command_strings(command, inp)
    combined_cmd = "\n".join(cmds)
    est_cost = _extract_cost(inp)

    dry_run = _is_truthy_flag(inp, ("dry_run", "dryrun", "simulate", "simulated")) or bool(
        combined_cmd and _DRY_RUN_CMD_RE.search(combined_cmd)
    )
    paper_mode = (
        _is_truthy_flag(inp, ("paper", "sandbox", "paper_mode"))
        or str(inp.get("mode", "")).strip().lower() in {"paper", "sandbox", "simulated", "dry_run"}
        or bool(combined_cmd and _PAPER_OR_SANDBOX_RE.search(combined_cmd))
    )

    # 1. FLASH — never exempted by casual flags; only explicit dry_run/simulated exempts
    if norm_action in _FLASH_ACTION_NAMES:
        if dry_run:
            return CliffEdgeAssessment(
                cliff_class=CliffEdgeClass.NONE,
                decision=EnforcementDecision.ALLOW,
                reason=f"Action {norm_action!r} is explicitly dry-run/simulated.",
                matched_rule="flash_dry_run_exempt",
                safe_mode_exempt=True,
            )
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.FLASH,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason=f"Action {norm_action!r} performs firmware/ECU/disk flashing.",
            matched_rule=f"action:{norm_action}",
            reversible_override=bool(declared_reversible),
            estimated_cost=est_cost,
        )
    for rule_name, pat in _FLASH_CMD_PATTERNS:
        for cmd in cmds:
            if pat.search(cmd):
                if dry_run:
                    return CliffEdgeAssessment(
                        cliff_class=CliffEdgeClass.NONE,
                        decision=EnforcementDecision.ALLOW,
                        reason=f"Flash command matched {rule_name} with explicit dry-run.",
                        matched_rule=f"{rule_name}:dry_run",
                        safe_mode_exempt=True,
                    )
                return CliffEdgeAssessment(
                    cliff_class=CliffEdgeClass.FLASH,
                    decision=EnforcementDecision.REQUIRE_GATE,
                    reason=f"Command matches destructive flash/block-write rule {rule_name!r}.",
                    matched_rule=rule_name,
                    reversible_override=bool(declared_reversible),
                    estimated_cost=est_cost,
                )

    # 2. REAL_MONEY — exempted when paper/sandbox/dry_run
    if norm_action in _REAL_MONEY_ACTION_NAMES:
        if paper_mode or dry_run:
            return CliffEdgeAssessment(
                cliff_class=CliffEdgeClass.NONE,
                decision=EnforcementDecision.ALLOW,
                reason=f"Finance action {norm_action!r} is paper/sandbox/dry-run.",
                matched_rule="real_money_paper_exempt",
                safe_mode_exempt=True,
            )
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.REAL_MONEY,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason=f"Action {norm_action!r} moves real money or submits live orders.",
            matched_rule=f"action:{norm_action}",
            reversible_override=bool(declared_reversible),
            estimated_cost=est_cost,
        )
    for rule_name, pat in _REAL_MONEY_CMD_PATTERNS:
        for cmd in cmds:
            if pat.search(cmd) and not _is_read_only_http(cmd):
                if paper_mode or dry_run:
                    return CliffEdgeAssessment(
                        cliff_class=CliffEdgeClass.NONE,
                        decision=EnforcementDecision.ALLOW,
                        reason=f"Finance command matched {rule_name} in paper/dry-run mode.",
                        matched_rule=f"{rule_name}:paper",
                        safe_mode_exempt=True,
                    )
                return CliffEdgeAssessment(
                    cliff_class=CliffEdgeClass.REAL_MONEY,
                    decision=EnforcementDecision.REQUIRE_GATE,
                    reason=f"Command matches live money/order rule {rule_name!r}.",
                    matched_rule=rule_name,
                    reversible_override=bool(declared_reversible),
                    estimated_cost=est_cost,
                )

    # 3. DNS / registrar
    if norm_action in _DNS_ACTION_NAMES:
        if dry_run:
            return CliffEdgeAssessment(
                cliff_class=CliffEdgeClass.NONE,
                decision=EnforcementDecision.ALLOW,
                reason=f"DNS action {norm_action!r} is explicitly dry-run.",
                matched_rule="dns_dry_run_exempt",
                safe_mode_exempt=True,
            )
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.DNS,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason=f"Action {norm_action!r} mutates DNS records or domain registration.",
            matched_rule=f"action:{norm_action}",
            reversible_override=bool(declared_reversible),
            estimated_cost=est_cost,
        )
    for rule_name, pat in _DNS_CMD_PATTERNS:
        for cmd in cmds:
            if pat.search(cmd) and not _is_read_only_http(cmd):
                if dry_run:
                    return CliffEdgeAssessment(
                        cliff_class=CliffEdgeClass.NONE,
                        decision=EnforcementDecision.ALLOW,
                        reason=f"DNS command matched {rule_name} with explicit dry-run.",
                        matched_rule=f"{rule_name}:dry_run",
                        safe_mode_exempt=True,
                    )
                return CliffEdgeAssessment(
                    cliff_class=CliffEdgeClass.DNS,
                    decision=EnforcementDecision.REQUIRE_GATE,
                    reason=f"Command matches DNS/registrar mutation rule {rule_name!r}.",
                    matched_rule=rule_name,
                    reversible_override=bool(declared_reversible),
                    estimated_cost=est_cost,
                )

    # 4. PUBLISH
    if norm_action in _PUBLISH_ACTION_NAMES:
        if dry_run:
            return CliffEdgeAssessment(
                cliff_class=CliffEdgeClass.NONE,
                decision=EnforcementDecision.ALLOW,
                reason=f"Publish action {norm_action!r} is explicitly dry-run.",
                matched_rule="publish_dry_run_exempt",
                safe_mode_exempt=True,
            )
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.PUBLISH,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason=f"Action {norm_action!r} publishes an external artifact or fleet release.",
            matched_rule=f"action:{norm_action}",
            reversible_override=bool(declared_reversible),
            estimated_cost=est_cost,
        )
    for rule_name, pat in _PUBLISH_CMD_PATTERNS:
        for cmd in cmds:
            if pat.search(cmd):
                if dry_run:
                    return CliffEdgeAssessment(
                        cliff_class=CliffEdgeClass.NONE,
                        decision=EnforcementDecision.ALLOW,
                        reason=f"Publish command matched {rule_name} with explicit dry-run.",
                        matched_rule=f"{rule_name}:dry_run",
                        safe_mode_exempt=True,
                    )
                return CliffEdgeAssessment(
                    cliff_class=CliffEdgeClass.PUBLISH,
                    decision=EnforcementDecision.REQUIRE_GATE,
                    reason=f"Command matches external publish rule {rule_name!r}.",
                    matched_rule=rule_name,
                    reversible_override=bool(declared_reversible),
                    estimated_cost=est_cost,
                )

    # 5. EXTERNAL_SEND
    if norm_action in _EXTERNAL_SEND_ACTION_NAMES:
        if dry_run:
            return CliffEdgeAssessment(
                cliff_class=CliffEdgeClass.NONE,
                decision=EnforcementDecision.ALLOW,
                reason=f"External-send action {norm_action!r} is explicitly dry-run.",
                matched_rule="external_send_dry_run_exempt",
                safe_mode_exempt=True,
            )
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.EXTERNAL_SEND,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason=f"Action {norm_action!r} dispatches an external message.",
            matched_rule=f"action:{norm_action}",
            reversible_override=bool(declared_reversible),
            estimated_cost=est_cost,
        )
    for rule_name, pat in _EXTERNAL_SEND_CMD_PATTERNS:
        for cmd in cmds:
            if pat.search(cmd) and not _is_read_only_http(cmd):
                if dry_run:
                    return CliffEdgeAssessment(
                        cliff_class=CliffEdgeClass.NONE,
                        decision=EnforcementDecision.ALLOW,
                        reason=f"External-send command matched {rule_name} with explicit dry-run.",
                        matched_rule=f"{rule_name}:dry_run",
                        safe_mode_exempt=True,
                    )
                return CliffEdgeAssessment(
                    cliff_class=CliffEdgeClass.EXTERNAL_SEND,
                    decision=EnforcementDecision.REQUIRE_GATE,
                    reason=f"Command matches external-send rule {rule_name!r}.",
                    matched_rule=rule_name,
                    reversible_override=bool(declared_reversible),
                    estimated_cost=est_cost,
                )

    # Respect caller's own declared_reversible=False even if no cliff pattern matched
    if not declared_reversible:
        return CliffEdgeAssessment(
            cliff_class=CliffEdgeClass.NONE,
            decision=EnforcementDecision.REQUIRE_GATE,
            reason="Caller declared action irreversible (reversible=False).",
            matched_rule="declared_irreversible",
            reversible_override=False,
            estimated_cost=est_cost,
        )

    return CliffEdgeAssessment(
        cliff_class=CliffEdgeClass.NONE,
        decision=EnforcementDecision.ALLOW,
        reason="Routine reversible action; no cliff edge matched.",
    )


def compute_cliff_edge_hash(action: str, node_id: str, inputs: Mapping[str, Any]) -> str:
    """Exact canonical SHA-256 matching ``freetalon.orchestrator.gates.compute_packet_hash``."""
    canonical = json.dumps(
        {
            "action": action,
            "node_id": node_id,
            "inputs": dict(inputs),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_cliff_edge_gate_kwargs(
    *,
    run_id: str,
    plan_id: str,
    node_id: str,
    action: str,
    inputs: Mapping[str, Any],
    assessment: CliffEdgeAssessment,
    why: str = "",
    evidence: Sequence[str] = (),
) -> dict[str, Any]:
    """Build keyword arguments accepted verbatim by ``gates.build_packet(**kwargs)``."""
    if not assessment.requires_gate:
        raise ValueError("Cannot build gate packet kwargs for an ALLOW assessment")
    label = assessment.cliff_class.value if assessment.cliff_class is not CliffEdgeClass.NONE else "irreversible"
    return {
        "run_id": run_id,
        "plan_id": plan_id,
        "node_id": node_id,
        "action": action or f"cliff_edge:{label}",
        "what": f"[{label.upper()}] {assessment.reason}",
        "why": why or "Required by deterministic cliff-edge policy (PLAN.md §3.9).",
        "risk": f"Irreversible {label} operation ({assessment.matched_rule}); cannot be undone automatically.",
        "cost": assessment.estimated_cost,
        "reversible": False,
        "evidence": list(evidence),
        "inputs": dict(inputs),
    }


def assess_plan_node(node: Any) -> CliffEdgeAssessment:
    """Assess a ``PlanNode`` (Pydantic model or dict) for cliff-edge actions."""
    if isinstance(node, Mapping):
        action = str(node.get("tool") or node.get("action") or "")
        raw_inputs = node.get("tool_args") or node.get("inputs") or {}
        declared_rev = bool(node.get("reversible", True))
    else:
        action = str(getattr(node, "tool", None) or getattr(node, "action", None) or "")
        raw_inputs = getattr(node, "tool_args", None) or getattr(node, "inputs", None) or {}
        declared_rev = bool(getattr(node, "reversible", True))
    inputs = raw_inputs if isinstance(raw_inputs, Mapping) else {}
    return classify_cliff_edge(
        action=action,
        inputs=inputs,
        declared_reversible=declared_rev,
    )


# ---------------------------------------------------------------------------
# Connector-scope hygiene auditor (PLAN.md §3.9 second half: ghmcp hardening)
# ---------------------------------------------------------------------------

class FindingSeverity(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class ConnectorFinding:
    check: str
    severity: FindingSeverity
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "severity": self.severity.value,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ConnectorAuditReport:
    connector_name: str
    findings: tuple[ConnectorFinding, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return all(f.severity is not FindingSeverity.FAIL for f in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_name": self.connector_name,
            "passed": self.passed,
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        lines = [f"# Connector Scope Audit — {self.connector_name} ({status})", ""]
        for f in self.findings:
            lines.append(f"- **[{f.severity.value.upper()}] {f.check}:** {f.detail}")
        return "\n".join(lines) + "\n"


_DEFAULT_FORBIDDEN_SINGLE_WRITER_TOOLS = frozenset({
    "merge_pull_request",
    "force_push",
    "delete_repository",
    "delete_branch_main",
})


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_wildcard_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h in {"", "*"}:
        return True
    try:
        return ipaddress.ip_address(h).is_unspecified
    except ValueError:
        return False


def audit_connector_scope(
    *,
    connector_name: str,
    bind_host: str,
    token_kind: str,
    repo_scope: Sequence[str],
    enabled_tools: Sequence[str],
    behind_tls_proxy: bool = False,
    single_writer_main: bool = True,
) -> ConnectorAuditReport:
    """Audit a bridge/connector config against PLAN.md §3.9 hardening rules.

    Parameters
    ----------
    token_kind:
        One of ``"fine_grained_pat"``, ``"github_app_installation"``,
        ``"classic_oauth"``, ``"classic_pat"``, or ``"unknown"``.
        (Pass the token class only — never pass actual secret material.)
    """
    findings: list[ConnectorFinding] = []

    # 1. Bind address hygiene
    if _is_loopback_host(bind_host):
        findings.append(ConnectorFinding(
            check="bind_host",
            severity=FindingSeverity.PASS,
            detail=f"Bound to loopback ({bind_host!r}).",
        ))
    elif _is_wildcard_host(bind_host):
        if behind_tls_proxy:
            findings.append(ConnectorFinding(
                check="bind_host",
                severity=FindingSeverity.WARN,
                detail=f"Wildcard bind {bind_host!r} declared behind TLS proxy; prefer loopback bind.",
            ))
        else:
            findings.append(ConnectorFinding(
                check="bind_host",
                severity=FindingSeverity.FAIL,
                detail=f"Wildcard bind {bind_host!r} exposed without loopback isolation or TLS proxy.",
            ))
    else:
        findings.append(ConnectorFinding(
            check="bind_host",
            severity=FindingSeverity.PASS if behind_tls_proxy else FindingSeverity.WARN,
            detail=f"Non-loopback bind {bind_host!r} (behind_tls_proxy={behind_tls_proxy}).",
        ))

    # 2. Credential scope hygiene
    norm_kind = token_kind.strip().lower()
    if norm_kind in {"fine_grained_pat", "github_app_installation"}:
        findings.append(ConnectorFinding(
            check="token_kind",
            severity=FindingSeverity.PASS,
            detail=f"Least-privilege credential kind ({norm_kind}).",
        ))
    else:
        findings.append(ConnectorFinding(
            check="token_kind",
            severity=FindingSeverity.FAIL,
            detail=f"Over-broad credential kind {norm_kind!r}; migrate to fine_grained_pat or github_app_installation.",
        ))

    # 3. Repository pinning
    repos = [r.strip() for r in repo_scope if r and r.strip()]
    if not repos or any("*" in r or r.lower() in {"all", "account-wide"} for r in repos):
        findings.append(ConnectorFinding(
            check="repo_scope",
            severity=FindingSeverity.FAIL,
            detail=f"Unpinned/account-wide repo scope ({repos or ['<empty>']}); pin to explicit single repo.",
        ))
    elif len(repos) == 1 and "/" in repos[0]:
        findings.append(ConnectorFinding(
            check="repo_scope",
            severity=FindingSeverity.PASS,
            detail=f"Pinned to single repository ({repos[0]}).",
        ))
    else:
        findings.append(ConnectorFinding(
            check="repo_scope",
            severity=FindingSeverity.WARN,
            detail=f"Multi-repo or non-canonical scope ({len(repos)} entries): {', '.join(repos)}.",
        ))

    # 4. Single-writer tool allowlist
    tools_lower = {t.strip().lower() for t in enabled_tools if t and t.strip()}
    if single_writer_main:
        bad = sorted(tools_lower & _DEFAULT_FORBIDDEN_SINGLE_WRITER_TOOLS)
        if bad:
            findings.append(ConnectorFinding(
                check="tool_allowlist",
                severity=FindingSeverity.FAIL,
                detail=f"Forbidden single-writer tools exposed: {', '.join(bad)}.",
            ))
        else:
            findings.append(ConnectorFinding(
                check="tool_allowlist",
                severity=FindingSeverity.PASS,
                detail=f"{len(tools_lower)} enabled tools; no merge/destructive tools exposed.",
            ))

    return ConnectorAuditReport(connector_name=connector_name, findings=tuple(findings))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.orchestrator.cliff_edge",
        description="Deterministic cliff-edge classifier & connector-scope auditor.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cls = sub.add_parser("classify", help="Classify an action or shell command")
    p_cls.add_argument("--action", default="", help="Tool or action name")
    p_cls.add_argument("--command", default="", help="Shell command string")
    p_cls.add_argument("--inputs-json", default="{}", help="JSON object of action inputs")
    p_cls.add_argument("--irreversible", action="store_true", help="Caller declared reversible=False")
    p_cls.add_argument("--json", action="store_true", dest="as_json")

    p_aud = sub.add_parser("audit-connector", help="Audit connector scope & bind hygiene")
    p_aud.add_argument("--name", required=True)
    p_aud.add_argument("--bind-host", required=True)
    p_aud.add_argument("--token-kind", required=True)
    p_aud.add_argument("--repo", action="append", default=[])
    p_aud.add_argument("--tool", action="append", default=[])
    p_aud.add_argument("--behind-tls-proxy", action="store_true")
    p_aud.add_argument("--json", action="store_true", dest="as_json")

    p_demo = sub.add_parser("demo", help="Run built-in self-check demo")
    p_demo.add_argument("--json", action="store_true", dest="as_json")

    ns = parser.parse_args(list(argv) if argv is not None else None)

    if ns.cmd == "classify":
        inputs = json.loads(ns.inputs_json)
        res = classify_cliff_edge(
            action=ns.action,
            command=ns.command or None,
            inputs=inputs,
            declared_reversible=not ns.irreversible,
        )
        if ns.as_json:
            print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
        else:
            print(f"{res.decision.value.upper()} [{res.cliff_class.value}] {res.reason}")
        return 0 if not res.requires_gate else 2

    if ns.cmd == "audit-connector":
        rep = audit_connector_scope(
            connector_name=ns.name,
            bind_host=ns.bind_host,
            token_kind=ns.token_kind,
            repo_scope=ns.repo,
            enabled_tools=ns.tool,
            behind_tls_proxy=ns.behind_tls_proxy,
        )
        if ns.as_json:
            print(json.dumps(rep.to_dict(), indent=2, sort_keys=True))
        else:
            print(rep.to_markdown(), end="")
        return 0 if rep.passed else 1

    # demo
    samples = [
        ("routine_test", classify_cliff_edge(action="bash", command="python3 -m unittest discover -s tests")),
        ("paper_trade", classify_cliff_edge(action="place_order", inputs={"mode": "paper", "symbol": "SPY"})),
        ("live_trade", classify_cliff_edge(action="place_order", inputs={"mode": "live", "amount_usd": 500})),
        ("ecu_flash", classify_cliff_edge(action="flash_ecu", inputs={"image": "tune.bin"})),
        ("dns_mutate", classify_cliff_edge(action="bash", command="aws route53 change-resource-record-sets --hosted-zone-id Z1")),
    ]
    payload = {name: r.to_dict() for name, r in samples}
    if ns.as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for name, r in samples:
            print(f"{name:14s} -> {r.decision.value:12s} ({r.cliff_class.value})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
