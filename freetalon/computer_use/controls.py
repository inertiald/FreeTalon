"""Five deterministic controls around computer-use models.

Extracted from the NOCA steal-first evaluation (BOARD.md §6 INTAKE,
2026-12-29) and adapted to FreeTalon's deterministic-machinery architecture:

1. Credential isolation (``CredentialVault``): the model only sees opaque
   ``{{secret:<name>}}`` handles; secrets resolve strictly at the execution
   boundary for allowlisted origins and are scrubbed from observations.
2. Stale-screen detection (``StaleScreenDetector``): hashes screen frames
   and state fingerprints across actions so a frozen UI triggers bounded
   recovery/abort instead of blind looping.
3. Bounded action retries (``RetryPolicy`` / ``execute_with_retry``):
   classifies transient vs. permanent action failures under a strict
   attempt cap.
4. Cliff-edge approval gates (``CliffEdgeApprovalGate``): zero ceremony
   for routine UI actions; SHA-256 hash-bound approval packets strictly
   for cliff-edge boundaries (money, publishing, external send, DNS/infra,
   destructive system ops).
5. Deterministic task-completion checks (``CompletionAssessor``): never
   trusts a model's self-reported "done" string; scores explicit
   post-action checks into ``PASS`` / ``FAIL`` / ``INCONCLUSIVE``.

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Sequence

SECRET_HANDLE_RE = re.compile(r"\{\{secret:([A-Za-z0-9_.-]+)\}\}")


class CredentialPolicyError(RuntimeError):
    """Raised when a secret handle is missing or disallowed for the target origin."""


class StaleScreenError(RuntimeError):
    """Raised when consecutive unchanged screens exceed the abort threshold."""


class ApprovalRequiredError(RuntimeError):
    """Raised when a cliff-edge action lacks a matching hash-bound approval."""

    def __init__(self, packet: "ApprovalPacket", message: str | None = None) -> None:
        self.packet = packet
        super().__init__(
            message
            or f"Cliff-edge approval required for {packet.category.value} action "
            f"(packet_hash={packet.packet_hash[:12]})"
        )


# ---------------------------------------------------------------------------
# Control 1: Credential Isolation
# ---------------------------------------------------------------------------

def _normalize_origin(url_or_origin: str) -> str:
    """Extract canonical ``scheme://host[:port]`` origin from a URL."""
    raw = (url_or_origin or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return ""
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}"


@dataclass(frozen=True)
class SecretEntry:
    """An origin-scoped secret held outside model context."""

    name: str
    value: str
    allowed_origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name or not re.fullmatch(r"[A-Za-z0-9_.-]+", self.name):
            raise ValueError(f"Invalid secret name: {self.name!r}")
        if not self.value:
            raise ValueError(f"Secret {self.name!r} must have a non-empty value")
        normalized = tuple(_normalize_origin(o) for o in self.allowed_origins if _normalize_origin(o))
        if not normalized:
            raise ValueError(
                f"Secret {self.name!r} must declare at least one valid allowed_origin"
            )
        object.__setattr__(self, "allowed_origins", normalized)


