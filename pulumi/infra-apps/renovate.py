"""Self-hosted Renovate: a 12-hourly CronJob for this repo only.

- Identity is the `renovate` service account token from stack config.
- Cache (repo clone + containerbase tools) lives on a node-local PVC, so runs are warm.
- No Service: the pod only egresses to gitlab.com and the package registries.
"""

import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

NAMESPACE = "renovate"
IMAGE = f"renovate/renovate:{_versions['renovate_image_tag']}"
# Twice daily, outside the 07:00-14:00 UTC backup window.
SCHEDULE = "17 5,17 * * *"
CACHE_SIZE = "3Gi"
CACHE_DIR = "/cache/renovate"
# Image `USER`; the cache PVC is handed to it via fsGroup.
RENOVATE_UID = 12021
REPO = "proxmox-k3s/proxmox-k3s-cluster"

_cfg = pulumi.Config()
_TOKEN = _cfg.require_secret("renovateToken")
_GITHUB_TOKEN = _cfg.require_secret("renovateGithubToken")
_REGISTRY_USER = _cfg.require("renovateRegistryUser")


def register():
    """Create the namespace, token Secret, cache PVC and the CronJob."""
    namespace = k8s.core.v1.Namespace(
        "renovate",
        metadata=ObjectMetaArgs(name=NAMESPACE),
    )

    env_secret = k8s.core.v1.Secret(
        "renovate-env",
        metadata=ObjectMetaArgs(name="renovate-env", namespace=NAMESPACE),
        string_data={
            "RENOVATE_TOKEN": _TOKEN,
            "RENOVATE_GITHUB_COM_TOKEN": _GITHUB_TOKEN,
            # detectHostRulesFromEnv turns these into a registry.gitlab.com rule.
            "DOCKER_REGISTRY_GITLAB_COM_USERNAME": _REGISTRY_USER,
            "DOCKER_REGISTRY_GITLAB_COM_PASSWORD": _TOKEN,
        },
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    cache = k8s.core.v1.PersistentVolumeClaim(
        "renovate-cache",
        metadata=ObjectMetaArgs(name="renovate-cache", namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            # Node-local scratch: the cache is disposable, no DRBD replicas wanted.
            storage_class_name="local-path",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": CACHE_SIZE},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    container = k8s.core.v1.ContainerArgs(
        name="renovate",
        image=IMAGE,
        env_from=[
            k8s.core.v1.EnvFromSourceArgs(
                secret_ref=k8s.core.v1.SecretEnvSourceArgs(name="renovate-env"),
            )
        ],
        env=[
            {"name": "RENOVATE_PLATFORM", "value": "gitlab"},
            # Self-hosted default is true; a project-scoped token cannot autodiscover.
            {"name": "RENOVATE_AUTODISCOVER", "value": "false"},
            {"name": "RENOVATE_REPOSITORIES", "value": REPO},
            {"name": "RENOVATE_REQUIRE_CONFIG", "value": "required"},
            {"name": "RENOVATE_ONBOARDING", "value": "false"},
            # Default image ships Node only; python/uv are installed on demand.
            {"name": "RENOVATE_BINARY_SOURCE", "value": "install"},
            # Repo and tool caches both live under $RENOVATE_BASE_DIR/cache, the
            # same tree the CI job caches (`renovate/cache/`).
            {"name": "RENOVATE_BASE_DIR", "value": CACHE_DIR},
            {"name": "RENOVATE_DETECT_HOST_RULES_FROM_ENV", "value": "true"},
            {"name": "LOG_LEVEL", "value": "info"},
            {"name": "LOG_FORMAT", "value": "json"},
        ],
        resources=k8s.core.v1.ResourceRequirementsArgs(
            requests={"cpu": "250m", "memory": "512Mi"},
            limits={"cpu": "1", "memory": "1536Mi"},
        ),
        security_context=k8s.core.v1.SecurityContextArgs(
            allow_privilege_escalation=False,
            capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
        ),
        volume_mounts=[
            k8s.core.v1.VolumeMountArgs(name="cache", mount_path="/cache"),
        ],
    )

    return k8s.batch.v1.CronJob(
        "renovate",
        metadata=ObjectMetaArgs(name="renovate", namespace=NAMESPACE),
        spec=k8s.batch.v1.CronJobSpecArgs(
            schedule=SCHEDULE,
            time_zone="Etc/UTC",
            concurrency_policy="Forbid",
            job_template=k8s.batch.v1.JobTemplateSpecArgs(
                spec=k8s.batch.v1.JobSpecArgs(
                    # A failed run must not retry into the next 12h slot.
                    backoff_limit=0,
                    active_deadline_seconds=3600,
                    ttl_seconds_after_finished=86400,
                    template=k8s.core.v1.PodTemplateSpecArgs(
                        metadata=ObjectMetaArgs(labels={"app": "renovate"}),
                        spec=k8s.core.v1.PodSpecArgs(
                            restart_policy="Never",
                            priority_class_name="app-low",
                            automount_service_account_token=False,
                            security_context=k8s.core.v1.PodSecurityContextArgs(
                                # Image runs as uid 12021; chown the PVC once.
                                fs_group=RENOVATE_UID,
                                fs_group_change_policy="OnRootMismatch",
                            ),
                            containers=[container],
                            volumes=[
                                k8s.core.v1.VolumeArgs(
                                    name="cache",
                                    persistent_volume_claim=k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                        claim_name="renovate-cache",
                                    ),
                                ),
                            ],
                        ),
                    ),
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[env_secret, cache]),
    )
