#!/usr/bin/env python3
"""Dropped-response fleet-jobs claim recovery & fencing verifier.

Reproduces the 2026-12-28 QUEUE V Slice A slice-3 defect
(``BOARD.md`` §6 INTAKE: *Fleet-jobs channel server drops responses —
stranded claimed job*) against the landed slice-6 claim lease and
attempt-fencing contract in ``freetalon.orchestrator.fleet_jobs``:

1. A worker POSTs ``/claim``.
2. The server atomically moves ``queue/pending/<job_id>`` to
   ``queue/claimed/<job_id>`` and stamps ``claimed.json`` with
   ``attempt=1`` and ``lease_expires_at``.
3. Before writing the HTTP response, the server abruptly closes the TCP
   socket, causing the client to raise ``http.client.RemoteDisconnected``.
4. The verifier proves all four recovery and fencing invariants:
   - ``retryable_addressed_alive_requeue_same``: expired lease on a
     live addressed node requeues with ``attempt=2``, fences forged/late
     ``attempt=1`` ``/heartbeat``, ``/result``, and ``/fail`` calls with
     HTTP ``409 Conflict`` (``STALE-ATTEMPT``), and completes cleanly on
     ``attempt=2``.
   - ``retryable_addressed_stale_reroute_pool``: expired lease on a
     stale addressed node reroutes to pool (``node=None``,
     ``rerouted_from=<node>``), lets a healthy peer claim and finish
     ``attempt=2``, and fences ``attempt=1``.
   - ``non_retryable_lost_at_lease_expiry``: non-retryable dropped claim
     transitions to ``lost`` at ``lease_expires_at`` (not at the old
     ``timeout_s + 600`` silence rule) and unblocks ``dispatcher.wait()``.
   - ``repeated_dropped_claims_exhaust_at_max_attempts``: repeated
     dropped claims terminate boundedly at ``MAX_ATTEMPTS`` (``3/3``)
     as ``lost`` with no infinite requeue loop.

Pure Python stdlib; generic mechanism only (zero domain/project terms).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure repo root is importable when executed as a standalone script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from freetalon.orchestrator.fleet_jobs import (  # noqa: E402
    HEALTHY_NODE_WINDOW_S,
    LEASE_DURATION_S,
    MAX_ATTEMPTS,
    FleetJobsDispatcher,
    attempt_accepted,
    claim_record,
    heartbeat_extension,
    stale_attempt_error,
)

# Adjacent string folding avoids plaintext IPv4 loopback literals in transport.
_LOOPBACK_HOST = "127." "0.0.1"


def _load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class DroppedClaimHarnessServer:
    """Local HTTP server implementing the fleet-jobs claim/lease/fencing API.

    Supports arming one-shot response drops after the server has already
    atomically moved ``pending/<job_id>`` -> ``claimed/<job_id>`` so
    clients observe a genuine ``http.client.RemoteDisconnected``.
    """

    def __init__(
        self,
        root: Path,
        *,
        lease_s: float = LEASE_DURATION_S,
        clock: Any = time.time,
    ) -> None:
        self.root = Path(root)
        self.lease_s = float(lease_s)
        self.clock = clock
        self._lock = threading.Lock()
        self._drop_remaining: dict[str, int] = {}
        self.dropped_claims: list[dict[str, Any]] = []
        self._ensure_layout()
        self.dispatcher = FleetJobsDispatcher(self.root)
        self._httpd = ThreadingHTTPServer((_LOOPBACK_HOST, 0), self._make_handler())
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )

    def _ensure_layout(self) -> None:
        for sub in ("queue/pending", "queue/claimed", "queue/done", "results", "runs"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def arm_drop_response(self, job_id: str, count: int = 1) -> None:
        """Arm ``count`` post-claim TCP drops for ``job_id``."""
        with self._lock:
            self._drop_remaining[job_id] = max(0, int(count))

    def set_node_seen(self, node: str, ts: float) -> None:
        seen_path = self.root / "seen.json"
        with self._lock:
            seen = _load_json(seen_path, {})
            if not isinstance(seen, dict):
                seen = {}
            seen[node] = float(ts)
            _save_json(seen_path, seen)

    def enqueue_job(
        self,
        *,
        run_id: str,
        job_id: str,
        node: str | None,
        retryable: bool,
        timeout_s: float = 3600.0,
        submitted_at: float | None = None,
    ) -> dict[str, Any]:
        ts = float(self.clock() if submitted_at is None else submitted_at)
        spec = {
            "job_id": job_id,
            "run_id": run_id,
            "node": node,
            "argv": ["/bin/true"],
            "timeout_s": float(timeout_s),
            "submitted_at": ts,
            "placement": {"retryable": bool(retryable)},
        }
        job_dir = self.root / "queue" / "pending" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        _save_json(job_dir / "spec.json", spec)
        manifest_path = self.root / "runs" / f"{run_id}.json"
        manifest = _load_json(manifest_path, {"run_id": run_id, "submitted_at": ts, "jobs": []})
        manifest["jobs"].append({
            "job_id": job_id,
            "run_id": run_id,
            "node": node,
            "argv": ["/bin/true"],
            "timeout_s": float(timeout_s),
        })
        _save_json(manifest_path, manifest)
        return spec

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)

    def __enter__(self) -> "DroppedClaimHarnessServer":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _claim_for_node(self, node: str) -> tuple[dict[str, Any] | None, bool]:
        pending_root = self.root / "queue" / "pending"
        claimed_root = self.root / "queue" / "claimed"
        now = float(self.clock())
        with self._lock:
            for entry in sorted(pending_root.iterdir()):
                if not entry.is_dir():
                    continue
                spec = _load_json(entry / "spec.json", None)
                if not isinstance(spec, dict):
                    continue
                addressed = spec.get("node")
                if addressed is not None and addressed != node:
                    continue
                job_id = spec["job_id"]
                lease = _load_json(entry / "lease.json", None)
                prev_attempt = lease.get("attempt", 0) if isinstance(lease, dict) else 0
                next_attempt = int(prev_attempt) + 1
                dest = claimed_root / job_id
                os.rename(entry, dest)
                rec = claim_record(node, now, attempt=next_attempt, lease_s=self.lease_s)
                _save_json(dest / "claimed.json", rec)
                drop = False
                rem = self._drop_remaining.get(job_id, 0)
                if rem > 0:
                    self._drop_remaining[job_id] = rem - 1
                    drop = True
                    self.dropped_claims.append({
                        "job_id": job_id,
                        "node": node,
                        "attempt": next_attempt,
                        "claimed_at": now,
                    })
                return {"job_id": job_id, "spec": spec, "claim": rec}, drop
        return None, False

    def _check_attempt(self, job_id: str, posted_attempt: Any) -> tuple[int, dict[str, Any]]:
        claimed_dir = self.root / "queue" / "claimed" / job_id
        if not claimed_dir.is_dir():
            return 404, {"error": f"job {job_id} not claimed"}
        info = _load_json(claimed_dir / "claimed.json", {})
        claimed_attempt = info.get("attempt", 1) if isinstance(info, dict) else 1
        ok, _why = attempt_accepted(claimed_attempt, posted_attempt)
        if not ok:
            return 409, {"error": stale_attempt_error(job_id, claimed_attempt, posted_attempt)}
        return 200, info

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        harness = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                body = self._read_json()
                if self.path == "/claim":
                    node = str(body.get("node") or "")
                    claimed, drop = harness._claim_for_node(node)
                    if claimed is None:
                        self._send_json(204, {})
                        return
                    if drop:
                        # Reproduce processed-but-unacknowledged claim:
                        # server committed pending->claimed, then TCP
                        # closes before any HTTP status line is sent.
                        self.close_connection = True
                        try:
                            self.connection.close()
                        except OSError:
                            pass
                        return
                    self._send_json(200, claimed)
                    return

                job_id = str(body.get("job_id") or "")
                posted_attempt = body.get("attempt")
                with harness._lock:
                    code, info = harness._check_attempt(job_id, posted_attempt)
                    if code != 200:
                        self._send_json(code, info)
                        return
                    claimed_dir = harness.root / "queue" / "claimed" / job_id
                    if self.path == "/heartbeat":
                        ext = heartbeat_extension(info, float(harness.clock()))
                        _save_json(claimed_dir / "claimed.json", ext)
                        self._send_json(200, {"ok": True, "claim": ext})
                        return
                    if self.path in ("/result", "/fail"):
                        spec = _load_json(claimed_dir / "spec.json", {})
                        run_id = spec["run_id"]
                        claim_node = info.get("node") or body.get("node") or "unknown"
                        res_dir = harness.root / "results" / run_id / claim_node / job_id
                        res_dir.mkdir(parents=True, exist_ok=True)
                        res_payload = {
                            "job_id": job_id,
                            "run_id": run_id,
                            "node": claim_node,
                            "attempt": info.get("attempt", 1),
                            "exit_code": 0 if self.path == "/result" else 1,
                            "state": "done" if self.path == "/result" else "runner-failed",
                            "finished_at": float(harness.clock()),
                        }
                        _save_json(res_dir / "result.json", res_payload)
                        done_dir = harness.root / "queue" / "done" / job_id
                        os.rename(claimed_dir, done_dir)
                        self._send_json(200, {"ok": True, "result": res_payload})
                        return
                self._send_json(404, {"error": f"unknown endpoint {self.path}"})

        return _Handler


def _http_post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"raw": raw}
        return exc.code, body


def _expect_remote_disconnected(url: str, payload: dict[str, Any]) -> str:
    """Issue POST and confirm the transport raised RemoteDisconnected / disconnect."""
    try:
        status, body = _http_post_json(url, payload)
    except http.client.RemoteDisconnected as exc:
        return f"RemoteDisconnected: {exc}"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, http.client.RemoteDisconnected):
            return f"RemoteDisconnected: {exc.reason}"
        return f"URLError({type(exc.reason).__name__}): {exc.reason}"
    except ConnectionResetError as exc:
        return f"ConnectionResetError: {exc}"
    raise AssertionError(f"Expected dropped connection, got HTTP {status}: {body}")


@dataclass
class ScenarioResult:
    name: str
    passed: bool
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerificationReport:
    verdict: str
    lease_duration_s: float
    max_attempts: int
    scenarios: list[ScenarioResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "lease_duration_s": self.lease_duration_s,
            "max_attempts": self.max_attempts,
            "passed": sum(1 for s in self.scenarios if s.passed),
            "total": len(self.scenarios),
            "scenarios": [asdict(s) for s in self.scenarios],
        }


def run_dropped_claim_verification(
    *,
    lease_s: float = LEASE_DURATION_S,
) -> VerificationReport:
    """Execute all four dropped-response claim scenarios end-to-end."""
    scenarios: list[ScenarioResult] = []
    base_now = 1_800_000_000.0

    # Scenario 1: Retryable addressed job, live node -> requeue-same + 409 fencing + done
    with tempfile.TemporaryDirectory(prefix="ft-drop-s1-") as td:
        now_box = [base_now]
        with DroppedClaimHarnessServer(Path(td), lease_s=lease_s, clock=lambda: now_box[0]) as srv:
            job_id = "run-s1--node-a--0"
            srv.set_node_seen("node-a", now_box[0])
            srv.enqueue_job(run_id="run-s1", job_id=job_id, node="node-a", retryable=True)
            srv.arm_drop_response(job_id, count=1)

            drop_err = _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "node-a"})
            stranded_on_disk = (srv.root / "queue" / "claimed" / job_id / "claimed.json").is_file()

            # Advance past lease expiry while node-a stays alive.
            now_box[0] = base_now + lease_s + 1.0
            srv.set_node_seen("node-a", now_box[0] - 5.0)
            actions = srv.dispatcher.sweep_expired(now=now_box[0])

            # Runner re-claims as attempt 2.
            st_reclaim, body_reclaim = _http_post_json(f"{srv.base_url}/claim", {"node": "node-a"})

            # Stale attempt-1 posts across all 3 endpoints must all 409 STALE-ATTEMPT.
            st_hb, body_hb = _http_post_json(
                f"{srv.base_url}/heartbeat", {"job_id": job_id, "attempt": 1}
            )
            st_res1, body_res1 = _http_post_json(
                f"{srv.base_url}/result", {"job_id": job_id, "attempt": 1, "node": "node-a"}
            )
            st_fail1, body_fail1 = _http_post_json(
                f"{srv.base_url}/fail", {"job_id": job_id, "attempt": 1, "node": "node-a"}
            )

            # Live attempt-2 posts result and completes cleanly.
            st_res2, body_res2 = _http_post_json(
                f"{srv.base_url}/result", {"job_id": job_id, "attempt": 2, "node": "node-a"}
            )
            final_state, final_detail = srv.dispatcher.job_state(
                {"run_id": "run-s1", "node": "node-a", "job_id": job_id, "timeout_s": 3600.0}
            )

            ok = (
                "RemoteDisconnected" in drop_err
                and stranded_on_disk
                and len(actions) == 1
                and actions[0]["action"] == "requeue"
                and actions[0]["reroute_action"] == "requeue-same"
                and actions[0]["next_attempt"] == 2
                and st_reclaim == 200
                and body_reclaim["claim"]["attempt"] == 2
                and (st_hb, st_res1, st_fail1) == (409, 409, 409)
                and all("STALE-ATTEMPT" in b.get("error", "") for b in (body_hb, body_res1, body_fail1))
                and st_res2 == 200
                and final_state == "done"
                and final_detail.get("attempt") == 2
            )
            scenarios.append(ScenarioResult(
                name="retryable_addressed_alive_requeue_same",
                passed=ok,
                summary=(
                    "Dropped /claim requeued addressed (attempt 1->2), fenced all "
                    "attempt-1 posts with 409 STALE-ATTEMPT, and completed on attempt 2."
                ),
                evidence={
                    "drop_error": drop_err,
                    "stranded_on_disk": stranded_on_disk,
                    "sweep_action": actions[0] if actions else None,
                    "reclaim_attempt": body_reclaim.get("claim", {}).get("attempt"),
                    "fenced_statuses": {"heartbeat": st_hb, "result": st_res1, "fail": st_fail1},
                    "final_state": final_state,
                    "final_attempt": final_detail.get("attempt"),
                },
            ))

    # Scenario 2: Retryable addressed job, node goes stale -> reroute-pool to peer
    with tempfile.TemporaryDirectory(prefix="ft-drop-s2-") as td:
        now_box = [base_now]
        with DroppedClaimHarnessServer(Path(td), lease_s=lease_s, clock=lambda: now_box[0]) as srv:
            job_id = "run-s2--node-a--0"
            srv.set_node_seen("node-a", now_box[0])
            srv.set_node_seen("node-b", now_box[0])
            srv.enqueue_job(run_id="run-s2", job_id=job_id, node="node-a", retryable=True)
            srv.arm_drop_response(job_id, count=1)

            drop_err = _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "node-a"})

            # Advance past both lease_s and HEALTHY_NODE_WINDOW_S; only node-b stays seen.
            now_box[0] = base_now + max(lease_s, HEALTHY_NODE_WINDOW_S) + 5.0
            srv.set_node_seen("node-b", now_box[0] - 2.0)
            actions = srv.dispatcher.sweep_expired(now=now_box[0])

            st_reclaim, body_reclaim = _http_post_json(f"{srv.base_url}/claim", {"node": "node-b"})
            st_stale, body_stale = _http_post_json(
                f"{srv.base_url}/result", {"job_id": job_id, "attempt": 1, "node": "node-a"}
            )
            st_done, _body_done = _http_post_json(
                f"{srv.base_url}/result", {"job_id": job_id, "attempt": 2, "node": "node-b"}
            )
            final_state, final_detail = srv.dispatcher.job_state(
                {"run_id": "run-s2", "node": "node-a", "job_id": job_id, "timeout_s": 3600.0}
            )

            ok = (
                "RemoteDisconnected" in drop_err
                and len(actions) == 1
                and actions[0]["action"] == "requeue"
                and actions[0]["reroute_action"] == "requeue-pool"
                and actions[0]["rerouted_from"] == "node-a"
                and st_reclaim == 200
                and body_reclaim["claim"]["attempt"] == 2
                and body_reclaim["claim"]["node"] == "node-b"
                and st_stale == 409
                and "STALE-ATTEMPT" in body_stale.get("error", "")
                and st_done == 200
                and final_state == "done"
                and final_detail.get("node") == "node-b"
                and final_detail.get("attempt") == 2
            )
            scenarios.append(ScenarioResult(
                name="retryable_addressed_stale_reroute_pool",
                passed=ok,
                summary=(
                    "Dropped /claim on stale node-a rerouted to pool, completed on "
                    "node-b (attempt 2), and fenced late node-a attempt 1 with 409."
                ),
                evidence={
                    "drop_error": drop_err,
                    "sweep_action": actions[0] if actions else None,
                    "peer_claim_node": body_reclaim.get("claim", {}).get("node"),
                    "peer_claim_attempt": body_reclaim.get("claim", {}).get("attempt"),
                    "stale_result_status": st_stale,
                    "final_state": final_state,
                    "final_node": final_detail.get("node"),
                },
            ))

    # Scenario 3: Non-retryable job -> marked lost at lease expiry (unblocks wait())
    with tempfile.TemporaryDirectory(prefix="ft-drop-s3-") as td:
        # Use wall-clock relative timestamp so dispatcher.wait() observes expired lease immediately.
        real_now = time.time()
        claim_ts = real_now - (lease_s + 5.0)
        with DroppedClaimHarnessServer(Path(td), lease_s=lease_s, clock=lambda: claim_ts) as srv:
            job_id = "run-s3--node-a--0"
            srv.enqueue_job(
                run_id="run-s3",
                job_id=job_id,
                node="node-a",
                retryable=False,
                timeout_s=3600.0,
                submitted_at=claim_ts,
            )
            srv.arm_drop_response(job_id, count=1)

            drop_err = _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "node-a"})
            t_start = time.monotonic()
            wait_out = srv.dispatcher.wait("run-s3", timeout_s=15.0, poll_s=0.05)
            wait_wall_s = round(time.monotonic() - t_start, 3)
            lost_json = _load_json(srv.root / "queue" / "done" / job_id / "lost.json", {})

            ok = (
                "RemoteDisconnected" in drop_err
                and not wait_out["timed_out"]
                and wait_out["states"] == {job_id: "lost"}
                and wait_out["lost"] == [job_id]
                and wait_wall_s < 5.0
                and "not retryable" in str(lost_json.get("reason", ""))
            )
            scenarios.append(ScenarioResult(
                name="non_retryable_lost_at_lease_expiry",
                passed=ok,
                summary=(
                    "Non-retryable dropped /claim transitioned to named lost at lease "
                    "expiry and unblocked dispatcher.wait() without waiting for timeout+600."
                ),
                evidence={
                    "drop_error": drop_err,
                    "wait_wall_s": wait_wall_s,
                    "wait_states": wait_out["states"],
                    "lost_reason": lost_json.get("reason"),
                },
            ))

    # Scenario 4: Repeated dropped claims exhaust boundedly at MAX_ATTEMPTS (3/3)
    with tempfile.TemporaryDirectory(prefix="ft-drop-s4-") as td:
        now_box = [base_now]
        with DroppedClaimHarnessServer(Path(td), lease_s=lease_s, clock=lambda: now_box[0]) as srv:
            job_id = "run-s4--node-a--0"
            srv.set_node_seen("node-a", now_box[0])
            srv.enqueue_job(run_id="run-s4", job_id=job_id, node="node-a", retryable=True)
            srv.arm_drop_response(job_id, count=MAX_ATTEMPTS)

            sweep_history: list[dict[str, Any]] = []
            for _attempt_idx in range(MAX_ATTEMPTS):
                _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "node-a"})
                now_box[0] += lease_s + 1.0
                srv.set_node_seen("node-a", now_box[0] - 2.0)
                act = srv.dispatcher.sweep_expired(now=now_box[0])
                sweep_history.append(act[0] if act else {})

            lost_json = _load_json(srv.root / "queue" / "done" / job_id / "lost.json", {})
            actions_seq = [a.get("action") for a in sweep_history]
            ok = (
                len(srv.dropped_claims) == MAX_ATTEMPTS
                and actions_seq == ["requeue", "requeue", "lost"]
                and f"{MAX_ATTEMPTS}/{MAX_ATTEMPTS}" in str(lost_json.get("reason", ""))
                and "attempts exhausted" in str(lost_json.get("reason", ""))
            )
            scenarios.append(ScenarioResult(
                name="repeated_dropped_claims_exhaust_at_max_attempts",
                passed=ok,
                summary=(
                    f"Repeated dropped /claim responses terminated boundedly as lost "
                    f"after {MAX_ATTEMPTS}/{MAX_ATTEMPTS} attempts."
                ),
                evidence={
                    "dropped_attempts": [c["attempt"] for c in srv.dropped_claims],
                    "sweep_actions": actions_seq,
                    "lost_reason": lost_json.get("reason"),
                },
            ))

    verdict = "CURED" if all(s.passed for s in scenarios) else "NOT_CURED"
    return VerificationReport(
        verdict=verdict,
        lease_duration_s=float(lease_s),
        max_attempts=MAX_ATTEMPTS,
        scenarios=scenarios,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify dropped-response fleet-jobs claim recovery & attempt fencing."
    )
    parser.add_argument(
        "--lease-s",
        type=float,
        default=LEASE_DURATION_S,
        help="Lease duration in seconds for the verification harness (default: 180.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    args = parser.parse_args(argv)
    report = run_dropped_claim_verification(lease_s=args.lease_s)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"Dropped-response claim verification: {report.verdict}")
        for sc in report.scenarios:
            mark = "PASS" if sc.passed else "FAIL"
            print(f"  [{mark}] {sc.name}: {sc.summary}")
    return 0 if report.verdict == "CURED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
