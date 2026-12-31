#!/usr/bin/env python3
"""rpc-wedge capture: evidence bundle at a declared pool freeze.

Built for the named instrumentation gap in
stewbert/tracking/e5-pool-wedge-diagnosis-2026-12-30.md S4: at the
2026-12-30 E5 wedge the records could NOT distinguish

  (a) ggml-rpc-server compute threads busy-looping in a graph op,
  (b) the rpc server spinning on a socket recv/send for the
      in-flight graph, or
  (c) pathological re-computation (repeated graph realloc/retry),

because ggml-rpc-server logs only connection lifecycle lines, its
journal was silent for the whole window, and no per-thread /proc,
wchan, stack or CPU-delta capture was taken while the evidence
existed (the ~900 s client/proxy timeout clears it).

Run this ON seeker7, AT the declared freeze (invocation is the
declaration; --reason is recorded verbatim):

    python3 scripts/rpc_wedge_capture.py \
        --reason "slots frozen 75 s, 9c2c rpc burning" \
        [--delta-s 5] [--slots-interval-s 30] \
        [--out-root /home/seeker/freetalon-workspace/stewbert/rpc-wedge-captures] \
        [--pool-base http://127.0.0.1:8081] [--dry-run]

One capture produces ONE timestamped bundle directory
``rpc-wedge-<UTC>-<reason-slug>/`` (plus a sibling ``.tar.gz``)
under --out-root containing:

  manifest.json   who/when/where: UTC + local timestamps, the
                  declared reason, host names, resolved pids, the
                  intervals used, and every capture GAP (a probe
                  that was attempted and failed, with its error) --
                  gaps are data, never silently absent files.
  summary.json    the derived evidence: per-process CPU % over the
                  delta window (process + per-thread), wchan class
                  histogrammes for both samples, /slots progress
                  deltas between the two snapshots (frozen slots
                  flagged), and wedge_hints -- deterministic rules
                  that name which of (a)/(b)/(c) the capture
                  supports, and what it still cannot separate.
  rpc-9c00/, rpc-9c2c/   (over fleet-control-key ssh to the fabric
                  addresses in freetalon/recovery/pool_rpc.py --
                  the existing node-access path, no new transport)
                  remote.txt: the remote script's full labelled
                  output: meta, resolved pid, SAMPLE1 and SAMPLE2
                  (delta-s apart) of per-thread
                  /proc/<pid>/task/<tid>/stat + wchan + syscall,
                  the ggml-rpc journal tail (system unit
                  freetalon-pool-rpc.service, user-unit fallback),
                  and STACK_ATTEMPT (bounded gdb batch if present,
                  else a bounded perf record/report attempt, else
                  the recorded absence of both).
  pool-host/      llama-server on this host: per-thread stat +
                  wchan twice (same delta), /slots snapshots
                  slots-1.json / slots-2.json (slots-interval-s
                  apart), and an nvidia-smi snapshot if present
                  (the wedge signature includes GPU ~0%).

Known limits, recorded in every manifest (not discovered later):
nodes run ggml-rpc-server as a system unit (User=node) and ship NO
gdb (probed firsthand 2026-12-30 on 9c00 + 9c2c); yama
ptrace_scope=1 and perf_event_paranoid=4 mean cross-process stack
sampling from the node user is expected to FAIL -- the attempt and
its error are captured, and the (a)/(b) separation then rests on
wchan + syscall + per-thread CPU deltas, which ARE readable.
Separating (a) from (c) needs in-process op timing that
ggml-rpc-server does not emit; the hints say so explicitly.

The capture is read-only against the pool: it never restarts,
signals (beyond a stack sampler's attach attempt), or loads any
process. Total wall time is ~slots-interval-s, far inside the
900 s evidence window.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from freetalon.recovery.pool_rpc import NODE_FABRIC_IPS, UNIT_NAME  # noqa: E402

TOOL_VERSION = "1.0"
DEFAULT_OUT_ROOT = ("/home/seeker/freetalon-workspace/stewbert/"
                    "rpc-wedge-captures")
DEFAULT_FLEET_KEY = "/home/seeker/freetalon-workspace/fleet-control-key"
DEFAULT_POOL_BASE = "http://127.0.0.1:8081"
RPC_PROCESS = "ggml-rpc-server"
LLAMA_PROCESS = "llama-server"
CLK_TCK_DEFAULT = 100

STACK_LIMIT_NOTE = (
    "stack sampling on the rpc nodes is attempt-and-record: no gdb "
    "is installed there (probed 2026-12-30), ptrace_scope=1 and "
    "perf_event_paranoid=4 block the node user from sampling a "
    "system-unit process; (a) vs (c) additionally needs in-process "
    "graph-op timing ggml-rpc-server does not emit")


# ------------------------------------------------------------------
# Pure logic (unit-tested)
# ------------------------------------------------------------------

def parse_proc_stat(text: str) -> dict[str, Any]:
    """Parse one /proc/<pid>/stat line.

    comm (field 2) is parenthesised and may itself contain spaces
    and parens, so split at the LAST ')'. After comm, token 0 is
    state (field 3), token 11 is utime (field 14), token 12 is
    stime (field 15).
    """
    line = (text or "").strip()
    if not line or "(" not in line or ")" not in line:
        raise ValueError("not a /proc stat line: %r" % (text[:40],))
    pid_text, rest = line.split("(", 1)
    comm, fields_text = rest.rsplit(")", 1)
    fields = fields_text.split()
    if len(fields) < 13:
        raise ValueError("short /proc stat line: %r" % (text[:40],))
    try:
        pid = int(pid_text.strip())
        utime = int(fields[11])
        stime = int(fields[12])
    except ValueError:
        raise ValueError(
            "unparseable /proc stat line: %r" % (text[:40],)) from None
    return {
        "pid": pid, "comm": comm, "state": fields[0],
        "utime": utime, "stime": stime, "total_ticks": utime + stime,
    }


def cpu_percent(ticks_before: int, ticks_after: int, wall_s: float,
                clk_tck: int = CLK_TCK_DEFAULT) -> float:
    """Aggregate CPU % between two tick totals over wall_s seconds.

    100% = one core fully busy; a 6-thread burn over 5 s reads 600.
    """
    if wall_s <= 0 or clk_tck <= 0:
        return 0.0
    return 100.0 * (ticks_after - ticks_before) / (clk_tck * wall_s)


_SOCKET_MARKERS = ("recv", "send", "poll", "select", "accept",
                   "sock", "read", "write", "inet", "tcp", "udp")


def classify_wchan(wchan: str, state: str) -> str:
    """Bucket one thread by its wchan + scheduler state.

    'on-cpu' is the busy-loop/recompute signature; socket buckets
    are the (b) signature; futex is ordinary lock waiting.
    """
    w = (wchan or "").strip()
    if state == "R" or w in ("", "0", "-"):
        return "on-cpu"
    low = w.lower()
    if "futex" in low:
        return "futex-wait"
    if any(m in low for m in _SOCKET_MARKERS):
        return "socket-or-io-wait"
    return "kernel-wait:%s" % w


def wedge_hints(rpc_cpu_pct: float, on_cpu: int, socket_wait: int,
                futex_wait: int, total_threads: int,
                llama_cpu_pct: float) -> list[str]:
    """Deterministic reading of one capture. Hints, not a verdict:
    each names the S4 candidate(s) the numbers support and the
    separation the capture still cannot make."""
    hints: list[str] = []
    if llama_cpu_pct < 20.0:
        hints.append(
            "llama-server at %.1f%% CPU: the pool host was waiting "
            "on an rpc leg, not computing (the S4 wedge signature)"
            % llama_cpu_pct)
    if rpc_cpu_pct >= 100.0 and total_threads and \
            on_cpu >= max(1, total_threads // 2):
        hints.append(
            "rpc burning %.0f%% CPU with %d/%d threads on-cpu: "
            "supports (a) compute busy-loop or (c) pathological "
            "re-computation; wchan/stat cannot separate (a) from "
            "(c) -- that needs stack samples or in-process op "
            "timing (see STACK_ATTEMPT and manifest gaps)"
            % (rpc_cpu_pct, on_cpu, total_threads))
    elif rpc_cpu_pct >= 100.0 and socket_wait > on_cpu:
        hints.append(
            "rpc burning %.0f%% CPU with socket-class wchans "
            "dominant (%d threads): supports (b) spinning on a "
            "socket recv/send for the in-flight graph"
            % (rpc_cpu_pct, socket_wait))
    elif rpc_cpu_pct < 20.0:
        hints.append(
            "rpc not burning CPU at capture time (%.1f%%): the "
            "spin had paused, the freeze had cleared, or this "
            "freeze is a different class than the 2026-12-30 wedge"
            % rpc_cpu_pct)
    else:
        hints.append(
            "rpc at %.0f%% CPU with a mixed thread picture "
            "(on-cpu %d, socket %d, futex %d of %d): no single "
            "S4 candidate dominates; read the per-thread samples"
            % (rpc_cpu_pct, on_cpu, socket_wait, futex_wait,
               total_threads))
    return hints


def _slot_counters(slot: dict[str, Any]) -> tuple[int, int]:
    """(prompt_tokens_processed, decoded) from either llama.cpp
    /slots shape: nested under next_token, or flat on the slot."""
    sources = [slot]
    nxt = slot.get("next_token")
    if isinstance(nxt, dict):
        sources.insert(0, nxt)
    prompt = decoded = 0
    for src in sources:
        if "n_prompt_tokens_processed" in src:
            prompt = int(src["n_prompt_tokens_processed"])
            break
    for src in sources:
        if "n_decoded" in src:
            decoded = int(src["n_decoded"])
            break
        if "n_tokens" in src and "n_prompt_tokens_processed" in src:
            decoded = max(
                0, int(src["n_tokens"]) - prompt)
            break
    return prompt, decoded


def slots_progress(slots: list[dict[str, Any]]) -> dict[int, dict]:
    """Per-slot progress counters from one /slots snapshot."""
    out: dict[int, dict] = {}
    for slot in slots or []:
        if not isinstance(slot, dict) or "id" not in slot:
            continue
        prompt, decoded = _slot_counters(slot)
        out[int(slot["id"])] = {
            "is_processing": bool(slot.get("is_processing")),
            "prompt_tokens_processed": prompt,
            "decoded": decoded,
        }
    return out


def slots_delta(before: dict[int, dict],
                after: dict[int, dict]) -> dict[int, dict]:
    """Progress between two snapshots; a processing slot whose
    counters did not move is frozen (the wedge signature)."""
    out: dict[int, dict] = {}
    for slot_id, now in (after or {}).items():
        prev = (before or {}).get(slot_id, {})
        prompt_delta = now["prompt_tokens_processed"] - \
            prev.get("prompt_tokens_processed", 0)
        decoded_delta = now["decoded"] - prev.get("decoded", 0)
        out[slot_id] = {
            "is_processing": now["is_processing"],
            "prompt_delta": prompt_delta,
            "decoded_delta": decoded_delta,
            "frozen": bool(now["is_processing"]
                           and prompt_delta == 0
                           and decoded_delta == 0),
        }
    return out


def rpc_target(name: str) -> dict[str, str]:
    """One rpc node's capture target; fabric IP comes from the
    pool-rpc module (the repo's recorded per-node addresses)."""
    try:
        fabric_ip = NODE_FABRIC_IPS[name]
    except (KeyError, TypeError):
        raise ValueError(
            "no pool-rpc node named %r (known: %s)"
            % (name, ", ".join(sorted(NODE_FABRIC_IPS)))) from None
    return {"name": name, "fabric_ip": fabric_ip,
            "unit": UNIT_NAME, "process": RPC_PROCESS}


def rpc_targets() -> list[dict[str, str]]:
    return [rpc_target(name) for name in sorted(NODE_FABRIC_IPS)]


def build_ssh_command(target: dict[str, str],
                      key_path: str = DEFAULT_FLEET_KEY) -> list[str]:
    """The existing node-access path: fleet-control-key ssh from
    seeker7 to node@<fabric-ip>, batch mode, script over stdin.

    Host keys: the fabric addresses live in seeker7's default
    ~/.ssh/known_hosts (verified firsthand 2026-12-30:
    10.99.0.14 found there; known_hosts_fleet carries only the
    10.50 fleet addresses), so no UserKnownHostsFile override.
    """
    return [
        "ssh", "-i", key_path,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=yes",
        "node@%s" % target["fabric_ip"],
        "bash", "-s",
    ]


def remote_capture_script(delta_s: int = 5,
                          process: str = RPC_PROCESS,
                          unit: str = UNIT_NAME) -> str:
    """The on-node capture (bash, fed over ssh stdin).

    Emits labelled sections: META, PID, SAMPLE1, SAMPLE2 (delta_s
    apart; per-thread TID/STAT/WCHAN/SYSCALL records in exactly the
    shape parse_thread_sample reads), JOURNAL (rpc journal tail),
    STACK_ATTEMPT (bounded; failure text is part of the output).
    Read-only: no signals except a sampler attach attempt.
    """
    return """#!/bin/bash
# rpc-wedge remote capture -- generated by rpc_wedge_capture.py
set -u
DELTA=%d
PROC=%s
UNIT=%s
echo "=== META ==="
date -Ins; hostname; uname -srm; uptime
echo "=== PID ==="
PID=$(systemctl show "$UNIT" -p MainPID --value 2>/dev/null || true)
if [ -z "${PID:-}" ] || [ "$PID" = "0" ]; then
  PID=$(pgrep -x "$PROC" | head -1 || true)
fi
echo "PID=${PID:-NONE}"
if [ -z "${PID:-}" ] || [ ! -d "/proc/$PID" ]; then
  echo "ERROR process $PROC not found"
  echo "=== JOURNAL ==="
  journalctl -u "$UNIT" -n 200 --no-pager -o short-iso 2>&1 | tail -200
  exit 0
fi
sample() {
  echo "--- sample at $(date -Ins) ---"
  echo "PROCSTAT $(cat /proc/$PID/stat 2>&1)"
  for d in /proc/$PID/task/*; do
    tid=${d##*/}
    echo "TID $tid"
    echo "STAT $(cat $d/stat 2>&1)"
    echo "WCHAN $(cat $d/wchan 2>&1)"
    echo "SYSCALL $(cat $d/syscall 2>&1)"
  done
}
echo "=== SAMPLE1 ==="
sample
sleep %d
echo "=== SAMPLE2 ==="
sample
echo "=== JOURNAL ==="
journalctl -u "$UNIT" -n 200 --no-pager -o short-iso 2>&1 | tail -200
echo "--- user-unit fallback ---"
journalctl --user -u pool-rpc.service -n 50 --no-pager -o short-iso 2>&1 | tail -50
echo "=== STACK_ATTEMPT ==="
if command -v gdb >/dev/null 2>&1; then
  timeout 25 gdb -batch -p "$PID" -ex "set pagination off" -ex "thread apply all bt 25" 2>&1 | tail -300
elif command -v perf >/dev/null 2>&1; then
  TMPD=$(mktemp -d)
  timeout 20 perf record -q -p "$PID" -g -o "$TMPD/perf.data" -- sleep 3 2>&1 | tail -5
  timeout 15 perf report -i "$TMPD/perf.data" --stdio 2>&1 | head -200
  rm -rf "$TMPD"
else
  echo "NO STACK SAMPLER: neither gdb nor perf on PATH"
fi
echo "=== DONE ==="
""" % (delta_s, process, unit, delta_s)


_THREAD_RE = re.compile(r"^TID (\d+)\s*$")
_STAT_RE = re.compile(r"^STAT (.+)$")
_WCHAN_RE = re.compile(r"^WCHAN (.+)$")


def parse_thread_sample(text: str) -> dict[int, dict[str, Any]]:
    """Parse TID/STAT/WCHAN records (the remote script's shape,
    also used for the local llama-server sample)."""
    threads: dict[int, dict[str, Any]] = {}
    current: int | None = None
    for line in (text or "").splitlines():
        m = _THREAD_RE.match(line)
        if m:
            current = int(m.group(1))
            threads[current] = {}
            continue
        if current is None:
            continue
        m = _STAT_RE.match(line)
        if m:
            try:
                threads[current].update(parse_proc_stat(m.group(1)))
            except ValueError:
                threads[current]["stat_error"] = m.group(1)[:80]
            continue
        m = _WCHAN_RE.match(line)
        if m:
            threads[current]["wchan"] = m.group(1).strip()
    return threads


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:48] or "freeze"


