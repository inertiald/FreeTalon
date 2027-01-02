from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from freetalon.fleet.cluster_config import (
    FLAG_ENV,
    HttpPeerTransport,
    QuorumCluster,
    QuorumError,
    Replica,
    ReplicaStore,
    serve_replica,
)

MEMBERS = ["seeker7", "freetalon-8abf", "freetalon-ccb0"]


class HttpTransportCluster:
    """Three real HTTP member servers on ephemeral localhost ports."""

    def __init__(self) -> None:
        self.servers = {}
        self.threads = {}
        self.stores = {}
        endpoints = {}
        for name in MEMBERS:
            store = ReplicaStore()
            server = serve_replica(store, "127.0.0.1", 0)
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.01},
                daemon=True,
            )
            thread.start()
            self.servers[name] = server
            self.threads[name] = thread
            self.stores[name] = store
            endpoints[name] = f"http://127.0.0.1:{server.server_address[1]}"
        self.transport = HttpPeerTransport(endpoints, timeout=2.0)

    def kill(self, name: str) -> None:
        self.servers[name].shutdown()
        self.threads[name].join(timeout=3.0)
        self.servers[name].server_close()

    def revive(self, name: str) -> None:
        server = serve_replica(self.stores[name], "127.0.0.1", 0)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()
        self.servers[name] = server
        self.threads[name] = thread
        port = server.server_address[1]
        self.transport.endpoints[name] = f"http://127.0.0.1:{port}"

    def cluster(self, self_id=MEMBERS[0]) -> QuorumCluster:
        return QuorumCluster(MEMBERS, self_id, self.transport)

    def close(self) -> None:
        for name, server in self.servers.items():
            try:
                server.shutdown()
                self.threads[name].join(timeout=3.0)
                server.server_close()
            except Exception:
                pass


class HttpTransportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = HttpTransportCluster()

    def tearDown(self):
        self.fixture.close()

    def test_fetch_absent_member_returns_none(self):
        self.assertIsNone(self.fixture.transport.fetch(MEMBERS[0]))

    def test_push_fetch_roundtrip_over_http(self):
        replica = Replica(version=1, writer="seeker7", updated_at=1.0,
                          data={"k": "v"})
        self.assertTrue(self.fixture.transport.push(MEMBERS[1], replica))
        self.assertEqual(self.fixture.transport.fetch(MEMBERS[1]), replica)

    def test_fetch_dead_member_raises_connection_error(self):
        self.fixture.kill(MEMBERS[2])
        with self.assertRaises(ConnectionError):
            self.fixture.transport.fetch(MEMBERS[2])
        self.assertFalse(self.fixture.transport.push(
            MEMBERS[2],
            Replica(version=1, writer="x", updated_at=0.0, data={}),
        ))

    def test_quorum_write_read_with_one_member_killed(self):
        cluster = self.fixture.cluster()
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            cluster.write({"phase": "before"})
            self.fixture.kill(MEMBERS[2])
            written = cluster.write({"phase": "during"})
            self.assertEqual(written.version, 2)
            read_back = self.fixture.cluster(MEMBERS[1]).read()
            self.assertEqual(read_back.data, {"phase": "during"})

    def test_write_refused_when_two_members_killed(self):
        cluster = self.fixture.cluster()
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            cluster.write({"phase": "before"})
            self.fixture.kill(MEMBERS[1])
            self.fixture.kill(MEMBERS[2])
            with self.assertRaises(QuorumError):
                cluster.write({"phase": "no-quorum"})

    def test_killed_member_rejoins_and_catches_up_via_sync(self):
        cluster = self.fixture.cluster()
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            cluster.write({"n": 1})
            self.fixture.kill(MEMBERS[2])
            cluster.write({"n": 2})
            cluster.write({"n": 3})
            self.fixture.revive(MEMBERS[2])
            updated = cluster.sync()
            self.assertEqual(updated, 1)
            rejoined = self.fixture.cluster(MEMBERS[2]).read()
            self.assertEqual(rejoined.version, 3)
            self.assertEqual(rejoined.data, {"n": 3})


class ReplicaStoreTests(unittest.TestCase):
    def test_state_file_persistence_and_stale_put_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "cluster-config.json"
            store = ReplicaStore(state)
            store.put(Replica(version=2, writer="a", updated_at=1.0,
                              data={"x": 1}))
            store.put(Replica(version=1, writer="a", updated_at=1.0,
                              data={"x": 0}))
            self.assertEqual(store.get().version, 2)
            reloaded = ReplicaStore(state)
            self.assertEqual(reloaded.get().version, 2)
            self.assertEqual(reloaded.get().data, {"x": 1})


if __name__ == "__main__":
    unittest.main()