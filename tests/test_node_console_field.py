"""Node console field view tests (chirp re-feed, design 2026-12-30 §5).

Slice 4 replaced the field view's data path: the ONLY input is the
v2 ChirpCache plus the slice-2 derivations in chirp_derive. These
tests feed recorded packet logs into caches and check the field
against §5: membership is exactly what was heard (§5.1), position
is identity-hash angle + age radius (§5.2), silence renders as a
gap, never a frozen node (§5.3/§5.5), the overlay is the §5.4
derivation surface, and the display path is grep-proof against the
old central-harvester machinery (§6 slice 4, success (a)/(b)/(c)).

The console is a standalone script, loaded here by path with its
sandbox env pointed at a temp tree — the same trick the other
console tests use.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.pairing import chirp_derive as cd

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)

CAD = 2000
A0 = 5_000_000            # listener monotonic base (ms)
WALL0 = 1_767_000_000_000

SELF_ID = "77fa" + "ef" * 14
PEER_A = "9c00" + "ab" * 14
PEER_B = "9c2c" + "cd" * 14


def _load_console():
    with tempfile.TemporaryDirectory(prefix="field-test-") as td:
        tmp = Path(td)
        env = {
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_VAR": str(tmp / "var"),
        }
        with mock.patch.dict(os.environ, env):
            spec = importlib.util.spec_from_file_location(
                "node_console_field", CONSOLE_PATH)
            module = importlib.util.module_from_spec(spec)
            import sys
            sys.modules[spec.name] = module   # so inspect.getsource works
            spec.loader.exec_module(module)
    return module


def tearDownModule():
    import sys
    sys.modules.pop("node_console_field", None)


def _packet(mid, seq, *, fleet=(500_000, 250_000), fabric=(0, 0),
            dio=(1_000_000, 2_000_000), dg=None, gpu=None, tmp=55.0,
            ld=1.6, nc=16, ram=32768):
    """One chirp v2 packet; counters cumulative, linear in seq so
    every listener-derived rate is a known constant."""
    pkt = {
        "v": 2, "t": "c", "id": mid, "seq": seq,
        "ts": WALL0 + (seq - 1) * CAD, "mo": (seq - 1) * CAD,
        "cad": CAD, "up": 100_000 + seq * 2, "nc": nc, "ram": ram,
        "cv": "3.27", "ke": 1, "ld": ld,
        "cj": [25 * seq * 100, 100 * seq * 100],   # 25% busy
        "mp": 60.0, "tmp": tmp,
        "dsk": [500_000_000 + seq * 1000, 1_000_000_000],
        "dio": [dio[0] * seq, dio[1] * seq],
        "if": [[0, fleet[0] * seq, fleet[1] * seq, 1000],
               [1, fabric[0] * seq, fabric[1] * seq, 100000]],
    }
    if dg is not None:
        pkt["dg"] = dg
    if gpu is not None:
        pkt["gpu"] = gpu
    return pkt


def _feed(cache, mid, n=12, start_mono=A0, **kw):
    """Record n packets from mid into cache at cadence spacing."""
    for i in range(n):
        seq = i + 1
        pkt = _packet(mid, seq, **kw)
        cache.record(pkt, recv_wall_ms=pkt["ts"] + 400,
                     recv_mono_ms=start_mono + i * CAD)
    return start_mono + (n - 1) * CAD     # mono of the last packet


def _cache(*feeds):
    cache = cd.ChirpCache(SELF_ID)
    last = A0
    for mid, kw in feeds:
        last = _feed(cache, mid, **kw)
    return cache, last


def _self_entries(n=12):
    entries = []
    for i in range(n):
        seq = i + 1
        pkt = _packet(SELF_ID, seq)
        entries.append(cd.HeardPacket(
            packet=pkt, recv_wall_ms=pkt["ts"] + 5,
            recv_mono_ms=A0 + i * CAD))
    return entries


def _zeroed(field):
    """Force every node's bands/raw to silence, in place."""
    for node in field.nodes.values():
        node["raw"].update(net_in=0.0, net_out=0.0, fleet_in=0.0,
                           fleet_out=0.0, fabric_in=0.0,
                           fabric_out=0.0, disk_r=0.0, disk_w=0.0,
                           load1=0.0)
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
        self.assertEqual(c._field_net_band(0.009), 0)
        self.assertEqual(c._field_net_band(0.01), 1)
        self.assertEqual(c._field_net_band(0.02), 2)
        self.assertEqual(c._field_net_band(0.08), 4)
        self.assertEqual(c._field_net_band(1024.0), 11)

    def test_P8_impact_scale_leap_vs_nudge(self):
        c = self.c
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

    def test_membership_is_exactly_what_was_heard(self):
        c = self.c
        cache, last = _cache((PEER_A, {}), (PEER_B, {}))
        nodes, _links = c._field_build_nodes(cache, last + 1000)
        # §5.1: exactly the heard machine-ids — no hub, no host, no
        # synthetic node of any kind
        self.assertEqual(set(nodes), {PEER_A[:8], PEER_B[:8]})
        for node in nodes.values():
            self.assertEqual(node["source"], "chirp")
            self.assertEqual(node["stage"], "fresh")
            self.assertEqual(node["cores"], 16)
            self.assertEqual(node["ram_gib"], 32.0)
            self.assertGreater(node["bands"]["net_in"], 0)

    def test_empty_cache_empty_field(self):
        c = self.c
        nodes, links = c._field_build_nodes(cd.ChirpCache(SELF_ID), A0)
        self.assertEqual(nodes, {})
        self.assertEqual(links, [])

    def test_self_node_from_self_entries(self):
        c = self.c
        cache, last = _cache((PEER_A, {}))
        nodes, _ = c._field_build_nodes(
            cache, last + 1000, self_id=SELF_ID,
            self_entries=_self_entries())
        me = nodes[SELF_ID[:8]]
        self.assertTrue(me["self"])
        self.assertEqual(me["source"], "chirp-self")
        self.assertEqual(me["radius_frac"], 0.0)

    def test_position_is_identity_and_age(self):
        c = self.c
        cache, last = _cache((PEER_A, {}))
        fresh, _ = c._field_build_nodes(cache, last)
        older, _ = c._field_build_nodes(cache, last + 60_000)
        a_fresh, a_older = fresh[PEER_A[:8]], older[PEER_A[:8]]
        # angle: pure function of the machine-id (§5.2), stable
        expect = int.from_bytes(
            hashlib.sha256(PEER_A.encode()).digest()[:4], "big") / 2**32
        self.assertEqual(a_fresh["angle01"], expect)
        self.assertEqual(a_fresh["angle01"], a_older["angle01"])
        # radius: grows with age, 0.25 fresh -> 1.0 at the horizon
        self.assertAlmostEqual(a_fresh["radius_frac"], 0.25, places=2)
        self.assertGreater(a_older["radius_frac"],
                           a_fresh["radius_frac"])

    def test_fabric_link_inferred_from_both_endpoints(self):
        c = self.c
        # A's fabric tx is B's fabric rx and vice versa, exactly —
        # §4.4 agreement is a measurement, and here it is perfect
        cache, last = _cache(
            (PEER_A, {"fabric": (3_000_000, 5_000_000)}),
            (PEER_B, {"fabric": (5_000_000, 3_000_000)}))
        nodes, links = c._field_build_nodes(cache, last + 1000)
        self.assertEqual(links, [(PEER_A[:8], PEER_B[:8], "fabric")])
        self.assertAlmostEqual(nodes[PEER_A[:8]]["link_agree"], 1.0)

    def test_no_fabric_link_without_agreement(self):
        c = self.c
        cache, last = _cache(
            (PEER_A, {"fabric": (3_000_000, 5_000_000)}),
            (PEER_B, {"fabric": (111_000, 222_000)}))
        _nodes, links = c._field_build_nodes(cache, last + 1000)
        self.assertEqual(links, [])

    def test_digest_silhouette_has_no_metrics(self):
        c = self.c
        cache, last = _cache((PEER_A, {"dg": {"deadbeef": 3}}))
        nodes, _ = c._field_build_nodes(cache, last + 1000)
        shape = nodes["deadbeef"]
        self.assertTrue(shape["silhouette"])
        self.assertEqual(shape["stage"], "partitioned")
        self.assertEqual(shape["bands"]["net_in"], 0)
        self.assertIsNone(shape["derived"])
        self.assertEqual(shape["claims"], {})


