"""CHIRP mathematically derived visual — Nonlinear IFS (Fractal Flame) engine.

Implements the 2026-12-30 design slice (``docs/chirp-fractal-design.md``):
every live fleet node heard via broadcast-only CHIRP packets becomes an
independent contractive nonlinear transform (generator) in a shared Iterated
Function System.  Adding, removing, or changing a single node's state cascades
through the entire rendered attractor by construction.

Constraints enforced by construction:
- Broadcast-only inputs: consumes ``chirp_derive.derive_peer()`` dicts
  (identity, timestamps, cumulative counters); zero central server state.
- Nothing static: continuous phase modulation from monotonic time + live
  packet arrival state.
- Stale = gap, NEVER zero: silent nodes are excluded from the generator pool
  (reshaping the global attractor); unknown (``None``) metrics are tracked in
  ``missing_metrics`` and left at neutral mathematical identity rather than
  substituted with ``0.0``.
- Packet timing is a first-class metric: ``lag_ms``, ``jitter_ms``,
  ``seq_gaps``, and ``drift_ppm`` directly drive nonlinear variation weights
  and transform shear/precession.
- Pure stdlib only (no PIL/numpy dependency); writes PNG, PPM, Linux fbdev
  RGB565/BGRA32 buffers, and ANSI terminal previews directly.

BOUNDARY: Display hearsay only (same boundary as ``chirp_derive`` and
``GOSSIP.md``). Never feed outputs to control decisions.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import random
import statistics
import struct
import sys
import zlib
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

try:  # repo import
    from . import chirp_derive as _chirp_derive
except ImportError:  # standalone / sibling import
    _chirp_derive = None  # type: ignore[assignment]

STAGE_FRESH = getattr(_chirp_derive, "STAGE_FRESH", "fresh")
STAGE_STALE = getattr(_chirp_derive, "STAGE_STALE", "stale")
STAGE_FADING = getattr(_chirp_derive, "STAGE_FADING", "fading")
STAGE_SILENT = getattr(_chirp_derive, "STAGE_SILENT", "silent")

MAX_CONTRACTION_NORM = 0.78  # Strict Banach contraction ceiling (< 1.0)
BURN_IN_STEPS = 20
DEFAULT_WIDTH = 320
DEFAULT_HEIGHT = 240
DEFAULT_ITERATIONS = 30_000


def _clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else hi if value > hi else value


def _hash_unit_floats(node_id: str, count: int = 6) -> tuple[float, ...]:
    """Deterministically map a node identity into ``count`` floats in [0, 1)."""
    digest = hashlib.sha256(node_id.encode("utf-8")).digest()
    out: list[float] = []
    for i in range(count):
        chunk = digest[(i * 4) % len(digest): (i * 4) % len(digest) + 4]
        val = int.from_bytes(chunk, "big") / float(1 << 32)
        out.append(val)
    return tuple(out)


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[float, float, float]:
    """Convert HSV (each in [0, 1]) to RGB floats in [0, 1]."""
    h = h % 1.0
    i = int(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)
    sector = i % 6
    if sector == 0:
        return (v, t, p)
    if sector == 1:
        return (q, v, p)
    if sector == 2:
        return (p, v, t)
    if sector == 3:
        return (p, q, v)
    if sector == 4:
        return (t, p, v)
    return (v, p, q)


def _matrix_spectral_norm(a: float, b: float, c: float, d: float) -> float:
    """Exact largest singular value of 2x2 matrix [[a, b], [c, d]]."""
    # For M = [[a,b],[c,d]], M^T M has trace = a^2+b^2+c^2+d^2 and det = (ad-bc)^2.
    tr = a * a + b * b + c * c + d * d
    det = a * d - b * c
    disc = max(0.0, tr * tr - 4.0 * det * det)
    return math.sqrt(0.5 * (tr + math.sqrt(disc)))


def _jitter_spread_ms(jitter_values: Any) -> float | None:
    """Compute a robust timing-jitter spread (median absolute ms) or None."""
    if not isinstance(jitter_values, Sequence) or isinstance(jitter_values, (str, bytes)):
        return None
    nums = [
        abs(float(x))
        for x in jitter_values
        if isinstance(x, (int, float)) and not isinstance(x, bool)
    ]
    if not nums:
        return None
    return float(statistics.median(nums))


@dataclass(frozen=True)
class NodeTransform:
    """One fleet node's nonlinear IFS generator."""

    node_id: str
    active: bool
    stage: str
    prob: float
    # Contractive affine map: x' = a*x + b*y + tx, y' = c*x + d*y + ty
    a: float
    b: float
    c: float
    d: float
    tx: float
    ty: float
    # Normalized nonlinear variation weights (sum == 1.0 when active)
    w_linear: float
    w_sinusoidal: float
    w_spherical: float
    w_swirl: float
    w_horseshoe: float
    # Generator RGB tint in [0, 1]
    color: tuple[float, float, float]
    known_metrics: tuple[str, ...] = field(default_factory=tuple)
    missing_metrics: tuple[str, ...] = field(default_factory=tuple)

    @property
    def spectral_norm(self) -> float:
        return _matrix_spectral_norm(self.a, self.b, self.c, self.d)

    def apply(self, x: float, y: float) -> tuple[float, float]:
        """Evaluate F_i(x, y) = sum_m w_m * V_m(A_i * [x, y]^T + t_i)."""
        ax = self.a * x + self.b * y + self.tx
        ay = self.c * x + self.d * y + self.ty
        r2 = ax * ax + ay * ay
        r = math.sqrt(r2)

        ox = 0.0
        oy = 0.0

        if self.w_linear > 0.0:
            ox += self.w_linear * ax
            oy += self.w_linear * ay

        if self.w_sinusoidal > 0.0:
            ox += self.w_sinusoidal * math.sin(ax)
            oy += self.w_sinusoidal * math.sin(ay)

        if self.w_spherical > 0.0:
            inv = 1.0 / (r2 + 0.15)  # regularized so origin never explodes
            ox += self.w_spherical * ax * inv
            oy += self.w_spherical * ay * inv

        if self.w_swirl > 0.0:
            sr2 = math.sin(r2)
            cr2 = math.cos(r2)
            ox += self.w_swirl * (ax * sr2 - ay * cr2)
            oy += self.w_swirl * (ax * cr2 + ay * sr2)

        if self.w_horseshoe > 0.0:
            inv_r = 1.0 / (r + 0.15)
            ox += self.w_horseshoe * ((ax - ay) * (ax + ay) * inv_r)
            oy += self.w_horseshoe * (2.0 * ax * ay * inv_r)

        # Soft radial clamp keeps extreme orbits bounded inside [-4, 4]
        if not (math.isfinite(ox) and math.isfinite(oy)):
            return (self.tx, self.ty)
        mag = math.hypot(ox, oy)
        if mag > 4.0:
            scale = 4.0 / mag
            ox *= scale
            oy *= scale
        return (ox, oy)


