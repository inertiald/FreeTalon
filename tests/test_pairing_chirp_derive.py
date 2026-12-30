"""Chirp v2 listener-derivation tests (design 2026-12-30 §4, slice 2).

Synthetic streams with PLANTED truths: each stream is built from
known parameters (clock offset theta, queueing delays q, counter
slopes, dropped seqs, a counter reset, a boot, a frozen service) and
the derivations in freetalon.pairing.chirp_derive must recover the
planted values within the design's stated tolerances — theta_hat
within min(q)+5 ms, gaps exact, boot at the right packet, rates
within 1 % of planted slope — and must render unknown (None), not
wrong, inside warm-up windows.
"""

from __future__ import annotations

import unittest

from freetalon.pairing import chirp_derive as cd

PEER = "bb" * 16
PEER_B = "cc" * 16
CAD = 2000
WALL0 = 1_767_000_000_000
MO0 = 1_000_000
A0 = 5_000_000


def build_stream(n=40, *, theta=400, q_base=20, q_spikes=None, drops=(),
                 cad=CAD, drift_ppm=0.0, jitter_offsets=None,
                 ld_fn=None, cj_fn=None, dio_fn=None, dsk_fn=None,
                 if_fn=None, gpu=None, svc_fn=None, tmp_fn=None,
                 boot_at=None, reset_dio_at=None):
    """Build (packets, recv_wall_ms list, recv_mono_ms list).

    Sender packet s (0-based) is built at sender monotonic
    MO0 + s*cad. Its wall ts advances with mo plus planted drift.
    The listener receives it at wall L = ts + theta + q_s (theta is
    the planted D_k offset of §4.2: D_k = theta + q_k) and at
    monotonic A = A0 + s*cad + jitter_offsets[s].

    drops: sender indices built but never heard (seq gaps).
    boot_at: sender index where the sender reboots — from there seq
    restarts at 1, uptime restarts, sender monotonic restarts, and
    cumulative counters restart from their fn's origin.
    reset_dio_at: sender index where dio counters reset to the fn
    origin without a boot (seq/up/mo continuous).
    """
    q_spikes = q_spikes or {}
    packets, walls, monos = [], [], []
    seq = 0
    up = 1000
    mo = MO0
    life_start = 0  # sender index where the current life began
    for s in range(n):
        if boot_at is not None and s == boot_at:
            seq = 0
            up = 1000
            mo = MO0
            life_start = s
        seq += 1
        up += cad // 1000
        life_s = s - life_start  # packets into this life, 0-based from boot
        ts = WALL0 + s * cad + int(s * cad * drift_ppm / 1_000_000)
        packet = {
            "v": 2, "t": "c", "id": PEER, "seq": seq, "ts": ts, "mo": mo,
            "cad": cad, "ke": 1, "cv": "3.27", "up": up, "nc": 8,
            "ram": 16384, "ld": 1.0, "mp": 50.0,
        }
        if ld_fn:
            packet["ld"] = ld_fn(s)
        if cj_fn:
            packet["cj"] = cj_fn(life_s)
        if dio_fn:
            dio_s = life_s
            if reset_dio_at is not None and s >= reset_dio_at:
                dio_s = s - reset_dio_at
            packet["dio"] = dio_fn(dio_s)
        if dsk_fn:
            packet["dsk"] = dsk_fn(life_s)
        if if_fn:
            packet["if"] = if_fn(life_s)
        if gpu is not None:
            packet["gpu"] = gpu
        if svc_fn:
            packet["svc"] = svc_fn(life_s)
        if tmp_fn:
            packet["tmp"] = tmp_fn(s)
        mo += cad
        if s in drops:
            continue
        q = q_base + q_spikes.get(s, 0)
        packets.append(packet)
        walls.append(ts + theta + q)
        offset = jitter_offsets[s] if jitter_offsets else 0
        monos.append(A0 + s * cad + offset)
    return packets, walls, monos


