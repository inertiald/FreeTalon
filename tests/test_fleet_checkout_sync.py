"""QUEUE V Slice E5 checkout-sync S1: signed git-bundle checkout sync.

Temp git repos + a temp Ed25519 fleet key throughout. The node side
runs as a subprocess against a fake node home (target dir with a
.venv, stale repo, or venv-only shape); the builder runs in-process.
No live node, no fleet channel, no network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import build_checkout_sync_inputs as builder
import fleet_checkout_sync as sync


def _git(cwd, *args):
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError("git %s failed: %s" % (args, proc.stderr))
    return proc.stdout.strip()


def _make_source_repo(root: Path):
    """A source repo with two commits; returns (repo, old_sha, new_sha)."""
    repo = root / "source"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "code.py").write_text("V = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    old = _git(repo, "rev-parse", "HEAD")
    (repo / "code.py").write_text("V = 2\n")
    (repo / "newmod.py").write_text("X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    new = _git(repo, "rev-parse", "HEAD")
    return repo, old, new


def _make_keypair(root: Path):
    """An Ed25519 keypair standing in for the fleet key; returns
    (private_key_path, pubkey_file_path in /etc/freetalon shape)."""
    priv = root / "fleet-key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(priv)],
        check=True)
    pub = root / "fleet-pubkey"
    pub.write_text((Path(str(priv) + ".pub")).read_text())
    return priv, pub


class CheckoutSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.id().replace(".", "_"))
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.repo, self.old_sha, self.new_sha = _make_source_repo(self.root)
        self.key, self.pubkey = _make_keypair(self.root)
        self.home = self.root / "nodehome"
        self.home.mkdir()
        self.target = self.home / "FreeTalon"

    def tearDown(self):
        self._td.cleanup()

    # -- node shapes -------------------------------------------------
    def _venv_only_target(self):
        venv = self.target / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("fake-python\n")
        (venv / "MARKER").write_text("venv-marker\n")

    def _stale_repo_target(self):
        subprocess.run(
            ["git", "clone", "-q", str(self.repo), str(self.target)],
            check=True)
        _git(self.target, "checkout", "-q", self.old_sha)
        _git(self.target, "config", "user.email", "t@example.invalid")
        venv = self.target / ".venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "MARKER").write_text("venv-marker\n")
        (self.target / "freetalon_state.db").write_text("state-bytes\n")

    # -- sync invocation ----------------------------------------------
    def _build_inputs(self, commit=None, key=None, out_name="inputs"):
        out_dir = self.root / out_name
        info = builder.build_sync_dir(
            repo=self.repo, commit=commit or self.new_sha,
            key_path=key or self.key, out_dir=out_dir,
            script_path=Path(sync.__file__))
        return out_dir, info

    def _run_sync(self, inputs_dir, target=None, pubkey=None, extra=()):
        cmd = [sys.executable, str(Path(inputs_dir) / "fleet_checkout_sync.py"),
               "--inputs-dir", str(inputs_dir),
               "--target", str(target or self.target),
               "--pubkey", str(pubkey or self.pubkey), *extra]
        return subprocess.run(cmd, capture_output=True, text=True)

    # -- tests ---------------------------------------------------------
    def test_stale_repo_synced_and_state_preserved(self):
        self._stale_repo_target()
        inputs, info = self._build_inputs()
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(_git(self.target, "rev-parse", "HEAD"), self.new_sha)
        self.assertEqual((self.target / ".venv" / "MARKER").read_text(),
                         "venv-marker\n")
        self.assertEqual((self.target / "freetalon_state.db").read_text(),
                         "state-bytes\n")
        self.assertTrue((self.target / "newmod.py").exists())
        prevs = list(self.home.glob("FreeTalon.prev-*"))
        self.assertEqual(len(prevs), 1)
        self.assertEqual(_git(prevs[0], "rev-parse", "HEAD"), self.old_sha)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["old_head"], self.old_sha)
        self.assertEqual(report["new_head"], self.new_sha)
        self.assertIn(".venv", report["preserved"])
        self.assertIn("freetalon_state.db", report["preserved"])

    def test_venv_only_node_synced(self):
        self._venv_only_target()
        inputs, _ = self._build_inputs()
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(_git(self.target, "rev-parse", "HEAD"), self.new_sha)
        self.assertEqual((self.target / ".venv" / "MARKER").read_text(),
                         "venv-marker\n")
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["old_head"], "none")

    def test_bad_bundle_hash_refused_live_untouched(self):
        self._stale_repo_target()
        inputs, _ = self._build_inputs()
        bundle = Path(inputs) / builder.bundle_name(self.new_sha)
        data = bytearray(bundle.read_bytes())
        data[-8] ^= 0xFF
        bundle.write_bytes(bytes(data))
        before = (self.target / "code.py").read_text()
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)
        self.assertEqual(_git(self.target, "rev-parse", "HEAD"), self.old_sha)
        self.assertEqual((self.target / "code.py").read_text(), before)
        self.assertEqual(list(self.home.glob("FreeTalon.next-*")), [])

    def test_bad_signature_refused(self):
        self._venv_only_target()
        (self.root / "other").mkdir()
        other_priv, _ = _make_keypair(self.root / "other")
        inputs, _ = self._build_inputs(key=other_priv)
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)
        self.assertFalse((self.target / "code.py").exists())

    def test_absent_signature_refused(self):
        self._venv_only_target()
        inputs, _ = self._build_inputs()
        os.unlink(Path(inputs) / "sync-manifest.sig")
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)

    def test_absent_pubkey_refused(self):
        self._venv_only_target()
        inputs, _ = self._build_inputs()
        proc = self._run_sync(inputs, pubkey=self.root / "no-such-pubkey")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)

    def test_bundle_head_mismatch_refused(self):
        self._venv_only_target()
        # Bundle carries old_sha; the signed manifest claims new_sha
        # (hashes recomputed over the old bundle, signed with the real
        # key) -- the bundle-HEAD check is what must refuse it.
        inputs, _ = self._build_inputs(commit=self.old_sha,
                                       out_name="inputs-old")
        manifest_path = Path(inputs) / "sync-manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["commit"] = self.new_sha
        builder.write_signed_manifest(manifest, self.key, inputs)
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)
        self.assertIn("HEAD", proc.stdout)

    def test_missing_venv_refused(self):
        self.target.mkdir(parents=True)  # bare dir, no .venv
        inputs, _ = self._build_inputs()
        proc = self._run_sync(inputs)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SYNC-REFUSED", proc.stdout)
        self.assertIn(".venv", proc.stdout)

    def test_post_swap_proof_failure_rolls_back(self):
        self._stale_repo_target()
        inputs, _ = self._build_inputs()
        rc = sync.run_sync([
            "--inputs-dir", str(inputs),
            "--target", str(self.target),
            "--pubkey", str(self.pubkey)],
            proof_fn=lambda target, commit: False)
        self.assertNotEqual(rc, 0)
        self.assertEqual(_git(self.target, "rev-parse", "HEAD"), self.old_sha)
        self.assertEqual((self.target / ".venv" / "MARKER").read_text(),
                         "venv-marker\n")
        self.assertEqual((self.target / "freetalon_state.db").read_text(),
                         "state-bytes\n")
        self.assertEqual(list(self.home.glob("FreeTalon.prev-*")), [])

    def test_second_sync_replaces_prev_generation(self):
        self._venv_only_target()
        inputs, _ = self._build_inputs()
        self.assertEqual(self._run_sync(inputs).returncode, 0)
        inputs2, _ = self._build_inputs(commit=self.old_sha,
                                        out_name="inputs2")
        proc = self._run_sync(inputs2)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(_git(self.target, "rev-parse", "HEAD"), self.old_sha)
        prevs = list(self.home.glob("FreeTalon.prev-*"))
        self.assertEqual(len(prevs), 1)
        self.assertEqual(_git(prevs[0], "rev-parse", "HEAD"), self.new_sha)

    def test_builder_tar_shape_and_manifest(self):
        tar_path = self.root / "inputs.tar.gz"
        info = builder.build_inputs_tar(
            repo=self.repo, commit=self.new_sha, key_path=self.key,
            out_tar=tar_path, script_path=Path(sync.__file__))
        self.assertEqual(info["commit"], self.new_sha)
        with tarfile.open(tar_path) as tf:
            names = sorted(tf.getnames())
        self.assertEqual(names, sorted([
            builder.bundle_name(self.new_sha), "sync-manifest.json",
            "sync-manifest.sig", "fleet_checkout_sync.py"]))
        manifest = info["manifest"]
        self.assertEqual(manifest["kind"], "checkout-sync")
        self.assertEqual(manifest["target_path"], "/home/node/FreeTalon")
        self.assertEqual(manifest["bundle_size"], info["bundle_size"])
        self.assertEqual(len(manifest["bundle_sha256"]), 64)
        self.assertEqual(len(manifest["script_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
