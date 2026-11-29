"""User-facing applications deployed on the k3s cluster.

This module is a thin orchestrator. The actual workloads live in their own
modules and are registered here (so Pulumi constructs every resource from the
`__main__.py` entrypoint):

- `ghost.py`        -> `ghost.register(ghost_namespace)`
- `vintagestory.py` -> `vintagestory.register(vints_namespace)`
- `paseo.py`        -> `paseo.register(paseo_namespace)`
- `spoolman.py`     -> `spoolman.register(spoolman_namespace)`
- `homeassistant.py` -> `homeassistant.register(home_assistant_namespace)`

Each app lives in its own Namespace for isolation: `ghost`, `vintagestory`,
`paseo`, `spoolman` and `home-assistant`.

my-apps does not need to wait on the infrastructure stacks (infra-bootstrap,
infra-apps) inside this program anymore: that ordering is expressed declaratively
on the PKO `Stack` custom resource (`my-apps` depends on `infra-bootstrap` and
`infra-apps`) via `spec.prerequisites` in `infra-bootstrap/__main__.py`, so PKO
runs this stack only once the infra stacks have succeeded.
"""

import pulumi_kubernetes as k8s
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

import backups
import ghost
import homeassistant
import paseo
import spoolman
import vintagestory

# One namespace per app; names owned by their modules.
ghost_namespace = k8s.core.v1.Namespace(
    "ghost",
    metadata=ObjectMetaArgs(name=ghost.NAMESPACE),
)
vints_namespace = k8s.core.v1.Namespace(
    "vintagestory",
    metadata=ObjectMetaArgs(name=vintagestory.NAMESPACE),
)
paseo_namespace = k8s.core.v1.Namespace(
    "paseo",
    metadata=ObjectMetaArgs(name=paseo.NAMESPACE),
)
spoolman_namespace = k8s.core.v1.Namespace(
    "spoolman",
    metadata=ObjectMetaArgs(name=spoolman.NAMESPACE),
)
home_assistant_namespace = k8s.core.v1.Namespace(
    "home-assistant",
    metadata=ObjectMetaArgs(name=homeassistant.NAMESPACE),
)

ghost.register(ghost_namespace)
vintagestory.register(vints_namespace)
paseo.register(paseo_namespace)
spoolman.register(spoolman_namespace)
homeassistant.register(home_assistant_namespace)

# Daily restic snapshots; uid must be able to read each volume.
backups.register(ghost_namespace, "ghost-content-lvm", 1000)
backups.register(vints_namespace, "vints-data-lvm", 1001)
backups.register(paseo_namespace, "paseo-home-lvm", 1000)
backups.register(paseo_namespace, "paseo-workspace-lvm", 1000)
backups.register(spoolman_namespace, "spoolman-data-lvm", 1000)
backups.register(home_assistant_namespace, "home-assistant-config-lvm", 1000)
backups.register(home_assistant_namespace, "mosquitto-data-lvm", 1883)
