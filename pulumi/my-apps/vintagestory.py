"""Vintage Story server on k3s, own `vintagestory` namespace.

- CI-built image (`.NET 10` + pinned game).
- Init syncs mods from CI bundle each start.
- World/config on linstor-r2 PVC.
"""

import base64
import json
import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

NAMESPACE = "vintagestory"

# Images built + pushed by CI.
VINTS_REGISTRY = "registry.gitlab.com"
VINTS_REGISTRY_IMAGE_ROOT = f"{VINTS_REGISTRY}/proxmox-k3s/proxmox-k3s-cluster"
VINTS_IMAGE = (
    f"{VINTS_REGISTRY_IMAGE_ROOT}/vints-server:{_versions['vints_server_image_tag']}"
)
# CI-baked mod depot.
VINTS_MODS_IMAGE = f"{VINTS_REGISTRY_IMAGE_ROOT}/vints-mods:latest"

_vints_cfg = pulumi.Config("my-apps")
_vints_registry_user = _vints_cfg.require_secret("vintsRegistryReadUser")
_vints_registry_token = _vints_cfg.require_secret("vintsRegistryReadToken")


def _vints_dockerconfigjson(user, token):
    return json.dumps(
        {
            "auths": {
                VINTS_REGISTRY: {
                    "username": user,
                    "password": token,
                    "auth": base64.b64encode(f"{user}:{token}".encode()).decode(),
                }
            }
        }
    )


_vints_dockerconfig = pulumi.Output.all(
    _vints_registry_user, _vints_registry_token
).apply(lambda ut: _vints_dockerconfigjson(ut[0], ut[1]))

VINTS_PORT = 42420
VINTS_LB_IP = "10.10.1.91"  # kube-vip LoadBalancer VIP (static)
# FIFO for server console stdin.
VINTS_CONSOLE_FIFO = "/tmp/vints-console.fifo"

# Mod pins live in git.
with open(
    os.path.join(
        os.path.dirname(__file__), "containers", "server", "vintagestory-mods.yaml"
    )
) as f:
    _vints_mods = f.read()


def _vints_env():
    # Shared env for init + server.
    return [
        {"name": "DATA_PATH", "value": "/data"},
        {"name": "PORT", "value": str(VINTS_PORT)},
        # FIFO for console commands.
        {"name": "CONSOLE_FIFO", "value": VINTS_CONSOLE_FIFO},
    ]


