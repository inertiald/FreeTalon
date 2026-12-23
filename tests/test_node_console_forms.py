"""Node console derived fleet view tests (console 3.24).

The derived view is the [5] screensaver that replaced the
creature view Pat corrected on 2026-12-22: the animals were an
analogy, not art direction — each machine's FORM is grown from
its measured properties and identity seed (organic, membrane,
fractal, nearly live, true, derived). The console is a
standalone script, loaded here by path with its sandbox env
pointed at a temp tree — the same trick the metrics tests use.

Covered: the form derivation (same properties + seed -> same
form; scale from RAM, lobes from cores, hue from link, facts
worn structurally), the age->colour ramp (QUEUE N legibility),
the HP formula (unchanged from the creature build), the board
merge with provenance (solid vs silhouette; doc trust decay,
QUEUE N D3), arrival pulses, the self-marker, and the rendered
grid carrying the labels, the hub and the DAC tag.
"""

from __future__ import annotations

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
    tmp = Path(tempfile.mkdtemp(prefix="form-test-"))
    os.environ["FREETALON_ETC"] = str(tmp / "etc")
    os.environ["FREETALON_VAR"] = str(tmp / "var")
    spec = importlib.util.spec_from_file_location(
        "node_console_forms", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BASE = {"cores": 12, "ram_gib": 31.0, "discrete_gpu": False,
        "fastest_link_mbps": 1000, "dac_linked": False,
        "disk_count": 1}


class DerivationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def form(self, seed="freetalon-x", **props):
        p = dict(BASE)
        p.update(props)
        return self.c._form_spec(p, seed)

    def test_same_properties_same_seed_same_form(self):
        self.assertEqual(self.form(), self.form())
        self.assertEqual(self.form(seed="freetalon-9c2c"),
                         self.form(seed="freetalon-9c2c"))

    def test_seed_floats_are_process_independent(self):
        a = self.c._seed_floats("freetalon-9c2c", 8)
        b = self.c._seed_floats("freetalon-9c2c", 8)
        self.assertEqual(a, b)
        self.assertTrue(all(0.0 <= v < 1.0 for v in a))
        self.assertNotEqual(a, self.c._seed_floats("freetalon-9c00", 8))

    def test_different_machines_make_different_shapes(self):
        a = self.form(seed="freetalon-9c2c")
        b = self.form(seed="freetalon-9c00")
        self.assertNotEqual(a["harmonics"], b["harmonics"])
        self.assertNotEqual(self.c._form_outline(a),
                            self.c._form_outline(b))

    def test_scale_from_ram(self):
        radii = [self.form(ram_gib=r)["radius"]
                 for r in (8.0, 31.0, 62.5, 128.0)]
        self.assertEqual(radii, sorted(radii))
        self.assertEqual(self.form(ram_gib=62.5)["size"], "large")
        self.assertEqual(self.form(ram_gib=31.0)["size"], "medium")
        self.assertEqual(self.form(ram_gib=8.0)["size"], "small")

    def test_lobes_from_cores(self):
        self.assertEqual(len(self.form(cores=16)["harmonics"]), 3)
        self.assertEqual(len(self.form(cores=12)["harmonics"]), 2)
        self.assertEqual(len(self.form(cores=4)["harmonics"]), 1)

    def test_hue_from_link(self):
        self.assertEqual(self.form(fastest_link_mbps=100000)["hue"],
                         "gold")
        self.assertEqual(self.form(fastest_link_mbps=10000)["hue"],
                         "cyan")
        self.assertEqual(self.form(fastest_link_mbps=1000)["hue"],
                         "green")
        self.assertEqual(self.form(fastest_link_mbps=100)["hue"],
                         "steel")

    def test_facts_worn_structurally(self):
        self.assertTrue(self.form(discrete_gpu=True)["facet"])
        self.assertFalse(self.form()["facet"])
        self.assertTrue(self.form(dac_linked=True)["band"])
        self.assertFalse(self.form()["band"])
        self.assertTrue(self.form(disk_count=2)["echo"])
        self.assertFalse(self.form()["echo"])

    def test_outline_is_a_closed_bounded_curve(self):
        pts = self.c._form_outline(self.form(ram_gib=62.5))
        self.assertGreater(len(pts), 30)
        self.assertTrue(all(abs(x) <= 8 and abs(y) <= 5
                            for x, y in pts))

    def test_cells_carry_the_facts(self):
        plain = self.c._form_cells(self.form())
        self.assertTrue(all(cls in ("rim", "fill", "tex")
                            for cls in plain.values()))
        banded = self.c._form_cells(self.form(dac_linked=True))
        self.assertIn("band", set(banded.values()))
        faceted = self.c._form_cells(self.form(discrete_gpu=True))
        self.assertIn("facet", set(faceted.values()))


class AgeToneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def tone(self, age, stage="fresh", hue="gold"):
        return self.c._age_tone(hue, age, stage)

    def test_fresh_word_keeps_the_hue(self):
        self.assertEqual(self.tone(0.0), "gold")
        self.assertEqual(self.tone(20.0), "gold")
        self.assertEqual(self.tone(None), "gold")

    def test_age_warms_continuously(self):
        self.assertEqual(self.tone(21.0), "amber")
        self.assertEqual(self.tone(90.0), "amber")
        self.assertEqual(self.tone(91.0), "ember")
        self.assertEqual(self.tone(300.0), "ember")

    def test_silence_is_full_red(self):
        self.assertEqual(self.tone(301.0, stage="stale"), "dead")
        self.assertEqual(self.tone(5.0, stage="silent"), "dead")
        self.assertEqual(self.tone(None, stage="silent"), "dead")


class HitPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def hp(self, stage="fresh", temp=None, ratio=None, ram=None,
           disk=None):
        return self.c._creature_hp(stage, temp, ratio, ram, disk)

    def test_healthy_node_is_100(self):
        self.assertEqual(self.hp(temp=41.0, ratio=0.03, ram=21,
                                 disk=4), 100)

    def test_unknown_signals_deduct_nothing(self):
        self.assertEqual(self.hp(), 100)

    def test_stage_costs_ordered(self):
        costs = [100 - self.hp(stage=s) for s in
                 ("fresh", "stale", "partitioned", "silent")]
        self.assertEqual(costs, sorted(costs))
        self.assertEqual(self.hp(stage="silent"), 30)

    def test_heat_is_priced(self):
        self.assertEqual(self.hp(temp=65.0), 95)
        self.assertEqual(self.hp(temp=80.0), 75)
        self.assertEqual(self.hp(temp=88.0), 60)


def _fixture(c, doc_age_s=0.0):
    now = time.time()
    nodes = {
        "freetalon-9c00": {"ip": "10.50.0.53", "cores": 16,
                           "ram_mib": 31719},
        "freetalon-9c2c": {"ip": "10.50.0.112", "cores": 12,
                           "ram_mib": 64005},
        "freetalon-9c42": {"ip": "10.50.0.120", "cores": 16,
                           "ram_mib": 31719},
        "freetalon-792b": {"ip": "10.50.0.194", "cores": 12,
                           "ram_mib": 31867},
        "freetalon-cdb1": {"ip": "10.50.0.52", "cores": 16,
                           "ram_mib": 31677},
    }
    doc = {"nodes": nodes,
           "telemetry": {"freetalon-9c42": {"gpu_pct": 0,
                                            "age_s": 4.0}},
           "links": [
               {"a": "freetalon-9c00", "b": "seeker7",
                "kind": "dac-100g", "mbps": 100000},
               {"a": "freetalon-9c2c", "b": "seeker7",
                "kind": "dac-100g", "mbps": 100000}],
           "hub": {"name": "seeker7", "ip": "10.50.0.1"},
           "_fetched_at": now - doc_age_s}
    m = lambda cpu, ram, tmp: {"cpu_load": cpu, "ram_pct": ram,
                               "disk_pct": 4, "net_bps": 800.0,
                               "temp_c": tmp, "uptime_s": 9000}
    view = [
        {"machine_id": "1d14e3f2a6b447bbaa6b84f4cecf1183",
         "id_prefix": "1d14e3f2", "hostname": "freetalon-9c00",
         "stage": "fresh", "direct_age_s": 3.0, "best_age_s": 3.0,
         "via": [], "second_hand": False,
         "metrics": m(0.42, 21, 38.0), "console_version": "3.24",
         "seq": 7},
        {"machine_id": "69c7c08ee7a444b1beaf6c993ae4d33f",
         "id_prefix": "69c7c08e", "hostname": "freetalon-9c42",
         "stage": "fresh", "direct_age_s": 5.0, "best_age_s": 5.0,
         "via": [], "second_hand": False,
         "metrics": m(0.06, 18, 40.0), "console_version": "3.24",
         "seq": 7},
        {"machine_id": "40bfb514d951465b9e0a1de64db387d6",
         "id_prefix": "40bfb514", "hostname": "freetalon-792b",
         "stage": "fresh", "direct_age_s": 2.0, "best_age_s": 2.0,
         "via": [], "second_hand": False,
         "metrics": m(3.8, 30, 88.0), "console_version": "3.24",
         "seq": 7},
        {"machine_id": "9e3db7fa11114444aa6b84f4cecf1183",
         "id_prefix": "9e3db7fa", "hostname": "freetalon-306e",
         "stage": "fresh", "direct_age_s": 4.0, "best_age_s": 4.0,
         "via": [], "second_hand": False,
         "metrics": m(0.16, 8, 37.0), "console_version": "3.24",
         "seq": 7},
        {"machine_id": None, "id_prefix": "025d9a9e",
         "hostname": None, "stage": "partitioned",
         "direct_age_s": None, "best_age_s": 55.0,
         "via": ["1d14e3f2a6b447bbaa6b84f4cecf1183"],
         "second_hand": True, "metrics": None,
         "console_version": None, "seq": None},
    ]
    self_snap = {"name": "freetalon-9c2c",
                 "machine_id": "69c7c08ee7a444b1beaf6c993ae4d33f",
                 "props": {"cores": 12, "ram_gib": 62.5,
                           "discrete_gpu": False,
                           "nic_speed_mbps": 100000, "disk_count": 1},
                 "metrics": {"cpu_load": 0.4, "ram_pct": 21,
                             "disk_pct": 3, "net_bps": None,
                             "temp_c": 41.0},
                 "stage": "fresh",
                 "gossip": {"ok": True, "note": "gossip ok - 5 sent"}}
    return c._board_entries(now, doc, view, self_snap)


def _styles(grid):
    return {style for row in grid for _, style in row}


def _text(grid):
    return "\n".join("".join(ch for ch, _ in row) for row in grid)


class BoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()
        cls.board = _fixture(cls.c)
        cls.by_name = {e["name"]: e for e in cls.board["entries"]}

    def test_roster_complete(self):
        for name in ("freetalon-9c00", "freetalon-9c2c",
                     "freetalon-9c42", "freetalon-792b",
                     "freetalon-cdb1", "freetalon-306e"):
            self.assertIn(name, self.by_name)

    def test_fabric_component_leads_the_ring(self):
        names = [e["name"] for e in self.board["entries"]]
        self.assertEqual(names[:2],
                         ["freetalon-9c00", "freetalon-9c2c"])

    def test_self_flagged_solid_and_gold(self):
        e = self.by_name["freetalon-9c2c"]
        self.assertTrue(e["is_self"])
        self.assertTrue(e["solid"])
        self.assertEqual(e["form"]["hue"], "gold")
        self.assertEqual(e["form"]["size"], "large")

    def test_dac_nodes_wear_the_band(self):
        for name in ("freetalon-9c00", "freetalon-9c2c"):
            form = self.by_name[name]["form"]
            self.assertTrue(form["band"])
            self.assertEqual(form["hue"], "gold")

    def test_gpu_node_wears_facets(self):
        self.assertTrue(self.by_name["freetalon-9c42"]["form"]["facet"])

    def test_hot_node_loses_hp(self):
        self.assertEqual(self.by_name["freetalon-792b"]["hp"], 60)

    def test_census_peer_is_solid_gossip_only_peer_is_silhouette(self):
        self.assertTrue(self.by_name["freetalon-9c00"]["solid"])
        self.assertFalse(self.by_name["freetalon-306e"]["solid"])

    def test_census_only_node_is_silent_without_metrics(self):
        e = self.by_name["freetalon-cdb1"]
        self.assertEqual(e["stage"], "silent")
        self.assertIsNone(e["metrics"])
        self.assertTrue(e["solid"])
        self.assertEqual(e["hp"], 30)

    def test_second_hand_word_has_no_metrics(self):
        second = [e for e in self.board["entries"] if e["via"]]
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["via"], "9c00")
        self.assertIsNone(second[0]["metrics"])
        self.assertFalse(second[0]["solid"])
        self.assertIsNone(second[0]["pulse_age_s"])

    def test_direct_peer_carries_its_arrival_age(self):
        self.assertEqual(
            self.by_name["freetalon-9c00"]["pulse_age_s"], 3.0)

    def test_render_carries_the_board(self):
        grid = self.c._render_board(self.board, 50, 200, 3.7)
        text = _text(grid)
        for needle in ("SWITCH", "seeker7", "100G", "9c2c",
                       "SILENT", "HP", "heard via 9c00",
                       "THIS NODE"):
            self.assertIn(needle, text)

    def test_render_marks_self_with_a_plinth(self):
        grid = self.c._render_board(self.board, 50, 200, 3.7)
        self.assertIn("plinth", _styles(grid))

    def test_render_is_deterministic(self):
        g1 = self.c._render_board(self.board, 50, 200, 3.7)
        g2 = self.c._render_board(self.board, 50, 200, 3.7)
        self.assertEqual(g1, g2)

    def test_ring_positions_spread(self):
        pts = self.c._ring_positions(11, 50, 200)
        self.assertEqual(len(pts), 11)
        self.assertEqual(len(set(pts)), 11)


