"""Immich photo library, own `immich` namespace.

- Managed library on the OMV NFS export (`/immich`, NFSv4 pseudo-root path).
- Postgres on `linstor-r2-snap`; Valkey is queue-only, so `emptyDir`. Both are
  app-owned on purpose: Immich needs superuser plus the VectorChord extension, and
  its image tag moves with the server version — not a candidate for a shared,
  infra-apps-managed database.
- API/web scales to zero through the KEDA HTTP add-on (paseo pattern); workers
  stay at one replica because they drain the job queues.
- ML: the desktop GPU is first in `immich-config.json`, with a CPU-only pod in
  this namespace as the failover (Immich retries the next URL when one fails).
- Pods run as uid 1000 so the export keeps `root_squash` (no anon mapping).
"""

import json
import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi_kubernetes.apiextensions import CustomResource
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

# Read from repo; PKO applies it from git, so a config change needs no rebuild.
# The parse is the validation: a typo fails preview instead of both pods at startup.
with open(os.path.join(os.path.dirname(__file__), "immich-config.json")) as f:
    _config_text = f.read()
json.loads(_config_text)

IMMICH_IMAGE = f"ghcr.io/immich-app/immich-server:{_versions['immich_image_tag']}"
POSTGRES_IMAGE = f"ghcr.io/immich-app/postgres:{_versions['immich_postgres_image_tag']}"
VALKEY_IMAGE = f"docker.io/valkey/valkey:{_versions['valkey_image_tag']}"
# CPU-only tag: no suffix. The accelerated tags (-cuda/-openvino/...) pick a device.
ML_IMAGE = (
    f"ghcr.io/immich-app/immich-machine-learning:{_versions['immich_ml_image_tag']}"
)

NAMESPACE = "immich"

IMMICH_PORT = 2283
API_METRICS_PORT = 8081
MICROSERVICES_METRICS_PORT = 8082
VALKEY_PORT = 6379
ML_PORT = 3003

# kube-vip LB VIP: fronts the KEDA interceptor, not immich itself.
IMMICH_LB_IP = "10.10.1.66"

# KEDA HTTP add-on (installed by infra-apps).
KEDA_NAMESPACE = "keda"
# Chart-stable interceptor pod labels.
INTERCEPTOR_SELECTOR = {
    "app.kubernetes.io/component": "interceptor",
    "app.kubernetes.io/name": "http-add-on",
}
# Idle time before the API pod is removed: 15 minutes.
IMMICH_SCALEDOWN_SECONDS = 900

# OMV exports live under /export, which carries fsid=0, so NFSv4 clients mount
# "/immich" and not "/export/immich".
NFS_SERVER = "10.10.1.101"
NFS_PATH = "/immich"
# Empty class: the PV is static, so no provisioner (and no StorageClass) exists.
NFS_STORAGE_CLASS = ""
NFS_MOUNT_OPTIONS = [
    "nfsvers=4.2",
    "noatime",
    "nodiratime",
    "timeo=900",
    "retrans=5",
    "hard",
    "rsize=1048576",
    "wsize=1048576",
    "nconnect=8",
]

MEDIA_VOLUME = "immich-media"
MEDIA_PV = "immich-media-nfs"
POSTGRES_VOLUME = "immich-postgres-lvm"
ML_VOLUME = "immich-ml-cache-lvm"
DATA_DIR = "/data"
CONFIG_DIR = "/config"

# Image `node` user; the NFS export squashes root.
IMMICH_UID = 1000
# Official postgres image; VolSync mover must be able to read the volume.
POSTGRES_UID = 999

# Every pod stays off the control-plane nodes (matches vintagestory.py).
_WORKER_NODE_AFFINITY = k8s.core.v1.NodeAffinityArgs(
    required_during_scheduling_ignored_during_execution=(
        k8s.core.v1.NodeSelectorArgs(
            node_selector_terms=[
                k8s.core.v1.NodeSelectorTermArgs(
                    match_expressions=[
                        k8s.core.v1.NodeSelectorRequirementArgs(
                            key="node-role.kubernetes.io/control-plane",
                            operator="DoesNotExist",
                        ),
                    ],
                ),
            ],
        )
    ),
)

WORKER_ONLY = k8s.core.v1.AffinityArgs(node_affinity=_WORKER_NODE_AFFINITY)

