# Self-Pulled Board Defect: OpenAI-Compatible SSE Streaming Transport (PR #36)
- **Status:** `READY_FOR_REVIEW`
- **Branch:** `dev/ledger-pool-sse-transport-2027-01-01`
- **Head SHA:** `7efd0eaeb57bb81c2f116f5f1e6806666853948e`
- **PR:** https://github.com/inertiald/FreeTalon/pull/36
- **Source:** `BOARD.md` §6 INTAKE (2026-12-28: `POOL-TRANSPORT DEFECT — QUEUE V leg 2 terminal 0/4`)
- **Date:** 2027-01-01 03:50 PT

## Scope (100% Disjoint from PRs #25–#35)
- `freetalon/orchestrator/intake.py`:
  - Adds `_openai_stream_enabled()`, `_should_stream_openai_chat()`, `_assemble_openai_sse_chunks()`, and `_read_openai_sse_response()`.
  - `_post_chat_json` upgrades OpenAI-compatible `/chat/completions` calls to SSE streaming (`stream=True`, `stream_options={"include_usage": True}`) on a shallow copy of `payload` (opt-out via `FREETALON_OPENAI_STREAM=0` or explicit `"stream": False`; INTAKE #32 `_timeout_reissue_key` uses the caller's original payload; Ollama `/api/chat` is untouched).
  - Line-by-line SSE reading resets the per-read socket idle timeout on every arriving token chunk or `: keep-alive` comment so slow-but-healthy ~1.4–2 tok/s pool turns complete cleanly, while genuine mid-stream wedges still raise `LLMTimeoutError`.
  - Reassembles SSE deltas (`role`, `content`, `reasoning_content`/`thinking`, index-keyed split `tool_calls`, `finish_reason`, `usage`, and llama.cpp `timings` -> `usage` fallback) into the exact non-streaming OpenAI dict shape; falls back seamlessly to plain JSON when a server returns `application/json`.
- `tests/test_openai_sse_transport.py`:
  - 7 hermetic `unittest` cases including a real local `ThreadingHTTPServer` proving slow-drip SSE (`~0.48s` > `0.25s` timeout) succeeds where non-streaming raises `LLMTimeoutError`, plus mid-stream stall timeout, split `tool_calls` reassembly, `timings` -> `usage` synthesis, plain-JSON fallback, mid-stream SSE error/empty-stream handling, and opt-out/Ollama non-interference.

## Local Verification
- `python3 -m py_compile freetalon/orchestrator/intake.py tests/test_openai_sse_transport.py`: **PASS**.
- `python3 -W error -m unittest tests.test_openai_sse_transport -v`: **7/7 PASS** (`1.786s`, zero warnings).
- `tests.test_intake32` (19/19 `intake.py`-only tests): **PASS**.
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert collection — 2027-01-01 03:52 PT (keeper)
- Scoped verification at exact tip 7efd0eaeb57bb81c2f116f5f1e6806666853948e: tests.test_openai_sse_transport 7/7 OK, rc=0 (log stewbert/tracking/pr-review-35-36-2027-01-01.log). ACCEPTED pending train; train position 12.
- Note: this is the named fix class for the QUEUE V leg-2 pool-timeout deaths (0/4 at the 900s per-request timeout) — on landing, a pool-paced re-proof becomes dispatchable.
