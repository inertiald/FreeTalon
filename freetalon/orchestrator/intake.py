"""LLM-backed intake pipeline for structured TaskIntent generation."""

from __future__ import annotations
import hashlib
import re
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from ..model_fit import model_fit_report
from .llm_guards import response_repetition_detail
from .models import TaskIntent
from .prompts import INTAKE_SYSTEM_PROMPT

_OLLAMA_BASE_URL = "http://localhost:11434"
_OLLAMA_MODEL = "bms2-s22:latest"
_OPENAI_BASE_URL = "http://localhost:8000/v1"
_OPENAI_MODEL = "gpt-4o-mini"
# INTAKE #32: the default used to be 60.0s. The default model
# (gemma-3-abliterated) only partially offloads on a 24GB card, so
# plan-class calls straddled ~60s and each timeout was re-issued
# 5-7 times by callers -- 359 timed-out calls / ~6 GPU-hours wasted
# 2026-12-02 -> 2026-12-10 (gpu-blip diagnosis). 900.0 aligns the
# factory default with what the screening drivers already export
# (FREETALON_LLM_TIMEOUT_SECONDS=900); the env var still overrides.
_DEFAULT_TIMEOUT_SECONDS = 900.0

# INTAKE #35: the planner context window (Ollama num_ctx), single
# source. #176 (2026-12-14) established the 24576 value as
# planner._PLANNER_NUM_CTX; the constant lives HERE because the
# planner imports this module (intake cannot import planner without
# a cycle) and the model-fit preflight below must gate on the same
# window the planner will actually request. planner._PLANNER_NUM_CTX
# is an alias of this value -- there is exactly one literal.
PLANNER_NUM_CTX = 24576


class LLMBackendError(RuntimeError):
    """Raised when the configured LLM backend cannot be reached or decoded."""


class LLMTimeoutError(LLMBackendError):
    """Raised when an LLM call exceeds its configured timeout.

    A distinct type so the timeout pattern is named in run output
    instead of surfacing as a bare socket error or an undifferentiated
    backend failure (INTAKE #32).
    """


class LLMPreflightError(LLMBackendError):
    """Raised when the INTAKE #32 model-fit preflight stops a call.

    A subclass of LLMBackendError so existing backend-error handling
    applies unchanged, and a distinct type so the planner can tell a
    preflight stop (a run-start refusal, recorded as the run's
    planning_failure under build #26's invariant) from an ordinary
    transport failure mid-run.
    """


class LLMThinkingOnlyError(LLMBackendError):
    """Raised when a response carries a thinking stream but no content.

    The model-shots stream read (2026-12-15): with thinking on,
    Ollama returns reasoning in message.thinking and the answer in
    message.content, and a call whose generation is spent reasoning
    returns content empty. That case used to raise the generic
    empty-content backend error, so the run record read as a
    generically empty model and the reasoning that would have
    diagnosed it was discarded unread. A subclass of
    LLMBackendError so existing backend-error handling applies
    unchanged; a distinct type, and a message carrying the recorded
    evidence (thinking length, done_reason, eval_count), so the
    outcome is named wherever the failure is recorded.
    """


class LLMResponseError(ValueError):
    """Raised when an LLM response does not match the expected JSON contract."""


