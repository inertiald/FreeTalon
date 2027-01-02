# OPS-CLI-PAIRING-PROVISIONING-DELIVERY — Wire 6 Pairing, Provisioning & Screening-Delivery CLIs (`ops_cli` 43 -> 49 Domains)

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** https://github.com/inertiald/FreeTalon/pull/109
- **Branch:** `dev/ledger-ops-cli-pairing-provisioning-delivery-2027-01-02`
- **Base:** `main` (`15e77276abffe2dfb6c68dcbf7818e95fa2177ec`)
- **Tip:** `2ec73a57746400181a536c01253d02f8da275000`
- **Date:** 2027-01-02 06:38 PT

## Summary
Wires six additional standalone landed operator CLIs into the lazy-loaded unified `freetalon ops` entrypoint (`freetalon/fleet/ops_cli.py`, `43 -> 49` domains) with zero eager imports and zero file overlap with open unlanded PRs `#107` and `#108`:

- `pairing-identity` (`[fleet]` -> `freetalon.pairing.identity:main`)
- `pairing-updates` (`[fleet]` -> `freetalon.pairing.updates:main`)
- `virtio-initrd` (`[fleet]` -> `freetalon.provisioning.virtio_initrd:main`)
- `ship-heldout` (`[gate]` -> `scripts.ship_heldout:main`)
- `collect-results` (`[gate]` -> `scripts.collect_results:main`)
- `ship-critic-env` (`[gate]` -> `scripts.ship_critic_env:main`)

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_fleet_ops_cli`: **`17/17 PASS x 5 consecutive runs`** (`0.364s`–`0.422s` unittest, `0.864s`–`0.995s` wall, `0` warnings, `0` errors) + post-newline re-verify PASS (`0.359s`).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`SCOPED_CMD: python3 -W error -m unittest tests.test_cli tests.test_fleet_ops_cli`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets & loopback-literal scan: **CLEAN (`0` hits)**; trailing newlines verified on both files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
