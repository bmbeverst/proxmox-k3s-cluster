#!/bin/sh
# Needs NET_ADMIN in the host netns: nftables goes over netlink.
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
# Forward covers DNAT'd service traffic (kube-vip VIPs, NodePorts); input alone
# leaves every LoadBalancer port open.
nftables_hooks:
  - input
  - forward
EOF

exec /usr/local/bin/crowdsec-firewall-bouncer -c "$CONFIG" "$@"
