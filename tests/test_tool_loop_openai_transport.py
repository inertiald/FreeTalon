"""QUEUE V leg-2: OpenAI-compatible transport for the tool loop.

CPU-only, scripted-stub tests: the transport seam (_post_chat_json in
the tool_loop namespace) is mocked, so no live endpoint is touched.
These prove the envelope, the tool-call mapping back to the loop's
message shape, the transport-metadata mapping the loop calibrates
from, backend selection in ToolLoopRunner.__init__, the deliberate
preflight skip, and the pool-profile context plumbing.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import tool_loop
from freetalon.orchestrator.intake import LLMSettings, last_transport_metadata
from freetalon.orchestrator.tool_loop import (
    COMPACT_AT_TOKENS,
    COMPACT_TO_TOKENS,
    MAX_REQUEST_TOKENS,
    NUM_CTX,
    TOOL_DEFINITIONS,
    ToolLoopConfig,
    ToolLoopRunner,
    _parse_tool_arguments,
)


def _openai_response(**overrides):
    response = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "read_files",
                                "arguments": '{"paths": ["SPEC.md"]}',
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 277, "completion_tokens": 26},
    }
    response.update(overrides)
    return response


class OpenAITransportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "SPEC.md").write_text("# spec\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, settings=None, **kw):
        return ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=settings
            or LLMSettings(
                backend="openai_compatible",
                base_url="http://127.0.0.1:8081",
                model="bms2-s22",
                api_key="test-key",
            ),
            trace_path=self.root / "trace.jsonl",
            **kw,
        )

    def test_envelope_posts_v1_chat_completions(self):
        runner = self._runner()
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=_openai_response()
        ) as post:
            runner._openai_chat(
                [{"role": "user", "content": "act"}],
                TOOL_DEFINITIONS,
                runner.settings,
            )
        url = post.call_args.args[0]
        self.assertEqual(url, "http://127.0.0.1:8081/v1/chat/completions")
        payload = post.call_args.args[1]
        self.assertEqual(payload["model"], "bms2-s22")
        self.assertEqual(payload["temperature"], 0.0)
        self.assertEqual(payload["max_tokens"], runner.settings.num_predict or 4096)
        self.assertEqual(payload["messages"], [{"role": "user", "content": "act"}])
        self.assertEqual(
            [t["function"]["name"] for t in payload["tools"]],
            [t["function"]["name"] for t in TOOL_DEFINITIONS],
        )
        headers = post.call_args.kwargs.get("headers") or {}
        self.assertEqual(headers.get("Authorization"), "Bearer test-key")

    def test_base_url_already_v1_not_doubled(self):
        runner = self._runner(
            settings=LLMSettings(
                backend="openai_compatible",
                base_url="http://localhost:8000/v1",
                model="m",
            )
        )
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=_openai_response()
        ) as post:
            runner._openai_chat(
                [{"role": "user", "content": "act"}], [], runner.settings
            )
        self.assertEqual(
            post.call_args.args[0], "http://localhost:8000/v1/chat/completions"
        )

    def test_tool_call_parse_back_to_loop_shape(self):
        runner = self._runner()
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=_openai_response()
        ):
            message = runner._openai_chat(
                [{"role": "user", "content": "act"}],
                TOOL_DEFINITIONS,
                runner.settings,
            )
        self.assertEqual(message["content"], "")
        calls = message["tool_calls"]
        self.assertEqual(len(calls), 1)
        fn = calls[0]["function"]
        self.assertEqual(fn["name"], "read_files")
        args, err = _parse_tool_arguments(fn["name"], fn["arguments"])
        self.assertIsNone(err)
        self.assertEqual(args, {"paths": ["SPEC.md"]})
        self.assertEqual(calls[0].get("id"), "call_1")

    def test_metadata_maps_usage_and_finish_reason(self):
        runner = self._runner()
        response = _openai_response()
        response["choices"][0]["finish_reason"] = "length"
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=response
        ):
            runner._openai_chat(
                [{"role": "user", "content": "act"}],
                TOOL_DEFINITIONS,
                runner.settings,
            )
        self.assertEqual(runner._last_done_reason, "length")
        self.assertEqual(runner._last_actual_input_tokens, 277)
        metadata = last_transport_metadata()
        self.assertEqual(metadata.get("prompt_eval_count"), 277)
        self.assertEqual(metadata.get("eval_count"), 26)
        self.assertEqual(metadata.get("done_reason"), "length")

    def test_backend_selection_in_init(self):
        openai_runner = self._runner()
        self.assertEqual(openai_runner.chat_fn, openai_runner._openai_chat)
        ollama_runner = ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            trace_path=self.root / "trace2.jsonl",
        )
        self.assertEqual(ollama_runner.chat_fn, ollama_runner._ollama_chat)

    def test_preflight_skipped_for_openai_backend(self):
        runner = self._runner()
        with mock.patch.object(
            tool_loop,
            "preflight_model_fit",
            side_effect=AssertionError("preflight must be skipped"),
        ), mock.patch.object(
            tool_loop, "_post_chat_json", return_value=_openai_response()
        ):
            message = runner._openai_chat(
                [{"role": "user", "content": "act"}],
                TOOL_DEFINITIONS,
                runner.settings,
            )
        self.assertIn("tool_calls", message)

    def test_pool_profile_ctx_plumbing_from_settings(self):
        runner = self._runner(
            settings=LLMSettings(
                backend="openai_compatible",
                base_url="http://127.0.0.1:8081",
                model="bms2-s22",
                num_ctx=131072,
            )
        )
        self.assertEqual(runner.config.num_ctx, 131072)
        self.assertEqual(runner.settings.num_ctx, 131072)
        self.assertGreater(runner.config.max_request_tokens, MAX_REQUEST_TOKENS)
        self.assertLess(runner.config.max_request_tokens, 131072)
        self.assertGreater(runner.config.compact_at_tokens, COMPACT_AT_TOKENS)
        self.assertLess(
            runner.config.compact_to_tokens, runner.config.compact_at_tokens
        )
        self.assertLess(
            runner.config.compact_at_tokens, runner.config.max_request_tokens
        )

    def test_default_ctx_plumbing_unchanged(self):
        runner = ToolLoopRunner(
            self.root,
            "Build the thing per SPEC.md",
            settings=LLMSettings(model="stub"),
            trace_path=self.root / "trace3.jsonl",
        )
        self.assertEqual(runner.config.num_ctx, NUM_CTX)
        self.assertEqual(runner.config.max_request_tokens, MAX_REQUEST_TOKENS)
        self.assertEqual(runner.config.compact_at_tokens, COMPACT_AT_TOKENS)
        self.assertEqual(runner.config.compact_to_tokens, COMPACT_TO_TOKENS)

    def test_explicit_config_wins_over_settings_num_ctx(self):
        runner = self._runner(
            settings=LLMSettings(
                backend="openai_compatible",
                base_url="http://127.0.0.1:8081",
                model="bms2-s22",
                num_ctx=131072,
            ),
            config=ToolLoopConfig(num_ctx=9999),
        )
        self.assertEqual(runner.config.num_ctx, 9999)
        self.assertEqual(runner.settings.num_ctx, 9999)

    def test_tool_messages_carry_matching_tool_call_id(self):
        runner = self._runner()
        messages = [
            {"role": "user", "content": "act"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "read_files",
                            "arguments": {"paths": ["SPEC.md"]},
                        },
                    }
                ],
            },
            {"role": "tool", "tool_name": "read_files", "content": "spec body"},
        ]
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value=_openai_response()
        ) as post:
            runner._openai_chat(messages, TOOL_DEFINITIONS, runner.settings)
        sent = post.call_args.args[1]["messages"]
        assistant = sent[1]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(assistant["tool_calls"][0]["type"], "function")
        self.assertIsInstance(
            assistant["tool_calls"][0]["function"]["arguments"], str
        )
        tool_msg = sent[2]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_1")
        self.assertEqual(tool_msg["content"], "spec body")

    def test_missing_choices_raises_backend_error(self):
        runner = self._runner()
        with mock.patch.object(
            tool_loop, "_post_chat_json", return_value={"unexpected": True}
        ):
            with self.assertRaises(RuntimeError):
                runner._openai_chat(
                    [{"role": "user", "content": "act"}],
                    TOOL_DEFINITIONS,
                    runner.settings,
                )


if __name__ == "__main__":
    unittest.main()
