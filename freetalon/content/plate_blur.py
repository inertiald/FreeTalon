"""Engine-side license-plate blur for generated video stills.

The site's image pipeline (inertiald.com, src/lib/plate-blur.ts,
live 2026-12-09 in commits 498005d + 2587958) blurs plates on every
processed image derivative it writes, FAIL-CLOSED: a blur failure
fails the upload rather than storing an unblurred derivative, and
a still with no detected plate passes through byte-identical.

Generated VIDEO was the uncovered path: freetalon.content.video
renders the MP4 on seeker7 from the engine's own local treated
copies, so no site-side hook ever sees those stills. This module
is the engine-side step, applied to every still BEFORE the ffmpeg
encode in render_video. It mirrors the site rules:

  * detector: the same model, morsetechlab YOLOv11n ONNX at
    models/license-plate-v1n.onnx (path configurable via the
    FREETALON_PLATE_MODEL env var or the model_path argument);
  * each detected box is expanded by 30% before blurring;
  * blur is a 10x mosaic (pixelation), not a soft gaussian;
  * no plate detected -> the still passes through byte-identical;
  * FAIL-CLOSED: if detection or blur cannot run for any reason
    (model file missing, onnxruntime/numpy unavailable, detector
    error, undecodable still), PlateBlurError is raised and the
    caller must produce NO video - an unblurred video must never
    ship. render_video propagates the error; the generator's
    existing advisory handling then simply ships no video for
    that entry (its text drafts and treated photos are unaffected,
    and the stills the site received through its own routes were
    already blurred site-side).

The detector is injectable: any callable taking a PIL RGB image
and returning a list of PlateBox. Unit tests use stub detectors;
the production detector (make_onnx_detector) lazily imports
onnxruntime + numpy and raises PlateBlurError if either the model
or the runtime is unavailable on the box.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image

# Site rules, mirrored (see module docstring).
BOX_EXPANSION = 0.30
MOSAIC_FACTOR = 10
DEFAULT_CONFIDENCE = 0.25
_INPUT_SIZE = 640

_MODEL_ENV_VAR = "FREETALON_PLATE_MODEL"
_DEFAULT_MODEL_RELATIVE = Path("models") / "license-plate-v1n.onnx"


class PlateBlurError(RuntimeError):
    """Plate detection/blur could not run. Fail-closed: the
    caller must not ship the affected video unblurred."""


@dataclass(frozen=True)
class PlateBox:
    """One detected plate, in source-image pixel coordinates."""

    left: float
    top: float
    right: float
    bottom: float
    confidence: float = 1.0


# detector(image) -> [PlateBox, ...]; raises on any failure.
PlateDetector = Callable[[Image.Image], list[PlateBox]]


def default_model_path() -> Path:
    """The configured plate-model path: $FREETALON_PLATE_MODEL,
    else <repo root>/models/license-plate-v1n.onnx."""
    override = os.environ.get(_MODEL_ENV_VAR)
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / _DEFAULT_MODEL_RELATIVE


def expand_box(box: PlateBox, width: int, height: int) -> tuple[int, int, int, int]:
    """The site's 30% expansion, clamped to the image bounds."""
    w = box.right - box.left
    h = box.bottom - box.top
    left = max(0, int(box.left - w * BOX_EXPANSION / 2))
    top = max(0, int(box.top - h * BOX_EXPANSION / 2))
    right = min(width, int(box.right + w * BOX_EXPANSION / 2))
    bottom = min(height, int(box.bottom + h * BOX_EXPANSION / 2))
    return left, top, right, bottom


