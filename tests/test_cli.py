"""Tests for freetalon.cli argument parsing.

The connection flags (--host/--port/--workspace/...) are global, but the
natural place to type them is after the subcommand (`freetalon serve
--port 8765`). Both positions must parse to the same namespace; the
global position was the only one accepted before the install test on a
user system surfaced the cryptic argparse error.
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from freetalon.cli import build_parser, main


class CliParserTests(unittest.TestCase):
    def test_global_flags_before_subcommand(self) -> None:
        args = build_parser().parse_args(["--port", "9001", "serve"])
        self.assertEqual(args.cmd, "serve")
        self.assertEqual(args.port, 9001)

    def test_global_flags_after_subcommand(self) -> None:
        args = build_parser().parse_args(["serve", "--port", "9001"])
        self.assertEqual(args.cmd, "serve")
        self.assertEqual(args.port, 9001)

    def test_subcommand_position_overrides_global(self) -> None:
        args = build_parser().parse_args(["--port", "9001", "serve", "--port", "9002"])
        self.assertEqual(args.port, 9002)

    def test_defaults_unchanged(self) -> None:
        args = build_parser().parse_args(["status"])
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 8765)
        self.assertEqual(args.workspace, str(Path.home() / "freetalon-workspace"))
        self.assertEqual(
            args.state_path, str(Path.home() / "freetalon-workspace" / "hive-state.json")
        )

    def test_all_connection_flags_after_subcommand(self) -> None:
        args = build_parser().parse_args(
            [
                "status",
                "--host",
                "10.0.0.9",
                "--port",
                "9999",
                "--workspace",
                "/var/lib/freetalon/ws",
                "--state-path",
                "/var/lib/freetalon/ws/state.json",
                "--audit-log-path",
                "/var/lib/freetalon/ws/audit.log",
                "--token-file",
                "/var/lib/freetalon/ws/token",
                "--token",
                "abc",
            ]
        )
        self.assertEqual(args.host, "10.0.0.9")
        self.assertEqual(args.port, 9999)
        self.assertEqual(args.workspace, "/var/lib/freetalon/ws")
        self.assertEqual(args.state_path, "/var/lib/freetalon/ws/state.json")
        self.assertEqual(args.audit_log_path, "/var/lib/freetalon/ws/audit.log")
        self.assertEqual(args.token_file, "/var/lib/freetalon/ws/token")
        self.assertEqual(args.token, "abc")

    def test_submit_keeps_its_own_flags(self) -> None:
        args = build_parser().parse_args(
            ["submit", "--action", "echo", "--text", "hi", "--port", "9010"]
        )
        self.assertEqual(args.action, "echo")
        self.assertEqual(args.text, "hi")
        self.assertEqual(args.port, 9010)


class CliOpsSubcommandTests(unittest.TestCase):
    def test_ops_registered_in_parser(self) -> None:
        args = build_parser().parse_args(["ops", "list", "--json"])
        self.assertEqual(args.cmd, "ops")
        self.assertEqual(args.ops_args, ["list", "--json"])

    def test_ops_main_forwards_list_json_live(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["ops", "list", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIn("domains", payload)
        names = {row["name"] for row in payload["domains"]}
        self.assertTrue({"pool-preflight", "cpu-thermal", "cliff-edge"}.issubset(names))

    def test_ops_main_forwards_help_and_empty_args(self) -> None:
        for argv in (["ops"], ["ops", "--help"], ["ops", "-h"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(argv)
            self.assertEqual(rc, 0, msg=f"failed for argv={argv}")
            self.assertIn("ops_cli", buf.getvalue())

    def test_ops_main_preserves_exact_order_and_strips_leading_double_dash(self) -> None:
        captured: list[list[str]] = []

        def fake_ops_main(sub_argv: list[str]) -> int:
            captured.append(list(sub_argv))
            return 0

        with mock.patch("freetalon.fleet.ops_cli.main", side_effect=fake_ops_main):
            self.assertEqual(main(["ops", "preflight", "--help"]), 0)
            self.assertEqual(main(["ops", "--", "list", "--json"]), 0)
            self.assertEqual(main(["ops", "--port", "9999", "list"]), 0)
            self.assertEqual(main(["--port", "9001", "ops", "doctor", "--json"]), 0)
            self.assertEqual(main(["--host=10.0.0.1", "ops", "list"]), 0)

        self.assertEqual(
            captured,
            [
                ["preflight", "--help"],
                ["list", "--json"],
                ["--port", "9999", "list"],
                ["doctor", "--json"],
                ["list"],
            ],
        )

    def test_ops_main_propagates_unknown_domain_exit_code(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = main(["ops", "nonexistent-domain-xyz"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown domain", err.getvalue())

    def test_invalid_global_flag_before_ops_still_errors(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                main(["--not-a-real-flag", "ops", "list"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