@dataclass(frozen=True)
class LLMSettings:
    """Runtime configuration for the intake/planner LLM backend."""

    backend: Literal["ollama", "openai_compatible"] = "ollama"
    base_url: str = _OLLAMA_BASE_URL
    model: str = _OLLAMA_MODEL
    api_key: str | None = None
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS
    # Sampling temperature for every call made with these settings
    # (intake, planner, and the formatter pass, which derives its
    # settings from the planner's). The default 0.0 keeps generation
    # deterministic — the loop's live A/B measurements replicate
    # exactly at temperature 0 (CP2). FREETALON_LLM_TEMPERATURE raises
    # it when a run needs distinct samples instead of replicas.
    temperature: float = 0.0
    # Ollama context window for this call (num_ctx). None means the
    # backend default (4096). The planner sets it explicitly: its
    # prompts do not fit in 4096 (retry #22). FREETALON_LLM_NUM_CTX
    # sets it from the environment; when set, the planner respects
    # it instead of substituting its own default (cycle 14:
    # qwen3.8's plan verbosity overflows the planner window;
    # that window was 12288 until #176 raised it to 24576).
    num_ctx: int | None = None
    # Ollama per-call generation ceiling (num_predict). None means no
    # ceiling is sent — generation ends only at the context window,
    # which is how the pairing run's planner call burned ~21,850
    # tokens (89% of its window) inside one schema field before the
    # stream was cut. The planner substitutes its own default
    # (_PLANNER_NUM_PREDICT) for plan calls. FREETALON_LLM_NUM_PREDICT
    # sets it from the environment under the same tolerant-knob rule
    # as num_ctx: unset/unparsable/non-positive leaves it None.
    num_predict: int | None = None
    format_schema: dict[str, Any] | None = None
    # Campaign build #14: the transport format directive, stated
    # explicitly instead of being overloaded onto format_schema's
    # None. "schema" sends format_schema as the format constraint;
    # "json" sends the bare JSON directive; "unconstrained" sends
    # NO format field at all, for calls whose expected answer is
    # free-form (edit blocks, a code definition, prose). None —
    # the default — resolves from format_schema: "schema" when a
    # schema is set, "json" otherwise (the pre-build-#14 behavior
    # for every call that does not state a mode). Before this
    # field existed, a call that dropped its schema to escape the
    # plan envelope (the repair seams) silently fell back to
    # "json": the transport ordered JSON while the prompt ordered
    # edit blocks, and arm #23's seam answered with fabricated
    # API-error JSON bodies instead of blocks.
    format_mode: Literal["schema", "json", "unconstrained"] | None = None
    # Ollama thinking control (the top-level "think" chat field).
    # None — the default, and what an unset or unrecognized
    # FREETALON_LLM_THINK yields — sends no field at all: the payload
    # stays exactly what it was before cycle 13, and models without a
    # thinking mode never see a field they cannot honor. False asks a
    # thinking model (qwen3.8, gemma4) to answer directly: re-run #9
    # showed both spending the whole generation thinking — qwen3.8's
    # plan JSON truncated mid-string against the context window and
    # gemma4's first planning call returned empty content.
    think: bool | None = None

    @classmethod
    def from_env(cls) -> "LLMSettings":
        """Build backend settings from environment variables."""
        backend = os.environ.get("FREETALON_LLM_BACKEND", "ollama").strip().lower()
        timeout_text = os.environ.get(
            "FREETALON_LLM_TIMEOUT_SECONDS",
            str(_DEFAULT_TIMEOUT_SECONDS),
        )
        try:
            timeout_seconds = float(timeout_text)
        except ValueError as exc:
            raise ValueError(
                "FREETALON_LLM_TIMEOUT_SECONDS must be a positive number."
            ) from exc
        if timeout_seconds <= 0:
            raise ValueError("FREETALON_LLM_TIMEOUT_SECONDS must be greater than zero.")

        # Temperature is a tuning knob, not an operational limit: a
        # mistyped or negative value falls back to the deterministic
        # default instead of bricking intake (0.0 is always safe —
        # it is the behavior every run shipped with).
        temperature_text = os.environ.get("FREETALON_LLM_TEMPERATURE", "0")
        try:
            temperature = float(temperature_text)
        except ValueError:
            temperature = 0.0
        if temperature < 0:
            temperature = 0.0

        # Think is a tuning knob like temperature: an unset or
        # unrecognized value leaves it None (the field is not sent —
        # today's behavior), never an error that bricks intake.
        think_text = os.environ.get("FREETALON_LLM_THINK", "").strip().lower()
        think: bool | None = None
        if think_text in ("1", "true", "yes", "on"):
            think = True
        elif think_text in ("0", "false", "no", "off"):
            think = False

        # Num_ctx is a tuning knob like temperature: an unset,
        # unparsable, or non-positive value leaves it None — the
        # field unsent, the planner's own default in force (today's
        # behavior) — never an error that bricks intake.
        num_ctx_text = os.environ.get("FREETALON_LLM_NUM_CTX", "").strip()
        num_ctx: int | None = None
        if num_ctx_text:
            try:
                parsed_num_ctx = int(num_ctx_text)
            except ValueError:
                parsed_num_ctx = 0
            if parsed_num_ctx > 0:
                num_ctx = parsed_num_ctx

        # Num_predict is a tuning knob like num_ctx: an unset,
        # unparsable, or non-positive value leaves it None — no
        # ceiling sent, the planner's own default in force — never
        # an error that bricks intake.
        num_predict_text = os.environ.get(
            "FREETALON_LLM_NUM_PREDICT", ""
        ).strip()
        num_predict: int | None = None
        if num_predict_text:
            try:
                parsed_num_predict = int(num_predict_text)
            except ValueError:
                parsed_num_predict = 0
            if parsed_num_predict > 0:
                num_predict = parsed_num_predict

        if backend == "ollama":
            return cls(
                backend="ollama",
                base_url=os.environ.get("FREETALON_OLLAMA_BASE_URL", _OLLAMA_BASE_URL).strip(),
                model=os.environ.get("FREETALON_OLLAMA_MODEL", _OLLAMA_MODEL).strip(),
                timeout_seconds=timeout_seconds,
                temperature=temperature,
                think=think,
                num_ctx=num_ctx,
                num_predict=num_predict,
            )
        if backend == "openai_compatible":
            api_key = os.environ.get("FREETALON_OPENAI_API_KEY")
            return cls(
                backend="openai_compatible",
                base_url=os.environ.get(
                    "FREETALON_OPENAI_BASE_URL",
                    _OPENAI_BASE_URL,
                ).strip(),
                model=os.environ.get("FREETALON_OPENAI_MODEL", _OPENAI_MODEL).strip(),
                api_key=api_key,
                timeout_seconds=timeout_seconds,
                temperature=temperature,
                think=think,
                num_ctx=num_ctx,
                num_predict=num_predict,
            )
        raise ValueError(
            "Unsupported FREETALON_LLM_BACKEND. Expected 'ollama' or 'openai_compatible'."
        )


def _normalize_base_url(base_url: str) -> str:
    normalized = base_url.strip().rstrip("/")
    if not normalized:
        raise ValueError("LLM base URL must not be empty.")
    return normalized


