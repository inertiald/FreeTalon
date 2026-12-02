# Pinned-head delivery (BACKLOG #75)

Gap: S3 `check_pinned_head` verifies a pinned screening HEAD is present
in a fleet node's profile repo, but S3 does not fetch by design. On
node #1 the repo sits at 6605c1b, so pin 50a647d is absent and
check-head fails; the pinned tree exists only as a non-git archive.

Design: delivery is a separate, explicit transport step.

- Source: `build_package` resolves the pin, creates a git bundle for
  exactly that commit, and wraps it in a deterministic tar.gz with a
  sha256 manifest (canonical-JSON package digest, bundle sha256/size),
  following the S3/S5/S6 verify-before-extract pattern.
- Target: `deliver_package` verifies the package (manifest digest,
  bundle hash/size, safe members, bundle lists the pin), runs
  `git bundle verify`, then fetches into
  `refs/pinned-head-delivery/<full-sha>` only. No branch, HEAD,
  working tree, or remote is touched, and S3's run-time check still
  never fetches.
- After fetch, the fetched ref sha and `check_pinned_head` must both
  equal the pin exactly; a caller-supplied expected head that does
  not match the package pin is rejected before fetch, and a tampered
  bundle or manifest is rejected before any fetch.

This does not decide the S0 model-host question (BACKLOG #74).
