"""Think-stream visibility for the Ollama transport (model-shots
stream read, 2026-12-15).

Shot 1 of the model-shots track ran the incumbent think=1 and its
two best runs died on re-planner calls whose responses carried no
content. The stream read established why the failure was
undiagnosable: _call_ollama read only message.content, nothing in
freetalon/ read message.thinking, and the failed calls' raw
responses existed in no artifact — the harness discarded the
thinking stream unrecorded, so the record could not distinguish
"the model reasoned at length and never emitted content" from
"the model produced nothing usable."

The fix pinned here, in _call_ollama and the transport metadata:

1. RECORD — a response's thinking stream is persisted on the
   transport metadata (full text + length, alongside
   done_reason / eval_count / prompt_eval_count), so it lands on
   the attempt record like the rest of the metadata, for
   successful and failed calls alike.
2. NAMED OUTCOME — "thinking present, content empty" raises
   LLMThinkingOnlyError (an LLMBackendError subclass) carrying
   the measurements, instead of the generic empty-content error.
3. BUDGET — the caller's num_predict is the content budget: a
   think-on call carries it plus a capped reasoning allowance,
   and a thinking-only response earns exactly one think-off
   continuation call, carrying the recorded reasoning, that
   spends the caller's untouched budget where no reasoning runs.

think=False (the production default) is invariant throughout:
same payload, one call, same outcomes; recording is additive
only and adds keys solely when a thinking stream is present.

_post_json is mocked throughout: no GPU is touched.
"""
from __future__ import annotations

import unittest
from unittest import mock

from freetalon.orchestrator import intake as intake_module
from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import (
    LLMBackendError,
    LLMSettings,
    LLMThinkingOnlyError,
)

BASE = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)


def _settings(**overrides) -> LLMSettings:
    from dataclasses import replace

    return replace(BASE, **overrides)


def _response(content=None, thinking=None, **extra):
    message = {}
    if content is not None:
        message["content"] = content
    if thinking is not None:
        message["thinking"] = thinking
    return {"message": message, **extra}


class TestThinkingRecord(unittest.TestCase):
    def test_thinking_stream_recorded_with_metadata(self):
        fake = _response(
            content="{}",
            thinking="reasoning that preceded the answer",
            done_reason="stop",
            eval_count=42,
            prompt_eval_count=9001,
        )
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            result = intake_module._call_ollama(
                _settings(think=True), "sys", "user"
            )
        self.assertEqual(result, "{}")
        metadata = intake_module.last_transport_metadata()
        self.assertEqual(
            metadata["thinking"], "reasoning that preceded the answer"
        )
        self.assertEqual(
            metadata["thinking_chars"],
            len("reasoning that preceded the answer"),
        )
        self.assertEqual(metadata["done_reason"], "stop")
        self.assertEqual(metadata["eval_count"], 42)
        self.assertEqual(metadata["prompt_eval_count"], 9001)

    def test_no_thinking_stream_no_new_keys(self):
        fake = _response(
            content="{}",
            done_reason="stop",
            eval_count=42,
            prompt_eval_count=9001,
        )
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            intake_module._call_ollama(BASE, "sys", "user")
        self.assertEqual(
            intake_module.last_transport_metadata(),
            {
                "done_reason": "stop",
                "eval_count": 42,
                "prompt_eval_count": 9001,
            },
        )

    def test_attempt_record_carries_recorded_thinking(self):
        fake = _response(
            content="{}",
            thinking="recorded reasoning",
            done_reason="stop",
            eval_count=7,
            prompt_eval_count=11,
        )
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            intake_module._call_ollama(_settings(think=True), "sys", "user")
        records: list[dict] = []
        with planner_module.planner_attempt_sink(records.append):
            planner_module._record_planner_attempt(
                phase="replan_skeleton",
                attempt=1,
                outcome="accepted",
                response_text="{}",
                transport=intake_module.last_transport_metadata(),
            )
        self.assertEqual(
            records[0]["transport"]["thinking"], "recorded reasoning"
        )
        self.assertEqual(records[0]["transport"]["thinking_chars"], 18)


class TestThinkingOnlyOutcome(unittest.TestCase):
    def test_thinking_only_raises_named_error_with_evidence(self):
        fake = _response(
            content="",
            thinking="abc",
            done_reason="length",
            eval_count=100,
        )
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            with self.assertRaises(LLMThinkingOnlyError) as caught:
                intake_module._call_ollama(BASE, "sys", "user")
        # The named outcome remains a backend error for every
        # existing handler, and its message carries the evidence
        # into whatever record the caller builds from the failure.
        self.assertIsInstance(caught.exception, LLMBackendError)
        message = str(caught.exception)
        self.assertIn("thinking_chars=3", message)
        self.assertIn("done_reason='length'", message)
        self.assertIn("eval_count=100", message)
        # The evidence was recorded before the raise: the failed
        # call's reasoning is diagnosable from the record.
        metadata = intake_module.last_transport_metadata()
        self.assertEqual(metadata["thinking"], "abc")
        self.assertEqual(metadata["thinking_chars"], 3)

    def test_empty_without_thinking_stays_generic(self):
        fake = _response(content="", done_reason="stop", eval_count=0)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            with self.assertRaises(LLMBackendError) as caught:
                intake_module._call_ollama(BASE, "sys", "user")
        self.assertIs(type(caught.exception), LLMBackendError)
        self.assertEqual(
            str(caught.exception),
            "Ollama response did not include message.content text.",
        )