def _openai_stream_enabled() -> bool:
    """Whether OpenAI-compatible /chat/completions calls stream SSE by default.

    POOL-TRANSPORT DEFECT (BOARD.md §6 INTAKE 2026-12-28): QUEUE V leg-2
    runs 154-157 timed out at 900s against pool :8081 because non-streaming
    response.read() waited for the entire completion at ~1.4-2 tok/s.
    Streaming SSE resets the per-read socket idle timeout on every token
    chunk while preserving genuine stall detection. Set
    FREETALON_OPENAI_STREAM=0/false/no/off to disable.
    """
    raw = os.environ.get("FREETALON_OPENAI_STREAM", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _should_stream_openai_chat(url: str, payload: dict[str, Any]) -> bool:
    """Decide whether a chat request should use OpenAI-compatible SSE."""
    if not url.rstrip("/").endswith("/chat/completions"):
        return False
    explicit = payload.get("stream")
    if explicit is False:
        return False
    if explicit is True:
        return True
    return _openai_stream_enabled()


def _assemble_openai_sse_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Reassemble OpenAI-compatible SSE delta chunks into a chat response dict."""
    if not chunks:
        raise LLMBackendError(
            "OpenAI-compatible SSE stream ended without any data chunks."
        )

    choices_state: dict[int, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    usage: dict[str, Any] | None = None
    timings: dict[str, Any] | None = None

    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        if "error" in chunk and chunk["error"] is not None:
            err = chunk["error"]
            detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise LLMBackendError(f"OpenAI-compatible SSE error: {detail}")
        for key in ("id", "model", "created", "system_fingerprint"):
            if key in chunk and chunk[key] is not None and key not in meta:
                meta[key] = chunk[key]
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        if isinstance(chunk.get("timings"), dict):
            timings = chunk["timings"]

        raw_choices = chunk.get("choices")
        if not isinstance(raw_choices, list):
            continue
        for item in raw_choices:
            if not isinstance(item, dict):
                continue
            raw_index = item.get("index", 0)
            idx = raw_index if isinstance(raw_index, int) else 0
            state = choices_state.setdefault(
                idx,
                {
                    "role": "assistant",
                    "content_parts": [],
                    "reasoning_parts": [],
                    "tool_calls": {},
                    "finish_reason": None,
                },
            )
            if item.get("finish_reason") is not None:
                state["finish_reason"] = item["finish_reason"]

            delta = item.get("delta")
            if not isinstance(delta, dict):
                # Some servers emit a final full "message" object inside a chunk.
                msg = item.get("message")
                if isinstance(msg, dict):
                    if isinstance(msg.get("role"), str) and msg["role"]:
                        state["role"] = msg["role"]
                    if isinstance(msg.get("content"), str) and not state["content_parts"]:
                        state["content_parts"].append(msg["content"])
                    if isinstance(msg.get("tool_calls"), list) and not state["tool_calls"]:
                        for tc_i, tc in enumerate(msg["tool_calls"]):
                            if isinstance(tc, dict):
                                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                                state["tool_calls"][tc_i] = {
                                    "id": str(tc.get("id") or ""),
                                    "type": str(tc.get("type") or "function"),
                                    "name_parts": [str(fn.get("name") or "")],
                                    "arg_parts": [str(fn.get("arguments") or "")],
                                }
                continue

            role = delta.get("role")
            if isinstance(role, str) and role:
                state["role"] = role
            content = delta.get("content")
            if isinstance(content, str) and content:
                state["content_parts"].append(content)
            for rkey in ("reasoning_content", "thinking"):
                reasoning = delta.get(rkey)
                if isinstance(reasoning, str) and reasoning:
                    state["reasoning_parts"].append(reasoning)

            raw_tcs = delta.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc_raw_idx = tc.get("index")
                    tc_idx = (
                        tc_raw_idx
                        if isinstance(tc_raw_idx, int)
                        else len(state["tool_calls"])
                    )
                    tc_state = state["tool_calls"].setdefault(
                        tc_idx,
                        {
                            "id": "",
                            "type": "function",
                            "name_parts": [],
                            "arg_parts": [],
                        },
                    )
                    if isinstance(tc.get("id"), str) and tc["id"]:
                        tc_state["id"] = tc["id"]
                    if isinstance(tc.get("type"), str) and tc["type"]:
                        tc_state["type"] = tc["type"]
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            tc_state["name_parts"].append(fn["name"])
                        if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                            tc_state["arg_parts"].append(fn["arguments"])

    if not choices_state:
        raise LLMBackendError(
            "OpenAI-compatible SSE stream ended without any choices."
        )

    assembled_choices: list[dict[str, Any]] = []
    for idx in sorted(choices_state):
        state = choices_state[idx]
        message: dict[str, Any] = {
            "role": state["role"],
            "content": "".join(state["content_parts"]),
        }
        if state["reasoning_parts"]:
            message["reasoning_content"] = "".join(state["reasoning_parts"])
        if state["tool_calls"]:
            tool_calls_list: list[dict[str, Any]] = []
            for tc_idx in sorted(state["tool_calls"]):
                tc_state = state["tool_calls"][tc_idx]
                tc_obj: dict[str, Any] = {
                    "type": tc_state["type"],
                    "function": {
                        "name": "".join(tc_state["name_parts"]),
                        "arguments": "".join(tc_state["arg_parts"]),
                    },
                }
                if tc_state["id"]:
                    tc_obj["id"] = tc_state["id"]
                tool_calls_list.append(tc_obj)
            message["tool_calls"] = tool_calls_list
        assembled_choices.append(
            {
                "index": idx,
                "finish_reason": state["finish_reason"],
                "message": message,
            }
        )

    result: dict[str, Any] = {**meta, "choices": assembled_choices}
    if usage is None and isinstance(timings, dict):
        prompt_n = timings.get("prompt_n")
        predicted_n = timings.get("predicted_n")
        if isinstance(prompt_n, int) or isinstance(predicted_n, int):
            usage = {}
            if isinstance(prompt_n, int):
                usage["prompt_tokens"] = prompt_n
            if isinstance(predicted_n, int):
                usage["completion_tokens"] = predicted_n
    if usage is not None:
        result["usage"] = usage
    if timings is not None:
        result["timings"] = timings
    return result


def _read_openai_sse_response(
    response: Any,
    *,
    url: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Read an SSE streaming OpenAI response line-by-line (or plain JSON fallback)."""
    resp_headers = getattr(response, "headers", None)
    content_type = (
        resp_headers.get("Content-Type", "") if resp_headers is not None else ""
    ).lower()
    if "application/json" in content_type and "text/event-stream" not in content_type:
        response_text = _decode_response_text(response.read())
        try:
            data = json.loads(response_text)
        except json.JSONDecodeError as exc:
            raise LLMBackendError(
                "LLM backend returned a non-JSON HTTP response."
            ) from exc
        if not isinstance(data, dict):
            raise LLMBackendError("LLM backend returned an unexpected JSON payload.")
        return data

    chunks: list[dict[str, Any]] = []
    plain_json_lines: list[str] | None = None
    line_iter = response if hasattr(response, "__iter__") else response.read().splitlines()

    for raw_line in line_iter:
        line = (
            _decode_response_text(raw_line)
            if isinstance(raw_line, (bytes, bytearray))
            else str(raw_line)
        ).strip()
        if not line:
            continue
        if plain_json_lines is not None:
            plain_json_lines.append(line)
            continue
        if not chunks and line.startswith("{"):
            # Server ignored stream=True and sent a plain JSON object without
            # an application/json Content-Type header.
            plain_json_lines = [line]
            continue
        if line.startswith(":") or line.startswith("event:") or line.startswith("id:") or line.startswith("retry:"):
            continue
        if line.startswith("data:"):
            data_str = line[5:].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                break
            try:
                parsed = json.loads(data_str)
            except json.JSONDecodeError as exc:
                raise LLMBackendError(
                    f"OpenAI-compatible SSE stream returned malformed JSON chunk: {data_str[:200]}"
                ) from exc
            if isinstance(parsed, dict):
                chunks.append(parsed)

    if plain_json_lines is not None:
        try:
            data = json.loads("\n".join(plain_json_lines))
        except json.JSONDecodeError as exc:
            raise LLMBackendError(
                "LLM backend returned a non-JSON HTTP response."
            ) from exc
        if not isinstance(data, dict):
            raise LLMBackendError("LLM backend returned an unexpected JSON payload.")
        return data

    return _assemble_openai_sse_chunks(chunks)


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    streaming = payload.get("stream") is True
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    has_accept = False
    for key, value in (headers or {}).items():
        if key.lower() == "accept":
            has_accept = True
        request.add_header(key, value)
    if streaming and not has_accept:
        request.add_header("Accept", "text/event-stream")

    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            if streaming:
                return _read_openai_sse_response(
                    response, url=url, timeout_seconds=timeout_seconds
                )
            response_text = _decode_response_text(response.read())
    except urllib.error.HTTPError as exc:
        body_text = _decode_response_text(exc.read())
        raise LLMBackendError(f"LLM request failed with HTTP {exc.code}: {body_text}") from exc
    except TimeoutError as exc:
        # A slow generation surfaces here as a bare socket timeout
        # (urllib does not wrap the response-wait timeout); name it
        # as what it is so the timeout pattern is visible (INTAKE #32).
        raise LLMTimeoutError(
            f"LLM request timed out after {timeout_seconds:g}s: {url}"
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError) or "timed out" in str(exc.reason).lower():
            raise LLMTimeoutError(
                f"LLM request timed out after {timeout_seconds:g}s: {url}"
            ) from exc
        raise LLMBackendError(f"LLM request failed: {exc.reason}") from exc

    try:
        data = json.loads(response_text)
    except json.JSONDecodeError as exc:
        raise LLMBackendError("LLM backend returned a non-JSON HTTP response.") from exc
    if not isinstance(data, dict):
        raise LLMBackendError("LLM backend returned an unexpected JSON payload.")
    return data


def _decode_response_text(payload: bytes) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("utf-8", errors="replace")


# INTAKE #32: identical re-issue cap for timed-out chat calls. The
# gpu-blip diagnosis measured callers re-issuing a timed-out plan
# call 5-7 times, each retry burning a full timeout at partial GPU
# utilization, until one attempt happened to land under the wire
# (359 timed-out calls in 63 bursts). The chat transport therefore
# counts CONSECUTIVE timeouts of the identical call (same URL +
# payload): once the re-issue cap is spent the call fails loudly
# with the pattern named, and any further identical call fails
# immediately without touching the network. A success clears the
# count; a different payload is a different call. The content
# pipeline's direct _post_json calls are NOT capped -- this wraps
# only the orchestrator chat paths (_call_ollama /
# _call_openai_compatible).
_MAX_IDENTICAL_TIMEOUT_REISSUES = 2
_TIMEOUT_REISSUE_COUNTS: dict[str, int] = {}


def _timeout_reissue_key(url: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(f"{url}\n{canonical}".encode("utf-8")).hexdigest()


def _post_chat_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """_post_json for chat calls, with the INTAKE #32 re-issue cap."""
    key = _timeout_reissue_key(url, payload)
    spent = _TIMEOUT_REISSUE_COUNTS.get(key, 0)
    if spent > _MAX_IDENTICAL_TIMEOUT_REISSUES:
        raise LLMTimeoutError(
            "LLM chat call aborted before sending: this identical call "
            f"has already timed out {spent} times in a row at "
            f"{timeout_seconds:g}s each -- the repeated-timeout re-issue "
            "pattern (INTAKE #32). The run fails here instead of burning "
            "another timeout on the same call."
        )
    wire_payload = payload
    if _should_stream_openai_chat(url, payload):
        wire_payload = dict(payload)
        wire_payload["stream"] = True
        wire_payload.setdefault("stream_options", {"include_usage": True})
    try:
        response = _post_json(
            url, wire_payload, timeout_seconds=timeout_seconds, headers=headers
        )
    except LLMTimeoutError as exc:
        count = spent + 1
        _TIMEOUT_REISSUE_COUNTS[key] = count
        if count > _MAX_IDENTICAL_TIMEOUT_REISSUES:
            raise LLMTimeoutError(
                f"LLM chat call timed out {count} times in a row at "
                f"{timeout_seconds:g}s each on the identical call -- the "
                "repeated-timeout re-issue pattern (INTAKE #32). No "
                "further identical re-issue is allowed; the run fails "
                "here instead of burning another timeout."
            ) from exc
        raise
    _TIMEOUT_REISSUE_COUNTS.pop(key, None)
    return response


def _extract_json_candidate(raw_text: str) -> str:
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1]).strip()
    return stripped


