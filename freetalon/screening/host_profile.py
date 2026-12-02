"""Per-host profile for held-out screening (portability slice S1).

The 2026-11-30 screening-portability audit found that the core held-out
launchers already resolve most settings from ``FREETALON_*`` environment
variables, but no per-host profile sets them: every default points at
seeker7, and the Ollama model was an unconditional export in the
launchers (``run_heldout.sh:24`` / ``run_heldout_f100.sh:24``), so a
caller could not override it at all.

This module is slice S1 of the audit's remediation sketch: ONE canonical
definition of the host profile -- the seeker7 defaults, a simple
``KEY=VALUE`` profile file, and caller-environment overrides -- shared
by the Python exam plumbing and (via
``scripts/screening_host_profile.sh``) the shell launchers.

Resolution order, highest precedence first:

1. Caller environment (the existing ``FREETALON_*`` seams).
2. Profile file: the explicit ``profile_path`` argument, else the file
   named by ``FREETALON_HOST_PROFILE``.
3. The seeker7 defaults below.

With neither a profile file nor any caller environment set, the resolved
profile is exactly the behaviour the launchers had before this slice:
same workspace, repo, held-out dir, critic.env, Ollama URL and model,
fan command, and GPU probe. Slice S1 deliberately does NOT decide where
the model lives (audit slice S0: GPU node vs remote Ollama); a profile
for a fleet node simply sets ``FREETALON_OLLAMA_BASE_URL`` (and, if
needed, ``FREETALON_OLLAMA_MODEL``) to whatever S0 decides.

BACKLOG #84: clone source vs grounding root. ``FREETALON_REPO_ROOT``
was conflated: the held-out plumbing used it as the ``git clone``
source (and venv python), while the planner's ``resolve_repo_root()``
uses the same variable as its grounding root. CPU #72 therefore unset
it for the exam child (grounding must fall back to the exam worktree),
which left the clone source falling back to the seeker7 default path
-- nonexistent on a fleet host, so the launcher died there. The clone
source is now its own key, ``FREETALON_CLONE_SOURCE``: when unset it
resolves to the profile's repo root (so a fleet profile pointing
``FREETALON_REPO_ROOT`` at the node's own checkout clones from that
checkout), and it may be set explicitly to differ. Launchers export
it for the exam child and keep ``FREETALON_REPO_ROOT`` unset, so
grounding stays on the exam worktree on every host.

Profile files are data, never code: lines are ``KEY=VALUE`` with an
optional ``export `` prefix and optional surrounding quotes; blank lines
and ``#`` comments are ignored. Unknown keys and malformed lines raise
``ValueError`` -- a misspelled key must fail loudly, not silently fall
back to seeker7 paths on a fleet node.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_HOST_ID = "seeker7"
DEFAULT_WORKSPACE = Path("/home/seeker/freetalon-workspace")
DEFAULT_REPO_ROOT = Path("/home/seeker/projects/FreeTalon")
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "qwen3.8:27b"
DEFAULT_GPU_PROBE_CMD = "nvidia-smi"
DEFAULT_CRITIC_ENV_NAME = "critic.env"

# env key -> ScreeningHostProfile field name
PROFILE_ENV_KEYS: dict[str, str] = {
    "FREETALON_HOST_ID": "host_id",
    "FREETALON_WS": "workspace",
    "FREETALON_REPO_ROOT": "repo_root",
    "FREETALON_CLONE_SOURCE": "clone_source",
    "FREETALON_HELDOUT_DIR": "heldout_dir",
    "FREETALON_CRITIC_ENV": "critic_env",
    "FREETALON_OLLAMA_BASE_URL": "ollama_base_url",
    "FREETALON_OLLAMA_MODEL": "ollama_model",
    "FREETALON_FAN_CMD": "fan_cmd",
    "FREETALON_GPU_PROBE_CMD": "gpu_probe_cmd",
    # Thermal/GPU layer (slice S4, freetalon/screening/thermal.py).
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
    # Junction guard (2026-12-01): GDDR6X junction thresholds + the
    # one-shot junction probe command (empty = no junction source).
    "FREETALON_THERMAL_JUNCTION_PAUSE_C": "thermal_junction_pause_c",
    "FREETALON_THERMAL_JUNCTION_RESUME_C": "thermal_junction_resume_c",
    "FREETALON_JUNCTION_PROBE_CMD": "junction_probe_cmd",
}

_PATH_FIELDS = {
    "workspace",
    "repo_root",
    "clone_source",
    "heldout_dir",
    "critic_env",
    "fan_cmd",
}
_INT_FIELDS = {
    "thermal_pause_c",
    "thermal_resume_c",
    "thermal_kill_c",
    "thermal_kill_samples",
    "thermal_blind_samples",
    "thermal_preflight_max_c",
    "thermal_junction_pause_c",
    "thermal_junction_resume_c",
}
_BOOL_FIELDS = {"fan_waived"}
_GPU_CAPABILITIES = {"nvidia", "none"}
_FAN_CAPABILITIES = {"nvidia-settings", "none"}


def _convert_profile_value(key: str, field: str, value: str) -> object:
    """Type-convert one merged profile value (S4 thermal fields).

    Capability strings are validated here so a typo fails loudly at
    load, exactly like an unknown key; numeric/bool fields raise
    ValueError naming the key. S1 string/path fields pass through.
    """
    if field in _PATH_FIELDS:
        return Path(value)
    if field in _INT_FIELDS:
        try:
            return int(value)
        except ValueError:
            raise ValueError(f"profile key {key}: expected an integer, got {value!r}") from None
    if field in _BOOL_FIELDS:
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes"):
            return True
        if lowered in ("0", "false", "no"):
            return False
        raise ValueError(f"profile key {key}: expected 0/1, got {value!r}")
    if field == "expected_power_limit_w":
        if value.strip().lower() in ("none", ""):
            return None
        try:
            return float(value)
        except ValueError:
            raise ValueError(
                f"profile key {key}: expected a number or 'none', got {value!r}"
            ) from None
    if field == "gpu_capability" and value not in _GPU_CAPABILITIES:
        raise ValueError(
            f"profile key {key}: unknown GPU capability {value!r} "
            f"(expected one of {sorted(_GPU_CAPABILITIES)})"
        )
    if field == "fan_capability" and value not in _FAN_CAPABILITIES:
        raise ValueError(
            f"profile key {key}: unknown fan capability {value!r} "
            f"(expected one of {sorted(_FAN_CAPABILITIES)})"
        )
    return value


def parse_profile_text(text: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` profile text. Data only; nothing is executed."""
    values: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            raise ValueError(f"profile line {lineno}: expected KEY=VALUE, got {raw!r}")
        key = key.strip()
        if key not in PROFILE_ENV_KEYS:
            raise ValueError(f"profile line {lineno}: unknown key {key!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not value:
            raise ValueError(f"profile line {lineno}: empty value for {key}")
        values[key] = value
    return values


@dataclass(frozen=True)
class ScreeningHostProfile:
    """Resolved screening host settings for one host."""

    host_id: str = DEFAULT_HOST_ID
    workspace: Path = DEFAULT_WORKSPACE
    repo_root: Path = DEFAULT_REPO_ROOT
    # BACKLOG #84: the git clone source for exam worktrees. None =
    # follow repo_root (the pre-#84 behaviour on seeker7, and the
    # fleet behaviour once the profile points repo_root at the
    # node's own checkout).
    clone_source: Path | None = None
    heldout_dir: Path | None = None
    critic_env: Path | None = None
    ollama_base_url: str = DEFAULT_OLLAMA_BASE_URL
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    fan_cmd: Path | None = None
    gpu_probe_cmd: str = DEFAULT_GPU_PROBE_CMD
    # Thermal/GPU layer (slice S4): capability declarations + the
    # thermal policy as data. Defaults are the legacy seeker7 values.
    gpu_capability: str = "nvidia"
    fan_capability: str = "nvidia-settings"
    fan_waived: bool = False
    expected_power_limit_w: float | None = 300.0
    thermal_pause_c: int = 85
    thermal_resume_c: int = 78
    thermal_kill_c: int = 90
    thermal_kill_samples: int = 3
    thermal_blind_samples: int = 3
    thermal_preflight_max_c: int = 70
    # Junction guard (2026-12-01, Pat-approved): pause the batch at
    # GDDR6X junction >=100C, resume below 90C, alongside the core
    # guard. junction_probe_cmd is the one-shot probe that prints a
    # junction reading (gputemps --json --once on seeker7); empty
    # declares NO junction source -- the guard then never engages and
    # run records say so, rather than reading nothing silently.
    thermal_junction_pause_c: int = 100
    thermal_junction_resume_c: int = 90
    junction_probe_cmd: str = ""

    @property
    def resolved_heldout_dir(self) -> Path:
        return self.heldout_dir or (self.workspace / "tools" / "heldout")

    @property
    def resolved_critic_env(self) -> Path:
        return self.critic_env or (self.workspace / DEFAULT_CRITIC_ENV_NAME)

    @property
    def resolved_fan_cmd(self) -> Path:
        return self.fan_cmd or (self.workspace / "tools" / "set-gpu-fans.sh")

    @property
    def resolved_clone_source(self) -> Path:
        return self.clone_source or self.repo_root

    @property
    def venv_python(self) -> Path:
        # The venv belongs to the clone source checkout: it is the
        # interpreter that exists BEFORE any exam worktree is cloned.
        return self.resolved_clone_source / ".venv" / "bin" / "python"

    @property
    def logs_dir(self) -> Path:
        return self.workspace / "logs"

    def as_env(self) -> dict[str, str]:
        """The full ``FREETALON_*`` environment a launcher should export."""
        return {
            "FREETALON_HOST_ID": self.host_id,
            "FREETALON_WS": str(self.workspace),
            "FREETALON_REPO_ROOT": str(self.repo_root),
            "FREETALON_HELDOUT_DIR": str(self.resolved_heldout_dir),
            "FREETALON_CRITIC_ENV": str(self.resolved_critic_env),
            "FREETALON_OLLAMA_BASE_URL": self.ollama_base_url,
            "FREETALON_OLLAMA_MODEL": self.ollama_model,
            "FREETALON_FAN_CMD": str(self.resolved_fan_cmd),
            "FREETALON_GPU_PROBE_CMD": self.gpu_probe_cmd,
        }

    def clone_env(self) -> dict[str, str]:
        """The BACKLOG #84 clone-source key (separate from as_env,
        whose nine keys are pinned byte-identical by the S1 tests).
        A launcher exports this for the exam child while leaving
        FREETALON_REPO_ROOT unset, so the child clones from the
        host's own profile repo but grounds on its exam worktree."""
        return {"FREETALON_CLONE_SOURCE": str(self.resolved_clone_source)}

    def thermal_env(self) -> dict[str, str]:
        """The S4 thermal ``FREETALON_*`` keys (separate from as_env,
        whose nine keys are pinned byte-identical by the S1 tests)."""
        return {
            "FREETALON_GPU_CAPABILITY": self.gpu_capability,
            "FREETALON_FAN_CAPABILITY": self.fan_capability,
            "FREETALON_FAN_WAIVED": "1" if self.fan_waived else "0",
            "FREETALON_EXPECTED_POWER_LIMIT_W": (
                "none"
                if self.expected_power_limit_w is None
                else f"{self.expected_power_limit_w:.2f}"
            ),
            "FREETALON_THERMAL_PAUSE_C": str(self.thermal_pause_c),
            "FREETALON_THERMAL_RESUME_C": str(self.thermal_resume_c),
            "FREETALON_THERMAL_KILL_C": str(self.thermal_kill_c),
            "FREETALON_THERMAL_KILL_SAMPLES": str(self.thermal_kill_samples),
            "FREETALON_THERMAL_BLIND_SAMPLES": str(self.thermal_blind_samples),
            "FREETALON_THERMAL_PREFLIGHT_MAX_C": str(self.thermal_preflight_max_c),
            "FREETALON_THERMAL_JUNCTION_PAUSE_C": str(self.thermal_junction_pause_c),
            "FREETALON_THERMAL_JUNCTION_RESUME_C": str(self.thermal_junction_resume_c),
            "FREETALON_JUNCTION_PROBE_CMD": self.junction_probe_cmd,
        }


def load_host_profile(
    profile_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ScreeningHostProfile:
    """Resolve a profile: caller env > profile file > seeker7 defaults."""
    env = os.environ if environ is None else environ
    path: Path | None = None
    if profile_path is not None:
        path = Path(profile_path)
    elif env.get("FREETALON_HOST_PROFILE"):
        path = Path(env["FREETALON_HOST_PROFILE"])
    merged: dict[str, str] = {}
    if path is not None:
        merged.update(parse_profile_text(path.read_text(encoding="utf-8")))
    for key in PROFILE_ENV_KEYS:
        if env.get(key):
            merged[key] = env[key]
    fields: dict[str, object] = {}
    for key, value in merged.items():
        field = PROFILE_ENV_KEYS[key]
        fields[field] = _convert_profile_value(key, field, value)
    return ScreeningHostProfile(**fields)  # type: ignore[arg-type]
