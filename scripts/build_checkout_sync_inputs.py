#!/usr/bin/env python3
"""build_checkout_sync_inputs.py — seeker7-side builder (QUEUE V E5 S1).

Builds the inputs.tar.gz for one checkout-sync fleet job:

  * a full-history ``git bundle`` of the named commit (the only
    single-file git-native container that carries objects, so the
    node-side clone can prove ``git rev-parse HEAD`` == commit);
  * ``sync-manifest.json`` — {kind, version, commit, bundle_sha256,
    bundle_size, script_sha256, created_at, target_path} in canonical
    form, signed with the EXISTING fleet key through the EXISTING
    signer (``freetalon.pairing.updates.sign_manifest``; SSHSIG,
    namespace freetalon-update). No new key, no new secret class;
  * ``sync-manifest.sig`` and the node-side ``fleet_checkout_sync.py``.

Dispatch (S2/S3, the keeper's step, not this build): one addressed,
exclusive job per node via the existing dispatcher, e.g.

    tools/fleet-jobs-dispatch.py submit --run <run-id> \
        --nodes <node> --inputs-tar inputs.tar.gz \
        -- python3 fleet_checkout_sync.py \
            --inputs-dir . --target /home/node/FreeTalon

with placement retryable: false (undeclared-budget exclusive is the
dispatcher's default job shape; a failed sync is a named hole in a
report, never a silent re-run against a half-swapped tree).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

_CODE_ROOT = Path(__file__).resolve().parent.parent
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

from freetalon.pairing.updates import (  # noqa: E402
    canonical_manifest_bytes,
    sign_manifest,
)

MANIFEST_NAME = "sync-manifest.json"
SIG_NAME = "sync-manifest.sig"
SCRIPT_NAME = "fleet_checkout_sync.py"
TARGET_PATH = "/home/node/FreeTalon"
MANIFEST_VERSION = 1


def bundle_name(commit: str) -> str:
    return "freetalon-%s.bundle" % commit[:8]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo, *args) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError("git %s failed: %s" % (args, proc.stderr.strip()))
    return proc.stdout.strip()


def resolve_commit(repo, commit: str) -> str:
    return _git(repo, "rev-parse", "%s^{commit}" % commit)


def write_signed_manifest(manifest: dict, key_path, out_dir) -> dict:
    """Write canonical manifest + signature into out_dir; return both."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    canonical = canonical_manifest_bytes(manifest)
    signature = sign_manifest(key_path, canonical)
    (out_dir / MANIFEST_NAME).write_bytes(canonical)
    (out_dir / SIG_NAME).write_text(signature, encoding="utf-8")
    return {"manifest": manifest, "signature": signature}


def build_sync_dir(repo, commit, key_path, out_dir, script_path) -> dict:
    """Assemble bundle + signed manifest + script into out_dir."""
    repo = Path(repo)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    full = resolve_commit(repo, commit)

    bundle_path = out_dir / bundle_name(full)
    if bundle_path.exists():
        bundle_path.unlink()
    # git bundle create needs a ref, and the bundle's HEAD must equal
    # the named commit: bundle HEAD from a scratch clone checked out
    # at exactly that commit (a bare sha arg creates an empty bundle).
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp) / "scratch"
        proc = subprocess.run(
            ["git", "clone", "--quiet", str(repo), str(scratch)],
            capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError("scratch clone for bundle failed: %s"
                             % proc.stderr.strip())
        _git(scratch, "checkout", "--quiet", full)
        proc = subprocess.run(
            ["git", "-C", str(scratch), "bundle", "create",
             str(bundle_path), "HEAD"],
            capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError("git bundle create failed: %s"
                             % proc.stderr.strip())
    bundle_bytes = bundle_path.read_bytes()

    script_bytes = Path(script_path).read_bytes()
    (out_dir / SCRIPT_NAME).write_bytes(script_bytes)

    manifest = {
        "kind": "checkout-sync",
        "version": MANIFEST_VERSION,
        "commit": full,
        "bundle_sha256": _sha256_bytes(bundle_bytes),
        "bundle_size": len(bundle_bytes),
        "script_sha256": _sha256_bytes(script_bytes),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_path": TARGET_PATH,
    }
    signed = write_signed_manifest(manifest, key_path, out_dir)
    return {
        "commit": full,
        "bundle_sha256": manifest["bundle_sha256"],
        "bundle_size": manifest["bundle_size"],
        "manifest": manifest,
        "signature": signed["signature"],
        "out_dir": str(out_dir),
    }


def build_inputs_tar(repo, commit, key_path, out_tar, script_path) -> dict:
    """build_sync_dir + tar.gz of exactly the four input files."""
    out_tar = Path(out_tar)
    with tempfile.TemporaryDirectory() as tmp:
        info = build_sync_dir(repo, commit, key_path, Path(tmp), script_path)
        names = [bundle_name(info["commit"]), MANIFEST_NAME, SIG_NAME,
                 SCRIPT_NAME]
        with tarfile.open(out_tar, "w:gz") as tf:
            for name in names:
                tf.add(Path(tmp) / name, arcname=name)
    info["inputs_tar"] = str(out_tar)
    return info


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Build signed checkout-sync job inputs for one commit.")
    parser.add_argument("--repo", default=str(_CODE_ROOT),
                        help="git repo to bundle (default: this repo)")
    parser.add_argument("--commit", required=True,
                        help="commit to sync nodes to (any rev; resolved "
                             "to a full sha)")
    parser.add_argument("--key", required=True,
                        help="path to the fleet private key (never read "
                             "by this process; passed to ssh-keygen by path)")
    parser.add_argument("--out", required=True, help="inputs.tar.gz path")
    parser.add_argument("--script", default=str(
        Path(__file__).resolve().parent / SCRIPT_NAME))
    args = parser.parse_args(argv)
    info = build_inputs_tar(args.repo, args.commit, args.key, args.out,
                            args.script)
    print(json.dumps({k: info[k] for k in
                      ("commit", "bundle_sha256", "bundle_size",
                       "inputs_tar")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