class CredentialVault:
    """Holds raw secrets outside model context and enforces origin-scoped resolution."""

    def __init__(self, entries: Iterable[SecretEntry] = ()) -> None:
        self._entries: dict[str, SecretEntry] = {}
        for entry in entries:
            self.register(entry)

    def register(self, entry: SecretEntry) -> None:
        self._entries[entry.name] = entry

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    def resolve_handle(self, name: str, target_url: str) -> str:
        entry = self._entries.get(name)
        if entry is None:
            raise CredentialPolicyError(f"Unknown secret handle: {name!r}")
        origin = _normalize_origin(target_url)
        if not origin or origin not in entry.allowed_origins:
            raise CredentialPolicyError(
                f"Secret {name!r} is not permitted for origin {origin or '<invalid>'!r}"
            )
        return entry.value

    def resolve_text(self, text: str, target_url: str) -> tuple[str, tuple[str, ...]]:
        """Replace ``{{secret:<name>}}`` handles if permitted for ``target_url``."""
        used: list[str] = []

        def _sub(match: re.Match[str]) -> str:
            name = match.group(1)
            val = self.resolve_handle(name, target_url)
            if name not in used:
                used.append(name)
            return val

        resolved = SECRET_HANDLE_RE.sub(_sub, text)
        return resolved, tuple(used)

    def redact_text(self, text: str) -> str:
        """Scrub raw, URL-encoded, and base64 forms of all registered secrets."""
        if not text or not self._entries:
            return text
        out = text
        # Longest secrets first to avoid partial-substring misses.
        ordered = sorted(self._entries.values(), key=lambda e: len(e.value), reverse=True)
        for entry in ordered:
            marker = f"[REDACTED:{entry.name}]"
            variants = {
                entry.value,
                urllib.parse.quote(entry.value, safe=""),
                urllib.parse.quote_plus(entry.value),
                base64.b64encode(entry.value.encode("utf-8")).decode("ascii"),
            }
            for variant in sorted(variants, key=len, reverse=True):
                if variant and variant in out:
                    out = out.replace(variant, marker)
        return out

    def redact_payload(self, obj: Any) -> Any:
        """Recursively redact strings inside dicts, lists, and tuples."""
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, Mapping):
            return {k: self.redact_payload(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_payload(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.redact_payload(v) for v in obj)
        return obj


# ---------------------------------------------------------------------------
# Control 2: Stale-Screen Detection
# ---------------------------------------------------------------------------

class ScreenStatus(str, Enum):
    FRESH = "fresh"
    STALE_RETRY = "stale_retry"
    STALE_ABORT = "stale_abort"


@dataclass(frozen=True)
class ScreenSample:
    """Snapshot fingerprint of a rendered UI frame and/or DOM state."""

    frame_bytes: bytes = b""
    dom_hash: str = ""
    url: str = ""
    timestamp: float | None = None

    def digest(self) -> str:
        h = hashlib.sha256()
        h.update(self.frame_bytes)
        h.update(b"\x00")
        h.update(self.dom_hash.encode("utf-8"))
        h.update(b"\x00")
        h.update(self.url.encode("utf-8"))
        return h.hexdigest()


@dataclass(frozen=True)
class ScreenCheckResult:
    status: ScreenStatus
    digest: str
    consecutive_stale: int
    max_stale_before_abort: int


class StaleScreenDetector:
    """Detects unchanged/frozen UI screens across consecutive actions."""

    def __init__(self, *, retry_threshold: int = 2, abort_threshold: int = 4) -> None:
        if retry_threshold < 1:
            raise ValueError("retry_threshold must be >= 1")
        if abort_threshold < retry_threshold:
            raise ValueError("abort_threshold must be >= retry_threshold")
        self.retry_threshold = retry_threshold
        self.abort_threshold = abort_threshold
        self._last_digest: str | None = None
        self._consecutive_stale: int = 0

    @property
    def consecutive_stale(self) -> int:
        return self._consecutive_stale

    def reset(self) -> None:
        self._last_digest = None
        self._consecutive_stale = 0

    def observe(self, sample: ScreenSample) -> ScreenCheckResult:
        digest = sample.digest()
        if self._last_digest is None or digest != self._last_digest:
            self._last_digest = digest
            self._consecutive_stale = 0
            return ScreenCheckResult(
                status=ScreenStatus.FRESH,
                digest=digest,
                consecutive_stale=0,
                max_stale_before_abort=self.abort_threshold,
            )

        self._consecutive_stale += 1
        if self._consecutive_stale >= self.abort_threshold:
            status = ScreenStatus.STALE_ABORT
        elif self._consecutive_stale >= self.retry_threshold:
            status = ScreenStatus.STALE_RETRY
        else:
            status = ScreenStatus.FRESH
        return ScreenCheckResult(
            status=status,
            digest=digest,
            consecutive_stale=self._consecutive_stale,
            max_stale_before_abort=self.abort_threshold,
        )


# ---------------------------------------------------------------------------
# Control 3: Bounded Action Retries
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry configuration for transient UI/transport failures."""

    max_attempts: int = 3
    base_delay_s: float = 0.25
    backoff_multiplier: float = 2.0
    max_delay_s: float = 4.0
    retryable_exceptions: tuple[type[BaseException], ...] = (
        TimeoutError,
        ConnectionError,
        OSError,
    )

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay_s < 0 or self.max_delay_s < 0:
            raise ValueError("delays must be >= 0")

    def delay_for_attempt(self, attempt_index: int) -> float:
        """Return sleep delay after a failed 1-based ``attempt_index``."""
        if attempt_index < 1:
            return 0.0
        raw = self.base_delay_s * (self.backoff_multiplier ** (attempt_index - 1))
        return min(raw, self.max_delay_s)


@dataclass(frozen=True)
class RetryOutcome:
    succeeded: bool
    attempts: int
    value: Any = None
    error: str = ""
    delays_s: tuple[float, ...] = ()


def execute_with_retry(
    fn: Callable[[], Any],
    policy: RetryPolicy | None = None,
    *,
    is_transient: Callable[[BaseException], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> RetryOutcome:
    """Run ``fn`` under ``policy``, retrying only transient failures."""
    pol = policy or RetryPolicy()
    delays: list[float] = []
    last_exc: BaseException | None = None

    for attempt in range(1, pol.max_attempts + 1):
        try:
            result = fn()
            return RetryOutcome(
                succeeded=True,
                attempts=attempt,
                value=result,
                delays_s=tuple(delays),
            )
        except BaseException as exc:
            last_exc = exc
            retryable = (
                is_transient(exc)
                if is_transient is not None
                else isinstance(exc, pol.retryable_exceptions)
            )
            if not retryable or attempt >= pol.max_attempts:
                return RetryOutcome(
                    succeeded=False,
                    attempts=attempt,
                    error=f"{type(exc).__name__}: {exc}",
                    delays_s=tuple(delays),
                )
            delay = pol.delay_for_attempt(attempt)
            delays.append(delay)
            if delay > 0:
                sleep_fn(delay)

    return RetryOutcome(
        succeeded=False,
        attempts=pol.max_attempts,
        error=f"{type(last_exc).__name__}: {last_exc}" if last_exc else "unknown error",
        delays_s=tuple(delays),
    )


# ---------------------------------------------------------------------------
# Control 4: Cliff-Edge Approval Gates (Zero Ceremony for Routine Actions)
# ---------------------------------------------------------------------------

class CliffEdgeCategory(str, Enum):
    NONE = "none"
    FINANCIAL = "financial"
    PUBLISH = "publish"
    EXTERNAL_SEND = "external_send"
    DNS_INFRA = "dns_infra"
    DESTRUCTIVE_SYSTEM = "destructive_system"


_CLIFF_EDGE_PATTERNS: tuple[tuple[CliffEdgeCategory, re.Pattern[str]], ...] = (
    (
        CliffEdgeCategory.FINANCIAL,
        re.compile(
            r"\b(purchase|buy\s+now|checkout|pay\s+invoice|wire\s+transfer|"
            r"submit\s+order|place\s+order|place\s+trade|confirm\s+payment)\b",
            re.IGNORECASE,
        ),
    ),
    (
        CliffEdgeCategory.PUBLISH,
        re.compile(
            r"\b(publish\s+release|deploy\s+prod|push\s+to\s+public|make\s+public)\b",
            re.IGNORECASE,
        ),
    ),
    (
        CliffEdgeCategory.EXTERNAL_SEND,
        re.compile(
            r"\b(send\s+email|send\s+message|post\s+publicly|submit\s+application)\b",
            re.IGNORECASE,
        ),
    ),
    (
        CliffEdgeCategory.DNS_INFRA,
        re.compile(
            r"\b(update\s+dns|change\s+nameserver|transfer\s+domain|delete\s+dns)\b",
            re.IGNORECASE,
        ),
    ),
    (
        CliffEdgeCategory.DESTRUCTIVE_SYSTEM,
        re.compile(
            r"\b(flash\s+ecu|flash\s+firmware|wipe\s+disk|format\s+drive|delete\s+account)\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class ApprovalPacket:
    """Hash-bound approval request emitted only for cliff-edge actions."""

    category: CliffEdgeCategory
    action_kind: str
    target_url: str
    summary: str
    packet_hash: str

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category.value,
            "action_kind": self.action_kind,
            "target_url": self.target_url,
            "summary": self.summary,
            "packet_hash": self.packet_hash,
        }


class CliffEdgeApprovalGate:
    """Allows routine actions with zero ceremony; gates only cliff-edge actions."""

    def __init__(self, approved_hashes: Iterable[str] = ()) -> None:
        self._approved_hashes: set[str] = set(approved_hashes)

    def approve(self, packet_hash: str) -> None:
        self._approved_hashes.add(packet_hash)

    def classify(
        self,
        *,
        action_kind: str,
        target_url: str = "",
        summary: str = "",
        explicit_category: CliffEdgeCategory | None = None,
    ) -> CliffEdgeCategory:
        if explicit_category is not None:
            return explicit_category
        haystack = f"{action_kind} {summary}"
        for category, pattern in _CLIFF_EDGE_PATTERNS:
            if pattern.search(haystack):
                return category
        return CliffEdgeCategory.NONE

    def build_packet(
        self,
        *,
        category: CliffEdgeCategory,
        action_kind: str,
        target_url: str,
        summary: str,
    ) -> ApprovalPacket:
        canonical = json.dumps(
            {
                "category": category.value,
                "action_kind": action_kind,
                "target_url": _normalize_origin(target_url) or target_url,
                "summary": summary.strip(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return ApprovalPacket(
            category=category,
            action_kind=action_kind,
            target_url=target_url,
            summary=summary.strip(),
            packet_hash=digest,
        )

    def require_if_cliff_edge(
        self,
        *,
        action_kind: str,
        target_url: str = "",
        summary: str = "",
        explicit_category: CliffEdgeCategory | None = None,
    ) -> ApprovalPacket | None:
        """Return ``None`` for routine actions; verify hash-bound approval for cliff edges."""
        category = self.classify(
            action_kind=action_kind,
            target_url=target_url,
            summary=summary,
            explicit_category=explicit_category,
        )
        if category is CliffEdgeCategory.NONE:
            return None
        packet = self.build_packet(
            category=category,
            action_kind=action_kind,
            target_url=target_url,
            summary=summary,
        )
        if packet.packet_hash not in self._approved_hashes:
            raise ApprovalRequiredError(packet)
        return packet


# ---------------------------------------------------------------------------
# Control 5: Deterministic Task-Completion Checks
# ---------------------------------------------------------------------------

class CompletionStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class CompletionCheck:
    """A single deterministic post-action check."""

    check_id: str
    description: str
    predicate: Callable[[Mapping[str, Any]], bool]


@dataclass(frozen=True)
class CheckOutcome:
    check_id: str
    description: str
    passed: bool | None  # True=pass, False=fail, None=error/unverified
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "description": self.description,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CompletionVerdict:
    status: CompletionStatus
    passed: int
    failed: int
    unverified: int
    total: int
    outcomes: tuple[CheckOutcome, ...] = field(default_factory=tuple)

    @property
    def score_str(self) -> str:
        return f"{self.passed}/{self.total}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "score": self.score_str,
            "passed": self.passed,
            "failed": self.failed,
            "unverified": self.unverified,
            "total": self.total,
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


class CompletionAssessor:
    """Evaluates deterministic checks; never promotes model self-report to PASS."""

    def __init__(self, checks: Sequence[CompletionCheck]) -> None:
        self._checks = tuple(checks)

    def evaluate(self, state: Mapping[str, Any]) -> CompletionVerdict:
        if not self._checks:
            return CompletionVerdict(
                status=CompletionStatus.INCONCLUSIVE,
                passed=0,
                failed=0,
                unverified=0,
                total=0,
                outcomes=(),
            )

        outcomes: list[CheckOutcome] = []
        passed = 0
        failed = 0
        unverified = 0

        for chk in self._checks:
            try:
                ok = bool(chk.predicate(state))
            except Exception as exc:
                unverified += 1
                outcomes.append(
                    CheckOutcome(
                        check_id=chk.check_id,
                        description=chk.description,
                        passed=None,
                        detail=f"check error: {type(exc).__name__}: {exc}",
                    )
                )
                continue

            if ok:
                passed += 1
                outcomes.append(
                    CheckOutcome(
                        check_id=chk.check_id,
                        description=chk.description,
                        passed=True,
                        detail="ok",
                    )
                )
            else:
                failed += 1
                outcomes.append(
                    CheckOutcome(
                        check_id=chk.check_id,
                        description=chk.description,
                        passed=False,
                        detail="predicate returned False",
                    )
                )

        if failed > 0:
            status = CompletionStatus.FAIL
        elif unverified > 0:
            status = CompletionStatus.INCONCLUSIVE
        else:
            status = CompletionStatus.PASS

        return CompletionVerdict(
            status=status,
            passed=passed,
            failed=failed,
            unverified=unverified,
            total=len(self._checks),
            outcomes=tuple(outcomes),
        )
