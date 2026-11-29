"""Anchor-grounding retry (2026-11-29): one fresh-content retry
for a scoped edit whose search text is not found.

The held-out screening's 16 runs at b99696e measured 3
planner-emission failures, 2 of them one class: a scoped edit's
search text rejected not_found at validation. The B5 trace shows
the mechanism — an earlier node's accepted edit changed the
target (added `import re` to store.py's import block) after the
content the filling node was shown had been captured: the
caller's standing source reads unmaterialized priors, so an
edit-form earlier fill is invisible to it, and the model anchored
faithfully against stale text.

Behind FREETALON_ANCHOR_RETRY_ENABLED (default off), the first
not_found rejection whose re-read current content differs from
the content shown earns ONE retry carrying the re-read content
and an explicit anchor-miss note; the retry attempt's planner
record carries the anchor_retry fill note so screening can count
saves against deaths.

Tested here at the levels it operates:

- the flag's env parsing (the critic/formatter truthy style);
- the not_found predicate over materializer rejection text;
- the re-read: priors materialized in plan order over disk;
- _fill_node_payload with a mocked call_llm in the B5 shape:
  miss -> retry with fresh content -> accepted (a save); miss ->
  retry -> miss -> the ordinary clean failure (a death); a miss
  on the last budgeted attempt extends the cap by exactly one;
  flag off, the stale content is re-shown and no retry path is
  taken; a miss against unchanged content is an ordinary miscopy
  and earns no anchor retry even with the flag on.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _ANCHOR_RETRY_FILL_NOTE,
    _anchor_retry_enabled,
    _current_target_source,
    _fill_node_payload,
    _scoped_edit_not_found,
)

# The file as it stands on disk — and as the filling node is
# shown it (the caller's standing source cannot see the earlier
# edit-form fill, so this stale text is what it captures).
V1 = "import json\n\n\nclass Store:\n    def load(self):\n        return {}\n"
# The file as validation judges it: node-2's accepted edit has
# already added `import re` to the import block.
V2 = (
    "import json\nimport re\n\n\nclass Store:\n"
    "    def load(self):\n        return {}\n"
)
PRIOR_EDIT = {"search": "import json\n", "replace": "import json\nimport re\n"}
# Anchored faithfully against V1: occurs there exactly once,
# and — with `import re` now standing in the block — not at all
# in V2.
STALE_EDIT = {
    "search": "import json\n\n\nclass Store:",
    "replace": "import json\n\n\nclass Store:\n    version = 2",
}
# Anchored against the re-read V2.
FRESH_EDIT = {
    "search": "import json\nimport re\n\n\nclass Store:",
    "replace": "import json\nimport re\n\n\nclass Store:\n    version = 2",
}
# Occurs twice in V2 ("import json", "import re"): an ambiguous
# rejection, never a stale-anchor candidate.
AMBIGUOUS_EDIT = {"search": "import", "replace": "import os  # patched"}
# Absent from every version of the file: a plain miscopy.
ABSENT_EDIT = {"search": "no such text anywhere\n", "replace": "x\n"}


@contextlib.contextmanager
def _flag(value):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_ANCHOR_RETRY_ENABLED", None)
        if value is not None:
            os.environ["FREETALON_ANCHOR_RETRY_ENABLED"] = value
        yield


def _prior_dict(target: Path) -> dict:
    return {
        "id": "node-2",
        "objective": "Add the re import store.py needs.",
        "assigned_claw": "scaffold",
        "inputs": {"file_path": str(target), "edits": [PRIOR_EDIT]},
    }


def _node(target: Path) -> PlanNode:
    return PlanNode(
        id="node-3",
        objective="Record the store version on the class.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "edit"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


class AnchorRetryFlagTests(unittest.TestCase):
    def test_env_parsing_matches_the_house_switch_style(self) -> None:
        with _flag(None):
            self.assertFalse(_anchor_retry_enabled())
        for truthy in ("1", "true", "TRUE", "yes", "on", " On "):
            with _flag(truthy):
                self.assertTrue(_anchor_retry_enabled(), truthy)
        for falsy in ("0", "false", "off", "", "banana"):
            with _flag(falsy):
                self.assertFalse(_anchor_retry_enabled(), falsy)


class AnchorRetryHelperTests(unittest.TestCase):
    def test_not_found_predicate_reads_the_materializer_text(self) -> None:
        rejection = (
            "1. Planner node 'node-3' has scoped edits for "
            "'store.py' that do not apply (not_found): a search "
            "text does not occur in the content: 'import json'"
        )
        self.assertTrue(_scoped_edit_not_found([rejection]))
        self.assertFalse(
            _scoped_edit_not_found(
                ["scoped edits that do not apply (ambiguous): x"]
            )
        )
        self.assertFalse(_scoped_edit_not_found(["some other error"]))
        self.assertFalse(_scoped_edit_not_found([]))

    def test_current_target_source_materializes_priors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "store.py"
            target.write_text(V1, encoding="utf-8")
            # No priors: the file on disk is the current content.
            self.assertEqual(
                _current_target_source(str(target), [], tmp), V1
            )
            # The earlier edit-form fill materializes over disk.
            self.assertEqual(
                _current_target_source(
                    str(target), [_prior_dict(target)], tmp
                ),
                V2,
            )
            # A prior that no longer materializes: nothing
            # trustworthy to show.
            broken = _prior_dict(target)
            broken["inputs"] = {
                "file_path": str(target),
                "edits": [ABSENT_EDIT],
            }
            self.assertIsNone(
                _current_target_source(str(target), [broken], tmp)
            )


class AnchorRetryFillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.target = Path(self.root) / "store.py"
        self.target.write_text(V1, encoding="utf-8")
        self.node = _node(self.target)
        self.priors = [_prior_dict(self.target)]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_fill(self, responses, *, priors=None):
        prompts: list[str] = []
        records: list[dict] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return responses[len(prompts) - 1]

        def fake_record(**kwargs):
            records.append(kwargs)

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=fake_record,
        ):
            try:
                candidate, used = _fill_node_payload(
                    self.node,
                    "edit",
                    settings=None,
                    skeleton_json="[]",
                    obligations="",
                    spec_section="",
                    inventory_section="",
                    existing_source=V1,
                    prior_dicts=self.priors if priors is None else priors,
                    repo_root=self.root,
                    goal_text="goal",
                    attempt_phase="content_fill",
                )
            except LLMResponseError as exc:
                return None, None, prompts, records, str(exc)
        return candidate, used, prompts, records, None

    @staticmethod
    def _marked(records) -> list[dict]:
        return [
            record
            for record in records
            if any(
                note.startswith("anchor_retry:")
                for note in record.get("fill_notes") or ()
            )
        ]

    def test_miss_retries_with_fresh_content_and_saves(self) -> None:
        responses = [
            json.dumps({"edits": [STALE_EDIT]}),
            json.dumps({"edits": [FRESH_EDIT]}),
        ]
        with _flag("1"):
            candidate, used, prompts, records, error = self._run_fill(
                responses
            )
        self.assertIsNone(error)
        self.assertEqual(used, 2)
        self.assertEqual(candidate["inputs"].get("edits"), [FRESH_EDIT])
        # The first prompt showed the stale content, as today.
        self.assertIn(V1, prompts[0])
        self.assertNotIn("ANCHOR RETRY", prompts[0])
        # The retry prompt carries the note and the re-read
        # current content — the V2 import block, not V1's.
        self.assertIn("ANCHOR RETRY", prompts[1])
        self.assertIn("not found", prompts[1])
        self.assertIn(V2, prompts[1])
        # Exactly one record is marked: the retry attempt's,
        # accepted — a save, in screening's counting.
        marked = self._marked(records)
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["attempt"], 2)
        self.assertEqual(marked[0]["outcome"], "accepted")
        self.assertIn(_ANCHOR_RETRY_FILL_NOTE, marked[0]["fill_notes"])

    def test_retry_miss_again_fails_cleanly(self) -> None:
        responses = [json.dumps({"edits": [STALE_EDIT]})] * 3
        with _flag("true"):
            candidate, used, prompts, records, error = self._run_fill(
                responses
            )
        self.assertIsNone(candidate)
        # The ordinary budget: the retry spent attempt 2, the
        # fill died on attempt 3, no fourth call was made.
        self.assertEqual(len(prompts), 3)
        self.assertIn("ANCHOR RETRY", prompts[1])
        self.assertNotIn("ANCHOR RETRY", prompts[2])
        self.assertIn("failed after 3 attempts", error)
        self.assertIn("not_found", error)
        # One marked record only — the retry attempt, rejected:
        # a death, in screening's counting.
        marked = self._marked(records)
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["attempt"], 2)
        self.assertEqual(marked[0]["outcome"], "rejected")

    def test_miss_on_last_attempt_extends_the_cap_once(self) -> None:
        responses = [
            json.dumps({"edits": [AMBIGUOUS_EDIT]}),
            json.dumps({"edits": [AMBIGUOUS_EDIT]}),
            json.dumps({"edits": [STALE_EDIT]}),
            json.dumps({"edits": [FRESH_EDIT]}),
        ]
        with _flag("on"):
            candidate, used, prompts, records, error = self._run_fill(
                responses
            )
        self.assertIsNone(error)
        # Attempts 1-2 died ambiguous (no anchor retry — not the
        # stale-anchor class), attempt 3 missed not_found with
        # the budget spent, and the one extension carried the
        # fresh-content retry that saved the fill.
        self.assertEqual(used, 4)
        self.assertNotIn("ANCHOR RETRY", prompts[1])
        self.assertNotIn("ANCHOR RETRY", prompts[2])
        self.assertIn("ANCHOR RETRY", prompts[3])
        marked = self._marked(records)
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["attempt"], 4)

    def test_flag_off_takes_no_retry_path(self) -> None:
        responses = [json.dumps({"edits": [STALE_EDIT]})] * 3
        with _flag(None):
            candidate, used, prompts, records, error = self._run_fill(
                responses
            )
        self.assertIsNone(candidate)
        self.assertEqual(len(prompts), 3)
        # Every retry re-shows the stale content and the plain
        # rejection, exactly as before the fix existed.
        for prompt in prompts:
            self.assertNotIn("ANCHOR RETRY", prompt)
            self.assertNotIn(V2, prompt)
        self.assertIn(V1, prompts[1])
        self.assertEqual(self._marked(records), [])
        self.assertIn("failed after 3 attempts", error)

    def test_unchanged_content_miss_is_an_ordinary_miscopy(self) -> None:
        responses = [json.dumps({"edits": [ABSENT_EDIT]})] * 3
        with _flag("1"):
            candidate, used, prompts, records, error = self._run_fill(
                responses, priors=[]
            )
        self.assertIsNone(candidate)
        # The re-read content is the content already shown, so
        # no anchor retry is spent: three ordinary attempts.
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertNotIn("ANCHOR RETRY", prompt)
        self.assertEqual(self._marked(records), [])
        self.assertIn("failed after 3 attempts", error)


if __name__ == "__main__":
    unittest.main()
