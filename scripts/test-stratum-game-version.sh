#!/usr/bin/env bash
# Table-driven check for stratum-game-version.sh: "<pin>|<game version>", empty = must fail.
set -euo pipefail

PARSER="$(dirname "$0")/stratum-game-version.sh"

while IFS='|' read -r pin want; do
  got=$("$PARSER" <(printf 'stratum_version: %s\n' "$pin") 2> /dev/null) || got=''
  [ "$got" = "$want" ] || { echo "FAIL '$pin': got '$got', want '$want'"; exit 1; }
done <<'CASES'
v1.22.7-stratum.2|1.22.7
v1.22.7-stratum.3|1.22.7
v1.22.7-stratum.1.1|1.22.7
v1.23.0-stratum.1|1.23.0
1.22.7-stratum.2|1.22.7
v1.22.7-stratum.3-indev.1|
v1.22.7-stratum|
v1.22.7|
v1.22-stratum.1|
v1.22.7.1-stratum.1|
latest|
CASES

echo "all cases pass"