class DocDecayTests(unittest.TestCase):
    """QUEUE N D3: a dead or stale relay doc must show as a gap —
    forms decay to silhouettes and links stop drawing, instead of
    defaults being painted as facts."""

    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_stale_doc_decays(self):
        board = _fixture(self.c, doc_age_s=300.0)
        self.assertFalse(board["doc_live"])
        self.assertEqual(board["links"], [])
        by_name = {e["name"]: e for e in board["entries"]}
        # No census: the DAC node's band and gold are gone, and a
        # formerly solid peer is a silhouette now.
        self.assertFalse(by_name["freetalon-9c00"]["form"]["band"])
        self.assertFalse(by_name["freetalon-9c00"]["solid"])
        # Self still measures itself: solid, gold, large.
        self.assertTrue(by_name["freetalon-9c2c"]["solid"])

    def test_absent_doc_decays_the_same_way(self):
        now = time.time()
        board = _fixture(self.c)
        board2 = self.c._board_entries(now, None, [], {
            "name": "freetalon-9c2c", "machine_id": "69c7",
            "props": {"cores": 12, "ram_gib": 62.5,
                      "discrete_gpu": False,
                      "nic_speed_mbps": 100000, "disk_count": 1},
            "metrics": None, "stage": "fresh",
            "gossip": {"ok": True, "note": "gossip ok"}})
        self.assertFalse(board2["doc_live"])
        self.assertEqual(board2["links"], [])
        self.assertEqual(len(board2["entries"]), 1)


