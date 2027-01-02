from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from freetalon.fleet.cluster_config import (
    AUTH_SIGNATURE_HEADER,
    AUTH_TIMESTAMP_HEADER,
    FLAG_ENV,
    ConflictError,
    HttpPeerTransport,
    InMemoryTransport,
    QuorumCluster,
    QuorumError,
    Replica,
    ReplicaStore,
    serve_replica,
    sign_replica_request,
)
from freetalon.fleet.cluster_control import (
    MEMBERS_CONFIG_KEY,
    AntiEntropyLoop,
    add_member_config,
    compare_and_swap,
    inspect_cluster,
    main as cluster_control_main,
    remove_member_config,
)
from freetalon.fleet.cluster_member import load_auth_secret

MEMBERS = ["freetalon-8abf", "freetalon-77fa", "freetalon-ccb0"]
LOOPBACK = "127." "0.0.1"


def _start_member_server(
    store: ReplicaStore,
    *,
    auth_secret: str | None = None,
    max_clock_skew_s: float = 60.0,
):
    server = serve_replica(
        store,
        LOOPBACK,
        0,
        auth_secret=auth_secret,
        max_clock_skew_s=max_clock_skew_s,
    )
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    return server, thread, f"http://{LOOPBACK}:{port}"


def _stop_member_server(server, thread) -> None:
    server.shutdown()
    thread.join(timeout=3.0)
    server.server_close()
    if thread.is_alive():
        raise AssertionError("member server thread did not exit after shutdown")


