"""Serving-pool RPC wedge preflight, real-generation canary, and recovery.

Closes the recurring serving-pool RPC wedge class:
  * 2026-12-29: ggml-rpc-server legs stay parked on dead client sockets after
    an ungraceful llama-server death and never return to accept().
  * 2026-12-31: idle ``GET /health`` on :8081 reports OK while the first real
    ``POST /v1/chat/completions`` crashes ``llama-server`` (ABRT in
    ``rpc_dispatcher::send``).

Pure Python stdlib (zero third-party dependencies). Complements
``freetalon/recovery/pool_watchdog.py`` (passive detection) with:
  1. ``run_pool_start_preflight`` — ExecStartPre-ready RPC leg restart +
     fresh TCP accept() verification.
  2. ``run_inference_canary`` — real-generation proof with pre/post ``/health``
     and ``MainPID`` stability verification.
  3. ``recover_serving_pool`` — strict-order ungraceful-kill recovery
     (capture -> stop pool -> preflight RPC legs -> start pool -> wait health
     -> real-generation canary).
  4. ``render_pool_llama_dropin`` — systemd drop-in generator for
     ``pool-llama.service``.
"""

from __future__ import annotations

import argparse
import http.server
import json
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

DEFAULT_RPC_UNIT = "freetalon-pool-rpc.service"
DEFAULT_CANARY_PROMPT = "Reply with exactly: PONG"
DEFAULT_CANARY_EXPECT = "PONG"

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,127}$")
_SAFE_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}\.service$")


class PoolPreflightError(ValueError):
    """Raised when a pool leg specification or drop-in input is invalid."""


@dataclass(frozen=True)
class PoolLegTarget:
    """One remote ggml-rpc-server leg participating in the serving pool."""

    name: str
    host: str
    port: int
    ssh_target: str = ""
    unit_name: str = DEFAULT_RPC_UNIT

    def __post_init__(self) -> None:
        if not _SAFE_NAME_RE.match(self.name):
            raise PoolPreflightError(f"invalid leg name: {self.name!r}")
        if not _SAFE_HOST_RE.match(self.host):
            raise PoolPreflightError(f"invalid leg host: {self.host!r}")
        if not (1 <= int(self.port) <= 65535):
            raise PoolPreflightError(f"invalid leg port: {self.port!r}")
        if not _SAFE_UNIT_RE.match(self.unit_name):
            raise PoolPreflightError(f"invalid systemd unit name: {self.unit_name!r}")
        if self.ssh_target and not re.match(
            r"^[A-Za-z0-9_.-]+(?:@[A-Za-z0-9.:-]+)?$", self.ssh_target
        ):
            raise PoolPreflightError(f"invalid ssh target: {self.ssh_target!r}")

    @property
    def effective_ssh_target(self) -> str:
        return self.ssh_target or self.host


@dataclass(frozen=True)
class LegPreflightResult:
    """Outcome of restarting and verifying one RPC leg."""

    name: str
    host: str
    port: int
    unit_name: str
    restarted: bool
    tcp_ready: bool
    attempts: int
    latency_ms: float
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.restarted and self.tcp_ready and not self.error