def heard(packets, walls, monos, peer=PEER):
    out = []
    for packet, wall, mono in zip(packets, walls, monos):
        packet = dict(packet)
        packet["id"] = peer
        out.append(cd.HeardPacket(packet, wall, mono))
    return out


def stream_entries(**kwargs):
    return heard(*build_stream(**kwargs))


class CombinedPlantedStreamTests(unittest.TestCase):
    """The design §6 slice-2 headline stream: theta = +400 ms,
    q spikes of 200 ms, 3 dropped seqs, a counter reset, a boot at
    received packet 40, a frozen svc[1] under rising svc[0] — all in
    one stream."""

    def setUp(self):
        # Boot at sender index 43; 3 drops before it (12,13,14) put
        # the boot at RECEIVED index 40.
        self.entries = stream_entries(
            n=80, theta=400, q_base=20, q_spikes={5: 200, 50: 200, 71: 200},
            drops=(12, 13, 14), boot_at=43, reset_dio_at=20,
            dio_fn=lambda s: [1_000_000 + s * 10_000_000,
                              2_000_000 + s * 5_000_000],
            cj_fn=lambda s: [s * 80, s * 200],
            svc_fn=lambda s: [1000 + s * 15, 500],
        )
        self.now = self.entries[-1].recv_mono_ms
        self.derived = cd.derive_peer(self.entries, self.now)

    def test_theta_recovered_within_min_q_plus_5ms(self):
        # min(q) over the post-boot window is q_base = 20 ms, so
        # theta_hat must sit within 400 + 20 + 5 ms and no lower
        # than the planted theta + min(q).
        theta_hat = self.derived["theta_ms"]
        self.assertTrue(self.derived["theta_warm"])
        self.assertGreaterEqual(theta_hat - 400, 20)
        self.assertLessEqual(theta_hat - 400, 20 + 5)

    def test_seq_gaps_exact(self):
        self.assertEqual(self.derived["seq_gaps"]["total"], 3)
        self.assertEqual(self.derived["seq_gaps"]["per_step"], [3])

    def test_boot_detected_at_received_packet_40(self):
        self.assertEqual(self.derived["boot_events"], [40])

    def test_rates_within_1pct_of_planted_slope(self):
        # Planted post-boot slopes: dio read 5,000,000 B/s,
        # write 2,500,000 B/s (10,000,000 / 5,000,000 per 2 s packet).
        dio = self.derived["dio_bps"]
        self.assertAlmostEqual(dio["read_bps"], 5_000_000, delta=50_000)
        self.assertAlmostEqual(dio["write_bps"], 2_500_000, delta=25_000)
        # cj planted busy slope: 80 of 200 jiffies per packet = 40 %.
        self.assertAlmostEqual(self.derived["cpu_busy_pct"], 40.0, delta=0.4)

    def test_frozen_service_detected(self):
        self.assertIs(self.derived["svc_frozen"], True)

    def test_lag_is_median_not_spike(self):
        # q spikes of +200 ms at single packets must not move the
        # median lag off the planted base lag of 0 (q - min(q)).
        self.assertEqual(self.derived["lag_ms"], 0)


class TimingTests(unittest.TestCase):
    def test_warmup_renders_unknown_not_wrong(self):
        entries = stream_entries(n=3)
        derived = cd.derive_peer(entries, entries[-1].recv_mono_ms)
        self.assertIsNone(derived["theta_ms"])
        self.assertFalse(derived["theta_warm"])
        self.assertIsNone(derived["lag_ms"])
        self.assertIsNone(derived["drift_ppm"])
        self.assertIsNone(derived["disk"]["fill_eta_s"])
        self.assertIsNone(derived["svc_frozen"])

    def test_rate_warmup_unknown(self):
        entries = stream_entries(n=2, dio_fn=lambda s: [s * 10_000_000, 0])
        self.assertIsNone(cd.dio_rates(entries)["read_bps"])

    def test_drift_ppm_recovered(self):
        entries = stream_entries(n=40, drift_ppm=100.0)
        drift = cd.drift_ppm(entries)
        self.assertIsNotNone(drift)
        self.assertAlmostEqual(drift, 100.0, delta=5.0)

    def test_jitter_exact_from_planted_offsets(self):
        offsets = [0, 0, 30, 30, -20, -20, 0, 0, 0, 0]
        entries = stream_entries(n=10, jitter_offsets=offsets)
        expected = [offsets[k] - offsets[k - 1] for k in range(1, 10)]
        self.assertEqual(cd.jitter(entries), expected)

    def test_no_jitter_on_clean_stream(self):
        entries = stream_entries(n=10)
        self.assertEqual(cd.jitter(entries), [0] * 9)


