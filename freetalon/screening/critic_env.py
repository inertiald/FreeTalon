"""Per-host critic.env delivery/verification (portability slice S6).

Screening launchers source a per-host ``critic.env`` (resolved via the
S1 profile seam ``FREETALON_CRITIC_ENV``) to enable the production
critic flags. Before this slice the only delivery mechanism was the
operator script ``ship-critic-env.sh`` (built 2026-11-29 in the
screening-refactor workspace, outside the repo): it filters seeker7's
production file, refuses credential-like entries BY NAME, ships over
the fleet SSH path, and sha-verifies the remote copy. This module is
that precedent as repo code, profile-driven:

* The DESTINATION is whatever the target host's S1 profile resolves
  (``ScreeningHostProfile.resolved_critic_env``) -- no seeker7 path is
  hardwired anywhere in the delivery plan.
* Parsing is data-only (``KEY=VALUE`` text, never sourced/executed).
* Filtering keeps only active ``FREETALON_*`` assignments; any name
  matching a credential pattern, any credential-like or over-long
  value, any non-``FREETALON_*`` name, and any unparsed line is REFUSED
  -- reported by name and reason only.
* VALUES ARE NEVER LOGGED OR RETURNED by the reporting surface: build
  and verify results carry names, reasons, counts and sha256 digests
  only. The rendered copy itself is the deliverable file (mode 0600),
  not a log artefact.
* Verification is sha256 equality plus a re-parse of the delivered
  copy: every delivered name must be in the kept set, no refused name
  may be present, and (when required) all four production flag names
  must be present.

Nothing here touches a live env file, a network, Ollama, or an exam:
``build_node_copy`` is pure text->text, ``write_node_copy`` writes only
the path it is handed, and transport (fleet SSH/scp, as in the
precedent script) stays an operator step whose result is checked with
``verify_delivered_text`` / ``verify_delivered_file``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from freetalon.screening.host_profile import ScreeningHostProfile

# The four production critic flag NAMES (confirmed on record
# 2026-12-01). Only names live here; values never appear in this code.
PRODUCTION_FLAG_NAMES: tuple[str, ...] = (
    "FREETALON_ANCHOR_RETRY_ENABLED",
    "FREETALON_CHUNKED_EMISSION_ENABLED",
    "FREETALON_REPAIR_STAGNATION_ENABLED",
    "FREETALON_FILL_STAGNATION_ENABLED",
)

# Credential refusal, mirroring ship-critic-env.sh exactly: a name
# containing any of these substrings is refused by name, and a value
# with a credential-service prefix or length > 64 is refused by name.
DENY_NAME_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|AUTH|BEARER|SESSION|COOKIE)"
)
SECRET_VALUE_RE = re.compile(r"^(sk-|ghp_|gho_|AKIA|xox)")
MAX_VALUE_LEN = 64

_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


@dataclass(frozen=True)
class Refusal:
    """One refused source entry: NAME and reason only, never a value."""

    name: str
    reason: str


@dataclass(frozen=True)
class BuiltCopy:
    """A filtered node copy plus its value-free report surface."""

    text: str
    sha256: str
    kept_names: tuple[str, ...]
    refusals: tuple[Refusal, ...]

    def report(self) -> dict[str, object]:
        """Names/counts/digest only -- safe to log verbatim."""
        return {
            "sha256": self.sha256,
            "kept_names": list(self.kept_names),
            "refused": [
                {"name": r.name, "reason": r.reason} for r in self.refusals
            ],
            "kept_count": len(self.kept_names),
            "refused_count": len(self.refusals),
        }


@dataclass(frozen=True)
class DeliveryPlan:
    """Where a host's critic.env goes, resolved from its S1 profile."""

    host_id: str
    dest: Path
    workspace: Path

    def report(self) -> dict[str, object]:
        return {
            "host_id": self.host_id,
            "dest": str(self.dest),
            "workspace": str(self.workspace),
        }


