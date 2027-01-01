"""Hermetic unit tests for freetalon.osint deterministic discovery engine."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from freetalon.osint import (
    OSINTDiscoveryEngine,
    ProvenanceViolationError,
    SignalRule,
    parse_feed_item,
)


def _make_row(
    *,
    feed_id: str,
    source_name: str,
    published_at: str,
    title: str,
    body: str,
    url: str = "",
    collected_at: str | None = None,
    collection_mode: str = "self-collected",
    entities: list[str] | None = None,
    tags: list[str] | None = None,
) -> dict:
    row = {
        "title": title,
        "body": body,
        "published_at": published_at,
        "provenance": {
            "feed_id": feed_id,
            "source_name": source_name,
            "collected_at": collected_at or published_at,
            "collection_mode": collection_mode,
            "raw_url": url,
            "collector_version": "osint-collector-1.0",
        },
    }
    if entities is not None:
        row["entities"] = entities
    if tags is not None:
        row["tags"] = tags
    return row


class OSINTDiscoveryEngineTest(unittest.TestCase):
    def test_provenance_enforces_self_collected_and_quarantines_blended_rows(self) -> None:
        valid = _make_row(
            feed_id="sec_8k",
            source_name="SEC EDGAR 8-K",
            published_at="2027-01-01T10:00:00Z",
            title="ACME files material recall notice",
            body="Item 8.01 recall initiated for Widget-X.",
            entities=["ACME"],
        )
        gap_fill = _make_row(
            feed_id="yahoo_gap",
            source_name="yahoo-finance",
            published_at="2027-01-01T10:01:00Z",
            title="ACME recall gap-fill",
            body="Backfilled recall summary.",
            collection_mode="gap-fill",
            entities=["ACME"],
        )
        blended = _make_row(
            feed_id="sec_8k",
            source_name="SEC EDGAR 8-K",
            published_at="2027-01-01T10:02:00Z",
            title="ACME recall blended",
            body="Blended third-party feed row.",
            tags=["third-party"],
            entities=["ACME"],
        )
        missing_mode = {
            "title": "ACME recall",
            "body": "No provenance block.",
            "published_at": "2027-01-01T10:03:00Z",
        }

        with self.assertRaises(ProvenanceViolationError):
            parse_feed_item(gap_fill)
        with self.assertRaises(ProvenanceViolationError):
            parse_feed_item(blended)
        with self.assertRaises(ProvenanceViolationError):
            parse_feed_item(missing_mode)

        rule = SignalRule(
            rule_id="reg-recall",
            event_type="regulatory_recall",
            keywords=("recall",),
            min_distinct_feeds=1,
        )
        engine = OSINTDiscoveryEngine([rule])
        report = engine.discover_from_raw_rows([valid, gap_fill, blended, missing_mode])

        self.assertEqual(report.accepted_items, 1)
        self.assertEqual(len(report.rejected_rows), 3)
        self.assertEqual(len(report.candidate_events), 1)
        ev = report.candidate_events[0]
        self.assertEqual(ev.item_count, 1)
        self.assertEqual(ev.feed_ids, ("sec_8k",))
        self.assertEqual(len(ev.provenance_rows), 1)
        self.assertEqual(ev.provenance_rows[0].collection_mode, "self-collected")

    def test_deterministic_deduplication_across_repeated_polls(self) -> None:
        r1 = _make_row(
            feed_id="fda_alerts",
            source_name="FDA Enforcement",
            published_at="2027-01-01T09:00:00Z",
            title="Class I recall for BIOX device",
            body="Urgent safety recall on batch 42.",
            url="https://example.invalid/fda/42",
            entities=["BIOX"],
        )
        # Same content re-collected 10 minutes later
        r2 = _make_row(
            feed_id="fda_alerts",
            source_name="FDA Enforcement",
            published_at="2027-01-01T09:10:00Z",
            title="Class I recall for BIOX device",
            body="Urgent safety recall on batch 42.",
            url="https://example.invalid/fda/42",
            entities=["BIOX"],
        )
        # Same URL with slightly updated body on the same feed
        r3 = _make_row(
            feed_id="fda_alerts",
            source_name="FDA Enforcement",
            published_at="2027-01-01T09:15:00Z",
            title="Class I recall for BIOX device (updated)",
            body="Updated batch list.",
            url="https://example.invalid/fda/42",
            entities=["BIOX"],
        )

        rule = SignalRule(rule_id="recall", event_type="safety_recall", keywords=("recall",))
        report = OSINTDiscoveryEngine([rule]).discover_from_raw_rows([r1, r2, r3])

        self.assertEqual(report.accepted_items, 1)
        self.assertEqual(report.deduplicated_count, 2)
        self.assertEqual(len(report.candidate_events), 1)
        self.assertEqual(report.candidate_events[0].item_count, 1)

    def test_multi_feed_corroboration_clustering_and_window_split(self) -> None:
        # Two distinct feeds within 30 minutes -> single corroborated event
        a1 = _make_row(
            feed_id="sec_13d",
            source_name="SEC 13D",
            published_at="2027-01-01T12:00:00Z",
            title="Activist stake disclosed in $NVDA",
            body="Schedule 13D reports 6.2% activist stake.",
            url="https://example.invalid/13d/1",
        )
        a2 = _make_row(
            feed_id="press_wire",
            source_name="Corporate Press Wire",
            published_at="2027-01-01T12:25:00Z",
            title="Board letter issued to $NVDA",
            body="Activist investor urges strategic review.",
            url="https://example.invalid/wire/2",
        )
        # Separate occurrence 6 hours later on a single feed -> split cluster, below min_distinct_feeds=2
        a3 = _make_row(
            feed_id="press_wire",
            source_name="Corporate Press Wire",
            published_at="2027-01-01T18:30:00Z",
            title="Follow-up activist commentary on $NVDA",
            body="Single-feed rumor outside clustering window.",
            url="https://example.invalid/wire/3",
        )

        rule = SignalRule(
            rule_id="activist-13d",
            event_type="activist_filing",
            keywords=("activist", "13d"),
            entity_patterns=(r"\$([A-Z]{2,5})\b",),
            min_distinct_feeds=2,
            max_cluster_window_s=3600,
            base_confidence=0.6,
            horizon_hint="1d",
        )
        report = OSINTDiscoveryEngine([rule]).discover_from_raw_rows([a1, a2, a3])

        self.assertEqual(report.accepted_items, 3)
        self.assertEqual(len(report.candidate_events), 1)
        ev = report.candidate_events[0]
        self.assertEqual(ev.entities, ("NVDA",))
        self.assertEqual(ev.feed_ids, ("press_wire", "sec_13d"))
        self.assertEqual(ev.item_count, 2)
        self.assertGreater(ev.corroboration_score, 0.6)
        self.assertEqual(ev.horizon_hint, "1d")

    def test_required_all_and_exclude_keywords_precision_guards(self) -> None:
        noisy = _make_row(
            feed_id="port_feed",
            source_name="Maritime OSINT",
            published_at="2027-01-01T08:00:00Z",
            title="Port strike drill scheduled at Terminal B",
            body="Routine port strike preparedness drill; no disruption.",
            entities=["PORTB"],
        )
        missing_req = _make_row(
            feed_id="port_feed",
            source_name="Maritime OSINT",
            published_at="2027-01-01T08:05:00Z",
            title="Terminal B container throughput rises",
            body="Port operations normal.",
            entities=["PORTB"],
        )
        real_event = _make_row(
            feed_id="port_feed",
            source_name="Maritime OSINT",
            published_at="2027-01-01T08:10:00Z",
            title="Port strike halts container loading at Terminal B",
            body="Unplanned labor walkout suspends vessel berthing.",
            entities=["PORTB"],
        )

        rule = SignalRule(
            rule_id="supply-port-strike",
            event_type="supply_disruption",
            keywords=("walkout", "halts"),
            required_all=("port", "strike"),
            exclude_keywords=("drill", "routine"),
        )
        report = OSINTDiscoveryEngine([rule]).discover_from_raw_rows([noisy, missing_req, real_event])

        self.assertEqual(len(report.candidate_events), 1)
        self.assertEqual(report.candidate_events[0].item_count, 1)
        self.assertIn("halts", report.candidate_events[0].excerpts[0]["text"])

    def test_verbatim_excerpts_and_full_provenance_preserved(self) -> None:
        r1 = _make_row(
            feed_id="edgar_8k",
            source_name="SEC EDGAR",
            published_at="2027-01-01T14:00:00Z",
            title="ZETA announces CEO resignation",
            body="Effective immediately, the Chief Executive Officer has resigned.",
            url="https://example.invalid/8k/zeta",
            entities=["ZETA"],
        )
        rule = SignalRule(rule_id="exec-exit", event_type="leadership_change", keywords=("resignation",))
        report = OSINTDiscoveryEngine([rule]).discover_from_raw_rows([r1])
        ev = report.candidate_events[0]

        self.assertEqual(len(ev.provenance_rows), 1)
        self.assertEqual(ev.provenance_rows[0].raw_url, "https://example.invalid/8k/zeta")
        self.assertEqual(len(ev.excerpts), 1)
        self.assertEqual(ev.excerpts[0]["span_id"], ev.item_ids[0])
        self.assertIn("Chief Executive Officer has resigned", ev.excerpts[0]["text"])

    def test_order_independence_of_discovery_output(self) -> None:
        rows = [
            _make_row(
                feed_id=f"feed_{i}",
                source_name=f"Feed {i}",
                published_at=f"2027-01-01T10:{10 + i:02d}:00Z",
                title=f"FDA warning issued to $MEDX (report {i})",
                body=f"Enforcement alert {i} for $MEDX manufacturing facility.",
                url=f"https://example.invalid/f/{i}",
            )
            for i in range(4)
        ]
        rule = SignalRule(
            rule_id="fda-warning",
            event_type="regulatory_warning",
            keywords=("warning", "enforcement"),
            entity_patterns=(r"\$([A-Z]{2,5})\b",),
            min_distinct_feeds=2,
        )
        engine = OSINTDiscoveryEngine([rule])
        rep_forward = engine.discover_from_raw_rows(rows)
        rep_reverse = engine.discover_from_raw_rows(list(reversed(rows)))

        self.assertEqual(rep_forward.to_dict(), rep_reverse.to_dict())

    def test_cli_discover_and_validate_feeds_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            feed_ok = td / "feed_ok.jsonl"
            feed_bad = td / "feed_bad.jsonl"
            rules_file = td / "rules.json"
            out_md = td / "report.md"

            row1 = _make_row(
                feed_id="edgar_13g",
                source_name="SEC 13G",
                published_at="2027-01-01T11:00:00Z",
                title="Schedule 13G/A filed for $SOLR",
                body="Institutional holder crosses 10% threshold.",
                url="https://example.invalid/13g/1",
            )
            row2 = _make_row(
                feed_id="news_osint",
                source_name="Self RSS",
                published_at="2027-01-01T11:20:00Z",
                title="Institutional stake jump in $SOLR",
                body="13G filing confirmed across self-collected wire.",
                url="https://example.invalid/rss/2",
            )
            bad_row = _make_row(
                feed_id="legacy_fill",
                source_name="yahoo-finance",
                published_at="2027-01-01T11:25:00Z",
                title="Gap-fill row for $SOLR",
                body="Should be quarantined.",
                collection_mode="gap-fill",
            )

            feed_ok.write_text(json.dumps(row1) + "\n" + json.dumps(row2) + "\n", encoding="utf-8")
            feed_bad.write_text(json.dumps(bad_row) + "\n", encoding="utf-8")
            rules_file.write_text(
                json.dumps(
                    [
                        {
                            "rule_id": "edgar-13g-cross",
                            "event_type": "ownership_threshold",
                            "keywords": ["13g", "stake"],
                            "entity_patterns": [r"\$([A-Z]{2,5})\b"],
                            "min_distinct_feeds": 2,
                            "base_confidence": 0.65,
                        }
                    ]
                ),
                encoding="utf-8",
            )

            # Clean feed validates with exit 0
            p_val_ok = subprocess.run(
                [sys.executable, "-m", "freetalon.osint", "validate-feeds", "--feeds", str(feed_ok)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_val_ok.returncode, 0, p_val_ok.stderr)
            self.assertEqual(json.loads(p_val_ok.stdout)["accepted_items"], 2)

            # Contaminated feed fails validate-feeds with exit 1
            p_val_bad = subprocess.run(
                [sys.executable, "-m", "freetalon.osint", "validate-feeds", "--feeds", str(feed_bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_val_bad.returncode, 1)
            self.assertEqual(json.loads(p_val_bad.stdout)["rejected_count"], 1)

            # Discover markdown + --strict with contaminated feed writes report and exits 1
            p_disc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.osint",
                    "discover",
                    "--feeds",
                    str(feed_ok),
                    "--feeds",
                    str(feed_bad),
                    "--rules",
                    str(rules_file),
                    "--format",
                    "markdown",
                    "--out",
                    str(out_md),
                    "--strict",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_disc.returncode, 1)
            md_text = out_md.read_text(encoding="utf-8")
            self.assertIn("OSINT Discovery Report", md_text)
            self.assertIn("edgar-13g-cross", md_text)
            self.assertIn("SOLR", md_text)
            self.assertIn("Quarantined Rows", md_text)


if __name__ == "__main__":
    unittest.main()