class LivenessTests(unittest.TestCase):
    def test_stages_on_cadence_schedule(self):
        entries = stream_entries(n=5)
        last = entries[-1].recv_mono_ms
        # cad = 2 s: fresh <= 5 s, stale <= 24 s, fading <= 120 s.
        cases = [(4_000, "fresh", 1), (10_000, "stale", 4),
                 (60_000, "fading", 29), (200_000, "silent", 99)]
        for delta_ms, stage, missed in cases:
            live = cd.liveness(entries, last + delta_ms)
            self.assertEqual(live["stage"], stage)
            self.assertEqual(live["missed"], missed)
            self.assertAlmostEqual(live["age_s"], delta_ms / 1000.0)

    def test_empty_is_unknown(self):
        live = cd.liveness([], 123)
        self.assertIsNone(live["stage"])
        self.assertIsNone(live["age_s"])


class RateResetTests(unittest.TestCase):
    def test_window_crossing_reset_is_unknown(self):
        # Reset at sender 10, stream ends at 11: the only >= 4 s
        # window from the end crosses the reset.
        entries = stream_entries(
            n=12, reset_dio_at=10,
            dio_fn=lambda s: [1_000_000 + s * 10_000_000, 0])
        self.assertIsNone(cd.dio_rates(entries)["read_bps"])

    def test_rate_recovers_after_reset(self):
        entries = stream_entries(
            n=16, reset_dio_at=10,
            dio_fn=lambda s: [1_000_000 + s * 10_000_000, 0])
        rate = cd.dio_rates(entries)["read_bps"]
        self.assertAlmostEqual(rate, 5_000_000, delta=50_000)

    def test_iface_rates_within_1pct(self):
        entries = stream_entries(
            n=20, if_fn=lambda s: [[0, s * 2_500_000, s * 5_000_000, 1000],
                                   [1, s * 25_000_000, s * 12_500_000, 100000]])
        ifaces = cd.iface_rates(entries)
        self.assertEqual(ifaces[0]["role"], 0)
        self.assertAlmostEqual(ifaces[0]["rx_bps"], 1_250_000, delta=12_500)
        self.assertAlmostEqual(ifaces[0]["tx_bps"], 2_500_000, delta=25_000)
        self.assertAlmostEqual(ifaces[1]["rx_bps"], 12_500_000, delta=125_000)


class DiskProjectionTests(unittest.TestCase):
    def test_fill_eta_from_planted_slope(self):
        # used grows 4,000,000 B per 2 s packet = 2,000,000 B/s.
        entries = stream_entries(
            n=30, dsk_fn=lambda s: [500_000_000_000 + s * 4_000_000,
                                    1_000_000_000_000])
        proj = cd.disk_projection(entries)
        self.assertAlmostEqual(proj["slope_b_per_min"], 120_000_000,
                               delta=1_200_000)
        expected_eta = (1_000_000_000_000
                        - (500_000_000_000 + 29 * 4_000_000)) / 2_000_000
        self.assertAlmostEqual(proj["fill_eta_s"], expected_eta,
                               delta=expected_eta * 0.01)

    def test_no_projection_under_10_packets(self):
        entries = stream_entries(
            n=9, dsk_fn=lambda s: [s * 4_000_000, 1_000_000_000_000])
        self.assertIsNone(cd.disk_projection(entries)["fill_eta_s"])

    def test_shrinking_disk_no_eta(self):
        entries = stream_entries(
            n=30, dsk_fn=lambda s: [500_000_000_000 - s * 4_000_000,
                                    1_000_000_000_000])
        proj = cd.disk_projection(entries)
        self.assertLess(proj["slope_b_per_min"], 0)
        self.assertIsNone(proj["fill_eta_s"])


