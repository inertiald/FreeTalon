"""Node console field view tests (console 3.25).

The field view is the [5] screensaver that replaced the derived
forms view (3.24), which replaced the creature view (3.23): no
pictures of nodes, no HP. Identity is morphology, signal is a
Life layer seeded only by measured bands, degradation is by word
age into steady red. The renderer core is the QUEUE T slice-1
prototype ported into the console; these tests carry the
prototype's selftest assertions plus the console-side contracts
(entry points, version, colour folding for TERM=linux).

The console is a standalone script, loaded here by path with its
sandbox env pointed at a temp tree — the same trick the other
console tests use.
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


class BandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_net_band_edges(self):
        c = self.c
        self.assertEqual(c._field_net_band(0.5), 0)
        self.assertEqual(c._field_net_band(1.0), 1)
        self.assertEqual(c._field_net_band(3.9), 2)
        self.assertEqual(c._field_net_band(1024.0), 11)

    def test_impact_scale_leap_vs_nudge(self):
        c = self.c
        self.assertEqual(c._field_net_events_per_s(0.5), 0.0)
        leap = c._field_net_events_per_s(600.0) \
            - c._field_net_events_per_s(5.0)
        nudge = c._field_net_events_per_s(1000.0) \
            - c._field_net_events_per_s(700.0)
        self.assertGreater(leap, 2.0)
        self.assertLess(nudge, 0.25)

    def test_disk_band_zero_is_silent(self):
        c = self.c
        self.assertEqual(c._field_disk_band(0.49), 0)
        self.assertEqual(c._field_disk_events_per_s(0.49), 0.0)
        self.assertGreater(c._field_disk_band(8.0), 0)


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


class FieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _field(self, doc, local):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            doc, now - 3, local, "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        return f

    def test_zero_band_silence(self):
        now = time.time()
        quiet = {"nodes": _doc(now)["nodes"], "telemetry": {},
                 "links": []}
        f = self._field(quiet, _local(
            {"net_in": 0, "net_out": 0, "disk_r": 0, "disk_w": 0}))
        f.nodes["9c2c"]["raw"]["load1"] = 0.0
        for _ in range(80):
            f.seed_from_bands(0.125)
            f.step_life()
        self.assertEqual(dict(f.births), {})
        self.assertEqual(len(f.signal), 0)

    def test_loaded_field_births_and_stale_freeze(self):
        now = time.time()
        f = self._field(_doc(now, stale=True), _local())
        for _ in range(80):
            f.seed_from_bands(0.125)
            f.step_life()
        self.assertGreater(f.births.get("9c00", 0), 0)
        self.assertGreater(f.births.get("9c2c", 0), 0)
        self.assertEqual(f.births.get("9c42", 0), 0)
        self.assertGreater(len(f.signal), 0)

    def test_deterministic_replay(self):
        now = time.time()
        a = self._field(_doc(now), _local())
        b = self._field(_doc(now), _local())
        for _ in range(40):
            a.seed_from_bands(0.125)
            a.step_life()
            b.seed_from_bands(0.125)
            b.step_life()
        self.assertEqual(a.signal, b.signal)
        self.assertEqual(dict(a.births), dict(b.births))

    def test_switch_comb_has_48_teeth(self):
        now = time.time()
        f = self._field(_doc(now), _local())
        teeth = [p for p, (n, k) in f.identity.items()
                 if n == "switch" and k == "tooth"]
        self.assertEqual(len(teeth), 48)

    def test_morphology_gpu_heart_and_notch(self):
        c = self.c
        gpu = c._field_morphology(
            {"name": "9c42", "cores": 16, "ram_gib": 32.0,
             "ident": dict(cls="gpu-host", vendor="intel", gpu_gib=4)})
        self.assertIn("thermal", set(gpu.values()))
        notch = c._field_morphology(
            {"name": "ccb0", "cores": 8, "ram_gib": 16.0,
             "ident": dict(cls="compute", vendor="intel", gpu_gib=0,
                           empty_socket=True)})
        self.assertIn("notch", set(notch.values()))


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def _render_text(self, tags=True):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now), now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        cells, tag_list = f.render_grid(now, tags=tags,
                                        self_name="9c2c")
        rows = c._field_cells_to_rows(cells, tag_list, f.w, f.h)
        return "\n".join("".join(ch for ch, _, _ in row)
                         for row in rows), f, nodes

    def test_this_node_tag(self):
        text, _, _ = self._render_text(tags=True)
        self.assertIn("THIS NODE · 9c2c", text)
        bare, _, _ = self._render_text(tags=False)
        self.assertNotIn("THIS NODE", bare)

    def test_stale_node_is_steady_red(self):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now, stale=True), now - 3, _local(), "9c2c", now)
        f = c._Field(208, 106)
        f.layout(nodes, links)
        self.assertEqual(f.node_colour("9c42", "core", now), 196)

    def test_overlay_carries_numbers_and_honesty(self):
        c = self.c
        now = time.time()
        nodes, links = c._field_build_nodes(
            _doc(now), now - 3, _local(), "9c2c", now)
        lines = c._field_overlay_lines(nodes, links, "9c2c")
        joined = "\n".join(lines)
        self.assertIn("9c2c", joined)
        self.assertIn("src=live-proc", joined)
        self.assertIn("port unmeasured", joined)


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
        self.assertIn(c._field_base_colour(39),
                      (curses.COLOR_CYAN, curses.COLOR_BLUE,
                       curses.COLOR_GREEN))


class EntryPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _load_console()

    def test_entry_points_and_version(self):
        self.assertTrue(callable(self.c.screensaver))
        self.assertTrue(hasattr(self.c, "_FieldView"))
        self.assertEqual(self.c.CONSOLE_VERSION, "3.25")

    def test_forms_are_gone(self):
        self.assertFalse(hasattr(self.c, "_DerivedView"))
        self.assertFalse(hasattr(self.c, "_form_spec"))
        self.assertFalse(hasattr(self.c, "_creature_hp"))
        self.assertFalse(hasattr(self.c, "_board_entries"))


if __name__ == "__main__":
    unittest.main()
