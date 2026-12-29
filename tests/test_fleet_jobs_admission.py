"""QUEUE V Slice A slice 3: runner admission arithmetic.

The fleet node runner is staged standalone and cannot import this
package, so it implements these rules inline; the functions here are
the contract the tests pin, the way spare_yield_due pins the runner's
spare-yield rule. Admission is by declared accounting plus
temperature (prior-art brief sections 3.2/3.4/3.6): slots are summed,
declared memory is summed against the node budget, live MemAvailable
only vetoes, temperature pauses with hysteresis, an unknown
temperature caps effective slots, and an old exclusive offer drains
the node so a trickle of small jobs cannot starve it.
"""

import unittest

from freetalon.orchestrator.fleet_jobs import (
    DRAIN_THRESHOLD_S,
    TEMP_HYSTERESIS_C,
    UNKNOWN_TEMP_SLOT_CAP,
    admission_fits,
    drain_due,
    effective_slots,
    resolve_offer_resources,
    temp_pause_update,
)


def offer(cpu=None, mem=None, submitted_at=None, job_id="j"):
    return {"job_id": job_id, "node": "n", "class": "firm",
            "cpu_slots": cpu, "mem_mib": mem, "retryable": False,
            "submitted_at": submitted_at}


BUDGET = dict(slots_total=8, ram_mib=16384, reserved_mem_mib=2048,
              mem_available_mib=12000, temp_c=40.0,
              temp_ceiling_c=85.0, temp_paused=False)


class EffectiveSlotsTests(unittest.TestCase):
    def test_known_temp_full_slots(self):
        self.assertEqual(effective_slots(8, 40.0), 8)

    def test_unknown_temp_caps_slots(self):
        self.assertEqual(effective_slots(8, None), UNKNOWN_TEMP_SLOT_CAP)
        self.assertEqual(UNKNOWN_TEMP_SLOT_CAP, 2)

    def test_unknown_temp_cap_never_raises_small_node(self):
        self.assertEqual(effective_slots(1, None), 1)

    def test_invalid_slots_fall_back_to_one(self):
        self.assertEqual(effective_slots(None, 40.0), 1)
        self.assertEqual(effective_slots(0, 40.0), 1)


class ResolveOfferTests(unittest.TestCase):
    def test_declared_offer(self):
        self.assertEqual(resolve_offer_resources(offer(2, 1024), 8),
                         (2, 1024, False))

    def test_undeclared_is_exclusive_all_slots(self):
        self.assertEqual(resolve_offer_resources(offer(None, None), 8),
                         (8, 0, True))

    def test_declared_all_slots_is_exclusive(self):
        self.assertEqual(resolve_offer_resources(offer(8, 512), 8),
                         (8, 512, True))

    def test_invalid_declaration_resolves_exclusive(self):
        self.assertEqual(resolve_offer_resources(offer(0, -5), 4),
                         (4, 0, True))


class TempPauseTests(unittest.TestCase):
    def test_below_ceiling_not_paused(self):
        self.assertFalse(temp_pause_update(84.9, 85.0, False))

    def test_at_ceiling_pauses(self):
        # Sustained-excursion rule (2026-12-28): at/above the ceiling
        # pauses only with >=3 consecutive samples spanning >=10 s.
        self.assertTrue(temp_pause_update(
            85.0, 85.0, False, hot_streak=3, hot_span_s=10.0))
        self.assertFalse(temp_pause_update(85.0, 85.0, False))

    def test_hysteresis_band_holds_pause(self):
        self.assertEqual(TEMP_HYSTERESIS_C, 5.0)
        self.assertTrue(temp_pause_update(84.0, 85.0, True))
        self.assertTrue(temp_pause_update(80.1, 85.0, True))

    def test_resume_at_ceiling_minus_hysteresis(self):
        self.assertFalse(temp_pause_update(80.0, 85.0, True))

    def test_unknown_temp_keeps_state(self):
        self.assertFalse(temp_pause_update(None, 85.0, False))
        self.assertTrue(temp_pause_update(None, 85.0, True))


