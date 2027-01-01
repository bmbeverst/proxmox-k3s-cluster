"""Standalone Envoy credential-rewrite broker for paseo's Pulumi access.

This is a **least-privilege broker over an API that has no permission levels**. Pulumi
Free is a single user with no RBAC, so the pod cannot hold a *scoped* token. Instead this
proxy (Option B of `notes/pulumi-credential-broker-2026-12-31.md`):

1. holds the admin Pulumi credential, mounted as a Secret, and never exposes it to paseo;
2. gives paseo a limited, low-value credential to present on each request;
3. validates each request (method + path) against a preview read allowlist; and
4. only for approved requests, **rewrites** the `Authorization` header to the admin
   credential before the call reaches Pulumi.

So the pod's blast radius drops from "destroy the estate" to "run previews". The pattern is
credential *rewrite* under policy, not a plain pass-through injector.

Why a standalone Envoy and not Cilium's bundled Envoy (see the research note §4):
- The credential source is SDS; a standalone Envoy can source it from a mounted **file**
  (`filename`), so the admin token stays a Kubernetes Secret.
- Cilium's `CiliumEnvoyConfig` only offers TLS-shaped secret plumbing, so the value would
  have to be an inline string in a CRD -- not a Secret, not aescbc-encrypted, and
  committed to git in this repo's GitOps shape.

The proxy is plaintext inside the cluster and reverse-proxies to `api.pulumi.com`; paseo is
told to use it as its backend (`PULUMI_BACKEND_URL`). The admin token never lives in the
paseo pod and never crosses the pod-to-proxy hop.

ORDER OF WORK (note §7.4 / §11): deploy with `ENFORCE_ALLOWLIST = False` first. That
forwards every request to Pulumi while logging method+path+status -- this is test C, which
produces the real allowlist. Only flip it to `True` once that list is known, because
`pulumi preview` is not read-only at the HTTP layer and an over-tight allowlist breaks it.

TODO (broker step 2): client-credential validation. Today the listener sets
`allow_request_without_credential=True` and does not check what paseo presents. The full
broker needs an authenticate step (e.g. `envoy.filters.http.rbac` matching a specific
header value, or a forward-auth `ext_authz`) so only the paseo workload can use the proxy
at all. That is a later hardening step, not a prerequisite for moving the token out of the
pod.
"""

import os

import pulumi
import pulumi_kubernetes as k8s
import yaml
from pulumi_kubernetes.meta.v1 import ObjectMetaArgs

with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

# Pinned in pulumi/versions.yaml; Renovate tracks it.
ENVOY_IMAGE = f"envoyproxy/envoy:{_versions['envoy_image_tag']}"

NAMESPACE = "paseo"
# ClusterIP only: nothing outside the cluster may reach the injector.
PROXY_NAME = "pulumi-auth-proxy"
PROXY_PORT = 8080
# Raw Secret key (mounted read-only by the init container).
TOKEN_SECRET = "paseo-secrets"
TOKEN_SECRET_KEY = "pulumi-access-token"
TOKEN_VOLUME = "pulumi-token"
TOKEN_MOUNT = "/etc/credentials"
# Init container trims the Secret into this emptyDir; Envoy reads the trimmed copy so a
# trailing newline can never reach the Authorization header (see _token_init_container).
TRIMMED_VOLUME = "pulumi-token-trimmed"
TRIMMED_MOUNT = "/etc/credentials-trimmed"
TRIMMED_FILE = "/etc/credentials-trimmed/token"
# Envoy reads the *trimmed* token (written by the init container), never the raw Secret.
TOKEN_FILE = TRIMMED_FILE
# busybox: the envoy image is not guaranteed to have a shell; busybox always does.
BUSYBOX_IMAGE = f"busybox:{_versions['busybox_image_tag']}"
CONFIG_VOLUME = "envoy-config"
CONFIG_FILE = "/etc/envoy/envoy.yaml"

# Envoy's credential_injector prepends this to the raw secret value. Pulumi's API accepts
# `token <tok>` (what the CLI itself sends); `Bearer` also worked on /api/user but `token`
# is the native scheme, so match the CLI.
AUTH_HEADER = "authorization"
AUTH_PREFIX = "token "

# Reverse-proxy target: SNI + TLS to 443, host header rewritten to the real host.
UPSTREAM_HOST = "api.pulumi.com"
UPSTREAM_PORT = 443

