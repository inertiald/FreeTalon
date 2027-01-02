"""Hermetic unit tests for OpenAI-compatible SSE streaming transport in intake.py.

Closes the QUEUE V leg-2 POOL-TRANSPORT DEFECT (BOARD.md §6 INTAKE 2026-12-28):
slow-but-healthy pool generation (~1.4-2 tok/s) exceeding a single non-streaming
request timeout now streams SSE chunks so each token resets the socket idle
timeout, while genuine mid-stream stalls still raise LLMTimeoutError promptly.
"""

from __future__ import annotations

import http.server
import json
import os
import threading
import time
import unittest
from unittest import mock

from freetalon.orchestrator import intake
from freetalon.orchestrator.intake import (
    LLMBackendError,
    LLMSettings,
    LLMTimeoutError,
    _assemble_openai_sse_chunks,
    _post_chat_json,
    call_llm,
)


class _ScriptedOpenAIServer:
    """Local ThreadingHTTPServer serving scripted /v1/chat/completions replies."""

    def __init__(self, handler_fn):
        self.received_payloads: list[dict] = []
        self.received_headers: list[dict[str, str]] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                outer.received_payloads.append(payload)
                outer.received_headers.append(
                    {k.lower(): v for k, v in self.headers.items()}
                )
                handler_fn(self, payload)

            def log_message(self, format, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("localhost", 0), _Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://localhost:{self.port}/v1"
        self.chat_url = f"{self.base_url}/chat/completions"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    def __enter__(self) -> "_ScriptedOpenAIServer":
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._server.shutdown()
        self._thread.join(timeout=3.0)
        self._server.server_close()
        if self._thread.is_alive():
            raise AssertionError("HTTP server thread did not stop cleanly")


class OpenAISSETransportTests(unittest.TestCase):
    def setUp(self) -> None:
        intake._TIMEOUT_REISSUE_COUNTS.clear()

    def tearDown(self) -> None:
        intake._TIMEOUT_REISSUE_COUNTS.clear()

    def test_slow_drip_sse_beats_per_chunk_timeout_while_non_streaming_times_out(self) -> None:
        """Total generation ~0.48s > timeout 0.25s: SSE succeeds, non-stream fails."""

        def handler(req: http.server.BaseHTTPRequestHandler, payload: dict) -> None:
            tokens = ["Hello", ",", " ", "world", "!", ""]
            if payload.get("stream"):
                req.send_response(200)
                req.send_header("Content-Type", "text/event-stream")
                req.end_headers()
                req.wfile.write(b": keep-alive\n\n")
                req.wfile.flush()
                for i, tok in enumerate(tokens):
                    time.sleep(0.08)
                    chunk = {
                        "id": "chatcmpl-slow",
                        "model": "bms2-s22",
                        "choices": [
                            {
                                "index": 0,
                                "delta": (
                                    {"role": "assistant", "content": tok}
                                    if i == 0
                                    else {"content": tok}
                                ),
                                "finish_reason": "stop" if i == len(tokens) - 1 else None,
                            }
                        ],
                    }
                    req.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                    req.wfile.flush()
                usage_chunk = {
                    "id": "chatcmpl-slow",
                    "choices": [],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 5},
                }
                req.wfile.write(f"data: {json.dumps(usage_chunk)}\n\n".encode("utf-8"))
                req.wfile.write(b"data: [DONE]\n\n")
                req.wfile.flush()
            else:
                time.sleep(0.48)
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "Hello, world!"},
                            }
                        ]
                    }
                ).encode("utf-8")
                try:
                    req.send_response(200)
                    req.send_header("Content-Type", "application/json")
                    req.send_header("Content-Length", str(len(body)))
                    req.end_headers()
                    req.wfile.write(body)
                except BrokenPipeError:
                    pass

        with _ScriptedOpenAIServer(handler) as srv:
            # Non-streaming (opt-out) reproduces the QUEUE V leg-2 timeout.
            with mock.patch.dict(os.environ, {"FREETALON_OPENAI_STREAM": "0"}):
                with self.assertRaises(LLMTimeoutError):
                    _post_chat_json(
                        srv.chat_url,
                        {"model": "bms2-s22", "messages": [{"role": "user", "content": "hi"}]},
                        timeout_seconds=0.25,
                    )

            # Default SSE streaming completes cleanly under the exact same 0.25s timeout.
            caller_payload = {
                "model": "bms2-s22",
                "messages": [{"role": "user", "content": "hi"}],
            }
            with mock.patch.dict(os.environ, {"FREETALON_OPENAI_STREAM": "1"}):
                result = _post_chat_json(
                    srv.chat_url, caller_payload, timeout_seconds=0.25
                )

            self.assertNotIn("stream", caller_payload)
            self.assertTrue(srv.received_payloads[-1].get("stream"))
            self.assertEqual(
                srv.received_payloads[-1].get("stream_options"),
                {"include_usage": True},
            )
            self.assertEqual(
                srv.received_headers[-1].get("accept"), "text/event-stream"
            )
            self.assertEqual(
                result["choices"][0]["message"]["content"], "Hello, world!"
            )
            self.assertEqual(result["choices"][0]["finish_reason"], "stop")
            self.assertEqual(
                result["usage"], {"prompt_tokens": 120, "completion_tokens": 5}
            )

    def test_mid_stream_stall_still_raises_llm_timeout_error(self) -> None:
        """A genuinely wedged server that stops sending chunks still times out."""

        def handler(req: http.server.BaseHTTPRequestHandler, payload: dict) -> None:
            req.send_response(200)
            req.send_header("Content-Type", "text/event-stream")
            req.end_headers()
            chunk = {
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "partial"}}]
            }
            req.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            req.wfile.flush()
            time.sleep(0.55)

        with _ScriptedOpenAIServer(handler) as srv:
            with self.assertRaises(LLMTimeoutError):
                _post_chat_json(
                    srv.chat_url,
                    {"model": "bms2-s22", "messages": [{"role": "user", "content": "stall"}]},
                    timeout_seconds=0.15,
                )

    def test_tool_calls_delta_reassembly_across_multiple_calls(self) -> None:
        """Split OpenAI tool_call deltas reassemble into exact non-streaming shape."""
        chunks = [
            {
                "id": "chatcmpl-tc",
                "model": "bms2-s22",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "read_", "arguments": '{"paths": ['},
                                }
                            ],
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"name": "files", "arguments": '"SPEC.md"]}'},
                                },
                                {
                                    "index": 1,
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {"name": "run_shell", "arguments": '{"cmd": "ls"}'},
                                },
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 512, "completion_tokens": 38},
            },
        ]
        assembled = _assemble_openai_sse_chunks(chunks)
        choice = assembled["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        msg = choice["message"]
        self.assertEqual(msg["role"], "assistant")
        self.assertEqual(msg["content"], "")
        self.assertEqual(len(msg["tool_calls"]), 2)
        self.assertEqual(msg["tool_calls"][0]["id"], "call_1")
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "read_files")
        self.assertEqual(
            json.loads(msg["tool_calls"][0]["function"]["arguments"]),
            {"paths": ["SPEC.md"]},
        )
        self.assertEqual(msg["tool_calls"][1]["id"], "call_2")
        self.assertEqual(msg["tool_calls"][1]["function"]["name"], "run_shell")
        self.assertEqual(
            json.loads(msg["tool_calls"][1]["function"]["arguments"]),
            {"cmd": "ls"},
        )
        self.assertEqual(
            assembled["usage"], {"prompt_tokens": 512, "completion_tokens": 38}
        )

    def test_llamacpp_timings_synthesizes_usage_when_usage_omitted(self) -> None:
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "timings": {"prompt_n": 312, "predicted_n": 45},
            }
        ]
        assembled = _assemble_openai_sse_chunks(chunks)
        self.assertEqual(
            assembled["usage"], {"prompt_tokens": 312, "completion_tokens": 45}
        )

    def test_plain_json_fallback_when_server_ignores_stream_flag(self) -> None:
        """If an OpenAI server replies with application/json, parse seamlessly."""

        def handler(req: http.server.BaseHTTPRequestHandler, payload: dict) -> None:
            body = json.dumps(
                {
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "plain-json-ok"},
                        }
                    ]
                }
            ).encode("utf-8")
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.send_header("Content-Length", str(len(body)))
            req.end_headers()
            req.wfile.write(body)

        with _ScriptedOpenAIServer(handler) as srv:
            settings = LLMSettings(
                backend="openai_compatible",
                base_url=srv.base_url,
                model="bms2-s22",
                timeout_seconds=5.0,
            )
            text = call_llm("sys", "usr", settings=settings)
            self.assertEqual(text, "plain-json-ok")

    def test_sse_mid_stream_error_and_empty_stream_raise_backend_error(self) -> None:
        with self.assertRaises(LLMBackendError) as ctx1:
            _assemble_openai_sse_chunks([{"error": {"message": "slot wedged"}}])
        self.assertIn("slot wedged", str(ctx1.exception))

        with self.assertRaises(LLMBackendError):
            _assemble_openai_sse_chunks([])

        with self.assertRaises(LLMBackendError):
            _assemble_openai_sse_chunks([{"choices": []}])

    def test_explicit_stream_false_and_ollama_untouched(self) -> None:
        self.assertFalse(
            intake._should_stream_openai_chat(
                "http://localhost:8081/v1/chat/completions", {"stream": False}
            )
        )
        self.assertFalse(
            intake._should_stream_openai_chat(
                "http://localhost:11434/api/chat", {"model": "bms2-s22"}
            )
        )
        self.assertTrue(
            intake._should_stream_openai_chat(
                "http://localhost:8081/v1/chat/completions", {"model": "bms2-s22"}
            )
        )


if __name__ == "__main__":
    unittest.main()
