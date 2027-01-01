"""Hermetic unit tests for freetalon.screening.lane_thermal_guard (QUEUE P)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.screening.lane_thermal_guard import (
    LaneNodeSpec,
    LaneRoster,
    LaneThermalAction,
    LaneThermalGuard,
    LaneThermalPolicy,
    NodeThermalReading,
    load_lane_roster,
    main as cli_main,
    parse_lane_roster,
    readings_from_telemetry,
    select_lane_nodes,
)


class LaneRosterAndPrecheckTest(unittest.TestCase):
    def test_parse_roster_and_role_partitioning(self):
        roster = parse_lane_roster(
            {
                "default_policy": {"preflight_max_c": 70.0, "shed_c": 90.0},
                "nodes": [
                    {"node_id": "seeker7", "role": "fast", "endpoint": "http://10.50.0.1:11434"},
                    {"node_id": "8abf", "role": "background", "policy": {"preflight_max_c": 65.0}},
                    {"node_id": "9e06", "role": "background"},
                ],
            }
        )
        self.assertEqual([n.node_id for n in roster.fast_nodes()], ["seeker7"])
        self.assertEqual([n.node_id for n in roster.background_nodes()], ["8abf", "9e06"])
        self.assertEqual(roster.policy_for(roster.nodes[1]).preflight_max_c, 65.0)
        self.assertEqual(roster.policy_for(roster.nodes[2]).preflight_max_c, 70.0)

    def test_precheck_filters_hot_draining_disabled_and_stale_nodes(self):
        now = 1_700_000_000.0
        roster = LaneRoster(
            nodes=(
                LaneNodeSpec("seeker7", role="fast"),
                LaneNodeSpec("8abf", role="background"),
                LaneNodeSpec("9e06", role="background"),
                LaneNodeSpec("cdb1", role="background"),
                LaneNodeSpec("792b", role="background", enabled=False),
                LaneNodeSpec("9c2c", role="background"),
            ),
            default_policy=LaneThermalPolicy(preflight_max_c=70.0, telemetry_max_age_s=60.0),
        )
        readings = readings_from_telemetry(
            {
                "seeker7": {"temp_c": 52.0, "observed_at": now - 5},
                "8abf": {"temp_c": 74.5, "observed_at": now - 5},
                "9e06": {"temp_c": 58.0, "observed_at": now - 10},
                "cdb1": {"temp_c": 49.0, "observed_at": now - 10},
                "9c2c": {"temp_c": 45.0, "observed_at": now - 180},
            }
        )
        readings["9e06"] = NodeThermalReading("9e06", 58.0, now - 10, draining=True)

        decision = select_lane_nodes(roster, readings=readings, max_fast=1, now=now)
        self.assertEqual(decision.fast_selected, ("seeker7",))
        self.assertEqual(decision.background_selected, ("cdb1",))
        self.assertEqual(decision.selected, ("seeker7", "cdb1"))
        self.assertIn("over_preflight", decision.refused["8abf"])
        self.assertEqual(decision.refused["9e06"], "draining")
        self.assertEqual(decision.refused["792b"], "disabled")
        self.assertIn("stale_telemetry", decision.refused["9c2c"])


class LaneThermalGuardStateMachineTest(unittest.TestCase):
    def test_pause_hysteresis_resume_and_sustained_shed_at_92c(self):
        policy = LaneThermalPolicy(
            pause_c=85.0, resume_c=78.0, shed_c=90.0, shed_samples=3
        )
        guard = LaneThermalGuard("8abf", policy=policy)
        now = 1_700_000_000.0

        # Normal -> PAUSE at 85C -> stays paused at 80C -> RESUME at 77C.
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 72.0, now), now=now),
            LaneThermalAction.NONE,
        )
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 86.0, now), now=now),
            LaneThermalAction.PAUSE,
        )
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 80.0, now), now=now),
            LaneThermalAction.NONE,
        )
        self.assertTrue(guard.paused)
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 77.5, now), now=now),
            LaneThermalAction.RESUME,
        )
        self.assertFalse(guard.paused)

        # Sustained >=90C (the 8abf 92C pricing-run peak) triggers SHED on sample 3.
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 91.0, now), now=now),
            LaneThermalAction.PAUSE,
        )
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 92.0, now), now=now),
            LaneThermalAction.NONE,
        )
        self.assertEqual(
            guard.feed(NodeThermalReading("8abf", 92.0, now), now=now),
            LaneThermalAction.SHED,
        )
        frag = guard.run_record_fragment()
        self.assertEqual(frag["node_id"], "8abf")
        self.assertEqual(frag["peak_c"], 92.0)
        self.assertEqual(frag["pause_cycles"], 2)
        self.assertTrue(frag["shed_triggered"])

    def test_sensor_loss_after_consecutive_blind_or_stale_samples(self):
        policy = LaneThermalPolicy(blind_samples=3, telemetry_max_age_s=30.0)
        guard = LaneThermalGuard("9c2c", policy=policy)
        now = 1_700_000_000.0

        self.assertEqual(guard.feed(None, now=now), LaneThermalAction.NONE)
        self.assertEqual(
            guard.feed(NodeThermalReading("9c2c", None, now), now=now),
            LaneThermalAction.NONE,
        )
        self.assertEqual(
            guard.feed(NodeThermalReading("9c2c", 50.0, now - 90), now=now),
            LaneThermalAction.SENSOR_LOSS,
        )


class LaneThermalGuardCliTest(unittest.TestCase):
    def test_cli_exit_codes_and_output(self):
        now = 1_700_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster_path = root / "roster.json"
            tel_ok = root / "tel_ok.json"
            tel_hot = root / "tel_hot.json"

            roster_path.write_text(
                json.dumps(
                    {
                        "nodes": [
                            {"node_id": "8abf", "role": "background"},
                            {"node_id": "9e06", "role": "background"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            tel_ok.write_text(
                json.dumps(
                    {
                        "8abf": {"temp_c": 61.0, "observed_at": now},
                        "9e06": {"temp_c": 54.0, "observed_at": now},
                    }
                ),
                encoding="utf-8",
            )
            tel_hot.write_text(
                json.dumps(
                    {
                        "8abf": {"temp_c": 88.0, "observed_at": now},
                        "9e06": {"temp_c": 75.0, "observed_at": now},
                    }
                ),
                encoding="utf-8",
            )

            # Verify load_lane_roster helper too.
            loaded = load_lane_roster(roster_path)
            self.assertEqual(len(loaded.nodes), 2)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--roster", str(roster_path),
                        "--telemetry", str(tel_ok),
                        "--now", str(now),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            # Coolest-first ordering: 9e06 (54C) before 8abf (61C).
            self.assertEqual(payload["background_selected"], ["9e06", "8abf"])

            buf_hot = io.StringIO()
            with redirect_stdout(buf_hot):
                rc_hot = cli_main(
                    [
                        "--roster", str(roster_path),
                        "--telemetry", str(tel_hot),
                        "--now", str(now),
                        "--format", "markdown",
                    ]
                )
            self.assertEqual(rc_hot, 1)
            self.assertIn("over_preflight", buf_hot.getvalue())


if __name__ == "__main__":
    unittest.main()
