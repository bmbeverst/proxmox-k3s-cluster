#!/usr/bin/env bash
# Prints the game version of the Stratum pin: v1.22.7-stratum.3 -> 1.22.7.
#   ./scripts/stratum-game-version.sh pulumi/my-apps/containers/server/vintagestory-version.yaml
set -euo pipefail

PINS=$1
PINNED=$(sed -n 's/^stratum_version:[[:space:]]*//p' "$PINS")

if [[ $PINNED =~ ^v?([0-9]+\.[0-9]+\.[0-9]+)-stratum\.[0-9]+(\.[0-9]+)*$ ]]; then
  printf '%s\n' "${BASH_REMATCH[1]}"
else
  echo "FATAL: stratum_version in $PINS is '$PINNED', not v<X.Y.Z>-stratum.<n>" >&2
  exit 1
fi
