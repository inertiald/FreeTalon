"""Screening host-profile support (portability remediation slice S1).

See :mod:`freetalon.screening.host_profile` for the profile itself.
"""

from .host_profile import (
    DEFAULT_CRITIC_ENV_NAME,
    PROFILE_ENV_KEYS,
    ScreeningHostProfile,
    load_host_profile,
    parse_profile_text,
)
from .thermal import (
    GPU_CAPABILITIES,
    FAN_CAPABILITIES,
    THERMAL_ENV_KEYS,
    FanAction,
    GpuReading,
    GpuState,
    ThermalAction,
    ThermalMonitor,
    ThermalPolicy,
    fan_action,
    load_thermal_profile,
    policy_from_profile,
    preflight_ok,
    probe_gpu,
    run_record_fragment,
    verify_power_limit,
)
from .heldout_distribution import (
    MANIFEST_FORMAT,
    build_manifest,
    check_pinned_head,
    classify,
    extract_bundle,
    verify_bundle,
    write_bundle,
)

__all__ = [
    "DEFAULT_CRITIC_ENV_NAME",
    "FAN_CAPABILITIES",
    "GPU_CAPABILITIES",
    "THERMAL_ENV_KEYS",
    "FanAction",
    "GpuReading",
    "GpuState",
    "ThermalAction",
    "ThermalMonitor",
    "ThermalPolicy",
    "fan_action",
    "load_thermal_profile",
    "policy_from_profile",
    "preflight_ok",
    "probe_gpu",
    "run_record_fragment",
    "verify_power_limit",
    "MANIFEST_FORMAT",
    "PROFILE_ENV_KEYS",
    "ScreeningHostProfile",
    "build_manifest",
    "check_pinned_head",
    "classify",
    "extract_bundle",
    "load_host_profile",
    "parse_profile_text",
    "verify_bundle",
    "write_bundle",
]
