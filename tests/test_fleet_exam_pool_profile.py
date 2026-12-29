"""QUEUE V Slice E E4: exam payload pool-paced profile wiring."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fleet_exam_toolloop as exam
from freetalon.orchestrator.fleet_jobs import FleetJobsError

BASE = "http://10.50.0.1:8801/pool"


class ExamPoolProfileTests(unittest.TestCase):
    def test_no_declaration_keeps_900_default(self):
        s = exam.build_pool_settings(BASE, "bms2-s22", None, environ={})
        self.assertEqual(s.timeout_seconds, 900.0)

    def test_declared_concurrency_prices_timeout(self):
        env = {"FREETALON_POOL_CONCURRENCY": "4"}
        s = exam.build_pool_settings(BASE, "bms2-s22", None, environ=env)
        self.assertEqual(s.timeout_seconds, 3600.0)
        env2 = {"FREETALON_POOL_CONCURRENCY": "2"}
        s2 = exam.build_pool_settings(BASE, "bms2-s22", None, environ=env2)
        self.assertEqual(s2.timeout_seconds, 1800.0)

    def test_explicit_timeout_env_wins_over_profile(self):
        env = {"FREETALON_POOL_CONCURRENCY": "4",
               "FREETALON_LLM_TIMEOUT_SECONDS": "5000"}
        s = exam.build_pool_settings(BASE, "bms2-s22", None, environ=env)
        self.assertEqual(s.timeout_seconds, 5000.0)

    def test_oversubscribed_declaration_refused_by_name(self):
        env = {"FREETALON_POOL_CONCURRENCY": "5"}
        with self.assertRaises(FleetJobsError) as cm:
            exam.build_pool_settings(BASE, "bms2-s22", None, environ=env)
        self.assertIn("POOL-CONCURRENCY-REFUSED", str(cm.exception))
        env_bad = {"FREETALON_POOL_CONCURRENCY": "four"}
        with self.assertRaises(FleetJobsError):
            exam.build_pool_settings(BASE, "bms2-s22", None, environ=env_bad)

    def test_per_turn_cap_applied_only_when_declared(self):
        plain = exam._pool_toolloop_config(environ={})
        self.assertEqual(plain.num_predict, 4096)
        capped = exam._pool_toolloop_config(
            environ={"FREETALON_POOL_CONCURRENCY": "4"})
        self.assertEqual(capped.num_predict, 2048)
        self.assertEqual(capped.num_ctx, 131072)


if __name__ == "__main__":
    unittest.main()
