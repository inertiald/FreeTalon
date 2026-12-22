"""Node console creature fleet view tests (console 3.23).

The creature view is the [5] screensaver that replaced the
formula portrait Pat rejected on 2026-12-21. The console is a
standalone script, loaded here by path with its sandbox env
pointed at a temp tree — the same trick the metrics tests use.

Covered: the creature derivation (same properties -> same
creature; different hardware -> visibly different kind/size), the
HP formula (real signals only, stage costs ordered, heat priced),
the board merge (roster + gossip + self; second-hand word marked,
never given metrics; census-only nodes drawn silent), the ring
layout's determinism, and the rendered grid carrying the labels,
the hub and the DAC tag.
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
    tmp = Path(tempfile.mkdtemp(prefix="creature-test-"))
    os.environ["FREETALON_ETC"] = str(tmp / "etc")
    os.environ["FREETALON_VAR"] = str(tmp / "var")
    spec = importlib.util.spec_from_file_location(
        "node_console_creatures", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DerivationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def spec(self, **props):
        return self.c._creature_spec(props)

    def test_same_properties_same_creature(self):
        props = {"cores": 16, "ram_gib": 31.0, "discrete_gpu": False,
                 "fastest_link_mbps": 1000, "dac_linked": False,
                 "disk_count": 1}
        self.assertEqual(self.spec(**props), self.spec(**props))

    def test_kind_map(self):
        self.assertEqual(self.spec(discrete_gpu=True)["kind"],
                         "dragon")
        self.assertEqual(self.spec(dac_linked=True)["kind"],
                         "turtle")
        self.assertEqual(self.spec(ram_gib=62.5)["kind"], "bear")
        self.assertEqual(self.spec(cores=16, ram_gib=31.0)["kind"],
                         "cat")
        self.assertEqual(self.spec(cores=12, ram_gib=31.0)["kind"],
                         "dog")
        self.assertEqual(self.spec(cores=8, ram_gib=15.0)["kind"],
                         "mouse")

    def test_kind_precedence_gpu_over_dac(self):
        s = self.spec(discrete_gpu=True, dac_linked=True)
        self.assertEqual(s["kind"], "dragon")
        self.assertTrue(s["crown"])
        self.assertTrue(s["saddle"])

    def test_size_from_ram(self):
        self.assertEqual(self.spec(ram_gib=62.5)["size"], "large")
        self.assertEqual(self.spec(ram_gib=31.0)["size"], "medium")
        self.assertEqual(self.spec(ram_gib=15.0)["size"], "small")

    def test_hue_from_link(self):
        self.assertEqual(
            self.spec(fastest_link_mbps=100000)["hue"], "gold")
        self.assertEqual(
            self.spec(fastest_link_mbps=10000)["hue"], "cyan")
        self.assertEqual(
            self.spec(fastest_link_mbps=1000)["hue"], "green")
        self.assertEqual(self.spec(fastest_link_mbps=0)["hue"],
                         "steel")

    def test_different_hardware_visibly_different(self):
        gpu_node = self.spec(discrete_gpu=True, cores=16,
                             ram_gib=31.0, fastest_link_mbps=1000)
        plain = self.spec(cores=16, ram_gib=31.0,
                          fastest_link_mbps=1000)
        self.assertNotEqual(gpu_node["kind"], plain["kind"])
        big = self.spec(cores=12, ram_gib=62.5)
        small = self.spec(cores=12, ram_gib=15.0)
        self.assertNotEqual(big["size"], small["size"])
        rows_big = self.c._sprite_rows(big)
        rows_small = self.c._sprite_rows(small)
        self.assertNotEqual(len(rows_big), len(rows_small))

    def test_sprites_well_formed(self):
        for kind in self.c._CREATURE_KINDS:
            for size in ("small", "medium", "large"):
                rows = self.c._sprite_rows(
                    {"kind": kind, "size": size})
                self.assertTrue(rows)
                for row in rows:
                    self.assertEqual(len(row), self.c._SPRITE_W,
                                     (kind, size, row))
                glyphs = "".join(rows).strip()
                self.assertTrue(glyphs, (kind, size))

    def test_sprite_size_ladder(self):
        base = {"kind": "cat"}
        small = self.c._sprite_rows(dict(base, size="small"))
        medium = self.c._sprite_rows(dict(base, size="medium"))
        large = self.c._sprite_rows(dict(base, size="large"))
        self.assertEqual(len(medium), len(small) + 1)
        self.assertEqual(len(large), len(medium) + 1)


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
        self.assertEqual(self.hp(temp=100.0), 60)

    def test_load_and_pressure(self):
        self.assertEqual(self.hp(ratio=2.0), 90)
        self.assertEqual(self.hp(ratio=9.0), 80)  # capped
        self.assertEqual(self.hp(ram=95), 90)
        self.assertEqual(self.hp(disk=99), 90)

    def test_hp_bar(self):
        self.assertEqual(self.c._hp_bar(100), "█" * 10)
        self.assertEqual(self.c._hp_bar(0), "░" * 10)
        self.assertEqual(len(self.c._hp_bar(37)), 10)


def _fixture(c):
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
           "_fetched_at": now}
    m = lambda cpu, ram, tmp: {"cpu_load": cpu, "ram_pct": ram,
                               "disk_pct": 4, "net_bps": 800.0,
                               "temp_c": tmp, "uptime_s": 9000}
    view = [
        {"machine_id": "1d14e3f2a6b447bbaa6b84f4cecf1183",
         "id_prefix": "1d14e3f2", "hostname": "freetalon-9c00",
         "stage": "fresh", "direct_age_s": 3.0, "best_age_s": 3.0,
         "via": [], "second_hand": False,
         "metrics": m(0.42, 21, 38.0), "console_version": "3.23",
         "seq": 7},
        {"machine_id": "69c7c08ee7a444b1beaf6c993ae4d33f",
         "id_prefix": "69c7c08e", "hostname": "freetalon-9c42",
         "stage": "fresh", "direct_age_s": 5.0, "best_age_s": 5.0,
         "via": [], "second_hand": False,
         "metrics": m(0.06, 18, 40.0), "console_version": "3.23",
         "seq": 7},
        {"machine_id": "40bfb514d951465b9e0a1de64db387d6",
         "id_prefix": "40bfb514", "hostname": "freetalon-792b",
         "stage": "fresh", "direct_age_s": 2.0, "best_age_s": 2.0,
         "via": [], "second_hand": False,
         "metrics": m(3.8, 30, 88.0), "console_version": "3.23",
         "seq": 7},
        {"machine_id": None, "id_prefix": "025d9a9e",
         "hostname": None, "stage": "partitioned",
         "direct_age_s": None, "best_age_s": 55.0,
         "via": ["1d14e3f2a6b447bbaa6b84f4cecf1183"],
         "second_hand": True, "metrics": None,
         "console_version": None, "seq": None},
    ]
    self_snap = {"name": "freetalon-9c2c",
                 "props": {"cores": 12, "ram_gib": 62.5,
                           "discrete_gpu": False,
                           "nic_speed_mbps": 100000, "disk_count": 1},
                 "metrics": {"cpu_load": 0.4, "ram_pct": 21,
                             "disk_pct": 3, "net_bps": None,
                             "temp_c": 41.0},
                 "stage": "fresh"}
    return c._board_entries(now, doc, view, self_snap)


class BoardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()
        cls.board = _fixture(cls.c)
        cls.by_name = {e["name"]: e for e in cls.board["entries"]}

    def test_roster_complete(self):
        for name in ("freetalon-9c00", "freetalon-9c2c",
                     "freetalon-9c42", "freetalon-792b",
                     "freetalon-cdb1"):
            self.assertIn(name, self.by_name)

    def test_fabric_component_leads_the_ring(self):
        names = [e["name"] for e in self.board["entries"]]
        self.assertEqual(names[:2],
                         ["freetalon-9c00", "freetalon-9c2c"])

    def test_self_flagged(self):
        self.assertTrue(self.by_name["freetalon-9c2c"]["is_self"])

    def test_dac_nodes_are_gold_turtles(self):
        for name in ("freetalon-9c00", "freetalon-9c2c"):
            spec = self.by_name[name]["spec"]
            self.assertEqual(spec["kind"], "turtle")
            self.assertEqual(spec["hue"], "gold")
            self.assertTrue(spec["saddle"])
        self.assertEqual(
            self.by_name["freetalon-9c2c"]["spec"]["size"], "large")

    def test_gpu_node_is_a_dragon(self):
        spec = self.by_name["freetalon-9c42"]["spec"]
        self.assertEqual(spec["kind"], "dragon")
        self.assertTrue(spec["crown"])

    def test_hot_node_loses_hp(self):
        self.assertEqual(self.by_name["freetalon-792b"]["hp"], 60)

    def test_census_only_node_is_silent_without_metrics(self):
        e = self.by_name["freetalon-cdb1"]
        self.assertEqual(e["stage"], "silent")
        self.assertIsNone(e["metrics"])
        self.assertEqual(e["hp"], 30)

    def test_second_hand_word_has_no_metrics(self):
        second = [e for e in self.board["entries"] if e["via"]]
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["via"], "9c00")
        self.assertIsNone(second[0]["metrics"])
        self.assertEqual(second[0]["stage"], "partitioned")

    def test_render_carries_the_board(self):
        grid = self.c._render_board(self.board, 50, 200, 3.7)
        text = "\n".join("".join(ch for ch, _ in row)
                         for row in grid)
        for needle in ("SWITCH", "seeker7", "100G", "9c2c",
                       "SILENT", "HP", "heard via 9c00"):
            self.assertIn(needle, text)

    def test_render_is_deterministic(self):
        g1 = self.c._render_board(self.board, 50, 200, 3.7)
        g2 = self.c._render_board(self.board, 50, 200, 3.7)
        self.assertEqual(g1, g2)

    def test_ring_positions_spread(self):
        pts = self.c._ring_positions(11, 50, 200)
        self.assertEqual(len(pts), 11)
        self.assertEqual(len(set(pts)), 11)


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
        self.assertTrue(hasattr(self.c, "_CreatureView"))
        self.assertEqual(self.c.CONSOLE_VERSION, "3.23")


if __name__ == "__main__":
    unittest.main()
