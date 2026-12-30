#!/usr/bin/env python3
"""fleet_checkout_sync.py — node-side checkout sync (QUEUE V E5 S1).

Runs as the unprivileged node user from a fleet job's scratch dir.
The job inputs carry a full-history git bundle of a named commit, a
fleet-signed sync-manifest, its SSHSIG signature, and this script.
The script builds a NEW checkout beside the live one and swaps it
into place only after every verification has passed:

  1. verify the manifest signature against the fleet pubkey
     (/etc/freetalon/fleet-pubkey, principal freetalon-fleet,
     namespace freetalon-update — the console's own procedure);
  2. verify bundle + script SHA-256 against the signed manifest;
  3. git bundle verify; require the bundle HEAD == manifest commit;
  4. require >= 5x bundle size free on the home filesystem;
  5. clone the bundle into ~/FreeTalon.next-<short>, check out the
     commit, and prove rev-parse HEAD == commit inside staging;
  6. preserve node-local state (.venv, freetalon_state.db) by rename;
  7. two-rename swap (live -> FreeTalon.prev-<old>, staging -> live)
     with a post-swap proof and automatic swap-back on failure.

Any failure before the swap leaves the live checkout byte-identical.
Refusals print ``SYNC-REFUSED <reason>`` and exit 2. Stdlib only; no
.venv dependency, so a broken venv cannot block its own repair path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SIGN_NAMESPACE = "freetalon-update"
SIGN_PRINCIPAL = "freetalon-fleet"
DEFAULT_PUBKEY = "/etc/freetalon/fleet-pubkey"
DEFAULT_TARGET = "/home/node/FreeTalon"
PRESERVE_NAMES = (".venv", "freetalon_state.db")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


class SyncRefused(Exception):
    """A named pre-swap refusal: the live checkout stays untouched."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _run(argv, cwd=None, input_bytes=None):
    return subprocess.run(argv, cwd=cwd, input=input_bytes,
                          capture_output=True, timeout=300)


def _git(cwd, *args):
    return _run(["git", "-C", str(cwd), *args])


def verify_signature(manifest_bytes: bytes, sig_path: Path,
                     pubkey_path: Path) -> None:
    """Mirror of node_console._verify_signature for the sync manifest."""
    if not pubkey_path.exists():
        raise SyncRefused("fleet public key is not installed: %s"
                          % pubkey_path)
    if not sig_path.exists():
        raise SyncRefused("signature file is absent: %s" % sig_path.name)
    fields = pubkey_path.read_text(encoding="utf-8").split()
    if len(fields) < 2:
        raise SyncRefused("fleet public key is malformed")
    with tempfile.TemporaryDirectory() as tmp:
        signers = Path(tmp) / "allowed_signers"
        signers.write_text("%s %s %s\n" % (SIGN_PRINCIPAL, fields[0],
                                           fields[1]))
        proc = _run(["ssh-keygen", "-Y", "verify",
                     "-f", str(signers),
                     "-I", SIGN_PRINCIPAL,
                     "-n", SIGN_NAMESPACE,
                     "-s", str(sig_path)], input_bytes=manifest_bytes)
    if proc.returncode != 0:
        raise SyncRefused("manifest signature does not verify")


def canonical_manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def bundle_head(bundle: Path) -> str:
    """The bundle's HEAD sha, after git bundle verify in a scratch repo."""
    with tempfile.TemporaryDirectory() as tmp:
        init = _run(["git", "init", "-q", tmp])
        if init.returncode != 0:
            raise SyncRefused("git init for bundle verify failed")
        proc = _git(tmp, "bundle", "verify", str(bundle))
        if proc.returncode != 0:
            raise SyncRefused("git bundle verify failed: %s"
                              % proc.stderr.decode("utf-8", "replace")
                              .strip()[:200])
        heads = _run(["git", "bundle", "list-heads", str(bundle)])
    if heads.returncode != 0:
        raise SyncRefused("git bundle list-heads failed")
    for line in heads.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "HEAD":
            return parts[0]
    raise SyncRefused("bundle carries no HEAD ref")


def post_swap_proof(target: Path, commit: str) -> bool:
    proc = _git(target, "rev-parse", "HEAD")
    if proc.returncode != 0:
        return False
    if proc.stdout.decode("utf-8", "replace").strip() != commit:
        return False
    return (target / ".venv").is_dir()


