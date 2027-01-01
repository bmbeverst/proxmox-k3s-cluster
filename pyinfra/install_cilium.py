"""
Stage the Cilium HelmChart manifest on the k3s servers.

k3s's helm-controller installs any HelmChart CR in the server manifests directory,
so running this applies Cilium. Phase 2 only; do not run during phase 1.
After merging a Renovate chart bump, run this again to upgrade, then check the
DaemonSet/operator rollouts.

    pyinfra inventory.py install_cilium.py --limit k3s_servers
"""

from pyinfra import host
from pyinfra.operations import files

k3s_role = host.data.get("k3s_role")
if k3s_role != "server":
    raise Exception(
        "install_cilium.py only targets k3s servers (use --limit k3s_servers)"
    )

files.put(
    name="Stage the Cilium HelmChart manifest",
    src="files/cilium-helmchart.yaml",
    dest="/var/lib/rancher/k3s/server/manifests/cilium.yaml",
    mode="600",
    user="root",
    group="root",
    _sudo=True,
)
