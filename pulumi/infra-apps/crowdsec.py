"""CrowdSec on k3s: LAPI + log agent, Traefik bouncer, node firewall bouncer."""

import base64
import json
import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi import ResourceOptions
from pulumi_kubernetes.apiextensions import CustomResource

# Helm chart versions from Chart.yaml.
with open(os.path.join(os.path.dirname(__file__), "..", "Chart.yaml")) as f:
    _chart_deps = {d["name"]: d for d in yaml.safe_load(f)["dependencies"]}

# Image tags from versions.yaml.
with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

REGISTRY = "registry.gitlab.com"
REGISTRY_IMAGE_ROOT = f"{REGISTRY}/proxmox-k3s/proxmox-k3s-cluster"
FIREWALL_BOUNCER_IMAGE = (
    f"{REGISTRY_IMAGE_ROOT}/crowdsec-firewall-bouncer"
    f":{_versions['crowdsec_firewall_bouncer_image_tag']}"
)
BUSYBOX_IMAGE = f"busybox:{_versions['busybox_image_tag']}"

# Distroless has no shell, so the bouncer config is rendered by an init container from this file.
with open(
    os.path.join(os.path.dirname(__file__), "pod-scripts", "render-cfb-config.sh")
) as f:
    _RENDER_CFB_CONFIG = f.read()
PULL_SECRET = "crowdsec-regcred"
CILIUM_BOUNCER_SECRET = "crowdsec-cilium-bouncer"
# Chart 0.24.3 always registers the agent machine; replays fail with "already exist".
_AGENT_INIT_SCRIPT = """\
set -eu
umask 077
chmod 700 /tmp_config
until nc "$LAPI_HOST" "$LAPI_PORT" -z; do
  echo waiting for lapi to start
  sleep 5
done
creds=/tmp_config/local_api_credentials.yaml
if [ -s "$creds" ]; then
  exit 0
fi
ln -s /staging/etc/crowdsec /etc/crowdsec
cscli lapi register --machine "$USERNAME" -u "$LAPI_URL" --token "$REGISTRATION_TOKEN" -f "${creds}.new"
chmod 600 "${creds}.new"
mv -f "${creds}.new" "$creds"
"""

NAMESPACE = "crowdsec"
ACQUISITION = [
    # poll_without_inotify: container logs are symlinks, and inotify cannot see
    # containerd's in-place rotation (one dead tail per rotation).
    {
        "namespace": "kube-system",
        "podName": "traefik-*",
        "program": "traefik",
        "poll_without_inotify": True,
    },
    # The game stand-in writes Cilium-Gateway-shaped JSON, and the hub's envoy
    # parser only looks at lines labelled program 'envoy'.
    {
        "namespace": "vintagestory",
        "podName": "vints-standin-*",
        "program": "envoy",
        "poll_without_inotify": True,
    },
]
COLLECTIONS = "crowdsecurity/traefik"
# The entrypoint installs COLLECTIONS/PARSERS as a single quoted argument, so no
# separator can carry two names: the envoy parser needs its own variable.
PARSERS = "yanis-kouidri/envoy-logs"
# Static references need the namespace prefix Traefik adds internally.
BOUNCER_MIDDLEWARE = "crowdsec-bouncer"
BOUNCER_MIDDLEWARE_REF = f"kube-system-{BOUNCER_MIDDLEWARE}@kubernetescrd"
KEYS_SECRET = "crowdsec-keys"
BOUNCER_KEY_SECRET = "crowdsec-bouncer-key"
ENROLL_INSTANCE_NAME = "lenatin-k3s"
ENROLL_TAGS = "k8s linux k3s homelab"
LAPI_URL = f"crowdsec-service.{NAMESPACE}.svc.cluster.local:8080"
LAPI_API_URL = f"http://{LAPI_URL}/"

_cfg = pulumi.Config()
_ENROLL_KEY = _cfg.get_secret("crowdsecEnrollKey")

WORKERS_ONLY_AFFINITY = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {
                            "key": "node-role.kubernetes.io/control-plane",
                            "operator": "DoesNotExist",
                        }
                    ]
                }
            ]
        }
    }
}


