"""Forgejo on k3s, own `forgejo` namespace.

- Rootless image; HTTPS only, Traefik serves forgejo.lenatin.org.
- Repositories and LFS on `linstor-r2-snap`; PostgreSQL on `linstor-r1-snap`.
- Secrets: forgejoDbPassword, forgejoSecretKey (infra-apps stack).
"""

import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi_kubernetes.apiextensions import CustomResource
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

_cfg = pulumi.Config()

FORGEJO_IMAGE = f"codeberg.org/forgejo/forgejo:{_versions['forgejo_image_tag']}"
POSTGRES_IMAGE = f"postgres:{_versions['forgejo_postgres_image_tag']}"

NAMESPACE = "forgejo"

FORGEJO_PORT = 3000
FORGEJO_HOST = "forgejo.lenatin.org"

# Rootless image runs as uid/gid 1000 and owns its work dir.
FORGEJO_UID = 1000
# Work dir of the rootless image: app.ini, repositories, LFS, avatars.
FORGEJO_WORK_DIR = "/var/lib/gitea"

FORGEJO_DATA_VOLUME = "forgejo-data-lvm"
FORGEJO_DATA_SIZE = "5Gi"

# Official postgres image runs its server as uid 999; my-apps' backup mover
# repeats that number, because it cannot import across stacks.
POSTGRES_UID = 999
POSTGRES_PORT = 5432
POSTGRES_DB = "forgejo"
POSTGRES_USER = "forgejo"
POSTGRES_VOLUME = "forgejo-postgres-lvm"
POSTGRES_SIZE = "2Gi"

DB_SECRET = "forgejo-db"
APP_SECRET = "forgejo-app"

# The only replica is on node5.
NODE5_ONLY = k8s.core.v1.AffinityArgs(
    node_affinity=k8s.core.v1.NodeAffinityArgs(
        required_during_scheduling_ignored_during_execution=k8s.core.v1.NodeSelectorArgs(
            node_selector_terms=[
                k8s.core.v1.NodeSelectorTermArgs(
                    match_expressions=[
                        k8s.core.v1.NodeSelectorRequirementArgs(
                            key="kubernetes.io/hostname",
                            operator="In",
                            values=["node5"],
                        ),
                    ],
                ),
            ],
        ),
    ),
)

# Keep every pod off the control-plane nodes.
WORKER_ONLY = k8s.core.v1.AffinityArgs(
    node_affinity=k8s.core.v1.NodeAffinityArgs(
        required_during_scheduling_ignored_during_execution=k8s.core.v1.NodeSelectorArgs(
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
        ),
    ),
)


def _forgejo_route():
    """Hostname route to the app Service."""
    return {
        "match": f"Host(`{FORGEJO_HOST}`)",
        "kind": "Rule",
        "services": [{"name": "forgejo", "port": "http"}],
    }


def _secret_env(name, secret, key):
    return k8s.core.v1.EnvVarArgs(
        name=name,
        value_from=k8s.core.v1.EnvVarSourceArgs(
            secret_key_ref=k8s.core.v1.SecretKeySelectorArgs(name=secret, key=key)
        ),
    )