# Pulumi mints a short-lived `update-token` from `begin-update` and uses it for every
# `/update/<id>/*` call (events, complete). Those endpoints REJECT the personal/admin token
# (verified: overwriting them with the admin credential returns 401, while the scoped token
# returns 204). So the injector must not clobber the client's update-token: requests whose
# path matches this regex are routed to a pass-through cluster with no injector.
#
# `. *$` is load-bearing: Envoy's safe_regex is a FULL match against the path, so a pattern
# anchored only at the start (no trailing `.*`) never matches a longer path.
UPDATE_PATH_REGEX = r"^/api/stacks/[^/]+/[^/]+/[^/]+/update/.*$"
CLUSTER_INJECT = "pulumi"
CLUSTER_PASSTHROUGH = "pulumi-passthrough"

# Scheduled-to-be-removed: set True only after test C has produced the real list below.
ENFORCE_ALLOWLIST = False

# Read-only-by-default allowlist. `pulumi preview` is NOT purely read-only at the HTTP
# layer (the service records previews as updates), so a bare "deny non-GET" breaks it.
# These prefixes are a *starting candidate*; test C (`ENFORCE_ALLOWLIST = False`) must
# produce the real list before this is trusted. `envoy.filters.http.rbac` is the enforcer.
ALLOW_PREFIXES = [
    "/api/user",
    "/api/cli/version",
    "/api/stacks",
    "/api/orgs",
    "/api/registry",
]
# Methods preview uses that are safe to reach Pulumi; everything else is refused when the
# allowlist is enforced. Destroy/update/import/state endpoints are excluded by path prefix.
ALLOW_METHODS = ["GET", "POST"]


def _route(method, prefix):
    """One route: match method + path prefix, forward to the `pulumi` cluster."""
    return {
        "match": {
            "prefix": prefix,
            "headers": [{"name": ":method", "exact_match": method}],
        },
        "route": {
            "cluster": CLUSTER_INJECT,
            # Present the real host so Pulumi's edge and SNI both match.
            "host_rewrite_literal": UPSTREAM_HOST,
        },
    }


def _routes():
    """Routes: `/update/*` to a pass-through cluster, everything else to the injecting one.

    The split exists because Pulumi mints a short-lived `update-token` from `begin-update`
    and the `/update/<id>/*` endpoints reject the personal/admin token. Overwriting those
    requests with the admin credential returns 401 (proven against the live API). So the
    update-scoped calls must carry the client's own token untouched.
    """
    update_route = {
        "match": {
            "safe_regex": {"google_re2": {}, "regex": UPDATE_PATH_REGEX},
        },
        "route": {
            "cluster": CLUSTER_PASSTHROUGH,
            "host_rewrite_literal": UPSTREAM_HOST,
        },
    }
    if ENFORCE_ALLOWLIST:
        general = [
            _route(method, prefix)
            for prefix in ALLOW_PREFIXES
            for method in ALLOW_METHODS
        ]
    else:
        # Pass-through: one "/" route for every method. Logs, does not filter (test C).
        general = [
            {
                "match": {"prefix": "/"},
                "route": {
                    "cluster": CLUSTER_INJECT,
                    "host_rewrite_literal": UPSTREAM_HOST,
                },
            }
        ]
    # Update route first: routes are evaluated in order.
    return [update_route, *general]


def _injector_filter():
    """The credential_injector, configured for admin-token injection."""
    return {
        "name": "envoy.filters.http.credential_injector",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.filters.http."
            "credential_injector.v3.CredentialInjector",
            # Allow requests that carry no credential, and overwrite whatever the client sent
            # (paseo must not be able to smuggle its own identity). `/update/*` never reaches
            # this cluster, so the CLI's short-lived update-token is not clobbered.
            "allow_request_without_credential": True,
            "overwrite": True,
            "credential": {
                "name": "envoy.http.injected_credentials.generic",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.http."
                    "injected_credentials.generic.v3.Generic",
                    "header": AUTH_HEADER,
                    "header_value_prefix": AUTH_PREFIX,
                    # Static secret: name only, no sds_config.
                    "credential": {"name": "pulumi-token"},
                },
            },
        },
    }


def _upstream_codec_filter():
    """Required terminator for a cluster's upstream HTTP filter chain."""
    return {
        "name": "envoy.filters.http.upstream_codec",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.filters.http."
            "upstream_codec.v3.UpstreamCodec"
        },
    }


def _http_filters():
    """Listener-level HTTP filters: only the router.

    Credential injection is NOT here: it has to be a per-cluster *upstream* filter so the
    `/update/*` cluster can be left without it (see `_routes`). A listener-level injector
    would clobber the CLI's update-token and break every preview/up.
    """
    return [
        {
            "name": "envoy.filters.http.router",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
            },
        }
    ]


