#!/bin/sh
# Prepare-container gate for the k3s Plans. prepare runs before cordon and drain,
# so a waiting gate disturbs nothing. It opens when this node can leave without
# costing availability:
#   * the control plane is already on the target version (agent plan only),
#   * every DRBD resource this node knows is Connected, in sync and not suspended,
#   * no other node is cordoned or NotReady (a second drain can cost etcd quorum;
#     kured cordons before it reboots, so this covers a reboot in progress),
#   * no other apply job is running.
# It fails loudly after GATE_DEADLINE_SECS rather than waiting forever: SUC then
# marks the job failed and the plan stops, which SystemUpgradeJobFailed reports.
# Nothing is cordoned on this path, because prepare runs before the drain.
#
# The apply pod is privileged with hostPID/hostNetwork, and the node's own
# drbd-reactor exporter answers on the node IP (job="drbd" scrapes the same port).
# SUC injects SYSTEM_UPGRADE_NODE_NAME (spec.nodeName) into every container.
set -u

KUBECTL="/opt/k3s kubectl"
NODE_NAME=${SYSTEM_UPGRADE_NODE_NAME:?SUC must inject SYSTEM_UPGRADE_NODE_NAME}
SELF_POD=${SYSTEM_UPGRADE_POD_NAME:-}
GATE_SECS=${GATE_DEADLINE_SECS:-7200}
EXPORTER_PORT=${DRBD_EXPORTER_PORT:-9942}
PLAN=${CONTROL_PLANE_PLAN:-}
PREPARE_RC=/tmp/prepare.rc

START_AT=$(date +%s)
DEADLINE_AT=$(( START_AT + GATE_SECS ))

info() { echo "[gate] $*"; }
fatal() { echo "[gate] ERROR: $*" >&2; exit 1; }

# Each check prints a one-line reason, or nothing when it is satisfied.

control_plane_problem() {
    [ -n "$PLAN" ] || return 0
    [ -s "$PREPARE_RC" ] || echo "waiting for $PLAN to finish"
}

drbd_problem() {
    # The nodes publish both an IPv4 and an IPv6 InternalIP; the exporter (and the
    # drbd scrape job) answer on the IPv4 one.
    ip=$($KUBECTL get node "$NODE_NAME" \
        -o jsonpath='{range .status.addresses[?(@.type=="InternalIP")]}{.address}{"\n"}{end}' 2>&1 |
        grep -v ':' | head -n1)
    [ -n "$ip" ] || {
        echo "cannot read an IPv4 address for node $NODE_NAME"
        return 0
    }
    metrics=$(wget -qO- "http://$ip:$EXPORTER_PORT/metrics" 2>&1) || {
        echo "drbd exporter on $ip:$EXPORTER_PORT is unreachable"
        return 0
    }
    printf '%s\n' "$metrics" | grep -q '^drbd_version' || {
        echo "drbd exporter on $ip:$EXPORTER_PORT reports nothing"
        return 0
    }
    printf '%s\n' "$metrics" | awk '
        function bad(line) { if (n == 0) first = line; n++ }
        /^drbd_connection_state\{/ && $0 !~ /drbd_connection_state="Connected"/ && $NF == 1 { bad($0) }
        /^drbd_device_state\{/ && $0 ~ /drbd_device_state="(Inconsistent|Outdated|Failed|DUnknown|Detaching|Attaching|Negotiating)"/ && $NF == 1 { bad($0) }
        /^drbd_peerdevice_outofsync_bytes\{/ && $NF > 0 { bad($0) }
        /^drbd_resource_(suspended|forceiofailures)\{/ && $NF == 1 { bad($0) }
        END { if (n > 0) printf "DRBD not settled (%d bad series, first: %s)\n", n, first }
    '
}

nodes_problem() {
    out=$($KUBECTL get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.spec.unschedulable}{"|"}{.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' 2>&1) || {
        echo "cannot list nodes"
        return 0
    }
    printf '%s\n' "$out" | awk -F'|' -v self="$NODE_NAME" '
        $1 == self { next }
        $2 == "true" { out = out "node " $1 " is cordoned; " }
        $3 != "True" { out = out "node " $1 " is NotReady; " }
        END { if (out != "") print out }
    '
}

jobs_problem() {
    # job-name is set by Kubernetes on apply pods only: the controller pod runs in
    # this namespace too and would otherwise look like an upgrade in progress.
    pods=$($KUBECTL -n system-upgrade get pods -l job-name --field-selector=status.phase=Running \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>&1) || {
        echo "cannot list apply pods"
        return 0
    }
    # This gate runs inside one of them; count only the others.
    printf '%s\n' "$pods" | grep -v -x -F "$SELF_POD" | grep -q . &&
        echo "another node's apply job is running"
}

# Stock upstream wait for the control-plane plan, kept as-is so its logic cannot
# drift; the loop below only needs to know when it finished and how.
if [ -n "$PLAN" ]; then
    ( /bin/upgrade.sh prepare "$PLAN" >&2; echo $? > "$PREPARE_RC" ) &
    info "waiting for $PLAN, then for this node's DRBD to settle"
else
    info "waiting for this node's DRBD to settle"
fi

while :; do
    if [ -s "$PREPARE_RC" ] && [ "$(cat "$PREPARE_RC")" != 0 ]; then
        fatal "upgrade.sh prepare $PLAN exited $(cat "$PREPARE_RC")"
    fi
    reason=$(control_plane_problem)
    [ -z "$reason" ] && reason=$(drbd_problem)
    [ -z "$reason" ] && reason=$(nodes_problem)
    [ -z "$reason" ] && reason=$(jobs_problem)
    if [ -z "$reason" ]; then
        info "gate open after $(( $(date +%s) - START_AT ))s"
        exit 0
    fi
    if [ "$(date +%s)" -ge "$DEADLINE_AT" ]; then
        fatal "gate never opened within ${GATE_SECS}s, last blocker: $reason"
    fi
    info "blocked: $reason"
    sleep 30
done
