"""Screening results collection (portability remediation slice S5).

The 2026-11-30 screening-portability audit (blockers F1-F4) found that
screening outputs are local-filesystem only, with NO collection step:

* F1: run records, tallies and logs sit under the producing host's own
  workspace until someone fetches them by hand -- in contrast to
  ``tools/run-suite-gate.sh``, which scp-collects shard logs back to a
  per-run directory on the collection point and aggregates them.
* F2: run state (state DB, runs/ tree) is shared mutable state under
  one workspace; whose state wins on collection is undefined.
* F3: result filenames encode only task/head/run-index
  (``results/{task}-{head8}-run{idx}.json``), with no host identity --
  the same head screened on two hosts produces identically named,
  indistinguishable records that overwrite on naive collection.
* F4: cross-check / anchor accounting reads the local runs tree, so it
  must run where the run happened, or the runs tree must be collected
  with the results.

This module is slice S5. It provides the collection half, mirroring
S3's distribution half in shape:

* :func:`enrich_run_record` -- the host-tagged run record: a copy of a
  ``_heldout_common.write_run_record`` record carrying the producing
  host's ``host_id`` (from the S1 :class:`ScreeningHostProfile`), with
  the absolute ``worktree`` path reduced to its basename so a record
  never embeds a host-absolute path.
* :func:`write_results_bundle` -- a deterministic tar.gz bundle of a
  results directory (run records ``*.json`` plus optional tally files
  ``*.tally``), carrying a sha256 manifest in exactly S3's shape:
  format version, host identity, screening head, and a sorted
  per-file list (path, sha256, size, kind). The bundle digest covers
  the canonical manifest, so any change to contents, host identity or
  screening head changes the digest.
* :func:`verify_results_bundle` -- verify-before-ingest: rejects an
  altered manifest (digest mismatch), missing or extra members,
  per-file hash/size mismatch, link members, absolute or ``..``
  member paths, and members outside the bundle prefix. Ingest never
  happens for an unverified bundle.
* :func:`ingest_bundle` -- verified extraction into a collection
  point laid out as ``<collection>/<host_id>/<relpath>``, so records
  from different hosts can never overwrite each other (F3). Ingesting
  a file that already exists with different bytes is an error;
  re-ingesting identical bytes is idempotent.
* :func:`aggregate_collected` -- the suite-gate-style aggregate step:
  sums score tallies over every ingested host tree, grouped by host
  and task, and flags duplicate (host, task, head, run_index) records
  instead of silently double-counting them (F2: collected state is
  read-only evidence; nothing here merges state DBs or runs trees).

No seeker7-absolute paths: the manifest carries host identity
(``host_id`` and the profile's Ollama model name) only -- never a
workspace, repo or held-out path. No Ollama/GPU assumption: nothing
here contacts a model, a GPU, or a network. Transport is deliberately
unspecified, exactly as in S3: the bundle is a single file plus its
digest; scp over the fleet-control key, the signed-bundle publisher,
or a manual copy all work, and the collection point is wherever the
operator runs :func:`ingest_bundle`.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path, PurePosixPath

from .host_profile import ScreeningHostProfile

RESULTS_MANIFEST_NAME = "results-manifest.json"
RESULTS_MANIFEST_FORMAT = 1
RESULTS_BUNDLE_PREFIX = "results"

KIND_RUN_RECORD = "run-record"
KIND_TALLY = "tally"

# Runtime state is never collected: worktrees, nested results trees,
# caches. A results bundle is evidence (records + tallies), not state.
EXCLUDED_DIRS = {"worktrees", "results", "__pycache__", ".git"}


def classify_result(relpath: str) -> str:
    """Return the collection kind for a results-relative path."""
    if relpath.endswith(".json"):
        return KIND_RUN_RECORD
    if relpath.endswith(".tally"):
        return KIND_TALLY
    raise ValueError(f"uncollectable results file: {relpath!r}")


def is_excluded_result(relpath: str) -> bool:
    parts = PurePosixPath(relpath).parts
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    return relpath.endswith(".pyc")


def enrich_run_record(record: dict, profile: ScreeningHostProfile) -> dict:
    """Return a host-tagged copy of a run record (blocker F3).

    Adds ``host_id`` from the S1 profile and reduces an absolute
    ``worktree`` value to its basename, so the enriched record carries
    no host-absolute path. The input record is not mutated.
    """
    enriched = dict(record)
    enriched["host_id"] = profile.host_id
    worktree = enriched.get("worktree")
    if isinstance(worktree, str) and worktree:
        enriched["worktree"] = PurePosixPath(worktree.replace("\\", "/")).name
    return enriched


def iter_result_files(root: Path) -> list[Path]:
    """All collectable files under *root*, sorted, symlinks refused."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"results dir not found: {root}")
    found: list[Path] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if is_excluded_result(rel):
            continue
        if path.is_symlink():
            raise ValueError(f"symlink in results dir refused: {rel}")
        if path.is_file():
            classify_result(rel)  # raises on uncollectable suffixes
            found.append(path)
    return found


