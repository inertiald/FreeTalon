"""Node console field view tests (console 3.26, design v2).

The field view is the [5] screensaver. v2 (derived-view-design-v2-
2026-12-26) replaced the 3.25 B3/S23 Life dynamics — rejected by Pat
as the generic attractor — with rendered signal: pulses that are
measured events on drawn link paths (amber out, cyan in), interior /
outline quotas that are pure functions of the current bands, and the
kept morphology / layout / impact-scale / age-degradation machinery.

Test names carry the design's protocol numbers (P1..P14, design §7).
The console is a standalone script, loaded here by path with its
sandbox env pointed at a temp tree — the same trick the other
console tests use.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)


def _load_console():
    tmp = Path(tempfile.mkdtemp(prefix="field-test-"))
    os.environ["FREETALON_ETC"] = str(tmp / "etc")
    os.environ["FREETALON_VAR"] = str(tmp / "var")
    spec = importlib.util.spec_from_file_location(
        "node_console_field", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _doc(now, stale=False):
    """A /fleet doc in the jobs server's shape: census, telemetry,
    measured links. 9c00 is moving real traffic; 9c42 is fresh —
    or, with stale=True, long silent."""
    telem42 = {"age_s": 900.0, "ifaces": {}, "load1": 0.1,
               "mem_avail_pct": 80, "gpu_pct": 0} if stale else \
              {"age_s": 4.0, "ifaces": {"eth0": [2e8, 1e8]},
               "disk_r_bps": 1e6, "disk_w_bps": 2e6, "load1": 0.9,
               "mem_avail_pct": 70, "gpu_pct": 12}
    return {
        "nodes": {
            "freetalon-9c00": {"cores": 16, "ram_mib": 32768},
            "freetalon-9c2c": {"cores": 12, "ram_mib": 64000},
            "freetalon-9c42": {"cores": 16, "ram_mib": 32768},
        },
        "telemetry": {
            "freetalon-9c00": {
                "age_s": 2.0, "ifaces": {"eth0": [5e8, 6e8]},
                "disk_r_bps": 3e6, "disk_w_bps": 9e6, "load1": 1.7,
                "mem_avail_pct": 55, "gpu_pct": None},
            "freetalon-9c42": telem42,
        },
        "links": [
            {"a": "freetalon-9c00", "b": "seeker7", "kind": "dac-100g"},
            {"a": "freetalon-9c2c", "b": "seeker7", "kind": "dac-100g"}],
        "_fetched_at": now - 3,
    }


def _local(rates=None):
    base = {"net_in": 12.0, "net_out": 40.0, "fabric_in": 0.0,
            "fabric_out": 0.0, "disk_r": 2.0, "disk_w": 5.0}
    if rates:
        base.update(rates)
    return {"rates": base, "load1": 1.2, "mem_used_pct": 41.0,
            "temp_c": 55.0}


def _zeroed(field):
    """Force every node's bands/raw to silence, in place."""
    for node in field.nodes.values():
        node["raw"].update(net_in=0.0, net_out=0.0, disk_r=0.0,
                           disk_w=0.0, load1=0.0)
        node["raw"]["fabric_in"] = 0.0
        node["raw"]["fabric_out"] = 0.0
        node["bands"] = {"net_in": 0, "net_out": 0, "disk_r": 0,
                         "disk_w": 0, "load": 0, "mem": 0,
                         "temp": node["bands"].get("temp"),
                         "gpu": node["bands"].get("gpu")}


class BandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_net_band_edges(self):
        c = self.c
        # calibrated anchors (design §9.3.1): doubling from 0.01 mbps
        self.assertEqual(c._field_net_band(0.009), 0)
        self.assertEqual(c._field_net_band(0.01), 1)
        self.assertEqual(c._field_net_band(0.02), 2)
        self.assertEqual(c._field_net_band(0.08), 4)
        self.assertEqual(c._field_net_band(1024.0), 11)

    def test_P8_impact_scale_leap_vs_nudge(self):
        c = self.c
        # the leap now lives at the fleet's real scale: gossip-class
        # life (0.01 mbps) becoming job traffic (0.6 mbps)
        leap = c._field_net_events_per_s(0.6) \
            - c._field_net_events_per_s(0.01)
        nudge = c._field_net_events_per_s(1000.0) \
            - c._field_net_events_per_s(700.0)
        self.assertGreater(leap, 4 * nudge)
        self.assertEqual(c._field_net_events_per_s(0.004), 0.0)
        self.assertGreater(c._field_net_events_per_s(0.08), 0.5)
        self.assertLessEqual(c._field_net_events_per_s(2000.0), 3.5)

    def test_disk_band_zero_is_silent(self):
        c = self.c
        self.assertEqual(c._field_disk_band(0.004), 0)
        self.assertEqual(c._field_disk_events_per_s(0.004), 0.0)
        self.assertEqual(c._field_disk_band(0.005), 1)
        self.assertEqual(c._field_disk_band(0.32), 7)


class BuildNodesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_sources_and_self(self):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now), now - 3, _local(), "9c2c", now)
        self.assertEqual(nodes["9c2c"]["source"], "live-proc")
        self.assertEqual(nodes["9c2c"]["age_s"], 0.0)
        self.assertEqual(nodes["9c00"]["source"], "fleet-telemetry")
        self.assertEqual(nodes["seeker7"]["source"], "identity-only")
        self.assertEqual(nodes["switch"]["source"], "identity-only")
        self.assertIn(("9c00", "seeker7", "dac-100g"), links)

    def test_stale_age_accumulates_doc_age(self):
        c = self.c
        now = time.time()
        nodes, _ = c._field_build_nodes(
            _doc(now, stale=True), now - 3, _local(), "9c2c", now)
        self.assertEqual(nodes["9c42"]["age_s"], 903.0)

    def test_census_only_node(self):
        c = self.c
        now = time.time()
        doc = _doc(now)
        doc["nodes"]["freetalon-306e"] = {"cores": 8,
                                          "ram_mib": 16384}
        nodes, _ = c._field_build_nodes(doc, now - 3, _local(),
                                        "9c2c", now)
        self.assertEqual(nodes["306e"]["source"], "census-only")
        self.assertIsNone(nodes["306e"]["age_s"])


