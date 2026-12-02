from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.critic_env import (
    PRODUCTION_FLAG_NAMES,
    build_node_copy,
    parse_assignments,
    plan_delivery,
    verify_delivered_file,
    verify_delivered_text,
    write_node_copy,
)
from freetalon.screening.host_profile import load_host_profile

REPO = Path(__file__).resolve().parent.parent

SOURCE = """\
# production critic.env (fixture) -- comments must not be copied
FREETALON_ANCHOR_RETRY_ENABLED=1
export FREETALON_CHUNKED_EMISSION_ENABLED=1
FREETALON_REPAIR_STAGNATION_ENABLED="1"
FREETALON_FILL_STAGNATION_ENABLED=1
FREETALON_SOME_TOKEN=abc
FREETALON_API_KEY=zzz
OTHER_SETTING=1
FREETALON_LONG_VALUE=""" + "x" * 65 + """
FREETALON_PREFIXED=sk-abcdef
this line is not an assignment
"""


class CriticEnvBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.built = build_node_copy(SOURCE, "freetalon-test")

    def test_keeps_only_production_flags_in_order(self) -> None:
        self.assertEqual(self.built.kept_names, PRODUCTION_FLAG_NAMES)

    def test_refusals_are_by_name_with_reasons(self) -> None:
        refused = {r.name: r.reason for r in self.built.refusals}
        self.assertEqual(refused["FREETALON_SOME_TOKEN"], "credential-like name")
        self.assertEqual(refused["FREETALON_API_KEY"], "credential-like name")
        self.assertEqual(refused["OTHER_SETTING"], "non-FREETALON name")
        self.assertEqual(refused["FREETALON_LONG_VALUE"], "credential-like value")
        self.assertEqual(refused["FREETALON_PREFIXED"], "credential-like value")
        self.assertEqual(refused["<unparsed-line>"], "unparsed")

    def test_report_never_carries_values(self) -> None:
        blob = json.dumps(self.built.report())
        for secretish in ("sk-abcdef", "x" * 65, "zzz", "abc"):
            self.assertNotIn(secretish, blob)
        self.assertNotIn("=1", blob)

    def test_comments_not_copied_and_header_names_host(self) -> None:
        self.assertNotIn("comments must not be copied", self.built.text)
        self.assertIn("# host: freetalon-test", self.built.text)

    def test_deterministic_sha(self) -> None:
        again = build_node_copy(SOURCE, "freetalon-test")
        self.assertEqual(self.built.sha256, again.sha256)
        self.assertEqual(
            self.built.sha256,
            hashlib.sha256(self.built.text.encode("utf-8")).hexdigest(),
        )
        other_host = build_node_copy(SOURCE, "other-host")
        self.assertNotEqual(self.built.sha256, other_host.sha256)

    def test_parse_is_data_only(self) -> None:
        names = [n for n, _v, _l in parse_assignments(SOURCE)]
        self.assertIn("<unparsed-line>", names)
        self.assertEqual(len(names), 10)


class CriticEnvVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.built = build_node_copy(SOURCE, "freetalon-test")

    def test_verify_roundtrip_ok(self) -> None:
        result = verify_delivered_text(self.built.text, self.built)
        self.assertTrue(result["ok"])
        self.assertTrue(result["sha_match"])
        self.assertEqual(result["missing_production_flags"], [])

    def test_verify_detects_tamper(self) -> None:
        tampered = self.built.text.replace(
            "FREETALON_ANCHOR_RETRY_ENABLED=1",
            "FREETALON_ANCHOR_RETRY_ENABLED=0",
        )
        result = verify_delivered_text(tampered, self.built)
        self.assertFalse(result["ok"])
        self.assertFalse(result["sha_match"])

    def test_verify_detects_missing_flag(self) -> None:
        partial = build_node_copy(
            "FREETALON_ANCHOR_RETRY_ENABLED=1\n", "freetalon-test"
        )
        result = verify_delivered_text(partial.text, partial)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["missing_production_flags"]), 3)

    def test_verify_file_requires_mode_600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = write_node_copy(self.built, Path(td) / "critic.env")
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            self.assertTrue(verify_delivered_file(dest, self.built)["ok"])
            dest.chmod(0o644)
            self.assertFalse(verify_delivered_file(dest, self.built)["ok"])


class CriticEnvProfileTests(unittest.TestCase):
    def test_plan_uses_profile_destination_not_seeker7(self) -> None:
        profile = load_host_profile(
            REPO / "scripts" / "screening_profiles" / "fleet-node.env.example",
            environ={},
        )
        plan = plan_delivery(profile)
        self.assertEqual(
            plan.dest, Path("/home/node/freetalon-workspace/critic.env")
        )
        self.assertNotIn("seeker", str(plan.dest))

    def test_plan_default_profile_is_seeker7(self) -> None:
        plan = plan_delivery(load_host_profile(environ={}))
        self.assertEqual(plan.host_id, "seeker7")
        self.assertEqual(
            plan.dest, Path("/home/seeker/freetalon-workspace/critic.env")
        )


class CriticEnvCliTests(unittest.TestCase):
    def test_cli_build_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.env"
            src.write_text(SOURCE)
            out = Path(td) / "copy.env"
            script = REPO / "scripts" / "ship_critic_env.py"
            build = subprocess.run(
                [sys.executable, str(script), "build", "--source", str(src),
                 "--host-id", "freetalon-test", "--out", str(out)],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertNotIn("sk-abcdef", build.stdout)
            verify = subprocess.run(
                [sys.executable, str(script), "verify", str(out),
                 "--source", str(src), "--host-id", "freetalon-test"],
                capture_output=True, text=True,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertTrue(json.loads(verify.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