def node_to_transform(
    node_id: str,
    derived: Mapping[str, Any],
    *,
    phase_s: float = 0.0,
) -> NodeTransform:
    """Map one peer's ``chirp_derive.derive_peer()`` dict to a ``NodeTransform``.

    Stale = gap, never zero:
    - ``stage == "silent"`` or ``packets == 0`` returns ``active=False, prob=0.0``.
    - Any ``None`` / unknown metric is recorded in ``missing_metrics`` and
      leaves its parameter at its neutral identity instead of substituting 0.
    """
    u_r, u_phi, u_theta, u_hue, u_asym, u_var = _hash_unit_floats(node_id, 6)

    stage = str(derived.get("stage") or STAGE_SILENT)
    packets = derived.get("packets")
    pkt_count = int(packets) if isinstance(packets, int) and not isinstance(packets, bool) else 0
    age_s = derived.get("age_s")
    age_val = float(age_s) if isinstance(age_s, (int, float)) and not isinstance(age_s, bool) else None

    known: list[str] = []
    missing: list[str] = []

    # Asymmetric focal anchor derived strictly from node identity (no center)
    anchor_r = 0.24 + 0.54 * (u_r ** 0.7)
    anchor_phi = 2.0 * math.pi * u_phi + 0.08 * math.sin(0.25 * phase_s + u_asym * 6.283)
    tx = anchor_r * math.cos(anchor_phi)
    ty = anchor_r * math.sin(anchor_phi)

    # Check silent / zero-packet exclusion (stale = gap, not zero)
    if stage == STAGE_SILENT or pkt_count <= 0:
        return NodeTransform(
            node_id=node_id,
            active=False,
            stage=stage,
            prob=0.0,
            a=0.0,
            b=0.0,
            c=0.0,
            d=0.0,
            tx=tx,
            ty=ty,
            w_linear=1.0,
            w_sinusoidal=0.0,
            w_spherical=0.0,
            w_swirl=0.0,
            w_horseshoe=0.0,
            color=(0.35, 0.40, 0.48),
            known_metrics=(),
            missing_metrics=("stage_silent",),
        )

    # Probability weight: liveness stage + monotonic age decay (no zeroing)
    if stage == STAGE_FRESH:
        base_prob = 1.0
    elif stage == STAGE_STALE:
        base_prob = 0.55
    elif stage == STAGE_FADING:
        base_prob = 0.22
    else:
        base_prob = 0.40

    if age_val is not None:
        known.append("age_s")
        base_prob *= math.exp(-max(0.0, age_val) / 25.0)
    else:
        missing.append("age_s")

    # CPU busy -> contraction scale (neutral 0.56 when unknown, never 0% -> 0.44)
    cpu_raw = derived.get("cpu_busy_pct")
    if isinstance(cpu_raw, (int, float)) and not isinstance(cpu_raw, bool):
        known.append("cpu_busy_pct")
        cpu_norm = _clamp(float(cpu_raw) / 100.0, 0.0, 1.0)
        scale = 0.44 + 0.26 * cpu_norm
        base_prob *= 0.85 + 0.35 * cpu_norm
    else:
        missing.append("cpu_busy_pct")
        scale = 0.56

    # Frozen serving counter pinches contraction and flags visually
    svc_frozen = derived.get("svc_frozen")
    if isinstance(svc_frozen, bool):
        known.append("svc_frozen")
        if svc_frozen:
            scale = min(scale, 0.48)
    else:
        missing.append("svc_frozen")

    # Rotation: deterministic identity angle + live phase + clock drift precession
    theta = (2.0 * math.pi * u_theta) + 0.18 * math.sin(0.35 * phase_s + 2.0 * math.pi * u_phi)
    theta += 0.015 * (pkt_count % 64)
    drift_raw = derived.get("drift_ppm")
    if isinstance(drift_raw, (int, float)) and not isinstance(drift_raw, bool):
        known.append("drift_ppm")
        theta += _clamp(float(drift_raw) / 200.0, -0.45, 0.45)
    else:
        missing.append("drift_ppm")

    # Packet timing metrics -> nonlinear variations & shear
    w_linear = 0.55 + 0.15 * u_var
    w_sinusoidal = 0.10
    w_spherical = 0.08
    w_swirl = 0.12
    w_horseshoe = 0.05
    shear = 0.0

    lag_raw = derived.get("lag_ms")
    if isinstance(lag_raw, (int, float)) and not isinstance(lag_raw, bool):
        known.append("lag_ms")
        lag_norm = _clamp(max(0.0, float(lag_raw)) / 250.0, 0.0, 1.0)
        w_swirl += 0.65 * lag_norm
        shear += 0.32 * lag_norm
    else:
        missing.append("lag_ms")

    jitter_ms = _jitter_spread_ms(derived.get("jitter_ms"))
    if jitter_ms is not None:
        known.append("jitter_ms")
        jit_norm = _clamp(jitter_ms / 120.0, 0.0, 1.0)
        w_horseshoe += 0.55 * jit_norm
        w_sinusoidal += 0.35 * jit_norm
    else:
        missing.append("jitter_ms")

    seq_gaps = derived.get("seq_gaps")
    missed_seq = None
    if isinstance(seq_gaps, Mapping):
        raw_missed = seq_gaps.get("missed")
        if isinstance(raw_missed, int) and not isinstance(raw_missed, bool):
            missed_seq = max(0, raw_missed)
    if missed_seq is not None:
        known.append("seq_gaps")
        gap_norm = _clamp(missed_seq / 10.0, 0.0, 1.0)
        w_spherical += 0.60 * gap_norm
    else:
        missing.append("seq_gaps")

    # Normalize nonlinear variation weights to sum to 1.0
    w_sum = w_linear + w_sinusoidal + w_spherical + w_swirl + w_horseshoe
    w_linear /= w_sum
    w_sinusoidal /= w_sum
    w_spherical /= w_sum
    w_swirl /= w_sum
    w_horseshoe /= w_sum

    # Construct 2x2 affine matrix A = R(theta) * diag(sx, sy) * [[1, shear], [0, 1]]
    aspect = 0.86 + 0.24 * u_asym
    sx = scale * aspect
    sy = scale / max(0.75, aspect)
    ct = math.cos(theta)
    st = math.sin(theta)
    # diag(sx, sy) * [[1, shear], [0, 1]] = [[sx, sx*shear], [0, sy]]
    m00 = sx
    m01 = sx * shear
    m10 = 0.0
    m11 = sy
    a = ct * m00 - st * m10
    b = ct * m01 - st * m11
    c = st * m00 + ct * m10
    d = st * m01 + ct * m11

    # Enforce strict Banach contraction (spectral norm <= MAX_CONTRACTION_NORM)
    norm = _matrix_spectral_norm(a, b, c, d)
    if norm > MAX_CONTRACTION_NORM:
        shrink = MAX_CONTRACTION_NORM / norm
        a *= shrink
        b *= shrink
        c *= shrink
        d *= shrink

    # Color: temperature chroma when known & fresh; neutral identity slate when unknown
    temp_info = derived.get("temp")
    temp_c = None
    temp_band = "unknown"
    if isinstance(temp_info, Mapping):
        temp_band = str(temp_info.get("band") or "unknown")
        raw_tc = temp_info.get("value_c")
        if (
            temp_band != "unknown"
            and isinstance(raw_tc, (int, float))
            and not isinstance(raw_tc, bool)
        ):
            temp_c = float(raw_tc)

    if svc_frozen is True:
        color = (0.98, 0.28, 0.62)  # unmistakable magenta warning
    elif temp_c is not None:
        known.append("temp")
        # 30 C -> cool cyan/blue (hue ~0.55), 65 C -> amber (~0.10), 92 C -> red (~0.0)
        t_norm = _clamp((temp_c - 30.0) / 62.0, 0.0, 1.0)
        hue = (0.56 * (1.0 - t_norm) + 0.05 * u_hue) % 1.0
        sat = 0.68 + 0.27 * t_norm
        val = 0.92 if temp_band == "full" else 0.78
        color = _hsv_to_rgb(hue, sat, val)
    else:
        missing.append("temp")
        # Unknown temperature: distinct low-saturation identity tint (never 0 C)
        color = _hsv_to_rgb(0.48 + 0.24 * u_hue, 0.28, 0.76)

    return NodeTransform(
        node_id=node_id,
        active=True,
        stage=stage,
        prob=max(1e-4, base_prob),
        a=a,
        b=b,
        c=c,
        d=d,
        tx=tx,
        ty=ty,
        w_linear=w_linear,
        w_sinusoidal=w_sinusoidal,
        w_spherical=w_spherical,
        w_swirl=w_swirl,
        w_horseshoe=w_horseshoe,
        color=color,
        known_metrics=tuple(known),
        missing_metrics=tuple(missing),
    )


