"""Pinned-head delivery to fleet profile repos (BACKLOG #75).

Gap (CPU #71, S7 fleet gate): S3's ``check_pinned_head`` fails on
node #1 -- its repo sits at 6605c1b and S3 does not fetch by design,
so a pinned screening HEAD (e.g. 50a647d) is absent from the node's
profile repo; the pinned tree exists on-node only as a non-git gate
archive.

This module is the delivery mechanism, separate from S3's run-time
check so S3's no-fetch-by-design property is preserved:

* ``build_package`` (source side): resolve the pin to a full sha,
  ``git bundle create`` a bundle containing that commit, and wrap it
  in a deterministic tar.gz with a sha256 manifest (S3/S5/S6 pattern:
  canonical-JSON digest, verify-before-extract).
* ``verify_package``: re-check manifest digest, bundle sha256/size,
  member safety, and that the bundle's listed head equals the pin.
* ``deliver_package`` (target side): verify FIRST, then extract the
  bundle to a temp file, ``git bundle verify``, ``git fetch`` it into
  ``refs/pinned-head-delivery/<full-sha>`` (no branch, HEAD, working
  tree or remote is touched), and verify the fetched ref and
  ``check_pinned_head`` both return exactly the pinned full sha.

A sha mismatch (caller expectation vs manifest pin, or fetched ref
vs pin) and any tampering with the package are hard failures before
or without a partial delivery being trusted: the fetch ref is only
created from a verified bundle, and is re-verified after fetch.
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from freetalon.screening.heldout_distribution import check_pinned_head

MANIFEST_NAME = "pinned-head-manifest.json"
BUNDLE_NAME = "pinned-head.bundle"
MANIFEST_FORMAT = 1
DELIVERY_REF_PREFIX = "refs/pinned-head-delivery/"


def _git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc


def resolve_pin(source_repo: Path, pinned_head: str) -> str:
    return check_pinned_head(Path(source_repo), pinned_head)


def _canonical(manifest: dict) -> str:
    body = {k: v for k, v in manifest.items() if k != "package_sha256"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _add_bytes(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data); info.mtime = 0; info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _bundle_heads(bundle_path: Path, repo_for_verify: Path) -> list[str]:
    proc = subprocess.run(["git", "-C", str(repo_for_verify), "bundle", "list-heads", str(bundle_path)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(f"git bundle list-heads failed: {proc.stderr.strip()}")
    return [line.split()[0] for line in proc.stdout.splitlines() if line.strip()]


def build_package(source_repo: Path, pinned_head: str, out_path: Path) -> dict:
    source_repo = Path(source_repo); out_path = Path(out_path)
    full = resolve_pin(source_repo, pinned_head)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        # A bundle needs a ref whose tip is the pin; the pin may not be
        # any source ref's tip, so build it in a throwaway clone with a
        # temporary branch at the pin. The source repo is never mutated.
        clone = Path(td) / "clone"
        proc = subprocess.run(["git", "clone", "-q", str(source_repo), str(clone)],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError(f"git clone for bundle failed: {proc.stderr.strip()}")
        proc = subprocess.run(["git", "-C", str(clone), "branch", "pinned-head-delivery", full],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError(f"git branch at pin failed: {proc.stderr.strip()}")
        bundle_path = Path(td) / BUNDLE_NAME
        proc = subprocess.run(["git", "-C", str(clone), "bundle", "create", str(bundle_path), "refs/heads/pinned-head-delivery"],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError(f"git bundle create failed: {proc.stderr.strip()}")
        data = bundle_path.read_bytes()
        if full not in _bundle_heads(bundle_path, clone):
            raise ValueError("bundle does not list the pinned head")
    manifest = {"format": MANIFEST_FORMAT, "pinned_head": full,
                "bundle_name": BUNDLE_NAME, "bundle_sha256": hashlib.sha256(data).hexdigest(),
                "bundle_size": len(data)}
    manifest["package_sha256"] = hashlib.sha256(_canonical(manifest).encode()).hexdigest()
    with tarfile.open(out_path, "w:gz") as tar:
        _add_bytes(tar, MANIFEST_NAME, json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
        _add_bytes(tar, BUNDLE_NAME, data)
    return manifest


def read_manifest(package: Path) -> dict:
    with tarfile.open(package, "r:gz") as tar:
        m = tar.getmember(MANIFEST_NAME)
        raw = tar.extractfile(m)
        if raw is None: raise ValueError("manifest is not a regular file")
        return json.loads(raw.read().decode())


def verify_package(package: Path, *, verify_repo: Path | None = None) -> dict:
    manifest = read_manifest(Path(package))
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError(f"unsupported manifest format: {manifest.get('format')!r}")
    if manifest.get("bundle_sha256") is None or manifest.get("package_sha256") != hashlib.sha256(_canonical(manifest).encode()).hexdigest():
        raise ValueError("package digest mismatch: manifest was altered")
    pin = manifest.get("pinned_head")
    if not isinstance(pin, str) or len(pin) != 40:
        raise ValueError(f"invalid pinned_head in manifest: {pin!r}")
    seen = {}
    with tarfile.open(package, "r:gz") as tar:
        for member in tar.getmembers():
            pure = PurePosixPath(member.name)
            if pure.is_absolute() or ".." in pure.parts:
                raise ValueError(f"unsafe package member path: {member.name!r}")
            if member.issym() or member.islnk():
                raise ValueError(f"link member refused: {member.name}")
            if member.name == MANIFEST_NAME: continue
            if member.name != BUNDLE_NAME:
                raise ValueError(f"unmanifested member in package: {member.name}")
            raw = tar.extractfile(member)
            if raw is None: raise ValueError("bundle member is not a regular file")
            seen[member.name] = raw.read()
    if BUNDLE_NAME not in seen: raise ValueError("package missing bundle member")
    data = seen[BUNDLE_NAME]
    if len(data) != manifest["bundle_size"] or hashlib.sha256(data).hexdigest() != manifest["bundle_sha256"]:
        raise ValueError("bundle hash/size mismatch: bundle was altered")
    if verify_repo is not None:
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / BUNDLE_NAME; bp.write_bytes(data)
            if pin not in _bundle_heads(bp, Path(verify_repo)):
                raise ValueError("bundle does not list the pinned head")
    return manifest


def deliver_package(package: Path, target_repo: Path, *, expected_head: str | None = None, create: bool = False) -> str:
    target_repo = Path(target_repo)
    if create and not (target_repo / ".git").exists():
        target_repo.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["git", "-C", str(target_repo), "init"], capture_output=True, text=True)
        if proc.returncode != 0: raise ValueError(f"git init failed: {proc.stderr.strip()}")
    if not (target_repo / ".git").exists():
        raise ValueError(f"not a git checkout: {target_repo}")
    manifest = verify_package(Path(package), verify_repo=target_repo)
    pin = manifest["pinned_head"]
    if expected_head is not None:
        # Resolve expectation if it is a short sha present locally is not
        # possible pre-delivery; require exact full-sha match or prefix.
        if not (pin == expected_head or pin.startswith(expected_head)):
            raise ValueError(f"pinned head mismatch: package pins {pin}, expected {expected_head}")
    with tarfile.open(package, "r:gz") as tar:
        raw = tar.extractfile(BUNDLE_NAME)
        if raw is None: raise ValueError("bundle member is not a regular file")
        data = raw.read()
    with tempfile.TemporaryDirectory() as td:
        bp = Path(td) / BUNDLE_NAME; bp.write_bytes(data)
        proc = subprocess.run(["git", "-C", str(target_repo), "bundle", "verify", str(bp)], capture_output=True, text=True)
        if proc.returncode != 0: raise ValueError(f"git bundle verify failed: {proc.stderr.strip()}")
        ref = DELIVERY_REF_PREFIX + pin
        proc = subprocess.run(["git", "-C", str(target_repo), "fetch", str(bp), f"{pin}:{ref}"], capture_output=True, text=True)
        if proc.returncode != 0: raise ValueError(f"git fetch from bundle failed: {proc.stderr.strip()}")
    fetched = _git(target_repo, "rev-parse", "--verify", f"{DELIVERY_REF_PREFIX}{pin}^{{commit}}").stdout.strip()
    if fetched != pin: raise ValueError(f"fetched ref sha mismatch: {fetched} != {pin}")
    checked = check_pinned_head(target_repo, pin)
    if checked != pin: raise ValueError(f"check-head sha mismatch: {checked} != {pin}")
    return pin
