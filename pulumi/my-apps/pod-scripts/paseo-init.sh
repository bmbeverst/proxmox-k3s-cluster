#!/bin/sh
# Init container: chown PVCs, clone PASEO_REPOS into PASEO_WORKSPACE.
# Manifest-carried: paseo.py reads this from git, no rebuild.
# Idempotent, non-destructive: failures are logged, never fatal.
set -eux

chown -R "$PASEO_OWNER" "$PASEO_HOME_DIR" "$PASEO_WORKSPACE"

# SSH: per-repo deploy key + pinned GitLab host keys, 0600, owned by the app uid.
ssh_dir="$PASEO_HOME_DIR/.ssh"
mkdir -p "$ssh_dir"
chmod 700 "$ssh_dir"
# xtrace echoes the test and the value, so the secret-bearing lines run untraced.
set +x
wrote_key=0
if [ -n "${PASEO_K3S_DEPLOY_KEY:-}" ]; then
  printf '%s\n' "$PASEO_K3S_DEPLOY_KEY" >"$ssh_dir/paseo_k3s_deploy_key"
  wrote_key=1
fi
set -x
if [ "$wrote_key" = 1 ]; then
  chmod 600 "$ssh_dir/paseo_k3s_deploy_key"
  echo "INFO: wrote the k3s deploy key" >&2
else
  echo "ERROR: no PASEO_K3S_DEPLOY_KEY; the k3s repo cannot push" >&2
fi
# Published GitLab.com host keys; fingerprints pinned in the runbook.
cat >"$ssh_dir/known_hosts" <<'KNOWN'
gitlab.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAfuCHKVTjquxvt6CM6tdG4SLp1Btn/nOeHHE5UOzRdf
gitlab.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQCsj2bNKTBSpIYDEGk9KxsGh3mySTRgMtXL583qmBpzeQ+jqCMRgBqB98u3z++J1sKlXHWfM9dyhSevkMwSbhoR8XIq/U0tCNyokEi/ueaBMCvbcTHhO7FcwzY92WK4Yt0aGROY5qX2UKSeOvuP4D6TPqKF1onrSzH9bx9XUf2lEdWT/ia1NEKjunUqu1xOB/StKDHMoX4/OKyIzuS0q/T1zOATthvasJFoPrAjkohTyaDUz2LN5JoH839hViyEG82yB+MjcFV5MU3N1l1QL3cVUCh93xSaua1N85qivl+siMkPGbO5xR/En4iEY6K2XPASUEMaieWVNTRCtJ4S8H+9
gitlab.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBFSMqzJeV9rUzU4kWitGjeR4PWSa29SPqJ1fVkhtj3Hw9xjLVXVYrU9QlYWrOLXBpQ6KWjbjTDTdDkoohFzgbEY=
KNOWN
chmod 644 "$ssh_dir/known_hosts"
# Fallback for git run outside a checkout (fresh clone by an agent); core.sshCommand overrides it.
cat >"$ssh_dir/config" <<CONF
Host gitlab.com
  IdentitiesOnly yes
  IdentityFile $ssh_dir/paseo_k3s_deploy_key
  UserKnownHostsFile $ssh_dir/known_hosts
  StrictHostKeyChecking yes
CONF
chmod 600 "$ssh_dir/config"
chown -R "$PASEO_OWNER" "$ssh_dir"

for URL in $PASEO_REPOS; do
  repo="$PASEO_WORKSPACE/${URL##*/}"
  repo="${repo%.git}"
  if [ -d "$repo/.git" ]; then
    # Existing checkout: skip the network round-trip, it dominates a cold start.
    echo "INFO: $repo already cloned; skipping fetch" >&2
  else
    git clone "$URL" "$repo" || echo "ERROR: git clone failed for $repo" >&2
  fi
  if [ -d "$repo/.git" ]; then
    git -C "$repo" rev-parse --verify -q HEAD >/dev/null \
      || echo "ERROR: $repo has no HEAD (incomplete clone)" >&2
    # Remote stays tokenless; insteadOf adds credentials at use time.
    git -C "$repo" remote set-url origin "$URL" \
      || echo "ERROR: could not set the remote for $repo" >&2
    # The k3s repo signs with its own key, repo-local so no global identity can pick the wrong one.
    if [ "$repo" = "${PASEO_K3S_REPO_DIR:-}" ]; then
      git -C "$repo" config core.sshCommand "ssh -i $ssh_dir/paseo_k3s_deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=$ssh_dir/known_hosts -o StrictHostKeyChecking=yes" \
        || echo "ERROR: could not set core.sshCommand for $repo" >&2
    fi
    # Install pre-commit hooks so agent commits stay black/isort clean.
    if [ -f "$repo/.pre-commit-config.yaml" ]; then
      (cd "$repo" && uv run --only-group lint pre-commit install) \
        || echo "ERROR: could not install pre-commit hooks in $repo" >&2
    fi
    chown -R "$PASEO_OWNER" "$repo"
  fi
done
