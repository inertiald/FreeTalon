"""Tests for tracker #184 P6 -- content-surface bounds.

Audit surfaces #21 (content voice drafts, generator.py) and #22
(content vision descriptions, vision.py) carried no repetition
census and, for drafts, no length bound at all. P6 installs the
P5 shared census (llm_guards.response_repetition_census) on every
response on both surfaces plus a draft length bound
(MAX_DRAFT_CHARS) in the shared bound_draft path every draft
output passes through. No grammar: free text is the product.
Vision keeps its existing cap_words bound; its census runs on the
RAW reply, before that cap could truncate a loop into silence.
"""

from __future__ import annotations

import struct
import unittest

from freetalon.content.generator import (
    MAX_DRAFT_CHARS,
    ContentGenerator,
    bound_draft,
)
from freetalon.content.queue_client import ContentQueueError
from freetalon.content.vision import MAX_DESCRIPTION_WORDS, make_ollama_vision
from freetalon.orchestrator.intake import LLMSettings

_PARAGRAPH = (
    "The pit lane wakes before the sun does, generators humming under "
    "a grey sky while the first cars roll off their trailers and the "
    "crews check pressures one more time in the cold morning air. "
    "Nobody is in a hurry yet, and that is exactly the feeling the "
    "whole day will be measured against once the sessions begin. "
)


def _loop_text(repeats: int = 20) -> str:
    return _PARAGRAPH * repeats


def _healthy_long_text() -> str:
    return " ".join(f"word{i}" for i in range(1200))


def _png_bytes(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


class FakePostJson:
    def __init__(self, response):
        self._response = response
        self.calls = []

    def __call__(self, url, payload, timeout_seconds=None):
        self.calls.append((url, payload, timeout_seconds))
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _vision_settings() -> LLMSettings:
    return LLMSettings(model="gemma3:27b", timeout_seconds=600.0, temperature=0.2, num_ctx=8192)


def _entry(outputs):
    return {"id": "e1", "blurb": "Shakedown day.", "outputs": outputs, "media": []}


class BoundDraftTests(unittest.TestCase):
    def test_healthy_draft_passes_cleaned(self):
        self.assertEqual(bound_draft("  A short draft.  "), "A short draft.")

    def test_looping_draft_rejected_with_census_prefix(self):
        with self.assertRaises(ContentQueueError) as ctx:
            bound_draft(_loop_text())
        self.assertIn("repetition_census:[content_draft]", str(ctx.exception))

    def test_overlong_non_repeating_draft_rejected_by_length_bound(self):
        text = " ".join(f"w{i:04d}" for i in range(1500))
        self.assertGreater(len(text), MAX_DRAFT_CHARS)
        with self.assertRaises(ContentQueueError) as ctx:
            bound_draft(text)
        self.assertIn("draft bound", str(ctx.exception))

    def test_draft_just_under_bound_passes(self):
        text = " ".join(f"w{i:04d}" for i in range(1300))
        self.assertLessEqual(len(text), MAX_DRAFT_CHARS)
        self.assertEqual(bound_draft(text), text)

    def test_bound_is_the_named_constant(self):
        self.assertEqual(MAX_DRAFT_CHARS, 8000)


class GenerateDraftsTests(unittest.TestCase):
    def test_healthy_blog_draft_still_drafts(self):
        gen = ContentGenerator(object(), lambda sys, user: "# Dawn\n\nA fine morning.")
        drafts, _treated, _frames = gen.generate_drafts(_entry(["blog"]))
        self.assertEqual(drafts["blog"], "# Dawn\n\nA fine morning.")

    def test_looping_blog_draft_fails_the_entry(self):
        gen = ContentGenerator(object(), lambda sys, user: _loop_text())
        with self.assertRaises(ContentQueueError) as ctx:
            gen.generate_drafts(_entry(["blog"]))
        self.assertIn("repetition_census:[content_draft]", str(ctx.exception))

    def test_looping_youtube_draft_fails_before_parse(self):
        gen = ContentGenerator(object(), lambda sys, user: _loop_text())
        with self.assertRaises(ContentQueueError) as ctx:
            gen.generate_drafts(_entry(["youtube"]))
        self.assertIn("repetition_census:[content_draft]", str(ctx.exception))

    def test_healthy_youtube_draft_still_parses(self):
        raw = "TITLE: Dawn Patrol\n\nTwo paragraphs about the morning session follow here."
        gen = ContentGenerator(object(), lambda sys, user: raw)
        drafts, _treated, _frames = gen.generate_drafts(_entry(["youtube"]))
        self.assertEqual(drafts["youtube"]["title"], "Dawn Patrol")


class VisionCensusTests(unittest.TestCase):
    def test_looping_vision_reply_rejected_before_word_cap(self):
        post = FakePostJson({"message": {"content": _loop_text()}})
        describe = make_ollama_vision(_vision_settings(), post_json=post)
        with self.assertRaises(ContentQueueError) as ctx:
            describe(_png_bytes(8, 8))
        self.assertIn("repetition_census:[content_vision]", str(ctx.exception))

    def test_healthy_long_vision_reply_clean_and_capped(self):
        post = FakePostJson({"message": {"content": _healthy_long_text()}})
        describe = make_ollama_vision(_vision_settings(), post_json=post)
        result = describe(_png_bytes(8, 8))
        self.assertEqual(len(result.split()), MAX_DESCRIPTION_WORDS)


if __name__ == "__main__":
    unittest.main()