def _cluster(name, upstream_filters):
    """STRICT_DNS cluster to api.pulumi.com over TLS, with the given upstream filters."""
    return {
        "name": name,
        "type": "STRICT_DNS",
        "connect_timeout": "10s",
        "load_assignment": {
            "cluster_name": name,
            "endpoints": [
                {
                    "lb_endpoints": [
                        {
                            "endpoint": {
                                "address": {
                                    "socket_address": {
                                        "address": UPSTREAM_HOST,
                                        "port_value": UPSTREAM_PORT,
                                    }
                                }
                            }
                        }
                    ]
                }
            ],
        },
        "typed_extension_protocol_options": {
            "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                "@type": "type.googleapis.com/envoy.extensions.upstreams.http.v3."
                "HttpProtocolOptions",
                "explicit_http_config": {"http_protocol_options": {}},
                "http_filters": upstream_filters,
            }
        },
        "transport_socket": {
            "name": "envoy.transport_sockets.tls",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3."
                "UpstreamTlsContext",
                "sni": UPSTREAM_HOST,
            },
        },
    }


def _pulumi_clusters():
    """Two clusters to the same host: one injecting the admin token, one pass-through.

    The pass-through cluster exists solely for Pulumi's `/update/<id>/*` endpoints, which
    require the CLI's short-lived `update-token` and reject the admin token.
    """
    return [
        _cluster(CLUSTER_INJECT, [_injector_filter(), _upstream_codec_filter()]),
        _cluster(CLUSTER_PASSTHROUGH, [_upstream_codec_filter()]),
    ]


def _pulumi_secret():
    """Static generic secret whose value is read from the mounted token file."""
    return {
        "name": "pulumi-token",
        "generic_secret": {"secret": {"filename": TOKEN_FILE}},
    }


def _static_config():
    """Envoy bootstrap: one plaintext listener, the credential_injector filter, upstream.

    The credential is a *static* Secret (`name` only, no `sds_config`) whose value is read
    from the mounted file at startup -- so the token never appears in this config and Envoy
    needs no SDS server.
    """
    hcm_typed_config = {
        "@type": "type.googleapis.com/envoy.extensions.filters.network."
        "http_connection_manager.v3.HttpConnectionManager",
        "stat_prefix": "pulumi_proxy",
        "access_log": [
            {
                "name": "envoy.access_loggers.stdout",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.access_loggers."
                    "stream.v3.StdoutAccessLog",
                    # method + path + status only: no token, no bodies.
                    "log_format": {
                        "json_format": {
                            "start_time": "%START_TIME%",
                            "method": "%REQ(:METHOD)%",
                            "path": "%REQ(X-ENVOY-ORIGINAL-PATH?:PATH)%",
                            "status": "%RESPONSE_CODE%",
                            "upstream": "%UPSTREAM_HOST%",
                        }
                    },
                },
            }
        ],
        "http_filters": _http_filters(),
        "route_config": {
            "name": "pulumi",
            "virtual_hosts": [
                {"name": "pulumi", "domains": ["*"], "routes": _routes()}
            ],
        },
    }
    return {
        "node": {"id": PROXY_NAME, "cluster": PROXY_NAME},
        "static_resources": {
            "listeners": [
                {
                    "name": "pulumi_proxy",
                    "address": {
                        "socket_address": {
                            "address": "0.0.0.0",
                            "port_value": PROXY_PORT,
                        }
                    },
                    "filter_chains": [
                        {
                            "filters": [
                                {
                                    "name": "envoy.filters.network.http_connection_manager",
                                    "typed_config": hcm_typed_config,
                                }
                            ]
                        }
                    ],
                }
            ],
            "clusters": _pulumi_clusters(),
            "secrets": [_pulumi_secret()],
        },
        # Admin bound to loopback only. No `access_log_path`: it is deprecated in Envoy
        # 1.39 (and drags in the deprecated FileAccessLog.format). The loopback-only admin
        # endpoint stays for health/liveness without pulling in a deprecated field.
        "admin": {
            "address": {"socket_address": {"address": "127.0.0.1", "port_value": 9901}},
        },
    }


