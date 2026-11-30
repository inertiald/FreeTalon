from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.fleet.cluster_config import (
    FLAG_ENV,
    ConflictError,
    DirectoryTransport,
    DisabledError,
    InMemoryTransport,
    QuorumCluster,
    QuorumError,
    Replica,
)

MEMBERS = ["freetalon-8abf", "freetalon-77fa", "freetalon-ccb0"]


def _cluster(transport, self_id=MEMBERS[0]) -> QuorumCluster:
    return QuorumCluster(MEMBERS, self_id, transport)


class ReplicaTests(unittest.TestCase):
    def test_roundtrip_and_checksum(self):
        replica = Replica(version=3, writer="n1", updated_at=1.5, data={"a": 1})
        loaded = Replica.from_json(replica.to_json())
        self.assertEqual(loaded, replica)
        self.assertEqual(loaded.checksum, replica.checksum)

    def test_tampered_replica_rejected(self):
        replica = Replica(version=1, writer="n1", updated_at=0.0, data={"a": 1})
        text = replica.to_json().replace('"a": 1', '"a": 2')
        with self.assertRaises(ConflictError):
            Replica.from_json(text)


class QuorumWriteTests(unittest.TestCase):
    def setUp(self):
        self.transport = InMemoryTransport()
        self.cluster = _cluster(self.transport)

    def test_write_refused_when_flag_off(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(DisabledError):
                self.cluster.write({"k": "v"})

    def test_write_then_read_roundtrip(self):
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            written = self.cluster.write({"mode": "fleet"})
            self.assertEqual(written.version, 1)
            read_back = _cluster(self.transport, MEMBERS[2]).read()
            self.assertEqual(read_back.data, {"mode": "fleet"})
            second = self.cluster.write({"mode": "fleet2"})
            self.assertEqual(second.version, 2)

    def test_any_member_can_coordinate(self):
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            _cluster(self.transport, MEMBERS[1]).write({"from": "77fa"})
            _cluster(self.transport, MEMBERS[2]).write({"from": "ccb0"})
            result = _cluster(self.transport, MEMBERS[0]).read()
            self.assertEqual(result.version, 2)
            self.assertEqual(result.data, {"from": "ccb0"})
            self.assertEqual(result.writer, MEMBERS[2])

    def test_write_refused_below_quorum(self):
        self.transport.down = {MEMBERS[1], MEMBERS[2]}
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            with self.assertRaises(QuorumError):
                self.cluster.write({"k": "v"})

    def test_read_survives_one_member_down(self):
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            self.cluster.write({"k": "v"})
        self.transport.down = {MEMBERS[2]}
        self.assertEqual(self.cluster.read().data, {"k": "v"})

    def test_read_refused_below_quorum(self):
        self.transport.down = {MEMBERS[1], MEMBERS[2]}
        with self.assertRaises(QuorumError):
            self.cluster.read()

    def test_two_member_set_rejected(self):
        with self.assertRaises(ValueError):
            QuorumCluster(MEMBERS[:2], MEMBERS[0], InMemoryTransport())

    def test_conflicting_same_version_detected(self):
        left = Replica(version=5, writer="a", updated_at=0.0, data={"x": 1})
        right = Replica(version=5, writer="b", updated_at=0.0, data={"x": 2})
        self.transport.store = {MEMBERS[0]: left, MEMBERS[1]: right, MEMBERS[2]: left}
        with self.assertRaises(ConflictError):
            self.cluster.read()

    def test_sync_converges_stale_member(self):
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            self.transport.down = {MEMBERS[2]}
            self.cluster.write({"k": "v1"})
            self.cluster.write({"k": "v2"})
            self.transport.down = set()
            updated = self.cluster.sync()
            self.assertEqual(updated, 1)
            stale_view = _cluster(self.transport, MEMBERS[2]).read()
            self.assertEqual(stale_view.version, 2)
            self.assertEqual(stale_view.data, {"k": "v2"})


class DirectoryTransportTests(unittest.TestCase):
    def test_three_replica_end_to_end_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots = {name: Path(tmp) / name for name in MEMBERS}
            for root in roots.values():
                root.mkdir()
            transport = DirectoryTransport(roots)
            with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
                _cluster(transport, MEMBERS[0]).write({"site": "lab"})
                _cluster(transport, MEMBERS[2]).write({"site": "lab2"})
            for name in MEMBERS:
                on_disk = Replica.from_json(
                    (roots[name] / "cluster-config.json").read_text()
                )
                self.assertEqual(on_disk.version, 2)
                self.assertEqual(on_disk.data, {"site": "lab2"})
            self.assertEqual(_cluster(transport, MEMBERS[1]).read().version, 2)


if __name__ == "__main__":
    unittest.main()
