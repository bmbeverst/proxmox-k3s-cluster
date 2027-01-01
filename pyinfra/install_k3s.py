"""
This script will install k3s on a host and configure journald to not use so much memory.
It will first install on the init node,
then checks that kuberentes is running and then installs on all other nodes.
Skips the k3s install if already installed.
Hosts join as a server unless the inventory sets k3s_role: agent.
"""

from pyinfra import host
from pyinfra.facts.files import Directory
from pyinfra.operations import files, server, systemd

# Get TLS SAN from host info
tls_san = host.data.get("tls_san")

k3s_token = host.data.get("k3s_token")

# Role/host come from inventory; fail loudly on missing values.
k3s_role = host.data.get("k3s_role")
proxmox_host = host.data.get("proxmox_host")
if not k3s_role or not proxmox_host:
    raise Exception("k3s_role and proxmox_host must be set (group_data/all.py)")

# Servers run the k3s unit, agents run k3s-agent.
k3s_service = "k3s-agent" if k3s_role == "agent" else "k3s"

# Check if this is the init node
is_init_node = host.data.get("init_k3s", False)


# Check if k3s is already installed
if host.get_fact(Directory, "/etc/rancher/k3s/"):
    print("k3s is already installed")
else:
    if is_init_node:
        # Install k3s on init node
        server.shell(
            name="Install k3s on init node",
            commands=[
                f'curl -sfL https://get.k3s.io | INSTALL_K3S_SKIP_SELINUX_RPM=true sh -s - --secrets-encryption --token "{k3s_token}" --tls-san "{tls_san}" --cluster-init'  # pylint: disable=line-too-long
            ],
        )

        files.get(
            name="Got k3s.yaml, change 'server:' and move to ~/.kube/config",
            src="/etc/rancher/k3s/k3s.yaml",  # Path on the remote host
            dest="k3s.yaml",  # Path on your local machine
            _sudo=True,
        )
        print("Copied k3s config to local machine at k3s.yaml")

        # Wait for k3s to be ready on init node
        # TODO fix: this executes after the curl commands.
        # server.shell(
        #     name="Wait for k3s to be ready on init node",
        #     commands=[
        #         'until systemctl is-active k3s; do sleep 1; done'
        #     ],
        # )
    else:
        # Get init node IP
        init_node_ip = host.data.get("init_node_ip")

        # Poll init API ~90s; exit non-zero if never up.
        server.shell(
            name="Wait for init node k3s API to be reachable",
            commands=[
                f"for i in $(seq 1 15); do "
                f'if curl -sk --connect-timeout 2 -o /dev/null "https://{init_node_ip}:6443"; then '
                f"exit 0; fi; sleep 2; done; "
                f'echo "init node {init_node_ip}:6443 not reachable after ~30s" >&2; exit 1'
            ],
        )
        # Install k3s as a server or a worker
        if k3s_role == "agent":
            # Agents join via K3S_URL with the shared cluster token.
            server.shell(
                name="Install k3s agent",
                commands=[
                    f'curl -sfL https://get.k3s.io | INSTALL_K3S_SKIP_SELINUX_RPM=true K3S_URL="https://{init_node_ip}:6443" K3S_TOKEN="{k3s_token}" sh -s -'  # pylint: disable=line-too-long
                ],
            )
        else:
            server.shell(
                name="Install k3s server",
                commands=[
                    f'curl -sfL https://get.k3s.io | INSTALL_K3S_SKIP_SELINUX_RPM=true sh -s - --secrets-encryption --token "{k3s_token}" --tls-san "{tls_san}" --server "https://{init_node_ip}:6443"'  # pylint: disable=line-too-long
                ],
                # _timeout=120; GitHub throttling risk.
            )


k3s_config = files.template(
    name="Set kublet, disable servicelb in k3s/config.yaml",
    src="files/k3s_config.yaml",
    dest="/etc/rancher/k3s/config.yaml",
    mode="644",
    user="root",
    group="root",
    advertise_address=host.name,
    k3s_role=k3s_role,
    proxmox_host=proxmox_host,
    _sudo=True,
)

# k3s omits the containerd CNI section when flannel-backend is none.
containerd_template = files.put(
    name="Install containerd config template with Cilium CNI paths",
    src="files/containerd-config-v3.toml.tmpl",
    dest="/var/lib/rancher/k3s/agent/etc/containerd/config-v3.toml.tmpl",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

# Restart k3s if any configuration was changed
systemd.service(
    k3s_service,
    running=True,
    restarted=True,
    _if=lambda: k3s_config.did_change() or containerd_template.did_change(),
    _sudo=True,
)

# Configure journald via a drop-in
journald_dropin = files.put(
    name="Set journald size caps via drop-in",
    src="files/journald-caps.conf",
    dest="/etc/systemd/journald.conf.d/10-size-caps.conf",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)


# Restart journald if the drop-in changed
systemd.service(
    "systemd-journald",
    running=True,
    restarted=True,
    _if=journald_dropin.did_change,
    _sudo=True,
)

# Flatcar has no /etc/lvm/lvm.conf, so the satellite disables udev and loses LV nodes (piraeus-operator#728).
files.put(
    name="Install /etc/lvm/lvm.conf so the LINSTOR satellite keeps udev integration",
    src="files/lvm.conf",
    dest="/etc/lvm/lvm.conf",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

# Load DRBD 9 at boot from the cached build instead of compiling it in the satellite.
files.put(
    name="Install DRBD cache modprobe rule",
    src="files/zz-drbd-cache.conf",
    dest="/etc/modprobe.d/zz-drbd-cache.conf",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

files.put(
    name="Install DRBD modules-load list",
    src="files/drbd-modules-load.conf",
    dest="/etc/modules-load.d/drbd.conf",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

# Cache the DRBD 9 build per kernel: the piraeus loader otherwise compiles it (~2 min)
# on every boot. The timer runs once per boot, 8 min in.
drbd_cache_script = files.put(
    name="Install DRBD module cache script",
    src="files/drbd-module-cache.sh",
    dest="/etc/drbd-module-cache.sh",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

drbd_cache_unit = files.put(
    name="Install DRBD module cache unit",
    src="files/drbd-module-cache.service",
    dest="/etc/systemd/system/drbd-module-cache.service",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

drbd_cache_timer = files.put(
    name="Install DRBD module cache timer",
    src="files/drbd-module-cache.timer",
    dest="/etc/systemd/system/drbd-module-cache.timer",
    mode="644",
    user="root",
    group="root",
    _sudo=True,
)

systemd.service(
    "drbd-module-cache.timer",
    running=True,
    enabled=True,
    daemon_reload=True,
    _if=(
        drbd_cache_script.did_change
        or drbd_cache_unit.did_change
        or drbd_cache_timer.did_change
    ),
    _sudo=True,
)

# Stage OS updates; kured coordinates reboots.
files.line(
    name="Set REBOOT_STRATEGY=off so kured coordinates reboots",
    path="/etc/flatcar/update.conf",
    line=r"^REBOOT_STRATEGY=.*",
    replace="REBOOT_STRATEGY=off",
    _sudo=True,
)
