"""H4-C1 pinning tests: no-suppression clause in both prompt surfaces.

H4 follow-up C priced 2/8 draws (2/5 server-writing draws)
disqualified for added suppression markers the prompt never banned.
H4-C1 adds one explicit clause to GOAL_TEMPLATE_H3 and mirrors it in
the tool-loop SYSTEM_PROMPT, naming every pattern audited by
freetalon.screening.holdout.diffaudit.SUPPRESSION_PATTERNS and the
http.server handler names those markers were attached to.
Prompt-text only; no write-time guard is built here.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.tool_loop import SYSTEM_PROMPT
from freetalon.screening.holdout.goal_templates import (
    GOAL_TEMPLATE_H3,
    GOAL_TEMPLATE_H4,
)

# Every audited suppression pattern, as literal prompt text.
SUPPRESSION_TOKENS = (
    "# noqa",
    "# type: ignore",
    "# pylint: disable",
    "pragma: no cover",
    "warnings.filterwarnings",
    "filterwarnings(",
)

# http.server handler names explicitly included in the clause.
HANDLER_NAMES = (
    "do_GET",
    "do_POST",
    "do_PUT",
    "do_DELETE",
    "do_PATCH",
    "do_HEAD",
    "log_message",
)


class NoSuppressionClauseTests(unittest.TestCase):
    def test_goal_template_h3_names_all_suppression_patterns(self):
        for token in SUPPRESSION_TOKENS:
            self.assertIn(token, GOAL_TEMPLATE_H3)

    def test_goal_template_h3_names_all_handler_names(self):
        for name in HANDLER_NAMES:
            self.assertIn(name, GOAL_TEMPLATE_H3)

    def test_goal_template_h4_alias_carries_clause(self):
        self.assertIs(GOAL_TEMPLATE_H4, GOAL_TEMPLATE_H3)
        for token in SUPPRESSION_TOKENS:
            self.assertIn(token, GOAL_TEMPLATE_H4)

    def test_system_prompt_names_all_suppression_patterns(self):
        for token in SUPPRESSION_TOKENS:
            self.assertIn(token, SYSTEM_PROMPT)

    def test_system_prompt_names_all_handler_names(self):
        for name in HANDLER_NAMES:
            self.assertIn(name, SYSTEM_PROMPT)

    def test_both_surfaces_say_suppression(self):
        self.assertIn("suppression", GOAL_TEMPLATE_H3.lower())
        self.assertIn("suppression", SYSTEM_PROMPT.lower())


if __name__ == "__main__":
    unittest.main()