class Slice4SuccessTests(unittest.TestCase):
    """Design §6 slice 4 success tests (a), (b), (c). Item (d) —
    Pat's eyes on one node — is the slice 5 canary, not this slice."""

    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _recorded_log(self):
        log = []
        for mid, kw in ((PEER_A, {"dg": {"deadbeef": 3}}),
                        (PEER_B, {})):
            for i in range(12):
                pkt = _packet(mid, i + 1, **kw)
                log.append((pkt, pkt["ts"] + 400, A0 + i * CAD))
        return log

    # (a) determinism: two listeners fed the same recorded packet
    # log render byte-identical overlay lines
    def test_a_determinism_byte_identical_overlay(self):
        c = self.c
        log = self._recorded_log()
        renders = []
        for _ in range(2):
            cache = cd.ChirpCache(SELF_ID)
            for pkt, wall, mono in log:
                cache.record(pkt, recv_wall_ms=wall, recv_mono_ms=mono)
            now = A0 + 11 * CAD + 1000
            nodes, links = c._field_build_nodes(
                cache, now, self_id=SELF_ID,
                self_entries=_self_entries())
            gaps = c._field_gap_list(cache, now)
            footer = ["listener: test footer"]
            lines = c._field_overlay_lines(nodes, links, SELF_ID[:8],
                                           gaps=gaps, footer=footer)
            renders.append("\n".join(lines).encode())
        self.assertEqual(renders[0], renders[1])
        self.assertIn(b"age", renders[0])
        self.assertIn(PEER_A[:8].encode(), renders[0])

    # (b) replay: a log containing a node death renders the gap,
    # never a frozen node
    def test_b_replay_death_renders_gap(self):
        c = self.c
        cache, last = _cache((PEER_A, {}), (PEER_B, {}))
        # A dies after its last packet; B keeps chirping
        for i in range(12, 90):
            pkt = _packet(PEER_B, i + 1)
            cache.record(pkt, recv_wall_ms=pkt["ts"] + 400,
                         recv_mono_ms=A0 + i * CAD)
        now = A0 + 89 * CAD
        nodes, _ = c._field_build_nodes(cache, now)
        self.assertNotIn(PEER_A[:8], nodes)       # not frozen in place
        self.assertIn(PEER_B[:8], nodes)          # the living remain
        gaps = c._field_gap_list(cache, now)
        self.assertEqual([g["prefix"] for g in gaps], [PEER_A[:8]])
        self.assertGreater(gaps[0]["age_s"], 120.0)
        lines = "\n".join(c._field_overlay_lines(nodes, [], SELF_ID[:8],
                                                 gaps=gaps))
        self.assertIn("?%s silent" % PEER_A[:8], lines)
        # and the gap's age keeps growing — it is an age, not a frame
        later = c._field_gap_list(cache, now + 60_000)
        self.assertGreater(later[0]["age_s"], gaps[0]["age_s"])

    # (c) grep-proof: the display path contains no reference to the
    # stored identity map, the central fetch, topology, or a port
    # count — and neither does the file as a whole for the two
    # symbols that must leave entirely
    def test_c_grep_proof(self):
        c = self.c
        display = [c._field_build_nodes, c._field_overlay_lines,
                   c._field_gap_list, c._field_silhouettes,
                   c._field_morphology, c._Field, c._FieldView]
        for obj in display:
            src = inspect.getsource(obj)
            for banned in ("_FIELD_IDENTITY", "_fleet_fetch",
                           "TOPOLOGY"):
                self.assertNotIn(banned, src,
                                 "%s in %s" % (banned, obj))
            self.assertIsNone(re.search(r"\bports?\b", src),
                              "port reference in %s" % (obj,))
        text = CONSOLE_PATH.read_text()
        for banned in ("_FIELD_IDENTITY", "_fleet_fetch",
                       "_fleet_endpoint", "TOPOLOGY"):
            self.assertNotIn(banned, text)


