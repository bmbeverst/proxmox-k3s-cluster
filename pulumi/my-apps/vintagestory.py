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
from pulumi_kubernetes.apiextensions import CustomResource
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
# Holds the game port while the server is scaled to zero.
VINTS_STANDIN_IMAGE = (
    f"{VINTS_REGISTRY_IMAGE_ROOT}/vints-standin"
    f":{_versions['vints_standin_image_tag']}"
)
VINTS_STANDIN_METRICS_PORT = 9091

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
                ),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    # The preStop save+stop must finish: at 30s the kubelet SIGKILLs the
                    # server mid-save, which is how a world gets truncated.
                    termination_grace_period_seconds=120,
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
                            # Scale-to-zero must not lose world state: save, then stop cleanly.
                            lifecycle=k8s.core.v1.LifecycleArgs(
                                pre_stop=k8s.core.v1.LifecycleHandlerArgs(
                                    exec_=k8s.core.v1.ExecActionArgs(
                                        command=[
                                            "sh",
                                            "-c",
                                            "vints-console /save || true;"
                                            " vints-console /stop || true",
                                        ],
                                    ),
                                ),
                            ),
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
            depends_on=[namespace, vints_regcred, vints_data_lvm, vints_config],
            ignore_changes=[
                # KEDA owns the replica count (ScaledObject below).
                "spec.replicas",
            ],
        ),
    )

    # The real server, reachable only from the stand-in: a plain ClusterIP so the
    # forwarder can never loop back into the LB Service that fronts it.
    vints_internal = k8s.core.v1.Service(
        "vints-internal",
        metadata=ObjectMetaArgs(name="vints-internal", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "vints"},
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="game-tcp",
                    port=VINTS_PORT,
                    target_port="game-tcp",
                    protocol="TCP",
                ),
                k8s.core.v1.ServicePortArgs(
                    name="game-udp",
                    port=VINTS_PORT,
                    target_port="game-udp",
                    protocol="UDP",
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, vints]),
    )

    # Always-on listener: counts game traffic for KEDA and relays it to the server.
    # Workers only: kube-vip-lb runs there, and with Local traffic policy the VIP is
    # bound only where a local endpoint exists - the stand-in is that endpoint while
    # the server sits at zero replicas.
    vints_standin = k8s.apps.v1.Deployment(
        "vints-standin",
        metadata=ObjectMetaArgs(name="vints-standin", namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            replicas=1,
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "vints-standin"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": "vints-standin"}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-low",
                    image_pull_secrets=[
                        k8s.core.v1.LocalObjectReferenceArgs(name="vints-regcred"),
                    ],
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        run_as_non_root=True,
                    ),
                    affinity=k8s.core.v1.AffinityArgs(
                        node_affinity=k8s.core.v1.NodeAffinityArgs(
                            required_during_scheduling_ignored_during_execution=(
                                k8s.core.v1.NodeSelectorArgs(
                                    node_selector_terms=[
                                        k8s.core.v1.NodeSelectorTermArgs(
                                            match_expressions=[
                                                k8s.core.v1.NodeSelectorRequirementArgs(
                                                    key=(
                                                        "node-role.kubernetes.io"
                                                        "/control-plane"
                                                    ),
                                                    operator="DoesNotExist",
                                                ),
                                            ],
                                        ),
                                    ],
                                )
                            ),
                        ),
                    ),
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="standin",
                            image=VINTS_STANDIN_IMAGE,
                            # Pinned tag: a registry hiccup must not stop the entry point.
                            image_pull_policy="IfNotPresent",
                            env=[
                                {
                                    "name": "VINTS_TARGET",
                                    "value": (
                                        f"vints-internal.{NAMESPACE}"
                                        f".svc.cluster.local:{VINTS_PORT}"
                                    ),
                                },
                            ],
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
                                k8s.core.v1.ContainerPortArgs(
                                    name="metrics",
                                    container_port=VINTS_STANDIN_METRICS_PORT,
                                    protocol="TCP",
                                ),
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "10m", "memory": "32Mi"},
                                limits={"memory": "64Mi"},
                            ),
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            readiness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/healthz",
                                    port=VINTS_STANDIN_METRICS_PORT,
                                ),
                                period_seconds=10,
                            ),
                            liveness_probe=k8s.core.v1.ProbeArgs(
                                http_get=k8s.core.v1.HTTPGetActionArgs(
                                    path="/healthz",
                                    port=VINTS_STANDIN_METRICS_PORT,
                                ),
                                period_seconds=30,
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, vints_regcred, vints_internal],
        ),
    )

    # Local policy: real client IPs via worker kube-vip VIP.
    # Selects the stand-in only: every game packet must pass through it, or KEDA
    # cannot see players, and a connected player can be slept out.
    vints_service = k8s.core.v1.Service(
        "vints",
        metadata=ObjectMetaArgs(name="vints", namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": "vints-standin"},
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
        opts=pulumi.ResourceOptions(depends_on=[namespace, vints, vints_standin]),
    )

    # Cilium enforces CrowdSec bans on the game port (TCP + UDP).
    CustomResource(
        "vints-game-bouncer",
        api_version="cilium.io/v2",
        kind="CiliumNetworkPolicy",
        metadata=ObjectMetaArgs(name="vints-game-bouncer", namespace=NAMESPACE),
        spec={
            "endpointSelector": {"matchLabels": {"app": "vints-standin"}},
            "enableDefaultDeny": {"ingress": False},
            "ingressDeny": [
                {
                    "fromCIDRSet": [
                        {
                            "cidrGroupSelector": {
                                "matchLabels": {
                                    "app.kubernetes.io/managed-by": (
                                        "crowdsec-cilium-bouncer"
                                    )
                                }
                            }
                        }
                    ],
                    "toPorts": [
                        {
                            "ports": [
                                {"port": str(VINTS_PORT), "protocol": "TCP"},
                                {"port": str(VINTS_PORT), "protocol": "UDP"},
                            ]
                        }
                    ],
                }
            ],
        },
        opts=pulumi.ResourceOptions(depends_on=[namespace, vints_standin]),
    )

    # Zero replicas when nobody is playing; wake on the first packet, and stay up
    # while the stand-in holds a client session (a cold start outlives the packet
    # window, and an idle player still holds the session).
    vints_scaledobject = CustomResource(
        "vints-scaledobject",
        api_version="keda.sh/v1alpha1",
        kind="ScaledObject",
        metadata=ObjectMetaArgs(name="vints", namespace=NAMESPACE),
        spec={
            "minReplicaCount": 0,
            # RWO PVC: never two servers on one world.
            "maxReplicaCount": 1,
            "pollingInterval": 5,
            # One hour: friends in the lobby must not get dropped mid-session.
            "cooldownPeriod": 300,
            "scaleTargetRef": {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "name": "vints",
            },
            "triggers": [
                {
                    "type": "prometheus",
                    "metadata": {
                        "serverAddress": (
                            "http://vmsingle-1247bb1b-victoria-metrics-single"
                            "-server.monitoring:8428"
                        ),
                        "query": (
                            "max((increase(vints_standin_wake_events_total[60s])"
                            " > bool 0)"
                            " or (vints_standin_sessions > bool 0))"
                            " or vector(0)"
                        ),
                        "threshold": "1",
                        "metricType": "Value",
                    },
                },
            ],
        },
        opts=pulumi.ResourceOptions(
            depends_on=[namespace, vints, vints_standin],
        ),
    )
