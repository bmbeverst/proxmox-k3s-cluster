#!/bin/sh
# Emits per-vdev ZFS health for node_exporter's textfile collector on the OMV
# NAS. The stock zfs collector only has pool-level state, which
# stays "online" while a single disk in a redundant vdev sits FAULTED — these
# metrics are what the ZfsVdev* vmalert rules fire on.
#
# Metrics (labels: pool, vdev):
#   zfs_vdev_state{...,state="online|faulted|removed|..."} 1  -- current state only
#   zfs_vdev_errors{...,type="read|write|cksum"} <n>          -- reset by `zpool clear`
#
# Install on OMV (as root):
#   install -m 0755 omv-zfs-textfile.sh /usr/local/sbin/zfs-textfile.sh
#   install -d -o prometheus /var/lib/prometheus/node-exporter
#   # append --collector.textfile.directory=/var/lib/prometheus/node-exporter
#   # to ARGS in /etc/default/prometheus-node-exporter, restart the unit
#   echo '* * * * * root /usr/local/sbin/zfs-textfile.sh' > /etc/cron.d/zfs-textfile
#
# Verify: curl -s localhost:9100/metrics | grep '^zfs_vdev_'
set -eu

DIR=/var/lib/prometheus/node-exporter
OUT=$DIR/zfs-vdev.prom
# Same-dir temp that does not match the collector's *.prom glob; mv is atomic.
TMP=$(mktemp "$OUT.XXXXXX")
trap 'rm -f "$TMP"' EXIT

zpool status -P | awk '
BEGIN {
  print "# HELP zfs_vdev_state Current state of one ZFS vdev (1 = the vdev is in this state)."
  print "# TYPE zfs_vdev_state gauge"
  print "# HELP zfs_vdev_errors ZFS vdev error counters (reset by zpool clear)."
  print "# TYPE zfs_vdev_errors gauge"
}
/^  pool:/ { pool = $2; next }
/^config:/ { inconfig = 1; next }
!inconfig { next }
/^\t/ {
  name = $1; state = tolower($2); r = $3; w = $4; c = $5
  if (name == "NAME" || name == pool) next                          # column header, pool root row
  if (name ~ /^(mirror|raidz[0-9]?|draid[0-9]?|spare|replacing|log|special|dedup)-[0-9]+$/) next # group vdevs; leaves carry the fault
  if (state !~ /^[a-z]+$/) next                                     # section labels (spares/cache/...)
  gsub(/\\/, "\\\\", name); gsub(/"/, "\\\"", name)
  printf "zfs_vdev_state{pool=\"%s\",vdev=\"%s\",state=\"%s\"} 1\n", pool, name, state
  if (r ~ /^[0-9]+$/) {
    printf "zfs_vdev_errors{pool=\"%s\",vdev=\"%s\",type=\"read\"} %d\n", pool, name, r
    printf "zfs_vdev_errors{pool=\"%s\",vdev=\"%s\",type=\"write\"} %d\n", pool, name, w
    printf "zfs_vdev_errors{pool=\"%s\",vdev=\"%s\",type=\"cksum\"} %d\n", pool, name, c
  }
}
' > "$TMP"

mv "$TMP" "$OUT"
trap - EXIT