def _canonical(manifest: dict) -> str:
    body = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _canonical_with_digest(manifest: dict) -> str:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"))


def build_results_manifest(
    root: Path,
    profile: ScreeningHostProfile,
    *,
    screening_head: str | None = None,
) -> dict:
    """Build the manifest dict for the bundle that would be collected.

    Every run record is validated before it is manifested: it must be
    a JSON object whose ``host_id`` (if present) matches the profile,
    and records are re-serialised in enriched, host-tagged form by
    :func:`write_results_bundle`, so what is manifested is exactly
    what ships.
    """
    root = Path(root)
    entries = []
    for path in iter_result_files(root):
        rel = path.relative_to(root).as_posix()
        data = _ship_bytes(path, profile)
        entries.append(
            {
                "path": rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "kind": classify_result(rel),
            }
        )
    if not entries:
        raise ValueError(f"no collectable results under {root}")
    manifest: dict = {
        "format": RESULTS_MANIFEST_FORMAT,
        "host_id": profile.host_id,
        "ollama_model": profile.ollama_model,
        "screening_head": screening_head,
        "files": entries,
    }
    manifest["bundle_sha256"] = hashlib.sha256(
        _canonical(manifest).encode("utf-8")
    ).hexdigest()
    return manifest


def _ship_bytes(path: Path, profile: ScreeningHostProfile) -> bytes:
    """The exact bytes a file ships as.

    Run records ship in enriched host-tagged form (canonical JSON:
    sorted keys, trailing newline); every other collectable file ships
    verbatim. A run record naming a different host than the profile is
    refused -- misattributed evidence is worse than no evidence.
    """
    raw = path.read_bytes()
    if classify_result(path.name) != KIND_RUN_RECORD or not path.name.endswith(".json"):
        return raw
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"run record is not valid JSON: {path.name}: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"run record is not a JSON object: {path.name}")
    claimed = record.get("host_id")
    if claimed is not None and claimed != profile.host_id:
        raise ValueError(
            f"run record host_id {claimed!r} != profile host {profile.host_id!r}: "
            f"{path.name}"
        )
    enriched = enrich_run_record(record, profile)
    return (json.dumps(enriched, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def write_results_bundle(
    root: Path,
    out_path: Path,
    profile: ScreeningHostProfile,
    *,
    screening_head: str | None = None,
) -> dict:
    """Write a deterministic tar.gz results bundle; returns manifest."""
    root = Path(root)
    manifest = build_results_manifest(root, profile, screening_head=screening_head)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_path, "w:gz") as tar:
        _add_bytes(
            tar,
            RESULTS_MANIFEST_NAME,
            _canonical_with_digest(manifest).encode("utf-8"),
        )
        for entry in manifest["files"]:
            data = _ship_bytes(root / entry["path"], profile)
            _add_bytes(tar, f"{RESULTS_BUNDLE_PREFIX}/{entry['path']}", data)
    return manifest


def read_results_manifest(bundle_path: Path) -> dict:
    with tarfile.open(bundle_path, "r:gz") as tar:
        member = tar.getmember(RESULTS_MANIFEST_NAME)
        raw = tar.extractfile(member)
        if raw is None:
            raise ValueError("results manifest is not a regular file")
        return json.loads(raw.read().decode("utf-8"))


def _check_member_name(name: str) -> None:
    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"unsafe bundle member path: {name!r}")