class PlugPullRenderTests(unittest.TestCase):
    """The acceptance probe, simulated: one peer's word stops and
    its form must warm through amber and ember into a red husk —
    legible within a stage change, steady colours only."""

    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _board_with_792b_age(self, age_s, stage):
        board = _fixture(self.c)
        for e in board["entries"]:
            if e["name"] == "freetalon-792b":
                e["age_s"] = age_s
                e["stage"] = stage
                e["pulse_age_s"] = None
        return board

    def test_warming_at_a_minute(self):
        grid = self.c._render_board(
            self._board_with_792b_age(45.0, "stale"), 50, 200, 3.7)
        self.assertIn("form:amber", _styles(grid))

    def test_deepening_at_five_minutes(self):
        grid = self.c._render_board(
            self._board_with_792b_age(200.0, "stale"), 50, 200, 3.7)
        self.assertIn("form:ember", _styles(grid))

    def test_silent_is_a_red_husk(self):
        grid = self.c._render_board(
            self._board_with_792b_age(400.0, "silent"), 50, 200, 3.7)
        styles = _styles(grid)
        self.assertIn("formdim:dead", styles)
        text = _text(grid)
        self.assertIn("SILENT", text)


class KeptMachineryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_checkin_stage_still_stages(self):
        c = self.c
        self.assertEqual(c._checkin_stage(1000.0, 990.0, 990.0, 300),
                         0)
        self.assertEqual(c._checkin_stage(1000.0, 400.0, 400.0, 300),
                         2)
        self.assertEqual(c._checkin_stage(5000.0, 400.0, 400.0, 300),
                         3)

    def test_screensaver_entry_points_exist(self):
        self.assertTrue(callable(self.c.screensaver))
        self.assertTrue(hasattr(self.c, "_DerivedView"))
        self.assertEqual(self.c.CONSOLE_VERSION, "3.24")

    def test_gossip_health_names_a_dead_service(self):
        health = self.c._gossip_health()
        self.assertFalse(health["ok"])
        self.assertIn("gossip", health["note"])


if __name__ == "__main__":
    unittest.main()