# ML inference is CPU-bound, so keep it off the node running the Immich job
# workers (immich-microservices), which own node5's CPU during a drain. With two
# workers this lands ML on the other one. Preferred, not required: required
# anti-affinity is symmetric, so it would also block the workers from moving onto
# ML's node (e.g. during a kured drain) and wedge the pipeline.
ML_AFFINITY = k8s.core.v1.AffinityArgs(
    node_affinity=_WORKER_NODE_AFFINITY,
    pod_anti_affinity=k8s.core.v1.PodAntiAffinityArgs(
        preferred_during_scheduling_ignored_during_execution=[
            k8s.core.v1.WeightedPodAffinityTermArgs(
                weight=100,
                pod_affinity_term=k8s.core.v1.PodAffinityTermArgs(
                    topology_key="kubernetes.io/hostname",
                    label_selector=k8s.meta.v1.LabelSelectorArgs(
                        match_labels={"app": "immich-microservices"}
                    ),
                ),
            ),
        ],
    ),
)


def _db_env():
    """Env shared by the API and the workers.

    Typed args on purpose: a dict with a snake_case `value_from` key passes
    through untouched and the API server drops it, leaving the password empty.
    """
    return [
        k8s.core.v1.EnvVarArgs(name="DB_HOSTNAME", value="immich-postgres"),
        k8s.core.v1.EnvVarArgs(name="DB_USERNAME", value="immich"),
        k8s.core.v1.EnvVarArgs(name="DB_DATABASE_NAME", value="immich"),
        k8s.core.v1.EnvVarArgs(
            name="DB_PASSWORD",
            value_from=k8s.core.v1.EnvVarSourceArgs(
                secret_key_ref=k8s.core.v1.SecretKeySelectorArgs(
                    name="immich-db", key="password"
                )
            ),
        ),
        k8s.core.v1.EnvVarArgs(name="REDIS_HOSTNAME", value="immich-valkey"),
        # v3.4.2's Prometheus exporter binds the `::` default (IPv6-only), so
        # scrapes against the pod's IPv4 address fail; 0.0.0.0 covers both the
        # API and the metrics listeners.
        k8s.core.v1.EnvVarArgs(name="IMMICH_HOST", value="0.0.0.0"),
        k8s.core.v1.EnvVarArgs(
            name="IMMICH_CONFIG_FILE", value=f"{CONFIG_DIR}/immich-config.json"
        ),
        k8s.core.v1.EnvVarArgs(name="HOME", value="/tmp"),
        k8s.core.v1.EnvVarArgs(name="TZ", value="America/New_York"),
    ]


