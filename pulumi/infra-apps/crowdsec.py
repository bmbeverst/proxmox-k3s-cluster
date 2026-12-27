"""CrowdSec: LAPI + agent reading Traefik logs, and the Traefik bouncer.

- LAPI keeps SQLite on `linstor-r2-snap`; one replica, no shared DB here.
- The agent runs everywhere (Traefik lives on the control-plane) and tails the
  pod log files, so Traefik must write access logs for anything to be parsed.
- Bouncer keys reach the LAPI from a Secret; the middleware reads its key from
  a Secret too, so no credential sits in a CR spec or the release values.
"""

import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi import ResourceOptions
from pulumi_kubernetes.apiextensions import CustomResource

# Helm chart versions from Chart.yaml.
with open(os.path.join(os.path.dirname(__file__), "..", "Chart.yaml")) as f:
    _chart_deps = {d["name"]: d for d in yaml.safe_load(f)["dependencies"]}

NAMESPACE = "crowdsec"
# Only the ingress speaks HTTP, so it is the only log source worth parsing.
ACQUISITION = [
    {"namespace": "kube-system", "podName": "traefik-*", "program": "traefik"},
]
# whitelists keeps RFC1918/tailnet out of the ban list: the firewall bouncer
# enforces per node, where a local ban would cut every service on that node.
COLLECTIONS = "crowdsecurity/traefik crowdsecurity/whitelists"
# The middleware lives in kube-system; static (entrypoint) references need the
# namespace prefix because Traefik appends it internally.
BOUNCER_MIDDLEWARE = "crowdsec-bouncer"
BOUNCER_MIDDLEWARE_REF = f"kube-system-{BOUNCER_MIDDLEWARE}@kubernetescrd"
KEYS_SECRET = "crowdsec-keys"
BOUNCER_KEY_SECRET = "crowdsec-bouncer-key"
ENROLL_INSTANCE_NAME = "lenatin-k3s"
ENROLL_TAGS = "k8s linux k3s homelab"
LAPI_URL = f"crowdsec-service.{NAMESPACE}.svc.cluster.local:8080"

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
                        "data": {
                            "enabled": True,
                            "size": "1Gi",
                            "storageClassName": "linstor-r2-snap",
                        },
                        "config": {
                            "enabled": True,
                            "size": "128Mi",
                            "storageClassName": "linstor-r2-snap",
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
        opts=ResourceOptions(depends_on=[bouncer_key, release]),
    )