@dataclass(frozen=True)
class PreflightReport:
    """Aggregate result of ``run_pool_start_preflight``."""

    ok: bool
    legs: tuple[LegPreflightResult, ...]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "legs": [asdict(leg) for leg in self.legs],
        }

    def to_markdown(self) -> str:
        lines = [
            f"### Pool Start Preflight: {'PASS' if self.ok else 'FAIL'} ({self.elapsed_ms:.1f} ms)",
            "",
            "| Leg | Endpoint | Restarted | TCP Ready | Attempts | Latency (ms) | Error |",
            "|---|---|---:|---:|---:|---:|---|",
        ]
        for leg in self.legs:
            lines.append(
                f"| {leg.name} | `{leg.host}:{leg.port}` | "
                f"{'yes' if leg.restarted else 'no'} | "
                f"{'yes' if leg.tcp_ready else 'no'} | "
                f"{leg.attempts} | {leg.latency_ms:.1f} | {leg.error or '-'} |"
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class CanaryResult:
    """Outcome of ``run_inference_canary`` (real-generation serving proof)."""

    ok: bool
    base_url: str
    pre_health_ok: bool
    generation_ok: bool
    post_health_ok: bool
    pid_before: int | None
    pid_after: int | None
    pid_unchanged: bool
    latency_ms: float
    response_text: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RecoveryReport:
    """End-to-end outcome of ``recover_serving_pool``."""

    ok: bool
    stage_failed: str
    captured: bool
    stopped: bool
    started: bool
    health_ready: bool
    preflight: PreflightReport | None
    canary: CanaryResult | None
    elapsed_ms: float
    events: tuple[str, ...] = field(default_factory=tuple)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stage_failed": self.stage_failed,
            "captured": self.captured,
            "stopped": self.stopped,
            "started": self.started,
            "health_ready": self.health_ready,
            "preflight": self.preflight.to_dict() if self.preflight else None,
            "canary": self.canary.to_dict() if self.canary else None,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "events": list(self.events),
            "error": self.error,
        }

    def to_markdown(self) -> str:
        status = "PASS" if self.ok else f"FAIL ({self.stage_failed})"
        lines = [
            f"## Serving Pool Recovery: {status} ({self.elapsed_ms:.1f} ms)",
            f"- Captured forensics: `{self.captured}`",
            f"- Pool stopped: `{self.stopped}`, started: `{self.started}`, health ready: `{self.health_ready}`",
            f"- Events: `{', '.join(self.events)}`",
        ]
        if self.error:
            lines.append(f"- Error: `{self.error}`")
        if self.preflight is not None:
            lines.append("")
            lines.append(self.preflight.to_markdown())
        if self.canary is not None:
            lines.append("")
            lines.append(
                f"### Inference Canary: {'PASS' if self.canary.ok else 'FAIL'} "
                f"(pre_health={self.canary.pre_health_ok}, gen={self.canary.generation_ok}, "
                f"post_health={self.canary.post_health_ok}, pid_unchanged={self.canary.pid_unchanged}, "
                f"latency={self.canary.latency_ms:.1f} ms)"
            )
        return "\n".join(lines)


def parse_leg_target(
    spec: str,
    *,
    default_unit: str = DEFAULT_RPC_UNIT,
) -> PoolLegTarget:
    """Parse ``name=host:port`` or ``name=host:port@ssh_target`` into a ``PoolLegTarget``."""
    raw = spec.strip()
    if "=" not in raw:
        raise PoolPreflightError(f"leg spec must be name=host:port, got {spec!r}")
    name, rest = raw.split("=", 1)
    ssh_target = ""
    if "@" in rest and rest.count(":") == 1:
        host_port, ssh_target = rest.split("@", 1)
    else:
        host_port = rest
    if ":" not in host_port:
        raise PoolPreflightError(f"leg spec missing :port, got {spec!r}")
    host, port_str = host_port.rsplit(":", 1)
    try:
        port = int(port_str)
    except ValueError as exc:
        raise PoolPreflightError(f"non-integer port in {spec!r}") from exc
    return PoolLegTarget(
        name=name.strip(),
        host=host.strip(),
        port=port,
        ssh_target=ssh_target.strip(),
        unit_name=default_unit,
    )


def default_ssh_restart_leg(
    leg: PoolLegTarget,
    *,
    timeout_s: float = 15.0,
) -> tuple[bool, str]:
    """Restart ``leg.unit_name`` on the remote node via non-interactive SSH."""
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        leg.effective_ssh_target,
        "systemctl",
        "restart",
        leg.unit_name,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"ssh restart failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, detail[:240]
    return True, ""


