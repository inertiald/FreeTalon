"""Thermal / GPU abstraction for held-out screening (portability S4).

The 2026-11-30 screening-portability audit (category A) found the
thermal layer seeker7-hardwired in four divergent ways at once:

* A2: the launchers' fan-verify line calls ``nvidia-settings`` directly
  (``run_heldout.sh:40`` / ``run_heldout_f100.sh:40``), bypassing the
  fan seam entirely;
* A3: the thermal discipline (SIGSTOP >=85C, SIGCONT <78C, kill at 90C)
  is duplicated across four monitors with divergent sample counts and
  kill behaviour -- no single portable policy exists;
* A5: batch drivers verify ``power.limit`` against seeker7's 300.00W
  3090 with no per-host power profile;
* A1/A6: every probe presumes a local NVIDIA GPU; ``nvidia-smi``
  failing on a GPU-less fleet node is indistinguishable from GPU loss.

This module is slice S4 of the remediation sketch: ONE capability-
declaring thermal/GPU layer driven by the S1 host profile.

Capabilities are declared, never presumed:

* ``gpu_capability``: ``nvidia`` (probe via the profile's GPU probe
  command) or ``none`` (the host has no GPU; probing resolves cleanly
  to the first-class :data:`GpuState.NO_GPU` state, never an error).
* ``fan_capability``: ``nvidia-settings`` (the seeker7 fan command) or
  ``none`` (no fan control on this host).
* ``fan_waived``: when fan control is absent, the standing "fans at
  screening speed" discipline is either explicitly WAIVED -- recorded
  in the run-record fragment -- or it is surfaced as unapplied. It is
  never silently assumed.

The thermal policy itself (thresholds, sustained-sample counts,
pre-flight ceiling, expected power limit) is data on the profile with
the legacy seeker7 discipline as the defaults, so with no thermal
configuration the behaviour is exactly the historical one: pause at
85C, resume below 78C, kill at 90C sustained for 3 samples, GPU-loss
kill after 3 empty reads, pre-flight below 70C, power limit 300.00W.

The junction guard (2026-12-01, Pat-approved) extends the same policy
with a second sensor: GDDR6X memory-junction temperature. Pause at
junction >=100C, resume below 90C, in parallel with the core guard --
the driver stays stopped while EITHER guard holds, and resumes only
when both have cleared. Junction has no kill threshold (the core
guard and the hardware's own throttling bound the run) and a missing
junction reading never acts: hosts declare a junction source via
``junction_probe_cmd`` or have none, and a sample that carries no
junction value leaves the junction hold unchanged. The probe is a
one-shot command per sample (``gputemps --json --once`` on seeker7),
NOT the long-lived PTY reader: that reader exited after its first
frame in four consecutive batches (its ``script`` PTY received SIGHUP
the moment the detached driver's stdin hit EOF, and the reader
handles SIGHUP as a clean stop), leaving junction peaks unmeasured
while appearing to run. A one-shot probe has no session to hang up.

Slice S0 (GPU node vs remote Ollama) is NOT decided here and nothing
in this module prejudges it: a host with no local GPU resolves cleanly
whether the model eventually lives on a GPU node (S0a) or is reached
remotely (S0b) -- under S0b the probes simply describe the screening
host, and pointing them at a model host is a profile change, not a
code change.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Mapping, Optional, Sequence

from .host_profile import ScreeningHostProfile, load_host_profile

GPU_CAPABILITIES = ("nvidia", "none")
FAN_CAPABILITIES = ("nvidia-settings", "none")
DEFAULT_FAN_READBACK_TIMEOUT_S: float = 15.0

# env key -> ScreeningHostProfile field name (thermal layer only; the
# S1 PROFILE_ENV_KEYS map carries the same keys for profile files).
THERMAL_ENV_KEYS: dict[str, str] = {
    "FREETALON_GPU_CAPABILITY": "gpu_capability",
    "FREETALON_FAN_CAPABILITY": "fan_capability",
    "FREETALON_FAN_WAIVED": "fan_waived",
    "FREETALON_EXPECTED_POWER_LIMIT_W": "expected_power_limit_w",
    "FREETALON_THERMAL_PAUSE_C": "thermal_pause_c",
    "FREETALON_THERMAL_RESUME_C": "thermal_resume_c",
    "FREETALON_THERMAL_KILL_C": "thermal_kill_c",
    "FREETALON_THERMAL_KILL_SAMPLES": "thermal_kill_samples",
    "FREETALON_THERMAL_BLIND_SAMPLES": "thermal_blind_samples",
    "FREETALON_THERMAL_PREFLIGHT_MAX_C": "thermal_preflight_max_c",
    "FREETALON_THERMAL_JUNCTION_PAUSE_C": "thermal_junction_pause_c",
    "FREETALON_THERMAL_JUNCTION_RESUME_C": "thermal_junction_resume_c",
    "FREETALON_JUNCTION_PROBE_CMD": "junction_probe_cmd",
}


@dataclass(frozen=True)
class ThermalPolicy:
    """The screening thermal discipline as data (legacy defaults)."""

    pause_c: int = 85
    resume_c: int = 78
    kill_c: int = 90
    kill_samples: int = 3
    blind_samples: int = 3
    preflight_max_c: int = 70
    expected_power_limit_w: Optional[float] = 300.0
    # Junction guard (2026-12-01): pause at junction >=100C, resume
    # below 90C. No junction kill: the junction hold only pauses.
    junction_pause_c: int = 100
    junction_resume_c: int = 90

    def __post_init__(self) -> None:
        if not (self.resume_c < self.pause_c < self.kill_c):
            raise ValueError(
                "thermal policy requires resume_c < pause_c < kill_c, got "
                f"resume={self.resume_c} pause={self.pause_c} kill={self.kill_c}"
            )
        if self.kill_samples < 1 or self.blind_samples < 1:
            raise ValueError("thermal sample counts must be >= 1")
        if self.preflight_max_c >= self.pause_c:
            raise ValueError("preflight_max_c must be below pause_c")
        if self.expected_power_limit_w is not None and self.expected_power_limit_w <= 0:
            raise ValueError("expected_power_limit_w must be positive or None")
        if not (0 < self.junction_resume_c < self.junction_pause_c):
            raise ValueError(
                "junction policy requires 0 < junction_resume_c < "
                f"junction_pause_c, got resume={self.junction_resume_c} "
                f"pause={self.junction_pause_c}"
            )


class GpuState(str, Enum):
    OK = "ok"
    NO_GPU = "no_gpu"  # declared absent, or probe tool absent: first-class
    UNAVAILABLE = "unavailable"  # probe present but read failed/empty


@dataclass(frozen=True)
class GpuReading:
    state: GpuState
    temp_c: Optional[float] = None
    power_limit_w: Optional[float] = None
    power_draw_w: Optional[float] = None
    detail: str = ""
    # GDDR6X junction temperature when the sample carried one (via
    # probe_junction); None = no junction value this sample, which
    # leaves the monitor's junction hold unchanged -- never a blind act.
    junction_c: Optional[float] = None


class ThermalAction(str, Enum):
    NONE = "none"
    PAUSE = "pause"  # SIGSTOP the exact driver pid
    RESUME = "resume"  # SIGCONT the exact driver pid
    KILL = "kill"  # sustained kill_c: stop the run
    GPU_LOSS = "gpu_loss"  # sustained empty reads on a GPU host: stop the run


@dataclass(frozen=True)
class FanAction:
    kind: str  # "apply" | "waived" | "unavailable"
    mode: str
    detail: str


class FanReadbackState(str, Enum):
    """Outcome of a bounded-timeout fan-control state query."""

    OK = "ok"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    WAIVED = "waived"
    NO_CONTROL = "no_control"


@dataclass(frozen=True)
class FanReadback:
    """Result of querying GPUFanControlState under a bounded timeout.

    ``proceed`` is always ``True``: an unknown or timed-out fan state must
    be recorded visibly but must NEVER block or abort a screening batch.
    """

    state: FanReadbackState
    control_state: Optional[int] = None
    proceed: bool = True
    elapsed_s: float = 0.0
    detail: str = ""


def policy_from_profile(profile: ScreeningHostProfile) -> ThermalPolicy:
    return ThermalPolicy(
        pause_c=profile.thermal_pause_c,
        resume_c=profile.thermal_resume_c,
        kill_c=profile.thermal_kill_c,
        kill_samples=profile.thermal_kill_samples,
        blind_samples=profile.thermal_blind_samples,
        preflight_max_c=profile.thermal_preflight_max_c,
        expected_power_limit_w=profile.expected_power_limit_w,
        junction_pause_c=profile.thermal_junction_pause_c,
        junction_resume_c=profile.thermal_junction_resume_c,
    )


def validate_capabilities(profile: ScreeningHostProfile) -> None:
    if profile.gpu_capability not in GPU_CAPABILITIES:
        raise ValueError(
            f"unknown GPU capability {profile.gpu_capability!r}; "
            f"expected one of {GPU_CAPABILITIES}"
        )
    if profile.fan_capability not in FAN_CAPABILITIES:
        raise ValueError(
            f"unknown fan capability {profile.fan_capability!r}; "
            f"expected one of {FAN_CAPABILITIES}"
        )


Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=15)


def probe_gpu(
    profile: ScreeningHostProfile,
    runner: Optional[Runner] = None,
) -> GpuReading:
    """Probe the host GPU through the declared capability.

    A host declaring ``gpu_capability=none`` -- or a host whose probe
    tool is absent -- resolves to ``NO_GPU`` without raising: absence
    is a first-class state, distinct from ``UNAVAILABLE`` (the probe
    ran but produced no reading, the GPU-loss signal on a GPU host).
    """
    validate_capabilities(profile)
    if profile.gpu_capability == "none":
        return GpuReading(GpuState.NO_GPU, detail="host declares no GPU")
    probe = profile.gpu_probe_cmd
    if shutil.which(probe) is None and runner is None:
        return GpuReading(GpuState.NO_GPU, detail=f"probe tool {probe!r} not found")
    run = runner or _default_runner
    try:
        out = run(
            [
                probe,
                "--query-gpu=temperature.gpu,power.limit,power.draw",
                "--format=csv,noheader,nounits",
            ]
        )
    except FileNotFoundError:
        return GpuReading(GpuState.NO_GPU, detail=f"probe tool {probe!r} not found")
    except Exception as exc:  # probe timeout etc: a failed read, not absence
        return GpuReading(GpuState.UNAVAILABLE, detail=f"probe error: {exc}")
    if out.returncode != 0 or not (out.stdout or "").strip():
        return GpuReading(
            GpuState.UNAVAILABLE,
            detail=f"probe rc={out.returncode} empty/failed read",
        )
    first = out.stdout.strip().splitlines()[0]
    parts = [p.strip() for p in first.split(",")]
    try:
        temp = float(parts[0])
        limit = float(parts[1]) if len(parts) > 1 and parts[1] not in ("", "[N/A]") else None
        draw = float(parts[2]) if len(parts) > 2 and parts[2] not in ("", "[N/A]") else None
    except ValueError:
        return GpuReading(GpuState.UNAVAILABLE, detail=f"unparseable probe output: {first!r}")
    return GpuReading(GpuState.OK, temp_c=temp, power_limit_w=limit, power_draw_w=draw)


def probe_junction(
    profile: ScreeningHostProfile,
    runner: Optional[Runner] = None,
) -> Optional[float]:
    """One-shot GDDR6X junction probe; None when there is no reading.

    The junction source is DECLARED per host as ``junction_probe_cmd``
    -- a one-shot command whose stdout is either gputemps-style JSON
    (``{"gpus": [{"junction": 58, ...}]}``) or a bare number. An empty
    command declares no junction source and resolves to None, exactly
    like a failed or unparseable probe: the caller records "no
    junction reading", never a silent zero and never an exception.

    One-shot per sample is deliberate: the previous sampler was the
    gputemps interactive reader kept alive under a ``script`` PTY for
    a whole batch, and it exited after its first frame in four
    consecutive batches -- when the detached driver shell's stdin hit
    EOF, ``script`` hung up the PTY session and the reader's SIGHUP
    handler stopped it cleanly (exit 0, one 380-byte frame). A
    one-shot process has no session to lose; a failed sample costs
    one sample, not the batch's whole junction record.
    """
    validate_capabilities(profile)
    if profile.gpu_capability == "none":
        return None
    cmd = (profile.junction_probe_cmd or "").strip()
    if not cmd:
        return None
    argv = shlex.split(cmd)
    if shutil.which(argv[0]) is None and runner is None:
        return None
    run = runner or _default_runner
    try:
        out = run(argv)
    except Exception:
        return None
    if out.returncode != 0 or not (out.stdout or "").strip():
        return None
    text = out.stdout.strip()
    try:
        return float(text.splitlines()[0].strip())
    except ValueError:
        pass
    try:
        payload = json.loads(text)
        gpus = payload.get("gpus") or []
        value = gpus[0].get("junction")
        return float(value) if value is not None else None
    except (ValueError, AttributeError, IndexError, TypeError):
        return None


def verify_power_limit(reading: GpuReading, policy: ThermalPolicy) -> Optional[bool]:
    """True/False when a check applies; None when it cannot (no GPU,
    no reading, or the profile declares no expected limit)."""
    if reading.state is not GpuState.OK or reading.power_limit_w is None:
        return None
    if policy.expected_power_limit_w is None:
        return None
    return abs(reading.power_limit_w - policy.expected_power_limit_w) < 0.005


def preflight_ok(reading: GpuReading, policy: ThermalPolicy) -> Optional[bool]:
    """Legacy gate: temp below the pre-flight ceiling before a launch.
    None when there is no GPU reading to gate on."""
    if reading.state is not GpuState.OK or reading.temp_c is None:
        return None
    return reading.temp_c < policy.preflight_max_c


def fan_action(profile: ScreeningHostProfile, mode: str) -> FanAction:
    """Decide what setting fans to ``mode`` means on this host.

    Never raises and never pretends: with fan control the launcher
    applies via the profile's fan command; without it the discipline
    is WAIVED only when the profile says so explicitly, otherwise it
    is reported unavailable (a launcher must surface that, not hide it).
    """
    validate_capabilities(profile)
    if profile.fan_capability != "none":
        return FanAction("apply", mode, f"via fan command {profile.resolved_fan_cmd}")
    if profile.fan_waived:
        return FanAction(
            "waived", mode, "fan discipline explicitly waived for this host (no fan control)"
        )
    return FanAction(
        "unavailable", mode, "no fan control on this host and discipline not waived"
    )


_FAN_STATE_ATTR_RE = re.compile(r"GPUFanControlState[^\n]*?:\s*([01])\.?(?:\s|$)")
_FAN_STATE_TERSE_RE = re.compile(r"^\s*([01])\.?\s*$")

TimedRunner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _parse_fan_control_state(stdout: str) -> Optional[int]:
    """Parse ``nvidia-settings -q [gpu:N]/GPUFanControlState`` output."""
    text = (stdout or "").strip()
    if not text:
        return None
    m = _FAN_STATE_ATTR_RE.search(text)
    if m:
        return int(m.group(1))
    m_terse = _FAN_STATE_TERSE_RE.match(text.splitlines()[0])
    if m_terse:
        return int(m_terse.group(1))
    return None


def probe_fan_control_state(
    profile: ScreeningHostProfile,
    *,
    timeout_s: float = DEFAULT_FAN_READBACK_TIMEOUT_S,
    display: str = ":0",
    xauthority: str = "/var/run/lightdm/root/:0",
    use_sudo: bool = True,
    gpu_index: int = 0,
    nvidia_settings_bin: str = "nvidia-settings",
    runner: Optional[TimedRunner] = None,
) -> FanReadback:
    """Query ``GPUFanControlState`` under a strict bounded timeout.

    Closes the 2027-01-01 screening-batch hang defect where an unbounded
    ``sudo nvidia-settings -q [gpu:0]/GPUFanControlState`` readback stalled
    a Task B batch for hours. On timeout, missing tool, or query failure,
    returns a named :class:`FanReadback` with ``proceed=True`` so callers
    log the unknown state and continue without blocking the batch.
    """
    if timeout_s <= 0:
        raise ValueError(f"timeout_s must be positive, got {timeout_s!r}")
    validate_capabilities(profile)

    if profile.fan_capability == "none":
        if profile.fan_waived:
            return FanReadback(
                state=FanReadbackState.WAIVED,
                proceed=True,
                detail="fan discipline explicitly waived on this host (fan_capability=none)",
            )
        return FanReadback(
            state=FanReadbackState.NO_CONTROL,
            proceed=True,
            detail="no fan control declared on this host (fan_capability=none)",
        )

    query = f"[gpu:{gpu_index}]/GPUFanControlState"
    if use_sudo:
        argv = [
            "sudo",
            "-n",
            f"DISPLAY={display}",
            f"XAUTHORITY={xauthority}",
            nvidia_settings_bin,
            "-q",
            query,
        ]
    else:
        argv = [nvidia_settings_bin, "-q", query]

    if runner is None:
        if shutil.which(nvidia_settings_bin) is None:
            return FanReadback(
                state=FanReadbackState.UNAVAILABLE,
                proceed=True,
                detail=f"fan probe tool {nvidia_settings_bin!r} not found; proceeding",
            )
        if use_sudo and shutil.which("sudo") is None:
            return FanReadback(
                state=FanReadbackState.UNAVAILABLE,
                proceed=True,
                detail="sudo not found for fan readback; proceeding",
            )

    def _run_bounded(cmd: Sequence[str], limit_s: float) -> "subprocess.CompletedProcess[str]":
        env = os.environ.copy()
        if not use_sudo:
            env["DISPLAY"] = display
            env["XAUTHORITY"] = xauthority
        return subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=limit_s,
            env=env,
        )

    exec_fn = runner or _run_bounded
    t0 = time.monotonic()
    try:
        proc = exec_fn(argv, timeout_s)
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - t0
        return FanReadback(
            state=FanReadbackState.TIMEOUT,
            control_state=None,
            proceed=True,
            elapsed_s=round(elapsed, 4),
            detail=(
                f"nvidia-settings query timed out after {timeout_s:g}s; "
                "fan state unknown, proceeding without blocking batch"
            ),
        )
    except (FileNotFoundError, OSError) as exc:
        elapsed = time.monotonic() - t0
        return FanReadback(
            state=FanReadbackState.UNAVAILABLE,
            control_state=None,
            proceed=True,
            elapsed_s=round(elapsed, 4),
            detail=f"nvidia-settings query error ({exc}); proceeding",
        )

    elapsed = time.monotonic() - t0
    if proc.returncode != 0:
        return FanReadback(
            state=FanReadbackState.UNAVAILABLE,
            control_state=None,
            proceed=True,
            elapsed_s=round(elapsed, 4),
            detail=f"nvidia-settings query failed (rc={proc.returncode}); proceeding",
        )
    parsed = _parse_fan_control_state(proc.stdout or "")
    if parsed is None:
        return FanReadback(
            state=FanReadbackState.UNAVAILABLE,
            control_state=None,
            proceed=True,
            elapsed_s=round(elapsed, 4),
            detail="nvidia-settings output unparseable; fan state unknown, proceeding",
        )
    return FanReadback(
        state=FanReadbackState.OK,
        control_state=parsed,
        proceed=True,
        elapsed_s=round(elapsed, 4),
        detail=f"GPUFanControlState={parsed}",
    )


class ThermalMonitor:
    """The one thermal policy, as a pure state machine.

    Replaces the four divergent monitor loops (audit A3): feed it
    readings, act on the returned action against the exact driver pid.
    NO_GPU readings never produce an action -- there is nothing to
    protect and nothing to kill on a GPU-less host.

    Two holds compose into the one pause: the core hold (set at
    >= pause_c, cleared below resume_c) and the junction hold (set at
    >= junction_pause_c, cleared below junction_resume_c). PAUSE is
    returned when the composed hold first engages, RESUME only when
    BOTH holds have cleared -- a cool core never resumes a run whose
    junction is still hot, and vice versa. A sample with no junction
    value leaves the junction hold exactly as it was.
    """

    def __init__(self, policy: ThermalPolicy) -> None:
        self.policy = policy
        self.paused = False
        self.peak_c: Optional[float] = None
        self.junction_peak_c: Optional[float] = None
        self._hot = 0
        self._blind = 0
        self.pause_cycles = 0
        self.junction_pause_cycles = 0
        self._core_hold = False
        self._junction_hold = False

    @property
    def core_hold(self) -> bool:
        return self._core_hold

    @property
    def junction_hold(self) -> bool:
        return self._junction_hold

    def feed(self, reading: GpuReading) -> ThermalAction:
        if reading.state is GpuState.NO_GPU:
            return ThermalAction.NONE
        if reading.state is GpuState.UNAVAILABLE or reading.temp_c is None:
            self._blind += 1
            if self._blind >= self.policy.blind_samples:
                return ThermalAction.GPU_LOSS
            return ThermalAction.NONE
        self._blind = 0
        temp = reading.temp_c
        if self.peak_c is None or temp > self.peak_c:
            self.peak_c = temp
        if temp >= self.policy.kill_c:
            self._hot += 1
        else:
            self._hot = 0
        if self._hot >= self.policy.kill_samples:
            return ThermalAction.KILL
        # Core hold: hysteresis between pause_c and resume_c.
        if temp >= self.policy.pause_c:
            self._core_hold = True
        elif temp < self.policy.resume_c:
            self._core_hold = False
        # Junction hold: same shape on the junction sensor; a sample
        # without a junction value changes nothing.
        junction = reading.junction_c
        if junction is not None:
            if self.junction_peak_c is None or junction > self.junction_peak_c:
                self.junction_peak_c = junction
            if junction >= self.policy.junction_pause_c:
                if not self._junction_hold:
                    self.junction_pause_cycles += 1
                self._junction_hold = True
            elif junction < self.policy.junction_resume_c:
                self._junction_hold = False
        want_paused = self._core_hold or self._junction_hold
        if want_paused and not self.paused:
            self.paused = True
            self.pause_cycles += 1
            return ThermalAction.PAUSE
        if not want_paused and self.paused:
            self.paused = False
            return ThermalAction.RESUME
        return ThermalAction.NONE


def run_record_fragment(
    profile: ScreeningHostProfile,
    reading: Optional[GpuReading] = None,
    fan_readback: Optional[FanReadback] = None,
) -> dict[str, object]:
    """What a run record should carry about this host's thermal layer:
    the declared capabilities and whether the fan discipline was
    applied, waived, or unavailable -- never silently assumed."""
    validate_capabilities(profile)
    action = fan_action(profile, "screening")
    fragment: dict[str, object] = {
        "host_id": profile.host_id,
        "gpu_capability": profile.gpu_capability,
        "fan_capability": profile.fan_capability,
        "fan_discipline": action.kind,
        "thermal_policy": {
            "pause_c": profile.thermal_pause_c,
            "resume_c": profile.thermal_resume_c,
            "kill_c": profile.thermal_kill_c,
            "kill_samples": profile.thermal_kill_samples,
            "blind_samples": profile.thermal_blind_samples,
            "preflight_max_c": profile.thermal_preflight_max_c,
            "expected_power_limit_w": profile.expected_power_limit_w,
            "junction_pause_c": profile.thermal_junction_pause_c,
            "junction_resume_c": profile.thermal_junction_resume_c,
        },
        # Whether a junction source is declared at all: a run record
        # must be able to say "junction unmeasured -- no source"
        # instead of leaving the gap silent (the 2026-12-01 failure).
        "junction_source": "declared" if profile.junction_probe_cmd.strip() else "none",
    }
    if reading is not None:
        fragment["gpu_state"] = reading.state.value
        fragment["gpu_temp_c"] = reading.temp_c
        fragment["gpu_power_limit_w"] = reading.power_limit_w
        fragment["gpu_junction_c"] = reading.junction_c
    if fan_readback is not None:
        fragment["fan_readback"] = {
            "state": fan_readback.state.value,
            "control_state": fan_readback.control_state,
            "proceed": fan_readback.proceed,
            "elapsed_s": fan_readback.elapsed_s,
            "detail": fan_readback.detail,
        }
    return fragment


def load_thermal_profile(
    profile_path: object = None,
    environ: Optional[Mapping[str, str]] = None,
) -> tuple[ScreeningHostProfile, ThermalPolicy]:
    """Resolve host profile + thermal policy in one call (S1 order)."""
    profile = load_host_profile(profile_path=profile_path, environ=environ)  # type: ignore[arg-type]
    validate_capabilities(profile)
    return profile, policy_from_profile(profile)