def register():
    """Create the namespace, Secrets, PVCs, both Deployments and the hostname route."""
    namespace = k8s.core.v1.Namespace(
        "forgejo",
        metadata=ObjectMetaArgs(name=NAMESPACE),
    )

    # Read at initdb only; rotating the secret needs an ALTER ROLE in the DB.
    db_secret = k8s.core.v1.Secret(
        DB_SECRET,
        metadata=ObjectMetaArgs(name=DB_SECRET, namespace=NAMESPACE),
        string_data={"password": _cfg.require_secret("forgejoDbPassword")},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    app_secret = k8s.core.v1.Secret(
        APP_SECRET,
        metadata=ObjectMetaArgs(name=APP_SECRET, namespace=NAMESPACE),
        string_data={"SECRET_KEY": _cfg.require_secret("forgejoSecretKey")},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # r1: one replica on node5's thin pool.
    postgres_storage = k8s.core.v1.PersistentVolumeClaim(
        POSTGRES_VOLUME,
        metadata=ObjectMetaArgs(name=POSTGRES_VOLUME, namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r1-snap",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": POSTGRES_SIZE},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # RWO: Recreate so two writers never share the data directory.
    forgejo_postgres = k8s.apps.v1.Deployment(
        "forgejo-postgres",
        metadata=ObjectMetaArgs(name="forgejo-postgres", namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            strategy=k8s.apps.v1.DeploymentStrategyArgs(type="Recreate"),
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "forgejo-postgres"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "forgejo-postgres"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    termination_grace_period_seconds=60,
                    affinity=NODE5_ONLY,
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="postgres",
                            image=POSTGRES_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=[
                                {"name": "POSTGRES_USER", "value": POSTGRES_USER},
                                {"name": "POSTGRES_DB", "value": POSTGRES_DB},
                                _secret_env("POSTGRES_PASSWORD", DB_SECRET, "password"),
                                {
                                    "name": "POSTGRES_INITDB_ARGS",
                                    "value": "--data-checksums",
                                },
                                # Subdirectory: a lost+found at the mount root
                                # makes initdb refuse it.
                                {
                                    "name": "PGDATA",
                                    "value": "/var/lib/postgresql/data/pgdata",
                                },
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="postgres", container_port=POSTGRES_PORT
                                )
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "50m", "memory": "128Mi"},
                                limits={"cpu": "500m", "memory": "512Mi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                exec_=k8s.core.v1.ExecActionArgs(
                                    command=[
                                        "pg_isready",
                                        "-U",
                                        POSTGRES_USER,
                                        "-d",
                                        POSTGRES_DB,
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
                                    name="dshm", mount_path="/dev/shm"
                                ),
                            ],
                        )
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="postgres-data",
                            persistent_volume_claim=k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                claim_name=POSTGRES_VOLUME
                            ),
                        ),
                        # Default /dev/shm is 64 MiB; postgres needs more.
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
            depends_on=[namespace, db_secret, postgres_storage]
        ),
    )

    forgejo_postgres_service = k8s.core.v1.Service(
        "forgejo-postgres",
        metadata=ObjectMetaArgs(name="forgejo-postgres", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "forgejo-postgres"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="postgres", port=POSTGRES_PORT, target_port=POSTGRES_PORT
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, forgejo_postgres]),
    )

    # r2: both workers, so the pod attaches a local replica.
    forgejo_storage = k8s.core.v1.PersistentVolumeClaim(
        FORGEJO_DATA_VOLUME,
        metadata=ObjectMetaArgs(name=FORGEJO_DATA_VOLUME, namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r2-snap",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": FORGEJO_DATA_SIZE},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    forgejo = k8s.apps.v1.Deployment(
        "forgejo",
        metadata=ObjectMetaArgs(name="forgejo", namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            # RWO: maxSurge=0 avoids double writers.
            strategy=k8s.apps.v1.DeploymentStrategyArgs(
                type="RollingUpdate",
                rolling_update=k8s.apps.v1.RollingUpdateDeploymentArgs(
                    max_surge=0, max_unavailable=1
                ),
            ),
            selector=k8s.meta.v1.LabelSelectorArgs(match_labels={"app": "forgejo"}),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "forgejo"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    affinity=WORKER_ONLY,
                    # The rootless image owns its work dir as uid 1000.
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        fs_group=FORGEJO_UID,
                    ),
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="forgejo",
                            image=FORGEJO_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=[
                                {"name": "APP_NAME", "value": "Forgejo"},
                                {"name": "RUN_USER", "value": "git"},
                                {
                                    "name": "ROOT_URL",
                                    "value": f"https://{FORGEJO_HOST}/",
                                },
                                {"name": "SSH_DOMAIN", "value": FORGEJO_HOST},
                                {"name": "HTTP_PORT", "value": str(FORGEJO_PORT)},
                                # HTTPS only: no sshd, no SSH clone URLs.
                                {"name": "DISABLE_SSH", "value": "true"},
                                {"name": "DB_TYPE", "value": "postgres"},
                                {
                                    "name": "DB_HOST",
                                    "value": f"forgejo-postgres:{POSTGRES_PORT}",
                                },
                                {"name": "DB_NAME", "value": POSTGRES_DB},
                                {"name": "DB_USER", "value": POSTGRES_USER},
                                _secret_env("DB_PASSWD", DB_SECRET, "password"),
                                _secret_env("SECRET_KEY", APP_SECRET, "SECRET_KEY"),
                                {"name": "INSTALL_LOCK", "value": "true"},
                                {"name": "DISABLE_REGISTRATION", "value": "true"},
                                # env-to-ini rewrites these every start; the plain
                                # vars above only seed app.ini at first boot.
                                {
                                    "name": "FORGEJO__server__DOMAIN",
                                    "value": FORGEJO_HOST,
                                },
                                {
                                    "name": "FORGEJO__server__ROOT_URL",
                                    "value": f"https://{FORGEJO_HOST}/",
                                },
                                {
                                    "name": "FORGEJO__server__SSH_DOMAIN",
                                    "value": FORGEJO_HOST,
                                },
                                # The template enables the built-in sshd; we do not serve it.
                                {
                                    "name": "FORGEJO__server__START_SSH_SERVER",
                                    "value": "false",
                                },
                                {
                                    "name": "FORGEJO__server__LFS_START_SERVER",
                                    "value": "true",
                                },
                                # In-cluster postgres has no TLS.
                                {
                                    "name": "FORGEJO__database__SSL_MODE",
                                    "value": "disable",
                                },
                                # Single pod: no Redis needed.
                                {
                                    "name": "FORGEJO__cache__ADAPTER",
                                    "value": "memory",
                                },
                                {
                                    "name": "FORGEJO__session__PROVIDER",
                                    "value": "db",
                                },
                            ],
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="http", container_port=FORGEJO_PORT
                                )
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "100m", "memory": "192Mi"},
                                limits={"cpu": "500m", "memory": "768Mi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/api/healthz",
                                    port=FORGEJO_PORT,
                                ),
                                # Short: a rollout waits on this.
                                initial_delay_seconds=5,
                                period_seconds=5,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            liveness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/api/healthz",
                                    port=FORGEJO_PORT,
                                ),
                                initial_delay_seconds=60,
                                period_seconds=30,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_user=FORGEJO_UID,
                                run_as_group=FORGEJO_UID,
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="forgejo-data",
                                    mount_path=FORGEJO_WORK_DIR,
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="tmp", mount_path="/tmp"
                                ),
                            ],
                        ),
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="forgejo-data",
                            persistent_volume_claim=k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                claim_name=FORGEJO_DATA_VOLUME
                            ),
                        ),
                        # Root filesystem is read-only; the image writes /tmp/gitea.
                        k8s.core.v1.VolumeArgs(
                            name="tmp",
                            empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs(),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, forgejo_storage, forgejo_postgres_service]
        ),
    )

    # Traefik only: an LB VIP serves plain HTTP, where Secure cookies break login.
    forgejo_service = k8s.core.v1.Service(
        "forgejo",
        metadata=ObjectMetaArgs(name="forgejo", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "forgejo"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="http", port=80, target_port=FORGEJO_PORT
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, forgejo]),
    )

    # Default TLSOption demands the Cloudflare client cert; that breaks LAN clients.
    forgejo_tls = CustomResource(
        "forgejo-tls-option",
        api_version="traefik.io/v1alpha1",
        kind="TLSOption",
        metadata=ObjectMetaArgs(name="forgejo", namespace=NAMESPACE),
        spec={"minVersion": "VersionTLS12"},
        opts=pulumi.ResourceOptions(depends_on=[forgejo_service]),
    )

    # Plain http redirects here; Traefik has no cluster-wide redirect.
    forgejo_redirect = CustomResource(
        "forgejo-https-redirect",
        api_version="traefik.io/v1alpha1",
        kind="Middleware",
        metadata=ObjectMetaArgs(name="forgejo-https-redirect", namespace=NAMESPACE),
        spec={"redirectScheme": {"scheme": "https", "permanent": True}},
        opts=pulumi.ResourceOptions(depends_on=[forgejo_service]),
    )

    # One IngressRoute per entrypoint: redirect on `web`, serve on `websecure`.
    CustomResource(
        "forgejo-ingressroute-web",
        api_version="traefik.io/v1alpha1",
        kind="IngressRoute",
        metadata=ObjectMetaArgs(name="forgejo-web", namespace=NAMESPACE),
        spec={
            "entryPoints": ["web"],
            "routes": [
                {
                    **_forgejo_route(),
                    "middlewares": [{"name": "forgejo-https-redirect"}],
                }
            ],
        },
        opts=pulumi.ResourceOptions(depends_on=[forgejo_redirect]),
    )

    CustomResource(
        "forgejo-ingressroute",
        api_version="traefik.io/v1alpha1",
        kind="IngressRoute",
        metadata=ObjectMetaArgs(name="forgejo", namespace=NAMESPACE),
        spec={
            "entryPoints": ["websecure"],
            "routes": [_forgejo_route()],
            "tls": {"options": {"name": "forgejo"}},
        },
        opts=pulumi.ResourceOptions(depends_on=[forgejo_tls]),
    )