def bundle_name(reason: str, when: str | None = None) -> str:
    """rpc-wedge-<UTC compact>-<slug>; `when` is an ISO UTC stamp
    (injectable for tests)."""
    if when is None:
        when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    compact = re.sub(r"[^0-9TZ]", "", when)
    return "rpc-wedge-%s-%s" % (compact, slugify(reason))


# ------------------------------------------------------------------
# Live capture (thin I/O around the pure logic above)
# ------------------------------------------------------------------

def _local_thread_sample(pid: int) -> str:
    lines: list[str] = []
    task_dir = Path("/proc/%d/task" % pid)
    try:
        tids = sorted(int(p.name) for p in task_dir.iterdir())
    except OSError as exc:
        return "ERROR listing %s: %s" % (task_dir, exc)
    for tid in tids:
        lines.append("TID %d" % tid)
        for label, name in (("STAT", "stat"), ("WCHAN", "wchan"),
                            ("SYSCALL", "syscall")):
            try:
                value = (task_dir / str(tid) / name).read_text(
                    errors="replace").strip()
            except OSError as exc:
                value = "ERROR %s" % exc
            lines.append("%s %s" % (label, value))
    return "\n".join(lines) + "\n"


def _find_pid(process: str) -> int | None:
    try:
        out = subprocess.run(
            ["pgrep", "-x", process], capture_output=True, text=True,
            timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _fetch_slots(pool_base: str) -> tuple[Any, str | None]:
    url = pool_base.rstrip("/") + "/slots"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except Exception as exc:  # gap is recorded, capture continues
        return None, "%s: %s" % (type(exc).__name__, exc)


def _thread_summary(before: dict, after: dict, wall_s: float) -> dict:
    per_thread = {}
    classes: dict[str, int] = {}
    for tid, rec in after.items():
        cls = classify_wchan(rec.get("wchan", ""), rec.get("state", ""))
        classes[cls] = classes.get(cls, 0) + 1
        prev = before.get(tid, {})
        if "total_ticks" in rec and "total_ticks" in prev:
            per_thread[str(tid)] = round(cpu_percent(
                prev["total_ticks"], rec["total_ticks"], wall_s), 1)
    return {"per_thread_cpu_pct": per_thread,
            "wchan_classes_sample2": classes}


def capture(out_root: Path, reason: str, delta_s: int,
            slots_interval_s: int, pool_base: str,
            key_path: str) -> Path:
    started = datetime.now(timezone.utc)
    name = bundle_name(reason)
    bundle = out_root / name
    bundle.mkdir(parents=True, exist_ok=False)
    gaps: list[str] = []
    manifest: dict[str, Any] = {
        "tool": "rpc_wedge_capture", "tool_version": TOOL_VERSION,
        "reason": reason,
        "declared_at_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "delta_s": delta_s, "slots_interval_s": slots_interval_s,
        "pool_base": pool_base,
        "known_limits": [STACK_LIMIT_NOTE],
        "hosts": {},
    }
    summary: dict[str, Any] = {"reason": reason}

    # Rpc nodes: one ssh per node, run concurrently with local work.
    remote_script = remote_capture_script(delta_s=delta_s)
    procs: dict[str, subprocess.Popen] = {}
    for target in rpc_targets():
        try:
            procs[target["name"]] = subprocess.Popen(
                build_ssh_command(target, key_path=key_path),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            gaps.append("rpc %s: ssh launch failed: %s"
                        % (target["name"], exc))
    remote_out: dict[str, str] = {}
    for node, proc in procs.items():
        try:
            out, err = proc.communicate(
                input=remote_script,
                timeout=delta_s + slots_interval_s + 120)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            gaps.append("rpc %s: remote capture timed out" % node)
        remote_out[node] = out or ""
        if err and err.strip():
            gaps.append("rpc %s stderr: %s" % (node, err.strip()[:300]))
        node_dir = bundle / ("rpc-%s" % node)
        node_dir.mkdir(exist_ok=True)
        (node_dir / "remote.txt").write_text(remote_out[node])
        manifest["hosts"]["rpc-%s" % node] = {
            "fabric_ip": dict((t["name"], t["fabric_ip"])
                              for t in rpc_targets())[node],
            "returncode": proc.returncode,
        }

    # Pool host: llama-server threads + /slots, twice.
    host_dir = bundle / "pool-host"
    host_dir.mkdir(exist_ok=True)
    llama_pid = _find_pid(LLAMA_PROCESS)
    manifest["hosts"]["pool-host"] = {"llama_pid": llama_pid}
    if llama_pid is None:
        gaps.append("pool-host: llama-server process not found")
    slots1, err1 = _fetch_slots(pool_base)
    t_slots1 = time.monotonic()
    if err1:
        gaps.append("pool-host /slots snapshot 1 failed: %s" % err1)
    sample1 = _local_thread_sample(llama_pid) if llama_pid else ""
    t1 = time.monotonic()
    if delta_s:
        time.sleep(delta_s)
    sample2 = _local_thread_sample(llama_pid) if llama_pid else ""
    t2 = time.monotonic()
    (host_dir / "llama-threads-sample1.txt").write_text(sample1)
    (host_dir / "llama-threads-sample2.txt").write_text(sample2)
    try:
        gpu = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,temperature.gpu,power.draw",
             "--format=csv"],
            capture_output=True, text=True, timeout=15)
        (host_dir / "nvidia-smi.txt").write_text(
            gpu.stdout + gpu.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        gaps.append("pool-host: nvidia-smi unavailable: %s" % exc)
    remaining = slots_interval_s - (time.monotonic() - t_slots1)
    if remaining > 0:
        time.sleep(remaining)
    slots2, err2 = _fetch_slots(pool_base)
    if err2:
        gaps.append("pool-host /slots snapshot 2 failed: %s" % err2)
    (host_dir / "slots-1.json").write_text(
        json.dumps(slots1, indent=2) if slots1 is not None else "")
    (host_dir / "slots-2.json").write_text(
        json.dumps(slots2, indent=2) if slots2 is not None else "")

    # Derived summary.
    llama_before = parse_thread_sample(sample1)
    llama_after = parse_thread_sample(sample2)
    llama_wall = max(t2 - t1, 0.0)
    llama_total_before = sum(
        r.get("total_ticks", 0) for r in llama_before.values())
    llama_total_after = sum(
        r.get("total_ticks", 0) for r in llama_after.values())
    # Process CPU: a thread's stat carries only its own ticks, so
    # the process aggregate is the sum over all its threads.
    llama_cpu = cpu_percent(
        llama_total_before, llama_total_after, llama_wall) \
        if llama_pid else 0.0
    summary["llama_server"] = {
        "pid": llama_pid, "cpu_pct_delta_window": round(llama_cpu, 1),
        **_thread_summary(llama_before, llama_after, llama_wall),
    }
    if slots1 is not None and slots2 is not None:
        summary["slots"] = {
            str(k): v for k, v in slots_delta(
                slots_progress(slots1),
                slots_progress(slots2)).items()}
    summary["rpc"] = {}
    for node, text in remote_out.items():
        s1 = text.split("=== SAMPLE1 ===")[-1].split(
            "=== SAMPLE2 ===")[0] if "=== SAMPLE1 ===" in text else ""
        s2 = text.split("=== SAMPLE2 ===")[-1].split(
            "=== JOURNAL ===")[0] if "=== SAMPLE2 ===" in text else ""
        before = parse_thread_sample(s1)
        after = parse_thread_sample(s2)
        tot_b = sum(r.get("total_ticks", 0) for r in before.values())
        tot_a = sum(r.get("total_ticks", 0) for r in after.values())
        rpc_cpu = cpu_percent(tot_b, tot_a, float(delta_s))
        classes = _thread_summary(before, after, float(delta_s))[
            "wchan_classes_sample2"]
        entry = {
            "cpu_pct_delta_window": round(rpc_cpu, 1),
            **_thread_summary(before, after, float(delta_s)),
        }
        entry["wedge_hints"] = wedge_hints(
            rpc_cpu_pct=rpc_cpu,
            on_cpu=classes.get("on-cpu", 0),
            socket_wait=classes.get("socket-or-io-wait", 0),
            futex_wait=classes.get("futex-wait", 0),
            total_threads=len(after),
            llama_cpu_pct=llama_cpu)
        summary["rpc"][node] = entry
        if not after:
            gaps.append(
                "rpc %s: no thread records parsed from remote "
                "capture (see rpc-%s/remote.txt)" % (node, node))

    manifest["gaps"] = gaps
    manifest["finished_at_utc"] = datetime.now(
        timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    summary["gaps"] = gaps
    (bundle / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n")
    (bundle / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n")
    tar_path = out_root / (name + ".tar.gz")
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(bundle, arcname=name)
    return bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Capture an rpc-wedge evidence bundle at a "
                    "declared pool freeze (see module docstring).")
    parser.add_argument("--reason", required=True,
                        help="why the freeze was declared (recorded "
                             "verbatim in the bundle manifest)")
    parser.add_argument("--delta-s", type=int, default=5,
                        help="seconds between the two /proc samples "
                             "(S4: 5)")
    parser.add_argument("--slots-interval-s", type=int, default=30,
                        help="seconds between /slots snapshots "
                             "(S4: 30)")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT)
    parser.add_argument("--pool-base", default=DEFAULT_POOL_BASE)
    parser.add_argument("--key-path", default=DEFAULT_FLEET_KEY)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the capture plan; touch nothing")
    args = parser.parse_args(argv)
    if args.dry_run:
        plan = {
            "bundle": str(Path(args.out_root) / bundle_name(
                args.reason)),
            "rpc_targets": rpc_targets(),
            "ssh": [build_ssh_command(t, key_path=args.key_path)
                    for t in rpc_targets()],
            "pool_base": args.pool_base,
            "delta_s": args.delta_s,
            "slots_interval_s": args.slots_interval_s,
            "known_limits": [STACK_LIMIT_NOTE],
        }
        print(json.dumps(plan, indent=2))
        return 0
    bundle = capture(
        Path(args.out_root), args.reason, args.delta_s,
        args.slots_interval_s, args.pool_base, args.key_path)
    print(str(bundle))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
