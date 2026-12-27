"""CrowdSec: LAPI + agent reading Traefik logs, ingress and node bouncers.

- LAPI keeps SQLite on `linstor-r2-snap`; one replica, no shared DB here.
- The agent runs everywhere (Traefik lives on the control-plane) and tails the
  pod log files, so Traefik must write access logs for anything to be parsed.
- Bouncer keys reach the LAPI from a Secret; the middleware reads its key from
  a Secret too, so no credential sits in a CR spec or the release values.
- The firewall bouncer runs on the workers: the internet-facing port is the
  game's TCP/UDP VIP, which no HTTP bouncer can see.
"""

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
PULL_SECRET = "crowdsec-regcred"

NAMESPACE = "crowdsec"
# Only the ingress speaks HTTP, so it is the only log source worth parsing.
ACQUISITION = [
    {"namespace": "kube-system", "podName": "traefik-*", "program": "traefik"},
]
# One collection: it pulls the Traefik parser plus the HTTP scenario packs.
COLLECTIONS = "crowdsecurity/traefik"
# The middleware lives in kube-system; static (entrypoint) references need the
# namespace prefix because Traefik appends it internally.
BOUNCER_MIDDLEWARE = "crowdsec-bouncer"
BOUNCER_MIDDLEWARE_REF = f"kube-system-{BOUNCER_MIDDLEWARE}@kubernetescrd"
KEYS_SECRET = "crowdsec-keys"
BOUNCER_KEY_SECRET = "crowdsec-bouncer-key"
ENROLL_INSTANCE_NAME = "lenatin-k3s"
ENROLL_TAGS = "k8s linux k3s homelab"
LAPI_URL = f"crowdsec-service.{NAMESPACE}.svc.cluster.local:8080"
# StreamBouncer config wants a scheme and a trailing slash.
LAPI_API_URL = f"http://{LAPI_URL}/"

_cfg = pulumi.Config()
_ENROLL_KEY = _cfg.get_secret("crowdsecEnrollKey")

# Workers only: the linstor-r2 replica is local there, so no DRBD write hops.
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
    ]
    if _ENROLL_KEY is not None:
        env += [
            {
                "name": "ENROLL_KEY",
                "valueFrom": _secret_key_ref(KEYS_SECRET, "ENROLL_KEY"),
            },
            {"name": "ENROLL_INSTANCE_NAME", "value": ENROLL_INSTANCE_NAME},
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

    release = k8s.helm.v3.Release(
        "crowdsec",
        k8s.helm.v3.ReleaseArgs(
            chart="crowdsec",
            # Pinned: the chart names the LAPI Service after the release, and the
            # bouncers address it as `crowdsec-service`.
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
                    # Pinned: a re-render would otherwise rotate the identity
                    # every agent and bouncer is registered against.
                    "secrets": {
                        "csLapiSecret": _cfg.require_secret("crowdsecLapiSecret"),
                        "registrationToken": _cfg.require_secret(
                            "crowdsecRegistrationToken"
                        ),
                    },
                    "env": _lapi_env(),
                    "persistentVolume": {
                        # r1: one replica is enough for a rebuildable cache, and
                        # a second copy would put pve2's spindle to work for it.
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
                    "env": [{"name": "COLLECTIONS", "value": COLLECTIONS}],
                    "tolerations": control_plane_tolerations,
                    "resources": {
                        "requests": {"cpu": "50m", "memory": "96Mi"},
                        "limits": {"memory": "256Mi"},
                    },
                },
            },
            timeout=600,
        ),
        opts=ResourceOptions(depends_on=[namespace, keys]),
    )

    # Traefik reads plugin config from Secrets by reference, so the key never
    # appears in the Middleware. Secret must live in the Middleware namespace.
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
                    # stream: decisions are cached, not fetched per request.
                    "crowdsecMode": "stream",
                    "crowdsecLapiScheme": "http",
                    "crowdsecLapiHost": LAPI_URL,
                    "crowdsecLapiKey": f"urn:k8s:secret:{BOUNCER_KEY_SECRET}:lapiKey",
                }
            }
        },
        # Only the key Secret: gating this on the release left every router
        # unattached while the release was still rolling, and the plugin fails
        # open anyway when the LAPI is not up yet.
        opts=ResourceOptions(depends_on=[bouncer_key]),
    )

    # Registry pull secret: this repo's CI builds and pushes the bouncer image.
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

    # Node-level bans. A ban is per node, so this only runs where the game VIP is
    # answered - kube-vip on the workers - and covers TCP and UDP alike.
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
                    # The bans must land in the node's nftables, not a pod netns.
                    host_network=True,
                    dns_policy="ClusterFirstWithHostNet",
                    image_pull_secrets=[
                        k8s.core.v1.LocalObjectReferenceArgs(name=PULL_SECRET),
                    ],
                    affinity=WORKERS_ONLY_AFFINITY,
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
                            resources=k8s.core.v1.ResourceRequirementsArgs(
                                requests={"cpu": "10m", "memory": "32Mi"},
                                limits={"memory": "128Mi"},
                            ),
                        ),
                    ],
                ),
            ),
        ),
        opts=ResourceOptions(depends_on=[release, keys, registry_creds]),
    )