def _remove_tree(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def run_sync(argv=None, proof_fn=None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync this node's FreeTalon checkout to a signed, "
                    "named commit carried as a git bundle in the job inputs.")
    parser.add_argument("--inputs-dir", required=True,
                        help="dir holding bundle, sync-manifest.json, "
                             "sync-manifest.sig and this script")
    parser.add_argument("--target", default=DEFAULT_TARGET)
    parser.add_argument("--pubkey", default=DEFAULT_PUBKEY)
    args = parser.parse_args(argv)

    started = time.time()
    inputs = Path(args.inputs_dir).resolve()
    target = Path(args.target)
    proof_fn = proof_fn or post_swap_proof
    staging = None
    try:
        manifest_path = inputs / "sync-manifest.json"
        sig_path = inputs / "sync-manifest.sig"
        if not manifest_path.exists():
            raise SyncRefused("sync-manifest.json is absent")
        manifest_bytes = manifest_path.read_bytes()

        # 1. Signature over the canonical manifest bytes.
        verify_signature(manifest_bytes, sig_path, Path(args.pubkey))
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise SyncRefused("manifest is not valid JSON")
        if canonical_manifest_bytes(manifest) != manifest_bytes:
            raise SyncRefused("manifest is not in canonical form")
        if manifest.get("kind") != "checkout-sync":
            raise SyncRefused("manifest kind is not checkout-sync")
        commit = manifest.get("commit", "")
        if not _COMMIT_RE.match(commit or ""):
            raise SyncRefused("manifest commit is not a full 40-hex sha")

        # 2. Hashes of the bundle and of this very script.
        bundles = sorted(inputs.glob("*.bundle"))
        if len(bundles) != 1:
            raise SyncRefused("expected exactly one .bundle in inputs, "
                              "found %d" % len(bundles))
        bundle = bundles[0]
        if bundle.stat().st_size != manifest.get("bundle_size"):
            raise SyncRefused("bundle size does not match manifest")
        if _sha256(bundle) != manifest.get("bundle_sha256"):
            raise SyncRefused("bundle sha256 does not match manifest")
        if _sha256(Path(__file__).resolve()) != manifest.get("script_sha256"):
            raise SyncRefused("script sha256 does not match manifest")

        # 3. Bundle verify + HEAD pin.
        head = bundle_head(bundle)
        if head != commit:
            raise SyncRefused(
                "bundle HEAD %s does not equal manifest commit %s"
                % (head, commit))

        # 4. Disk headroom on the target filesystem.
        free = shutil.disk_usage(str(target.parent)).free
        if free < 5 * bundle.stat().st_size:
            raise SyncRefused("free disk %d < 5x bundle size %d"
                              % (free, bundle.stat().st_size))

        # Old state: HEAD if the live tree is a repo, else "none".
        old_head = "none"
        if target.exists():
            proc = _git(target, "rev-parse", "HEAD")
            if proc.returncode == 0:
                old_head = proc.stdout.decode(
                    "utf-8", "replace").strip()
        if not (target / ".venv").is_dir():
            raise SyncRefused(
                ".venv is absent from the live checkout %s — a checkout "
                "without the fleet venv is a different defect; refusing"
                % target)

        # 5. Build beside, never in place.
        short = commit[:8]
        staging = target.parent / ("%s.next-%s" % (target.name, short))
        _remove_tree(staging)
        proc = _run(["git", "clone", "--quiet", str(bundle), str(staging)])
        if proc.returncode != 0:
            raise SyncRefused("git clone from bundle failed: %s"
                              % proc.stderr.decode("utf-8", "replace")
                              .strip()[:200])
        proc = _git(staging, "checkout", "--quiet", commit)
        if proc.returncode != 0:
            raise SyncRefused("git checkout of named commit failed")
        proc = _git(staging, "rev-parse", "HEAD")
        staged_head = proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode != 0 or staged_head != commit:
            raise SyncRefused("staging rev-parse proof failed: %s"
                              % staged_head)
        _git(staging, "remote", "remove", "origin")  # bundle origin record

        # 6. Preserve node-local state by rename (same filesystem).
        preserved = []
        for name in PRESERVE_NAMES:
            src = target / name
            if src.exists():
                os.rename(str(src), str(staging / name))
                preserved.append(name)

        # 7. Two-rename swap, with immediate restore if the second fails.
        old_short = old_head[:8] if old_head != "none" else "none"
        prev = target.parent / ("%s.prev-%s" % (target.name, old_short))
        _remove_tree(prev)
        os.rename(str(target), str(prev))
        try:
            os.rename(str(staging), str(target))
        except OSError:
            os.rename(str(prev), str(target))
            raise SyncRefused("swap rename failed; live checkout restored")
        staging = None  # staging is now the live tree

        # Post-swap proof; automatic swap-back on failure.
        if not proof_fn(target, commit):
            for name in preserved:
                moved = target / name
                if moved.exists():
                    os.rename(str(moved), str(prev / name))
            failed = target.parent / ("%s.next-%s" % (target.name, short))
            _remove_tree(failed)
            os.rename(str(target), str(failed))
            os.rename(str(prev), str(target))
            print("SYNC-ROLLED-BACK post-swap proof failed for commit %s; "
                  "live checkout restored to %s" % (commit, old_head))
            return 3

        # Exactly one retained generation: drop older prev dirs now
        # that the new tree has proven itself.
        for other in target.parent.glob(target.name + ".prev-*"):
            if other != prev:
                _remove_tree(other)

        report = {
            "hostname": socket.gethostname(),
            "old_head": old_head,
            "new_head": commit,
            "bundle_sha256_prefix": str(manifest.get("bundle_sha256"))[:12],
            "preserved": preserved,
            "prev_dir": str(prev),
            "wall_s": round(time.time() - started, 2),
        }
        print("SYNC-OK %s -> %s" % (old_head, commit))
        print(json.dumps(report, sort_keys=True))
        return 0
    except SyncRefused as exc:
        if staging is not None:
            _remove_tree(staging)
        print("SYNC-REFUSED %s" % exc)
        return 2


def main() -> int:
    return run_sync()


if __name__ == "__main__":
    sys.exit(main())