def _secret_key_ref(secret, key):
    return {"secretKeyRef": {"name": secret, "key": key}}


def _keys_secret_data():
    data = {
        "BOUNCER_KEY_traefik": _cfg.require_secret("crowdsecTraefikBouncerKey"),
        "BOUNCER_KEY_firewall": _cfg.require_secret("crowdsecFirewallBouncerKey"),
    }
    # Console enrollment is optional: without the key the engine still works.
    if _ENROLL_KEY is not None:
        data["ENROLL_KEY"] = _ENROLL_KEY
    return data


def _lapi_env():
    env = [
        {"name": name, "valueFrom": _secret_key_ref(KEYS_SECRET, name)}
        for name in ("BOUNCER_KEY_traefik", "BOUNCER_KEY_firewall")
    ] + [
        {
            "name": "BOUNCER_KEY_cilium",
            "valueFrom": _secret_key_ref(CILIUM_BOUNCER_SECRET, "api-key"),
        }
    ]
    if _ENROLL_KEY is not None:
        env += [
            {
                "name": "ENROLL_KEY",
                "valueFrom": _secret_key_ref(KEYS_SECRET, "ENROLL_KEY"),
            },
            # Pod name makes the console name unique per enrollment, so a rebuilt
            # engine never hides behind the old one's name.
            {
                "name": "POD_NAME",
                "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
            },
            {
                "name": "ENROLL_INSTANCE_NAME",
                "value": f"{ENROLL_INSTANCE_NAME}-$(POD_NAME)",
            },
            {"name": "ENROLL_TAGS", "value": ENROLL_TAGS},
        ]
    return env


def _dockerconfigjson(user, token):
    return json.dumps(
        {
            "auths": {
                REGISTRY: {
                    "username": user,
                    "password": token,
                    "auth": base64.b64encode(f"{user}:{token}".encode()).decode(),
                }
            }
        }
    )


