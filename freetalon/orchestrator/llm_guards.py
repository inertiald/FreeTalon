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
    _REPETITION_MIN_SHINGLE_REPEATS times. The planner/intake
    callers run it on replies that already failed to parse; the
    #184 P5 seams run it on EVERY reply through
    response_repetition_census below.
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


#: The attempt-record / decline prefix a P5 census rejection
#: carries. The stable "repetition_census:" prefix is the
#: counting key for the unconstrained seams, on the stagnation
#: note-prefix precedent in stagnation.py.
REPETITION_CENSUS_PREFIX = "repetition_census:"


def response_repetition_census(text: str, surface: str) -> str | None:
    """Shared post-emission repetition census (tracker #184 P5).

    The deliberately-unconstrained seams -- local repair (#15),
    scoped-edit repair (#16), llm_synthesis (#19), and bootstrap
    codegen (#20) in the #184 audit -- carry no grammar, by a
    documented design reason (a grammar would corrupt code/edit
    payloads). Before P5 they also carried NO repetition census:
    response_repetition_detail was consulted only on replies that
    had already failed to parse (planner parse, intake), so a
    degenerate loop that happened to extract/parse -- or that a
    seam returned raw as its result -- passed silently.

    This is the one shared census every such seam calls on EVERY
    response, happy path included, so a new unconstrained surface
    inherits the discipline by calling this function at build
    time. It reuses the existing census and thresholds unchanged;
    P5 installs the census on the seams, it does not re-tune it.

    Returns None for a clean response, else a census detail
    string prefixed for counting:
    "repetition_census:[<surface>] <detail>".
    """
    detail = response_repetition_detail(text)
    if detail is None:
        return None
    return f"{REPETITION_CENSUS_PREFIX}[{surface}] {detail}"
