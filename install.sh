#!/bin/sh
# FreeTalon front door — Linux / macOS.
#
#   curl -fsSL https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.sh | sh
#
# Thin by design (docs/install-pathway-design.md §2): check the
# environment, fetch the release, pin it, verify it if a release
# hash is provided, then hand off to installer.py — every real
# decision lives there, where the test suite can see it.
set -eu

REPO_URL="https://github.com/inertiald/FreeTalon.git"
DEST="${FREETALON_HOME:-$HOME/FreeTalon}"
MIN_FREE_GB=10

say() { printf '%s\n' "freetalon-install: $*"; }
die() { printf '%s\n' "freetalon-install: ERROR: $*" >&2; exit 1; }

# --- environment checks -------------------------------------------------

OS="$(uname -s)"
case "$OS" in
  Linux|Darwin) ;;
  *) die "unsupported OS '$OS' — on Windows use install.ps1 (see the repo README)" ;;
esac

command -v git >/dev/null 2>&1 || die "git is not installed.
  Debian/Ubuntu: sudo apt install git
  macOS:         xcode-select --install"

command -v python3 >/dev/null 2>&1 || die "python3 is not installed.
  Debian/Ubuntu: sudo apt install python3 python3-venv
  macOS:         brew install python"

PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 11) else 0)')"
[ "$PY_OK" = "1" ] || die "python3 >= 3.11 is required (found: $(python3 --version 2>&1))"

FREE_GB="$(df -Pk "$HOME" | awk 'NR==2 {printf "%d", $4/1024/1024}')"
[ "$FREE_GB" -ge "$MIN_FREE_GB" ] || die "need at least ${MIN_FREE_GB} GB free in $HOME (found ~${FREE_GB} GB)"

# --- fetch + pin ----------------------------------------------------------

if [ -d "$DEST/.git" ]; then
  ORIGIN="$(git -C "$DEST" remote get-url origin)"
  [ "$ORIGIN" = "$REPO_URL" ] || die "$DEST is a checkout of $ORIGIN, not $REPO_URL — set FREETALON_HOME elsewhere"
  say "updating existing checkout in $DEST"
  git -C "$DEST" fetch --tags --quiet origin
else
  say "cloning $REPO_URL into $DEST"
  git clone --quiet "$REPO_URL" "$DEST"
fi

# Pin: newest release tag if one exists, else main. An install is
# only reproducible against a named commit (repo README rule).
TAG="$(git -C "$DEST" describe --tags "$(git -C "$DEST" rev-list --tags --max-count=1 2>/dev/null)" 2>/dev/null || true)"
if [ -n "$TAG" ]; then
  git -C "$DEST" checkout --quiet "$TAG"
  say "pinned release $TAG"
else
  git -C "$DEST" checkout --quiet main
  git -C "$DEST" pull --ff-only --quiet origin main
  say "no release tag found; pinned main"
fi
COMMIT="$(git -C "$DEST" rev-parse HEAD)"
say "commit: $COMMIT"

# Verify: when the release publishes an archive hash (pass it as
# FREETALON_RELEASE_ARCHIVE_SHA256), the checkout must match it.
if [ -n "${FREETALON_RELEASE_ARCHIVE_SHA256:-}" ]; then
  ACTUAL="$(git -C "$DEST" archive HEAD | shasum -a 256 | awk '{print $1}')"
  [ "$ACTUAL" = "$FREETALON_RELEASE_ARCHIVE_SHA256" ] || \
    die "archive hash mismatch — expected $FREETALON_RELEASE_ARCHIVE_SHA256, got $ACTUAL. Stopping: this is not the release you planned to install."
  say "archive hash verified"
fi

# --- delegate --------------------------------------------------------------

say "handing off to installer.py (dashboard: http://127.0.0.1:7860)"
cd "$DEST"
exec python3 installer.py --yes "$@"