class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _field(self, feeds=((PEER_A, {}), (PEER_B, {})),
               self_entries=None, now_off=1000):
        c = self.c
        cache, last = _cache(*feeds)
        nodes, links = c._field_build_nodes(
            cache, last + now_off, self_id=SELF_ID,
            self_entries=self_entries)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        return f

    @staticmethod
    def _hash(f, now):
        cells, tags = f.render_grid(now, tags=True,
                                    self_name=SELF_ID[:8])
        blob = repr(sorted(cells.items())) + repr(tags)
        return hashlib.sha256(blob.encode()).hexdigest()

    # P1 — replay determinism
    def test_P1_replay_determinism(self):
        a = self._field(self_entries=_self_entries())
        b = self._field(self_entries=_self_entries())
        now = 1_767_000_000.0
        for i in range(40):
            a.advance(0.125)
            b.advance(0.125)
            if i % 10 == 0:
                self.assertEqual(self._hash(a, now), self._hash(b, now))
        self.assertEqual(a.signal, b.signal)
        self.assertEqual(dict(a.births), dict(b.births))

    # P2 — stillness: zero bands => bit-identical frames
    def test_P2_stillness(self):
        quiet = {"fleet": (0, 0), "dio": (0, 0)}
        f = self._field(feeds=((PEER_A, quiet), (PEER_B, quiet)),
                        self_entries=_self_entries())
        _zeroed(f)
        now = 1_767_000_000.0
        for _ in range(64):
            f.advance(0.125)
        hashes = {self._hash(f, now)}
        for _ in range(100):
            f.advance(0.125)
            hashes.add(self._hash(f, now))
        self.assertEqual(len(hashes), 1)
        self.assertEqual(dict(f.births), {})
        self.assertEqual(len(f.pulses), 0)

    # P3 — bounded lifetime
    def test_P3_bounded_lifetime(self):
        now = 1_767_000_000.0
        f = self._field()
        for _ in range(50):
            f.advance(0.125)
        self.assertGreater(len(f.pulses), 0)
        _zeroed(f)
        idle = self._field()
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

    # P5 — quota exactness for disk density / shimmer
    def test_P5_quota_exactness(self):
        now = 1_767_000_000.0
        f = self._field()
        node = f.nodes[PEER_A[:8]]
        pool = f.fill_pool[PEER_A[:8]]
        self.assertGreater(len(pool), 0)
        node["bands"]["load"] = 0
        node["raw"]["load1"] = 0.0
        for band in range(8):
            node["bands"]["disk_w"] = band
            node["bands"]["disk_r"] = 0
            cells, _ = f.render_grid(now, self_name=SELF_ID[:8])
            lit = [p for p in pool if cells.get(p) == 255]
            self.assertEqual(len(lit), int(round(band / 7.0 * len(pool))),
                             "disk_w band %d" % band)
        rim = f.rim_rank[PEER_A[:8]]
        self.assertGreater(len(rim), 0)
        node["bands"]["disk_w"] = 0
        for band in range(8):
            node["bands"]["disk_r"] = band
            cells, _ = f.render_grid(now, self_name=SELF_ID[:8])
            lit = [p for p in rim if cells.get(p) == 159]
            self.assertEqual(len(lit), int(round(band / 7.0 * len(rim))),
                             "disk_r band %d" % band)

    # P6 — direction: amber out / cyan in, motion toward destination
    def _direction_run(self, fleet_in, fleet_out, frames=48):
        f = self._field()
        _zeroed(f)
        f.nodes[PEER_A[:8]]["raw"].update(fleet_in=fleet_in,
                                          fleet_out=fleet_out)
        centre = f.centres[PEER_A[:8]]
        tracks = {}
        keepalive = []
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
                if p["owner"] != PEER_A[:8]:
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

    # P7 — morphology from sender claims only
    def test_P7_morphology_kinds(self):
        c = self.c
        gpu = c._field_morphology(
            {"name": "9c42abcd", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="compute", vendor="unknown", gpu_gib=4)})
        self.assertIn("thermal", set(gpu.values()))
        plain = c._field_morphology(
            {"name": "9e06abcd", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="compute", vendor="unknown", gpu_gib=0)})
        self.assertNotIn("thermal", set(plain.values()))
        sats = [1 for k in plain.values() if k == "satellite"]
        self.assertGreaterEqual(len(sats), 8)   # 16 threads -> 8 clusters

    def test_P7_solid_body(self):
        c = self.c
        m = c._field_morphology(
            {"name": "9c00abcd", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="compute", vendor="unknown", gpu_gib=0)})
        core = [pt for pt, k in m.items() if k == "core"]
        self.assertGreaterEqual(len(core), 45)
        self.assertIn((2, 3), m)
        self.assertNotIn((3, 3), m)
        self.assertIn((0, 3), m)

    # P9 — age degradation: hue is a function of age only, steady
    # red at the horizon; past it the node is gone from the field
    def test_P9_age_degradation(self):
        c = self.c
        f = self._field()
        now = 1_767_000_000.0
        fresh_hue = f.node_colour(PEER_A[:8], "core", now)
        self.assertNotEqual(fresh_hue, 196)
        f.nodes[PEER_A[:8]]["age_s"] = 121.0
        self.assertEqual(f.node_colour(PEER_A[:8], "core", now), 196)
        f.nodes[PEER_A[:8]]["age_s"] = 75.0
        mid = f.node_colour(PEER_A[:8], "core", now)
        for _ in range(10):
            f.advance(0.125)
        self.assertEqual(f.node_colour(PEER_A[:8], "core", now), mid)
        self.assertNotIn(mid, (fresh_hue, 196))

    # P10 — fabric tendrils join the two inferred endpoints and
    # never pass through the field centre's node body
    def test_P10_fabric_separation(self):
        f = self._field(feeds=(
            (PEER_A, {"fabric": (3_000_000, 5_000_000)}),
            (PEER_B, {"fabric": (5_000_000, 3_000_000)})),
            self_entries=_self_entries())
        path = f.paths[("dac", PEER_A[:8], PEER_B[:8])]
        self.assertEqual(path[0], f.centres[PEER_A[:8]])
        self.assertEqual(path[-1], f.centres[PEER_B[:8]])
        now = 1_767_000_000.0
        cells, _ = f.render_grid(now, self_name=SELF_ID[:8])
        on_path = [pt for pt in path if cells.get(pt) == 220]
        self.assertGreaterEqual(len(on_path), 2)

    # P11 — labels, THIS NODE, §5.4 overlay
    def test_P11_tags_and_overlay(self):
        c = self.c
        f = self._field(self_entries=_self_entries())
        now = 1_767_000_000.0
        cells, tag_list = f.render_grid(now, tags=True,
                                        self_name=SELF_ID[:8])
        rows = c._field_cells_to_rows(cells, tag_list, f.w, f.h)
        text = "\n".join("".join(ch for ch, _, _ in row) for row in rows)
        self.assertIn("THIS NODE · " + SELF_ID[:8], text)
        lines = "\n".join(c._field_overlay_lines(
            f.nodes, f.links, SELF_ID[:8]))
        self.assertIn("src=chirp", lines)
        self.assertIn("§5.4", lines)
        self.assertIn("ρ(lag,ld)", lines)

    # P12 — whole fleet, one frame
    def test_P12_whole_fleet_one_frame(self):
        c = self.c
        feeds = []
        for i in range(10):
            mid = ("%02x" % (0x10 + i)) + "ab" * 15
            feeds.append((mid, {}))
        f = self._field(feeds=tuple(feeds),
                        self_entries=_self_entries())
        self.assertEqual(len(f.nodes), 11)
        for name in f.nodes:
            x, y = f.centres[name]
            self.assertTrue(0 <= x < f.w and 0 <= y < f.h, name)
            mine = [p for p, (n, _k) in f.identity.items() if n == name]
            self.assertGreater(len(mine), 0, name)

    # chirps: queued events fire as bounded-lifetime pale pulses
    def test_chirp_channel(self):
        c = self.c
        f = self._field()
        f.queue_chirp(f.paths[("spoke", PEER_A[:8], "out")],
                      PEER_A[:8], 0)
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


class TagAndColourTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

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

    def test_folds(self):
        import curses
        c = self.c
        self.assertEqual(c._field_base_colour(196), curses.COLOR_RED)
        self.assertEqual(c._field_base_colour(238), curses.COLOR_BLUE)
        self.assertEqual(c._field_base_colour(None), -1)
        self.assertEqual(c._field_base_colour(2), 2)
        self.assertEqual(c._field_base_colour(214), curses.COLOR_YELLOW)
        self.assertEqual(c._field_base_colour(51), curses.COLOR_CYAN)


class EntryPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_entry_points_and_version(self):
        self.assertTrue(callable(self.c.screensaver))
        self.assertTrue(hasattr(self.c, "_FieldView"))
        self.assertEqual(self.c.CONSOLE_VERSION, "3.32")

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


class GlyphCoverageTests(unittest.TestCase):
    """SUPERSEDE (2026-12-30): every non-ASCII glyph the console can
    emit must be covered by Uni2-Fixed16 (the tty1 font). The covered
    set below is the audit result: PSF1 mode=3, 512 glyphs, unicode
    table parsed from /usr/share/consolefonts/Uni2-Fixed16.psf.gz on
    seeker7 — 791 covered codepoints; the 11 non-ASCII glyphs in
    node_console.py string literals all verified present. The
    half-blocks U+2580/U+2584 failed the audit and were replaced
    with U+2588."""

    COVERED_NON_ASCII = frozenset(
        "§°±·×ρ—↑↓≠≥█")

    def test_console_version_is_329(self):
        self.assertEqual(_load_console().CONSOLE_VERSION, "3.32")

    def test_emitted_glyphs_within_uni2_fixed16(self):
        import ast
        tree = ast.parse(CONSOLE_PATH.read_text(encoding="utf-8"))
        emitted = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                emitted.update(ch for ch in node.value if ord(ch) > 127)
        self.assertTrue(emitted, "audit expects a non-empty glyph set")
        self.assertLessEqual(emitted, self.COVERED_NON_ASCII)