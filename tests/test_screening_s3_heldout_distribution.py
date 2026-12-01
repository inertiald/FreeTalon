from __future__ import annotations

import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.heldout_distribution import (
    MANIFEST_NAME,
    build_manifest,
    check_pinned_head,
    classify,
    extract_bundle,
    verify_bundle,
    write_bundle,
)


def make_heldout(root: Path) -> Path:
    held = root / "heldout"
    (held / "task_b" / "baseline").mkdir(parents=True)
    (held / "tests_a").mkdir()
    (held / "tests_b").mkdir()
    (held / "worktrees" / "junk").mkdir(parents=True)
    (held / "results").mkdir()
    (held / "CONTRACT-A.md").write_text("contract a\n")
    (held / "exam_a.py").write_text("# exam a\n")
    (held / "score.py").write_text("# scorer\n")
    (held / "_heldout_common.py").write_text("# common\n")
    (held / "task_b" / "baseline" / "store.py").write_text("# baseline\n")
    (held / "tests_a" / "test_hidden.py").write_text("# hidden a\n")
    (held / "tests_b" / "test_hidden.py").write_text("# hidden b\n")
    (held / "worktrees" / "junk" / "big.bin").write_bytes(b"x" * 64)
    (held / "results" / "old.json").write_text("{}")
    (held / "__pycache__").mkdir()
    (held / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    return held


class ClassifyTests(unittest.TestCase):
    def test_tiers(self) -> None:
        self.assertEqual(classify("tests_a/test_x.py"), "secret")
        self.assertEqual(classify("tests_c/test_y.py"), "secret")
        self.assertEqual(classify("score.py"), "secret")
        self.assertEqual(classify("exam_a.py"), "public")
        self.assertEqual(classify("task_b/baseline/store.py"), "public")
        self.assertEqual(classify("CONTRACT-A.md"), "public")


class ManifestTests(unittest.TestCase):
    def test_exam_only_excludes_secret_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            manifest = build_manifest(held)
            paths = [f["path"] for f in manifest["files"]]
            self.assertEqual(manifest["placement"], "exam-only")
            self.assertFalse(manifest["include_hidden_tests"])
            self.assertNotIn("tests_a/test_hidden.py", paths)
            self.assertNotIn("score.py", paths)
            self.assertFalse(any(p.startswith("worktrees/") for p in paths))
            self.assertFalse(any(p.startswith("results/") for p in paths))
            self.assertFalse(any(p.endswith(".pyc") for p in paths))
            self.assertIn("exam_a.py", paths)

    def test_full_includes_secret_only_when_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            manifest = build_manifest(held, include_hidden_tests=True)
            paths = [f["path"] for f in manifest["files"]]
            self.assertEqual(manifest["placement"], "full")
            self.assertIn("tests_a/test_hidden.py", paths)
            self.assertIn("score.py", paths)

    def test_manifest_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            self.assertEqual(build_manifest(held), build_manifest(held))

    def test_pinned_head_changes_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            a = build_manifest(held, pinned_head="a" * 40)
            b = build_manifest(held, pinned_head="b" * 40)
            self.assertNotEqual(a["bundle_sha256"], b["bundle_sha256"])


class BundleTests(unittest.TestCase):
    def test_roundtrip_verify_and_extract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            bundle = Path(tmp) / "heldout.tar.gz"
            written = write_bundle(held, bundle, pinned_head="c" * 40)
            verified = verify_bundle(bundle)
            self.assertEqual(written["bundle_sha256"], verified["bundle_sha256"])
            dest = Path(tmp) / "out"
            extract_bundle(bundle, dest)
            self.assertEqual((dest / "CONTRACT-A.md").read_text(), "contract a\n")
            self.assertFalse((dest / "tests_a").exists())
            self.assertFalse((dest / "worktrees").exists())

    def test_tampered_file_fails_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            bundle = Path(tmp) / "heldout.tar.gz"
            write_bundle(held, bundle)
            raw = {}
            with tarfile.open(bundle, "r:gz") as tar:
                for m in tar.getmembers():
                    raw[m.name] = tar.extractfile(m).read()
            raw["heldout/exam_a.py"] = b"# tampered\n"
            evil = Path(tmp) / "evil.tar.gz"
            with tarfile.open(evil, "w:gz") as tar:
                for name, data in raw.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            with self.assertRaises(ValueError):
                verify_bundle(evil)

    def test_traversal_member_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            held = make_heldout(Path(tmp))
            bundle = Path(tmp) / "heldout.tar.gz"
            manifest = write_bundle(held, bundle)
            evil = Path(tmp) / "evil2.tar.gz"
            with tarfile.open(evil, "w:gz") as tar:
                data = json.dumps(manifest).encode()
                info = tarfile.TarInfo(MANIFEST_NAME)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
                info = tarfile.TarInfo("heldout/../escape.py")
                info.size = 3
                tar.addfile(info, io.BytesIO(b"bad"))
            with self.assertRaises(ValueError):
                verify_bundle(evil)


class PinnedHeadTests(unittest.TestCase):
    def test_check_pinned_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                   "PATH": "/usr/bin:/bin"}
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
            (repo / "f.txt").write_text("x\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"],
                           check=True, env=env)
            head = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True, env=env,
            ).stdout.strip()
            self.assertEqual(check_pinned_head(repo, head), head)
            self.assertEqual(check_pinned_head(repo, head[:8]), head)
            with self.assertRaises(ValueError):
                check_pinned_head(repo, "0" * 40)
            with self.assertRaises(ValueError):
                check_pinned_head(Path(tmp) / "nope", head)


if __name__ == "__main__":
    unittest.main()
