"""Held-out set distribution (portability remediation slice S3).

The 2026-11-30 screening-portability audit (blockers D1-D3) found the
held-out set exists ONLY on seeker7, with no shipping mechanism, no
checksum/manifest, and no access-control story for the hidden tests --
in contrast to ``tools/run-suite-gate.sh``, which ships the suite gate
as a git archive with a sha256 manifest and collects results back.

This module is the buildable first slice of S3. It provides:

* a deterministic inventory of a held-out directory, split into tiers;
* a sha256 manifest over that inventory (mirroring the suite gate);
* a deterministic tar.gz bundle carrying the manifest, verifiable
  before extraction, and extractable only after verification;
* a pinned-head availability check for the target repo (blocker D3:
  ``_heldout_common.prepare_worktree`` clones the local repo and checks
  out a pinned head, so the target must prove it holds that commit).

Hidden-test placement -- the audit's S3 methods call -- is NOT decided
here. Two placements are supported and the choice is explicit,
recorded in every manifest, and never silent:

* ``exam-only`` (the DEFAULT): hidden tests and the scorer are NOT in
  the bundle. A receiving host can run exams but cannot score them;
  scoring stays central, after worktrees/results are collected (S5).
* ``full``: hidden tests and the scorer ARE included, only when the
  caller passes ``include_hidden_tests=True`` explicitly. Shipping a
  full bundle copies the hidden tests onto the receiving host; that is
  a held-out-hygiene decision for the operator (and, if it changes
  hygiene, for Pat per the audit), not a default this code makes.

Nothing here decides where the model lives (audit S0: GPU node vs
remote Ollama), touches Ollama, or runs an exam. Bundles contain no
runtime state: ``worktrees/``, ``results/``, ``__pycache__`` and
``*.pyc`` are always excluded, symlinks are refused, and extraction
rejects absolute paths, ``..`` components and link members, so a bundle
can never write outside its destination.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MANIFEST_NAME = "heldout-manifest.json"
MANIFEST_FORMAT = 1
BUNDLE_PREFIX = "heldout"

TIER_PUBLIC = "public"
TIER_SECRET = "secret"

# Directories that are runtime state, never distribution content.
EXCLUDED_DIRS = {"worktrees", "results", "__pycache__", ".git"}
# Hidden tests: the held-out set's secrecy rests on these never being
# visible to the system under test before scoring.
SECRET_DIRS = {"tests_a", "tests_b", "tests_c"}
# The scorer resolves and runs the hidden tests; it ships with them so
# an exam-only bundle cannot self-score.
SECRET_FILES = {"score.py"}


def classify(relpath: str) -> str:
    """Return the distribution tier for a held-out-relative path."""
    parts = PurePosixPath(relpath).parts
    if parts and parts[0] in SECRET_DIRS:
        return TIER_SECRET
    if len(parts) == 1 and parts[0] in SECRET_FILES:
        return TIER_SECRET
    return TIER_PUBLIC


def is_excluded(relpath: str) -> bool:
    parts = PurePosixPath(relpath).parts
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    return relpath.endswith(".pyc")


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int
    tier: str

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "tier": self.tier,
        }


def iter_heldout_files(root: Path) -> list[Path]:
    """All distributable files under *root*, sorted, symlinks refused."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"held-out dir not found: {root}")
    found: list[Path] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if is_excluded(rel):
            continue
        if path.is_symlink():
            raise ValueError(f"symlink in held-out set refused: {rel}")
        if path.is_file():
            found.append(path)
    return found


def build_manifest(
    root: Path,
    *,
    include_hidden_tests: bool = False,
    pinned_head: str | None = None,
) -> dict:
    """Build the manifest dict for the bundle that would be shipped.

    The bundle digest is the sha256 of the canonical JSON of everything
    except the digest field itself, so any change to the file list, a
    file hash, the placement mode or the pinned head changes it.
    """
    root = Path(root)
    entries: list[ManifestEntry] = []
    for path in iter_heldout_files(root):
        rel = path.relative_to(root).as_posix()
        tier = classify(rel)
        if tier == TIER_SECRET and not include_hidden_tests:
            continue
        data = path.read_bytes()
        entries.append(
            ManifestEntry(
                path=rel,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                tier=tier,
            )
        )
    if not entries:
        raise ValueError(f"no distributable files under {root}")
    manifest: dict = {
        "format": MANIFEST_FORMAT,
        "placement": "full" if include_hidden_tests else "exam-only",
        "include_hidden_tests": bool(include_hidden_tests),
        "pinned_head": pinned_head,
        "files": [e.as_dict() for e in entries],
    }
    manifest["bundle_sha256"] = hashlib.sha256(
        _canonical(manifest).encode("utf-8")
    ).hexdigest()
    return manifest


