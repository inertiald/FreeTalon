"""Hermetic CLI unit tests for the fleet screening delivery scripts.

Covers end-to-end CLI behavior (argument parsing, JSON/status stdout,
verify-before-apply integrity, and error paths) for:
  * scripts/ship_pinned_head.py (BACKLOG #75)
  * scripts/ship_heldout.py     (portability slice S3)
  * scripts/collect_results.py  (portability slice S5)
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def _tamper_tar_member(archive_path: Path, member_suffix: str) -> None:
    """Flip one byte inside a non-manifest tar member while keeping gzip valid."""
    out = io.BytesIO()
    tampered = False
    with tarfile.open(archive_path, "r:gz") as src, tarfile.open(
        fileobj=out, mode="w:gz"
    ) as dst:
        for member in src.getmembers():
            raw = src.extractfile(member)
            data = raw.read() if raw is not None else b""
            if not tampered and member.isfile() and member.name.endswith(member_suffix):
                buf = bytearray(data)
                buf[0] ^= 0xFF
                data = bytes(buf)
                tampered = True
            info = tarfile.TarInfo(member.name)
            info.size = len(data)
            info.mtime = 0
            info.mode = member.mode
            dst.addfile(info, io.BytesIO(data))
    assert tampered, f"no member ending with {member_suffix!r} in {archive_path}"
    archive_path.write_bytes(out.getvalue())


def _load_script(script_name: str):
    path = REPO_ROOT / "scripts" / script_name
    mod_name = f"_test_delivery_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", list(sys.path)):
        with mock.patch.dict(sys.modules, {mod_name: mod}):
            spec.loader.exec_module(mod)
    return mod


def _run_cli(mod, argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mod.main(argv)
    return rc, buf.getvalue()


def _init_git_repo(repo: Path, filename: str = "README.md", body: str = "hello\n") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "FreeTalon Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "FreeTalon Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
    (repo / filename).write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", filename], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "initial"],
        check=True,
        env=env,
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


class TestShipPinnedHeadCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_script("ship_pinned_head.py")

    def test_build_verify_deliver_create_and_check_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_repo = root / "src"
            dst_repo = root / "dst"
            pkg = root / "pinned.tar.gz"
            full_sha = _init_git_repo(src_repo)
            short_sha = full_sha[:10]

            rc, out = _run_cli(
                self.mod,
                ["build", "--repo", str(src_repo), "--head", short_sha, "--out", str(pkg)],
            )
            self.assertEqual(rc, 0)
            built = json.loads(out)
            self.assertEqual(built["pinned_head"], full_sha)
            self.assertTrue(pkg.is_file())

            rc_v, out_v = _run_cli(self.mod, ["verify", str(pkg)])
            self.assertEqual(rc_v, 0)
            verified = json.loads(out_v)
            self.assertEqual(verified["package_sha256"], built["package_sha256"])
            self.assertEqual(verified["pinned_head"], full_sha)

            rc_d, out_d = _run_cli(
                self.mod,
                [
                    "deliver",
                    str(pkg),
                    "--repo",
                    str(dst_repo),
                    "--head",
                    short_sha,
                    "--create",
                ],
            )
            self.assertEqual(rc_d, 0)
            self.assertEqual(out_d.strip(), f"PINNED_HEAD_DELIVERED {full_sha}")

            ref_check = subprocess.run(
                [
                    "git",
                    "-C",
                    str(dst_repo),
                    "rev-parse",
                    f"refs/pinned-head-delivery/{full_sha}",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ref_check.stdout.strip(), full_sha)

            rc_c, out_c = _run_cli(
                self.mod,
                ["check-head", "--repo", str(dst_repo), "--head", short_sha],
            )
            self.assertEqual(rc_c, 0)
            self.assertEqual(out_c.strip(), f"PINNED_HEAD_OK {full_sha}")

    def test_deliver_rejects_head_mismatch_and_tampered_package(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_repo = root / "src"
            dst_repo = root / "dst"
            pkg = root / "pinned.tar.gz"
            full_sha = _init_git_repo(src_repo)

            _run_cli(
                self.mod,
                ["build", "--repo", str(src_repo), "--head", full_sha, "--out", str(pkg)],
            )
            wrong_sha = ("0" if full_sha[0] != "0" else "1") + full_sha[1:]
            with self.assertRaises(ValueError):
                _run_cli(
                    self.mod,
                    [
                        "deliver",
                        str(pkg),
                        "--repo",
                        str(dst_repo),
                        "--head",
                        wrong_sha,
                        "--create",
                    ],
                )

            _tamper_tar_member(pkg, "pinned-head.bundle")
            with self.assertRaises(ValueError):
                _run_cli(self.mod, ["verify", str(pkg)])

    def test_check_head_fails_for_absent_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "empty_repo"
            _init_git_repo(repo)
            with self.assertRaises(ValueError):
                _run_cli(
                    self.mod,
                    ["check-head", "--repo", str(repo), "--head", "deadbeef" * 5],
                )


class TestShipHeldoutCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_script("ship_heldout.py")

    def _make_heldout_fixture(self, heldout: Path) -> None:
        (heldout / "tests_a").mkdir(parents=True)
        (heldout / "worktrees").mkdir(parents=True)
        (heldout / "exam.py").write_text("print('public exam')\n", encoding="utf-8")
        (heldout / "tests_a" / "hidden.py").write_text("assert True\n", encoding="utf-8")
        (heldout / "score.py").write_text("def score(): return 1\n", encoding="utf-8")
        (heldout / "worktrees" / "scratch.txt").write_text("runtime\n", encoding="utf-8")

    def test_build_default_exam_only_verify_and_extract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            heldout = root / "heldout"
            bundle = root / "heldout.tar.gz"
            dest = root / "dest"
            self._make_heldout_fixture(heldout)

            rc, out = _run_cli(
                self.mod,
                ["build", "--heldout", str(heldout), "--out", str(bundle)],
            )
            self.assertEqual(rc, 0)
            built = json.loads(out)
            self.assertEqual(built["placement"], "exam-only")
            self.assertIsNone(built["pinned_head"])
            self.assertEqual(built["files"], 1)

            rc_v, out_v = _run_cli(self.mod, ["verify", str(bundle)])
            self.assertEqual(rc_v, 0)
            verified = json.loads(out_v)
            self.assertEqual(verified["bundle_sha256"], built["bundle_sha256"])

            rc_e, out_e = _run_cli(
                self.mod,
                ["extract", str(bundle), "--dest", str(dest)],
            )
            self.assertEqual(rc_e, 0)
            extracted = json.loads(out_e)
            self.assertEqual(extracted["bundle_sha256"], built["bundle_sha256"])
            self.assertTrue((dest / "exam.py").is_file())
            self.assertFalse((dest / "tests_a" / "hidden.py").exists())
            self.assertFalse((dest / "score.py").exists())
            self.assertFalse((dest / "worktrees").exists())

    def test_build_full_with_pinned_head_and_extract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            heldout = root / "heldout"
            bundle = root / "heldout_full.tar.gz"
            dest = root / "dest_full"
            self._make_heldout_fixture(heldout)

            rc, out = _run_cli(
                self.mod,
                [
                    "build",
                    "--heldout",
                    str(heldout),
                    "--out",
                    str(bundle),
                    "--pinned-head",
                    "abcdef1234",
                    "--include-hidden-tests",
                ],
            )
            self.assertEqual(rc, 0)
            built = json.loads(out)
            self.assertEqual(built["placement"], "full")
            self.assertEqual(built["pinned_head"], "abcdef1234")
            self.assertEqual(built["files"], 3)

            rc_e, _ = _run_cli(
                self.mod,
                ["extract", str(bundle), "--dest", str(dest)],
            )
            self.assertEqual(rc_e, 0)
            self.assertTrue((dest / "exam.py").is_file())
            self.assertTrue((dest / "tests_a" / "hidden.py").is_file())
            self.assertTrue((dest / "score.py").is_file())
            self.assertFalse((dest / "worktrees").exists())

    def test_check_head_and_tampered_bundle_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            full_sha = _init_git_repo(repo)
            rc, out = _run_cli(
                self.mod,
                ["check-head", "--repo", str(repo), "--head", full_sha[:8]],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.strip(), f"PINNED_HEAD_OK {full_sha}")

            heldout = root / "heldout"
            bundle = root / "heldout.tar.gz"
            self._make_heldout_fixture(heldout)
            _run_cli(
                self.mod,
                ["build", "--heldout", str(heldout), "--out", str(bundle)],
            )
            _tamper_tar_member(bundle, "exam.py")
            with self.assertRaises(ValueError):
                _run_cli(self.mod, ["verify", str(bundle)])


class TestCollectResultsCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_script("collect_results.py")

    def _write_host_results(
        self,
        results_dir: Path,
        task: str,
        head: str,
        run_index: int,
        passed: int,
        total: int,
    ) -> None:
        results_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "task": task,
            "head": head,
            "run_index": run_index,
            "score": {"passed": passed, "total": total},
        }
        (results_dir / f"{task}-{head[:8]}-run{run_index}.json").write_text(
            json.dumps(record, sort_keys=True),
            encoding="utf-8",
        )
        (results_dir / f"{task}.tally").write_text(
            f"{passed}/{total}\n",
            encoding="utf-8",
        )

    def test_build_verify_ingest_idempotent_and_aggregate_two_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            res_a = root / "res_a"
            res_b = root / "res_b"
            bundle_a = root / "alpha.tar.gz"
            bundle_b = root / "beta.tar.gz"
            collection = root / "collection"
            head = "1234567890abcdef"

            self._write_host_results(res_a, "task_a", head, 1, 14, 15)
            self._write_host_results(res_b, "task_b", head, 1, 13, 15)

            with mock.patch.dict(
                os.environ,
                {"FREETALON_HOST_ID": "node-alpha"},
                clear=False,
            ):
                os.environ.pop("FREETALON_HOST_PROFILE", None)
                rc_a, out_a = _run_cli(
                    self.mod,
                    [
                        "build",
                        "--results",
                        str(res_a),
                        "--out",
                        str(bundle_a),
                        "--screening-head",
                        head,
                    ],
                )
            self.assertEqual(rc_a, 0)
            built_a = json.loads(out_a)
            self.assertEqual(built_a["host_id"], "node-alpha")
            self.assertEqual(built_a["screening_head"], head)
            self.assertEqual(built_a["files"], 2)

            with mock.patch.dict(
                os.environ,
                {"FREETALON_HOST_ID": "node-beta"},
                clear=False,
            ):
                os.environ.pop("FREETALON_HOST_PROFILE", None)
                rc_b, out_b = _run_cli(
                    self.mod,
                    [
                        "build",
                        "--results",
                        str(res_b),
                        "--out",
                        str(bundle_b),
                        "--screening-head",
                        head,
                    ],
                )
            self.assertEqual(rc_b, 0)
            built_b = json.loads(out_b)
            self.assertEqual(built_b["host_id"], "node-beta")

            rc_v, out_v = _run_cli(self.mod, ["verify", str(bundle_a)])
            self.assertEqual(rc_v, 0)
            self.assertEqual(json.loads(out_v)["bundle_sha256"], built_a["bundle_sha256"])

            rc_i1, _ = _run_cli(
                self.mod,
                ["ingest", str(bundle_a), "--collection", str(collection)],
            )
            rc_i1_dup, _ = _run_cli(
                self.mod,
                ["ingest", str(bundle_a), "--collection", str(collection)],
            )
            rc_i2, _ = _run_cli(
                self.mod,
                ["ingest", str(bundle_b), "--collection", str(collection)],
            )
            self.assertEqual((rc_i1, rc_i1_dup, rc_i2), (0, 0, 0))
            self.assertTrue((collection / "node-alpha" / "task_a.tally").is_file())
            self.assertTrue((collection / "node-beta" / "task_b.tally").is_file())

            rc_agg, out_agg = _run_cli(
                self.mod,
                ["aggregate", "--collection", str(collection)],
            )
            self.assertEqual(rc_agg, 0)
            agg = json.loads(out_agg)
            self.assertEqual(agg["overall"], {"runs": 2, "score_passed": 27, "score_total": 30})
            self.assertEqual(agg["hosts"]["node-alpha"]["score_passed"], 14)
            self.assertEqual(agg["hosts"]["node-beta"]["score_passed"], 13)
            self.assertEqual(agg["duplicates"], [])

    def test_ingest_rejects_conflicting_bytes_and_tampered_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            res_1 = root / "res_1"
            res_2 = root / "res_2"
            bundle_1 = root / "b1.tar.gz"
            bundle_2 = root / "b2.tar.gz"
            collection = root / "collection"
            head = "fedcba9876543210"

            self._write_host_results(res_1, "task_a", head, 1, 10, 10)
            self._write_host_results(res_2, "task_a", head, 1, 9, 10)

            with mock.patch.dict(
                os.environ,
                {"FREETALON_HOST_ID": "node-conflict"},
                clear=False,
            ):
                os.environ.pop("FREETALON_HOST_PROFILE", None)
                _run_cli(
                    self.mod,
                    ["build", "--results", str(res_1), "--out", str(bundle_1)],
                )
                _run_cli(
                    self.mod,
                    ["build", "--results", str(res_2), "--out", str(bundle_2)],
                )

            _run_cli(
                self.mod,
                ["ingest", str(bundle_1), "--collection", str(collection)],
            )
            with self.assertRaises(ValueError):
                _run_cli(
                    self.mod,
                    ["ingest", str(bundle_2), "--collection", str(collection)],
                )

            _tamper_tar_member(bundle_1, "task_a.tally")
            with self.assertRaises(ValueError):
                _run_cli(self.mod, ["verify", str(bundle_1)])


class TestDeliveryScriptsArgErrors(unittest.TestCase):
    def test_missing_subcommand_exits_with_code_2(self) -> None:
        for script_name in (
            "ship_pinned_head.py",
            "ship_heldout.py",
            "collect_results.py",
        ):
            mod = _load_script(script_name)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as cm:
                    mod.main([])
            self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