def build_fleet_ifs(
    peers: Mapping[str, Mapping[str, Any]],
    *,
    phase_s: float = 0.0,
) -> list[NodeTransform]:
    """Build normalized IFS generators for all peers (sorted by ``node_id``).

    Silent peers are retained with ``active=False, prob=0.0`` so callers can
    inspect gaps, while active peers' ``prob`` values sum to ``1.0``.
    """
    raw = [
        node_to_transform(nid, peers[nid], phase_s=phase_s)
        for nid in sorted(peers.keys())
    ]
    total_p = sum(t.prob for t in raw if t.active)
    if total_p <= 0.0:
        return raw
    normalized: list[NodeTransform] = []
    for t in raw:
        if t.active:
            normalized.append(
                NodeTransform(
                    node_id=t.node_id,
                    active=t.active,
                    stage=t.stage,
                    prob=t.prob / total_p,
                    a=t.a,
                    b=t.b,
                    c=t.c,
                    d=t.d,
                    tx=t.tx,
                    ty=t.ty,
                    w_linear=t.w_linear,
                    w_sinusoidal=t.w_sinusoidal,
                    w_spherical=t.w_spherical,
                    w_swirl=t.w_swirl,
                    w_horseshoe=t.w_horseshoe,
                    color=t.color,
                    known_metrics=t.known_metrics,
                    missing_metrics=t.missing_metrics,
                )
            )
        else:
            normalized.append(t)
    return normalized


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