def register(namespace):
    """Create the Vintage Story Secret/ConfigMap/PVC, its Deployment + Service."""
    vints_regcred = k8s.core.v1.Secret(
        "vints-regcred",
        metadata=ObjectMetaArgs(name="vints-regcred", namespace=NAMESPACE),
        type="kubernetes.io/dockerconfigjson",
        string_data={".dockerconfigjson": _vints_dockerconfig},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    vints_config = k8s.core.v1.ConfigMap(
        "vints-config",
        metadata=ObjectMetaArgs(name="vints-config", namespace=NAMESPACE),
        data={
            "PORT": str(VINTS_PORT),
            "mods.yaml": _vints_mods,
        },
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    vints_data_lvm = k8s.core.v1.PersistentVolumeClaim(
        "vints-data-lvm",
        metadata=ObjectMetaArgs(name="vints-data-lvm", namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r2-snap",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": "16Gi"},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # World data on linstor-r2.
    vints_data = k8s.core.v1.PersistentVolumeClaim(
        "vints-data",
        metadata=ObjectMetaArgs(name="vints-data", namespace=NAMESPACE),
        spec=k8s.core.v1.PersistentVolumeClaimSpecArgs(
            access_modes=["ReadWriteOnce"],
            storage_class_name="linstor-r2",
            resources=k8s.core.v1.VolumeResourceRequirementsArgs(
                requests={"storage": "16Gi"},
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    # Init syncs mods; main runs server.
    vints = k8s.apps.v1.Deployment(
        "vints",
        metadata=ObjectMetaArgs(
            name="vints",
            namespace=NAMESPACE,
            annotations={"reloader.stakater.com/auto": "true"},
        ),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            # delete-then-create instead of two servers on save
            strategy=k8s.apps.v1.DeploymentStrategyArgs(
                type="RollingUpdate",
                rolling_update=k8s.apps.v1.RollingUpdateDeploymentArgs(
                    max_surge=0, max_unavailable=1
                ),
            ),
            selector=k8s.meta.v1.LabelSelectorArgs(match_labels={"app": "vints"}),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(
                    labels={"app": "vints"},
                    # Placeholder so the nested ignore below can resolve
                    annotations={"reloader.stakater.com/last-reloaded-from": "unset"},
                ),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    termination_grace_period_seconds=30,
                    # 60s toleration: fast node-loss recovery.
                    tolerations=[
                        k8s.core.v1.TolerationArgs(
                            key="node.kubernetes.io/not-ready",
                            operator="Exists",
                            effect="NoExecute",
                            toleration_seconds=60,
                        ),
                        k8s.core.v1.TolerationArgs(
                            key="node.kubernetes.io/unreachable",
                            operator="Exists",
                            effect="NoExecute",
                            toleration_seconds=60,
                        ),
                    ],
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        run_as_user=1001,
                        run_as_non_root=True,
                        fs_group=1001,
                    ),
                    image_pull_secrets=[
                        k8s.core.v1.LocalObjectReferenceArgs(name="vints-regcred"),
                    ],
                    init_containers=[
                        # Seeds mods from CI bundle.
                        k8s.core.v1.ContainerArgs(
                            name="vints-mods-seed",
                            image=VINTS_MODS_IMAGE,
                            image_pull_policy="Always",
                            command=[
                                "sh",
                                "-c",
                                "mkdir -p /data/.vints-mods/seed"
                                " && cp -R /bundle/. /data/.vints-mods/seed/",
                            ],
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="vints-data", mount_path="/data"
                                ),
                            ],
                        ),
                        k8s.core.v1.ContainerArgs(
                            name="vints-installer",
                            image=VINTS_IMAGE,
                            image_pull_policy="Always",
                            command=[
                                "/entrypoints/resolve-vints-mods.sh",
                                "--stage",
                                "--mods",
                                "/config/mods.yaml",
                                "--seed",
                                "/data/.vints-mods/seed",
                            ],
                            env=_vints_env(),
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="vints-data", mount_path="/data"
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="vints-config", mount_path="/config"
                                ),
                            ],
                        ),
                    ],
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="vints",
                            image=VINTS_IMAGE,
                            image_pull_policy="Always",
                            command=["/entrypoints/start-vints.sh"],
                            env=_vints_env(),
                            # Console FIFO, no tty.
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            ports=[
                                k8s.core.v1.ContainerPortArgs(
                                    name="game-tcp",
                                    container_port=VINTS_PORT,
                                    protocol="TCP",
                                ),
                                k8s.core.v1.ContainerPortArgs(
                                    name="game-udp",
                                    container_port=VINTS_PORT,
                                    protocol="UDP",
                                ),
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "1000m", "memory": "3Gi"},
                                limits={"memory": "4Gi"},
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                tcp_socket=k8s.core.v1.TCPSocketActionArgs(
                                    port=VINTS_PORT
                                ),
                                initial_delay_seconds=15,
                                period_seconds=10,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            liveness_probe=k8s.core.v1.ProbeArgs(
                                tcp_socket=k8s.core.v1.TCPSocketActionArgs(
                                    port=VINTS_PORT
                                ),
                                initial_delay_seconds=120,  # world load can be slow
                                period_seconds=30,
                                timeout_seconds=5,
                                failure_threshold=3,
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="vints-data", mount_path="/data"
                                ),
                            ],
                        ),
                    ],
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="vints-data",
                            persistent_volume_claim=k8s.core.v1.PersistentVolumeClaimVolumeSourceArgs(
                                claim_name="vints-data-lvm"
                            ),
                        ),
                        k8s.core.v1.VolumeArgs(
                            name="vints-config",
                            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                name="vints-config"
                            ),
                        ),
                    ],
                    affinity=k8s.core.v1.NodeAffinityArgs(
                        preferred_during_scheduling_ignored_during_execution=[
                            k8s.core.v1.PreferredSchedulingTermArgs(
                                weight=100,
                                preference=k8s.core.v1.NodeSelectorTermArgs(
                                    match_expressions=[
                                        k8s.core.v1.NodeSelectorRequirementArgs(
                                            key="proxmox-host",
                                            operator="In",
                                            values=["pve"],
                                        ),
                                    ],
                                ),
                            ),
                        ],
                    ),
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, vints_regcred, vints_data, vints_config],
            ignore_changes=[
                'spec.template.metadata.annotations["reloader.stakater.com/last-reloaded-from"]',
            ],
        ),
    )

    # Local policy: real client IPs via worker kube-vip VIP.
    vints_service = k8s.core.v1.Service(
        "vints",
        metadata=ObjectMetaArgs(name="vints", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "vints"},
            type="LoadBalancer",
            load_balancer_ip=VINTS_LB_IP,
            external_traffic_policy="Local",
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="game-tcp",
                    port=VINTS_PORT,
                    target_port=VINTS_PORT,
                    protocol="TCP",
                ),
                k8s.core.v1.ServicePortArgs(
                    name="game-udp",
                    port=VINTS_PORT,
                    target_port=VINTS_PORT,
                    protocol="UDP",
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, vints]),
    )
