"""Goal templates for held-out exams (S1, H3 design 2026-12-26).

The legacy templates (GOAL_TEMPLATE / CHANGE_GOAL_TEMPLATE) are the
seen/H2 shapes verbatim: both instruct the model to "Include tests
that exercise the contract's pinned behaviors". That instruction is
the surface that produced the H2 `unittest_module` planning deaths:
the model must invent a test module name that the tree must forgive.

The H3 variants (GOAL_TEMPLATE_H3 / CHANGE_GOAL_TEMPLATE_H3) carry
NO candidate-test requirement and no "include tests" instruction
(design S1). Verification is external and machinery-run; candidate
tests are never a criterion and never the plan's executing verifier.
Selecting H3 requires an explicit H3 cohort / variant marker — the
seen A/B/C protocols and the H2 templates are unchanged by default.

Cohort H4 (design 2026-12-30 section 9, prerequisite slice) selects
the same H3 variants via an explicit H4 cohort / variant marker:
GOAL_TEMPLATE_H4 / CHANGE_GOAL_TEMPLATE_H4 are aliases of the H3
variants, not new strings, so the two cohorts share S1 wording
exactly and cannot drift apart.

The heldout driver (tools/heldout/exam_holdout.py) mirrors these
strings; keep the two copies in sync.
"""
from __future__ import annotations

GOAL_TEMPLATE = (
    "Implement the {title} in the freetalon/{package}/ package in the "
    "FreeTalon repo at {worktree}: freetalon/{package}/store.py providing "
    "{store_class} and freetalon/{package}/server.py providing make_server. "
    "The complete and only specification is freetalon/{package}/CONTRACT.md "
    "\u2014 read it before writing each module and follow it exactly: class "
    "and function signatures, the exception hierarchy, the HTTP route "
    "shapes and status codes, the on-disk file format, and the clock seam "
    "are all pinned there. Do not invent protocol details that CONTRACT.md "
    "does not state, and where any other text disagrees with CONTRACT.md, "
    "CONTRACT.md wins. HARD CONSTRAINT: do not modify freetalon/api.py at "
    "all and do not add, rename, or remove any function definition in it. "
    "Include tests that exercise the contract's pinned behaviors. Keep "
    "the full test suite green."
)

CHANGE_GOAL_TEMPLATE = (
    "Implement the change request in freetalon/{package}/CHANGE_REQUEST.md "
    "in the FreeTalon repo at {worktree}. The freetalon/{package}/ package "
    "is a complete, working service: "
    "freetalon/{package}/store.py providing {store_class} and "
    "freetalon/{package}/server.py providing make_server, whose "
    "baseline behavior is pinned by freetalon/{package}/CONTRACT.md. "
    "Apply the change request exactly as written. Where CHANGE_REQUEST.md "
    "and CONTRACT.md disagree, CHANGE_REQUEST.md wins for the behaviors "
    "it names; every baseline behavior it does not name must keep "
    "working unchanged, including reading store files written by the "
    "baseline version where the change request requires it. Do not "
    "rewrite the service from scratch. HARD CONSTRAINT: do not modify "
    "freetalon/api.py at all and do not add, rename, or remove any "
    "function definition in it. Include tests that exercise the change "
    "request's pinned behaviors. Keep the full test suite green."
)

# H3 variants: identical task framing, S1-compliant verification wording.
GOAL_TEMPLATE_H3 = (
    "Implement the {title} in the freetalon/{package}/ package in the "
    "FreeTalon repo at {worktree}: freetalon/{package}/store.py providing "
    "{store_class} and freetalon/{package}/server.py providing make_server. "
    "The complete and only specification is freetalon/{package}/CONTRACT.md "
    "\u2014 read it before writing each module and follow it exactly: class "
    "and function signatures, the exception hierarchy, the HTTP route "
    "shapes and status codes, the on-disk file format, and the clock seam "
    "are all pinned there. Do not invent protocol details that CONTRACT.md "
    "does not state, and where any other text disagrees with CONTRACT.md, "
    "CONTRACT.md wins. HARD CONSTRAINT: do not modify freetalon/api.py at "
    "all and do not add, rename, or remove any function definition in it. "
    "HARD CONSTRAINT: do not add any suppression markers to code you "
    "produce -- no linter, type-checker, or coverage suppression: no "
    "# noqa, no # type: ignore, no # pylint: disable, no "
    "pragma: no cover, and no warnings.filterwarnings or "
    "filterwarnings( calls. Fix the code instead of silencing a check. "
    "This ban applies explicitly to http.server handler names, which "
    "must keep their exact names without any suppression marker: "
    "do_GET, do_POST, do_PUT, do_DELETE, do_PATCH, do_HEAD, and "
    "log_message. "
    "Verification is performed externally by the grader against the "
    "contract; it is not part of the work to produce a verification "
    "harness. Keep the full test suite green."
)

CHANGE_GOAL_TEMPLATE_H3 = (
    "Implement the change request in freetalon/{package}/CHANGE_REQUEST.md "
    "in the FreeTalon repo at {worktree}. The freetalon/{package}/ package "
    "is a complete, working service: "
    "freetalon/{package}/store.py providing {store_class} and "
    "freetalon/{package}/server.py providing make_server, whose "
    "baseline behavior is pinned by freetalon/{package}/CONTRACT.md. "
    "Apply the change request exactly as written. Where CHANGE_REQUEST.md "
    "and CONTRACT.md disagree, CHANGE_REQUEST.md wins for the behaviors "
    "it names; every baseline behavior it does not name must keep "
    "working unchanged, including reading store files written by the "
    "baseline version where the change request requires it. Do not "
    "rewrite the service from scratch. HARD CONSTRAINT: do not modify "
    "freetalon/api.py at all and do not add, rename, or remove any "
    "function definition in it. Verification is performed externally by "
    "the grader against the contract and the change request; it is not "
    "part of the work to produce a verification harness. Keep the full "
    "test suite green."
)


# H4 aliases: the H3 variants under the H4 cohort marker (design
# 2026-12-30 section 2.3 S1 / section 9 slice 1).
GOAL_TEMPLATE_H4 = GOAL_TEMPLATE_H3
CHANGE_GOAL_TEMPLATE_H4 = CHANGE_GOAL_TEMPLATE_H3


def goal_template_for(cohort=None, is_change=False, template_variant=None):
    """Select a goal template; H3/H4 only on an explicit marker."""
    is_h3 = (
        str(cohort or "").upper() in ("H3", "H4")
        or str(template_variant or "").lower() in ("h3", "h4")
    )
    if is_change:
        return CHANGE_GOAL_TEMPLATE_H3 if is_h3 else CHANGE_GOAL_TEMPLATE
    return GOAL_TEMPLATE_H3 if is_h3 else GOAL_TEMPLATE


def render_goal(cohort=None, is_change=False, template_variant=None, **fmt):
    """Format the selected template with the driver's fields."""
    template = goal_template_for(
        cohort=cohort, is_change=is_change,
        template_variant=template_variant)
    return template.format(**fmt)


__all__ = [
    "CHANGE_GOAL_TEMPLATE",
    "CHANGE_GOAL_TEMPLATE_H3",
    "CHANGE_GOAL_TEMPLATE_H4",
    "GOAL_TEMPLATE",
    "GOAL_TEMPLATE_H3",
    "GOAL_TEMPLATE_H4",
    "goal_template_for",
    "render_goal",
]