class AdmissionTests(unittest.TestCase):
    def test_empty_node_admits_fitting_job(self):
        fits, reason, paused = admission_fits([], offer(1, 512), **BUDGET)
        self.assertTrue(fits)
        self.assertIsNone(reason)
        self.assertFalse(paused)

    def test_slots_sum_blocks_overflow(self):
        running = [(4, 0), (3, 0)]
        fits, reason, _ = admission_fits(running, offer(2, 0), **BUDGET)
        self.assertFalse(fits)
        self.assertEqual(reason, "slots")
        fits, _, _ = admission_fits(running, offer(1, 0), **BUDGET)
        self.assertTrue(fits)

    def test_exclusive_blocked_while_anything_runs(self):
        fits, reason, _ = admission_fits([(1, 0)], offer(None), **BUDGET)
        self.assertFalse(fits)
        self.assertEqual(reason, "slots")

    def test_exclusive_admitted_on_empty_node(self):
        fits, _, _ = admission_fits([], offer(None), **BUDGET)
        self.assertTrue(fits)

    def test_memory_accounting_blocks_overflow(self):
        # usable = 16384 - 2048 = 14336; running 14000 + 512 > usable
        fits, reason, _ = admission_fits(
            [(1, 14000)], offer(1, 512), **BUDGET)
        self.assertFalse(fits)
        self.assertEqual(reason, "memory")

    def test_memory_floor_vetoes_despite_accounting_room(self):
        # declared sum fits (0 + 4096 <= 14336) but the candidate alone
        # exceeds live MemAvailable - reserve (12000 - 2048 = 9952 is
        # fine; shrink live available so the floor bites)
        budget = dict(BUDGET, mem_available_mib=3000)
        fits, reason, _ = admission_fits([], offer(1, 4096), **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "memory-floor")

    def test_undeclared_memory_skips_floor(self):
        budget = dict(BUDGET, mem_available_mib=100)
        fits, _, _ = admission_fits([], offer(1, None), **budget)
        self.assertTrue(fits)

    def test_temp_pause_blocks_even_empty_node(self):
        budget = dict(BUDGET, temp_c=90.0, temp_hot_streak=3,
                      temp_hot_span_s=10.0)
        fits, reason, paused = admission_fits([], offer(1, 512), **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "temp")
        self.assertTrue(paused)

    def test_temp_pause_state_returned_for_hysteresis(self):
        budget = dict(BUDGET, temp_c=82.0, temp_paused=True)
        fits, reason, paused = admission_fits([], offer(1, 512), **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "temp")
        self.assertTrue(paused)

    def test_unknown_temp_caps_concurrency_at_two(self):
        budget = dict(BUDGET, temp_c=None)
        running = [(1, 0), (1, 0)]
        fits, reason, _ = admission_fits(running, offer(1, 0), **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "slots")
        fits, _, _ = admission_fits([(1, 0)], offer(1, 0), **budget)
        self.assertTrue(fits)


class DrainTests(unittest.TestCase):
    def test_default_threshold_is_120(self):
        self.assertEqual(DRAIN_THRESHOLD_S, 120.0)

    def test_old_exclusive_past_threshold_drains(self):
        offers = [offer(None, submitted_at=1000.0, job_id="x"),
                  offer(1, submitted_at=1001.0, job_id="s")]
        self.assertTrue(drain_due(offers, 1000.0 + 121.0, slots_total=8))

    def test_old_exclusive_within_threshold_no_drain(self):
        offers = [offer(None, submitted_at=1000.0, job_id="x")]
        self.assertFalse(drain_due(offers, 1000.0 + 119.0, slots_total=8))

    def test_oldest_small_no_drain(self):
        offers = [offer(1, submitted_at=1000.0, job_id="s"),
                  offer(None, submitted_at=1001.0, job_id="x")]
        self.assertFalse(drain_due(offers, 2000.0, slots_total=8))

    def test_exclusive_without_timestamp_no_drain(self):
        offers = [offer(None, submitted_at=None, job_id="x")]
        self.assertFalse(drain_due(offers, 2000.0, slots_total=8))

    def test_no_offers_no_drain(self):
        self.assertFalse(drain_due([], 2000.0, slots_total=8))

    def test_custom_threshold(self):
        offers = [offer(None, submitted_at=1000.0, job_id="x")]
        self.assertTrue(drain_due(offers, 1031.0, slots_total=8,
                                   threshold_s=30.0))

    def test_first_seen_wins_over_skewed_submitted_at(self):
        # Submitter's clock is an hour ahead of the observer's: the
        # cross-clock wait reads negative and the drain never fires
        # (observed live 2026-12-28). The observer's own first-seen
        # ledger is the sound clock.
        offers = [offer(None, submitted_at=4600.0, job_id="x")]
        self.assertFalse(drain_due(offers, 1121.0, slots_total=8))
        self.assertTrue(drain_due(offers, 1121.0, slots_total=8,
                                   first_seen={"x": 1000.0}))

    def test_first_seen_recent_beats_ancient_submitted_at(self):
        # Opposite skew: submitted_at looks ancient, but this
        # observer only just saw the offer — no drain yet.
        offers = [offer(None, submitted_at=10.0, job_id="x")]
        self.assertFalse(drain_due(offers, 1121.0, slots_total=8,
                                   first_seen={"x": 1100.0}))


if __name__ == "__main__":
    unittest.main()
