"""Tests for freetalon.installpath.tokens (QR bootstrap capabilities).

Mirrors the pairing-store test discipline: an injected clock drives
every time-based assertion, and the on-disk file is inspected
directly — a plaintext token or credential in the store file is a
test failure, not a style issue.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from freetalon.installpath.tokens import (
    STATUS_CLAIMED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    STATUS_UNKNOWN,
    MobileTokenStore,
    StoreCorruptError,
    TokenAlreadyClaimed,
    TokenExpired,
    TokenNotFound,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class MobileTokenStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "mobile-store.json"
        self.clock = FakeClock()
        self.store = MobileTokenStore(self.path, ttl_seconds=600, now_fn=self.clock)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mint_then_peek_is_pending_and_does_not_burn(self):
        token = self.store.mint()
        self.assertEqual(len(token), 32)
        self.assertEqual(self.store.peek(token), STATUS_PENDING)
        self.assertEqual(self.store.peek(token), STATUS_PENDING)

    def test_peek_unknown_token(self):
        self.assertEqual(self.store.peek("0" * 32), STATUS_UNKNOWN)
        self.assertEqual(self.store.peek(""), STATUS_UNKNOWN)

    def test_claim_returns_credential_and_burns(self):
        token = self.store.mint()
        credential = self.store.claim(token, device_label="Pixel")
        self.assertEqual(len(credential), 64)
        self.assertEqual(self.store.peek(token), STATUS_CLAIMED)
        with self.assertRaises(TokenAlreadyClaimed):
            self.store.claim(token)
        device = self.store.authenticate(credential)
        self.assertIsNotNone(device)
        self.assertEqual(device["label"], "Pixel")

    def test_claim_unknown_raises(self):
        with self.assertRaises(TokenNotFound):
            self.store.claim("f" * 32)

    def test_expiry_is_lazy_and_terminal(self):
        token = self.store.mint()
        self.clock.advance(601)
        self.assertEqual(self.store.peek(token), STATUS_EXPIRED)
        with self.assertRaises(TokenExpired):
            self.store.claim(token)
        self.assertEqual(self.store.peek(token), STATUS_EXPIRED)

    def test_custom_ttl(self):
        store = MobileTokenStore(self.path, ttl_seconds=5, now_fn=self.clock)
        token = store.mint()
        self.clock.advance(6)
        self.assertEqual(store.peek(token), STATUS_EXPIRED)

    def test_revoke_kills_credential(self):
        token = self.store.mint()
        credential = self.store.claim(token)
        device = self.store.authenticate(credential)
        self.assertTrue(self.store.revoke(device["id"]))
        self.assertIsNone(self.store.authenticate(credential))
        self.assertFalse(self.store.revoke(device["id"]))

    def test_authenticate_rejects_garbage(self):
        self.assertIsNone(self.store.authenticate(""))
        self.assertIsNone(self.store.authenticate("z" * 64))

    def test_store_file_is_0600_and_hash_only(self):
        token = self.store.mint()
        credential = self.store.claim(token)
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(token, raw)
        self.assertNotIn(credential, raw)
        data = json.loads(raw)
        self.assertEqual(set(data), {"version", "tokens", "devices"})
        # Tokens are keyed by their SHA-256 hash — the key is the hash.
        for key in data["tokens"]:
            self.assertEqual(len(key), 64)
            int(key, 16)

    def test_state_survives_reopen(self):
        token = self.store.mint()
        credential = self.store.claim(token)
        reopened = MobileTokenStore(self.path, ttl_seconds=600, now_fn=self.clock)
        self.assertEqual(reopened.peek(token), STATUS_CLAIMED)
        self.assertIsNotNone(reopened.authenticate(credential))

    def test_two_instances_share_the_file(self):
        # Production topology: the dashboard process mints, the
        # module-server process claims. Neither may rely on state it
        # loaded at construction.
        minter = MobileTokenStore(self.path, ttl_seconds=600, now_fn=self.clock)
        claimer = MobileTokenStore(self.path, ttl_seconds=600, now_fn=self.clock)
        token = minter.mint()
        self.assertEqual(claimer.peek(token), STATUS_PENDING)
        credential = claimer.claim(token)
        self.assertIsNotNone(minter.authenticate(credential))
        self.assertEqual(minter.peek(token), STATUS_CLAIMED)

    def test_list_devices_excludes_revoked(self):
        credential = self.store.claim(self.store.mint(), device_label="A")
        self.store.claim(self.store.mint(), device_label="B")
        devices = self.store.list_devices()
        self.assertEqual(len(devices), 2)
        victim = self.store.authenticate(credential)
        self.store.revoke(victim["id"])
        self.assertEqual(len(self.store.list_devices()), 1)

    def test_corrupt_store_raises_and_is_not_wiped(self):
        # The store loads at construction and fails closed: a corrupt
        # file is a startup error, never a silent reset.
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(StoreCorruptError):
            MobileTokenStore(self.path, now_fn=self.clock)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{not json")

    def test_wrong_shape_store_raises(self):
        self.path.write_text('{"tokens": []}', encoding="utf-8")
        with self.assertRaises(StoreCorruptError):
            MobileTokenStore(self.path, now_fn=self.clock)


if __name__ == "__main__":
    unittest.main()
