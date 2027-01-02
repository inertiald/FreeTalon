"""Hermetic unit tests for freetalon.fleet.ops_cli."""

from __future__ import annotations

import contextlib
import io
import json
import types
import unittest

from freetalon.fleet import ops_cli


def _fake_importer(modules: dict[str, object]):
    def _import(name: str):
        if name not in modules:
            raise ModuleNotFoundError(f"No module named {name!r}")
        return modules[name]

    return _import


class TestOpsCli(unittest.TestCase):
    def test_default_registry_has_unique_expected_domains(self) -> None:
        reg = ops_cli.build_registry()
        expected = {
            "power",
            "node-admin",
            "cluster",
            "root-escalation",
            "llama-build",
            "cliff-edge",
            "nvidia-timeouts",
            "pool-preflight",
            "cpu-thermal",
            "ops-watch",
            "claim-recovery",
            "runtime",
            "experiment",
            "disk-headroom",
            "worktree-audit",
            "fast-path",
            "batch-train",
            "nightly-audit",
            "suite-cost",
            "cleanroom-provenance",
            "driver-lint",
            "browser-view",
            "computer-use",
            "storage",
            "finance",
            "osint",
            "research",
            "survival-gate",
            "clean-install",
            "service-access",
            "rpc-wedge",
            "venue-cost",
            "pool-watchdog",
            "product-gates",
            "lane-thermal",
            "ci-shard",
            "ship-pinned-head",
            "process-group",
            "launch-guards",
            "clause-scorer",
            "chirp-ifs",
            "layer-boundary",
            "stage-round-f",
            "pairing-identity",
            "pairing-updates",
            "virtio-initrd",
            "ship-heldout",
            "collect-results",
            "ship-critic-env",
        }
        self.assertEqual(set(reg.keys()), expected)
        for domain in reg.values():
            self.assertEqual(domain.entrypoint, "main")
            self.assertTrue(domain.module)
            self.assertTrue(domain.summary)

    def test_default_registry_categories_and_filter(self) -> None:
        reg = ops_cli.build_registry()
        cats = ops_cli.list_categories(reg)
        self.assertEqual(
            cats,
            (
                "experiment",
                "fleet",
                "gate",
                "interface",
                "recovery",
                "runtime",
                "safety",
                "storage",
                "workloads",
            ),
        )
        fleet_domains = ops_cli.filter_registry_by_category(reg, "fleet")
        self.assertEqual(
            set(fleet_domains.keys()),
            {
                "power",
                "node-admin",
                "cluster",
                "root-escalation",
                "llama-build",
                "ship-pinned-head",
                "process-group",
                "pairing-identity",
                "pairing-updates",
                "virtio-initrd",
            },
        )
        gate_domains = ops_cli.filter_registry_by_category(reg, "gate")
        self.assertEqual(
            set(gate_domains.keys()),
            {
                "disk-headroom",
                "worktree-audit",
                "fast-path",
                "batch-train",
                "nightly-audit",
                "suite-cost",
                "cleanroom-provenance",
                "driver-lint",
                "survival-gate",
                "clean-install",
                "product-gates",
                "ci-shard",
                "clause-scorer",
                "stage-round-f",
                "ship-heldout",
                "collect-results",
                "ship-critic-env",
            },
        )
        safety_domains = ops_cli.filter_registry_by_category(reg, "safety")
        self.assertEqual(
            set(safety_domains.keys()),
            {"cliff-edge", "nvidia-timeouts", "service-access", "layer-boundary"},
        )
        recovery_domains = ops_cli.filter_registry_by_category(reg, "recovery")
        self.assertEqual(
            set(recovery_domains.keys()),
            {
                "pool-preflight",
                "cpu-thermal",
                "ops-watch",
                "claim-recovery",
                "rpc-wedge",
                "pool-watchdog",
                "lane-thermal",
                "launch-guards",
            },
        )
        interface_domains = ops_cli.filter_registry_by_category(reg, "interface")
        self.assertEqual(
            set(interface_domains.keys()),
            {"browser-view", "computer-use", "chirp-ifs"},
        )
        storage_domains = ops_cli.filter_registry_by_category(reg, "storage")
        self.assertEqual(set(storage_domains.keys()), {"storage"})
        workload_domains = ops_cli.filter_registry_by_category(reg, "workloads")
        self.assertEqual(
            set(workload_domains.keys()),
            {"finance", "osint", "research", "venue-cost"},
        )
        with self.assertRaises(ValueError):
            ops_cli.filter_registry_by_category(reg, "nonexistent")

    def test_build_registry_rejects_duplicates(self) -> None:
        dup = ops_cli.OpsDomain("dup", "fleet", "pkg.a", "main", "A")
        with self.assertRaises(ValueError):
            ops_cli.build_registry([dup, dup])

    def test_help_and_empty_argv_show_usage(self) -> None:
        for argv in ([], ["-h"], ["--help"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ops_cli.main(argv)
            self.assertEqual(rc, 0)
            self.assertIn("Operator domains:", buf.getvalue())
            self.assertIn("power", buf.getvalue())
            self.assertIn("fast-path", buf.getvalue())
            self.assertIn("batch-train", buf.getvalue())
            self.assertIn("cleanroom-provenance", buf.getvalue())
            self.assertIn("--category", buf.getvalue())

    def test_list_json_and_text_use_spec_checker(self) -> None:
        reg = ops_cli.build_registry(
            [
                ops_cli.OpsDomain("alpha", "fleet", "fake.alpha", "main", "Alpha ops."),
                ops_cli.OpsDomain("beta", "gate", "fake.beta", "main", "Beta ops."),
            ]
        )
        checker = lambda mod: mod == "fake.alpha"

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["list", "--json"], registry=reg, spec_checker=checker)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        by_name = {row["name"]: row for row in payload["domains"]}
        self.assertTrue(by_name["alpha"]["spec_available"])
        self.assertFalse(by_name["beta"]["spec_available"])

        txt = io.StringIO()
        with contextlib.redirect_stdout(txt):
            rc = ops_cli.main(["list"], registry=reg, spec_checker=checker)
        self.assertEqual(rc, 0)
        self.assertIn("OK", txt.getvalue())
        self.assertIn("MISSING", txt.getvalue())

    def test_list_and_doctor_category_filtering(self) -> None:
        reg = ops_cli.build_registry(
            [
                ops_cli.OpsDomain("alpha", "fleet", "fake.alpha", "main", "Alpha ops."),
                ops_cli.OpsDomain("beta", "gate", "fake.beta", "main", "Beta ops."),
            ]
        )
        imp = _fake_importer({"fake.beta": types.SimpleNamespace(main=lambda argv=None: 0)})

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(
                ["list", "--json", "--category", "gate"],
                registry=reg,
                spec_checker=lambda _: True,
            )
        self.assertEqual(rc, 0)
        rows = json.loads(buf.getvalue())["domains"]
        self.assertEqual([r["name"] for r in rows], ["beta"])

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = ops_cli.main(
                ["doctor", "--json", "--category=gate"],
                registry=reg,
                importer=imp,
            )
        self.assertEqual(rc2, 0)
        rep = json.loads(buf2.getvalue())
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["checked"], 1)
        self.assertEqual(rep["domains"][0]["name"], "beta")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc3 = ops_cli.main(["list", "--category", "bogus"], registry=reg)
        self.assertEqual(rc3, 2)
        self.assertIn("unknown category", err.getvalue())

        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            rc4 = ops_cli.main(["doctor", "--category", "bogus"], registry=reg)
        self.assertEqual(rc4, 2)
        self.assertIn("unknown category", err2.getvalue())

    def test_doctor_reports_healthy_and_broken_domains(self) -> None:
        good_mod = types.SimpleNamespace(main=lambda argv=None: 0)
        bad_mod = types.SimpleNamespace(other=123)
        reg = ops_cli.build_registry(
            [
                ops_cli.OpsDomain("good", "fleet", "fake.good", "main", "Good."),
                ops_cli.OpsDomain("no-main", "fleet", "fake.nomain", "main", "No main."),
                ops_cli.OpsDomain("missing", "fleet", "fake.missing", "main", "Missing."),
            ]
        )
        imp = _fake_importer({"fake.good": good_mod, "fake.nomain": bad_mod})

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json"], registry=reg, importer=imp)
        self.assertEqual(rc, 1)
        report = json.loads(buf.getvalue())
        self.assertFalse(report["ok"])
        self.assertEqual(report["checked"], 3)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 2)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = ops_cli.main(
                ["doctor", "--json", "--domains", "good"],
                registry=reg,
                importer=imp,
            )
        self.assertEqual(rc2, 0)
        rep2 = json.loads(buf2.getvalue())
        self.assertTrue(rep2["ok"])
        self.assertEqual(rep2["passed"], 1)

    def test_dispatch_forwards_args_and_propagates_exit_code(self) -> None:
        seen: list[list[str]] = []

        def fake_main(argv=None) -> int:
            seen.append(list(argv or []))
            return 7

        reg = ops_cli.build_registry(
            [ops_cli.OpsDomain("power", "fleet", "fake.power", "main", "Power.")]
        )
        imp = _fake_importer({"fake.power": types.SimpleNamespace(main=fake_main)})
        rc = ops_cli.main(["power", "plan", "--json", "--slots", "4"], registry=reg, importer=imp)
        self.assertEqual(rc, 7)
        self.assertEqual(seen, [["plan", "--json", "--slots", "4"]])

    def test_dispatch_handles_system_exit_variants(self) -> None:
        def exit_zero(argv=None):
            raise SystemExit(0)

        def exit_two(argv=None):
            raise SystemExit(2)

        def exit_msg(argv=None):
            raise SystemExit("boom")

        reg = ops_cli.build_registry(
            [
                ops_cli.OpsDomain("z", "fleet", "fake.z", "main", "Z."),
                ops_cli.OpsDomain("t", "fleet", "fake.t", "main", "T."),
                ops_cli.OpsDomain("m", "fleet", "fake.m", "main", "M."),
            ]
        )
        imp = _fake_importer(
            {
                "fake.z": types.SimpleNamespace(main=exit_zero),
                "fake.t": types.SimpleNamespace(main=exit_two),
                "fake.m": types.SimpleNamespace(main=exit_msg),
            }
        )
        self.assertEqual(ops_cli.main(["z", "--help"], registry=reg, importer=imp), 0)
        self.assertEqual(ops_cli.main(["t", "--bad"], registry=reg, importer=imp), 2)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = ops_cli.main(["m"], registry=reg, importer=imp)
        self.assertEqual(rc, 1)
        self.assertIn("boom", err.getvalue())

    def test_unknown_domain_returns_exit_2(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = ops_cli.main(["nonexistent-domain"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown domain", err.getvalue())

    def test_doctor_and_list_reject_unknown_flags(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ops_cli.main(["list", "--bogus"]), 2)
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            self.assertEqual(ops_cli.main(["doctor", "--bogus"]), 2)
        err3 = io.StringIO()
        with contextlib.redirect_stderr(err3):
            self.assertEqual(ops_cli.main(["doctor", "--domains"]), 2)
        err4 = io.StringIO()
        with contextlib.redirect_stderr(err4):
            self.assertEqual(ops_cli.main(["list", "--category"]), 2)
        err5 = io.StringIO()
        with contextlib.redirect_stderr(err5):
            self.assertEqual(ops_cli.main(["doctor", "--category"]), 2)

    def test_batch6_and_gate_domains_doctor_and_alignment(self) -> None:
        new_domains = (
            "batch-train",
            "nightly-audit",
            "suite-cost",
            "cleanroom-provenance",
            "driver-lint",
            "nvidia-timeouts",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        txt = io.StringIO()
        with contextlib.redirect_stdout(txt):
            rc_txt = ops_cli.main(["doctor", "--domains", "cleanroom-provenance,batch-train"])
        self.assertEqual(rc_txt, 0)
        self.assertIn("PASS cleanroom-provenance (", txt.getvalue())
        self.assertIn("PASS batch-train          (", txt.getvalue())

    def test_interface_storage_and_workload_domains_doctor_and_help(self) -> None:
        new_domains = (
            "browser-view",
            "computer-use",
            "storage",
            "finance",
            "osint",
            "research",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        for name in new_domains:
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                rc_help = ops_cli.main([name, "--help"])
            self.assertEqual(rc_help, 0, msg=f"{name} --help failed")
            self.assertIn("usage:", help_buf.getvalue().lower(), msg=name)

    def test_completion_gate_safety_recovery_and_venue_domains_doctor_and_help(self) -> None:
        new_domains = (
            "survival-gate",
            "clean-install",
            "service-access",
            "rpc-wedge",
            "venue-cost",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        for name in new_domains:
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                rc_help = ops_cli.main([name, "--help"])
            self.assertEqual(rc_help, 0, msg=f"{name} --help failed")
            self.assertIn("usage:", help_buf.getvalue().lower(), msg=name)

    def test_recovery_gate_and_fleet_domains_doctor_and_help(self) -> None:
        new_domains = (
            "pool-watchdog",
            "product-gates",
            "lane-thermal",
            "ci-shard",
            "ship-pinned-head",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        for name in new_domains:
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                rc_help = ops_cli.main([name, "--help"])
            self.assertEqual(rc_help, 0, msg=f"{name} --help failed")
            self.assertIn("usage:", help_buf.getvalue().lower(), msg=name)

    def test_process_guard_scorer_visual_boundary_and_round_f_domains_doctor_and_help(
        self,
    ) -> None:
        new_domains = (
            "process-group",
            "launch-guards",
            "clause-scorer",
            "chirp-ifs",
            "layer-boundary",
            "stage-round-f",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        for name in new_domains:
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                rc_help = ops_cli.main([name, "--help"])
            self.assertEqual(rc_help, 0, msg=f"{name} --help failed")
            self.assertIn("usage:", help_buf.getvalue().lower(), msg=name)

    def test_pairing_provisioning_and_screening_delivery_domains_doctor_and_help(
        self,
    ) -> None:
        new_domains = (
            "pairing-identity",
            "pairing-updates",
            "virtio-initrd",
            "ship-heldout",
            "collect-results",
            "ship-critic-env",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops_cli.main(["doctor", "--json", "--domains", ",".join(new_domains)])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], len(new_domains))
        self.assertEqual(report["passed"], len(new_domains))

        for name in new_domains:
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                rc_help = ops_cli.main([name, "--help"])
            self.assertEqual(rc_help, 0, msg=f"{name} --help failed")
            self.assertIn("usage:", help_buf.getvalue().lower(), msg=name)


if __name__ == "__main__":
    unittest.main()
