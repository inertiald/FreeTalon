"""Hermetic unit tests for freetalon.pairing.chirp_ifs (CHIRP Fractal Flame)."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
import zlib

from freetalon.pairing import chirp_derive, chirp_ifs


def _make_heard_series(
    node_id: str,
    *,
    count: int = 12,
    cadence_ms: int = 1000,
    lag_ms: int = 20,
    temp_c: float | None = 55.0,
    cpu_busy_ratio: float = 0.5,
) -> list[chirp_derive.HeardPacket]:
    entries: list[chirp_derive.HeardPacket] = []
    base_wall = 1_767_225_600_000
    base_mono = 100_000
    for k in range(count):
        mo = base_mono + k * cadence_ms
        ts = base_wall + k * cadence_ms
        busy_j = int(k * 100 * cpu_busy_ratio)
        idle_j = int(k * 100 * (1.0 - cpu_busy_ratio))
        pkt: dict = {
            "t": chirp_derive.PACKET_TYPE_CHIRP,
            "id": node_id,
            "seq": k + 1,
            "ts": ts,
            "mo": mo,
            "cad": cadence_ms,
            "cj": [busy_j, idle_j],
        }
        if temp_c is not None:
            pkt["tmp"] = temp_c
        entries.append(
            chirp_derive.HeardPacket(
                packet=pkt,
                recv_wall_ms=ts + lag_ms,
                recv_mono_ms=mo + lag_ms,
            )
        )
    return entries


class TestChirpIfs(unittest.TestCase):
    def test_strict_contraction_invariant_under_extreme_metrics(self) -> None:
        extreme = {
            "packets": 64,
            "age_s": 0.0,
            "stage": chirp_ifs.STAGE_FRESH,
            "lag_ms": 5000.0,
            "jitter_ms": [900, -800, 1200],
            "drift_ppm": 999.0,
            "seq_gaps": {"missed": 99},
            "cpu_busy_pct": 100.0,
            "temp": {"value_c": 115.0, "band": "full"},
            "svc_frozen": False,
        }
        for nid in ("node-a", "node-b", "freetalon-9c00", "freetalon-9c2c", "x"):
            t = chirp_ifs.node_to_transform(nid, extreme, phase_s=12.3)
            self.assertTrue(t.active)
            self.assertLessEqual(t.spectral_norm, chirp_ifs.MAX_CONTRACTION_NORM + 1e-9)
            self.assertLess(t.spectral_norm, 1.0)
            w_sum = (
                t.w_linear + t.w_sinusoidal + t.w_spherical + t.w_swirl + t.w_horseshoe
            )
            self.assertAlmostEqual(w_sum, 1.0, places=9)

    def test_broadcast_only_derive_peer_integration(self) -> None:
        s1 = _make_heard_series("freetalon-9c00", lag_ms=15, temp_c=52.0, cpu_busy_ratio=0.7)
        s2 = _make_heard_series("freetalon-9c2c", lag_ms=120, temp_c=76.0, cpu_busy_ratio=0.3)
        now_mono = s1[-1].recv_mono_ms + 500
        peers = {
            "freetalon-9c00": chirp_derive.derive_peer(s1, now_mono),
            "freetalon-9c2c": chirp_derive.derive_peer(s2, now_mono),
        }
        transforms = chirp_ifs.build_fleet_ifs(peers, phase_s=1.0)
        self.assertEqual(len(transforms), 2)
        self.assertTrue(all(t.active for t in transforms))
        self.assertAlmostEqual(sum(t.prob for t in transforms), 1.0, places=9)

        img = chirp_ifs.render_ifs_histogram(
            transforms, width=96, height=72, iterations=8_000, seed=7
        )
        self.assertEqual(img.active_generators, 2)
        self.assertEqual(img.skipped_generators, 0)
        self.assertGreater(img.density_max, 0)
        self.assertGreater(img.nonzero_pixels(), 100)

    def test_cascade_invariant_adding_or_removing_node_reshapes_whole_image(self) -> None:
        base_peers = chirp_ifs.demo_fleet_peers()
        img_full = chirp_ifs.render_ifs_histogram(
            chirp_ifs.build_fleet_ifs(base_peers, phase_s=0.5),
            width=96,
            height=72,
            iterations=10_000,
            seed=42,
        )
        reduced = dict(base_peers)
        del reduced["freetalon-9c2c"]
        img_reduced = chirp_ifs.render_ifs_histogram(
            chirp_ifs.build_fleet_ifs(reduced, phase_s=0.5),
            width=96,
            height=72,
            iterations=10_000,
            seed=42,
        )
        self.assertEqual(img_full.active_generators, 4)
        self.assertEqual(img_reduced.active_generators, 3)

        # Measure fraction of active union pixels that changed
        changed = 0
        union_nz = 0
        for i in range(0, len(img_full.rgb), 3):
            p1 = img_full.rgb[i: i + 3]
            p2 = img_reduced.rgb[i: i + 3]
            if p1 != b"\x00\x00\x00" or p2 != b"\x00\x00\x00":
                union_nz += 1
                if p1 != p2:
                    changed += 1
        self.assertGreater(union_nz, 200)
        self.assertGreater(changed / union_nz, 0.25)

    def test_stale_is_gap_not_zero_and_unknown_metrics_not_coerced(self) -> None:
        silent = chirp_ifs.node_to_transform(
            "freetalon-dead",
            {"packets": 10, "stage": chirp_ifs.STAGE_SILENT, "age_s": 120.0},
        )
        self.assertFalse(silent.active)
        self.assertEqual(silent.prob, 0.0)

        unknown_metrics = chirp_ifs.node_to_transform(
            "freetalon-mystery",
            {
                "packets": 10,
                "stage": chirp_ifs.STAGE_FRESH,
                "age_s": 0.5,
                "cpu_busy_pct": None,
                "lag_ms": None,
                "jitter_ms": None,
                "temp": {"value_c": None, "band": "unknown"},
            },
        )
        zero_metrics = chirp_ifs.node_to_transform(
            "freetalon-mystery",
            {
                "packets": 10,
                "stage": chirp_ifs.STAGE_FRESH,
                "age_s": 0.5,
                "cpu_busy_pct": 0.0,
                "lag_ms": 0.0,
                "jitter_ms": [0, 0, 0],
                "temp": {"value_c": 0.0, "band": "full"},
            },
        )
        self.assertIn("cpu_busy_pct", unknown_metrics.missing_metrics)
        self.assertIn("temp", unknown_metrics.missing_metrics)
        self.assertIn("lag_ms", unknown_metrics.missing_metrics)
        # Unknown must NOT produce the same transform or color as explicit zero
        self.assertNotAlmostEqual(
            unknown_metrics.spectral_norm, zero_metrics.spectral_norm, places=3
        )
        self.assertNotEqual(unknown_metrics.color, zero_metrics.color)

    def test_packet_timing_drives_geometry(self) -> None:
        calm = {
            "packets": 32,
            "age_s": 0.3,
            "stage": chirp_ifs.STAGE_FRESH,
            "lag_ms": 5.0,
            "jitter_ms": [1, -1, 1],
            "seq_gaps": {"missed": 0},
            "cpu_busy_pct": 50.0,
            "temp": {"value_c": 50.0, "band": "full"},
        }
        laggy = dict(calm, lag_ms=220.0, jitter_ms=[95, -110, 80], seq_gaps={"missed": 8})
        t_calm = chirp_ifs.node_to_transform("freetalon-9c00", calm)
        t_laggy = chirp_ifs.node_to_transform("freetalon-9c00", laggy)
        self.assertGreater(t_laggy.w_swirl, t_calm.w_swirl)
        self.assertGreater(t_laggy.w_horseshoe, t_calm.w_horseshoe)
        self.assertGreater(t_laggy.w_spherical, t_calm.w_spherical)

    def test_empty_fleet_and_determinism(self) -> None:
        empty = chirp_ifs.render_ifs_histogram([], width=32, height=24, iterations=1000)
        self.assertEqual(empty.active_generators, 0)
        self.assertEqual(empty.nonzero_pixels(), 0)
        self.assertEqual(len(empty.rgb), 32 * 24 * 3)

        ts = chirp_ifs.build_fleet_ifs(chirp_ifs.demo_fleet_peers(), phase_s=2.0)
        i1 = chirp_ifs.render_ifs_histogram(ts, width=64, height=48, iterations=4000, seed=99)
        i2 = chirp_ifs.render_ifs_histogram(ts, width=64, height=48, iterations=4000, seed=99)
        self.assertEqual(i1.rgb, i2.rgb)
        self.assertEqual(i1.to_png(), i2.to_png())

    def test_png_ppm_fbdev_and_cli_prototype(self) -> None:
        ts = chirp_ifs.build_fleet_ifs(chirp_ifs.demo_fleet_peers())
        img = chirp_ifs.render_ifs_histogram(ts, width=40, height=30, iterations=3000, seed=1)

        ppm = img.to_ppm()
        self.assertTrue(ppm.startswith(b"P6\n40 30\n255\n"))
        self.assertEqual(len(ppm), len(b"P6\n40 30\n255\n") + 40 * 30 * 3)

        png = img.to_png()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        # Verify IHDR width/height and IDAT decompresses cleanly
        ihdr_w, ihdr_h = struct.unpack(">II", png[16:24])
        self.assertEqual((ihdr_w, ihdr_h), (40, 30))
        idat_pos = png.index(b"IDAT")
        idat_len = struct.unpack(">I", png[idat_pos - 4: idat_pos])[0]
        raw_scanlines = zlib.decompress(png[idat_pos + 4: idat_pos + 4 + idat_len])
        self.assertEqual(len(raw_scanlines), 30 * (1 + 40 * 3))

        self.assertEqual(len(img.to_fbdev_rgb565()), 40 * 30 * 2)
        self.assertEqual(len(img.to_fbdev_bgra32()), 40 * 30 * 4)
        ansi = img.to_ansi_blocks(cols=20, rows=8)
        self.assertEqual(len(ansi.splitlines()), 8)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_png = os.path.join(tmpdir, "proto.png")
            rc = chirp_ifs.main(
                ["--demo", "--width", "48", "--height", "36", "--iterations", "2000", "--out-png", out_png]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(out_png))
            with open(out_png, "rb") as fh:
                self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