def verify_results_bundle(bundle_path: Path) -> dict:
    """Verify a results bundle against its manifest; return manifest.

    Raises ValueError on any mismatch: digest, missing/extra member,
    per-file hash/size, an unsafe/link member, or a run record whose
    embedded host_id disagrees with the manifest's host identity.
    """
    manifest = read_results_manifest(bundle_path)
    if manifest.get("format") != RESULTS_MANIFEST_FORMAT:
        raise ValueError(
            f"unsupported results manifest format: {manifest.get('format')!r}"
        )
    if not manifest.get("host_id"):
        raise ValueError("results manifest carries no host_id")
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
            if member.name == RESULTS_MANIFEST_NAME:
                continue
            prefix = RESULTS_BUNDLE_PREFIX + "/"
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
            if entry["kind"] == KIND_RUN_RECORD:
                record = json.loads(data.decode("utf-8"))
                if record.get("host_id") != manifest["host_id"]:
                    raise ValueError(
                        f"run record host_id != manifest host_id: {rel}"
                    )
            seen[rel] = entry
    missing = sorted(set(expected) - set(seen))
    if missing:
        raise ValueError(f"bundle missing manifested files: {missing}")
    return manifest


def ingest_bundle(bundle_path: Path, collection_dir: Path) -> dict:
    """Verify, then ingest a results bundle under *collection_dir*.

    Files land at ``<collection_dir>/<host_id>/<relpath>`` so hosts
    can never overwrite each other (F3). An existing file with
    different bytes is an error; identical bytes are idempotent.
    Returns the verified manifest.
    """
    manifest = verify_results_bundle(bundle_path)
    host_dir = Path(collection_dir) / manifest["host_id"]
    prefix = RESULTS_BUNDLE_PREFIX + "/"
    with tarfile.open(bundle_path, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name == RESULTS_MANIFEST_NAME or not member.isfile():
                continue
            rel = member.name[len(prefix):]
            raw = tar.extractfile(member)
            if raw is None:  # pragma: no cover - verify checked
                raise ValueError(f"member is not a regular file: {member.name}")
            data = raw.read()
            target = host_dir / rel
            if target.exists() and target.read_bytes() != data:
                raise ValueError(
                    f"collected file already exists with different bytes: "
                    f"{manifest['host_id']}/{rel}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return manifest


def aggregate_collected(collection_dir: Path) -> dict:
    """Aggregate score tallies over every ingested host tree.

    Returns a deterministic dict: per-host and overall run counts and
    score sums (total/passed) grouped by task, plus a sorted list of
    duplicate (host, task, head, run_index) keys -- duplicates are
    reported, never silently double-counted: the first record in
    sorted path order wins and later ones are listed as duplicates.
    Cross-check tooling can run against this collected tree exactly as
    it ran against a local results dir (F4).
    """
    collection_dir = Path(collection_dir)
    hosts: dict[str, dict] = {}
    duplicates: list[str] = []
    seen_keys: set[tuple[str, str, str, object]] = set()
    if collection_dir.is_dir():
        for host_dir in sorted(p for p in collection_dir.iterdir() if p.is_dir()):
            agg = {"runs": 0, "score_total": 0, "score_passed": 0, "tasks": {}}
            for path in sorted(host_dir.rglob("*.json")):
                record = json.loads(path.read_text(encoding="utf-8"))
                key = (
                    host_dir.name,
                    str(record.get("task")),
                    str(record.get("head")),
                    record.get("run_index"),
                )
                if key in seen_keys:
                    duplicates.append("/".join(key[:3]) + f"/run{key[3]}")
                    continue
                seen_keys.add(key)
                score = record.get("score") or {}
                total = int(score.get("total", 0))
                passed = int(score.get("passed", 0))
                agg["runs"] += 1
                agg["score_total"] += total
                agg["score_passed"] += passed
                task_agg = agg["tasks"].setdefault(
                    str(record.get("task")),
                    {"runs": 0, "score_total": 0, "score_passed": 0},
                )
                task_agg["runs"] += 1
                task_agg["score_total"] += total
                task_agg["score_passed"] += passed
            hosts[host_dir.name] = agg
    overall = {"runs": 0, "score_total": 0, "score_passed": 0}
    for agg in hosts.values():
        for field in overall:
            overall[field] += agg[field]
    return {"hosts": hosts, "overall": overall, "duplicates": sorted(duplicates)}
