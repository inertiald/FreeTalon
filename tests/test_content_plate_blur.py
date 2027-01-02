"""Tests for the engine-side plate blur in the generated-video path.

Site rules mirrored (inertiald.com plate-blur, live 2026-12-09):
boxes expanded 30%, 10x mosaic, no plate -> byte-identical
passthrough, and FAIL-CLOSED - any detection/blur failure raises
and no video is produced. The production ONNX model is absent on
seeker7 (it lives only in the site repo on seeker88), so these
tests use stub detectors, plus pins that the production factory
fails closed when the model or runtime is unavailable.
"""

import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

from PIL import Image

from freetalon.content import plate_blur, video
from freetalon.content.plate_blur import PlateBlurError, PlateBox


def _jpeg_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


def _plate_still() -> bytes:
    """A 200x100 still: dark body, one bright 'plate' rectangle
    at (80, 40)-(120, 60) carrying fine detail (alternating
    columns) that a 10x mosaic must destroy."""
    image = Image.new("RGB", (200, 100), (30, 30, 30))
    for x in range(80, 120):
        color = (255, 255, 255) if x % 2 == 0 else (0, 0, 0)
        for y in range(40, 60):
            image.putpixel((x, y), color)
    return _jpeg_bytes(image)


def _stub_detector(image):
    return [PlateBox(left=80, top=40, right=120, bottom=60, confidence=0.9)]


def _empty_detector(image):
    return []


def _broken_detector(image):
    raise RuntimeError("detector exploded")


class BlurStillTests(unittest.TestCase):
    def test_plate_region_is_mosaicked_and_rest_is_untouched(self):
        data = _plate_still()
        out = plate_blur.blur_still(data, _stub_detector)
        self.assertNotEqual(out, data)
        image = Image.open(io.BytesIO(out)).convert("RGB")
        # Inside the plate box the alternating per-pixel detail is
        # destroyed by the mosaic: sharp neighbour transitions
        # along the plate row collapse from ~40 to a handful.
        row = [image.getpixel((x, 50))[0] for x in range(80, 120)]
        transitions = sum(
            1 for a, b in zip(row, row[1:]) if abs(a - b) > 20
        )
        self.assertLess(transitions, 10)
        # Far outside the box the still is unchanged in character.
        self.assertEqual(image.getpixel((5, 5)), (30, 30, 30))

    def test_no_plate_is_byte_identical_passthrough(self):
        data = _plate_still()
        self.assertEqual(plate_blur.blur_still(data, _empty_detector), data)

    def test_detector_failure_is_closed(self):
        with self.assertRaises(PlateBlurError):
            plate_blur.blur_still(_plate_still(), _broken_detector)

    def test_undecodable_still_is_closed(self):
        with self.assertRaises(PlateBlurError):
            plate_blur.blur_still(b"not an image", _empty_detector)

    def test_blur_stills_fails_whole_list_on_one_failure(self):
        calls = []

        def flaky(image):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("second still failed")
            return []

        with self.assertRaises(PlateBlurError):
            plate_blur.blur_stills([_plate_still(), _plate_still()], flaky)


class ExpansionTests(unittest.TestCase):
    def test_box_expands_30_percent(self):
        # 40x20 box -> +6px each side horizontally (30% of 40 / 2
        # per side is 6), +3px vertically.
        region = plate_blur.expand_box(
            PlateBox(left=80, top=40, right=120, bottom=60), 200, 100
        )
        self.assertEqual(region, (74, 37, 126, 63))

    def test_expansion_clamps_to_bounds(self):
        region = plate_blur.expand_box(
            PlateBox(left=0, top=0, right=20, bottom=10), 200, 100
        )
        self.assertEqual(region[0], 0)
        self.assertEqual(region[1], 0)


class ProductionFactoryTests(unittest.TestCase):
    def test_missing_model_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "license-plate-v1n.onnx")
            with self.assertRaises(PlateBlurError) as ctx:
                plate_blur.make_onnx_detector(missing)
            self.assertIn("not found", str(ctx.exception))

    def test_present_model_without_runtime_fails_closed(self):
        # A dummy file at the model path must still fail closed on
        # a box without onnxruntime/numpy - never a silent pass.
        try:
            import onnxruntime  # noqa: F401
            import numpy  # noqa: F401
        except Exception:
            pass
        else:
            self.skipTest("onnxruntime+numpy present on this box")
        with tempfile.NamedTemporaryFile(suffix=".onnx") as fh:
            fh.write(b"not a real model")
            fh.flush()
            with self.assertRaises(PlateBlurError):
                plate_blur.make_onnx_detector(fh.name)

    def test_default_model_path_is_configurable(self):
        with mock.patch.dict(
            os.environ, {"FREETALON_PLATE_MODEL": "/var/lib/freetalon/somewhere/plate.onnx"}
        ):
            self.assertEqual(
                str(plate_blur.default_model_path()), "/var/lib/freetalon/somewhere/plate.onnx"
            )


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not on PATH"
)
class RenderVideoPlateBlurTests(unittest.TestCase):
    def _stills(self):
        return [_plate_still(), _plate_still()]

    def test_render_with_stub_detector_produces_video(self):
        result = video.render_video(
            self._stills(), "Shakedown Run", plate_detector=_stub_detector
        )
        self.assertEqual((result.width, result.height), (1920, 1080))
        self.assertGreater(len(result.data), 50_000)

    def test_render_detector_failure_produces_no_video(self):
        with self.assertRaises(PlateBlurError):
            video.render_video(
                self._stills(), "Shakedown Run", plate_detector=_broken_detector
            )

    def test_render_without_detector_fails_closed_when_model_absent(self):
        # No detector injected -> the production factory runs; with
        # the model path pointed at a missing file it must raise
        # before any encode, so no unblurred video can ship.
        with mock.patch.dict(
            os.environ, {"FREETALON_PLATE_MODEL": "/nonexistent/plate.onnx"}
        ):
            with self.assertRaises(PlateBlurError):
                video.render_video(self._stills(), "Shakedown Run")


if __name__ == "__main__":
    unittest.main()