class AuthenticatedHttpReplicaTests(unittest.TestCase):
    def test_hmac_auth_accepts_signed_and_rejects_unsigned_or_stale(self):
        secret = "test-cluster-shared-secret-32bytes"
        store = ReplicaStore()
        server, thread, base_url = _start_member_server(
            store, auth_secret=secret, max_clock_skew_s=10.0
        )
        try:
            # /health stays open for liveness checks
            with urllib.request.urlopen(base_url + "/health", timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"ok")

            # Unsigned GET /replica -> 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base_url + "/replica", timeout=3.0)
            self.assertEqual(ctx.exception.code, 401)

            # Stale timestamp GET /replica -> 401
            stale_ts = f"{time.time() - 120.0:.3f}"
            stale_sig = sign_replica_request(secret, "GET", "/replica", stale_ts, b"")
            stale_req = urllib.request.Request(
                base_url + "/replica",
                headers={
                    AUTH_TIMESTAMP_HEADER: stale_ts,
                    AUTH_SIGNATURE_HEADER: stale_sig,
                },
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(stale_req, timeout=3.0)
            self.assertEqual(ctx2.exception.code, 401)

            # Signed transport PUT + GET succeeds
            transport = HttpPeerTransport({"m1": base_url}, auth_secret=secret)
            self.assertIsNone(transport.fetch("m1"))
            rep = Replica(version=1, writer="m1", updated_at=10.0, data={"k": "v"})
            self.assertTrue(transport.push("m1", rep))
            got = transport.fetch("m1")
            self.assertEqual(got, rep)

            # Wrong secret transport fails push and raises ConnectionError on fetch
            bad = HttpPeerTransport({"m1": base_url}, auth_secret="wrong-secret")
            self.assertFalse(bad.push("m1", rep))
            with self.assertRaises(ConnectionError):
                bad.fetch("m1")
        finally:
            _stop_member_server(server, thread)

    def test_three_node_authenticated_http_quorum_and_anti_entropy(self):
        secret = "fleet-quorum-hmac-key"
        with tempfile.TemporaryDirectory() as tmp:
            stores = {m: ReplicaStore(Path(tmp) / f"{m}.json") for m in MEMBERS}
            servers = {}
            endpoints = {}
            for m in MEMBERS:
                srv, th, url = _start_member_server(stores[m], auth_secret=secret)
                servers[m] = (srv, th)
                endpoints[m] = url
            try:
                transport = HttpPeerTransport(endpoints, auth_secret=secret)
                c0 = QuorumCluster(MEMBERS, MEMBERS[0], transport)
                c2 = QuorumCluster(MEMBERS, MEMBERS[2], transport)

                with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
                    r1 = c0.write({"step": 1})
                    self.assertEqual(r1.version, 1)

                    # Take member 1 offline; quorum (2/3) still allows writes from member 2
                    _stop_member_server(*servers[MEMBERS[1]])
                    del servers[MEMBERS[1]]
                    r2 = c2.write({"step": 2})
                    self.assertEqual(r2.version, 2)

                    degraded = inspect_cluster(c0)
                    self.assertTrue(degraded.has_quorum)
                    self.assertEqual(degraded.reachable_count, 2)
                    self.assertEqual(degraded.unreachable_members, (MEMBERS[1],))

                    # Bring member 1 back on the same port with its persisted v1 state
                    port1 = int(endpoints[MEMBERS[1]].rsplit(":", 1)[1])
                    restarted_store = ReplicaStore(Path(tmp) / f"{MEMBERS[1]}.json")
                    self.assertEqual(restarted_store.get().version, 1)
                    srv1 = serve_replica(restarted_store, LOOPBACK, port1, auth_secret=secret)
                    th1 = threading.Thread(
                        target=srv1.serve_forever,
                        kwargs={"poll_interval": 0.01},
                        daemon=True,
                    )
                    th1.start()
                    servers[MEMBERS[1]] = (srv1, th1)

                    before_sync = inspect_cluster(c0)
                    self.assertEqual(before_sync.stale_members, (MEMBERS[1],))

                    # AntiEntropyLoop converges member 1 to v2
                    loop = AntiEntropyLoop(c2, interval_s=60.0)
                    self.assertEqual(loop.run_once(), 1)
                    self.assertEqual(loop.total_updated, 1)
                    self.assertIsNone(loop.last_error)

                    after_sync = inspect_cluster(c0)
                    self.assertTrue(after_sync.has_quorum)
                    self.assertEqual(after_sync.stale_members, ())
                    self.assertEqual(restarted_store.get().version, 2)
                    self.assertEqual(restarted_store.get().data, {"step": 2})
            finally:
                for srv, th in list(servers.values()):
                    _stop_member_server(srv, th)


class ClusterControlUnitTests(unittest.TestCase):
    def test_inspect_cluster_sub_quorum_and_conflict(self):
        transport = InMemoryTransport()
        cluster = QuorumCluster(MEMBERS, MEMBERS[0], transport)

        # Sub-quorum
        transport.down = {MEMBERS[1], MEMBERS[2]}
        sub = inspect_cluster(cluster)
        self.assertFalse(sub.has_quorum)
        self.assertEqual(sub.reachable_count, 1)
        self.assertEqual(set(sub.unreachable_members), {MEMBERS[1], MEMBERS[2]})

        # Split-brain conflict on same version
        transport.down = set()
        left = Replica(version=4, writer="a", updated_at=1.0, data={"x": 1})
        right = Replica(version=4, writer="b", updated_at=2.0, data={"x": 2})
        transport.store = {MEMBERS[0]: left, MEMBERS[1]: right, MEMBERS[2]: left}
        conf = inspect_cluster(cluster)
        self.assertFalse(conf.has_quorum)
        self.assertIsNotNone(conf.conflict_error)
        self.assertIn("Conflict:", conf.to_markdown())

    def test_compare_and_swap_prevents_lost_update(self):
        transport = InMemoryTransport()
        c0 = QuorumCluster(MEMBERS, MEMBERS[0], transport)
        c1 = QuorumCluster(MEMBERS, MEMBERS[1], transport)
        with mock.patch.dict(os.environ, {FLAG_ENV: "1"}):
            r1 = compare_and_swap(c0, 0, lambda d: {**d, "count": 1})
            self.assertEqual(r1.version, 1)
            r2 = compare_and_swap(c1, 1, lambda d: {**d, "count": d["count"] + 1})
            self.assertEqual(r2.version, 2)
            self.assertEqual(r2.data["count"], 2)
            # Stale expected_version=1 is rejected
            with self.assertRaises(ConflictError):
                compare_and_swap(c0, 1, lambda d: {**d, "count": 99})
            self.assertEqual(c0.read().data["count"], 2)

    def test_replicated_membership_enforces_quorum_floor(self):
        data: dict = {}
        data = add_member_config(data, "n1", "http://10.50.0.10:18711", now=1.0)
        data = add_member_config(data, "n2", "http://10.50.0.11:18711", now=2.0)
        data = add_member_config(data, "n3", "http://10.50.0.12:18711", now=3.0)
        data = add_member_config(data, "n4", "http://10.50.0.13:18711", now=4.0)
        self.assertEqual(len(data[MEMBERS_CONFIG_KEY]), 4)

        with self.assertRaises(ValueError):
            add_member_config(data, "n4", "http://10.50.0.13:18711")
        with self.assertRaises(ValueError):
            add_member_config(data, "n5", "ftp://bad-scheme")

        # Removing 4th member succeeds (3 left)
        data3 = remove_member_config(data, "n4")
        self.assertEqual(len(data3[MEMBERS_CONFIG_KEY]), 3)

        # Removing 3rd member refused (would drop below quorum floor 3)
        with self.assertRaises(QuorumError):
            remove_member_config(data3, "n3")

    def test_secret_loader_and_cli_status_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "cluster.key"
            key_path.write_text("cli-shared-key\n", encoding="utf-8")
            self.assertEqual(load_auth_secret(secret_file=key_path), "cli-shared-key")
            with mock.patch.dict(os.environ, {"TEST_CLUSTER_KEY": "env-key"}):
                self.assertEqual(load_auth_secret(secret_env="TEST_CLUSTER_KEY"), "env-key")

            servers = []
            member_args = []
            for m in MEMBERS:
                srv, th, url = _start_member_server(
                    ReplicaStore(), auth_secret="cli-shared-key"
                )
                servers.append((srv, th))
                member_args.extend(["--member", f"{m}={url}"])
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cluster_control_main(
                        member_args
                        + [
                            "--self-id",
                            MEMBERS[0],
                            "--auth-secret-file",
                            str(key_path),
                            "--format",
                            "json",
                            "status",
                        ]
                    )
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertTrue(parsed["has_quorum"])
                self.assertEqual(parsed["reachable_count"], 3)

                buf_md = io.StringIO()
                with redirect_stdout(buf_md):
                    rc_md = cluster_control_main(
                        member_args
                        + [
                            "--self-id",
                            MEMBERS[0],
                            "--auth-secret-file",
                            str(key_path),
                            "--format",
                            "markdown",
                            "status",
                        ]
                    )
                self.assertEqual(rc_md, 0)
                self.assertIn("# Cluster Status (QUORUM)", buf_md.getvalue())
            finally:
                for srv, th in servers:
                    _stop_member_server(srv, th)


if __name__ == "__main__":
    unittest.main()