def parse_assignments(text: str) -> list[tuple[str, str, str]]:
    """Parse env text as data: (name, value, normalized line) triples.

    Unparsed lines come back as (``<unparsed-line>``, ``""``, raw) so
    the filter can refuse them by that marker; nothing is executed.
    """
    out: list[tuple[str, str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body = line[len("export "):].lstrip() if line.startswith("export ") else line
        m = _ASSIGNMENT_RE.match(body)
        if not m:
            out.append(("<unparsed-line>", "", raw))
            continue
        name, value = m.group(1), m.group(2).strip().strip("\"'")
        out.append((name, value, body))
    return out


def refusal_reason(name: str, value: str) -> str | None:
    """None if the entry may ship, else the refusal reason (no values)."""
    if name == "<unparsed-line>":
        return "unparsed"
    if not name.startswith("FREETALON_"):
        return "non-FREETALON name"
    if DENY_NAME_RE.search(name):
        return "credential-like name"
    if SECRET_VALUE_RE.search(value) or len(value) > MAX_VALUE_LEN:
        return "credential-like value"
    return None


def build_node_copy(source_text: str, host_id: str) -> BuiltCopy:
    """Filter production critic.env text into one host's copy.

    Source comments are NOT copied (they carry source-host history);
    the copy gets a generated header naming the target host only.
    """
    kept: list[tuple[str, str]] = []
    refusals: list[Refusal] = []
    for name, value, line in parse_assignments(source_text):
        reason = refusal_reason(name, value)
        if reason is None:
            kept.append((name, line))
        else:
            refusals.append(Refusal(name=name, reason=reason))
    lines = [
        "# critic.env -- node copy, generated by freetalon.screening.critic_env (S6)",
        f"# host: {host_id}",
        "# Only active FREETALON_* flag assignments are shipped; credential-like",
        "# names/values are refused by name. Source comments are not copied.",
    ]
    lines.extend(line for _name, line in kept)
    text = "\n".join(lines) + "\n"
    return BuiltCopy(
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        kept_names=tuple(name for name, _line in kept),
        refusals=tuple(refusals),
    )


def plan_delivery(profile: ScreeningHostProfile) -> DeliveryPlan:
    """Resolve the delivery destination from a host's S1 profile."""
    return DeliveryPlan(
        host_id=profile.host_id,
        dest=profile.resolved_critic_env,
        workspace=profile.workspace,
    )


def write_node_copy(built: BuiltCopy, dest: Path) -> Path:
    """Write a built copy to ``dest`` with mode 0600 (deliverable only)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(built.text, encoding="utf-8")
    dest.chmod(0o600)
    return dest


def verify_delivered_text(
    delivered_text: str,
    built: BuiltCopy,
    require_production_flags: bool = True,
) -> dict[str, object]:
    """Verify a delivered copy against the built copy. Names only.

    Pass requires: sha256 equality with the built copy, the delivered
    name set exactly equal to the kept set, no refused name present,
    and (when required) all production flag names present.
    """
    digest = hashlib.sha256(delivered_text.encode("utf-8")).hexdigest()
    delivered_names = tuple(
        name for name, _value, _line in parse_assignments(delivered_text)
    )
    refused_present = [
        r.name for r in built.refusals if r.name in delivered_names
    ]
    missing_flags = [
        n for n in PRODUCTION_FLAG_NAMES if n not in delivered_names
    ]
    ok = (
        digest == built.sha256
        and delivered_names == built.kept_names
        and not refused_present
        and (not require_production_flags or not missing_flags)
    )
    return {
        "ok": ok,
        "sha256": digest,
        "sha_match": digest == built.sha256,
        "delivered_names": list(delivered_names),
        "refused_present": refused_present,
        "missing_production_flags": missing_flags,
    }


def verify_delivered_file(
    path: Path,
    built: BuiltCopy,
    require_production_flags: bool = True,
) -> dict[str, object]:
    """``verify_delivered_text`` over a file, plus its mode (0600)."""
    result = verify_delivered_text(
        path.read_text(encoding="utf-8"), built, require_production_flags
    )
    mode = path.stat().st_mode & 0o777
    result["mode"] = oct(mode)
    result["ok"] = bool(result["ok"]) and mode == 0o600
    return result