def mosaic_region(image: Image.Image, region: tuple[int, int, int, int]) -> Image.Image:
    """Pixelate one region with the site's 10x mosaic: shrink the
    crop by MOSAIC_FACTOR, then scale it back with NEAREST."""
    left, top, right, bottom = region
    if right <= left or bottom <= top:
        return image
    crop = image.crop(region)
    small_w = max(1, crop.width // MOSAIC_FACTOR)
    small_h = max(1, crop.height // MOSAIC_FACTOR)
    mosaic = crop.resize((small_w, small_h), Image.BILINEAR).resize(
        crop.size, Image.NEAREST
    )
    out = image.copy()
    out.paste(mosaic, (left, top))
    return out


def blur_image(image: Image.Image, detector: PlateDetector) -> tuple[Image.Image, int]:
    """Detect plates in one RGB image and mosaic every box.
    Returns (image, box_count). Any detector failure raises
    PlateBlurError - fail-closed, never a silent passthrough."""
    try:
        boxes = detector(image)
    except PlateBlurError:
        raise
    except Exception as exc:
        raise PlateBlurError(
            f"plate detection failed: {type(exc).__name__}: {exc}"
        ) from exc
    out = image
    count = 0
    for box in boxes or []:
        out = mosaic_region(out, expand_box(box, image.width, image.height))
        count += 1
    return out, count


def blur_still(data: bytes, detector: PlateDetector) -> bytes:
    """Blur one still (encoded image bytes, as the video path
    carries them). No plate -> the ORIGINAL bytes, byte-identical
    (the site rule). Plate(s) -> re-encoded JPEG bytes with every
    box mosaicked. Undecodable input or any detector/blur failure
    raises PlateBlurError."""
    try:
        with Image.open(io.BytesIO(data)) as raw:
            image = raw.convert("RGB")
    except Exception as exc:
        raise PlateBlurError(
            f"still is not a decodable image: {type(exc).__name__}: {exc}"
        ) from exc
    blurred, count = blur_image(image, detector)
    if count == 0:
        return data
    buffer = io.BytesIO()
    blurred.save(buffer, "JPEG", quality=95)
    return buffer.getvalue()


def blur_stills(stills: list[bytes], detector: PlateDetector) -> list[bytes]:
    """Blur every still for a video, in order. The first failure
    raises PlateBlurError and NO list is returned - the caller
    must not encode a partially blurred video."""
    return [blur_still(data, detector) for data in stills]


# ---------- Production ONNX detector (lazy, fail-closed) ----------


def make_onnx_detector(
    model_path: str | Path | None = None,
    confidence: float = DEFAULT_CONFIDENCE,
) -> PlateDetector:
    """Build the production detector over the YOLOv11n ONNX model.

    Raises PlateBlurError immediately if the model file is absent
    or onnxruntime/numpy are not installed - the caller treats
    that exactly like a detection failure (no video ships). The
    session is created lazily on first use so importing this
    module never requires the heavy runtime.
    """
    path = Path(model_path) if model_path is not None else default_model_path()
    if not path.is_file():
        raise PlateBlurError(
            f"plate model not found at {path}; refusing to run "
            "video plate blur without it (fail-closed)"
        )
    try:
        import numpy  # noqa: F401  (presence check; used in _detect)
        import onnxruntime  # noqa: F401
    except Exception as exc:
        raise PlateBlurError(
            f"onnxruntime/numpy unavailable ({type(exc).__name__}: {exc}); "
            "refusing to run video plate blur (fail-closed)"
        ) from exc

    state: dict = {}

    def _session():
        if "session" not in state:
            import onnxruntime

            state["session"] = onnxruntime.InferenceSession(
                str(path), providers=["CPUExecutionProvider"]
            )
            state["input_name"] = state["session"].get_inputs()[0].name
        return state["session"], state["input_name"]

    def _detect(image: Image.Image) -> list[PlateBox]:
        import numpy

        session, input_name = _session()
        orig_w, orig_h = image.size
        resized = image.resize((_INPUT_SIZE, _INPUT_SIZE), Image.BILINEAR)
        array = numpy.asarray(resized, dtype=numpy.float32) / 255.0
        tensor = array.transpose(2, 0, 1)[None, :, :, :]
        outputs = session.run(None, {input_name: tensor})
        # YOLOv11 detection head: (1, 4 + classes, anchors); the
        # plate model has a single class. Rows: cx, cy, w, h, score.
        preds = outputs[0][0].transpose(1, 0)
        if preds.shape[1] < 5:
            raise PlateBlurError(
                f"unexpected plate-model output shape {outputs[0].shape}"
            )
        scores = preds[:, 4:].max(axis=1)
        boxes: list[PlateBox] = []
        scale_x = orig_w / _INPUT_SIZE
        scale_y = orig_h / _INPUT_SIZE
        for row, score in zip(preds, scores):
            if float(score) < confidence:
                continue
            cx, cy, w, h = (float(v) for v in row[:4])
            boxes.append(
                PlateBox(
                    left=(cx - w / 2) * scale_x,
                    top=(cy - h / 2) * scale_y,
                    right=(cx + w / 2) * scale_x,
                    bottom=(cy + h / 2) * scale_y,
                    confidence=float(score),
                )
            )
        return _nms(boxes)

    return _detect


def _nms(boxes: list[PlateBox], iou_threshold: float = 0.45) -> list[PlateBox]:
    """Greedy non-max suppression, highest confidence first."""
    ordered = sorted(boxes, key=lambda b: b.confidence, reverse=True)
    kept: list[PlateBox] = []
    for box in ordered:
        if all(_iou(box, other) <= iou_threshold for other in kept):
            kept.append(box)
    return kept


def _iou(a: PlateBox, b: PlateBox) -> float:
    left = max(a.left, b.left)
    top = max(a.top, b.top)
    right = min(a.right, b.right)
    bottom = min(a.bottom, b.bottom)
    if right <= left or bottom <= top:
        return 0.0
    inter = (right - left) * (bottom - top)
    area_a = (a.right - a.left) * (a.bottom - a.top)
    area_b = (b.right - b.left) * (b.bottom - b.top)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0
