#!/usr/bin/env python3
"""Deterministic programmatic-access inventory & live-probe auditor.

Evaluates a declarative JSON manifest of external/local services, classifies
each service's access posture, runs non-destructive live probes without ever
leaking secret values, audits credential-file POSIX permissions, renders a
deterministic ACCESS-INVENTORY.md table, and generates a single consolidated
batch token-scope proposal for every unresolved browser-only API gap.

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


class AccessClass(str, enum.Enum):
    API_TOKEN = "api_token"
    CONNECTOR_ON_FILE = "connector_on_file"
    CREDS_ON_BOX = "creds_on_box"
    BROWSER_ONLY_API_AVAILABLE = "browser_only_api_available"
    BROWSER_ONLY_NO_API = "browser_only_no_api"


class ProbeType(str, enum.Enum):
    ENV_VAR = "env_var"
    FILE_EXISTS = "file_exists"
    COMMAND = "command"
    HTTP_HEALTH = "http_health"
    MANUAL = "manual"


class ProbeStatus(str, enum.Enum):
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    MISSING = "MISSING"
    PERMISSION_TOO_BROAD = "PERMISSION_TOO_BROAD"
    KNOWN_FRAGILE = "KNOWN_FRAGILE"
    DECIDED = "DECIDED"
    UNPROBED = "UNPROBED"


_FORBIDDEN_MANIFEST_KEYS = frozenset({
    "password",
    "secret",
    "secret_value",
    "api_key",
    "token",
    "token_value",
    "access_token",
    "private_key",
})

_REDACT_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:token|password|secret|api[_-]?key)\s*[:=]\s*)\S+"),
)


def redact_secrets(text: str) -> str:
    """Scrub common token and credential patterns from diagnostic output."""
    cleaned = text
    for pat in _REDACT_PATTERNS:
        if pat.groups:
            cleaned = pat.sub(r"\1[REDACTED]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


def _reject_secret_keys(obj: Mapping[str, Any], context: str) -> None:
    for key in obj:
        if str(key).lower() in _FORBIDDEN_MANIFEST_KEYS:
            raise ValueError(
                f"Manifest {context} contains forbidden secret field {key!r}; "
                "store references (env var names or file paths), never raw secrets."
            )


@dataclasses.dataclass(frozen=True)
class ProbeSpec:
    probe_type: ProbeType
    env_var: str | None = None
    path: str | None = None
    require_private_mode: bool = True
    command: tuple[str, ...] = ()
    url: str | None = None
    expected_status: tuple[int, ...] = (200,)
    timeout_s: float = 5.0

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "ProbeSpec":
        if not raw:
            return cls(probe_type=ProbeType.MANUAL)
        _reject_secret_keys(raw, "probe")
        ptype = ProbeType(str(raw.get("type", "manual")))
        cmd_raw = raw.get("command") or ()
        if isinstance(cmd_raw, str):
            raise ValueError("probe.command must be an argv list, not a shell string")
        cmd = tuple(str(x) for x in cmd_raw)
        exp_raw = raw.get("expected_status") or (200,)
        exp = tuple(int(x) for x in exp_raw)
        timeout_s = float(raw.get("timeout_s", 5.0))
        if timeout_s <= 0:
            raise ValueError("probe.timeout_s must be positive")
        spec = cls(
            probe_type=ptype,
            env_var=str(raw["env_var"]) if raw.get("env_var") else None,
            path=str(raw["path"]) if raw.get("path") else None,
            require_private_mode=bool(raw.get("require_private_mode", True)),
            command=cmd,
            url=str(raw["url"]) if raw.get("url") else None,
            expected_status=exp,
            timeout_s=timeout_s,
        )
        spec.validate()
        return spec

    def validate(self) -> None:
        if self.probe_type is ProbeType.ENV_VAR and not self.env_var:
            raise ValueError("env_var probe requires 'env_var'")
        if self.probe_type is ProbeType.FILE_EXISTS and not self.path:
            raise ValueError("file_exists probe requires 'path'")
        if self.probe_type is ProbeType.COMMAND and not self.command:
            raise ValueError("command probe requires non-empty 'command' argv")
        if self.probe_type is ProbeType.HTTP_HEALTH and not self.url:
            raise ValueError("http_health probe requires 'url'")


@dataclasses.dataclass(frozen=True)
class ServiceAccessSpec:
    name: str
    access_class: AccessClass
    probe: ProbeSpec = dataclasses.field(
        default_factory=lambda: ProbeSpec(ProbeType.MANUAL)
    )
    owner: str = ""
    current_scope: str = ""
    proposed_token_scope: str = ""
    rationale: str = ""
    provider_docs_hint: str = ""
    decision_date: str | None = None
    decision_note: str = ""
    notes: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ServiceAccessSpec":
        _reject_secret_keys(raw, f"service {raw.get('name', '<unnamed>')!r}")
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ValueError("Service entry requires non-empty 'name'")
        access_class = AccessClass(str(raw["access_class"]))
        probe = ProbeSpec.from_dict(raw.get("probe"))
        decision_date = raw.get("decision_date")
        if decision_date is not None:
            decision_date = str(decision_date).strip() or None
            if decision_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", decision_date):
                raise ValueError(
                    f"Service {name!r} decision_date must be YYYY-MM-DD, got {decision_date!r}"
                )
        return cls(
            name=name,
            access_class=access_class,
            probe=probe,
            owner=str(raw.get("owner", "")).strip(),
            current_scope=str(raw.get("current_scope", "")).strip(),
            proposed_token_scope=str(raw.get("proposed_token_scope", "")).strip(),
            rationale=str(raw.get("rationale", "")).strip(),
            provider_docs_hint=str(raw.get("provider_docs_hint", "")).strip(),
            decision_date=decision_date,
            decision_note=str(raw.get("decision_note", "")).strip(),
            notes=str(raw.get("notes", "")).strip(),
        )


@dataclasses.dataclass(frozen=True)
class ServiceAuditResult:
    name: str
    access_class: AccessClass
    status: ProbeStatus
    detail: str
    permission_ok: bool | None = None
    needs_token_ask: bool = False
    proposed_token_scope: str = ""
    rationale: str = ""
    provider_docs_hint: str = ""
    decision_date: str | None = None
    decision_note: str = ""
    current_scope: str = ""
    owner: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "access_class": self.access_class.value,
            "status": self.status.value,
            "detail": self.detail,
            "permission_ok": self.permission_ok,
            "needs_token_ask": self.needs_token_ask,
            "proposed_token_scope": self.proposed_token_scope,
            "rationale": self.rationale,
            "provider_docs_hint": self.provider_docs_hint,
            "decision_date": self.decision_date,
            "decision_note": self.decision_note,
            "current_scope": self.current_scope,
            "owner": self.owner,
            "notes": self.notes,
        }


@dataclasses.dataclass(frozen=True)
class AccessAuditReport:
    generated_at_utc: str
    results: tuple[ServiceAuditResult, ...]

    @property
    def token_ask_gaps(self) -> tuple[ServiceAuditResult, ...]:
        return tuple(r for r in self.results if r.needs_token_ask)

    @property
    def failures(self) -> tuple[ServiceAuditResult, ...]:
        return tuple(
            r
            for r in self.results
            if r.status in {
                ProbeStatus.FAILED,
                ProbeStatus.MISSING,
                ProbeStatus.PERMISSION_TOO_BROAD,
            }
            and not r.needs_token_ask
        )

    @property
    def overall_ok(self) -> bool:
        return not self.token_ask_gaps and not self.failures

    def summary_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "total": len(self.results),
            "verified": 0,
            "decided": 0,
            "known_fragile": 0,
            "token_ask_gaps": len(self.token_ask_gaps),
            "probe_failures": len(self.failures),
        }
        for r in self.results:
            if r.status is ProbeStatus.VERIFIED:
                counts["verified"] += 1
            elif r.status is ProbeStatus.DECIDED:
                counts["decided"] += 1
            elif r.status is ProbeStatus.KNOWN_FRAGILE:
                counts["known_fragile"] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at_utc": self.generated_at_utc,
            "overall_ok": self.overall_ok,
            "counts": self.summary_counts(),
            "results": [r.to_dict() for r in self.results],
        }


def load_manifest(path: Path | str) -> list[ServiceAccessSpec]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        entries = raw.get("services")
        if not isinstance(entries, list):
            raise ValueError("Manifest object must contain a 'services' list")
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ValueError("Manifest JSON must be a list or an object with 'services'")
    specs: list[ServiceAccessSpec] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, Mapping):
            raise ValueError("Every service entry must be a JSON object")
        spec = ServiceAccessSpec.from_dict(item)
        key = spec.name.lower()
        if key in seen:
            raise ValueError(f"Duplicate service name in manifest: {spec.name!r}")
        seen.add(key)
        specs.append(spec)
    return specs


def _run_probe(
    spec: ServiceAccessSpec,
    *,
    env: Mapping[str, str],
    run_cmd: Callable[..., subprocess.CompletedProcess[str]],
    http_opener: Callable[[urllib.request.Request, float], int],
) -> tuple[ProbeStatus, str, bool | None]:
    probe = spec.probe
    if spec.access_class is AccessClass.BROWSER_ONLY_NO_API:
        if spec.decision_date:
            return (
                ProbeStatus.DECIDED,
                f"Known-fragile browser-only (no provider API); decided {spec.decision_date}",
                None,
            )
        return (
            ProbeStatus.KNOWN_FRAGILE,
            "Browser-only surface; provider exposes no programmatic API",
            None,
        )

    if spec.access_class is AccessClass.BROWSER_ONLY_API_AVAILABLE:
        if spec.decision_date:
            note = f": {spec.decision_note}" if spec.decision_note else ""
            return (
                ProbeStatus.DECIDED,
                f"Operator decision recorded ({spec.decision_date}){note}",
                None,
            )
        return (
            ProbeStatus.MISSING,
            "Browser-only today; provider offers an API token (pending batch ask)",
            None,
        )

    if probe.probe_type is ProbeType.MANUAL:
        return (ProbeStatus.UNPROBED, "No automated probe configured", None)

    if probe.probe_type is ProbeType.ENV_VAR:
        var_name = probe.env_var or ""
        val = env.get(var_name, "")
        if val.strip():
            return (
                ProbeStatus.VERIFIED,
                f"Env var {var_name} is set (len={len(val)})",
                None,
            )
        return (
            ProbeStatus.MISSING,
            f"Env var {var_name} is unset or empty",
            None,
        )

    if probe.probe_type is ProbeType.FILE_EXISTS:
        target = Path(probe.path or "").expanduser()
        if not target.exists():
            return (ProbeStatus.MISSING, f"Credential file missing: {target}", False)
        if not target.is_file():
            return (ProbeStatus.FAILED, f"Path is not a regular file: {target}", False)
        st = target.stat()
        if st.st_size == 0:
            return (ProbeStatus.FAILED, f"Credential file is empty: {target}", False)
        mode = stat.S_IMODE(st.st_mode)
        if probe.require_private_mode and (mode & 0o077) != 0:
            return (
                ProbeStatus.PERMISSION_TOO_BROAD,
                f"Credential file {target} mode 0o{mode:03o} exposes group/other bits (require 0o600)",
                False,
            )
        return (
            ProbeStatus.VERIFIED,
            f"Credential file present ({st.st_size} B, mode 0o{mode:03o})",
            True,
        )

    if probe.probe_type is ProbeType.COMMAND:
        try:
            proc = run_cmd(
                list(probe.command),
                capture_output=True,
                text=True,
                timeout=probe.timeout_s,
                shell=False,
            )
        except FileNotFoundError:
            return (
                ProbeStatus.FAILED,
                f"Command executable not found: {probe.command[0]}",
                None,
            )
        except subprocess.TimeoutExpired:
            return (
                ProbeStatus.FAILED,
                f"Command timed out after {probe.timeout_s:.1f}s",
                None,
            )
        snippet = redact_secrets(
            ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
        )
        if len(snippet) > 160:
            snippet = snippet[:157] + "..."
        if proc.returncode == 0:
            detail = f"Command exited 0{': ' + snippet if snippet else ''}"
            return (ProbeStatus.VERIFIED, detail, None)
        return (
            ProbeStatus.FAILED,
            f"Command exited {proc.returncode}{': ' + snippet if snippet else ''}",
            None,
        )

    if probe.probe_type is ProbeType.HTTP_HEALTH:
        req = urllib.request.Request(probe.url or "", method="GET")
        try:
            code = http_opener(req, probe.timeout_s)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
        except Exception as exc:  # noqa: BLE001 - surface probe error cleanly
            return (
                ProbeStatus.FAILED,
                f"HTTP probe error: {redact_secrets(str(exc))}",
                None,
            )
        if code in probe.expected_status:
            return (ProbeStatus.VERIFIED, f"HTTP {code} (expected {list(probe.expected_status)})", None)
        return (
            ProbeStatus.FAILED,
            f"HTTP {code} (expected {list(probe.expected_status)})",
            None,
        )

    return (ProbeStatus.FAILED, f"Unsupported probe type: {probe.probe_type}", None)


def _default_http_opener(req: urllib.request.Request, timeout_s: float) -> int:
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return int(getattr(resp, "status", 200))


def audit_services(
    specs: Sequence[ServiceAccessSpec],
    *,
    env: Mapping[str, str] | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    http_opener: Callable[[urllib.request.Request, float], int] = _default_http_opener,
    now_utc: str | None = None,
) -> AccessAuditReport:
    env_map = os.environ if env is None else env
    timestamp = now_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results: list[ServiceAuditResult] = []
    for spec in specs:
        status, detail, perm_ok = _run_probe(
            spec,
            env=env_map,
            run_cmd=run_cmd,
            http_opener=http_opener,
        )
        needs_ask = (
            spec.access_class is AccessClass.BROWSER_ONLY_API_AVAILABLE
            and spec.decision_date is None
        )
        results.append(
            ServiceAuditResult(
                name=spec.name,
                access_class=spec.access_class,
                status=status,
                detail=detail,
                permission_ok=perm_ok,
                needs_token_ask=needs_ask,
                proposed_token_scope=spec.proposed_token_scope,
                rationale=spec.rationale,
                provider_docs_hint=spec.provider_docs_hint,
                decision_date=spec.decision_date,
                decision_note=spec.decision_note,
                current_scope=spec.current_scope,
                owner=spec.owner,
                notes=spec.notes,
            )
        )
    return AccessAuditReport(generated_at_utc=timestamp, results=tuple(results))


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip() or "-"


def render_access_inventory_markdown(report: AccessAuditReport) -> str:
    counts = report.summary_counts()
    lines = [
        "# Programmatic Access Inventory",
        "",
        f"- **Generated (UTC):** `{report.generated_at_utc}`",
        f"- **Overall Status:** `{'OK' if report.overall_ok else 'ACTION_NEEDED'}`",
        (
            f"- **Summary:** {counts['total']} services "
            f"({counts['verified']} verified, {counts['decided']} decided, "
            f"{counts['known_fragile']} known-fragile, "
            f"{counts['token_ask_gaps']} browser-only API gaps, "
            f"{counts['probe_failures']} probe/permission failures)"
        ),
        "",
        "| Service | Access Class | Live Status | Scope / Decision | Probe Detail |",
        "|---|---|---|---|---|",
    ]
    for r in report.results:
        scope_col = r.current_scope
        if r.decision_date:
            dec = f"Decided {r.decision_date}"
            if r.decision_note:
                dec += f" ({r.decision_note})"
            scope_col = f"{scope_col}; {dec}" if scope_col else dec
        elif r.needs_token_ask and r.proposed_token_scope:
            scope_col = f"Proposed: {r.proposed_token_scope}"
        lines.append(
            f"| {_md_cell(r.name)} | `{r.access_class.value}` | `{r.status.value}` "
            f"| {_md_cell(scope_col)} | {_md_cell(r.detail)} |"
        )
    lines.append("")
    return "\n".join(lines)


def render_batch_ask_markdown(report: AccessAuditReport) -> str:
    gaps = report.token_ask_gaps
    lines = [
        "# Batch API Token Scope Proposals",
        "",
        f"- **Generated (UTC):** `{report.generated_at_utc}`",
        f"- **Open Browser-Only API Gaps:** `{len(gaps)}`",
        "",
    ]
    if not gaps:
        lines.append(
            "No open browser-only API token gaps. Every service either has "
            "programmatic access on file, offers no provider API (`KNOWN_FRAGILE`), "
            "or has a dated operator decision recorded."
        )
        lines.append("")
        return "\n".join(lines)

    lines.append(
        "Consolidated single-batch proposal for services that are currently "
        "browser-only but expose an official API token path:"
    )
    lines.append("")
    for idx, r in enumerate(gaps, 1):
        scope = r.proposed_token_scope or "(specify minimal least-privilege scope)"
        rationale = r.rationale or "Eliminate browser/SSO fragility on automated ops."
        lines.append(f"{idx}. **{r.name}**")
        lines.append(f"   - **Proposed minimal scope:** `{scope}`")
        lines.append(f"   - **Rationale:** {rationale}")
        if r.provider_docs_hint:
            lines.append(f"   - **Setup path:** {r.provider_docs_hint}")
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit programmatic service access and generate batch token-scope asks."
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to declarative JSON service-access manifest.",
    )
    parser.add_argument(
        "--inventory-out",
        help="Optional output path for rendered ACCESS-INVENTORY.md.",
    )
    parser.add_argument(
        "--asks-out",
        help="Optional output path for rendered batch token-scope asks Markdown.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON report to stdout.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any live probe fails, any credential mode is too broad, or any browser-only API gap is unresolved.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    specs = load_manifest(args.manifest)
    report = audit_services(specs)

    inv_md = render_access_inventory_markdown(report)
    asks_md = render_batch_ask_markdown(report)

    if args.inventory_out:
        out_path = Path(args.inventory_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(inv_md, encoding="utf-8")

    if args.asks_out:
        asks_path = Path(args.asks_out)
        asks_path.parent.mkdir(parents=True, exist_ok=True)
        asks_path.write_text(asks_md, encoding="utf-8")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(inv_md)

    if args.strict and not report.overall_ok:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