def _canonical(manifest: dict) -> str:
    body = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def write_bundle(
    root: Path,
    out_path: Path,
    *,
    include_hidden_tests: bool = False,
    pinned_head: str | None = None,
) -> dict:
    """Write a deterministic tar.gz bundle; returns its manifest."""
    root = Path(root)
    manifest = build_manifest(
        root, include_hidden_tests=include_hidden_tests, pinned_head=pinned_head
    )
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_path, "w:gz") as tar:
        _add_bytes(
            tar, MANIFEST_NAME, _canonical_with_digest(manifest).encode("utf-8")
        )
        for entry in manifest["files"]:
            data = (root / entry["path"]).read_bytes()
            _add_bytes(tar, f"{BUNDLE_PREFIX}/{entry['path']}", data)
    return manifest


def _canonical_with_digest(manifest: dict) -> str:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"))


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _check_member_name(name: str) -> None:
    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"unsafe bundle member path: {name!r}")


def read_bundle_manifest(bundle_path: Path) -> dict:
    with tarfile.open(bundle_path, "r:gz") as tar:
        member = tar.getmember(MANIFEST_NAME)
        raw = tar.extractfile(member)
        if raw is None:
            raise ValueError("bundle manifest is not a regular file")
        return json.loads(raw.read().decode("utf-8"))


def verify_bundle(bundle_path: Path) -> dict:
    """Verify a bundle against its embedded manifest; return manifest.

    Raises ValueError on any mismatch: digest, missing/extra member,
    per-file hash/size, or an unsafe/link member.
    """
    manifest = read_bundle_manifest(bundle_path)
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError(f"unsupported manifest format: {manifest.get('format')!r}")
    expected_digest = hashlib.sha256(_canonical(manifest).encode("utf-8")).hexdigest()
    if manifest.get("bundle_sha256") != expected_digest:
        raise ValueError("bundle digest mismatch: manifest was altered")
    expected = {e["path"]: e for e in manifest["files"]}
    seen: dict[str, dict] = {}
    with tarfile.open(bundle_path, "r:gz") as tar:
        for member in tar.getmembers():
            _check_member_name(member.name)
            if member.issym() or member.islnk():
                raise ValueError(f"link member refused: {member.name}")
            if member.name == MANIFEST_NAME:
                continue
            prefix = BUNDLE_PREFIX + "/"
            if not member.name.startswith(prefix):
                raise ValueError(f"member outside bundle prefix: {member.name}")
            rel = member.name[len(prefix):]
            if rel not in expected:
                raise ValueError(f"unmanifested member in bundle: {rel}")
            raw = tar.extractfile(member)
            if raw is None:
                raise ValueError(f"member is not a regular file: {member.name}")
            data = raw.read()
            entry = expected[rel]
            if len(data) != entry["size"] or (
                hashlib.sha256(data).hexdigest() != entry["sha256"]
            ):
                raise ValueError(f"hash/size mismatch for {rel}")
            seen[rel] = entry
    missing = sorted(set(expected) - set(seen))
    if missing:
        raise ValueError(f"bundle missing manifested files: {missing}")
    if manifest["placement"] == "exam-only":
        leaked = [p for p in expected if classify(p) == TIER_SECRET]
        if leaked:
            raise ValueError(f"exam-only bundle contains secret-tier files: {leaked}")
    return manifest


def extract_bundle(bundle_path: Path, dest: Path) -> dict:
    """Verify, then extract the held-out files under *dest*."""
    manifest = verify_bundle(bundle_path)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    prefix = BUNDLE_PREFIX + "/"
    with tarfile.open(bundle_path, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name == MANIFEST_NAME or not member.isfile():
                continue
            rel = member.name[len(prefix):]
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            raw = tar.extractfile(member)
            if raw is None:  # pragma: no cover - verify_bundle checked
                raise ValueError(f"member is not a regular file: {member.name}")
            target.write_bytes(raw.read())
    return manifest


def check_pinned_head(repo: Path, head: str) -> str:
    """Return the full sha of *head* in *repo*, or raise ValueError.

    This is the target-side availability check for blocker D3: the
    receiving host's repo must already hold the pinned screening head
    before a bundle is shipped to it, because prepare_worktree clones
    the local repo and checks that head out.
    """
    repo = Path(repo)
    if not (repo / ".git").exists():
        raise ValueError(f"not a git checkout: {repo}")
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{head}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"pinned head {head!r} not present in {repo}")
    return proc.stdout.strip()
