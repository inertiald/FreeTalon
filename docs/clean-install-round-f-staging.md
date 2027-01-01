# Clean-Install Round F Transfer-Test Staging

**Goal:** Prove that FreeTalon installs cleanly from documentation alone by two independent cold installers, with an unattended collector-pattern acceptance workload running end-to-end after installation.

This document and `scripts/stage_clean_install_round_f.py` operationalize the Round F transfer test on top of the single-host clean-install gate (`scripts/clean_install_gate.py`).

## 1. Pinned Baseline Verification

The clean-install baseline is pinned at **`4cf5da0`** (2026-12-11; configurable via `--baseline-ref`). Before inviting human installers, the staging harness verifies that the pinned baseline still installs cleanly in a fresh isolated environment without mutating the working tree:

1. Resolves `<baseline_ref>^{commit}` via `git rev-parse --verify` (if absent due to a shallow clone, records a named `BASELINE_MISSING` blocker with exact unshallow instructions).
2. Computes the deterministic release archive digest (`git archive <sha> | sha256sum`).
3. Extracts the archive into an isolated temporary directory and checks:
   - `install.sh` POSIX shell syntax (`sh -n`, when present at that revision),
   - `installer.py` AST parseability and CLI `--help` smoke,
   - `requirements.txt` manifest structure (pinned entries and `--hash=` coverage),
   - Fresh `python3 -m venv` creation on Python `>= 3.11`.

## 2. Install-From-Docs-Alone Audit

Cold installers must succeed using **only** repository documentation—zero tribal knowledge, chat hints, or internal operator notes. `audit_install_docs()` verifies:

- Required documentation sections exist in `README.md` (front-door install, commit pinning, archive SHA-256 verification, network allow-list, and installer invocation).
- Front-door scripts (`install.sh`, `installer.py`) pass syntax/AST checks at the target `HEAD`.
- User-facing install docs contain **zero** internal lab hostnames or private operator home paths. Any violation is recorded as a named `DOCS_GAP` or `INTERNAL_LEAK` blocker.

## 3. Two-Installer Blind Staging Layout

Running:

```bash
python3 scripts/stage_clean_install_round_f.py stage \
  --repo . \
  --stage-dir /tmp/round-f-stage \
  --baseline-ref 4cf5da0
```

produces two independent, blind transfer packets plus top-level readiness reports:

```text
<stage-dir>/
  round_f_staging_report.json
  round_f_staging_report.md
  installer-a/
    TRANSFER_BRIEF.md
    run_manifest.json
    verdict_template.json
  installer-b/
    TRANSFER_BRIEF.md
    run_manifest.json
    verdict_template.json
```

Each installer receives only their own packet directory and follows `README.md` from scratch on a clean host/environment, filling out `verdict_template.json` at the end.

## 4. Acceptance Workload & Deterministic Scoring

The staging harness runs a hermetic local **acceptance-workload probe** (two bounded periodic collection cycles with atomic-JSON durable state, restart reload, monotonic cursor advancement, and SHA-256 provenance stamps) to confirm the acceptance contract executes cleanly before transfer.

Once Installer A and Installer B return their completed verdict JSON files, score Round F deterministically:

```bash
python3 scripts/stage_clean_install_round_f.py score \
  --verdict-a /tmp/round-f-stage/installer-a/verdict_template.json \
  --verdict-b /tmp/round-f-stage/installer-b/verdict_template.json \
  --json
```

Round F **PASSES** if and only if **both** installers independently report:
- `install_succeeded: true`
- `docs_only_no_tribal_help: true`
- `baseline_hash_verified: true`
- `acceptance_workload_passed: true`
- `blocking_issues: []`