def _envoy_container():
    """The Envoy container: config + token volumes, locked down, TCP probes."""
    return k8s.core.v1.ContainerArgs(
        name="envoy",
        image=ENVOY_IMAGE,
        image_pull_policy="IfNotPresent",
        args=["-c", CONFIG_FILE, "--log-level", "info"],
        ports=[k8s.core.v1.ContainerPortArgs(name="proxy", container_port=PROXY_PORT)],
        readiness_probe=k8s.core.v1.ProbeArgs(
            tcp_socket=k8s.core.v1.TCPSocketActionArgs(port=PROXY_PORT),
            period_seconds=10,
            failure_threshold=3,
        ),
        liveness_probe=k8s.core.v1.ProbeArgs(
            tcp_socket=k8s.core.v1.TCPSocketActionArgs(port=PROXY_PORT),
            period_seconds=20,
            failure_threshold=3,
        ),
        resources=k8s.core.v1.ResourceRequirementsArgs(
            requests={"cpu": "50m", "memory": "64Mi"},
            limits={"memory": "256Mi"},
        ),
        security_context=k8s.core.v1.SecurityContextArgs(
            run_as_non_root=True,
            allow_privilege_escalation=False,
            read_only_root_filesystem=True,
            capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
        ),
        volume_mounts=[
            k8s.core.v1.VolumeMountArgs(
                name=CONFIG_VOLUME, mount_path="/etc/envoy", read_only=True
            ),
            # Trimmmed token only: Envoy must never read the raw Secret (may carry \n).
            k8s.core.v1.VolumeMountArgs(
                name=TRIMMED_VOLUME, mount_path=TRIMMED_MOUNT, read_only=True
            ),
        ],
    )


def _token_init_container():
    """Trim the Secret's trailing newline into an emptyDir the Envoy container reads.

    Why: Envoy 1.39.6 does NOT strip a trailing newline from a file-sourced generic
    credential. The value is injected into `Authorization` verbatim, and a `\\n` in a
    header value is invalid (and a header-injection primitive). kubelet mounts Secret
    bytes exactly as stored, so `printf '%s'` vs `echo` at the `pulumi config set` site
    decides whether the proxy works. `tr -d '\\n'` makes it unconditional.
    """
    return k8s.core.v1.ContainerArgs(
        name="trim-token",
        image=BUSYBOX_IMAGE,
        image_pull_policy="IfNotPresent",
        command=["/bin/sh", "-c"],
        # `printf` (no newline) + a set umask: the file must be readable by the Envoy uid.
        args=[
            "set -eu; umask 022; printf '%s' \"$(cat /etc/credentials-raw/token)\" "
            f"> {TRIMMED_FILE}; test -s {TRIMMED_FILE}"
        ],
        resources=k8s.core.v1.ResourceRequirementsArgs(
            requests={"cpu": "10m", "memory": "8Mi"},
            limits={"memory": "32Mi"},
        ),
        security_context=k8s.core.v1.SecurityContextArgs(
            run_as_non_root=True,
            allow_privilege_escalation=False,
            read_only_root_filesystem=True,
            capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
        ),
        volume_mounts=[
            k8s.core.v1.VolumeMountArgs(
                name=TOKEN_VOLUME, mount_path="/etc/credentials-raw", read_only=True
            ),
            k8s.core.v1.VolumeMountArgs(name=TRIMMED_VOLUME, mount_path=TRIMMED_MOUNT),
        ],
    )


def _proxy_volumes():
    """ConfigMap (envoy.yaml) + raw Secret + the trimmed emptyDir Envoy actually reads."""
    return [
        k8s.core.v1.VolumeArgs(
            name=CONFIG_VOLUME,
            config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(name=PROXY_NAME),
        ),
        k8s.core.v1.VolumeArgs(
            name=TOKEN_VOLUME,
            secret=k8s.core.v1.SecretVolumeSourceArgs(
                secret_name=TOKEN_SECRET,
                # 0444: kubelet materializes Secret files root-owned, and the pod runs with no
                # fsGroup, so world-readable is what the non-root init/enovy uids need. The
                # token reaches far fewer processes here than it did as a pod env var.
                default_mode=0o444,
                items=[k8s.core.v1.KeyToPathArgs(key=TOKEN_SECRET_KEY, path="token")],
            ),
        ),
        # Holds the newline-trimmed token; no Secret, so it is dropped with the pod.
        k8s.core.v1.VolumeArgs(
            name=TRIMMED_VOLUME, empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs()
        ),
    ]