def register(namespace):
    """Create the NFS volume, Secrets, ConfigMaps, workloads, Service and KEDA."""

    _db_password = pulumi.Config("my-apps").require_secret("immichDbPassword")

    immich_db = k8s.core.v1.Secret(
        "immich-db",
        metadata=ObjectMetaArgs(name="immich-db", namespace=NAMESPACE),
        string_data={"password": _db_password},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    immich_config = k8s.core.v1.ConfigMap(
        "immich-config",
        metadata=ObjectMetaArgs(name="immich-config", namespace=NAMESPACE),
        data={"immich-config.json": _config_text},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # HTTP-only deployment: without this the web UI upgrades every request to
    # https and the VIP stops working. CSP itself is switched off — the default
    # directives block the inline SvelteKit bootstrap script (the UI hangs on
    # its spinner), and there is no HTTPS origin here to protect.
    immich_helmet = k8s.core.v1.ConfigMap(
        "immich-helmet",
        metadata=ObjectMetaArgs(name="immich-helmet", namespace=NAMESPACE),
        data={"helmet.json": '{"contentSecurityPolicy": false}'},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # Static NFS volume: no provisioner needed, and mountOptions mirror the
    # options this workstation uses in /etc/fstab.
    media_pv = k8s.core.v1.PersistentVolume(
        MEDIA_PV,
        metadata=ObjectMetaArgs(name=MEDIA_PV),
        spec=k8s.core.v1.PersistentVolumeSpecArgs(
            capacity={"storage": "1Ti"},
            access_modes=["ReadWriteMany"],
            persistent_volume_reclaim_policy="Retain",
            storage_class_name=NFS_STORAGE_CLASS,
            mount_options=NFS_MOUNT_OPTIONS,
            nfs=k8s.core.v1.NFSVolumeSourceArgs(server=NFS_SERVER, path=NFS_PATH),
        ),
    )

    media = k8s.core.v1.PersistentVolumeClaim(
        MEDIA_VOLUME,
        metadata=ObjectMetaArgs(name=MEDIA_VOLUME, namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteMany"],
            storage_class_name=NFS_STORAGE_CLASS,
            volume_name=MEDIA_PV,
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": "1Ti"},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, media_pv]),
    )

    # 16 Gi: embeddings + indexes + WAL for ~100k assets outgrow the default 8.
    postgres_storage = k8s.core.v1.PersistentVolumeClaim(
        POSTGRES_VOLUME,
        metadata=ObjectMetaArgs(name=POSTGRES_VOLUME, namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r2-snap",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": "16Gi"},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # Model weights only (CLIP + faces, ~2 GiB). Disposable, so scratch + Delete:
    # losing it just re-downloads, and it must not be snapshotted or backed up.
    ml_storage = k8s.core.v1.PersistentVolumeClaim(
        ML_VOLUME,
        metadata=ObjectMetaArgs(name=ML_VOLUME, namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r2-scratch",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": "8Gi"},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    immich_valkey = k8s.apps.v1.Deployment(
        "immich-valkey",
        metadata=ObjectMetaArgs(name="immich-valkey", namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "immich-valkey"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "immich-valkey"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    affinity=WORKER_ONLY,
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="valkey",
                            image=VALKEY_IMAGE,
                            image_pull_policy="IfNotPresent",
                            # Queue-only. noeviction + a maxmemory below the pod
                            # limit returns write errors instead of an OOM kill,
                            # which would take every queued job with it. No RDB
                            # or AOF: `emptyDir` state is worthless after restart.
                            args=[
                                "valkey-server",
                                "--maxmemory",
                                "400mb",
                                "--maxmemory-policy",
                                "noeviction",
                                "--save",
                                "",
                                "--appendonly",
                                "no",
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="redis",
                                    container_port=VALKEY_PORT,
                                )
                            ],
                            # 512Mi: an ingest backlog holds tens of thousands
                            # of BullMQ jobs, and an OOM kill loses them all.
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "50m", "memory": "128Mi"},
                                limits={"memory": "512Mi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                tcp_socket=k8s.core.v1.TCPSocketActionArgs(
                                    port=VALKEY_PORT
                                ),
                                period_seconds=15,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                        )
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # DNS for the clients: DB_HOSTNAME / REDIS_HOSTNAME are Service names.
    immich_postgres_service = k8s.core.v1.Service(
        "immich-postgres",
        metadata=ObjectMetaArgs(name="immich-postgres", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "immich-postgres"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="postgres", port=5432, target_port=5432
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    immich_valkey_service = k8s.core.v1.Service(
        "immich-valkey",
        metadata=ObjectMetaArgs(name="immich-valkey", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "immich-valkey"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="redis", port=VALKEY_PORT, target_port=VALKEY_PORT
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # Recreate, not RollingUpdate: the RWO volume cannot be attached twice.
    immich_postgres = k8s.apps.v1.Deployment(
        "immich-postgres",
        metadata=ObjectMetaArgs(name="immich-postgres", namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            strategy=k8s.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "immich-postgres"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "immich-postgres"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    termination_grace_period_seconds=60,
                    affinity=WORKER_ONLY,
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="postgres",
                            image=POSTGRES_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=[
                                {"name": "POSTGRES_USER", "value": "immich"},
                                {"name": "POSTGRES_DB", "value": "immich"},
                                # POSTGRES_PASSWORD is read at initdb only: rotating
                                # immichDbPassword needs an ALTER ROLE in the DB.
                                k8s.core.v1.EnvVarArgs(
                                    name="POSTGRES_PASSWORD",
                                    value_from=k8s.core.v1.EnvVarSourceArgs(
                                        secret_key_ref=(
                                            k8s.core.v1.SecretKeySelectorArgs(
                                                name="immich-db", key="password"
                                            )
                                        )
                                    ),
                                ),
                                {
                                    "name": "POSTGRES_INITDB_ARGS",
                                    "value": "--data-checksums",
                                },
                                # Subdirectory: a lost+found at the mount root
                                # makes initdb refuse the directory.
                                {
                                    "name": "PGDATA",
                                    "value": "/var/lib/postgresql/data/pgdata",
                                },
                                # Worker thin pools are HDD-backed: disk-based
                                # vector index instead of in-memory HNSW.
                                {"name": "DB_STORAGE_TYPE", "value": "HDD"},
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="postgres",
                                    container_port=5432,
                                )
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "200m", "memory": "512Mi"},
                                limits={"cpu": "1", "memory": "2Gi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                exec_=k8s.core.v1.ExecActionArgs(
                                    command=[
                                        "pg_isready",
                                        "-U",
                                        "immich",
                                        "-d",
                                        "immich",
                                    ],
                                ),
                                period_seconds=15,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="postgres-data",
                                    mount_path="/var/lib/postgresql/data",
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="dshm",
                                    mount_path="/dev/shm",
                                ),
                            ],
                        )
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="postgres-data",
                            persistent_volume_claim=(
                                k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                    claim_name=POSTGRES_VOLUME
                                )
                            ),
                        ),
                        # Default /dev/shm is 64 MiB; postgres wants more.
                        k8s.core.v1.VolumeArgs(
                            name="dshm",
                            empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs(
                                medium="Memory",
                                size_limit="256Mi",
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, immich_db, postgres_storage]
        ),
    )

    immich_server = k8s.apps.v1.Deployment(
        "immich-server",
        metadata=ObjectMetaArgs(
            name="immich-server",
            namespace=NAMESPACE,
            annotations={"reloader.stakater.com/auto": "true"},
        ),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            # Recreate: an image bump runs migrations, and a rolling update
            # would keep the old version draining the same queues.
            strategy=k8s.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "immich-server"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels={"app": "immich-server"},
                ),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    affinity=WORKER_ONLY,
                    # Service links would inject IMMICH_*_PORT variables into a
                    # process that parses IMMICH_* as its own config.
                    enable_service_links=False,
                    # The export squashes root, so the image's `node` user.
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        run_as_user=IMMICH_UID,
                        run_as_group=IMMICH_UID,
                        run_as_non_root=True,
                    ),
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="immich-server",
                            image=IMMICH_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=_db_env()
                            + [
                                {"name": "IMMICH_WORKERS_INCLUDE", "value": "api"},
                                {
                                    "name": "IMMICH_HELMET_FILE",
                                    "value": f"{CONFIG_DIR}/helmet.json",
                                },
                                # Cluster CIDRs, so proxy-supplied addresses are
                                # honoured. With the interceptor's default Cluster
                                # traffic policy those are node IPs, not the
                                # browser's — good enough for rate limiting only.
                                {
                                    "name": "IMMICH_TRUSTED_PROXIES",
                                    "value": "10.42.0.0/16,10.43.0.0/16",
                                },
                                {
                                    "name": "IMMICH_TELEMETRY_INCLUDE",
                                    "value": "api,io,job",
                                },
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="http", container_port=IMMICH_PORT
                                ),
                                k8s.core.v1.ContainerPortArgs(
                                    name="metrics",
                                    container_port=API_METRICS_PORT,
                                ),
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "500m", "memory": "1Gi"},
                                limits={"cpu": "1", "memory": "2Gi"},
                            ),
                            # First start runs migrations behind a Postgres
                            # advisory lock; on HDD-backed storage that is ~18 min
                            # and Immich says not to restart mid-way. 15 min timed
                            # the probe out and the pod restart-looped, so 30 min
                            # (180 x 10s) clears the migration with margin.
                            startup_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/api/server/ping",
                                    port=IMMICH_PORT,
                                ),
                                period_seconds=10,
                                timeout_seconds=5,
                                failure_threshold=180,
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/api/server/ping",
                                    port=IMMICH_PORT,
                                ),
                                period_seconds=15,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            liveness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/api/server/ping",
                                    port=IMMICH_PORT,
                                ),
                                period_seconds=30,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="media", mount_path=DATA_DIR
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="config",
                                    mount_path=f"{CONFIG_DIR}/immich-config.json",
                                    sub_path="immich-config.json",
                                    read_only=True,
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="helmet",
                                    mount_path=f"{CONFIG_DIR}/helmet.json",
                                    sub_path="helmet.json",
                                    read_only=True,
                                ),
                            ],
                        )
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="media",
                            persistent_volume_claim=(
                                k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                    claim_name=MEDIA_VOLUME
                                )
                            ),
                        ),
                        k8s.core.v1.VolumeArgs(
                            name="config",
                            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                name="immich-config"
                            ),
                        ),
                        k8s.core.v1.VolumeArgs(
                            name="helmet",
                            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                name="immich-helmet"
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[
                namespace,
                immich_postgres,
                immich_valkey,
                media,
                immich_config,
                immich_helmet,
                immich_postgres_service,
                immich_valkey_service,
            ],
            ignore_changes=[
                # KEDA owns the replica count (scale to zero).
                "spec.replicas",
            ],
        ),
    )

    immich_microservices = k8s.apps.v1.Deployment(
        "immich-microservices",
        metadata=ObjectMetaArgs(
            name="immich-microservices",
            namespace=NAMESPACE,
            annotations={"reloader.stakater.com/auto": "true"},
        ),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            # Same reason as immich-server: one version runs at a time.
            strategy=k8s.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "immich-microservices"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels={"app": "immich-microservices"},
                ),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    affinity=WORKER_ONLY,
                    # Same reason as immich-server: no injected IMMICH_*_PORT.
                    enable_service_links=False,
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        run_as_user=IMMICH_UID,
                        run_as_group=IMMICH_UID,
                        run_as_non_root=True,
                    ),
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="immich-microservices",
                            image=IMMICH_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=_db_env()
                            + [
                                {"name": "IMMICH_WORKERS_EXCLUDE", "value": "api"},
                                # Job/queue metrics come from the worker, not
                                # from the API pod that sleeps.
                                {
                                    "name": "IMMICH_TELEMETRY_INCLUDE",
                                    "value": "io,job",
                                },
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="metrics",
                                    container_port=MICROSERVICES_METRICS_PORT,
                                )
                            ],
                            # No HTTP health endpoint on the worker; the metrics
                            # port is scraped, not probed.
                            # 4 CPUs for the ingest (was 2, which pinned during
                            # thumbnail + metadata work); node5 has 8 vCPUs.
                            # 6 Gi: the ingest walked 3.3 -> 4.2 Gi in twenty minutes
                            # with a thumbnail backlog, so 5 Gi would have OOM-killed
                            # it. memory.current also carries NFS page cache, so the
                            # limit is headroom, not a target; requests stay low and
                            # the pod is not the scheduler's problem.
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "500m", "memory": "1500Mi"},
                                limits={"cpu": "4", "memory": "6Gi"},
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="media", mount_path=DATA_DIR
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="config",
                                    mount_path=f"{CONFIG_DIR}/immich-config.json",
                                    sub_path="immich-config.json",
                                    read_only=True,
                                ),
                            ],
                        )
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="media",
                            persistent_volume_claim=(
                                k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                    claim_name=MEDIA_VOLUME
                                )
                            ),
                        ),
                        k8s.core.v1.VolumeArgs(
                            name="config",
                            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                name="immich-config"
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[
                namespace,
                immich_postgres,
                immich_valkey,
                media,
                immich_config,
                immich_postgres_service,
                immich_valkey_service,
            ],
        ),
    )

    # CPU-only ML server: the failover for the desktop GPU (see `urls` order in
    # immich-config.json — Immich retries the next URL when one fails, so the
    # desktop stays primary). ML_AFFINITY keeps it off node5, which has ~1.4 CPU
    # free; the limit is that headroom, and the first request downloads the models.
    immich_ml = k8s.apps.v1.Deployment(
        "immich-machine-learning",
        metadata=ObjectMetaArgs(
            name="immich-machine-learning",
            namespace=NAMESPACE,
        ),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            # One pod: a second would download the same models and double the CPU.
            strategy=k8s.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "immich-machine-learning"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "immich-machine-learning"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-low",
                    affinity=ML_AFFINITY,
                    # Same reason as immich-server: no injected IMMICH_*_PORT.
                    enable_service_links=False,
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="immich-machine-learning",
                            image=ML_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=[
                                # Immich's Node client pools sockets far past the
                                # image's 2s keep-alive, and a stale socket drops
                                # the request (jobs are attempts: 1).
                                {
                                    "name": "MACHINE_LEARNING_HTTP_KEEPALIVE_TIMEOUT_S",
                                    "value": "600",
                                },
                                # Default; explicit so the cache volume is obvious.
                                {
                                    "name": "MACHINE_LEARNING_CACHE_FOLDER",
                                    "value": "/cache",
                                },
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="http", container_port=ML_PORT
                                )
                            ],
                            # 1 CPU: node6's free headroom. 2 Gi: the default
                            # models (CLIP + faces, OCR off) peak near 750 MiB,
                            # so 1 Gi would be tight on a bulk pass.
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "250m", "memory": "512Mi"},
                                limits={"cpu": "1", "memory": "2Gi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/ping", port="http"
                                ),
                                # First start downloads models before /ping answers.
                                period_seconds=30,
                                timeout_seconds=5,
                                failure_threshold=5,
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="cache", mount_path="/cache"
                                )
                            ],
                        )
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="cache",
                            persistent_volume_claim=(
                                k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                    claim_name=ML_VOLUME
                                )
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, ml_storage]),
    )

    # Same-namespace name the server resolves: http://immich-machine-learning:3003.
    immich_ml_service = k8s.core.v1.Service(
        "immich-machine-learning",
        metadata=ObjectMetaArgs(name="immich-machine-learning", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "immich-machine-learning"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="http", port=ML_PORT, target_port="http"
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, immich_ml]),
    )

    # ClusterIP only: the interceptor is the only thing that talks to the API.
    immich_service = k8s.core.v1.Service(
        "immich-server",
        metadata=ObjectMetaArgs(name="immich-server", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "immich-server"},
            type="ClusterIP",
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="http",
                    port=IMMICH_PORT,
                    target_port=IMMICH_PORT,
                ),
                k8s.core.v1.ServicePortArgs(
                    name="metrics",
                    port=API_METRICS_PORT,
                    target_port=API_METRICS_PORT,
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, immich_server]),
    )

    # Which hosts/paths wake the API; the ping route answers without waking it.
    immich_route = CustomResource(
        "immich-interceptor-route",
        api_version="http.keda.sh/v1beta1",
        kind="InterceptorRoute",
        metadata=ObjectMetaArgs(name="immich", namespace=NAMESPACE),
        spec={
            "target": {"service": "immich-server", "port": IMMICH_PORT},
            # The VIP is an IP, so the route has to be host-scoped: KEDA picks
            # the first matching route across all apps behind one interceptor,
            # and paseo also claims a hostless "/".
            "rules": [
                {"hosts": [IMMICH_LB_IP], "paths": [{"value": "/"}]},
            ],
            "scalingMetric": {"concurrency": {"targetValue": 10}},
            # No request deadline: uploads and video downloads run long.
            "timeouts": {
                "readiness": "120s",
                "request": "0s",
                "responseHeader": "30s",
            },
            "staticRoutes": [
                {
                    "rules": [{"paths": [{"value": "/api/server/ping"}]}],
                    "response": {"statusCode": 200, "body": "OK"},
                }
            ],
        },
        opts=pulumi.ResourceOptions(depends_on=[namespace, immich_server]),
    )

    # Request-driven scaling: 0 replicas after 15 idle minutes. The workers are
    # not scaled: they drain the job queues.
    immich_scaledobject = CustomResource(
        "immich-scaledobject",
        api_version="keda.sh/v1alpha1",
        kind="ScaledObject",
        metadata=ObjectMetaArgs(name="immich", namespace=NAMESPACE),
        spec={
            # Temporarily 1 for the ingest window: a port-forward target must
            # exist, and the run takes hours. Back to 0 afterwards.
            "minReplicaCount": 1,
            # One API pod is enough: KEDA only has to move between 0 and 1.
            "maxReplicaCount": 1,
            "cooldownPeriod": IMMICH_SCALEDOWN_SECONDS,
            "pollingInterval": 15,
            "scaleTargetRef": {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "name": "immich-server",
            },
            "triggers": [
                {
                    "type": "external-push",
                    "metadata": {
                        "scalerAddress": (
                            "keda-add-ons-http-external-scaler.keda:9090"
                        ),
                        "interceptorRoute": "immich",
                    },
                }
            ],
        },
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, immich_server, immich_route]
        ),
    )

    # The VIP lands on the interceptor, which wakes the API on first request.
    immich_vip = k8s.core.v1.Service(
        "immich-interceptor",
        metadata=ObjectMetaArgs(name="immich-interceptor", namespace=KEDA_NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector=INTERCEPTOR_SELECTOR,
            type="LoadBalancer",
            load_balancer_ip=IMMICH_LB_IP,
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="http",
                    port=IMMICH_PORT,
                    target_port="proxy",
                    protocol="TCP",
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[immich_service, immich_route, immich_scaledobject]
        ),
    )
