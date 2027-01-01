"""Generic provenance-enforced multi-feed OSINT event and signal discovery engine."""

from freetalon.osint.engine import (
    CandidateEvent,
    DiscoveryReport,
    OSINTDiscoveryEngine,
    SignalRule,
    load_signal_rules,
)
from freetalon.osint.provenance import (
    FORBIDDEN_PROVENANCE_TOKENS,
    SELF_COLLECTED_MODES,
    FeedItem,
    ProvenanceRecord,
    ProvenanceViolationError,
    RejectedFeedRow,
    compute_content_sha256,
    load_feed_jsonl,
    parse_feed_item,
    validate_self_collected_provenance,
)

__all__ = [
    "CandidateEvent",
    "DiscoveryReport",
    "FORBIDDEN_PROVENANCE_TOKENS",
    "FeedItem",
    "OSINTDiscoveryEngine",
    "ProvenanceRecord",
    "ProvenanceViolationError",
    "RejectedFeedRow",
    "SELF_COLLECTED_MODES",
    "SignalRule",
    "compute_content_sha256",
    "load_feed_jsonl",
    "load_signal_rules",
    "parse_feed_item",
    "validate_self_collected_provenance",
]