def parse_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from model output with small recovery heuristics."""
    candidate = _extract_json_candidate(raw_text)
    attempts = [candidate]
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end != -1 and start < end:
        attempts.append(candidate[start : end + 1])

    for attempt in attempts:
        try:
            parsed = json.loads(attempt)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            raise LLMResponseError("Expected a JSON object in the LLM response.")
        return parsed
    raise LLMResponseError(
        "LLM response was not valid JSON. Expected a single JSON object matching the prompt contract."
    )


def json_truncation_diagnosis(raw_text: str) -> str | None:
    """Why ``raw_text`` reads as a TRUNCATED JSON document, or None.

    Campaign build #31: the planner's parse failure used to be a
    single undifferentiated "not valid JSON", but arm #39's three
    rejected re-plan skeletons were a different failure wearing
    that label — each was cut off mid-document at the context
    wall (the Ollama log shows the slot stopping at the window
    edge, truncated=1, on all three). A truncated reply is an
    unfinished PREFIX of a JSON document: scanned with string and
    bracket state, it ends inside a string or with brackets still
    open. Malformed-but-complete text (balanced, with its defect
    mid-document) is not truncation and returns None, as does
    anything that parses, anything fenced the usual way that
    parses after extraction, and anything not starting with "{"
    (prose is a shape failure, never a length failure). The scan
    is deliberately conservative: it can only ever relabel a
    rejection the parse already made, never accept anything.
    """
    candidate = _extract_json_candidate(raw_text)
    if not candidate.startswith("{"):
        return None
    try:
        json.loads(candidate)
        return None
    except json.JSONDecodeError:
        pass
    depth = 0
    in_string = False
    escaped = False
    for char in candidate:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth < 0:
                return None
    if in_string:
        return "the text ends inside a string"
    if depth > 0:
        return f"the text ends with {depth} bracket(s) still open"
    return None


def sanitize_llm_output(raw_text: str) -> str:
    """Clean raw SentencePiece UNK_BYTE token artifacts output by Gemma models."""
    # Same two-pass decode as the planner's copy (see planner.py):
    # the UNK_BYTE pass runs first and consumes the bracketed
    # artifacts whole -- the artifact hex (0xe29681) is U+2581's own
    # UTF-8 encoding, so it restores the same space the bare-marker
    # conversion below restores. A bare U+2581 IS the SentencePiece
    # space marker; deleting it (the old behavior here) fused words
    # in goal text and stripped indentation from any marker-carrying
    # field. This duplicate was flagged by the planner sanitize fix
    # (b3a0dfb) and is corrected to match it.
    cleaned = re.sub(r'\[UNK_BYTE_[^\]]+▁?([^\]]*)\]', r' \1', raw_text)
    cleaned = cleaned.replace("\xe2\x96\x81", " ").replace("▁", " ")
    return cleaned

def parse_task_intent_response(raw_text: str, user_request: str | None = None) -> TaskIntent:
    """Validate raw model output as a TaskIntent with defensive fallbacks."""
    # 1. Sanitize Gemma tokenizer artifacts
    raw_text = sanitize_llm_output(raw_text)
    
    # 2. Print RAW output for live terminal logs
    print(f"\n--- RAW INTAKE OUTPUT ---\n{raw_text}\n--------------------------\n")
    
    payload = parse_json_object(raw_text)
    # ... rest of function remains the same ...
    if not isinstance(payload, dict):
        payload = {}

    # 3. Defensive fallbacks if LLM returns null/missing values
    if not payload.get("goal") or not isinstance(payload.get("goal"), str):
        payload["goal"] = user_request or "Unspecified task"

    if not isinstance(payload.get("capabilities"), list):
        payload["capabilities"] = []

    if not isinstance(payload.get("constraints"), dict):
        payload["constraints"] = {}

    if not isinstance(payload.get("missing_inputs"), list):
        payload["missing_inputs"] = []

    if not payload.get("project_type") or not isinstance(payload.get("project_type"), str):
        payload["project_type"] = "general"

    try:
        return TaskIntent.model_validate(payload)
    except ValidationError as exc:
        raise LLMResponseError(f"LLM response did not match TaskIntent schema: {exc}") from exc


def resolved_format_mode(
    settings: LLMSettings,
) -> Literal["schema", "json", "unconstrained"]:
    """The format directive a call actually carries (build #14).

    An explicit format_mode wins; otherwise the mode resolves
    from format_schema — a set schema means "schema", no schema
    means "json" (the historical default every unstated call
    shipped with).
    """
    if settings.format_mode is not None:
        return settings.format_mode
    return "schema" if settings.format_schema else "json"


# BACKLOG #146 (Bundle 3): transport metadata from the most recent
# backend call — Ollama's done_reason / eval_count /
# prompt_eval_count. The planner records these on its attempt
# records so a truncation is a measurement, not an inference from
# text shape (diagnosis #145: skeleton attempts recorded none).
_LAST_TRANSPORT_METADATA: dict[str, Any] = {}


def last_transport_metadata() -> dict[str, Any]:
    """Transport metadata of the most recent LLM call ({} if none)."""
    return dict(_LAST_TRANSPORT_METADATA)


def _record_transport_metadata(response: dict[str, Any]) -> None:
    global _LAST_TRANSPORT_METADATA
    metadata: dict[str, Any] = {}
    for key in ("done_reason", "eval_count", "prompt_eval_count"):
        value = response.get(key)
        if value is not None:
            metadata[key] = value
    # Think-stream record (model-shots stream read, 2026-12-15):
    # a think-on response carries its reasoning in
    # message.thinking — a field nothing in the orchestrator read,
    # so a thinking-only failure left no evidence in any artifact
    # and was undiagnosable after the fact. When a thinking stream
    # is present it is recorded with the rest of the transport
    # metadata, so it lands on the attempt record the same way:
    # the full text (attempt records already preserve raw response
    # text uncapped — when content is empty, the thinking IS the
    # response) and its length as a cheap comparable measurement.
    # No thinking stream, no new keys: think-off records keep
    # their exact prior shape.
    message = response.get("message")
    if isinstance(message, dict):
        thinking = message.get("thinking")
        if isinstance(thinking, str) and thinking:
            metadata["thinking"] = thinking
            metadata["thinking_chars"] = len(thinking)
    _LAST_TRANSPORT_METADATA = metadata


def _merge_transport_metadata(extra: dict[str, Any]) -> None:
    """Fold extra keys into the most recent transport metadata.

    Exists for the think-off continuation in _call_ollama: the
    continuation's own metadata replaces the first call's when it
    is recorded, and the first call's thinking stream — the
    evidence the continuation was built from — is merged back so
    the call's record carries both.
    """
    global _LAST_TRANSPORT_METADATA
    merged = dict(_LAST_TRANSPORT_METADATA)
    merged.update(extra)
    _LAST_TRANSPORT_METADATA = merged


def _response_message_text(
    response: dict[str, Any], field: str
) -> str | None:
    """A non-empty string field of a chat response's message.

    None when the message or the field is absent, not a string,
    or blank — the shapes "no usable text" takes on the wire.
    """
    message = response.get("message")
    if not isinstance(message, dict):
        return None
    value = message.get(field)
    if isinstance(value, str) and value.strip():
        return value
    return None


# Think-on budget split (model-shots stream read, 2026-12-15).
# With thinking on, reasoning draws from the same generation
# ceiling as the answer: the shots measured think=1 calls
# spending the whole ceiling in message.thinking and returning
# no content (runs 31/32 — minutes of generation, empty
# content). The caller's num_predict is therefore treated as
# the CONTENT budget, and a think-on call carries it plus this
# reasoning allowance on top. 4096 tokens: the planner's own
# evidence prices useful plan reasoning in the low thousands of
# tokens, so the allowance is generous for reasoning while
# remaining a hard cap — and the guarantee itself lives in the
# think-off continuation (see _call_ollama), not in the
# allowance: a model that spends allowance and budget alike
# reasoning still owes an answer, and gets exactly one call,
# thinking off, in which to produce it.
_THINK_TOKEN_ALLOWANCE = 4096

_THINK_CONTINUATION_INSTRUCTION = (
    "Your reasoning is recorded above. Produce the final answer "
    "now, following the original instructions and the required "
    "output format exactly."
)


def _think_continuation_payload(
    payload: dict[str, Any], settings: LLMSettings, thinking: str
) -> dict[str, Any]:
    """The think-off continuation of a thinking-only response.

    The original exchange, the model's own reasoning carried as
    an assistant turn (Ollama's message shape for prior
    reasoning), and one instruction to answer. Thinking is OFF
    and num_predict is the caller's own value again — the
    phase-1 allowance is stripped — so the answer phase spends
    the caller's content budget in a call where no reasoning
    runs and none of the budget can be consumed by it.
    """
    continuation = dict(payload)
    continuation["messages"] = [
        *payload["messages"],
        {"role": "assistant", "content": "", "thinking": thinking},
        {"role": "user", "content": _THINK_CONTINUATION_INSTRUCTION},
    ]
    continuation["think"] = False
    options = dict(payload["options"])
    if settings.num_predict is not None:
        options["num_predict"] = settings.num_predict
    else:
        options.pop("num_predict", None)
    continuation["options"] = options
    return continuation


def _call_ollama(settings: LLMSettings, system_prompt: str, user_prompt: str) -> str:
    payload = {
        "model": settings.model,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "options": {"temperature": settings.temperature,
        	"num_ctx": settings.num_ctx if settings.num_ctx else 4096},
    }
    # Campaign build #14: the format field is set from the
    # resolved mode — "schema" carries the schema dict, "json"
    # the bare directive, and "unconstrained" omits the field
    # entirely so a free-form answer (edit blocks, code, prose)
    # is not contradicted by a JSON order at the transport.
    _format_mode = resolved_format_mode(settings)
    if _format_mode == "schema":
        payload["format"] = (
            settings.format_schema if settings.format_schema else "json"
        )
    elif _format_mode == "json":
        payload["format"] = "json"
    if settings.think is not None:
        # Ollama's think switch is a top-level chat field, not an
        # "options" entry. Sent only when configured: at the default
        # the payload is identical to the pre-cycle-13 one.
        payload["think"] = settings.think
    if settings.num_predict is not None:
        # The generation ceiling IS an "options" entry. Sent only
        # when configured: at the default the payload is identical
        # to the pre-redesign one. A generation cut by the ceiling
        # fails parse cheaply instead of filling the context window.
        payload["options"]["num_predict"] = settings.num_predict
    if settings.think and settings.num_predict is not None:
        # Think-on budget split (see _THINK_TOKEN_ALLOWANCE): the
        # configured ceiling is the content budget; reasoning gets
        # its own capped allowance on top of it, instead of
        # consuming the budget the caller sized for the answer.
        # Think-off and unconfigured calls never enter here — at
        # think=False (the production default) the payload above
        # is exactly what it was before this branch existed.
        payload["options"]["num_predict"] = (
            settings.num_predict + _THINK_TOKEN_ALLOWANCE
        )
    response = _post_chat_json(
        f"{_normalize_base_url(settings.base_url)}/api/chat",
        payload,
        timeout_seconds=settings.timeout_seconds,
    )
    _record_transport_metadata(response)
    content = _response_message_text(response, "content")
    if content is not None:
        return content
    thinking = _response_message_text(response, "thinking")
    continued = False
    if thinking is not None and settings.think:
        # The generation went to reasoning and no answer arrived.
        # One continuation, thinking off, with the caller's own
        # content budget: the answer phase's room is guaranteed
        # by construction, not by allowance.
        continued = True
        response = _post_chat_json(
            f"{_normalize_base_url(settings.base_url)}/api/chat",
            _think_continuation_payload(payload, settings, thinking),
            timeout_seconds=settings.timeout_seconds,
        )
        _record_transport_metadata(response)
        _merge_transport_metadata(
            {
                "thinking": thinking,
                "thinking_chars": len(thinking),
                "think_continuation": True,
            }
        )
        content = _response_message_text(response, "content")
        if content is not None:
            return content
        thinking = _response_message_text(response, "thinking") or thinking
    if thinking is not None:
        # The diagnosable outcome (stream read): thinking present,
        # content empty names itself, with the measurements, in
        # whatever record the caller builds from this failure.
        raise LLMThinkingOnlyError(
            "Ollama response carried a thinking stream but no "
            "message.content text "
            f"(thinking_chars={len(thinking)}, "
            f"done_reason={response.get('done_reason')!r}, "
            f"eval_count={response.get('eval_count')!r}"
            + (
                "; a think-off continuation call also returned "
                "no content"
                if continued
                else ""
            )
            + ")."
        )
    raise LLMBackendError("Ollama response did not include message.content text.")


def _call_openai_compatible(
    settings: LLMSettings,
    system_prompt: str,
    user_prompt: str,
) -> str:
    headers: dict[str, str] = {}
    if settings.api_key:
        headers["Authorization"] = "Bearer " + settings.api_key
    payload = {
        "model": settings.model,
        "temperature": settings.temperature,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    response = _post_chat_json(
        f"{_normalize_base_url(settings.base_url)}/chat/completions",
        payload,
        timeout_seconds=settings.timeout_seconds,
        headers=headers,
    )
    _record_transport_metadata(response)
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMBackendError("OpenAI-compatible response did not include choices.")
    content = choices[0].get("message", {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise LLMBackendError(
            "OpenAI-compatible response did not include choices[0].message.content text."
        )
    return content


def call_llm(system_prompt: str, user_prompt: str, settings: LLMSettings | None = None) -> str:
    """Dispatch a chat-style request to the configured LLM backend."""
    llm_settings = settings or LLMSettings.from_env()
    if llm_settings.backend == "ollama":
        # INTAKE #32 follow-up: the fit preflight is consulted HERE,
        # at the real Ollama transport boundary -- the last point a
        # call passes through before it can reach the live backend.
        # A call served by any substituted transport (a patched
        # call_llm, a scripted fake) never arrives here and never
        # probes; every real call still gates before any chat bytes
        # are sent.
        preflight_model_fit(llm_settings)
        return _call_ollama(llm_settings, system_prompt, user_prompt)
    if llm_settings.backend == "openai_compatible":
        return _call_openai_compatible(llm_settings, system_prompt, user_prompt)
    raise ValueError(f"Unsupported LLM backend: {llm_settings.backend}")


# INTAKE #32: run-start model-fit preflight. model_fit.py has long
# reported partial_offload for /health, but nothing gated a run on
# it: a default-configured run loaded a model that spills to CPU
# and discovered the fact as a string of client timeouts. The two
# entries consult this: intake_request at its entry, and call_llm
# at the Ollama transport boundary (see below). The planner layer
# deliberately does NOT consult it (INTAKE #32 follow-up): the
# original planner-side consultation probed LIVE Ollama state from
# above the patchable transport layer, so transport-faked tests --
# and a loop replan whose transport was scripted -- were gated on
# the box's live GPU state (hosted GPU run 48720500050: 38 tests
# blocked; the build9/build10 'continue' pair blocked the same way).
# A model that only partially offloads stops
# the run immediately with the reason named; every probe failure
# degrades to "proceed" -- the probe must never be the thing that
# breaks a run (model_fit's own design rule).
_PREFLIGHT_PASSED: set[tuple[str, str, str, "int | None"]] = set()


def _warm_up_model(settings: LLMSettings, num_ctx: int) -> bool:
    """Load the configured model at ``num_ctx`` so /api/ps tells the truth.

    A minimal generate with an empty prompt: Ollama loads the runner
    (weights + KV cache at this context) and generates nothing.
    Best-effort -- False on any failure, and the caller degrades to
    proceeding.
    """
    payload = {
        "model": settings.model,
        "prompt": "",
        "stream": False,
        "keep_alive": "5m",
        "options": {"num_ctx": num_ctx},
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"{_normalize_base_url(settings.base_url)}/api/generate",
        data=body,
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(
            request, timeout=min(settings.timeout_seconds, 300.0)
        ) as response:
            response.read()
    except Exception:
        return False
    return True


def _fit_block_reason(settings: LLMSettings, report: dict[str, Any]) -> str:
    if report.get("status") == "exceeds_vram":
        size = report.get("model_bytes")
        vram = report.get("vram_bytes")
        sizes = ""
        if isinstance(size, int) and isinstance(vram, int):
            sizes = (
                f" ({size / 2**30:.1f} GiB model vs {vram / 2**30:.1f} GiB "
                "of VRAM)"
            )
        lead = (
            f"LLM preflight: model {settings.model} exceeds this GPU's "
            f"VRAM{sizes}, so it would run partially on CPU"
        )
    else:
        resident = report.get("resident_bytes")
        total = report.get("model_bytes")
        sizes = ""
        if isinstance(resident, int) and isinstance(total, int):
            sizes = (
                f" ({resident / 2**30:.1f} GiB of {total / 2**30:.1f} GiB "
                "resident in VRAM, the rest on CPU)"
            )
        lead = (
            f"LLM preflight: model {settings.model} only partially "
            f"offloads on this GPU{sizes}"
        )
    return (
        f"{lead} -- {report.get('detail', '')}. Plan-class calls on a "
        "partially-offloaded model straddle the client timeout and "
        "re-issue in bursts (INTAKE #32), so the run stops before it "
        "starts. Configure a model that fits fully in VRAM, or a "
        "smaller num_ctx, and re-run."
    )


def preflight_model_fit(settings: LLMSettings) -> dict[str, Any] | None:
    """Gate a live run on the configured model actually fitting.

    Returns the fit report when the run may proceed; None when the
    check does not apply (non-Ollama backend) or cannot decide
    (probe failure, model absent -- the run's first real call
    surfaces those honestly). Raises LLMPreflightError naming the
    partial offload when the model only partially offloads or
    exceeds VRAM. Memoized per (backend, base_url, model, num_ctx)
    per process: a run pays the probe -- and at most one warm-up
    load -- once per configuration.
    """
    if settings.backend != "ollama":
        return None
    # INTAKE #35: the window this preflight must prove fit for is
    # the window the run will actually use. A caller-set num_ctx
    # wins; otherwise the run is headed for plan-class calls at
    # PLANNER_NUM_CTX, so that -- not the 4096 backend default --
    # is the warm-up window. Before this wiring, a default-settings
    # run warmed up at 4096: a model whose weights + 4096-token KV
    # fit but whose weights + 24576-token KV spill passed the
    # run-start gate, and the planner's own later probe then saw the
    # model already loaded at the small window and read it as
    # "fits" -- the #176 comment's "refused loudly by preflight"
    # was asserted, not implemented, on this path.
    effective_num_ctx = settings.num_ctx if settings.num_ctx else PLANNER_NUM_CTX
    key = (settings.backend, settings.base_url, settings.model, effective_num_ctx)
    if key in _PREFLIGHT_PASSED:
        return None
    try:
        report = model_fit_report(base_url=settings.base_url, model=settings.model)
    except Exception:
        return None
    if report.get("status") in ("partial_offload", "exceeds_vram"):
        raise LLMPreflightError(_fit_block_reason(settings, report))
    if report.get("status") == "fits" and report.get("resident_bytes") is None:
        # "fits" from the on-disk size alone (model not loaded): the
        # loaded footprint -- weights + KV cache at the run's context
        # + the vision projector -- is what actually spills, so load
        # the model at the run's context and ask again.
        num_ctx = effective_num_ctx
        if _warm_up_model(settings, num_ctx):
            try:
                report = model_fit_report(
                    base_url=settings.base_url, model=settings.model
                )
            except Exception:
                return None
            if report.get("status") in ("partial_offload", "exceeds_vram"):
                raise LLMPreflightError(_fit_block_reason(settings, report))
    _PREFLIGHT_PASSED.add(key)
    return report


#: Intake guard (2026-12-15): the generation ceiling for intake
#: calls when the caller sets none. A valid TaskIntent is a few
#: hundred tokens; 2048 is generous headroom that still ends a
#: degenerate generation in seconds-to-a-minute instead of the
#: ~24.6k tokens the unbounded call burned in the battery.
_INTAKE_NUM_PREDICT = 2048


def intake_request(raw_request: str, settings: LLMSettings | None = None) -> TaskIntent:
    """Convert a raw user request into a validated TaskIntent."""
    request_text = raw_request.strip()
    if not request_text:
        raise ValueError("Raw user request must not be empty.")

    llm_settings = settings or LLMSettings.from_env()

    # INTAKE #32: refuse up front if the configured model only
    # partially offloads on this GPU (see preflight_model_fit).
    preflight_model_fit(llm_settings)

    # Inject Pydantic schema for Ollama JSON schema enforcement
    strict_settings = llm_settings.__class__(
        **{
            **llm_settings.__dict__,
            "format_schema": TaskIntent.model_json_schema(),
            "format_mode": "schema",
            # Intake guard (2026-12-15): a TaskIntent is a few
            # hundred tokens. The inherited fuse (no ceiling — the
            # generation ends at the context window) let a
            # degenerate response burn ~24.6k tokens / ~11 minutes
            # before anyone read it. Bound the call so a loop ends,
            # gets read, and gets repaired below. A caller-set
            # num_predict still wins.
            "num_predict": (
                llm_settings.num_predict
                if llm_settings.num_predict is not None
                else _INTAKE_NUM_PREDICT
            ),
        }
    )

    # Send strict_settings (NOT settings) to enforce schema output in Ollama.
    # Frame the user message as the request line: with temperature 0 the
    # model otherwise echoes whatever JSON it last saw in the prompt.
    user_prompt = f"User Request: {request_text}\nJSON Output:"
    response_text = call_llm(
        INTAKE_SYSTEM_PROMPT,
        user_prompt,
        settings=strict_settings,
    )
    try:
        return parse_task_intent_response(response_text, user_request=request_text)
    except LLMResponseError as first_error:
        # Intake guard (2026-12-15): the planner path has absorbed
        # degenerate generations since the skeleton budget fix — a
        # repetition census names the cause and the repair loop
        # re-asks with the error fed back. Intake was single-shot:
        # the edited-model battery's s23 and t11 both died here, a
        # 4-word cycle inside project_type running to the fuse,
        # killing the run before planning started. One repair
        # re-ask with the failure named and the tightened shape
        # stated; a second failure raises the ORIGINAL error — the
        # guard absorbs a degenerate generation, it does not paper
        # over a model that cannot answer at all.
        repetition = response_repetition_detail(response_text)
        cause = (
            f"it degenerated into repetition ({repetition})"
            if repetition
            else f"it was not a valid TaskIntent JSON object ({first_error})"
        )
        print(f"\n--- INTAKE REPAIR: first response rejected: {cause} ---\n")
        repair_prompt = (
            f"{user_prompt}\n\n"
            f"REPAIR: your previous response was rejected because "
            f"{cause}. Emit the complete TaskIntent JSON object "
            f"again, exactly once. \"project_type\" is ONE short "
            f"classifier label (for example \"python_package\" or "
            f"\"web_app\") — never a list, never repeated words. "
            f"Keep every field short and state each thing once."
        )
        repaired_text = call_llm(
            INTAKE_SYSTEM_PROMPT,
            repair_prompt,
            settings=strict_settings,
        )
        try:
            return parse_task_intent_response(
                repaired_text, user_request=request_text
            )
        except LLMResponseError:
            raise first_error