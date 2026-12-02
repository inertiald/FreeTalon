"""Tests for the frame-extraction engine wiring (CPU #48).

The site shipped its frames route in CPU #42 (PUT
/api/internal/content/[id]/frames/[filename], names derived by
extractedFrameFilenameFor in src/lib/content-queue.ts), but the
claim loop never called it: the generator's extractor discarded
timestamps and the queue client had no submit_frame. These tests
pin the wiring that closes that gap:

- frames.extract_frames_timed keeps each frame's timestamp and
  dimensions while extract_frames keeps its bytes-only contract;
- queue_client.extracted_frame_filename mirrors the site's
  derivation exactly, and submit_frame PUTs to the frames route
  with the X-Frame-* metadata headers;
- the generator uploads the timed frames it extracted for vision
  grounding, in order, before the drafts submit - advisory
  throughout: an upload failure never holds an entry back, and a
  plain-bytes extractor (no timestamps) uploads nothing.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from freetalon.content import frames
from freetalon.content.frames import TimedFrame
from freetalon.content.generator import ContentGenerator
from freetalon.content.queue_client import (
    ContentQueueClient,
    ContentQueueError,
    extracted_frame_filename,
)

_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def _completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=""
    )


def _fake_run(probe_stdout='{"format": {"duration": "40.0"}}'):
    def run(command, **kwargs):
        if "-show_format" in command:
            return _completed(stdout=probe_stdout)
        with open(command[-1], "wb") as fh:
            fh.write(_JPEG)
        return _completed()

    return run


class TimedExtractionTests(unittest.TestCase):
    def test_timed_frames_carry_timestamps_in_stream_order(self):
        with mock.patch("subprocess.run", side_effect=_fake_run()):
            result = frames.extract_frames_timed(b"video-bytes")
        self.assertEqual(
            [f.timestamp_seconds for f in result], [0.0, 10.0, 20.0, 30.0]
        )
        self.assertTrue(all(isinstance(f, TimedFrame) for f in result))
        self.assertTrue(all(f.data[:2] == b"\xff\xd8" for f in result))
        # The fake JPEG carries no SOF marker, so dims stay unknown
        # rather than guessed.
        self.assertTrue(all(f.width is None and f.height is None for f in result))

    def test_bytes_contract_unchanged(self):
        with mock.patch("subprocess.run", side_effect=_fake_run()):
            result = frames.extract_frames(b"video-bytes")
        self.assertEqual(len(result), frames.MAX_FRAMES)
        self.assertTrue(all(isinstance(f, bytes) for f in result))

    def test_timed_empty_input_rejected(self):
        with self.assertRaises(ValueError):
            frames.extract_frames_timed(b"")


class FrameFilenameTests(unittest.TestCase):
    """The derivation must match the site's extractedFrameFilenameFor
    character for character - the route rejects anything else."""

    def test_site_example_shape(self):
        self.assertEqual(
            extracted_frame_filename("clip.mp4", 3, 12.5),
            "clip-frame-003-t12.50.jpg",
        )

    def test_first_frame(self):
        self.assertEqual(
            extracted_frame_filename("lap.mp4", 0, 0.0),
            "lap-frame-000-t0.00.jpg",
        )

    def test_multi_dot_name_strips_only_last_extension(self):
        self.assertEqual(
            extracted_frame_filename("my.clip.v2.mp4", 12, 5.0),
            "my.clip.v2-frame-012-t5.00.jpg",
        )

    def test_no_extension_keeps_whole_name(self):
        self.assertEqual(
            extracted_frame_filename("clip", 1, 2.5), "clip-frame-001-t2.50.jpg"
        )

    def test_leading_dot_is_not_an_extension(self):
        # Site rule: the dot must be at index > 0 to split.
        self.assertEqual(
            extracted_frame_filename(".mp4", 0, 0.0), ".mp4-frame-000-t0.00.jpg"
        )

    def test_negative_index_clamps_to_zero(self):
        self.assertEqual(
            extracted_frame_filename("clip.mp4", -2, 1.0),
            "clip-frame-000-t1.00.jpg",
        )


class SubmitFrameClientTests(unittest.TestCase):
    def _client(self, status=200, body=b'{"entry": {}}'):
        calls = []

        def transport(method, url, headers, payload):
            calls.append((method, url, headers, payload))
            return status, body

        client = ContentQueueClient("http://site.test", "sekrit", transport=transport)
        return client, calls

    def test_put_shape_and_metadata_headers(self):
        client, calls = self._client()
        client.submit_frame(
            "e1", "lap.mp4", 3, 12.5, b"\xff\xd8frame", width=1280, height=720
        )
        (method, url, headers, payload), = calls
        self.assertEqual(method, "PUT")
        self.assertEqual(
            url,
            "http://site.test/api/internal/content/e1/frames/"
            "lap-frame-003-t12.50.jpg",
        )
        self.assertEqual(headers["Authorization"], "Bearer sekrit")
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(headers["X-Frame-Timestamp-Seconds"], "12.50")
        self.assertEqual(headers["X-Frame-Width"], "1280")
        self.assertEqual(headers["X-Frame-Height"], "720")
        self.assertEqual(payload, b"\xff\xd8frame")

    def test_dimension_headers_omitted_when_unknown(self):
        client, calls = self._client()
        client.submit_frame("e1", "lap.mp4", 0, 0.0, b"\xff\xd8frame")
        (_, _, headers, _), = calls
        self.assertNotIn("X-Frame-Width", headers)
        self.assertNotIn("X-Frame-Height", headers)
        self.assertEqual(headers["X-Frame-Timestamp-Seconds"], "0.00")

    def test_error_status_carries_server_message(self):
        body = json.dumps({"error": "Media not found"}).encode()
        client, _ = self._client(status=404, body=body)
        with self.assertRaises(ContentQueueError) as ctx:
            client.submit_frame("e1", "lap.mp4", 0, 0.0, b"x")
        self.assertIn("404", str(ctx.exception))
        self.assertIn("Media not found", str(ctx.exception))


# ---------- Generator wiring ----------


class _StubClient:
    """Queue-client double: serves the video bytes, records every
    call in order, and can be told to fail frame uploads."""

    def __init__(self, entries, media, frame_error=None):
        self._entries = entries
        self._media = media
        self._frame_error = frame_error
        self.calls: list[tuple] = []
        self.submitted: dict[str, dict] = {}
        self.failed: dict[str, str] = {}

    def list_received(self):
        return self._entries

    def claim(self, entry_id):
        self.calls.append(("claim", entry_id))
        return {}

    def fail(self, entry_id, error):
        self.failed[entry_id] = error
        return {}

    def submit_drafts(self, entry_id, drafts):
        self.calls.append(("submit", entry_id))
        self.submitted[entry_id] = drafts
        return {}

    def fetch_media(self, entry_id, filename):
        self.calls.append(("fetch", entry_id, filename))
        return self._media[filename]

    def submit_frame(
        self, entry_id, video_filename, index, timestamp_seconds, data, **kw
    ):
        self.calls.append(
            ("frame", entry_id, video_filename, index, timestamp_seconds, data, kw)
        )
        if self._frame_error is not None:
            raise self._frame_error
        return {}


_VIDEO_ITEM = {
    "kind": "video",
    "filename": "lap.mp4",
    "originalName": "lap.mp4",
    "size": 5_000_000,
}
_VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128

_TIMED = [
    TimedFrame(timestamp_seconds=0.0, data=b"frame-zero", width=320, height=240),
    TimedFrame(timestamp_seconds=10.0, data=b"frame-ten", width=320, height=240),
]


def _entry():
    return {
        "id": "e1",
        "blurb": "Shakedown day at the home track.",
        "outputs": ["blog"],
        "media": [dict(_VIDEO_ITEM)],
    }


def _chat(system_prompt, user_prompt):
    return "# Post\n\nBody."


def _vision(raw):
    return "A red coupe on track."


class GeneratorFrameUploadTests(unittest.TestCase):
    def _run(self, frames_result, client=None, vision=_vision):
        if client is None:
            client = _StubClient([_entry()], {"lap.mp4": _VIDEO_BYTES})

        def fake_frames(raw):
            if isinstance(frames_result, Exception):
                raise frames_result
            return frames_result

        generator = ContentGenerator(
            client, _chat, vision=vision, frames=fake_frames
        )
        results = generator.run_once()
        return results, client

    def test_timed_frames_upload_in_order_before_drafts(self):
        results, client = self._run(_TIMED)
        self.assertEqual([r.outcome for r in results], ["drafts-ready"])
        frame_calls = [c for c in client.calls if c[0] == "frame"]
        self.assertEqual(len(frame_calls), 2)
        _, _, video_filename, index, ts, data, kw = frame_calls[0]
        self.assertEqual((video_filename, index, ts, data), ("lap.mp4", 0, 0.0, b"frame-zero"))
        self.assertEqual(kw, {"width": 320, "height": 240})
        _, _, _, index, ts, data, _ = frame_calls[1]
        self.assertEqual((index, ts, data), (1, 10.0, b"frame-ten"))
        kinds = [c[0] for c in client.calls]
        self.assertLess(kinds.index("frame"), kinds.index("submit"))

    def test_upload_failure_never_holds_the_entry_back(self):
        client = _StubClient(
            [_entry()],
            {"lap.mp4": _VIDEO_BYTES},
            frame_error=ContentQueueError("site said no"),
        )
        with self.assertLogs("freetalon.content", level="ERROR") as logs:
            results, client = self._run(_TIMED, client=client)
        self.assertEqual([r.outcome for r in results], ["drafts-ready"])
        self.assertIn("blog", client.submitted["e1"])
        self.assertTrue(any("frame upload failed" in line for line in logs.output))

    def test_frames_upload_without_vision_configured(self):
        results, client = self._run(_TIMED, vision=None)
        self.assertEqual([r.outcome for r in results], ["drafts-ready"])
        self.assertEqual(len([c for c in client.calls if c[0] == "frame"]), 2)

    def test_plain_bytes_extractor_uploads_nothing_but_still_grounds(self):
        results, client = self._run([b"frame-zero", b"frame-ten"])
        self.assertEqual([r.outcome for r in results], ["drafts-ready"])
        self.assertEqual([c for c in client.calls if c[0] == "frame"], [])

    def test_extraction_failure_uploads_nothing_and_still_drafts(self):
        results, client = self._run(RuntimeError("ffmpeg extracted no frames"))
        self.assertEqual([r.outcome for r in results], ["drafts-ready"])
        self.assertEqual([c for c in client.calls if c[0] == "frame"], [])
        self.assertIn("blog", client.submitted["e1"])


if __name__ == "__main__":
    unittest.main()
