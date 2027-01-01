# Create a k3s cluster on Proxmox VMs with Flatcar

## Dev

You need to include the lint and infra groups for dependencies.

`uv sync --all-groups`

Also if coming back after python was updated redo the .venv with `uv venv` `source .venv/bin/activate` `uv sync --active --group lint`

### Lint

Formatting is black + isort, configured in `pyproject.toml` (`[tool.isort]` uses
`profile = "black"`, so the two never fight) and run through
[pre-commit](https://pre-commit.com) — see `.pre-commit-config.yaml`.

Git hooks are local state, so enable them once per clone:

```bash
make hooks       # installs the pre-commit AND pre-push hooks
```

```bash
make lint        # run the hooks over every file
make lint-ci     # exactly what CI runs
```

The hooks fix files in place and then fail, so a failing commit leaves the
correction applied — re-stage and commit again. They check what is *staged*, not
your working tree, so unrelated edits in progress are stashed and restored.

The hook definitions use `repo: local` with the tools from the `lint` group in
`pyproject.toml`/`uv.lock`, so there is no second `rev:` pin to keep in sync.
CI (`.gitlab-ci.yml`) runs the same `pre-commit run --all-files`, but only on
the weekly schedule — pushes are guarded by the local pre-push hook instead.

## Placement

Control-plane nodes carry `node-role.kubernetes.io/control-plane:NoSchedule`
(see `pyinfra/files/k3s_config.yaml`): only DaemonSets and control-plane
components run there. App pods and their `linstor-r2` replicas live on the
workers (node5/node6), so a pod always attaches a local replica.

Control-plane nodes get no `file-thin` pool (`linstorSatelliteConfigurations` in
`pulumi/infra-apps/__main__.py`), so the autoplacer can only put a diskless
replica there. LINSTOR's `DrbdOptions/auto-add-quorum-tiebreaker` (on by default)
then keeps exactly one such replica per volume: two diskful workers plus one
diskless control-plane peer, which is what lets DRBD keep quorum when a worker
drops.

## Components

### Flatcar

Flatcar Container Linux is deployed as a Proxmox VM template using the `proxmox-flatcar` tool. This tool:

- Creates a minimal, immutable Flatcar VM template on Proxmox 8.x
- Uses Ignition for system configuration through Proxmox's CloudInit integration
- Configures base system settings including:
  - Kernel message logging levels
  - Systemd service management (masking unnecessary services)
  - Network configuration through Proxmox CloudInit
- Supports template versioning and recreation
- Automatically handles VM provisioning with proper disk sizing and configuration

The template is designed to be cloned for new k3s nodes, with each node inheriting the base configuration while allowing for node-specific customization through Proxmox's CloudInit interface.

### Pyinfra

Pyinfra is an automation tool used to deploy and manage the k3s cluster. It provides:

- Infrastructure as code capabilities for cluster deployment
- Inventory management for cluster nodes
- Automated deployment of k3s across multiple nodes
- Configuration management for cluster components

The project uses Pyinfra to orchestrate the deployment of k3s across multiple Flatcar nodes, ensuring consistent configuration and automated setup of the cluster.

Run deployments from `pyinfra/`: `group_data/all.py` reads `.vault_pass` relative to the working directory.

```bash
cd pyinfra
uv run --group infra pyinfra inventory.py install_node_exporter.py --limit pve_hosts
```

`pve_hosts` (the hypervisors) connect as root and have no sudo, so their operations must not pass `_sudo=True`. Everything else targets the k3s nodes through `k3s_servers` / `k3s_agents`.

Cilium's HelmChart manifest lives at `pyinfra/files/cilium-helmchart.yaml` and is installed by
k3s's helm-controller after pyinfra stages it into the server manifests directory. Renovate
tracks 1.20.x patch releases with automerge disabled; merging its MR does not deploy. To
upgrade after review, run from the repo root:

```bash
make -C pyinfra cilium
kubectl -n kube-system rollout status ds/cilium
kubectl -n kube-system rollout status deploy/cilium-operator
```

A 1.21+ minor upgrade is a deliberate chart/values change: update this pin and the Cilium
plan's `allowedVersions` rule by hand.

### Pulumi

This the code to manage the kubernetes cluster using Pulumi. It provides a declarative way to define the infrastructure for the Kubernetes cluster, including the nodes, networking, and storage. The project uses Pulumi to automate the deployment of k3s across multiple Flatcar nodes, ensuring consistent configuration and automated setup of the cluster.

Only the infra-apps and infra-bootstrap are used. infra-bootstrap is for the Pulumi Kubernetes Operator, which is responsible for managing the infrastructure for the Kubernetes cluster. The infra-apps is for managing the base applications that will be deployed on the nodes. For example, kured, piraeus, and system-upgrade.

### Ansible

This is no longer used for settting up the Flatcar nodes. It was replaced by Pyinfra for automated deployment of k3s across multiple Flatcar nodes. But Ansible was just bash command in YAML so I moved to Pyinfra.
