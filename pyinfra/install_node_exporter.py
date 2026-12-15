"""
Install prometheus-node-exporter on the Proxmox hypervisors (scraped as job "pve").

Runs as root: group_data/pve_hosts.py sets ssh_user, and PVE ships no sudo.

    pyinfra inventory.py install_node_exporter.py --limit pve_hosts
"""

from pyinfra.operations import apt, files, server, systemd

PACKAGE = "prometheus-node-exporter"
ARGS_FILE = "/etc/default/prometheus-node-exporter"

apt.update(name="Refresh apt cache")

apt.packages(
    name=f"Install {PACKAGE}",
    packages=[PACKAGE],
)

# PSI is not in the default collector set; PveIoSaturated has nothing without it.
set_args = files.line(
    name="Enable the PSI collector",
    path=ARGS_FILE,
    line=r"^ARGS=.*",
    replace='ARGS="--collector.pressure"',
)

systemd.service(
    name=f"Enable and start {PACKAGE}",
    service=PACKAGE,
    running=True,
    enabled=True,
    restarted=set_args.changed,
)

# Loud: a silently absent PSI series would leave the host unmonitored.
server.shell(
    name="Assert node_exporter serves PSI metrics",
    commands=[
        "curl -sf --max-time 5 http://127.0.0.1:9100/metrics"
        " | grep -q '^node_pressure_io_stalled_seconds_total'"
    ],
)
