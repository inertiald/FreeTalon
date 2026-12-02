# Screening portability S6 — critic.env seam

Slice S6 turns the operator precedent `ship-critic-env.sh`
(2026-11-29, screening-refactor workspace) into repo code:
`freetalon/screening/critic_env.py` + `scripts/ship_critic_env.py`.

- **Profile-driven destination.** A host's critic.env path comes from
  its S1 profile (`FREETALON_CRITIC_ENV` / `resolved_critic_env`).
  Nothing hardwires seeker7; the seeker7 path appears only as the S1
  default profile's own resolution.
- **Filtering (precedent, unchanged).** Only active `FREETALON_*`
  assignments ship. Credential-like names (KEY/TOKEN/SECRET/PASSWORD/
  PASSWD/CREDENTIAL/PRIVATE/AUTH/BEARER/SESSION/COOKIE), credential-
  like values (known service prefixes, length > 64), non-`FREETALON_*`
  names and unparsed lines are refused — by name and reason only.
  Source comments are not copied.
- **Values are never logged.** Build/verify reports carry names,
  reasons, counts, modes and sha256 digests only. The four production
  flag names are pinned in code; their values appear nowhere in
  reports, tests, or this note.
- **Verification.** sha256 equality with the built copy, delivered
  name set exactly equal to the kept set, no refused name present,
  all four production flag names present, file mode 0600.
- **No live changes.** Build writes only the `--out` path handed to
  it. Transport to a host (fleet SSH/scp per the precedent) and any
  change to a live critic.env stay operator steps; their results are
  checked with the `verify` subcommand.

## Gaps toward S7

- No transport step in repo code (deliberate; see above) — S7's fleet
  gate must wire build → transport → verify as one run record.
- No launcher auto-consumption check: S7 should prove a host's
  launcher resolves the delivered file via its profile.
- S5 (results collection) is complete but unmerged; S7 depends on the
  S5/S6 merges landing.