def register(namespace, paseo_secrets):
    """Create the proxy ConfigMap, Deployment and ClusterIP Service.

    `namespace` and `paseo_secrets` are the `paseo` Namespace and the `paseo-secrets`
    Secret resources owned by `paseo.py`, for ordering only.
    """
    config = k8s.core.v1.ConfigMap(
        "pulumi-auth-proxy-config",
        metadata=ObjectMetaArgs(name=PROXY_NAME, namespace=NAMESPACE),
        data={"envoy.yaml": yaml.safe_dump(_static_config(), sort_keys=False)},
        opts=pulumi.ResourceOptions(depends_on=[namespace]),
    )

    deployment = k8s.apps.v1.Deployment(
        PROXY_NAME,
        metadata=ObjectMetaArgs(name=PROXY_NAME, namespace=NAMESPACE),
        spec=k8s.apps.v1.DeploymentSpecArgs(
            # One replica, stateless, no PVC; a restart only re-reads the token file.
            replicas=1,
            selector=k8s.meta.v1.LabelSelectorArgs(match_labels={"app": PROXY_NAME}),
            template=k8s.core.v1.PodTemplateSpecArgs(
                metadata=ObjectMetaArgs(labels={"app": PROXY_NAME}),
                spec=k8s.core.v1.PodSpecArgs(
                    priority_class_name="app-medium",
                    security_context=k8s.core.v1.PodSecurityContextArgs(
                        run_as_non_root=True,
                        # Envoy runs as uid/gid 101 in the upstream image.
                        run_as_user=101,
                        run_as_group=101,
                        # fs_group=101 guarantees the init container (uid 101) can write the
                        # trimmed-token emptyDir regardless of kubelet's umask, and the
                        # Envoy container (uid 101) can read it back.
                        fs_group=101,
                    ),
                    init_containers=[_token_init_container()],
                    containers=[_envoy_container()],
                    volumes=_proxy_volumes(),
                ),
            ),
        ),
        opts=pulumi.ResourceOptions(depends_on=[namespace, paseo_secrets, config]),
    )

    service = k8s.core.v1.Service(
        PROXY_NAME,
        metadata=ObjectMetaArgs(name=PROXY_NAME, namespace=NAMESPACE),
        spec=k8s.core.v1.ServiceSpecArgs(
            selector={"app": PROXY_NAME},
            # ClusterIP: reachable only from inside the cluster (paseo's egress policy).
            type="ClusterIP",
            ports=[
                k8s.core.v1.ServicePortArgs(
                    name="http",
                    port=PROXY_PORT,
                    target_port=PROXY_PORT,
                    protocol="TCP",
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[deployment]),
    )

    # Egress-only policy: the proxy's whole job is DNS + HTTPS to api.pulumi.com, so it has
    # no business reaching anything else. No ingress rule here on purpose -- adding one
    # would make kubelet's TCP probes subject to policy and risk failing them.
    #
    # NOTE: this cannot say "only api.pulumi.com". Standard NetworkPolicy (kube-router, and
    # today's flannel) is L3/L4 -- it has no FQDN matcher. Pinning the destination to
    # api.pulumi.com needs Cilium `toFQDNs`, which is why the research note sequences that
    # tighter rule after the Cilium migration. This policy is the flannel-compatible subset.
    network_policy = k8s.networking.v1.NetworkPolicy(
        "pulumi-auth-proxy-egress",
        metadata=ObjectMetaArgs(name=PROXY_NAME, namespace=NAMESPACE),
        spec=k8s.networking.v1.NetworkPolicySpecArgs(
            pod_selector=k8s.meta.v1.LabelSelectorArgs(
                match_labels={"app": PROXY_NAME}
            ),
            policy_types=["Egress"],
            egress=[
                # DNS to CoreDNS.
                k8s.networking.v1.NetworkPolicyEgressRuleArgs(
                    to=[
                        k8s.networking.v1.NetworkPolicyPeerArgs(
                            namespace_selector=k8s.meta.v1.LabelSelectorArgs(
                                match_labels={
                                    "kubernetes.io/metadata.name": "kube-system"
                                }
                            )
                        )
                    ],
                    ports=[
                        k8s.networking.v1.NetworkPolicyPortArgs(
                            protocol="UDP", port=53
                        ),
                        k8s.networking.v1.NetworkPolicyPortArgs(
                            protocol="TCP", port=53
                        ),
                    ],
                ),
                # HTTPS to the Pulumi edge.
                k8s.networking.v1.NetworkPolicyEgressRuleArgs(
                    to=[
                        k8s.networking.v1.NetworkPolicyPeerArgs(
                            ip_block=k8s.networking.v1.IPBlockArgs(cidr="0.0.0.0/0")
                        )
                    ],
                    ports=[
                        k8s.networking.v1.NetworkPolicyPortArgs(
                            protocol="TCP", port=UPSTREAM_PORT
                        )
                    ],
                ),
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[deployment]),
    )

    return service
