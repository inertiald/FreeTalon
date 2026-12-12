"""Sealed holdout handling (design sections 1.6 and 5 item 2).

The design fixes the rules, not the mechanism; this build pass
chooses: holdout fixtures are stored in the repo ONLY as ciphertext
(``holdout.sealed.json``) plus a manifest carrying fixture ids,
categories, severities, and the SHA-256 of each plaintext -- never
fixture contents. The key lives outside the repo in a 0600 file the
gate-tuning loop never reads (default
``/home/seeker/freetalon-workspace/stewbert/calibration-holdout.key``,
overridable via ``FREETALON_CALIBRATION_HOLDOUT_KEY``). Cipher: a
SHA-256 counter-mode keystream XOR -- adequate for sealing an exam
from the tuning loop, which is the stated threat; it is not a
substitute for real encryption against a key holder.

Rules enforced here (design 1.6):
- no holdout fixture may be copied into dev (``assert_no_dev_leak``);
- a disclosed holdout fixture is retired to dev and must be replaced
  with a fresh fixture of the same category before the next holdout
  run (``rotate_disclosed`` refuses to shrink the set silently);
- holdout detail is reported by fixture id and category only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any

from .schema import Fixture

_KEY_ENV = "FREETALON_CALIBRATION_HOLDOUT_KEY"
_DEFAULT_KEY_PATH = Path(
    "/home/seeker/freetalon-workspace/stewbert/calibration-holdout.key")


def key_path() -> Path:
    override = os.environ.get(_KEY_ENV)
    return Path(override) if override else _DEFAULT_KEY_PATH


def load_or_create_key() -> bytes:
    path = key_path()
    if path.exists():
        return path.read_bytes().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32).encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(
            key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


def _xor(data: bytes, stream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, stream))


def seal_fixtures(fixtures: list[Fixture], key: bytes) -> dict[str, Any]:
    """Seal fixtures into the committable holdout blob + manifest."""
    entries = []
    manifest = []
    for fx in fixtures:
        if fx.split != "holdout":
            raise ValueError(f"{fx.fixture_id}: seal requires split=holdout")
        plain = json.dumps(fx.to_dict(), sort_keys=True).encode("utf-8")
        nonce = secrets.token_bytes(16)
        cipher = _xor(plain, _keystream(key, nonce, len(plain)))
        entries.append({
            "fixture_id": fx.fixture_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(cipher).decode("ascii"),
        })
        manifest.append({
            "fixture_id": fx.fixture_id,
            "gate_id": fx.gate_id,
            "failure_category": fx.failure_category,
            "severity": fx.severity,
            "plaintext_sha256": hashlib.sha256(plain).hexdigest(),
        })
    return {"version": 1, "entries": entries, "manifest": manifest}


def unseal_fixtures(blob: dict[str, Any], key: bytes) -> list[Fixture]:
    fixtures = []
    manifest = {m["fixture_id"]: m for m in blob.get("manifest") or []}
    for entry in blob.get("entries") or []:
        nonce = base64.b64decode(entry["nonce"])
        cipher = base64.b64decode(entry["ciphertext"])
        plain = _xor(cipher, _keystream(key, nonce, len(cipher)))
        digest = hashlib.sha256(plain).hexdigest()
        expected = (manifest.get(entry["fixture_id"]) or {}).get(
            "plaintext_sha256")
        if expected and digest != expected:
            raise ValueError(
                f"holdout fixture {entry['fixture_id']}: sha256 mismatch "
                "(wrong key or tampered blob)")
        fixtures.append(Fixture.from_dict(json.loads(plain.decode("utf-8"))))
    return fixtures


def assert_no_dev_leak(
    dev_fixtures: list[Fixture], blob: dict[str, Any]
) -> None:
    """No holdout fixture id or content may appear in the dev split."""
    holdout_ids = {e["fixture_id"] for e in blob.get("entries") or []}
    leaked = holdout_ids & {fx.fixture_id for fx in dev_fixtures}
    if leaked:
        raise ValueError(f"holdout fixtures leaked into dev: {sorted(leaked)}")


def rotate_disclosed(
    blob: dict[str, Any],
    key: bytes,
    disclosed_id: str,
    replacement: Fixture,
) -> tuple[dict[str, Any], Fixture]:
    """Retire a disclosed holdout fixture to dev; add its replacement.

    Design 1.6: a disclosed fixture is retired to dev and replaced
    with a fresh fixture of the same category before the next holdout
    run. A holdout that only shrinks is a finding, so this function
    refuses a replacement of a different category.
    """
    fixtures = unseal_fixtures(blob, key)
    by_id = {fx.fixture_id: fx for fx in fixtures}
    if disclosed_id not in by_id:
        raise ValueError(f"{disclosed_id}: not in holdout")
    retired = by_id.pop(disclosed_id)
    if replacement.failure_category != retired.failure_category:
        raise ValueError(
            f"replacement category {replacement.failure_category!r} != "
            f"disclosed category {retired.failure_category!r}")
    if replacement.split != "holdout":
        raise ValueError("replacement must carry split=holdout")
    retired.split = "dev"
    new_blob = seal_fixtures([*by_id.values(), replacement], key)
    return new_blob, retired
