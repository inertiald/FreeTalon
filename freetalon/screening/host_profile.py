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
    "FREETALON_HELDOUT_DIR": "heldout_dir",
    "FREETALON_CRITIC_ENV": "critic_env",
    "FREETALON_OLLAMA_BASE_URL": "ollama_base_url",
    "FREETALON_OLLAMA_MODEL": "ollama_model",
    "FREETALON_FAN_CMD": "fan_cmd",
    "FREETALON_GPU_PROBE_CMD": "gpu_probe_cmd",
}

_PATH_FIELDS = {"workspace", "repo_root", "heldout_dir", "critic_env", "fan_cmd"}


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
    heldout_dir: Path | None = None
    critic_env: Path | None = None
    ollama_base_url: str = DEFAULT_OLLAMA_BASE_URL
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    fan_cmd: Path | None = None
    gpu_probe_cmd: str = DEFAULT_GPU_PROBE_CMD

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
    def venv_python(self) -> Path:
        return self.repo_root / ".venv" / "bin" / "python"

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
        fields[field] = Path(value) if field in _PATH_FIELDS else value
    return ScreeningHostProfile(**fields)  # type: ignore[arg-type]