@dataclass(frozen=True)
class FramebufferImage:
    """Rendered RGB888 fractal flame image with direct framebuffer exporters."""

    width: int
    height: int
    rgb: bytes
    density_max: int
    active_generators: int
    skipped_generators: int

    def nonzero_pixels(self) -> int:
        total = 0
        mv = memoryview(self.rgb)
        for i in range(0, len(mv), 3):
            if mv[i] or mv[i + 1] or mv[i + 2]:
                total += 1
        return total

    def to_ppm(self) -> bytes:
        """Encode as binary P6 PPM."""
        header = f"P6\n{self.width} {self.height}\n255\n".encode("ascii")
        return header + self.rgb

    def to_png(self) -> bytes:
        """Encode as standard 8-bit RGB PNG using stdlib zlib only."""
        sig = b"\x89PNG\r\n\x1a\n"
        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        stride = self.width * 3
        rows = bytearray()
        mv = memoryview(self.rgb)
        for y in range(self.height):
            rows.append(0)  # filter type 0 (None)
            rows.extend(mv[y * stride: (y + 1) * stride])
        idat = zlib.compress(bytes(rows), level=6)
        return (
            sig
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", idat)
            + _png_chunk(b"IEND", b"")
        )

    def to_fbdev_rgb565(self) -> bytes:
        """Pack pixels as little-endian RGB565 for 16-bpp Linux /dev/fb0."""
        out = bytearray(self.width * self.height * 2)
        mv = memoryview(self.rgb)
        j = 0
        for i in range(0, len(mv), 3):
            r = mv[i] >> 3
            g = mv[i + 1] >> 2
            b = mv[i + 2] >> 3
            val = (r << 11) | (g << 5) | b
            out[j] = val & 0xFF
            out[j + 1] = (val >> 8) & 0xFF
            j += 2
        return bytes(out)

    def to_fbdev_bgra32(self) -> bytes:
        """Pack pixels as BGRA8888 for 32-bpp Linux /dev/fb0."""
        out = bytearray(self.width * self.height * 4)
        mv = memoryview(self.rgb)
        j = 0
        for i in range(0, len(mv), 3):
            out[j] = mv[i + 2]
            out[j + 1] = mv[i + 1]
            out[j + 2] = mv[i]
            out[j + 3] = 255
            j += 4
        return bytes(out)

    def to_ansi_blocks(self, cols: int = 80, rows: int = 24) -> str:
        """Downsample into Uni2-Fixed16-safe full-block (U+2588) ANSI art."""
        cols = max(1, cols)
        rows = max(1, rows)
        lines: list[str] = []
        for ry in range(rows):
            sy = min(self.height - 1, int((ry + 0.5) * self.height / rows))
            row_chars: list[str] = []
            for rx in range(cols):
                sx = min(self.width - 1, int((rx + 0.5) * self.width / cols))
                idx = (sy * self.width + sx) * 3
                r, g, b = self.rgb[idx], self.rgb[idx + 1], self.rgb[idx + 2]
                if r == 0 and g == 0 and b == 0:
                    row_chars.append(" ")
                else:
                    row_chars.append(f"\x1b[38;2;{r};{g};{b}m\u2588")
            lines.append("".join(row_chars) + "\x1b[0m")
        return "\n".join(lines)


