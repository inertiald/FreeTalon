"""One-time mobile bootstrap tokens + device credentials.

The trust design is in docs/install-pathway-design.md §4; the short
version: the QR on the desktop dashboard carries a token that is a
*bootstrap capability*, not a credential. It is single-use, lives
600 s by default, and the store keeps only its SHA-256 hash — a
leaked store file hands out no live tokens. Claiming burns the token
and issues a long-lived device credential (also stored hashed,
revocable), which is what the mobile module actually authenticates
with afterwards.

The persistence discipline is the pairing store's (freetalon/pairing
CONTRACT.md): one JSON file, every mutation written atomically via a
0600 temp file + fsync + os.replace, lazy expiry on every operation,
and every time read through the injected ``now_fn`` clock seam so
tests control time. A corrupt store raises; it is never silently
reset (a reset would resurrect burned tokens).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

STATUS_PENDING = "pending"
STATUS_CLAIMED = "claimed"
STATUS_EXPIRED = "expired"
STATUS_UNKNOWN = "unknown"

DEFAULT_TTL_SECONDS = 600


class MobileTokenError(Exception):
    """Base for every error this module raises."""


class TokenNotFound(MobileTokenError):
    """The presented token names no record."""


class TokenExpired(MobileTokenError):
    """The token's TTL passed before it was claimed."""


class TokenAlreadyClaimed(MobileTokenError):
    """The token was already burned by a claim."""


class StoreCorruptError(MobileTokenError):
    """The store file exists but cannot be read as a store."""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def default_store_path() -> Path:
    """$FREETALON_WORKSPACE/mobile-store.json, else the operator default.

    Mirrors the pairing store's derivation: operator data never lives
    in the repo.
    """
    workspace = os.environ.get("FREETALON_WORKSPACE")
    base = Path(workspace) if workspace else Path.home() / "freetalon-workspace"
    return base / "mobile-store.json"


class MobileTokenStore:
    """Bootstrap tokens and the device credentials they mint."""

    def __init__(
        self,
        path: str | Path,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._path = Path(path)
        self._ttl = ttl_seconds
        self._now = now_fn
        self._lock = threading.Lock()
        self._state = self._load()

    # -- persistence ------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"version": 1, "tokens": {}, "devices": {}}
        try:
            state = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StoreCorruptError(
                f"mobile token store at {self._path} is unreadable"
            ) from exc
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("tokens"), dict)
            or not isinstance(state.get("devices"), dict)
        ):
            raise StoreCorruptError(
                f"mobile token store at {self._path} has the wrong shape"
            )
        return state

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self._path.parent), prefix=".mobile-store-", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh, indent=1, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _reload(self) -> None:
        """Re-read the store file (caller holds the lock).

        Two processes share this file by design — the desktop
        dashboard mints tokens, the LAN module server claims them —
        so every public operation starts from the on-disk state
        instead of trusting what this process loaded at startup. The
        file is tiny and operations are human-rate; the reload is
        the coherence mechanism. A simultaneous mint and claim in two
        processes can still interleave last-writer-wins; at this
        scale that costs one re-scan of a fresh QR, never a
        credential.
        """
        self._state = self._load()

    # -- expiry -----------------------------------------------------------

    def _refresh(self) -> bool:
        """Lazily expire pending tokens; True if anything changed."""
        now = self._now()
        changed = False
        for record in self._state["tokens"].values():
            if (
                record["claimed_at"] is None
                and not record["expired"]
                and now >= record["expires_at"]
            ):
                record["expired"] = True
                changed = True
        return changed

    def _status(self, record: dict[str, Any]) -> str:
        if record["claimed_at"] is not None:
            return STATUS_CLAIMED
        if record["expired"]:
            return STATUS_EXPIRED
        return STATUS_PENDING

    # -- tokens -----------------------------------------------------------

    def mint(self) -> str:
        """Create a fresh bootstrap token; returns the plaintext once."""
        token = secrets.token_hex(16)
        with self._lock:
            self._reload()
            self._refresh()
            now = self._now()
            self._state["tokens"][_hash(token)] = {
                "created_at": now,
                "expires_at": now + self._ttl,
                "claimed_at": None,
                "expired": False,
            }
            self._save()
        return token

    def peek(self, token: str) -> str:
        """The token's status, without burning it.

        A scanner or browser prefetch hits this; only claim() burns.
        Unknown tokens report STATUS_UNKNOWN — the bootstrap page
        shows the same "no longer valid" state for unknown, expired,
        and claimed, so peek is not an existence oracle beyond what
        the page itself reveals.
        """
        if not isinstance(token, str) or not token:
            return STATUS_UNKNOWN
        with self._lock:
            self._reload()
            changed = self._refresh()
            if changed:
                self._save()
            record = self._state["tokens"].get(_hash(token))
            if record is None:
                return STATUS_UNKNOWN
            return self._status(record)

    def claim(self, token: str, device_label: str | None = None) -> str:
        """Burn a pending token; return a new device credential.

        The credential is returned exactly once (the server sets it
        as a cookie in the claim response); only its hash is stored.
        """
        if not isinstance(token, str) or not token:
            raise TokenNotFound("no such token")
        with self._lock:
            self._reload()
            self._refresh()
            record = self._state["tokens"].get(_hash(token))
            if record is None:
                raise TokenNotFound("no such token")
            status = self._status(record)
            if status == STATUS_CLAIMED:
                raise TokenAlreadyClaimed("token already claimed")
            if status == STATUS_EXPIRED:
                raise TokenExpired("token expired")
            credential = secrets.token_hex(32)
            cred_hash = _hash(credential)
            now = self._now()
            record["claimed_at"] = now
            next_seq = max(
                (
                    rec["seq"]
                    for rec in self._state["devices"].values()
                    if isinstance(rec.get("seq"), int)
                ),
                default=-1,
            ) + 1
            self._state["devices"][cred_hash] = {
                "created_at": now,
                "seq": next_seq,
                "label": device_label,
                "revoked": False,
            }
            self._save()
            return credential

    # -- device credentials -------------------------------------------------

    def authenticate(self, credential: str) -> dict[str, Any] | None:
        """Public view of the device for a credential, or None."""
        if not isinstance(credential, str) or not credential:
            return None
        with self._lock:
            self._reload()
            cred_hash = _hash(credential)
            record = self._state["devices"].get(cred_hash)
            if record is None or record["revoked"]:
                return None
            return self._device_view(cred_hash, record)

    def revoke(self, device_id: str) -> bool:
        """Revoke by the public device id from list_devices()."""
        with self._lock:
            self._reload()
            for cred_hash, record in self._state["devices"].items():
                if cred_hash[:12] == device_id and not record["revoked"]:
                    record["revoked"] = True
                    self._save()
                    return True
            return False

    def list_devices(self) -> list[dict[str, Any]]:
        """The live (non-revoked) devices, oldest first (tie-broken by claim order)."""
        with self._lock:
            self._reload()
            return [
                self._device_view(cred_hash, record)
                for cred_hash, record in sorted(
                    self._state["devices"].items(),
                    key=lambda item: (
                        item[1]["created_at"],
                        item[1]["seq"] if isinstance(item[1].get("seq"), int) else float("inf"),
                        item[0],
                    ),
                )
                if not record["revoked"]
            ]

    @staticmethod
    def _device_view(cred_hash: str, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": cred_hash[:12],
            "created_at": record["created_at"],
            "label": record["label"],
            "revoked": record["revoked"],
        }