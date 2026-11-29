#!/usr/bin/env sh
# Monthly integrity check of every restic repo on the export.
# --read-data actually reads every pack back, so this catches silent corruption.
# Low CPU/IO priority: this runs for hours against the NFS export.
set -eu

REPO_ROOT=/mnt/backup
: "${REPO_OWNER_UID:?REPO_OWNER_UID must be set}"
# The password comes from a mounted Secret, never an env var.
RESTIC_PASSWORD_FILE=/secrets/RESTIC_PASSWORD
export RESTIC_PASSWORD_FILE
[ -r "$RESTIC_PASSWORD_FILE" ] || {
  echo "ERROR: cannot read $RESTIC_PASSWORD_FILE"
  exit 1
}
status=0

NICE=""
command -v nice >/dev/null 2>&1 && NICE="nice -n 19"
IONICE=""
command -v ionice >/dev/null 2>&1 && IONICE="ionice -c 2 -n 7"

for dir in "$REPO_ROOT"/*/; do
  repo="${dir%/}"
  owner=$(stat -c %u "$repo")
  if [ "$owner" != "$REPO_OWNER_UID" ]; then
    continue
  fi
  # Repos are mode 0400/2700 and root is squashed, so only the owning uid can
  # read one: report it instead of silently skipping.
  if [ ! -r "$repo" ]; then
    echo "ERROR: cannot read $repo"
    status=1
    continue
  fi
  # A restic repo has a `config` file at its root.
  if [ ! -f "$repo/config" ]; then
    echo "ERROR: not a restic repo: $repo"
    status=1
    continue
  fi

  echo "== $repo =="
  # --no-lock: repos are owned by each app's mover uid, so a read-only check
  # must not try to write a lock file.
  # shellcheck disable=SC2086
  if $NICE $IONICE restic -r "$repo" check --read-data --no-lock; then
    restic -r "$repo" snapshots --latest 1 --no-lock | tail -3
  else
    echo "FAILED: $repo"
    status=1
  fi
done

echo "restic-check done (status=$status)"
exit "$status"