def render_ifs_histogram(
    transforms: Sequence[NodeTransform],
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = 0,
    gamma: float = 2.2,
    view_radius: float = 2.0,
) -> FramebufferImage:
    """Run the deterministic chaos game and log-density tone-map into RGB888."""
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    active = [t for t in transforms if t.active and t.prob > 0.0]
    skipped = len(transforms) - len(active)

    if not active or iterations <= 0:
        return FramebufferImage(
            width=width,
            height=height,
            rgb=bytes(width * height * 3),
            density_max=0,
            active_generators=len(active),
            skipped_generators=skipped,
        )

    # Build cumulative distribution over active generators
    total_p = sum(t.prob for t in active)
    cdf: list[float] = []
    acc = 0.0
    for t in active:
        acc += t.prob / total_p
        cdf.append(acc)
    cdf[-1] = 1.0

    n_pix = width * height
    hits = [0] * n_pix
    cr_buf = [0.0] * n_pix
    cg_buf = [0.0] * n_pix
    cb_buf = [0.0] * n_pix

    rng = random.Random(seed)
    x = rng.uniform(-1.0, 1.0)
    y = rng.uniform(-1.0, 1.0)
    cr, cg, cb = active[0].color

    inv_span_x = (width - 1) / (2.0 * view_radius)
    inv_span_y = (height - 1) / (2.0 * view_radius)
    n_active = len(active)

    for step in range(iterations + BURN_IN_STEPS):
        u = rng.random()
        # Linear scan is fastest for small fleet sizes (N <= 32)
        idx_t = 0
        while idx_t < n_active - 1 and u > cdf[idx_t]:
            idx_t += 1
        t = active[idx_t]
        x, y = t.apply(x, y)
        tr, tg, tb = t.color
        cr = 0.5 * (cr + tr)
        cg = 0.5 * (cg + tg)
        cb = 0.5 * (cb + tb)

        if step < BURN_IN_STEPS:
            continue

        px = int((x + view_radius) * inv_span_x)
        py = int((view_radius - y) * inv_span_y)
        if 0 <= px < width and 0 <= py < height:
            pi = py * width + px
            hits[pi] += 1
            cr_buf[pi] += cr
            cg_buf[pi] += cg
            cb_buf[pi] += cb

    max_hits = max(hits) if hits else 0
    rgb = bytearray(n_pix * 3)
    if max_hits > 0:
        log_denom = math.log1p(max_hits)
        inv_gamma = 1.0 / max(0.1, gamma)
        for pi in range(n_pix):
            h = hits[pi]
            if h <= 0:
                continue
            alpha = math.log1p(h) / log_denom
            gain = (alpha ** inv_gamma) / h
            o = pi * 3
            rgb[o] = int(_clamp(cr_buf[pi] * gain * 255.0, 0.0, 255.0))
            rgb[o + 1] = int(_clamp(cg_buf[pi] * gain * 255.0, 0.0, 255.0))
            rgb[o + 2] = int(_clamp(cb_buf[pi] * gain * 255.0, 0.0, 255.0))

    return FramebufferImage(
        width=width,
        height=height,
        rgb=bytes(rgb),
        density_max=max_hits,
        active_generators=len(active),
        skipped_generators=skipped,
    )