class TemperatureTests(unittest.TestCase):
    def test_decay_bands_and_unknown_after_3tau(self):
        entries = stream_entries(n=5, tmp_fn=lambda s: 71.0)
        last = entries[-1].recv_mono_ms
        warm = cd.temperature(entries, last + 10_000)
        self.assertEqual(warm["value_c"], 71.0)
        self.assertEqual(warm["band"], "full")  # exp(-1/3) = 0.72
        mid = cd.temperature(entries, last + 20_000)
        self.assertEqual(mid["band"], "warming")
        late = cd.temperature(entries, last + 40_000)
        self.assertEqual(late["band"], "outline")
        gone = cd.temperature(entries, last + 100_000)
        self.assertIsNone(gone["value_c"])
        self.assertEqual(gone["band"], "unknown")

    def test_frozen_sensor_flagged_under_moving_load(self):
        # tmp bit-identical for 20 packets while cj busy % swings
        # from 10 % (first half) to 80 % (second half).
        def cj(s):
            busy_per = 20 if s < 10 else 160
            return [s * busy_per if s < 10 else 10 * 20 + (s - 10) * 160,
                    s * 200]
        entries = stream_entries(n=20, tmp_fn=lambda s: 55.0, cj_fn=cj)
        temp = cd.temperature(entries, entries[-1].recv_mono_ms)
        self.assertIs(temp["stale_sensor"], True)

    def test_moving_sensor_not_flagged(self):
        entries = stream_entries(
            n=20, tmp_fn=lambda s: 55.0 + (s % 3),
            cj_fn=lambda s: [s * 80, s * 200])
        temp = cd.temperature(entries, entries[-1].recv_mono_ms)
        self.assertIs(temp["stale_sensor"], False)


class LoadLagTests(unittest.TestCase):
    def test_loaded_node_lag_is_honest(self):
        # lag proportional to load: rho ~ 1, no flag.
        entries = stream_entries(
            n=40, q_base=20,
            q_spikes={s: (s % 8) * 50 for s in range(40)},
            ld_fn=lambda s: float(s % 8))
        result = cd.load_lag(entries)
        self.assertGreater(result["rho"], 0.9)
        self.assertIs(result["lagging_not_loaded"], False)

    def test_lagging_not_loaded_flagged(self):
        # Median lag ~ 300 ms with low, uncorrelated load. Sender
        # 16 keeps q at base so min(q) inside the last-32 window
        # still pins theta_hat at the planted base.
        spikes = {s: 300 + (s % 2) * 30 for s in range(1, 40) if s != 16}
        entries = stream_entries(
            n=40, q_base=20, q_spikes=spikes,
            ld_fn=lambda s: 0.16 + 0.04 * ((s * 7) % 3))
        result = cd.load_lag(entries)
        self.assertIsNotNone(result["rho"])
        self.assertLess(result["rho"], 0.2)
        self.assertIs(result["lagging_not_loaded"], True)


class ServingTests(unittest.TestCase):
    def test_no_requests_means_not_frozen(self):
        entries = stream_entries(n=40, svc_fn=lambda s: [1000, 500])
        self.assertIs(cd.serving_frozen(entries), False)

    def test_serving_normally_not_frozen(self):
        entries = stream_entries(
            n=40, svc_fn=lambda s: [1000 + s * 15, 500 + s * 15])
        self.assertIs(cd.serving_frozen(entries), False)

    def test_absent_svc_is_unknown(self):
        entries = stream_entries(n=40)
        self.assertIsNone(cd.serving_frozen(entries))

    def test_short_window_is_unknown(self):
        entries = stream_entries(n=10, svc_fn=lambda s: [1000 + s * 15, 500])
        self.assertIsNone(cd.serving_frozen(entries))


