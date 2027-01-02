"""Hermetic unit tests for freetalon.jsonutil, freetalon.inference, and freetalon.training."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
import io
import json
from pathlib import Path
import tempfile
import unittest

from freetalon import jsonutil
from freetalon.config import HiveConfig
from freetalon.inference import VLLMInferenceEngine
from freetalon.training import DeepSpeedTrainingEngine


class _Color(Enum):
    RED = "red"
    CODE = 42


@dataclass
class _Inner:
    path: Path
    color: _Color


@dataclass
class _Outer:
    name: str
    inner: _Inner


class _CustomObject:
    def __init__(self, label: str) -> None:
        self._label = label

    def __str__(self) -> str:
        return f"custom:{self._label}"


class TestJsonUtil(unittest.TestCase):
    def test_json_default_handles_path_date_datetime_and_enum(self) -> None:
        p = Path("runs/demo/result.json")
        self.assertEqual(jsonutil.json_default(p), str(p))

        d = date(2027, 1, 2)
        self.assertEqual(jsonutil.json_default(d), "2027-01-02")

        dt_naive = datetime(2027, 1, 2, 8, 15, 30)
        self.assertEqual(jsonutil.json_default(dt_naive), "2027-01-02T08:15:30")

        dt_utc = datetime(2027, 1, 2, 16, 15, 30, tzinfo=timezone.utc)
        self.assertEqual(jsonutil.json_default(dt_utc), "2027-01-02T16:15:30+00:00")

        self.assertEqual(jsonutil.json_default(_Color.RED), "red")
        self.assertEqual(jsonutil.json_default(_Color.CODE), 42)

    def test_json_default_handles_sets_and_frozensets_deterministically(self) -> None:
        mixed = {2, "alpha", 1}
        expected = sorted(mixed, key=repr)
        self.assertEqual(jsonutil.json_default(mixed), expected)
        self.assertEqual(jsonutil.json_default(frozenset(mixed)), expected)
        self.assertEqual(jsonutil.json_default(set()), [])

    def test_json_default_handles_bytes_utf8_and_invalid_utf8(self) -> None:
        self.assertEqual(jsonutil.json_default(b"hello world"), "hello world")
        decoded = jsonutil.json_default(b"ok-\xff-\xfe-end")
        self.assertIn("\ufffd", decoded)
        self.assertTrue(decoded.startswith("ok-"))
        self.assertTrue(decoded.endswith("-end"))

    def test_json_default_handles_dataclass_instance_and_dataclass_type(self) -> None:
        item = _Outer(name="job-1", inner=_Inner(path=Path("a/b"), color=_Color.RED))
        encoded = jsonutil.dumps(item, sort_keys=True)
        parsed = json.loads(encoded)
        self.assertEqual(
            parsed,
            {
                "inner": {"color": "red", "path": str(Path("a/b"))},
                "name": "job-1",
            },
        )
        # Dataclass *classes* must not be passed to asdict(); they fall back to str().
        cls_val = jsonutil.json_default(_Outer)
        self.assertIsInstance(cls_val, str)
        self.assertIn("_Outer", cls_val)

    def test_json_default_falls_back_to_str_for_unknown_objects(self) -> None:
        obj = _CustomObject("opaque")
        self.assertEqual(jsonutil.json_default(obj), "custom:opaque")
        self.assertEqual(json.loads(jsonutil.dumps({"x": obj})), {"x": "custom:opaque"})

    def test_dumps_and_dump_wire_fallback_and_respect_caller_default(self) -> None:
        payload = {
            "path": Path("x/y.txt"),
            "tags": {"b", "a"},
            "when": date(2027, 1, 2),
        }
        text = jsonutil.dumps(payload, indent=2, sort_keys=True)
        self.assertIn("\n", text)
        self.assertEqual(
            json.loads(text),
            {"path": str(Path("x/y.txt")), "tags": ["a", "b"], "when": "2027-01-02"},
        )

        # Caller-supplied default overrides json_default via setdefault().
        overridden = jsonutil.dumps({"p": Path("z")}, default=lambda _: "override")
        self.assertEqual(json.loads(overridden), {"p": "override"})

        buf = io.StringIO()
        jsonutil.dump(payload, buf, sort_keys=True)
        self.assertEqual(
            json.loads(buf.getvalue()),
            {"path": str(Path("x/y.txt")), "tags": ["a", "b"], "when": "2027-01-02"},
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "state.json"
            with out_path.open("w", encoding="utf-8") as fh:
                jsonutil.dump({"raw": b"abc"}, fh)
            self.assertEqual(
                json.loads(out_path.read_text(encoding="utf-8")),
                {"raw": "abc"},
            )


class TestVLLMInferenceEngine(unittest.TestCase):
    def test_task_type_and_valid_payload_raises_not_implemented(self) -> None:
        self.assertEqual(VLLMInferenceEngine.task_type, "inference")
        cfg = HiveConfig()
        with self.assertRaisesRegex(NotImplementedError, "vendored vLLM snapshot"):
            VLLMInferenceEngine(cfg, {"model": "gemma-3:latest", "prompt": "hi"})

    def test_sanitizes_payload_before_deferred_error(self) -> None:
        cfg = HiveConfig()
        bad_payloads = [
            {"task_type": "training", "model": "gemma-3:latest"},
            {"model": ""},
            {"model": "bad;rm -rf /"},
            {"model": "gemma-3:latest", "tensor_parallel_size": 0},
            {"model": "gemma-3:latest", "pipeline_parallel_size": 129},
            {"model": "gemma-3:latest", "prompt": "x" * 8193},
            {"model": "gemma-3:latest", "dtype": "int4"},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    VLLMInferenceEngine(cfg, payload)

    def test_valid_payload_populates_sanitized_fields_and_drops_unknown_keys(self) -> None:
        cfg = HiveConfig()
        engine = VLLMInferenceEngine.__new__(VLLMInferenceEngine)
        with self.assertRaises(NotImplementedError):
            engine.__init__(
                cfg,
                {
                    "model": "gemma-3:latest",
                    "tensor_parallel_size": 2,
                    "pipeline_parallel_size": 4,
                    "dtype": "bfloat16",
                    "unexpected_key": "must-be-dropped",
                },
            )
        self.assertNotIn("unexpected_key", engine.payload)
        self.assertEqual(engine.payload["model"], "gemma-3:latest")
        self.assertEqual(engine.tensor_parallel_size, 2)
        self.assertEqual(engine.pipeline_parallel_size, 4)
        self.assertEqual(engine.max_model_len, cfg.vllm_max_model_len)
        self.assertEqual(engine.dtype, cfg.vllm_dtype)

    def test_generate_raises_not_implemented(self) -> None:
        engine = VLLMInferenceEngine.__new__(VLLMInferenceEngine)
        with self.assertRaisesRegex(NotImplementedError, "vendored vLLM snapshot"):
            engine.generate("hello")


class TestDeepSpeedTrainingEngine(unittest.TestCase):
    def test_task_type_and_valid_payload_raises_not_implemented(self) -> None:
        self.assertEqual(DeepSpeedTrainingEngine.task_type, "training")
        cfg = HiveConfig()
        with self.assertRaisesRegex(NotImplementedError, "vendored DeepSpeed snapshot"):
            DeepSpeedTrainingEngine(cfg, {"model": "gemma-3:latest", "deepspeed_zero_stage": 2})

    def test_sanitizes_payload_before_deferred_error(self) -> None:
        cfg = HiveConfig()
        bad_payloads = [
            {"task_type": "inference", "model": "gemma-3:latest"},
            {"model": ""},
            {"model": "bad;injection"},
            {"model": "gemma-3:latest", "deepspeed_zero_stage": 4},
            {"model": "gemma-3:latest", "deepspeed_zero_stage": -1},
            {"model": "gemma-3:latest", "data_parallel_size": 1025},
            {"model": "gemma-3:latest", "dataset": "bad;dataset"},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    DeepSpeedTrainingEngine(cfg, payload)

    def test_valid_payload_populates_sanitized_fields_and_drops_unknown_keys(self) -> None:
        cfg = HiveConfig()
        engine = DeepSpeedTrainingEngine.__new__(DeepSpeedTrainingEngine)
        with self.assertRaises(NotImplementedError):
            engine.__init__(
                cfg,
                {
                    "model": "gemma-3:latest",
                    "deepspeed_zero_stage": 3,
                    "tensor_parallel_size": 2,
                    "pipeline_parallel_size": 2,
                    "data_parallel_size": 4,
                    "dataset": "corpus/v1",
                    "unexpected_key": "must-be-dropped",
                },
            )
        self.assertNotIn("unexpected_key", engine.payload)
        self.assertEqual(engine.model, "gemma-3:latest")
        self.assertEqual(engine.deepspeed_zero_stage, 3)
        self.assertEqual(engine.tensor_parallel_size, 2)
        self.assertEqual(engine.pipeline_parallel_size, 2)
        self.assertEqual(engine.data_parallel_size, 4)
        self.assertEqual(engine.payload["dataset"], "corpus/v1")

    def test_initialize_raises_not_implemented(self) -> None:
        engine = DeepSpeedTrainingEngine.__new__(DeepSpeedTrainingEngine)
        with self.assertRaisesRegex(NotImplementedError, "vendored DeepSpeed snapshot"):
            engine.initialize()


if __name__ == "__main__":
    unittest.main()