def demo_fleet_peers() -> dict[str, dict[str, Any]]:
    """Synthetic 5-node CHIRP fleet snapshot for framebuffer prototype review."""
    return {
        "freetalon-9c00": {
            "packets": 64,
            "age_s": 0.4,
            "stage": STAGE_FRESH,
            "lag_ms": 18.0,
            "jitter_ms": [2, -3, 1, 4, -2],
            "drift_ppm": 4.0,
            "seq_gaps": {"missed": 0},
            "cpu_busy_pct": 62.0,
            "temp": {"value_c": 54.0, "band": "full"},
            "svc_frozen": False,
        },
        "freetalon-9c2c": {
            "packets": 64,
            "age_s": 0.6,
            "stage": STAGE_FRESH,
            "lag_ms": 140.0,
            "jitter_ms": [25, -30, 42, -18, 35],
            "drift_ppm": -12.0,
            "seq_gaps": {"missed": 2},
            "cpu_busy_pct": 84.0,
            "temp": {"value_c": 78.0, "band": "full"},
            "svc_frozen": False,
        },
        "freetalon-8abf": {
            "packets": 48,
            "age_s": 1.1,
            "stage": STAGE_FRESH,
            "lag_ms": 42.0,
            "jitter_ms": [8, -6, 10, -4],
            "drift_ppm": 1.5,
            "seq_gaps": {"missed": 0},
            "cpu_busy_pct": 45.0,
            "temp": {"value_c": 88.0, "band": "full"},
            "svc_frozen": False,
        },
        "freetalon-ccb0": {
            "packets": 22,
            "age_s": 9.5,
            "stage": STAGE_STALE,
            "lag_ms": None,
            "jitter_ms": None,
            "drift_ppm": None,
            "seq_gaps": {"missed": 0},
            "cpu_busy_pct": 18.0,
            "temp": {"value_c": None, "band": "unknown"},
            "svc_frozen": None,
        },
        "freetalon-792b": {
            "packets": 12,
            "age_s": 95.0,
            "stage": STAGE_SILENT,
            "lag_ms": None,
            "jitter_ms": None,
            "drift_ppm": None,
            "seq_gaps": {"missed": 5},
            "cpu_busy_pct": None,
            "temp": {"value_c": None, "band": "unknown"},
            "svc_frozen": None,
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render a CHIRP nonlinear IFS (Fractal Flame) framebuffer prototype."
    )
    parser.add_argument("--demo", action="store_true", help="Render built-in 5-node demo fleet.")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS)
    parser.add_argument("--phase", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out-png", type=str, default=None)
    parser.add_argument("--out-ppm", type=str, default=None)
    parser.add_argument("--ansi", action="store_true", help="Print ANSI preview to stdout.")
    args = parser.parse_args(argv)

    if not args.demo:
        parser.error("Pass --demo to render the prototype fleet snapshot.")

    transforms = build_fleet_ifs(demo_fleet_peers(), phase_s=args.phase)
    img = render_ifs_histogram(
        transforms,
        width=args.width,
        height=args.height,
        iterations=args.iterations,
        seed=args.seed,
    )
    if args.out_png:
        with open(args.out_png, "wb") as fh:
            fh.write(img.to_png())
    if args.out_ppm:
        with open(args.out_ppm, "wb") as fh:
            fh.write(img.to_ppm())
    if args.ansi:
        print(img.to_ansi_blocks())
    print(
        f"chirp_ifs: {img.width}x{img.height} active={img.active_generators} "
        f"skipped={img.skipped_generators} density_max={img.density_max} "
        f"nonzero_px={img.nonzero_pixels()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