class ProtocolTests(unittest.TestCase):
    """Design v2 §7, one test per criterion (P13 is the sweep table
    in the design doc; its live rows are these tests)."""

    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _field(self, doc, local, self_name="9c2c"):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            doc, now - 3, local, self_name, now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        return f

    @staticmethod
    def _hash(f, now):
        cells, tags = f.render_grid(now, tags=True, self_name="9c2c")
        blob = repr(sorted(cells.items())) + repr(tags)
        return hashlib.sha256(blob.encode()).hexdigest()

    # P1 — replay determinism (S7/S8)
    def test_P1_replay_determinism(self):
        now = time.time()
        a = self._field(_doc(now), _local())
        b = self._field(_doc(now), _local())
        for i in range(40):
            a.advance(0.125)
            b.advance(0.125)
            if i % 10 == 0:
                self.assertEqual(self._hash(a, now), self._hash(b, now))
        self.assertEqual(a.signal, b.signal)
        self.assertEqual(dict(a.births), dict(b.births))

    # P2 — stillness: zero bands => bit-identical frames (anti-Life #1)
    def test_P2_stillness(self):
        now = time.time()
        quiet = {"nodes": _doc(now)["nodes"], "telemetry": {},
                 "links": []}
        f = self._field(quiet, _local(
            {"net_in": 0, "net_out": 0, "disk_r": 0, "disk_w": 0}))
        f.nodes["9c2c"]["raw"]["load1"] = 0.0
        for _ in range(64):
            f.advance(0.125)
        hashes = {self._hash(f, now)}
        for _ in range(100):
            f.advance(0.125)
            hashes.add(self._hash(f, now))
        self.assertEqual(len(hashes), 1)
        self.assertEqual(dict(f.births), {})
        self.assertEqual(len(f.pulses), 0)

    # P3 — bounded lifetime: after activity stops, the field reaches
    # the exact idle frame and holds it (anti-Life #2, distinctness)
    def test_P3_bounded_lifetime(self):
        now = time.time()
        f = self._field(_doc(now), _local())
        for _ in range(50):
            f.advance(0.125)
        self.assertGreater(len(f.pulses), 0)
        _zeroed(f)
        idle = self._field(_doc(now), _local())
        _zeroed(idle)
        idle_hash = self._hash(idle, now)
        bound = max(len(p) for p in f.paths.values()) + 8
        reached = None
        for i in range(bound + 200):
            f.advance(0.125)
            if self._hash(f, now) == idle_hash:
                reached = i
                break
        self.assertIsNotNone(reached)
        self.assertLessEqual(reached, bound)
        for _ in range(200):
            f.advance(0.125)
            self.assertEqual(self._hash(f, now), idle_hash)

    # P4 — locality of cause
    def test_P4_locality(self):
        now = time.time()
        base = self._field(_doc(now), _local())
        _zeroed(base)
        base_cells, _ = base.render_grid(now, self_name="9c2c")
        f = self._field(_doc(now), _local())
        _zeroed(f)
        f.nodes["9c00"]["raw"].update(net_in=400.0, net_out=500.0,
                                      disk_w=8.0)
        f.nodes["9c00"]["bands"] = self.c._field_make_bands(
            400.0, 500.0, 0.0, 8.0, 0.1, 50.0, None, None)
        for _ in range(30):
            f.advance(0.125)
        cells, _ = f.render_grid(now, self_name="9c2c")
        allowed = set()
        allowed |= {p for p, (n, _k) in f.identity.items()
                    if n == "9c00"}
        allowed |= set(f.fill_pool["9c00"]) | set(f.outlines["9c00"])
        allowed |= set(f.paths[("spoke", "9c00", "out")])
        allowed |= set(f.paths[("dac", "9c00", "seeker7")])
        allowed |= set(f.outlines["switch"])
        changed = {p for p in set(cells) | set(base_cells)
                   if cells.get(p) != base_cells.get(p)}
        self.assertGreater(len(changed), 0)
        self.assertTrue(changed <= allowed,
                        "escaped cells: %s" % sorted(changed - allowed)[:8])

    # P5 — quota exactness for disk density / shimmer
    def test_P5_quota_exactness(self):
        c = self.c
        now = time.time()
        f = self._field(_doc(now), _local())
        node = f.nodes["9c2c"]
        pool = f.fill_pool["9c2c"]
        self.assertGreater(len(pool), 0)
        node["bands"]["load"] = 0
        node["raw"]["load1"] = 0.0
        for band in range(8):
            node["bands"]["disk_w"] = band
            node["bands"]["disk_r"] = 0
            cells, _ = f.render_grid(now, self_name="9c2c")
            lit = [p for p in pool if cells.get(p) == 255]
            self.assertEqual(len(lit), int(round(band / 7.0 * len(pool))),
                             "disk_w band %d" % band)
        rim = f.rim_rank["9c2c"]
        self.assertGreater(len(rim), 0)
        node["bands"]["disk_w"] = 0
        for band in range(8):
            node["bands"]["disk_r"] = band
            cells, _ = f.render_grid(now, self_name="9c2c")
            lit = [p for p in rim if cells.get(p) == 159]
            self.assertEqual(len(lit), int(round(band / 7.0 * len(rim))),
                             "disk_r band %d" % band)

    # P6 — direction: amber out / cyan in, motion toward destination
    def _direction_run(self, net_in, net_out, frames=48):
        now = time.time()
        f = self._field(_doc(now), _local())
        _zeroed(f)
        f.nodes["9c00"]["raw"].update(net_in=net_in, net_out=net_out)
        centre = f.centres["9c00"]
        tracks = {}
        keepalive = []          # prevent id() reuse across pulses
        spawned = {"out": 0, "in": 0}
        orig_spawn = f._spawn

        def counting(*a, **kw):
            before = len(f.pulses)
            orig_spawn(*a, **kw)
            for p in f.pulses[before:]:
                spawned[p["family"]] += 1
        f._spawn = counting
        for _ in range(frames):
            f.advance(0.125)
            for p in f.pulses:
                if p["owner"] != "9c00":
                    continue
                if id(p) not in tracks:
                    keepalive.append(p)
                head = p["path"][int(p["pos"])]
                d = abs(head[0] - centre[0]) + abs(head[1] - centre[1])
                tracks.setdefault(id(p), []).append((p["family"], d))
        return f, tracks, spawned

    def test_P6_direction_out(self):
        f, tracks, spawned = self._direction_run(0.0, 500.0)
        self.assertGreater(spawned["out"], 0)
        self.assertEqual(spawned["in"], 0)
        colours = set(f.pulse_cell_colours().values())
        self.assertTrue(colours <= {214, 226}, colours)
        for seq in tracks.values():
            self.assertTrue(all(fam == "out" for fam, _ in seq))
            dists = [d for _fam, d in seq]
            self.assertTrue(all(b >= a for a, b in zip(dists, dists[1:])),
                            dists)

    def test_P6_direction_in(self):
        f, tracks, spawned = self._direction_run(500.0, 0.0)
        self.assertGreater(spawned["in"], 0)
        self.assertEqual(spawned["out"], 0)
        colours = set(f.pulse_cell_colours().values())
        self.assertTrue(colours <= {45, 51}, colours)
        for seq in tracks.values():
            self.assertTrue(all(fam == "in" for fam, _ in seq))
            dists = [d for _fam, d in seq]
            self.assertTrue(all(b <= a for a, b in zip(dists, dists[1:])),
                            dists)

    def test_P6_direction_both_ratio(self):
        _f, _t, spawned = self._direction_run(1000.0, 10.0, frames=80)
        self.assertGreater(spawned["in"], 0)
        self.assertGreater(spawned["out"], 0)
        c = self.c
        expect = c._field_net_events_per_s(1000.0) \
            / c._field_net_events_per_s(10.0)
        got = spawned["in"] / spawned["out"]
        self.assertLess(abs(got - expect) / expect, 0.2,
                        "spawned ratio %.2f vs events ratio %.2f"
                        % (got, expect))

    # P7 — morphology legibility
    def test_P7_switch_comb_has_48_teeth(self):
        now = time.time()
        f = self._field(_doc(now), _local())
        teeth = [p for p, (n, k) in f.identity.items()
                 if n == "switch" and k == "tooth"]
        self.assertEqual(len(teeth), 48)

    def test_P7_morphology_kinds(self):
        c = self.c
        gpu = c._field_morphology(
            {"name": "9c42", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="gpu-host", vendor="intel", gpu_gib=4)})
        self.assertIn("thermal", set(gpu.values()))
        plain = c._field_morphology(
            {"name": "9e06", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="compute", vendor="intel", gpu_gib=0)})
        self.assertNotIn("thermal", set(plain.values()))
        sats = [1 for k in plain.values() if k == "satellite"]
        self.assertGreaterEqual(len(sats), 8)   # 16 threads -> 8 clusters
        notch = c._field_morphology(
            {"name": "ccb0", "cores": 8, "ram_gib": 16.0,
             "ident": dict(cls="compute", vendor="intel", gpu_gib=0,
                           empty_socket=True)})
        self.assertIn("notch", set(notch.values()))
        stalk = c._field_morphology(
            {"name": "77fa", "cores": 8, "ram_gib": 16.0,
             "ident": dict(cls="compute", vendor="intel", gpu_gib=0,
                           dongle=True)})
        self.assertIn("stalk", set(stalk.values()))

    def test_P7_solid_body(self):
        c = self.c
        m = c._field_morphology(
            {"name": "9c00", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="compute", vendor="intel", gpu_gib=0)})
        core = [pt for pt, k in m.items() if k == "core"]
        # r=4 form: interior fully placed (density, not speckle)
        self.assertGreaterEqual(len(core), 45)
        self.assertIn((2, 3), m)      # d2=13 <= r^2+1: inside the disc
        self.assertNotIn((3, 3), m)   # d2=18: the disc corner is off
        self.assertIn((0, 3), m)

    # P9 — age degradation: steady red, hollow gap, no stale spawns
    def test_P9_age_degradation(self):
        c = self.c
        now = time.time()
        f = self._field(_doc(now, stale=True), _local())
        self.assertEqual(f.node_colour("9c42", "core", now), 196)
        fresh = self._field(_doc(now), _local())
        hue = fresh.node_colour("9c42", "core", now)
        self.assertNotEqual(hue, 196)
        # colour is a function of age only — same record, any frame
        f.nodes["9c42"]["age_s"] = 150.0
        mid1 = f.node_colour("9c42", "core", now)
        for _ in range(10):
            f.advance(0.125)
        self.assertEqual(f.node_colour("9c42", "core", now), mid1)
        self.assertNotIn(mid1, (hue, 196))

    def test_P9_stale_hollow_and_silent(self):
        c = self.c
        now = time.time()
        doc = _doc(now, stale=True)
        # ccb0: small node (r=2 form) — its centre is ringed by core
        # cells, so the hollow rule has a definite cell to remove
        doc["nodes"]["freetalon-ccb0"] = {"cores": 8, "ram_mib": 16384}
        doc["telemetry"]["freetalon-ccb0"] = {
            "age_s": 900.0, "ifaces": {}, "load1": 0.0,
            "mem_avail_pct": 90, "gpu_pct": None}
        nodes, links = c._field_build_nodes(
            doc, now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        f.nodes["ccb0"]["raw"]["net_out"] = 900.0   # frozen metrics
        for _ in range(40):
            f.advance(0.125)
        self.assertEqual(f.births.get("ccb0", 0), 0)
        cells, _ = f.render_grid(now, self_name="9c2c")
        self.assertNotIn(f.centres["ccb0"], cells)   # interior gone
        mine = [pt for pt, (n, _k) in f.identity.items() if n == "ccb0"]
        drawn = [pt for pt in mine if pt in cells]
        rim = f.outlines["ccb0"]
        self.assertTrue(drawn)                       # rim survives
        self.assertTrue(all(pt in rim for pt in drawn))
        self.assertTrue(all(cells[pt] == 196 for pt in drawn))

    # P10 — DAC separation
    def test_P10_dac_separation(self):
        now = time.time()
        f = self._field(_doc(now), _local())
        path = f.paths[("dac", "9c00", "seeker7")]
        self.assertEqual(path[0], f.centres["9c00"])
        self.assertEqual(path[-1], f.centres["seeker7"])
        self.assertNotIn(f.centres["switch"], path)
        cells, _ = f.render_grid(now, self_name="9c2c")
        on_path = [pt for pt in path if cells.get(pt) == 220]
        self.assertGreaterEqual(len(on_path), 10)
        spoke = f.paths[("spoke", "9c00", "out")]
        sy = f.centres["switch"][1]
        self.assertTrue(sy - 23 <= spoke[-1][1] <= sy + 23)

    # P11 — labels, THIS NODE, L overlay (kept from 3.25's tests)
    def test_P11_tags_and_overlay(self):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now), now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        cells, tag_list = f.render_grid(now, tags=True, self_name="9c2c")
        rows = c._field_cells_to_rows(cells, tag_list, f.w, f.h)
        text = "\n".join("".join(ch for ch, _, _ in row) for row in rows)
        self.assertIn("THIS NODE · 9c2c", text)
        tags = [t for _x, _y, t, _c in tag_list if "THIS NODE" in t]
        self.assertEqual(len(tags), 1)
        lines = "\n".join(c._field_overlay_lines(nodes, links, "9c2c"))
        self.assertIn("src=live-proc", lines)
        self.assertIn("amber = out of the node", lines)
        self.assertIn("port unmeasured", lines)

    # P12 — whole fleet, one frame
    def test_P12_whole_fleet_one_frame(self):
        c = self.c
        now = time.time()
        doc = _doc(now)
        for name, cores, ram in (
                ("freetalon-306e", 8, 16384), ("freetalon-77fa", 8, 16384),
                ("freetalon-792b", 12, 32768), ("freetalon-8abf", 12, 32768),
                ("freetalon-9e06", 16, 32768), ("freetalon-cdb1", 8, 16384),
                ("freetalon-ccb0", 8, 16384)):
            doc["nodes"][name] = {"cores": cores, "ram_mib": ram}
        nodes, links = c._field_build_nodes(
            doc, now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        self.assertEqual(len(nodes), 13)
        for name in nodes:
            x, y = f.centres[name]
            self.assertTrue(0 <= x < f.w and 0 <= y < f.h, name)
            mine = [p for p, (n, _k) in f.identity.items() if n == name]
            self.assertGreater(len(mine), 0, name)


class TagAndRealDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    # P11 (v3) — a tag character never overwrites identity
    def test_P11_tag_never_overwrites(self):
        c = self.c
        cells = {(5, 4): 39, (5, 5): 39}
        rows = c._field_cells_to_rows(
            cells, [(5, 4, "X", 250)], 20, 12,
            identity={(5, 4), (5, 5)})
        self.assertNotEqual(rows[2][5][0], "X")   # identity wins
        rows = c._field_cells_to_rows(
            cells, [(5, 4, "X", 250)], 20, 12, identity=set())
        self.assertEqual(rows[2][5][0], "X")      # path dots yield

    # P15 — the recorded real fleet doc of 2026-12-26 23:15 PT:
    # KB/s-class background life must be VISIBLE, and the all-zero
    # twin must still be still (chirps are refresh-level, excluded)
    def test_P15_real_data_is_visible(self):
        c = self.c
        now = time.time()
        doc = {
            "nodes": {"freetalon-9c00": {"cores": 16, "ram_mib": 32768},
                      "freetalon-9c2c": {"cores": 12, "ram_mib": 64000}},
            "telemetry": {"freetalon-9c00": {
                "age_s": 2.0, "ifaces": {"enp89s0": [10159.1, 484.7]},
                "disk_r_bps": 0.0, "disk_w_bps": 24299.0, "load1": 1.19,
                "mem_avail_pct": 68.6, "gpu_pct": None,
                "cpu_busy_pct": 1.7}},
            "links": [{"a": "freetalon-9c00", "b": "seeker7",
                       "kind": "dac-100g"}],
            "_fetched_at": now - 1}
        nodes, links = c._field_build_nodes(
            doc, now - 1, _local({"net_in": 0, "net_out": 0,
                                  "disk_r": 0, "disk_w": 0}), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        self.assertGreater(nodes["9c00"]["bands"]["net_in"], 0)
        self.assertGreater(nodes["9c00"]["bands"]["disk_w"], 0)
        for _ in range(80):
            f.advance(0.125)
        self.assertGreater(f.births.get("9c00", 0), 0)
        cells, _ = f.render_grid(now, self_name="9c2c")
        pool = f.fill_pool["9c00"]
        self.assertGreater(
            len([pt for pt in pool if cells.get(pt) == 255]), 0)

    # chirps: queued events fire as bounded-lifetime pale pulses
    def test_chirp_channel(self):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now), now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        f.queue_chirp(f.paths[("spoke", "9c00", "out")], "9c00", 0)
        f.advance(0.125)
        self.assertEqual(f.chirps_fired, 1)
        chirp_cols = set()
        for pl in f.pulses:
            if pl["family"] == "chirp":
                for cell, _h in f._pulse_cells(pl):
                    chirp_cols.add(f.pulse_cell_colours()[cell])
        self.assertTrue(chirp_cols)
        self.assertTrue(chirp_cols <= {153, 195}, chirp_cols)
        chirp = [pl for pl in f.pulses if pl["family"] == "chirp"][0]
        bound = len(chirp["path"]) // 2 + 8
        for _ in range(bound):
            f.advance(0.125)
        self.assertNotIn(chirp, f.pulses)    # bounded lifetime


class ColourFoldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_folds(self):
        import curses
        c = self.c
        self.assertEqual(c._field_base_colour(196), curses.COLOR_RED)
        self.assertEqual(c._field_base_colour(238), curses.COLOR_BLUE)
        self.assertEqual(c._field_base_colour(None), -1)
        self.assertEqual(c._field_base_colour(2), 2)
        # direction families stay distinguishable on the base palette
        self.assertEqual(c._field_base_colour(214), curses.COLOR_YELLOW)
        self.assertEqual(c._field_base_colour(51), curses.COLOR_CYAN)


class EntryPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_entry_points_and_version(self):
        self.assertTrue(callable(self.c.screensaver))
        self.assertTrue(hasattr(self.c, "_FieldView"))
        self.assertEqual(self.c.CONSOLE_VERSION, "3.27")

    def test_forms_are_gone(self):
        self.assertFalse(hasattr(self.c, "_DerivedView"))
        self.assertFalse(hasattr(self.c, "_form_spec"))
        self.assertFalse(hasattr(self.c, "_creature_hp"))
        self.assertFalse(hasattr(self.c, "_board_entries"))

    # P14 — no-Life source guarantee: the deleted machinery stays deleted
    def test_P14_no_life_machinery(self):
        src = CONSOLE_PATH.read_text()
        for symbol in ("step_life", "seed_from_bands",
                       "_field_glider_cells", "_FIELD_GLIDER"):
            self.assertNotIn(symbol, src)


if __name__ == "__main__":
    unittest.main()
