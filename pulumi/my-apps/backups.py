"""Scheduled VolSync restic backups, one Secret + ReplicationSource per PVC.

Snapshot copy method, so the source volume is frozen for each sync. The
point-in-time volume goes on `linstor-r2-scratch` (Delete reclaim policy) so
VolSync's cleanup actually deletes it instead of leaking a volume per sync.
`run_as_user` must be able to read the volume: the mover cannot run as root,
because the NFS export squashes root.
"""

import pulumi
import pulumi_kubernetes as k8s
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

_cfg = pulumi.Config("my-apps")
_RESTIC_PASSWORD = _cfg.require_secret("resticPassword")

# 07:00 UTC is 03:00 America/New_York.
SCHEDULE = "0 7 * * *"
NFS_SERVER = "10.10.1.101"
NFS_PATH = "/pvebackup/volsync"


def register(namespace, pvc, run_as_user):
    """Back up `pvc` daily to /mnt/backup/<pvc> on the NFS export."""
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
            "trigger": {"schedule": SCHEDULE},
            "restic": {
                "copyMethod": "Snapshot",
                "volumeSnapshotClassName": "linstor-snap",
                "storageClassName": "linstor-r2-scratch",
                "repository": f"restic-{pvc}",
                "cacheCapacity": "1Gi",
                "retain": {"daily": 7, "weekly": 4, "monthly": 3},
                "pruneIntervalDays": 7,
                "exclude": {"caches": True},
                "moverVolumes": [
                    {
                        "mountPath": "backup",
                        "volumeSource": {
                            "nfs": {"server": NFS_SERVER, "path": NFS_PATH}
                        },
                    }
                ],
                "moverSecurityContext": {
                    "runAsUser": run_as_user,
                    "runAsGroup": 1001,
                },
            },
        },
        opts=pulumi.ResourceOptions(depends_on=[secret]),
    )