class GpuPlausibilityTests(unittest.TestCase):
    def test_plausible_gpu(self):
        entries = stream_entries(n=3, gpu=[[50, 1000, 24576, 60, 200, 300]])
        result = cd.gpu_plausibility(entries)
        self.assertEqual(result, [{"plausible": True, "reasons": []}])

    def test_implausible_claims_named(self):
        entries = stream_entries(n=3, gpu=[[140, 99999, 24576, 60, 350, 300]])
        result = cd.gpu_plausibility(entries)
        self.assertFalse(result[0]["plausible"])
        self.assertEqual(len(result[0]["reasons"]), 3)

    def test_absent_gpu_is_none(self):
        entries = stream_entries(n=3)
        self.assertIsNone(cd.gpu_plausibility(entries))


class LinkTests(unittest.TestCase):
    def _pair_streams(self, b_rx_slope=25_000_000):
        a = stream_entries(
            n=20, if_fn=lambda s: [[0, 0, 0, 1000],
                                   [1, s * 12_500_000, s * 25_000_000, 100000]])
        b = heard(*build_stream(
            n=20, if_fn=lambda s: [[0, 0, 0, 1000],
                                   [1, s * b_rx_slope, s * 12_500_000, 100000]]),
            peer=PEER_B)
        return a, b

    def test_agreeing_fabric_counters_infer_link(self):
        a, b = self._pair_streams()
        link = cd.link_metrics(a, b)
        self.assertTrue(link["inferred"])
        self.assertEqual(link["link_speed_mbps"], 100000)
        self.assertAlmostEqual(link["agree"], 1.0, delta=0.01)
        # Fastest direction: 12,500,000 B/s = 100 Mb/s of 100 Gb/s.
        self.assertAlmostEqual(link["util"], 0.001, delta=0.0001)

    def test_disagreeing_counters_infer_nothing(self):
        a, b = self._pair_streams(b_rx_slope=12_500_000)
        link = cd.link_metrics(a, b)
        self.assertFalse(link["inferred"])
        self.assertIsNone(link["link_speed_mbps"])
        self.assertAlmostEqual(link["agree"], 0.5, delta=0.01)


class CacheTests(unittest.TestCase):
    def test_record_and_derive_with_injected_clocks(self):
        clock = {"wall": 1_767_000_000.0, "mono": 5000.0}
        cache = cd.ChirpCache(self_id="dd" * 16,
                              now_fn=lambda: clock["wall"],
                              mono_fn=lambda: clock["mono"])
        packets, walls, monos = build_stream(n=10)
        for packet in packets:
            self.assertTrue(cache.record(packet))
        self.assertEqual(cache.peers(), [PEER])
        derived = cache.derive(PEER)
        self.assertEqual(derived["packets"], 10)
        self.assertEqual(derived["stage"], "fresh")

    def test_refusals(self):
        cache = cd.ChirpCache(self_id=PEER)
        packets, _, _ = build_stream(n=1)
        self.assertFalse(cache.record(packets[0]))  # self echo
        v1 = {"t": "s", "id": PEER_B, "seq": 1, "ts": 1, "mo": 1}
        self.assertFalse(cache.record(v1))  # v1 is gossip's business
        broken = {"t": "c", "id": PEER_B, "seq": 1, "ts": 1}
        self.assertFalse(cache.record(broken))  # no mo: underivable
        self.assertEqual(len(cache), 0)

    def test_capacity_keeps_last_64(self):
        cache = cd.ChirpCache()
        packets, walls, monos = build_stream(n=70)
        for packet, wall, mono in zip(packets, walls, monos):
            self.assertTrue(cache.record(packet, wall, mono))
        kept = cache.packets(PEER)
        self.assertEqual(len(kept), 64)
        self.assertEqual(kept[0].packet["seq"], 7)
        self.assertEqual(kept[-1].packet["seq"], 70)


if __name__ == "__main__":
    unittest.main()
