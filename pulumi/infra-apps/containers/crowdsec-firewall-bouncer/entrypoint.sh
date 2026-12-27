#!/bin/sh
# Render the bouncer config from env, then run it in the foreground.
# nftables mode writes through netlink: the pod needs NET_ADMIN on the host netns.
set -eu

: "${API_URL:?API_URL is required}"
: "${API_KEY:?API_KEY is required}"

CONFIG=/tmp/crowdsec-firewall-bouncer.yaml
cat > "$CONFIG" <<EOF
mode: ${MODE:-nftables}
update_frequency: ${UPDATE_FREQUENCY:-10s}
log_mode: stdout
log_level: ${LOG_LEVEL:-info}
api_url: ${API_URL}
api_key: ${API_KEY}
deny_action: DROP
EOF

exec /usr/local/bin/crowdsec-firewall-bouncer -c "$CONFIG" "$@"