def register(control_plane_tolerations):
    """Create the keys Secrets, the LAPI/agent release and the bouncer."""
    namespace = k8s.core.v1.Namespace(
        "crowdsec",
        metadata={"name": NAMESPACE},
    )

    keys = k8s.core.v1.Secret(
        KEYS_SECRET,
        metadata={"name": KEYS_SECRET, "namespace": NAMESPACE},
        string_data=_keys_secret_data(),
        opts=ResourceOptions(depends_on=[namespace]),
    )

    # Cilium-native ban publisher; policies reference its crowdsec-* CIDR groups.
    cilium_bouncer_key = k8s.core.v1.Secret(
        "crowdsec-cilium-bouncer-key",
        metadata={"name": CILIUM_BOUNCER_SECRET, "namespace": NAMESPACE},
        string_data={"api-key": _cfg.require_secret("crowdsecCiliumBouncerKey")},
        opts=ResourceOptions(depends_on=[namespace]),
    )

    release = k8s.helm.v3.Release(
        "crowdsec",
        k8s.helm.v3.ReleaseArgs(
            chart="crowdsec",
            # Pinned: the LAPI Service is named after the release.
            name="crowdsec",
            version=_chart_deps["crowdsec"]["version"],
            namespace=NAMESPACE,
            create_namespace=False,
            repository_opts=k8s.helm.v3.RepositoryOptsArgs(
                repo=_chart_deps["crowdsec"]["repository"],
            ),
            values={
                "container_runtime": "containerd",
                "lapi": {
                    "replicas": 1,
                    # Pinned: re-renders must not rotate agent/bouncer identity.
                    "secrets": {
                        "csLapiSecret": _cfg.require_secret("crowdsecLapiSecret"),
                        "registrationToken": _cfg.require_secret(
                            "crowdsecRegistrationToken"
                        ),
                    },
                    "env": _lapi_env(),
                    "persistentVolume": {
                        "data": {
                            "enabled": True,
                            "size": "1Gi",
                            "storageClassName": "linstor-r1-snap",
                        },
                        "config": {
                            "enabled": True,
                            "size": "128Mi",
                            "storageClassName": "linstor-r1-snap",
                        },
                    },
                    "affinity": WORKERS_ONLY_AFFINITY,
                    "resources": {
                        "requests": {"cpu": "50m", "memory": "128Mi"},
                        "limits": {"memory": "256Mi"},
                    },
                },
                "agent": {
                    "acquisition": ACQUISITION,
                    "env": [
                        {"name": "COLLECTIONS", "value": COLLECTIONS},
                        {"name": "PARSERS", "value": PARSERS},
                    ],
                    "tolerations": control_plane_tolerations,
                    "resources": {
                        "requests": {"cpu": "50m", "memory": "96Mi"},
                        "limits": {"memory": "256Mi"},
                    },
                },
            },
            timeout=600,
        ),
        opts=ResourceOptions(depends_on=[namespace, keys, cilium_bouncer_key]),
    )

    # Make the chart's agent registration idempotent across pod restarts.
    k8s.apps.v1.DaemonSetPatch(
        "crowdsec-agent-init",
        metadata=k8s.meta.v1.ObjectMetaPatchArgs(
            name="crowdsec-agent",
            namespace=NAMESPACE,
            annotations={"pulumi.com/patchForce": "true"},
        ),
        spec=k8s.apps.v1.DaemonSetSpecPatchArgs(
            template=k8s.core.v1.PodTemplateSpecPatchArgs(
                spec=k8s.core.v1.PodSpecPatchArgs(
                    init_containers=[
                        k8s.core.v1.ContainerPatchArgs(
                            name="wait-for-lapi-and-register",
                            command=["sh", "-c", _AGENT_INIT_SCRIPT],
                        )
                    ]
                )
            )
        ),
        opts=ResourceOptions(depends_on=[release]),
    )

    k8s.helm.v3.Release(
        "crowdsec-cilium-bouncer",
        k8s.helm.v3.ReleaseArgs(
            chart="oci://ghcr.io/hydazz/charts/crowdsec-cilium-bouncer",
            version=_chart_deps["crowdsec-cilium-bouncer"]["version"],
            namespace=NAMESPACE,
            values={
                "crowdsec": {
                    "url": f"http://crowdsec-service.{NAMESPACE}.svc.cluster.local:8080",
                    "existingSecret": CILIUM_BOUNCER_SECRET,
                    "existingSecretKey": "api-key",
                },
                "resources": {
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
            timeout=600,
        ),
        opts=ResourceOptions(depends_on=[release, cilium_bouncer_key]),
    )

    # Key by reference, so it never lands in the Middleware spec.
    bouncer_key = k8s.core.v1.Secret(
        BOUNCER_KEY_SECRET,
        metadata={"name": BOUNCER_KEY_SECRET, "namespace": "kube-system"},
        string_data={"lapiKey": _cfg.require_secret("crowdsecTraefikBouncerKey")},
    )

    CustomResource(
        "traefik-crowdsec-bouncer",
        api_version="traefik.io/v1alpha1",
        kind="Middleware",
        metadata={"name": BOUNCER_MIDDLEWARE, "namespace": "kube-system"},
        spec={
            "plugin": {
                "crowdsec-bouncer": {
                    "enabled": True,
                    "crowdsecMode": "stream",
                    "crowdsecLapiScheme": "http",
                    "crowdsecLapiHost": LAPI_URL,
                    "crowdsecLapiKey": f"urn:k8s:secret:{BOUNCER_KEY_SECRET}:lapiKey",
                }
            }
        },
        # Not gated on the release: a missing middleware drops every router.
        opts=ResourceOptions(depends_on=[bouncer_key]),
    )

    registry_creds = k8s.core.v1.Secret(
        PULL_SECRET,
        metadata={"name": PULL_SECRET, "namespace": NAMESPACE},
        type="kubernetes.io/dockerconfigjson",
        string_data={
            ".dockerconfigjson": pulumi.Output.all(
                _cfg.require("crowdsecRegistryReadUser"),
                _cfg.require_secret("crowdsecRegistryReadToken"),
            ).apply(lambda ut: _dockerconfigjson(ut[0], ut[1]))
        },
        opts=ResourceOptions(depends_on=[namespace]),
    )

    # The bouncer image is distroless; its config is rendered here from the same env vars.
    cfb_render = k8s.core.v1.ConfigMap(
        "crowdsec-cfb-render",
        metadata={"name": "crowdsec-cfb-render", "namespace": NAMESPACE},
        data={"render-cfb-config.sh": _RENDER_CFB_CONFIG},
        opts=ResourceOptions(depends_on=[namespace]),
    )

    # Per-node bans, where the game VIP is answered.
    k8s.apps.v1.DaemonSet(
        "crowdsec-firewall-bouncer",
        metadata={"name": "crowdsec-firewall-bouncer", "namespace": NAMESPACE},
        spec=k8s.apps.v1.DaemonSetSpecArgs(
            selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": "crowdsec-firewall-bouncer"}
            ),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata={"labels": {"app": "crowdsec-firewall-bouncer"}},
                spec=k8s.core.v1.PodSpecArgs(
                    # Bans must land in the node's netns.
                    host_network=True,
                    dns_policy="ClusterFirstWithHostNet",
                    image_pull_secrets=[
                        k8s.core.v1.LocalObjectReferenceArgs(name=PULL_SECRET),
                    ],
                    affinity=WORKERS_ONLY_AFFINITY,
                    volumes=[
                        k8s.core.v1.VolumeArgs(
                            name="config",
                            empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs(),
                        ),
                        k8s.core.v1.VolumeArgs(
                            name="render",
                            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                name="crowdsec-cfb-render"
                            ),
                        ),
                    ],
                    # Renders /config/bouncer.yaml, which distroless cannot do itself.
                    init_containers=[
                        k8s.core.v1.ContainerArgs(
                            name="render-config",
                            image=BUSYBOX_IMAGE,
                            command=["/bin/sh", "/scripts/render-cfb-config.sh"],
                            env=[
                                {"name": "API_URL", "value": LAPI_API_URL},
                                {
                                    "name": "API_KEY",
                                    "valueFrom": _secret_key_ref(
                                        KEYS_SECRET, "BOUNCER_KEY_firewall"
                                    ),
                                },
                                {"name": "MODE", "value": "nftables"},
                                {
                                    "name": "CONFIG_PATH",
                                    "value": "/config/bouncer.yaml",
                                },
                            ],
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="config", mount_path="/config"
                                ),
                                k8s.core.v1.VolumeMountArgs(
                                    name="render",
                                    mount_path="/scripts",
                                    read_only=True,
                                ),
                            ],
                            security_context=k8s.core.v1.SecurityContextArgs(
                                run_as_user=1000,
                                run_as_non_root=True,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                            ),
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "10m", "memory": "16Mi"},
                                limits={"memory": "32Mi"},
                            ),
                        ),
                    ],
                    containers=[
                        k8s.core.v1.ContainerArgs(
                            name="bouncer",
                            image=FIREWALL_BOUNCER_IMAGE,
                            image_pull_policy="IfNotPresent",
                            env=[
                                {"name": "API_URL", "value": LAPI_API_URL},
                                {
                                    "name": "API_KEY",
                                    "valueFrom": _secret_key_ref(
                                        KEYS_SECRET, "BOUNCER_KEY_firewall"
                                    ),
                                },
                                {"name": "MODE", "value": "nftables"},
                            ],
                            security_context=k8s.core.v1.SecurityContextArgs(
                                capabilities=k8s.core.v1.CapabilitiesArgs(
                                    add=["NET_ADMIN"]
                                ),
                            ),
                            volume_mounts=[
                                k8s.core.v1.VolumeMountArgs(
                                    name="config",
                                    mount_path="/config",
                                    read_only=True,
                                ),
                            ],
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "10m", "memory": "32Mi"},
                                limits={"memory": "128Mi"},
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=ResourceOptions(depends_on=[release, keys, registry_creds, cfb_render]),
    )