class TestThinkBudgetSplit(unittest.TestCase):
    def test_think_on_payload_adds_reasoning_allowance(self):
        fake = _response(content="ok", done_reason="stop", eval_count=5)
        settings = _settings(think=True, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ) as post_mock:
            intake_module._call_ollama(settings, "sys", "user")
        payload = post_mock.call_args[0][1]
        self.assertIs(payload["think"], True)
        self.assertEqual(
            payload["options"]["num_predict"],
            1000 + intake_module._THINK_TOKEN_ALLOWANCE,
        )
        self.assertEqual(post_mock.call_count, 1)

    def test_thinking_only_earns_one_think_off_continuation(self):
        thinking = "the full reasoning trace"
        first = _response(
            content="",
            thinking=thinking,
            done_reason="length",
            eval_count=5096,
        )
        second = _response(
            content='{"plan": true}', done_reason="stop", eval_count=300
        )
        settings = _settings(think=True, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", side_effect=[first, second]
        ) as post_mock:
            result = intake_module._call_ollama(settings, "sys", "user")
        self.assertEqual(result, '{"plan": true}')
        self.assertEqual(post_mock.call_count, 2)
        continuation = post_mock.call_args_list[1][0][1]
        # Thinking off, and the caller's own content budget — the
        # phase-1 allowance is stripped, so the answer phase
        # spends a budget no reasoning can consume.
        self.assertIs(continuation["think"], False)
        self.assertEqual(continuation["options"]["num_predict"], 1000)
        messages = continuation["messages"]
        self.assertEqual(len(messages), 4)
        self.assertEqual(
            messages[2],
            {"role": "assistant", "content": "", "thinking": thinking},
        )
        self.assertEqual(messages[3]["role"], "user")
        # The call's record carries both phases: the continuation's
        # own counters, the first call's reasoning, and the mark
        # that a continuation produced the answer.
        metadata = intake_module.last_transport_metadata()
        self.assertEqual(metadata["thinking"], thinking)
        self.assertEqual(metadata["eval_count"], 300)
        self.assertIs(metadata["think_continuation"], True)

    def test_continuation_without_content_raises_named_error(self):
        first = _response(
            content="",
            thinking="reasoning",
            done_reason="length",
            eval_count=5096,
        )
        second = _response(content="", done_reason="stop", eval_count=12)
        settings = _settings(think=True, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", side_effect=[first, second]
        ) as post_mock:
            with self.assertRaises(LLMThinkingOnlyError) as caught:
                intake_module._call_ollama(settings, "sys", "user")
        self.assertEqual(post_mock.call_count, 2)
        self.assertIn("continuation", str(caught.exception))
        self.assertIn("thinking_chars=9", str(caught.exception))

    def test_think_on_content_first_try_is_a_single_call(self):
        fake = _response(
            content="ok",
            thinking="brief reasoning",
            done_reason="stop",
            eval_count=50,
        )
        settings = _settings(think=True, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ) as post_mock:
            result = intake_module._call_ollama(settings, "sys", "user")
        self.assertEqual(result, "ok")
        self.assertEqual(post_mock.call_count, 1)


class TestThinkOffInvariance(unittest.TestCase):
    def test_think_off_payload_and_flow_unchanged(self):
        fake = _response(content="ok", done_reason="stop", eval_count=5)
        settings = _settings(think=False, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ) as post_mock:
            result = intake_module._call_ollama(settings, "sys", "user")
        self.assertEqual(result, "ok")
        self.assertEqual(post_mock.call_count, 1)
        payload = post_mock.call_args[0][1]
        self.assertIs(payload["think"], False)
        # No allowance at think=False: the ceiling is the caller's
        # exact value, as before this fix existed.
        self.assertEqual(payload["options"]["num_predict"], 1000)

    def test_think_off_thinking_only_names_outcome_without_continuation(
        self,
    ):
        # A model that ignores think=False and still returns a
        # thinking-only response gets the named outcome — but no
        # continuation and no second call: at the production
        # default the request flow is exactly one call, as before.
        fake = _response(
            content="",
            thinking="ignored the switch",
            done_reason="length",
            eval_count=1000,
        )
        settings = _settings(think=False, num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ) as post_mock:
            with self.assertRaises(LLMThinkingOnlyError):
                intake_module._call_ollama(settings, "sys", "user")
        self.assertEqual(post_mock.call_count, 1)

    def test_think_unset_payload_unchanged(self):
        fake = _response(content="ok", done_reason="stop", eval_count=5)
        settings = _settings(num_predict=1000)
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ) as post_mock:
            intake_module._call_ollama(settings, "sys", "user")
        payload = post_mock.call_args[0][1]
        self.assertNotIn("think", payload)
        self.assertEqual(payload["options"]["num_predict"], 1000)
        self.assertEqual(post_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
