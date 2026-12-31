"""User-facing applications deployed on the k3s cluster.

This module is a thin orchestrator. The actual workloads live in their own
modules and are registered here (so Pulumi constructs every resource from the
`__main__.py` entrypoint):

- `ghost.py`        -> `ghost.register(ghost_namespace)`
- `vintagestory.py` -> `vintagestory.register(vints_namespace)`
- `paseo.py`        -> `paseo.register(paseo_namespace)`
- `spoolman.py`     -> `spoolman.register(spoolman_namespace)`
- `homeassistant.py` -> `homeassistant.register(home_assistant_namespace)`
- `immich.py`       -> `immich.register(immich_namespace)`

Each app lives in its own Namespace for isolation: `ghost`, `vintagestory`,
`paseo`, `spoolman`, `home-assistant` and `immich`.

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
import immich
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
immich_namespace = k8s.core.v1.Namespace(
    "immich",
    metadata=ObjectMetaArgs(name=immich.NAMESPACE),
)
# Owned by infra-apps (VictoriaMetrics chart), so reference it instead of creating it.
monitoring_namespace = k8s.core.v1.Namespace.get("monitoring", "monitoring")
# Owned by infra-apps (`forgejo.py`).
forgejo_namespace = k8s.core.v1.Namespace.get("forgejo", "forgejo")

ghost.register(ghost_namespace)
vintagestory.register(vints_namespace)
paseo.register(paseo_namespace)
spoolman.register(spoolman_namespace)
homeassistant.register(home_assistant_namespace)
immich.register(immich_namespace)
# Daily restic snapshots, one hour apart (07:00-14:00 UTC = 03:00-10:00 ET);
# uid must be able to read each volume.
backups.register(vints_namespace, "vints-data-lvm", 1001, 7)
backups.register(paseo_namespace, "paseo-home-lvm", 1000, 8)
backups.register(paseo_namespace, "paseo-workspace-lvm", 1000, 9)
backups.register(ghost_namespace, "ghost-content-lvm", 1000, 10)
# 12-hourly: the config volume's only copy is on node5, so worst-case loss is 12 h.
backups.register(
    home_assistant_namespace,
    "home-assistant-config-lvm",
    1000,
    "11/12",
    scratch_class="linstor-r1-scratch",
)
backups.register(spoolman_namespace, "spoolman-data-lvm", 1000, 12)
backups.register(home_assistant_namespace, "mosquitto-data-lvm", 1883, 13)
# Chart-generated PVC name; the StatefulSet has one replica, so the suffix is stable.
# r1 source on node5, so its scratch copy must not be 2-replica either.
backups.register(
    monitoring_namespace,
    "server-volume-vmsingle-1247bb1b-victoria-metrics-single-server-0",
    1000,
    14,
    scratch_class="linstor-r1-scratch",
)
# Postgres runs as uid 999; the mover must be able to read the data directory.
backups.register(immich_namespace, "immich-postgres-lvm", immich.POSTGRES_UID, 15)
backups.register(forgejo_namespace, "forgejo-data-lvm", 1000, 16)
# r1 source on node5: its scratch copy must not be 2-replica either.
backups.register(
    forgejo_namespace,
    "forgejo-postgres-lvm",
    999,
    17,
    scratch_class="linstor-r1-scratch",
)
backups.register_check()
