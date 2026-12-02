# Screening portability S4 — thermal/GPU abstraction: design note

Date: 2026-12-01. Slice: screening-portability S4 (audit category A).
Base: 2f909f3 (S1 host profile f2a88fa-lineage, S2 launcher adoption,
S3 held-out distribution all merged). This note is the design half;
the code half is `freetalon/screening/thermal.py`,
`scripts/screening_thermal.sh`, the S1 profile extension in
`freetalon/screening/host_profile.py`, the ported in-repo shell
launchers, and `tests/test_screening_s4_thermal.py`.

## What S4 must solve (audit category A, verbatim shape)

- A1: every thermal/fan/probe line presumes a local NVIDIA GPU; on a
  GPU-less fleet node `nvidia-smi` failing is indistinguishable from
  GPU loss.
- A2: fan control needs sudo + X11 + nvidia-settings; the launchers'
  fan-verify line (`run_heldout.sh:40`, `run_heldout_f100.sh:40`)
  calls `nvidia-settings` directly, bypassing the fan seam, so the
  standing fan discipline silently does not happen on a node.
- A3: the thermal discipline (SIGSTOP >=85C, SIGCONT <78C, kill at
  90C) is duplicated across four monitors with divergent sample
  counts and kill behaviour — no single portable policy exists.
- A4: junction/hotspot telemetry is seeker7-hardware-specific (sudo,
  PTY, /dev/mem reader for the EVGA 3090). Out of scope here: it is a
  per-arm driver concern, not a launcher seam; the abstraction below
  is where a future hotspot capability would be declared.
- A5: drivers verify `power.limit` against seeker7's 300.00W 3090;
  no per-host power profile exists.
- A6: pre-flight gates check the screening host's GPU temp (<70C) —
  under a remote-Ollama design that is the wrong host's GPU unless
  the profile says otherwise; the gate is now policy data on the
  screening host's profile, and returns "not applicable" (None)
  instead of a fabricated pass when there is no GPU reading.
- A7: one-LLM-load serialization stays with the batch drivers (S2/S7
  territory); nothing here changes it.

## Design

1. **Capabilities are declared, never presumed.** The S1 host profile
   gains thermal keys: `FREETALON_GPU_CAPABILITY` (`nvidia`|`none`),
   `FREETALON_FAN_CAPABILITY` (`nvidia-settings`|`none`),
   `FREETALON_FAN_WAIVED` (0|1), `FREETALON_EXPECTED_POWER_LIMIT_W`
   (float, or `none`), and the `FREETALON_THERMAL_*` policy values.
   Unknown capability values fail loudly at load, like unknown keys.
   The S1 surface is unchanged: `as_env()` and the shell `--print`
   dump still carry exactly the original nine keys (pinned by S1/S2
   tests); the thermal keys ride a separate `thermal_env()` / the
   thermal shell dump.
2. **"No GPU" is a first-class state.** `probe_gpu()` returns
   `GpuState.NO_GPU` when the host declares no GPU or the probe tool
   is absent, `UNAVAILABLE` when the probe ran but read nothing (the
   GPU-loss signal on a GPU host), and `OK` with temp/power readings
   otherwise. The monitor never acts on NO_GPU readings.
3. **One policy, as data.** `ThermalPolicy` + `ThermalMonitor` are
   the single implementation of the discipline the four monitors
   duplicated: pause >=85C, resume <78C, kill at 90C sustained for 3
   samples, GPU-loss kill after 3 blind reads. Defaults are the
   legacy seeker7 numbers; the divergent monitors' other counts
   (e.g. the watchdog's 6-sample variant) become a profile choice,
   not a code fork.
4. **The fan discipline is recorded, never assumed.** `fan_action()`
   and the run-record fragment report `applied` / `waived` /
   `unavailable`. Waived requires the profile to say so explicitly
   (`FREETALON_FAN_WAIVED=1`); the fleet-node template declares
   GPU none, fan none + waived, and no expected power limit.
5. **The legacy fan-verify line is replaced.** `fan_verify()` in
   `scripts/screening_thermal.sh` is the seam: with fan control it
   queries through nvidia-settings (guarded, never fatal); without
   it, it logs the waived/unavailable state. The live workspace
   launchers (`run_heldout.sh`, `run_heldout_f100.sh`,
   `run_heldout_screen27.sh`) were ported to it in the same run, and
   the in-repo launchers (`screening_driver_common.sh`,
   `screening_host_profile.sh`) source/declare the thermal layer.
6. **Power verification is a profile check.** `verify_power_limit()`
   compares the probed limit against the profile's expected value
   (300.00W on seeker7) and returns None — not a fabricated pass —
   when no check applies. Nothing in this slice SETS a power limit.

## What this slice does NOT do (no prejudging)

- **S0 is untouched.** A GPU-less host resolves cleanly under both
  S0a (GPU node) and S0b (remote Ollama); under S0b the probes
  describe the screening host, and pointing them at a model host is
  a profile change. (S0 was decided 2026-12-02 after this slice:
  the fleet template now points at the seeker7 fleet-segment Ollama,
  10.50.0.1:11434.)
- No screening run, no GPU load, no fan was actually driven by this
  slice's tests (probe runners are fakes; shell helpers were only
  exercised on no-GPU profiles and in --print/dump mode).
- The four workspace monitors are not rewritten in place; they are
  superseded by the one policy above, and porting them is launcher
  adoption under S7's gate work, not new policy.

## Remaining gaps (S5–S7, verbatim from the audit sketch)

- S5 results collection: host-tagged run records (the fragment in
  `thermal.run_record_fragment` is ready to embed), per-run state,
  scp collect + aggregate mirroring the suite gate.
- S6 critic.env seam completion: default CRITIC_ENV resolution per
  host profile, drivers reading flags via the seam.
- S7 fleet screening gate: a run-screening-gate.sh analogue plus one
  proving batch at a known head against its seeker7 record.
