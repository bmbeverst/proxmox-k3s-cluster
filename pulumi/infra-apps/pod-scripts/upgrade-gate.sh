#!/bin/sh
# Prepare-container gate for the k3s Plans: opens when this node can leave safely.
# Waits on: control-plane version, this node's DRBD, other nodes' cordon state, other jobs.
# Fails loudly after GATE_DEADLINE_SECS instead of waiting forever. Pod is hostNetwork.
set -u

KUBECTL="/opt/k3s kubectl"
NODE_NAME=${SYSTEM_UPGRADE_NODE_NAME:?SUC must inject SYSTEM_UPGRADE_NODE_NAME}
SELF_POD=${SYSTEM_UPGRADE_POD_NAME:-}
GATE_SECS=${GATE_DEADLINE_SECS:-7200}
EXPORTER_PORT=${DRBD_EXPORTER_PORT:-9942}
PLAN=${CONTROL_PLANE_PLAN:-}
WANT=${SYSTEM_UPGRADE_PLAN_LATEST_VERSION:-}

START_AT=$(date +%s)
DEADLINE_AT=$(( START_AT + GATE_SECS ))

info() { echo "[gate] $*"; }
fatal() { echo "[gate] ERROR: $*" >&2; exit 1; }

# Each check prints a one-line reason, or nothing when it is satisfied.

control_plane_problem() {
    [ -n "$PLAN" ] || return 0
    [ -n "$WANT" ] || { echo "SYSTEM_UPGRADE_PLAN_LATEST_VERSION is unset"; return 0; }
    if ! out=$($KUBECTL get nodes --selector='node-role.kubernetes.io/control-plane' \
        -o jsonpath='{range .items[*]}{.status.nodeInfo.kubeletVersion}{"\n"}{end}'); then
        echo "cannot list control-plane nodes"
        return 0
    fi
    total=$(printf '%s\n' "$out" | grep -c .)
    # kubelet reports v1.37.4+k3s1; the plan's latestVersion is v1.37.4-k3s1.
    stale=$(printf '%s\n' "$out" | tr '+' '-' | grep -v -x -F "$WANT" | grep -c .)
    [ "$total" -gt 0 ] || { echo "no control-plane nodes reported"; return 0; }
    [ "$stale" -eq 0 ] || echo "$stale control-plane nodes still below $WANT"
}

drbd_problem() {
    # Nodes publish v4 and v6 InternalIPs; the exporter answers on v4.
    if ! ip=$($KUBECTL get node "$NODE_NAME" \
        -o jsonpath='{range .status.addresses[?(@.type=="InternalIP")]}{.address}{"\n"}{end}' |
        grep -v ':' | head -n1); then
        echo "cannot read an IPv4 address for node $NODE_NAME"
        return 0
    fi
    if ! metrics=$(wget -qO- "http://$ip:$EXPORTER_PORT/metrics"); then
        echo "drbd exporter on $ip:$EXPORTER_PORT is unreachable"
        return 0
    fi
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
    if ! out=$($KUBECTL get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.spec.unschedulable}{"|"}{.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}'); then
        echo "cannot list nodes"
        return 0
    fi
    printf '%s\n' "$out" | awk -F'|' -v self="$NODE_NAME" '
        $1 == self { next }
        $2 == "true" { out = out "node " $1 " is cordoned; " }
        $3 != "True" { out = out "node " $1 " is NotReady; " }
        END { if (out != "") print out }
    '
}

jobs_problem() {
    # job-name marks apply pods only; this gate runs in one, so skip self.
    if ! pods=$($KUBECTL -n system-upgrade get pods -l job-name --field-selector=status.phase=Running \
        -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'); then
        echo "cannot list apply pods"
        return 0
    fi
    printf '%s\n' "$pods" | grep -v -x -F "$SELF_POD" | grep -q . &&
        echo "another node's apply job is running"
}

info "gate starting on $NODE_NAME"

while :; do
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