def probe_tcp_accept(host: str, port: int, *, timeout_s: float = 2.0) -> tuple[bool, str]:
    """Verify a TCP endpoint accepts a fresh connection cleanly."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout_s):
            return True, ""
    except OSError as exc:
        return False, str(exc)


def wait_for_tcp_accept(
    host: str,
    port: int,
    *,
    ready_timeout_s: float = 15.0,
    probe_timeout_s: float = 2.0,
    poll_interval_s: float = 0.25,
    probe_fn: Callable[[str, int, float], tuple[bool, str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, int, str]:
    """Poll ``host:port`` until TCP accept succeeds or ``ready_timeout_s`` elapses."""
    checker = probe_fn or (lambda h, p, t: probe_tcp_accept(h, p, timeout_s=t))
    deadline = clock_fn() + max(0.0, ready_timeout_s)
    attempts = 0
    last_err = ""
    while True:
        attempts += 1
        ok, err = checker(host, port, probe_timeout_s)
        if ok:
            return True, attempts, ""
        last_err = err or "tcp probe failed"
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            return False, attempts, last_err
        sleep_fn(min(poll_interval_s, remaining))


def run_pool_start_preflight(
    legs: Sequence[PoolLegTarget],
    *,
    restart_leg_fn: Callable[[PoolLegTarget], tuple[bool, str]] | None = None,
    probe_fn: Callable[[str, int, float], tuple[bool, str]] | None = None,
    ready_timeout_s: float = 15.0,
    probe_timeout_s: float = 2.0,
    poll_interval_s: float = 0.25,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> PreflightReport:
    """Restart every RPC leg and verify fresh TCP accept() before llama-server starts."""
    if not legs:
        raise PoolPreflightError("at least one RPC leg is required for pool preflight")

    restarter = restart_leg_fn or default_ssh_restart_leg
    t0 = clock_fn()
    results: list[LegPreflightResult] = []

    for leg in legs:
        leg_t0 = clock_fn()
        restarted, restart_err = restarter(leg)
        if not restarted:
            results.append(
                LegPreflightResult(
                    name=leg.name,
                    host=leg.host,
                    port=leg.port,
                    unit_name=leg.unit_name,
                    restarted=False,
                    tcp_ready=False,
                    attempts=0,
                    latency_ms=(clock_fn() - leg_t0) * 1000.0,
                    error=restart_err or "leg restart failed",
                )
            )
            continue

        tcp_ok, attempts, tcp_err = wait_for_tcp_accept(
            leg.host,
            leg.port,
            ready_timeout_s=ready_timeout_s,
            probe_timeout_s=probe_timeout_s,
            poll_interval_s=poll_interval_s,
            probe_fn=probe_fn,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
        results.append(
            LegPreflightResult(
                name=leg.name,
                host=leg.host,
                port=leg.port,
                unit_name=leg.unit_name,
                restarted=True,
                tcp_ready=tcp_ok,
                attempts=attempts,
                latency_ms=(clock_fn() - leg_t0) * 1000.0,
                error="" if tcp_ok else (tcp_err or "tcp readiness timed out"),
            )
        )

    all_ok = all(r.ok for r in results)
    return PreflightReport(
        ok=all_ok,
        legs=tuple(results),
        elapsed_ms=(clock_fn() - t0) * 1000.0,
    )


def _validate_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PoolPreflightError(f"invalid base_url: {base_url!r}")
    return base_url.strip().rstrip("/")


def check_pool_health(base_url: str, *, timeout_s: float = 5.0) -> tuple[bool, str]:
    """Check ``GET <base_url>/health`` returns HTTP 200."""
    url = _validate_base_url(base_url) + "/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"unexpected health status {resp.status}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, str(exc)


def _extract_assistant_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
            if isinstance(first.get("text"), str):
                return first["text"]
    return ""


def run_inference_canary(
    base_url: str,
    *,
    model: str = "default",
    prompt: str = DEFAULT_CANARY_PROMPT,
    expect_substring: str = "",
    max_tokens: int = 16,
    timeout_s: float = 30.0,
    health_timeout_s: float = 5.0,
    get_pid_fn: Callable[[], int | None] | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> CanaryResult:
    """Prove real inference through the serving pool (not idle-only /health).

    Verifies:
      1. ``GET /health`` is HTTP 200 before the request.
      2. ``POST /v1/chat/completions`` returns HTTP 200 with non-empty text
         (matching ``expect_substring`` when non-empty).
      3. ``MainPID`` (when ``get_pid_fn`` is provided) did not change/crash.
      4. ``GET /health`` remains HTTP 200 after the request.
    """
    clean_url = _validate_base_url(base_url)
    t0 = clock_fn()
    pid_before = get_pid_fn() if get_pid_fn is not None else None

    pre_ok, pre_err = check_pool_health(clean_url, timeout_s=health_timeout_s)
    if not pre_ok:
        pid_after = get_pid_fn() if get_pid_fn is not None else None
        return CanaryResult(
            ok=False,
            base_url=clean_url,
            pre_health_ok=False,
            generation_ok=False,
            post_health_ok=False,
            pid_before=pid_before,
            pid_after=pid_after,
            pid_unchanged=(pid_before == pid_after),
            latency_ms=(clock_fn() - t0) * 1000.0,
            error=f"pre-health failed: {pre_err}",
        )

    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": int(max_tokens),
            "temperature": 0.0,
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        clean_url + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    gen_ok = False
    response_text = ""
    gen_err = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                parsed = json.loads(raw)
                response_text = _extract_assistant_text(parsed).strip()
                if not response_text:
                    gen_err = "empty assistant content"
                elif expect_substring and expect_substring not in response_text:
                    gen_err = (
                        f"expected {expect_substring!r} in response, got {response_text[:80]!r}"
                    )
                else:
                    gen_ok = True
            else:
                gen_err = f"HTTP {resp.status}"
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
        gen_err = f"inference request failed: {exc}"

    pid_after = get_pid_fn() if get_pid_fn is not None else None
    pid_unchanged = (pid_before == pid_after) if get_pid_fn is not None else True
    post_ok, post_err = check_pool_health(clean_url, timeout_s=health_timeout_s)

    errors = [e for e in (gen_err, "" if pid_unchanged else f"MainPID changed {pid_before}->{pid_after}", "" if post_ok else f"post-health failed: {post_err}") if e]
    overall_ok = pre_ok and gen_ok and pid_unchanged and post_ok

    return CanaryResult(
        ok=overall_ok,
        base_url=clean_url,
        pre_health_ok=pre_ok,
        generation_ok=gen_ok,
        post_health_ok=post_ok,
        pid_before=pid_before,
        pid_after=pid_after,
        pid_unchanged=pid_unchanged,
        latency_ms=(clock_fn() - t0) * 1000.0,
        response_text=response_text,
        error="; ".join(errors),
    )


def recover_serving_pool(
    legs: Sequence[PoolLegTarget],
    base_url: str,
    *,
    stop_pool_fn: Callable[[], tuple[bool, str]],
    start_pool_fn: Callable[[], tuple[bool, str]],
    restart_leg_fn: Callable[[PoolLegTarget], tuple[bool, str]] | None = None,
    probe_fn: Callable[[str, int, float], tuple[bool, str]] | None = None,
    on_capture: Callable[[], None] | None = None,
    get_pid_fn: Callable[[], int | None] | None = None,
    health_check_fn: Callable[[str, float], tuple[bool, str]] | None = None,
    canary_fn: Callable[[str], CanaryResult] | None = None,
    ready_timeout_s: float = 15.0,
    health_timeout_s: float = 30.0,
    poll_interval_s: float = 0.25,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> RecoveryReport:
    """Execute strict-order serving-pool recovery with real-generation proof."""
    t0 = clock_fn()
    events: list[str] = []
    captured = False

    if on_capture is not None:
        try:
            on_capture()
            captured = True
            events.append("capture")
        except Exception as exc:
            events.append(f"capture_error:{exc}")

    stopped, stop_err = stop_pool_fn()
    events.append("stop_pool")
    if not stopped:
        return RecoveryReport(
            ok=False,
            stage_failed="stop_pool",
            captured=captured,
            stopped=False,
            started=False,
            health_ready=False,
            preflight=None,
            canary=None,
            elapsed_ms=(clock_fn() - t0) * 1000.0,
            events=tuple(events),
            error=stop_err or "stop_pool failed",
        )

    preflight = run_pool_start_preflight(
        legs,
        restart_leg_fn=restart_leg_fn,
        probe_fn=probe_fn,
        ready_timeout_s=ready_timeout_s,
        poll_interval_s=poll_interval_s,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )
    events.append("preflight_rpc_legs")
    if not preflight.ok:
        return RecoveryReport(
            ok=False,
            stage_failed="preflight_rpc_legs",
            captured=captured,
            stopped=True,
            started=False,
            health_ready=False,
            preflight=preflight,
            canary=None,
            elapsed_ms=(clock_fn() - t0) * 1000.0,
            events=tuple(events),
            error="one or more RPC legs failed preflight",
        )

    started, start_err = start_pool_fn()
    events.append("start_pool")
    if not started:
        return RecoveryReport(
            ok=False,
            stage_failed="start_pool",
            captured=captured,
            stopped=True,
            started=False,
            health_ready=False,
            preflight=preflight,
            canary=None,
            elapsed_ms=(clock_fn() - t0) * 1000.0,
            events=tuple(events),
            error=start_err or "start_pool failed",
        )

    hcheck = health_check_fn or (lambda u, t: check_pool_health(u, timeout_s=t))
    deadline = clock_fn() + max(0.0, health_timeout_s)
    health_ready = False
    last_herr = ""
    while True:
        hok, herr = hcheck(base_url, 5.0)
        if hok:
            health_ready = True
            break
        last_herr = herr or "health not ready"
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            break
        sleep_fn(min(poll_interval_s, remaining))
    events.append("wait_health")

    if not health_ready:
        return RecoveryReport(
            ok=False,
            stage_failed="wait_health",
            captured=captured,
            stopped=True,
            started=True,
            health_ready=False,
            preflight=preflight,
            canary=None,
            elapsed_ms=(clock_fn() - t0) * 1000.0,
            events=tuple(events),
            error=last_herr,
        )

    canary = (
        canary_fn(base_url)
        if canary_fn is not None
        else run_inference_canary(base_url, get_pid_fn=get_pid_fn, clock_fn=clock_fn)
    )
    events.append("inference_canary")
    return RecoveryReport(
        ok=canary.ok,
        stage_failed="" if canary.ok else "inference_canary",
        captured=captured,
        stopped=True,
        started=True,
        health_ready=True,
        preflight=preflight,
        canary=canary,
        elapsed_ms=(clock_fn() - t0) * 1000.0,
        events=tuple(events),
        error="" if canary.ok else canary.error,
    )


def render_pool_llama_dropin(
    legs: Sequence[PoolLegTarget],
    *,
    python_bin: str = "/usr/bin/python3",
    ready_timeout_s: float = 20.0,
) -> str:
    """Render a systemd drop-in snippet wiring ExecStartPre for pool-llama.service."""
    if not legs:
        raise PoolPreflightError("at least one leg is required for drop-in rendering")
    if "\n" in python_bin or "\r" in python_bin or not python_bin.strip():
        raise PoolPreflightError(f"invalid python_bin: {python_bin!r}")
    parts = [
        shlex.quote(python_bin.strip()),
        "-m",
        "freetalon.recovery.pool_preflight",
        "preflight",
        f"--ready-timeout {float(ready_timeout_s):.1f}",
    ]
    for leg in legs:
        spec = f"{leg.name}={leg.host}:{leg.port}"
        if leg.ssh_target:
            spec += f"@{leg.ssh_target}"
        parts.append(f"--leg {shlex.quote(spec)}")
    exec_line = " ".join(parts)
    return (
        "# Installed at /etc/systemd/system/pool-llama.service.d/10-rpc-preflight.conf\n"
        "[Service]\n"
        f"ExecStartPre={exec_line}\n"
    )


def _run_demo() -> dict[str, Any]:
    """Run a self-contained hermetic localhost demonstration of preflight + canary."""
    # Start ephemeral TCP listener simulating an RPC leg
    rpc_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rpc_sock.bind(("localhost", 0))
    rpc_sock.listen(4)
    rpc_port = rpc_sock.getsockname()[1]

    stop_rpc = threading.Event()

    def _accept_loop() -> None:
        rpc_sock.settimeout(0.1)
        while not stop_rpc.is_set():
            try:
                conn, _ = rpc_sock.accept()
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    rpc_thread = threading.Thread(target=_accept_loop, daemon=True)
    rpc_thread.start()

    class _DemoPoolHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/v1/chat/completions":
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                body = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": "PONG"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("localhost", 0), _DemoPoolHandler)
    srv_port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    try:
        leg = PoolLegTarget(name="demo-leg", host="localhost", port=rpc_port)
        report = recover_serving_pool(
            [leg],
            f"http://localhost:{srv_port}",
            stop_pool_fn=lambda: (True, ""),
            start_pool_fn=lambda: (True, ""),
            restart_leg_fn=lambda _l: (True, ""),
            on_capture=lambda: None,
            get_pid_fn=lambda: 4242,
            ready_timeout_s=3.0,
            health_timeout_s=3.0,
            poll_interval_s=0.05,
        )
        return report.to_dict()
    finally:
        stop_rpc.set()
        rpc_sock.close()
        srv.shutdown()
        srv.server_close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.recovery.pool_preflight",
        description="Serving-pool RPC preflight, real-generation canary, and drop-in renderer.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight", help="Restart RPC legs and verify TCP accept().")
    p_pre.add_argument("--leg", action="append", required=True, help="name=host:port[@ssh_target]")
    p_pre.add_argument("--unit", default=DEFAULT_RPC_UNIT)
    p_pre.add_argument("--ready-timeout", type=float, default=15.0)
    p_pre.add_argument("--json", action="store_true", dest="as_json")

    p_can = sub.add_parser("canary", help="Run real-generation serving canary.")
    p_can.add_argument("--base-url", required=True)
    p_can.add_argument("--model", default="default")
    p_can.add_argument("--expect", default="")
    p_can.add_argument("--timeout", type=float, default=30.0)
    p_can.add_argument("--json", action="store_true", dest="as_json")

    p_drop = sub.add_parser("render-dropin", help="Render pool-llama.service ExecStartPre drop-in.")
    p_drop.add_argument("--leg", action="append", required=True)
    p_drop.add_argument("--python-bin", default="/usr/bin/python3")
    p_drop.add_argument("--ready-timeout", type=float, default=20.0)

    sub.add_parser("demo", help="Run hermetic localhost preflight + canary self-proof.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "preflight":
        legs = [parse_leg_target(s, default_unit=args.unit) for s in args.leg]
        rep = run_pool_start_preflight(legs, ready_timeout_s=args.ready_timeout)
        print(json.dumps(rep.to_dict(), indent=2) if args.as_json else rep.to_markdown())
        return 0 if rep.ok else 1
    if args.cmd == "canary":
        res = run_inference_canary(
            args.base_url,
            model=args.model,
            expect_substring=args.expect,
            timeout_s=args.timeout,
        )
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1
    if args.cmd == "render-dropin":
        legs = [parse_leg_target(s) for s in args.leg]
        print(
            render_pool_llama_dropin(
                legs,
                python_bin=args.python_bin,
                ready_timeout_s=args.ready_timeout,
            ),
            end="",
        )
        return 0
    if args.cmd == "demo":
        out = _run_demo()
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
