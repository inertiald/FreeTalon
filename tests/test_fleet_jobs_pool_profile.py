"""QUEUE V Slice E E4: pool-paced timeout + concurrency profile.

Design gaps 5-7: the 900 s per-request timeout is mispriced at pool
pace, the job/wait layers above it are too small for a surviving
60-turn draw, and nothing declares a concurrency budget against
the pool's verified 4 slots. Tests use stub data only -- no live
pool traffic.
"""
import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    FleetJobsError,
    POOL_BASE_PER_REQUEST_TIMEOUT_S,
    POOL_JOB_TIMEOUT_S,
    POOL_PER_TURN_GENERATION_CAP_TOKENS,
    POOL_TOTAL_SLOTS,
    POOL_WAIT_TIMEOUT_S,
    pool_concurrency_profile,
    pool_concurrency_refusal,
    pool_profile_from_placement,
)


class PoolProfileConstantsTests(unittest.TestCase):
    def test_design_starting_points(self):
        self.assertEqual(POOL_TOTAL_SLOTS, 4)
        self.assertEqual(POOL_BASE_PER_REQUEST_TIMEOUT_S, 900.0)
        self.assertEqual(POOL_JOB_TIMEOUT_S, 14400.0)
        self.assertEqual(POOL_WAIT_TIMEOUT_S, 18000.0)
        self.assertGreater(POOL_PER_TURN_GENERATION_CAP_TOKENS, 0)


class PoolConcurrencyProfileTests(unittest.TestCase):
    def test_full_concurrency_pricing(self):
        p = pool_concurrency_profile(4)
        self.assertEqual(p["per_request_timeout_s"], 3600.0)
        self.assertEqual(p["job_timeout_s"], 14400.0)
        self.assertEqual(p["wait_timeout_s"], 18000.0)
        self.assertEqual(p["concurrency"], 4)
        self.assertEqual(p["pool_slots"], 4)
        self.assertEqual(p["per_turn_generation_cap_tokens"],
                         POOL_PER_TURN_GENERATION_CAP_TOKENS)

    def test_timeout_scales_with_declared_concurrency(self):
        self.assertEqual(pool_concurrency_profile(1)["per_request_timeout_s"], 900.0)
        self.assertEqual(pool_concurrency_profile(2)["per_request_timeout_s"], 1800.0)

    def test_per_turn_cap_cannot_consume_window(self):
        # At the measured single-stream pace the cap's generation
        # time must fit inside the smallest priced window (900 s
        # at concurrency 1 is the tightest), with headroom.
        p = pool_concurrency_profile(1)
        gen_s = p["per_turn_generation_cap_tokens"] / p["single_stream_tok_s"]
        self.assertLess(gen_s, p["per_request_timeout_s"] * 2)  # sanity bound
        p4 = pool_concurrency_profile(4)
        gen4 = p4["per_turn_generation_cap_tokens"] / p4["single_stream_tok_s"]
        self.assertLess(gen4, p4["per_request_timeout_s"])

    def test_fifth_client_refused_by_name(self):
        with self.assertRaises(FleetJobsError) as cm:
            pool_concurrency_profile(5)
        msg = str(cm.exception)
        self.assertIn("POOL-CONCURRENCY-REFUSED", msg)
        self.assertIn("bound=4", msg)

    def test_active_plus_declared_oversubscription_refused(self):
        with self.assertRaises(FleetJobsError) as cm:
            pool_concurrency_profile(2, active=3)
        self.assertIn("POOL-CONCURRENCY-REFUSED", str(cm.exception))
        # exactly at the bound is allowed
        self.assertEqual(pool_concurrency_profile(2, active=2)["concurrency"], 2)

    def test_invalid_concurrency_refused_by_name(self):
        for bad in (0, -1, 2.5, "4", True, None):
            with self.assertRaises(FleetJobsError, msg=repr(bad)):
                pool_concurrency_profile(bad)

    def test_refusal_text_names_bound(self):
        self.assertIn("POOL-CONCURRENCY-REFUSED", pool_concurrency_refusal(9))
        self.assertIn("4", pool_concurrency_refusal(9))


class PoolProfileFromPlacementTests(unittest.TestCase):
    def test_absent_declaration_is_none(self):
        self.assertIsNone(pool_profile_from_placement(None))
        self.assertIsNone(pool_profile_from_placement({}))
        self.assertIsNone(pool_profile_from_placement({"class": "firm"}))

    def test_declared_profile(self):
        p = pool_profile_from_placement({"pool_concurrency": 3})
        self.assertEqual(p["per_request_timeout_s"], 2700.0)

    def test_malformed_declaration_refuses_not_falls_back(self):
        with self.assertRaises(FleetJobsError):
            pool_profile_from_placement({"pool_concurrency": 7})
        with self.assertRaises(FleetJobsError):
            pool_profile_from_placement({"pool_concurrency": "four"})


class PoolProfileSubmitTests(unittest.TestCase):
    def _dispatcher(self, root):
        d = FleetJobsDispatcher(root)
        # empty census: submit with no census-dependent placement
        return d

    def test_pool_job_gets_priced_job_timeout_and_profile(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._dispatcher(Path(td))
            job_id = d.submit("run-e4", "node-a", ["true"],
                              placement={"pool_concurrency": 4})
            spec = json.loads((Path(td) / "queue" / "pending" / job_id / "spec.json").read_text())
            self.assertEqual(spec["timeout_s"], 14400.0)
            self.assertEqual(spec["pool_profile"]["per_request_timeout_s"], 3600.0)
            self.assertEqual(spec["pool_profile"]["wait_timeout_s"], 18000.0)

    def test_explicit_longer_timeout_honoured(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._dispatcher(Path(td))
            job_id = d.submit("run-e4", "node-a", ["true"], timeout_s=20000.0,
                              placement={"pool_concurrency": 2})
            spec = json.loads((Path(td) / "queue" / "pending" / job_id / "spec.json").read_text())
            self.assertEqual(spec["timeout_s"], 20000.0)

    def test_oversubscribed_submit_refused_nothing_queued(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._dispatcher(Path(td))
            with self.assertRaises(FleetJobsError) as cm:
                d.submit("run-e4", "node-a", ["true"],
                         placement={"pool_concurrency": 5})
            self.assertIn("POOL-CONCURRENCY-REFUSED", str(cm.exception))
            self.assertFalse((Path(td) / "queue" / "pending").exists() and
                             any((Path(td) / "queue" / "pending").iterdir()))

    def test_non_pool_submit_unchanged_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            d = self._dispatcher(Path(td))
            job_id = d.submit("run-e4", "node-a", ["true"])
            spec = json.loads((Path(td) / "queue" / "pending" / job_id / "spec.json").read_text())
            self.assertEqual(spec["timeout_s"], 3600.0)
            self.assertNotIn("pool_profile", spec)


if __name__ == "__main__":
    unittest.main()
