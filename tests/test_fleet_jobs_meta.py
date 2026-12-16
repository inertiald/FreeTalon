"""Job-spec `meta` support in the fleet job channel dispatcher.

`meta` is an opaque application-defined object stored verbatim in
the job spec and the run manifest. The channel never interprets it;
applications use it to keep their own job bookkeeping (batch
definition references, payload/result schema references) with the
job record. When meta is not supplied, the stored spec and manifest
shapes are identical to the original slice-1 contract.
"""
import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.fleet_jobs import (FleetJobsDispatcher,
                                               FleetJobsError)


class TestJobMeta(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.dispatcher = FleetJobsDispatcher(self.root)

    def _spec(self, job_id):
        return json.loads((self.root / "queue" / "pending" / job_id
                           / "spec.json").read_text())

    def _manifest(self, run_id):
        return json.loads((self.root / "runs" / f"{run_id}.json")
                          .read_text())

    def test_meta_stored_verbatim_in_spec_and_manifest(self):
        meta = {"tenant": "some-app", "batch": "nightly-thing",
                "definition_version": 3,
                "payload_schema": "defs.json#nightly-thing"}
        job_id = self.dispatcher.submit(
            "run-meta", "freetalon-x", ["python3", "w.py"], meta=meta)
        self.assertEqual(self._spec(job_id)["meta"], meta)
        entry = self._manifest("run-meta")["jobs"][0]
        self.assertEqual(entry["meta"], meta)

    def test_no_meta_keeps_slice1_shapes(self):
        job_id = self.dispatcher.submit(
            "run-plain", "freetalon-x", ["python3", "w.py"])
        spec = self._spec(job_id)
        self.assertNotIn("meta", spec)
        self.assertEqual(set(spec), {"job_id", "run_id", "node",
                                     "argv", "env", "timeout_s",
                                     "submitted_at"})
        entry = self._manifest("run-plain")["jobs"][0]
        self.assertNotIn("meta", entry)
        self.assertEqual(set(entry), {"job_id", "node", "argv",
                                      "timeout_s"})

    def test_non_dict_meta_rejected(self):
        with self.assertRaises(FleetJobsError):
            self.dispatcher.submit("run-bad", "freetalon-x",
                                   ["python3", "w.py"], meta=["nope"])


if __name__ == "__main__":
    unittest.main()
