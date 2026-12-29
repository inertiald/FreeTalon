"""QUEUE V Slice A slice 5b: runner memory enforcement.

The slice-5 probe (2026-12-28) adopted systemd-run --user --scope
with MemoryMax=<declared MiB> + MemorySwapMax=0: a 512 MiB-declared
liar allocating 2 GiB died by kernel OOM at exactly the cap, its
fork tree was torn down with it, and legitimate jobs passed at
baseline speed. RLIMIT_AS was rejected (a fork-liar escaped it).

The standalone node runner cannot import this package, so it
implements these rules inline; the functions here are the contract
the tests pin, the spare_yield_due / admission precedent. The kill
is detected from the scope's Result (oom-kill), never from the
child exit code: scope teardown surfaced 143 in the probe and -9
in the build's re-probe for the same kill.
"""

import unittest

from freetalon.orchestrator.fleet_jobs import (
    MEMORY_FAIL_REASON,
    declared_mem_mib,
    memory_scope_failure,
    memory_scope_unit,
    memory_wrap_argv,
    parse_scope_result,
)


def spec(resources=None, placement_extra=None):
    placement = {}
    if resources is not None:
        placement["resources"] = resources
    if placement_extra:
        placement.update(placement_extra)
    return {"job_id": "run1--freetalon-8abf--0", "node": "n",
            "argv": ["/bin/true"], "placement": placement}


class DeclaredMemTests(unittest.TestCase):
    def test_declared(self):
        self.assertEqual(declared_mem_mib(spec({"mem_mib": 512})), 512)

    def test_declared_is_quantized_like_submit(self):
        self.assertEqual(declared_mem_mib(spec({"mem_mib": 513})), 1024)

    def test_undeclared_is_none(self):
        self.assertIsNone(declared_mem_mib(spec()))
        self.assertIsNone(declared_mem_mib(spec({})))
        self.assertIsNone(declared_mem_mib(spec({"cpu_slots": 1})))
        self.assertIsNone(declared_mem_mib({"job_id": "j"}))

    def test_invalid_declaration_is_none(self):
        for bad in (0, -5, "512", 512.0, True, None):
            self.assertIsNone(declared_mem_mib(spec({"mem_mib": bad})))


class WrapArgvTests(unittest.TestCase):
    def test_declared_job_is_wrapped(self):
        argv = memory_wrap_argv(["python3", "job.py"], 512, unit="u1")
        self.assertEqual(argv, [
            "systemd-run", "--user", "--scope", "--unit=u1",
            "-p", "MemoryMax=512M", "-p", "MemorySwapMax=0",
            "--", "python3", "job.py"])

    def test_declared_amount_follows_declaration(self):
        argv = memory_wrap_argv(["/bin/true"], 2048, unit="u")
        self.assertIn("MemoryMax=2048M", argv)

    def test_undeclared_job_is_byte_identical(self):
        argv = ["python3", "job.py", "--flag"]
        self.assertEqual(memory_wrap_argv(argv, None), argv)
        self.assertEqual(memory_wrap_argv(argv, 0), argv)
        self.assertEqual(memory_wrap_argv(argv, -1), argv)
        self.assertEqual(memory_wrap_argv(argv, "512"), argv)


class ScopeUnitTests(unittest.TestCase):
    def test_unit_is_deterministic_and_sanitized(self):
        self.assertEqual(memory_scope_unit("run1--freetalon-8abf--0"),
                         "fleet-job-run1--freetalon-8abf--0")
        self.assertEqual(memory_scope_unit("a/b c.d_e"),
                         "fleet-job-a-b-c.d_e")

    def test_unit_is_bounded(self):
        self.assertLessEqual(len(memory_scope_unit("x" * 500)), 80)


class ScopeResultTests(unittest.TestCase):
    def test_parse_result(self):
        self.assertEqual(parse_scope_result("Result=oom-kill\n"), "oom-kill")
        self.assertEqual(
            parse_scope_result("MemoryPeak=[not set]\nResult=success\n"),
            "success")
        self.assertIsNone(parse_scope_result(""))
        self.assertIsNone(parse_scope_result("ActiveState=failed\n"))
        self.assertIsNone(parse_scope_result(None))

    def test_oom_kill_maps_to_named_failure(self):
        failure = memory_scope_failure("oom-kill", 512)
        self.assertEqual(failure, {
            "fail_reason": MEMORY_FAIL_REASON,
            "scope_result": "oom-kill",
            "mem_mib": 512})
        self.assertEqual(MEMORY_FAIL_REASON, "memory_max_exceeded")

    def test_non_oom_results_are_not_failures(self):
        for result in ("success", "exit-code", "signal", "timeout", None, ""):
            self.assertIsNone(memory_scope_failure(result, 512))

    def test_oom_without_declaration_is_not_attributed(self):
        self.assertIsNone(memory_scope_failure("oom-kill", None))


if __name__ == "__main__":
    unittest.main()
