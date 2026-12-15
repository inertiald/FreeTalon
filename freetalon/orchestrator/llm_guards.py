"""Shared guards for degenerate LLM generations.

The whole-response repetition census lives here so every call site
that parses a model contract can use it. It began on the planner
path (skeleton budget fix, 2026-12-12: ``_response_repetition_detail``
in planner.py); the intake guard (2026-12-15) needed the same census
on a path that cannot import the planner, so the implementation
moved here and the planner imports it back under its historical
name.
"""

from __future__ import annotations

from collections import Counter

#: Whole-response repetition detector bounds (skeleton budget
#: fix, 2026-12-12). The per-field detectors judge parsed prose; a
#: response that loops BEFORE it can parse was invisible to them —
#: r2-02's attempt 6 at e231ec8 looped two paragraphs to 49,037
#: chars and surfaced only as a truncation. The bounds are the
#: measured scan's (every planner_attempts.jsonl on seeker7,
#: 14 days, 41,083 responses): responses of at least 3,000 chars
#: whose 240-char shingles repeat at least 3 times across more
#: than a quarter of the text are degenerate. That rule flagged
#: 11 of 41,083 historical responses; no healthy plan shape comes
#: near it (a plan's nodes differ in ids, paths, and commands, so
#: exact 240-char repeats covering a quarter of the text do not
#: occur in legitimate output). A TaskIntent is far smaller than a
#: plan, but the same census applies: an intake response that
#: reaches 3,000 chars at all is already degenerate (a valid one is
#: a few hundred), and the loop that fills it trips the rule.
_REPETITION_SHINGLE_CHARS = 240
_REPETITION_MIN_RESPONSE_CHARS = 3_000
_REPETITION_MIN_SHINGLE_REPEATS = 3
_REPETITION_MAX_REPEATED_FRACTION = 0.25


def response_repetition_detail(text: str) -> str | None:
    """Describe whole-response degenerate repetition, or None.

    Character-shingle census over the raw reply: the fraction of
    shingle positions whose 240-char shingle occurs at least
    _REPETITION_MIN_SHINGLE_REPEATS times. Callers run it on
    replies that already failed to parse — never on the happy path.
    """
    if len(text) < _REPETITION_MIN_RESPONSE_CHARS:
        return None
    width = _REPETITION_SHINGLE_CHARS
    counts = Counter(
        text[start : start + width]
        for start in range(len(text) - width + 1)
    )
    total = sum(counts.values())
    if not total:
        return None
    repeated = sum(
        count
        for count in counts.values()
        if count >= _REPETITION_MIN_SHINGLE_REPEATS
    )
    fraction = repeated / total
    if fraction <= _REPETITION_MAX_REPEATED_FRACTION:
        return None
    _worst, worst_count = counts.most_common(1)[0]
    return (
        f"{fraction:.0%} of the response's {width}-char shingles "
        f"repeat at least {_REPETITION_MIN_SHINGLE_REPEATS} times "
        f"(the worst shingle repeats {worst_count} times)"
    )
