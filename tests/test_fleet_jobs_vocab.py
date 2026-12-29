"""QUEUE V Slice A slice 2: resource vocabulary + offers contract.

Pinned rules (prior-art brief section 3.1 / 3.3 / 5 slice 2):
  * placement.resources is a fixed two-field vocabulary
    (cpu_slots, mem_mib). cpu_slots is an integer >= 1; mem_mib is a
    positive integer quantized UP to a 512 MiB multiple at submit.
    Invalid declarations fail at submit, by name.
  * placement.retryable is a bool, default False; it governs
    lease-expiry requeue only (slice 6) and is carried, not acted on.
  * A declaration that can never fit ANY node in the census
    (cpu_slots > max node slots, mem_mib > max usable RAM) fails at
    submit, by name -- the never-fits case dies at the door.
  * Undeclared = exclusive, resolved at admission (slice 3): a job
    with no placement writes exactly the pre-slice spec shape, byte
    for byte, and a placement without resources is stored unchanged.
  * The offers projection is exactly {job_id, node, class, cpu_slots,
    mem_mib, retryable, submitted_at} -- the admission-relevant
    projection of the spec, nothing else. Undeclared resources
    project as None (exclusive, resolved at admission).
"""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.fleet_jobs import (
    FleetJobsDispatcher,
    FleetJobsError,
    offer_projection,
)

NODE = "freetalon-8abf"
OTHER = "freetalon-306e"

CENSUS = {
    NODE: {"cores": 16, "ram_mib": 31677, "slots": 8,
           "reserved_mem_mib": 3168, "temp_ceiling_c": 85,
           "node_policy": "firm"},
    OTHER: {"cores": 8, "ram_mib": 15962, "slots": 4,
            "reserved_mem_mib": 1597, "temp_ceiling_c": 85,
            "node_policy": "firm"},
}
# max slots = 8; max usable mem = 31677 - 3168 = 28509


def make_dispatcher(root: Path, census=CENSUS) -> FleetJobsDispatcher:
    root.mkdir(parents=True, exist_ok=True)
    if census is not None:
        (root / "nodes.json").write_text(json.dumps(census))
    return FleetJobsDispatcher(root)


def read_spec(root: Path, job_id: str) -> dict:
    return json.loads(
        (root / "queue" / "pending" / job_id / "spec.json").read_text())


class ResourceVocabularyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d = make_dispatcher(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def submit(self, placement, node=NODE):
        return self.d.submit("run1", node, ["/bin/true"],
                             placement=placement)

    def test_valid_declaration_is_carried(self):
        job = self.submit({"class": "firm",
                           "resources": {"cpu_slots": 2, "mem_mib": 2048},
                           "retryable": True})
        spec = read_spec(self.root, job)
        self.assertEqual(spec["placement"]["resources"],
                         {"cpu_slots": 2, "mem_mib": 2048})
        self.assertIs(spec["placement"]["retryable"], True)

    def test_mem_quantized_up_to_512_multiple(self):
        job = self.submit({"resources": {"cpu_slots": 1, "mem_mib": 2049}})
        self.assertEqual(read_spec(self.root, job)["placement"]
                         ["resources"]["mem_mib"], 2560)
        job = self.submit({"resources": {"mem_mib": 1}}, node=OTHER)
        self.assertEqual(read_spec(self.root, job)["placement"]
                         ["resources"]["mem_mib"], 512)
        job = self.submit({"resources": {"mem_mib": 2048}}, node=OTHER)
        self.assertEqual(read_spec(self.root, job)["placement"]
                         ["resources"]["mem_mib"], 2048)

    def test_partial_declaration_is_carried(self):
        job = self.submit({"resources": {"cpu_slots": 3}})
        self.assertEqual(read_spec(self.root, job)["placement"]
                         ["resources"], {"cpu_slots": 3})

    def test_cpu_slots_must_be_positive_int(self):
        for bad in (0, -1, 1.5, "2", True, None):
            with self.assertRaises(FleetJobsError) as cm:
                self.submit({"resources": {"cpu_slots": bad}})
            self.assertIn("cpu_slots", str(cm.exception))

    def test_mem_mib_must_be_positive_int(self):
        for bad in (0, -512, 1.5, "2048", True, None):
            with self.assertRaises(FleetJobsError) as cm:
                self.submit({"resources": {"mem_mib": bad}})
            self.assertIn("mem_mib", str(cm.exception))

    def test_resources_must_be_dict(self):
        with self.assertRaises(FleetJobsError) as cm:
            self.submit({"resources": [("cpu_slots", 2)]})
        self.assertIn("resources", str(cm.exception))

    def test_unknown_resource_key_fails_by_name(self):
        with self.assertRaises(FleetJobsError) as cm:
            self.submit({"resources": {"gpu_slots": 1}})
        self.assertIn("gpu_slots", str(cm.exception))

    def test_retryable_must_be_bool(self):
        for bad in ("yes", 1, 0):
            with self.assertRaises(FleetJobsError) as cm:
                self.submit({"retryable": bad})
            self.assertIn("retryable", str(cm.exception))

    def test_never_fits_cpu_rejected_at_submit(self):
        with self.assertRaises(FleetJobsError) as cm:
            self.submit({"resources": {"cpu_slots": 9}})
        self.assertIn("cpu_slots", str(cm.exception))
        self.assertIn("never fits", str(cm.exception))

    def test_never_fits_mem_rejected_at_submit(self):
        with self.assertRaises(FleetJobsError) as cm:
            self.submit({"resources": {"mem_mib": 29000}})
        self.assertIn("mem_mib", str(cm.exception))
        self.assertIn("never fits", str(cm.exception))

    def test_largest_fitting_declaration_accepted(self):
        job = self.submit({"resources": {"cpu_slots": 8,
                                         "mem_mib": 28160}})
        self.assertEqual(read_spec(self.root, job)["placement"]
                         ["resources"]["cpu_slots"], 8)

    def test_never_fits_skipped_without_census(self):
        with TemporaryDirectory() as td:
            d = make_dispatcher(Path(td), census=None)
            job = d.submit("run1", NODE, ["/bin/true"], placement={
                "resources": {"cpu_slots": 64, "mem_mib": 999999}})
            self.assertTrue(job)

    def test_undeclared_spec_byte_identical_to_pre_slice(self):
        job = self.d.submit("run1", NODE, ["/bin/true"],
                            env={"A": "1"}, timeout_s=60.0)
        raw = (self.root / "queue" / "pending" / job
               / "spec.json").read_bytes()
        spec = json.loads(raw)
        self.assertNotIn("placement", spec)
        expected = json.dumps(spec, indent=2, sort_keys=True).encode()
        self.assertEqual(raw, expected)
        self.assertEqual(set(spec), {"job_id", "run_id", "node", "argv",
                                     "env", "timeout_s", "submitted_at"})

    def test_placement_without_resources_stored_unchanged(self):
        placement = {"kind": "single", "class": "spare",
                     "spare": {"max_load_per_core": 0.5, "yield": "kill"}}
        job = self.submit(placement)
        self.assertEqual(read_spec(self.root, job)["placement"], placement)


class OfferProjectionTests(unittest.TestCase):
    def test_projection_has_exactly_the_admission_fields(self):
        spec = {"job_id": "r--n--0", "node": NODE, "argv": ["/bin/true"],
                "env": {}, "timeout_s": 60.0, "submitted_at": 123.5,
                "placement": {"class": "firm",
                              "resources": {"cpu_slots": 2,
                                            "mem_mib": 2048},
                              "retryable": True}}
        offer = offer_projection(spec)
        self.assertEqual(offer, {"job_id": "r--n--0", "node": NODE,
                                 "class": "firm", "cpu_slots": 2,
                                 "mem_mib": 2048, "retryable": True,
                                 "submitted_at": 123.5})

    def test_undeclared_projects_exclusive_none(self):
        spec = {"job_id": "r--n--0", "node": NODE,
                "submitted_at": 1.0}
        offer = offer_projection(spec)
        self.assertEqual(offer["class"], "firm")
        self.assertIsNone(offer["cpu_slots"])
        self.assertIsNone(offer["mem_mib"])
        self.assertIs(offer["retryable"], False)

    def test_projection_requantizes_mem_defensively(self):
        spec = {"job_id": "r--n--0", "node": NODE, "submitted_at": 1.0,
                "placement": {"resources": {"mem_mib": 1000}}}
        self.assertEqual(offer_projection(spec)["mem_mib"], 1024)

    def test_malformed_spec_projects_none(self):
        self.assertIsNone(offer_projection(None))
        self.assertIsNone(offer_projection({"node": NODE}))


class PendingOffersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d = make_dispatcher(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_offers_only_addressed_jobs_in_submit_order(self):
        j1 = self.d.submit("run1", NODE, ["/bin/true"], placement={
            "resources": {"cpu_slots": 1, "mem_mib": 512}})
        self.d.submit("run1", OTHER, ["/bin/true"])
        j2 = self.d.submit("run1", NODE, ["/bin/true"])
        offers = self.d.pending_offers(NODE)
        self.assertEqual([o["job_id"] for o in offers], [j1, j2])
        self.assertEqual(offers[0]["cpu_slots"], 1)
        self.assertIsNone(offers[1]["cpu_slots"])

    def test_offers_empty_when_nothing_pending(self):
        self.assertEqual(self.d.pending_offers(NODE), [])


if __name__ == "__main__":
    unittest.main()
