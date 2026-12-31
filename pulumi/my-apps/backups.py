"""Scheduled VolSync restic backups, one Secret + ReplicationSource per PVC.

Snapshot copy method, so the source volume is frozen for each sync. The
point-in-time volume goes on a `-scratch` class (Delete reclaim policy) so
VolSync's cleanup actually deletes it instead of leaking a volume per sync;
`scratch_class` must match the source's replica count, because a restore only
clones locally where the snapshot already exists and otherwise syncs the whole
volume across the network (measured: 800 MB onto node6 for an 865 MiB r1 source).
`run_as_user` must be able to read the volume: the mover cannot run as root,
because the NFS export squashes root.
"""

import os

import pulumi
import pulumi_kubernetes as k8s
import pulumi_kubernetes.batch as k8s_batch
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

_cfg = pulumi.Config("my-apps")
_RESTIC_PASSWORD = _cfg.require_secret("resticPassword")

with open(
    os.path.join(os.path.dirname(__file__), "pod-scripts", "restic-check.sh")
) as f:
    RESTIC_CHECK_SCRIPT = f.read()

# Backups are one hour apart so two movers never load the HDD pools at once;
# 07:00 UTC is 03:00 America/New_York.
BACKUP_NAMESPACE = "volsync-system"
NFS_SERVER = "10.10.1.101"
NFS_PATH = "/pvebackup/volsync"
# The export dir is 2775 root:1001, so movers need gid 1001 to create a repo.
EXPORT_GID = 1001


def register(namespace, pvc, run_as_user, hour, scratch_class="linstor-r2-scratch"):
    """Back up `pvc` on the cron hour field `hour` to /mnt/backup/<pvc>."""
    secret = k8s.core.v1.Secret(
        f"{pvc}-restic",
        metadata=ObjectMetaArgs(name=f"restic-{pvc}", namespace=namespace),
        string_data={
            "RESTIC_REPOSITORY": f"/mnt/backup/{pvc}",
            "RESTIC_PASSWORD": _RESTIC_PASSWORD,
        },
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    return k8s.apiextensions.CustomResource(
        f"{pvc}-backup",
        api_version="volsync.backube/v1alpha1",
        kind="ReplicationSource",
        metadata=ObjectMetaArgs(name=f"{pvc}-backup", namespace=namespace),
        spec={
            "sourcePVC": pvc,
            "trigger": {"schedule": f"0 {hour} * * *"},
            "restic": {
                "copyMethod": "Snapshot",
                "volumeSnapshotClassName": "linstor-snap",
                "storageClassName": scratch_class,
                "repository": f"restic-{pvc}",
                "cacheCapacity": "1Gi",
                "retain": {"daily": 7, "weekly": 4, "monthly": 3},
                "pruneIntervalDays": 7,
                "moverVolumes": [
                    {
                        "mountPath": "backup",
                        "volumeSource": {
                            "nfs": {"server": NFS_SERVER, "path": NFS_PATH}
                        },
                    }
                ],
                "moverResources": {
                    "requests": {"cpu": "250m", "memory": "128Mi"},
                    "limits": {"memory": "1Gi"},
                },
                "moverSecurityContext": {
                    "runAsUser": run_as_user,
                    "runAsGroup": EXPORT_GID,
                    "fsGroup": EXPORT_GID,
                },
            },
        },
        opts=pulumi.ResourceOptions(depends_on=[secret]),
    )


# Repos are mode 0400/2700 and the export squashes root, so a container can only
# read repos owned by its own uid: one initContainer per uid, run in order.
# 999 is postgres (immich and forgejo).
CHECK_UIDS = (999, 1000, 1001, 1883)
VOLSYNC_IMAGE = "quay.io/backube/volsync:0.17.0"


def register_check():
    """Monthly `restic check --read-data` over every repo, one container per uid."""
    script = k8s.core.v1.ConfigMap(
        "restic-check-script",
        metadata=ObjectMetaArgs(name="restic-check-script", namespace=BACKUP_NAMESPACE),
        data={"restic-check.sh": RESTIC_CHECK_SCRIPT},
    )

    secret = k8s.core.v1.Secret(
        "restic-check",
        metadata=ObjectMetaArgs(name="restic-check", namespace=BACKUP_NAMESPACE),
        string_data={"RESTIC_PASSWORD": _RESTIC_PASSWORD},
    )

    return k8s_batch.v1.CronJob(
        "restic-check",
        metadata=ObjectMetaArgs(name="restic-check", namespace=BACKUP_NAMESPACE),
        spec=k8s_batch.v1.CronJobSpecArgs(
            schedule="0 4 1 * *",
            concurrency_policy="Forbid",
            job_template=k8s_batch.v1.JobTemplateSpecArgs(
                spec=k8s_batch.v1.JobSpecArgs(
                    backoff_limit=0,
                    active_deadline_seconds=21600,
                    ttl_seconds_after_finished=86400,
                    template=k8s.core.v1.PodTemplateSpecArgs(
                        metadata=ObjectMetaArgs(labels={"app": "restic-check"}),
                        spec=k8s.core.v1.PodSpecArgs(
                            restart_policy="Never",
                            init_containers=[
                                _check_container(uid) for uid in CHECK_UIDS
                            ],
                            # The checks are initContainers, so the pod needs a no-op.
                            containers=[
                                k8s.core.v1.ContainerArgs(
                                    name="noop",
                                    image=VOLSYNC_IMAGE,
                                    command=["/bin/true"],
                                )
                            ],
                            volumes=[
                                k8s.core.v1.VolumeArgs(
                                    name="backup",
                                    nfs=k8s.core.v1.NFSVolumeSourceArgs(
                                        server=NFS_SERVER, path=NFS_PATH
                                    ),
                                ),
                                k8s.core.v1.VolumeArgs(
                                    name="scripts",
                                    config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                        name="restic-check-script"
                                    ),
                                ),
                                k8s.core.v1.VolumeArgs(
                                    name="tmp",
                                    empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs(),
                                ),
                                k8s.core.v1.VolumeArgs(
                                    name="restic-password",
                                    secret=k8s.core.v1.SecretVolumeSourceArgs(
                                        secret_name="restic-check",
                                        default_mode=0o444,
                                    ),
                                ),
                            ],
                        ),
                    ),
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[script, secret]),
    )


def _check_container(uid):
    return k8s.core.v1.ContainerArgs(
        name=f"check-{uid}",
        image=VOLSYNC_IMAGE,
        command=["/bin/sh", "/scripts/restic-check.sh"],
        env=[
            {"name": "HOME", "value": "/tmp"},
            {"name": "XDG_CACHE_HOME", "value": "/tmp/cache"},
            {"name": "REPO_OWNER_UID", "value": str(uid)},
        ],
        resources=k8s.core.v1.ResourceRequirementsArgs(
            requests={"cpu": "250m", "memory": "128Mi"},
            limits={"memory": "1Gi"},
        ),
        security_context=k8s.core.v1.SecurityContextArgs(
            run_as_user=uid,
            run_as_group=EXPORT_GID,
            allow_privilege_escalation=False,
            capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
        ),
        volume_mounts=[
            k8s.core.v1.VolumeMountArgs(name="backup", mount_path="/mnt/backup"),
            k8s.core.v1.VolumeMountArgs(name="scripts", mount_path="/scripts"),
            k8s.core.v1.VolumeMountArgs(name="tmp", mount_path="/tmp"),
            k8s.core.v1.VolumeMountArgs(
                name="restic-password", mount_path="/secrets", read_only=True
            ),
        ],
    )
