"""Cluster infra: SUC, kube-vip, LINSTOR, cert-manager, monitoring, Renovate."""

import os
import urllib.request
from typing import Optional, cast

import cilium_lb
import crowdsec
import forgejo
import pulumi
import pulumi_kubernetes as k8s
import renovate
import yaml
from pulumi import ResourceOptions
from pulumi_kubernetes.apiextensions import CustomResource
from pulumi_kubernetes.yaml.v2 import ConfigFile

# SUC version from versions.yaml.
with open(os.path.join(os.path.dirname(__file__), "..", "versions.yaml")) as f:
    _versions = yaml.safe_load(f)

SUC_VERSION = _versions["suc_version"]

# Helm chart versions from Chart.yaml.
with open(os.path.join(os.path.dirname(__file__), "..", "Chart.yaml")) as f:
    _chart_deps = {d["name"]: d for d in yaml.safe_load(f)["dependencies"]}


# Rules ship with the stack: PKO applies them from git, no image rebuild.
def _load_alerting_file(name):
    with open(os.path.join(os.path.dirname(__file__), "yaml", name)) as f:
        return yaml.safe_load(f)


ALERT_RULES = _load_alerting_file("alert-rules.yaml")
ALERTMANAGER_CONFIG = _load_alerting_file("alertmanager.yaml")


# Pod-side scripts are read at run time; varying values arrive as env vars.
def _pod_script(name):
    with open(os.path.join(os.path.dirname(__file__), "pod-scripts", name)) as f:
        return f.read()


UPGRADE_GATE = _pod_script("upgrade-gate.sh")


# vmui dashboards: one JSON file per dashboard, mounted into the VM server pod.
def _load_vmui_dashboards():
    dashboard_dir = os.path.join(os.path.dirname(__file__), "yaml", "vmui-dashboards")
    dashboards = {}
    for name in sorted(os.listdir(dashboard_dir)):
        if name.endswith(".json"):
            with open(os.path.join(dashboard_dir, name)) as f:
                dashboards[name] = f.read()
    return dashboards


# PriorityClasses first: the workloads below name them at admission.
PRIORITY_CLASSES = [
    k8s.scheduling.v1.PriorityClass(
        name,
        metadata={"name": name},
        value=int(value),
        global_default=False,
        preemption_policy="PreemptLowerPriority",
    )
    for name, value in [
        ("app-high", "1000000"),
        ("app-medium", "100000"),
        ("app-low", "10000"),
    ]
]


# Add the flatcar-specific SSL paths
def _fix_suc_ssl_paths(
    args: pulumi.ResourceTransformArgs,
) -> Optional[pulumi.ResourceTransformResult]:
    # Only touch the Deployment; leave other resources alone.
    if args.type_ != "kubernetes:apps/v1:Deployment":
        return None

    props = cast(dict, args.props)
    template_spec = props["spec"]["template"]["spec"]

    mounts = [
        {"mountPath": "/usr/share/ssl", "name": "usr-share-ssl", "readOnly": True},
        {
            "mountPath": "/usr/share/ca-certificates",
            "name": "usr-share-ca-certificates",
            "readOnly": True,
        },
    ]
    volumes = [
        {
            "hostPath": {"path": "/usr/share/ssl", "type": "DirectoryOrCreate"},
            "name": "usr-share-ssl",
        },
        {
            "hostPath": {
                "path": "/usr/share/ca-certificates",
                "type": "DirectoryOrCreate",
            },
            "name": "usr-share-ca-certificates",
        },
    ]

    for container in template_spec.get("containers", []):
        existing = {m["name"] for m in container.get("volumeMounts", [])}
        container.setdefault("volumeMounts", []).extend(
            m for m in mounts if m["name"] not in existing
        )
    existing_volumes = {v["name"] for v in template_spec.get("volumes", [])}
    template_spec.setdefault("volumes", []).extend(
        v for v in volumes if v["name"] not in existing_volumes
    )

    return pulumi.ResourceTransformResult(props=props, opts=args.opts)


suc_crd = k8s.yaml.v2.ConfigFile(
    "system-upgrade-controller-crd",
    file=f"https://github.com/rancher/system-upgrade-controller/releases/download/{SUC_VERSION}/crd.yaml",
)


# Keep failed apply jobs 24h; give the controller requests and a class.
def _tune_suc_controller(
    args: pulumi.ResourceTransformArgs,
) -> Optional[pulumi.ResourceTransformResult]:
    if args.type_ != "kubernetes:apps/v1:Deployment":
        return None

    props = cast(dict, args.props)
    pod_spec = props["spec"]["template"]["spec"]
    pod_spec["priorityClassName"] = "app-low"
    for container in pod_spec.get("containers", []):
        container["resources"] = {
            "requests": {"cpu": "10m", "memory": "64Mi"},
            "limits": {"memory": "256Mi"},
        }
        container.setdefault("env", []).append(
            {
                "name": "SYSTEM_UPGRADE_JOB_TTL_SECONDS_AFTER_FINISH",
                "value": "86400",
            }
        )

    return pulumi.ResourceTransformResult(props=props, opts=args.opts)


suc = k8s.yaml.v2.ConfigFile(
    "system-upgrade-controller",
    file=f"https://github.com/rancher/system-upgrade-controller/releases/download/{SUC_VERSION}/system-upgrade-controller.yaml",
    opts=pulumi.ResourceOptions(
        depends_on=[suc_crd, *PRIORITY_CLASSES],
        transforms=[_fix_suc_ssl_paths, _tune_suc_controller],
    ),
)

# Assigns pool IPs to LB services.
# REPLACED IN PHASE 4 by `cilium_lb` (CiliumLoadBalancerIPPool). Do not delete until the
# Cilium pool is enabled, verified, and the phase-4 VIP acceptance list matches.
kvcp = k8s.yaml.v2.ConfigFile(
    "kube-vip-cloud-controller",
    file=f"https://raw.githubusercontent.com/kube-vip/kube-vip-cloud-provider/{_versions['kvcp_version']}/manifest/kube-vip-cloud-controller.yaml",
)

# LB IP pool (range-global); avoids VIPs .60/.90/.91/.99.
kvcp_pool = k8s.core.v1.ConfigMap(
    "kubevip",
    metadata={"name": "kubevip", "namespace": "kube-system"},
    data={"range-global": "10.10.1.61-10.10.1.80"},
    opts=ResourceOptions(depends_on=[kvcp]),
)
server_plan = CustomResource(
    "server-plan",
    api_version="upgrade.cattle.io/v1",
    kind="Plan",
    metadata={
        "name": "server-plan",
        "namespace": "system-upgrade",
    },
    spec={
        "concurrency": 1,
        "cordon": True,
        # Margin on top of the gate, spent rescheduling evicted pods.
        "postCompleteDelay": "1h",
        # One node's whole job must fit here: gate + drain + upgrade.
        "jobActiveDeadlineSecs": 14400,
        # Above default pods, below every app.
        "priorityClassName": "app-low",
        "drain": {
            # Honour PDBs; a blocked eviction must fail loudly at 30m.
            "force": True,
            "timeout": "30m",
            "skipWaitForDeleteTimeout": 60,
        },
        # Runs before cordon and drain, so a waiting gate disturbs nothing.
        "prepare": {
            "image": "rancher/k3s-upgrade",
            "command": ["/bin/sh", "-c", UPGRADE_GATE],
            "envs": [{"name": "GATE_DEADLINE_SECS", "value": "10800"}],
        },
        "nodeSelector": {
            "matchExpressions": [
                {
                    "key": "node-role.kubernetes.io/control-plane",
                    "operator": "In",
                    "values": ["true"],
                }
            ],
        },
        # The job must run on the tainted control-plane node it upgrades.
        "tolerations": [
            {
                "key": "node-role.kubernetes.io/control-plane",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ],
        "serviceAccountName": "system-upgrade",
        "upgrade": {
            "image": "rancher/k3s-upgrade",
        },
        "channel": "https://update.k3s.io/v1-release/channels/stable",
    },
    opts=ResourceOptions(depends_on=[suc]),
)

agent_plan = CustomResource(
    "agent-plan",
    api_version="upgrade.cattle.io/v1",
    kind="Plan",
    metadata={
        "name": "agent-plan",
        "namespace": "system-upgrade",
    },
    spec={
        # Workers only; same gate and bounds as the server plan.
        "concurrency": 1,
        "cordon": True,
        # Deliberate margin on top of the gate, as on the server plan.
        "postCompleteDelay": "1h",
        # Gate 6h + drain + upgrade has to fit inside this.
        "jobActiveDeadlineSecs": 25200,
        "priorityClassName": "app-low",
        "drain": {
            "force": True,
            "timeout": "30m",
            "skipWaitForDeleteTimeout": 60,
        },
        # One prepare container: the gate runs the server-plan wait itself.
        "prepare": {
            "image": "rancher/k3s-upgrade",
            "command": ["/bin/sh", "-c", UPGRADE_GATE],
            "envs": [
                {"name": "CONTROL_PLANE_PLAN", "value": "server-plan"},
                {"name": "GATE_DEADLINE_SECS", "value": "21600"},
            ],
        },
        "nodeSelector": {
            "matchExpressions": [
                {
                    "key": "node-role.kubernetes.io/control-plane",
                    "operator": "DoesNotExist",
                }
            ],
        },
        "serviceAccountName": "system-upgrade",
        "upgrade": {
            "image": "rancher/k3s-upgrade",
        },
        "channel": "https://update.k3s.io/v1-release/channels/stable",
    },
    opts=ResourceOptions(depends_on=[server_plan]),
)

# Kured: reboot on update-engine signal.
kured = k8s.helm.v3.Release(
    "kured",
    k8s.helm.v3.ReleaseArgs(
        chart="kured",
        version=_chart_deps["kured"]["version"],
        namespace="kured",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["kured"]["repository"],
        ),
        values={
            # Chart default is []; without these kured never covers node1/2/4.
            "tolerations": [
                {
                    "key": "node-role.kubernetes.io/control-plane",
                    "operator": "Exists",
                    "effect": "NoSchedule",
                },
                {
                    "key": "node-role.kubernetes.io/master",
                    "operator": "Exists",
                    "effect": "NoSchedule",
                },
            ],
            "extraArgs": {
                # Reboot only if Flatcar update pending AND DRBD healthy.
                "reboot-sentinel-command": (
                    "sh -c 'test -f /var/run/reboot-required -o -f /sentinel/reboot-required || exit 1; "
                    # pidof+cmdline: pgrep -f matches kured's own command line.
                    "P=$(for p in $(pidof java); do "
                    "grep -qa com.linbit.linstor.core.Satellite /proc/$p/cmdline "
                    "&& echo $p && break; done); "
                    '[ -n "$P" ] || exit 1; '
                    "O=$(nsenter -m/proc/$P/ns/mnt -n/proc/$P/ns/net -- "
                    "/usr/sbin/drbdadm status 2>/dev/null) || exit 1; "
                    # DRBD 9 reports replication:/peer-disk:; Diskless is a normal tiebreaker state.
                    'printf %s "$O" | grep -qE '
                    '"disk:(Inconsistent|Outdated|DUnknown|Failed|Attaching|Detaching'
                    "|Negotiating)|replication:(Sync|Verify|Paused|Ahead|Behind|WF)"
                    "|connection:(StandAlone|Connecting|Disconnecting|WFConnection"
                    '|BrokenPipe|NetworkFailure|Timeout|ProtocolError|Unconnected|TearDown)" '
                    "&& exit 1; "
                    "exit 0'"
                ),
            },
            "configuration": {
                # One node at a time (etcd quorum).
                "concurrency": 1,
                # The lock delay is the real spacing (30m gave 44-77m gaps).
                "period": "1h",
                "lockReleaseDelay": "2h",
                # Abort drain after 10m, kured retries.
                "drainTimeout": "10m",
                "skipWaitForDeleteTimeout": 60,
                # kured's pod selector is node-local, so read the cluster-wide roll flag.
                "prometheusUrl": "http://vmalert.monitoring:8880",
                "alertFilterRegexp": "^SystemUpgradeRunning$",
                "alertFilterMatchOnly": True,
                "alertFiringOnly": True,
            },
        },
        timeout=600,
    ),
)


# kube-vip: HA control plane and Service LoadBalancer support.
# STAYS: `cp_enable=true` owns the control-plane API VIP (10.10.1.99), which Cilium does
# not provide. Only the *Service* LB role (`kube_vip_lb` below) is replaced in phase 4.
kube_vip = k8s.helm.v3.Release(
    "kube-vip",
    k8s.helm.v3.ReleaseArgs(
        chart="kube-vip",
        version=_chart_deps["kube-vip"]["version"],
        namespace="kube-system",
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["kube-vip"]["repository"],
        ),
        values={
            "config": {"address": "10.10.1.99"},
            # Restrict to control-plane.
            "nodeSelector": {
                "node-role.kubernetes.io/control-plane": "true",
            },
            "tolerations": [
                {
                    "key": "node-role.kubernetes.io/control-plane",
                    "operator": "Exists",
                    "effect": "NoSchedule",
                },
            ],
            "env": {
                "vip_interface": "eth0",
                "vip_arp": "true",
                "vip_subnet": "32",
                "cp_enable": "true",
                # CP instance keeps the API VIP only; service VIPs belong to the worker.
                "svc_enable": "false",
                "svc_election": "true",
                "vip_leaderelection": "true",
                "lb_enable": "false",
                "vip_leaseduration": "15",
                "vip_renewdeadline": "10",
                "vip_retryperiod": "2",
            },
            "envValueFrom": {
                "vip_nodename": {"fieldRef": {"fieldPath": "spec.nodeName"}},
            },
            "resources": {
                "requests": {"cpu": "10m", "memory": "48Mi"},
                "limits": {"cpu": "100m", "memory": "64Mi"},
            },
        },
        timeout=600,
    ),
)

# Worker kube-vip: per-service election, real client IPs.
# REPLACED IN PHASE 4 by `cilium_lb` (CiliumL2AnnouncementPolicy). L2 announcements now
# honour `externalTrafficPolicy: Local` (Cilium #46399), so the client IP survives without
# BGP. Delete only after the phase-4 gates pass.
kube_vip_lb = k8s.helm.v3.Release(
    "kube-vip-lb",
    k8s.helm.v3.ReleaseArgs(
        chart="kube-vip",
        version=_chart_deps["kube-vip"]["version"],
        namespace="kube-system",
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["kube-vip"]["repository"],
        ),
        values={
            # nameOverride keeps DS/SA/RBAC names off "kube-vip".
            "nameOverride": "kube-vip-lb",
            # Workers only.
            "affinity": {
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
            },
            # DaemonSets have no scale subresource; an impossible selector parks
            # kube-vip-lb before Cilium's L2 announcers are created.
            **(
                {"nodeSelector": {"kube-vip-lb": "disabled"}}
                if cilium_lb.ENABLED
                else {}
            ),
            "env": {
                "vip_interface": "eth0",
                "vip_arp": "true",
                "vip_subnet": "32",
                "cp_enable": "false",
                "svc_enable": "true",
                "svc_election": "true",
                "vip_leaderelection": "false",
                "lb_enable": "false",
            },
            "envValueFrom": {
                "vip_nodename": {"fieldRef": {"fieldPath": "spec.nodeName"}},
            },
            "resources": {
                "requests": {"cpu": "10m", "memory": "48Mi"},
                "limits": {"cpu": "100m", "memory": "64Mi"},
            },
        },
        timeout=600,
    ),
)


# Phase 4 (`notes/cilium-plan/phase-4-lb-kubevip-replacement.md`): Cilium LB IPAM + L2
# announcements are the replacement for `kube_vip_lb` and `kvcp` above. Their CRDs only
# exist once Cilium runs (phase 2-3) and `kubeProxyReplacement=true` (phase 3). Gated on
# `infra-apps:enableCiliumLB`, default off, so this is a deliberate cutover rather than
# something that fires on the next unrelated apply. When enabled and verified, delete the
# two kube-vip pieces above (keeping the control-plane `kube_vip` release — the API VIP).
cilium_pool, cilium_l2 = cilium_lb.register(depends_on=[kube_vip_lb])


# k3s ships traefik as a packaged HelmChart; this merges extra values into it.
traefik_config = CustomResource(
    "traefik-chart-config",
    api_version="helm.cattle.io/v1",
    kind="HelmChartConfig",
    metadata={"name": "traefik", "namespace": "kube-system"},
    spec={
        "valuesContent": """deployment:
  replicas: 2
affinity:
  nodeAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      nodeSelectorTerms:
        - matchExpressions:
            - key: node-role.kubernetes.io/control-plane
              operator: DoesNotExist
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: traefik
resources:
  requests:
    cpu: 50m
    memory: 112Mi
  limits:
    memory: 256Mi
# Local: the VIP holder is a worker with a local replica, so no masquerade and
# the real client IP survives to Traefik.
service:
  spec:
    externalTrafficPolicy: Local
# crowdsec parses these.
accessLog:
  enabled: true
  format: common
experimental:
  plugins:
    crowdsec-bouncer:
      moduleName: github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin
      version: v1.8.1
# Entrypoint-level: covers every router.
ports:
  web:
    http:
      middlewares:
        - kube-system-crowdsec-bouncer@kubernetescrd
  websecure:
    http:
      middlewares:
        - kube-system-crowdsec-bouncer@kubernetescrd
""",
    },
)


# One eviction at a time: with Local policy the VIP holder must keep a replica.
traefik_pdb = k8s.policy.v1.PodDisruptionBudget(
    "traefik-pdb",
    metadata={"name": "traefik", "namespace": "kube-system"},
    spec=k8s.policy.v1.PodDisruptionBudgetSpecArgs(
        max_unavailable=1,
        selector=k8s.meta.v1.LabelSelectorArgs(
            match_labels={"app.kubernetes.io/name": "traefik"}
        ),
    ),
    opts=ResourceOptions(depends_on=[traefik_config]),
)


# Piraeus operator first
piraeus_operator = k8s.helm.v3.Release(
    "piraeus-operator",
    k8s.helm.v3.ReleaseArgs(
        chart="oci://ghcr.io/piraeusdatastore/piraeus-operator/piraeus",
        version=_chart_deps["piraeus"]["version"],
        namespace="piraeus-datastore",
        create_namespace=True,
        values={
            "installCRDs": True,
        },
        timeout=600,
    ),
)


# System components run on the control-plane: workers stay free for app pods.
CONTROL_PLANE_AFFINITY = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {
                            "key": "node-role.kubernetes.io/control-plane",
                            "operator": "Exists",
                        }
                    ]
                }
            ]
        }
    }
}

# Pod tolerations are patched atomically, so repeat the operator's defaults.
CONTROL_PLANE_TOLERATIONS = [
    {
        "key": "node-role.kubernetes.io/control-plane",
        "operator": "Exists",
        "effect": "NoSchedule",
    },
    {
        "key": "node.kubernetes.io/not-ready",
        "operator": "Exists",
        "effect": "NoExecute",
        "tolerationSeconds": 30,
    },
    {
        "key": "node.kubernetes.io/unreachable",
        "operator": "Exists",
        "effect": "NoExecute",
        "tolerationSeconds": 30,
    },
    {
        "key": "drbd.linbit.com/force-io-error",
        "operator": "Exists",
        "effect": "NoSchedule",
    },
    {
        "key": "drbd.linbit.com/lost-quorum",
        "operator": "Exists",
        "effect": "NoSchedule",
    },
]


# Backing store: LVM thin pool on each worker's dedicated disk (scsi1).
piraeus = k8s.helm.v3.Release(
    "linstor-cluster",
    k8s.helm.v3.ReleaseArgs(
        chart="oci://ghcr.io/piraeusdatastore/helm-charts/linstor-cluster",
        version=_chart_deps["linstor-cluster"]["version"],
        namespace="piraeus-datastore",
        create_namespace=True,
        values={
            # LINSTOR brain was BestEffort; no limit (-Xmx8G).
            "linstorCluster": {
                # 20 MiB/s per DRBD device; pve2's single HDD cannot absorb unlimited resync.
                "properties": [
                    {
                        "name": "DrbdOptions/PeerDevice/resync-rate",
                        "value": "20480",
                    },
                    # Default is 5 (0.5 s), so any blip drops every peer and costs quorum; pve2
                    # stalls for seconds at a time, hence 50 (5 s).
                    {
                        "name": "DrbdOptions/Net/ping-timeout",
                        "value": "50",
                    },
                ],
                # Satellites run everywhere: the third quorum vote lives on a CP today.
                "tolerations": [{"operator": "Exists"}],
                "controller": {
                    "podTemplate": {
                        "spec": {
                            "affinity": CONTROL_PLANE_AFFINITY,
                            "tolerations": CONTROL_PLANE_TOLERATIONS,
                            "containers": [
                                {
                                    "name": "linstor-controller",
                                    "resources": {
                                        "requests": {
                                            "cpu": "500m",
                                            "memory": "1Gi",
                                        },
                                    },
                                },
                            ],
                        },
                    },
                },
                # Sidecars elect a leader, so two replicas survive one CP loss.
                "csiController": {
                    "replicas": 2,
                    "podTemplate": {
                        "spec": {
                            "affinity": CONTROL_PLANE_AFFINITY,
                            "tolerations": CONTROL_PLANE_TOLERATIONS,
                            "containers": [
                                {
                                    "name": "linstor-csi",
                                    "resources": {
                                        "requests": {"cpu": "50m", "memory": "64Mi"},
                                        "limits": {"memory": "256Mi"},
                                    },
                                },
                                {
                                    "name": "csi-attacher",
                                    "resources": {
                                        "requests": {"cpu": "10m", "memory": "32Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                },
                                {
                                    "name": "csi-provisioner",
                                    "resources": {
                                        "requests": {"cpu": "10m", "memory": "32Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                },
                                {
                                    "name": "csi-resizer",
                                    "resources": {
                                        "requests": {"cpu": "10m", "memory": "32Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                },
                                {
                                    "name": "csi-snapshotter",
                                    "resources": {
                                        "requests": {"cpu": "10m", "memory": "32Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                },
                                {
                                    "name": "csi-livenessprobe",
                                    "resources": {
                                        "requests": {"cpu": "10m", "memory": "32Mi"},
                                        "limits": {"memory": "64Mi"},
                                    },
                                },
                            ],
                        },
                    },
                },
            },
            "linstorSatelliteConfigurations": [
                # Every node runs the satellite pod; CP nodes are diskless tiebreakers.
                # IPv4 only: node2 and node4 registered their IPv6 address and sat OFFLINE.
                {
                    "name": "satellite-pod",
                    "ipFamilies": ["IPv4"],
                    # Dial IPv4 too: a v6 registration parked node2 OFFLINE.
                    "properties": [{"name": "PrefNic", "value": "default-ipv4"}],
                    "podTemplate": {
                        "spec": {
                            "hostNetwork": True,
                            "dnsPolicy": "ClusterFirstWithHostNet",
                            "containers": [
                                {
                                    "name": "linstor-satellite",
                                    # Chart default 30 s is shorter than observed 32-41 s startup.
                                    "startupProbe": {
                                        "tcpSocket": {"port": "linstor"},
                                        "periodSeconds": 10,
                                        "failureThreshold": 9,
                                        "timeoutSeconds": 5,
                                    },
                                    "resources": {
                                        "requests": {
                                            "cpu": "100m",
                                            "memory": "512Mi",
                                        },
                                        "limits": {"memory": "2560Mi"},
                                    },
                                },
                            ],
                            "volumes": [
                                {"name": "usr-src", "$patch": "delete"},
                            ],
                            "initContainers": [
                                {
                                    "name": "drbd-module-loader",
                                    "volumeMounts": [
                                        {
                                            "mountPath": "/usr/src",
                                            "name": "usr-src",
                                            "$patch": "delete",
                                        },
                                    ],
                                },
                            ],
                        },
                    },
                },
                # Workers hold the data: with no pool on the control-plane, the
                # autoplacer can only put a diskless tiebreaker there.
                {
                    "name": "storage-pool",
                    "ipFamilies": ["IPv4"],
                    "nodeAffinity": {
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
                    },
                    "storagePools": [
                        {
                            "name": "lvmthin",
                            "source": {
                                "hostDevices": [
                                    "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1",
                                ]
                            },
                            "lvmThinPool": {},
                        },
                    ],
                },
                # node4 shares pve2's spindle with node6, so voters stay on node1/node2.
                {
                    "name": "no-autoplace-on-node4",
                    "ipFamilies": ["IPv4"],
                    "nodeSelector": {"kubernetes.io/hostname": "node4"},
                    "properties": [{"name": "AutoplaceTarget", "value": "no"}],
                },
            ],
            "storageClasses": [
                {
                    "name": "linstor-r2-snap",
                    "reclaimPolicy": "Retain",
                    "allowVolumeExpansion": True,
                    "volumeBindingMode": "WaitForFirstConsumer",
                    "provisioner": "linstor.csi.linbit.com",
                    "parameters": {
                        "linstor.csi.linbit.com/autoPlace": "2",
                        "linstor.csi.linbit.com/storagePool": "lvmthin",
                        "linstor.csi.linbit.com/allowRemoteVolumeAccess": "true",
                    },
                },
                {
                    # One replica, for volumes whose second copy costs the pve2
                    # spindle more than the redundancy is worth (vmsingle).
                    "name": "linstor-r1-snap",
                    "reclaimPolicy": "Retain",
                    "allowVolumeExpansion": True,
                    "volumeBindingMode": "WaitForFirstConsumer",
                    "provisioner": "linstor.csi.linbit.com",
                    "parameters": {
                        "linstor.csi.linbit.com/autoPlace": "1",
                        "linstor.csi.linbit.com/storagePool": "lvmthin",
                        "linstor.csi.linbit.com/allowRemoteVolumeAccess": "true",
                    },
                },
                {
                    "name": "linstor-r2-scratch",
                    "reclaimPolicy": "Delete",
                    "allowVolumeExpansion": True,
                    "volumeBindingMode": "WaitForFirstConsumer",
                    "provisioner": "linstor.csi.linbit.com",
                    "parameters": {
                        "linstor.csi.linbit.com/autoPlace": "2",
                        "linstor.csi.linbit.com/storagePool": "lvmthin",
                        "linstor.csi.linbit.com/allowRemoteVolumeAccess": "true",
                    },
                },
                {
                    # VolSync's throwaway restore volume for an r1 source: with only
                    # node5 holding the snapshot, a 2-replica restore syncs the whole
                    # volume onto node6 (measured: 800 MB for an 865 MiB vmsingle).
                    "name": "linstor-r1-scratch",
                    "reclaimPolicy": "Delete",
                    "allowVolumeExpansion": True,
                    "volumeBindingMode": "WaitForFirstConsumer",
                    "provisioner": "linstor.csi.linbit.com",
                    "parameters": {
                        "linstor.csi.linbit.com/autoPlace": "1",
                        "linstor.csi.linbit.com/storagePool": "lvmthin",
                        "linstor.csi.linbit.com/allowRemoteVolumeAccess": "true",
                    },
                },
            ],
        },
        timeout=600,
    ),
    opts=pulumi.ResourceOptions(depends_on=[piraeus_operator]),
)

snapshot_controller = k8s.helm.v3.Release(
    "snapshot-controller",
    k8s.helm.v3.ReleaseArgs(
        chart="oci://ghcr.io/piraeusdatastore/helm-charts/snapshot-controller",
        version=_chart_deps["snapshot-controller"]["version"],
        namespace="snapshot-controller",
        create_namespace=True,
        values={
            "installCRDs": True,
            "keepCRDs": True,
            "controller": {
                # One retry per 90 min; the default 1 s to 5 min backoff hammered pve2.
                "args": {
                    "retryIntervalStart": "90m",
                    "retryIntervalMax": "90m",
                },
                "affinity": CONTROL_PLANE_AFFINITY,
                "tolerations": CONTROL_PLANE_TOLERATIONS,
                "resources": {
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
        },
        timeout=600,
    ),
)

# Not a CustomResource: VolumeSnapshotClass has no spec, and CustomResource only takes one.
linstor_snapshot_class = k8s.yaml.v2.ConfigGroup(
    "linstor-snapshot-class",
    objs=[
        {
            "apiVersion": "snapshot.storage.k8s.io/v1",
            "kind": "VolumeSnapshotClass",
            "metadata": {"name": "linstor-snap"},
            "driver": "linstor.csi.linbit.com",
            "deletionPolicy": "Delete",
        }
    ],
    opts=ResourceOptions(depends_on=[snapshot_controller]),
)

# VolSync: restic backups of app PVCs to the OMV NFS export.
volsync = k8s.helm.v3.Release(
    "volsync",
    k8s.helm.v3.ReleaseArgs(
        chart="volsync",
        version=_chart_deps["volsync"]["version"],
        namespace="volsync-system",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["volsync"]["repository"],
        ),
        values={
            "manageCRDs": True,
            "metrics": {"disableAuth": True},
            "affinity": CONTROL_PLANE_AFFINITY,
            "tolerations": CONTROL_PLANE_TOLERATIONS,
            "resources": {
                "requests": {"cpu": "50m", "memory": "128Mi"},
                "limits": {"memory": "256Mi"},
            },
        },
        timeout=600,
    ),
    opts=ResourceOptions(depends_on=[snapshot_controller, linstor_snapshot_class]),
)

# cert-manager issues TLS certs
cert_manager = k8s.helm.v3.Release(
    "cert-manager",
    k8s.helm.v3.ReleaseArgs(
        chart="cert-manager",
        version=_chart_deps["cert-manager"]["version"],
        namespace="cert-manager",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["cert-manager"]["repository"],
        ),
        values={
            # CRDs kept on uninstall (crds.keep defaults to true).
            "crds": {"enabled": True},
            "resources": {
                "requests": {"cpu": "10m", "memory": "64Mi"},
                "limits": {"cpu": "100m", "memory": "128Mi"},
            },
            # Requests only: these two side controllers were BestEffort.
            "cainjector": {
                "resources": {"requests": {"memory": "64Mi"}},
            },
            "webhook": {
                "resources": {"requests": {"memory": "32Mi"}},
            },
        },
        timeout=600,
    ),
)

# Cloudflare DNS-01 wildcard cert.
_tls_cfg = pulumi.Config()
_acme_email = _tls_cfg.require_secret("acmeEmail")

CF_ZONE = "lenatin.org"

# Zone-scoped Cloudflare token (Zone:DNS:Edit + Zone:Zone:Read, one zone).
cloudflare_api_token = k8s.core.v1.Secret(
    "cloudflare-api-token",
    metadata={"name": "cloudflare-api-token", "namespace": "cert-manager"},
    string_data={"api-token": _tls_cfg.require_secret("cloudflareApiToken")},
    opts=ResourceOptions(depends_on=[cert_manager]),
)


def _acme_issuer(name: str, server: str) -> CustomResource:
    """DNS-01-only issuer, locked to CF_ZONE so the token cannot solve elsewhere."""
    return CustomResource(
        name,
        api_version="cert-manager.io/v1",
        kind="ClusterIssuer",
        metadata={"name": name},
        spec={
            "acme": {
                "server": server,
                "email": _acme_email,
                "privateKeySecretRef": {"name": f"{name}-account-key"},
                "solvers": [
                    {
                        "dns01": {
                            "cloudflare": {
                                "apiTokenSecretRef": {
                                    "name": "cloudflare-api-token",
                                    "key": "api-token",
                                }
                            }
                        },
                        "selector": {"dnsZones": [CF_ZONE]},
                    }
                ],
            }
        },
        opts=ResourceOptions(depends_on=[cloudflare_api_token]),
    )


letsencrypt_dns_staging = _acme_issuer(
    "letsencrypt-dns-staging",
    "https://acme-staging-v02.api.letsencrypt.org/directory",
)
letsencrypt_dns = _acme_issuer(
    "letsencrypt-dns",
    "https://acme-v02.api.letsencrypt.org/directory",
)

# Wildcard cert in Traefik ns.
wildcard_cert = CustomResource(
    "wildcard-lenatin-org",
    api_version="cert-manager.io/v1",
    kind="Certificate",
    metadata={"name": "wildcard-lenatin-org", "namespace": "kube-system"},
    spec={
        "secretName": "wildcard-lenatin-org-tls",
        "dnsNames": [CF_ZONE, f"*.{CF_ZONE}"],
        "issuerRef": {"name": "letsencrypt-dns", "kind": "ClusterIssuer"},
        "privateKey": {"rotationPolicy": "Always"},
    },
    opts=ResourceOptions(depends_on=[letsencrypt_dns]),
)

# All Ingresses use the wildcard.
traefik_default_tls = CustomResource(
    "traefik-default-tls-store",
    api_version="traefik.io/v1alpha1",
    kind="TLSStore",
    metadata={"name": "default", "namespace": "kube-system"},
    spec={"defaultCertificate": {"secretName": "wildcard-lenatin-org-tls"}},
    opts=ResourceOptions(depends_on=[wildcard_cert]),
)

# musl treats SERVFAIL as fatal, so pin mqtt.lenatin.org to the broker VIP.
MOSQUITTO_TLS_HOST = "mqtt.lenatin.org"
MOSQUITTO_LB_IP = "10.10.1.64"  # owned by my-apps/homeassistant.py
LAN_DNS_DOMAIN = "lenatin.org"
PUBLIC_DNS_SERVERS = "1.1.1.1 1.0.0.1"
COREDNS_LENATIN_SERVER = f"""\
{LAN_DNS_DOMAIN}:53 {{
    errors
    hosts {{
        {MOSQUITTO_LB_IP} {MOSQUITTO_TLS_HOST}
        fallthrough
    }}
    forward . {PUBLIC_DNS_SERVERS}
}}
"""
coredns_custom = k8s.core.v1.ConfigMap(
    "coredns-custom",
    metadata={"name": "coredns-custom", "namespace": "kube-system"},
    data={"lenatin.server": COREDNS_LENATIN_SERVER},
)

# Cloudflare origin lock-down.
_CF_ORIGIN_PULL_CA_URL = (
    "https://developers.cloudflare.com/ssl/static/authenticated_origin_pull_ca.pem"
)
_cf_ca_request = urllib.request.Request(
    _CF_ORIGIN_PULL_CA_URL, headers={"User-Agent": "curl/8"}
)
with urllib.request.urlopen(
    _cf_ca_request, timeout=60
) as _cf_ca_response:  # nosec B310 # fixed https URL
    CLOUDFLARE_ORIGIN_PULL_CA = _cf_ca_response.read().decode()

cloudflare_origin_pull_ca = k8s.core.v1.Secret(
    "cloudflare-origin-pull-ca",
    metadata={"name": "cloudflare-origin-pull-ca", "namespace": "kube-system"},
    string_data={"ca.crt": CLOUDFLARE_ORIGIN_PULL_CA},
)

cloudflare_origin_pull = CustomResource(
    "cloudflare-origin-pull",
    api_version="traefik.io/v1alpha1",
    kind="TLSOption",
    metadata={"name": "default", "namespace": "kube-system"},
    spec={
        "minVersion": "VersionTLS12",
        "clientAuth": {
            "secretNames": ["cloudflare-origin-pull-ca"],
            "clientAuthType": "RequireAndVerifyClientCert",
        },
    },
    opts=ResourceOptions(depends_on=[cloudflare_origin_pull_ca]),
)

# DDNS for www.lenatin.org.
ddns_namespace = k8s.core.v1.Namespace(
    "cloudflare-ddns",
    metadata={"name": "cloudflare-ddns"},
)

ddns_token = k8s.core.v1.Secret(
    "cloudflare-ddns-token",
    metadata={"name": "cloudflare-ddns-token", "namespace": "cloudflare-ddns"},
    string_data={"token": _tls_cfg.require_secret("cloudflareDdnsToken")},
    opts=ResourceOptions(depends_on=[ddns_namespace]),
)

cloudflare_ddns = k8s.apps.v1.Deployment(
    "cloudflare-ddns",
    metadata={"name": "cloudflare-ddns", "namespace": "cloudflare-ddns"},
    spec=k8s.apps.v1.DeploymentSpecArgs(
        replicas=1,
        selector=k8s.meta.v1.LabelSelectorArgs(match_labels={"app": "cloudflare-ddns"}),
        template=k8s.core.v1.PodTemplateSpecArgs(
            metadata=k8s.meta.v1.ObjectMetaArgs(labels={"app": "cloudflare-ddns"}),
            spec=k8s.core.v1.PodSpecArgs(
                automount_service_account_token=False,
                security_context=k8s.core.v1.PodSecurityContextArgs(
                    run_as_non_root=True,
                    run_as_user=1000,
                    run_as_group=1000,
                    seccomp_profile=k8s.core.v1.SeccompProfileArgs(
                        type="RuntimeDefault"
                    ),
                ),
                containers=[
                    k8s.core.v1.ContainerArgs(
                        name="cloudflare-ddns",
                        image=(
                            "ghcr.io/favonia/cloudflare-ddns:"
                            f"{_versions['cfddns_image_tag']}"
                        ),
                        env=[
                            k8s.core.v1.EnvVarArgs(
                                name="CLOUDFLARE_API_TOKEN",
                                value_from=k8s.core.v1.EnvVarSourceArgs(
                                    secret_key_ref=k8s.core.v1.SecretKeySelectorArgs(
                                        name="cloudflare-ddns-token", key="token"
                                    )
                                ),
                            ),
                            k8s.core.v1.EnvVarArgs(
                                name="DOMAINS", value=f"www.{CF_ZONE}"
                            ),
                            k8s.core.v1.EnvVarArgs(name="PROXIED", value="true"),
                            k8s.core.v1.EnvVarArgs(
                                name="IP4_PROVIDER", value="cloudflare.trace"
                            ),
                            k8s.core.v1.EnvVarArgs(name="IP6_PROVIDER", value="none"),
                            k8s.core.v1.EnvVarArgs(
                                name="UPDATE_CRON", value="@every 5m"
                            ),
                            k8s.core.v1.EnvVarArgs(
                                name="DELETE_ON_STOP", value="false"
                            ),
                        ],
                        security_context=k8s.core.v1.SecurityContextArgs(
                            allow_privilege_escalation=False,
                            read_only_root_filesystem=True,
                            capabilities=k8s.core.v1.CapabilitiesArgs(drop=["ALL"]),
                        ),
                        resources=k8s.core.v1.ResourceRequirementsArgs(
                            requests={"cpu": "10m", "memory": "32Mi"},
                            limits={"memory": "64Mi"},
                        ),
                    )
                ],
            ),
        ),
    ),
    opts=ResourceOptions(depends_on=[ddns_namespace, ddns_token]),
)

# VictoriaMetrics TSDB for KRR. vmui rides along on the same port (8428).
VMUI_DASHBOARDS_DIR = "/vmui/dashboards"
# kube-vip VIP, LAN/tailnet only (the subnet router advertises 10.10.1.0/24).
VMUI_LB_IP = "10.10.1.67"
vmsingle = k8s.helm.v3.Release(
    "vmsingle",
    k8s.helm.v3.ReleaseArgs(
        chart="victoria-metrics-single",
        version=_chart_deps["victoria-metrics-single"]["version"],
        namespace="monitoring",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["victoria-metrics-single"]["repository"],
        ),
        values={
            "server": {
                "retentionPeriod": "60d",
                "extraArgs": {
                    "promscrape.configCheckInterval": "1m",
                    # vmui reads this directory on every page load.
                    "vmui.customDashboardsPath": VMUI_DASHBOARDS_DIR,
                },
                "extraVolumes": [
                    {
                        "name": "vmui-dashboards",
                        "configMap": {"name": "vmui-dashboards"},
                    },
                ],
                "extraVolumeMounts": [
                    {"name": "vmui-dashboards", "mountPath": VMUI_DASHBOARDS_DIR},
                ],
                # Required: the single r1 replica lives on node5, so the pod must
                # never run elsewhere as a diskless client. Pending is the right
                # answer when node5 is gone — the volume is there.
                "affinity": {
                    "nodeAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": {
                            "nodeSelectorTerms": [
                                {
                                    "matchExpressions": [
                                        {
                                            "key": "kubernetes.io/hostname",
                                            "operator": "In",
                                            "values": ["node5"],
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                },
                "scrape": {
                    "enabled": True,
                    "config": {
                        "global": {"scrape_interval": "60s"},
                        "scrape_configs": [
                            {
                                "job_name": "victoriametrics",
                                "static_configs": [{"targets": ["localhost:8428"]}],
                            },
                            # kubelet cAdvisor for KRR.
                            {
                                "job_name": "kubelet",
                                "kubernetes_sd_configs": [{"role": "node"}],
                                "scheme": "https",
                                "tls_config": {
                                    "ca_file": "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
                                },
                                "bearer_token_file": "/var/run/secrets/kubernetes.io/serviceaccount/token",
                                "metrics_path": "/metrics/cadvisor",
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_node_label_(.+)",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        # Only what KRR queries, plus ContainerOOMImminent.
                                        "regex": (
                                            "container_cpu_usage_seconds_total"
                                            "|container_memory_working_set_bytes"
                                            "|container_start_time_seconds"
                                            "|container_fs_writes_bytes_total"
                                            "|container_fs_reads_bytes_total"
                                        ),
                                    },
                                    # "POD" and empty container labels both double-count real containers
                                    {
                                        "source_labels": ["container"],
                                        "action": "drop",
                                        "regex": "|POD",
                                    },
                                ],
                            },
                            # kube-state-metrics for KRR.
                            {
                                "job_name": "kube-state-metrics",
                                "kubernetes_sd_configs": [{"role": "endpoints"}],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_namespace",
                                            "__meta_kubernetes_service_name",
                                        ],
                                        "action": "keep",
                                        "regex": "monitoring;kube-state-metrics",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_service_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        # KRR's queries, plus what vmalert alerts on.
                                        "regex": (
                                            "kube_pod_info"
                                            "|kube_pod_owner"
                                            "|kube_replicaset_owner"
                                            "|kube_job_owner"
                                            "|kube_pod_status_phase"
                                            "|kube_pod_status_ready"
                                            "|kube_pod_container_resource_requests"
                                            "|kube_pod_container_resource_limits"
                                            "|kube_pod_container_status_last_terminated_reason"
                                            "|kube_node_status_condition"
                                            # kubelet_version for SystemUpgradeStalled; the cordon flag for NodeCordoned.
                                            "|kube_node_info"
                                            "|kube_node_spec_unschedulable"
                                            "|kube_pod_container_status_waiting_reason"
                                            "|kube_deployment_status_replicas_unavailable"
                                            "|kube_deployment_spec_replicas"
                                            "|kube_job_status_failed"
                                            "|kube_persistentvolumeclaim_status_phase"
                                            "|kube_pod_container_status_restarts_total"
                                            "|kube_daemonset_status_number_unavailable"
                                            # Leaked Retain volumes; PKO state.
                                            "|kube_persistentvolume_status_phase"
                                            "|kube_customresource_pulumi_.*"
                                        ),
                                    },
                                ],
                            },
                            # vints stand-in: the scale-to-zero wake/keepalive signal.
                            # 5s matches the ScaledObject pollingInterval.
                            {
                                "job_name": "vints-standin",
                                "scrape_interval": "5s",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["vintagestory"]},
                                    }
                                ],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_app"
                                        ],
                                        "action": "keep",
                                        "regex": "vints-standin",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "metrics",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                            },
                            # Immich: API (8081) and worker (8082); the worker is always up.
                            {
                                "job_name": "immich-metrics",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["immich"]},
                                    }
                                ],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "metrics",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_name"
                                        ],
                                        "target_label": "container",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "honor_timestamps": False,
                            },
                            # Spoolman: filament usage history. Gauges refresh every minute,
                            # and only spoolman_* is kept (the client's python/process noise is not).
                            {
                                "job_name": "spoolman",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["spoolman"]},
                                    }
                                ],
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_app"
                                        ],
                                        "action": "keep",
                                        "regex": "spoolman",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "http",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "spoolman_.*",
                                    },
                                ],
                            },
                            # OMV NAS: node_exporter with its default zfs collector, so
                            # node_zfs_zpool_state and node_filesystem_* for the pools.
                            {
                                "job_name": "omv",
                                "static_configs": [{"targets": ["10.10.1.101:9100"]}],
                            },
                            # Hypervisors: PSI, swap and disk latency; invisible before.
                            {
                                "job_name": "pve",
                                "static_configs": [
                                    {"targets": ["10.10.1.21:9100", "10.10.1.22:9100"]}
                                ],
                            },
                            # kubelet /metrics (not /metrics/cadvisor): PVC headroom for
                            # kubelet_volume_stats_*, which the cAdvisor path lacks.
                            {
                                "job_name": "kubelet-resources",
                                "kubernetes_sd_configs": [{"role": "node"}],
                                "scheme": "https",
                                "tls_config": {
                                    "ca_file": "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
                                },
                                "bearer_token_file": "/var/run/secrets/kubernetes.io/serviceaccount/token",
                                "metrics_path": "/metrics",
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_node_label_(.+)",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "kubelet_volume_stats_.*",
                                    },
                                ],
                            },
                            # cert-manager: certificate expiry, keyed on the service
                            # labels so the hash-suffixed release name does not matter.
                            {
                                "job_name": "cert-manager",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "endpoints",
                                        "namespaces": {"names": ["cert-manager"]},
                                    }
                                ],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_service_label_app_kubernetes_io_name"
                                        ],
                                        "action": "keep",
                                        "regex": "cert-manager",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_service_label_app_kubernetes_io_component"
                                        ],
                                        "action": "keep",
                                        "regex": "controller",
                                    },
                                    # 9403 has no port name and 404s /metrics.
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_endpoint_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "http-metrics",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_service_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": (
                                            "certmanager_certificate_expiration_timestamp_seconds"
                                            "|certmanager_certificate_ready_status"
                                        ),
                                    },
                                ],
                            },
                            # VolSync: per-ReplicationSource sync freshness. disableAuth
                            # leaves a self-signed cert, hence insecure_skip_verify.
                            {
                                "job_name": "volsync",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "endpoints",
                                        "namespaces": {"names": ["volsync-system"]},
                                    }
                                ],
                                "scheme": "https",
                                "tls_config": {"insecure_skip_verify": True},
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_service_name"
                                        ],
                                        "action": "keep",
                                        "regex": "volsync-.*-metrics",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_service_label_(.+)",
                                    },
                                ],
                            },
                            # LINSTOR controller: satellite state, which the pods hide.
                            {
                                "job_name": "linstor-controller",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "endpoints",
                                        "namespaces": {"names": ["piraeus-datastore"]},
                                    }
                                ],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_service_name"
                                        ],
                                        "action": "keep",
                                        "regex": "linstor-controller",
                                    },
                                ],
                            },
                            # drbd-reactor: the only source of suspended-volume state.
                            {
                                "job_name": "drbd",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["piraeus-datastore"]},
                                    }
                                ],
                                "relabel_configs": [
                                    # Only the exporter container, not the satellite.
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_name"
                                        ],
                                        "action": "keep",
                                        "regex": "drbd-reactor",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                ],
                            },
                            {
                                "job_name": "crowdsec",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "endpoints",
                                        "namespaces": {"names": ["crowdsec"]},
                                    }
                                ],
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_service_name"
                                        ],
                                        "action": "keep",
                                        "regex": "crowdsec-service",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_endpoint_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "metrics",
                                    },
                                ],
                            },
                            # Cilium (phase 2+). Agents and operator are hostNetwork, so
                            # their pod-role targets are the node IPs on 9962/9963.
                            {
                                "job_name": "cilium-agent",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["kube-system"]},
                                    }
                                ],
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_k8s_app"
                                        ],
                                        "action": "keep",
                                        "regex": "cilium",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "prometheus",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "cilium_.*",
                                    },
                                ],
                            },
                            # Hubble metrics share the agent pod (port 9965).
                            {
                                "job_name": "cilium-hubble",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["kube-system"]},
                                    }
                                ],
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_k8s_app"
                                        ],
                                        "action": "keep",
                                        "regex": "cilium",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "hubble-metrics",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "hubble_.*",
                                    },
                                ],
                            },
                            {
                                "job_name": "cilium-operator",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["kube-system"]},
                                    }
                                ],
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_app_kubernetes_io_name"
                                        ],
                                        "action": "keep",
                                        "regex": "cilium-operator",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "prometheus",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "cilium_.*",
                                    },
                                ],
                            },
                            # Hubble relay gRPC metrics (port 9966, pod-network IP).
                            {
                                "job_name": "cilium-hubble-relay",
                                "kubernetes_sd_configs": [
                                    {
                                        "role": "pod",
                                        "namespaces": {"names": ["kube-system"]},
                                    }
                                ],
                                "honor_timestamps": False,
                                "relabel_configs": [
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_label_k8s_app"
                                        ],
                                        "action": "keep",
                                        "regex": "hubble-relay",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_container_port_name"
                                        ],
                                        "action": "keep",
                                        "regex": "prometheus",
                                    },
                                    {
                                        "source_labels": [
                                            "__meta_kubernetes_pod_node_name"
                                        ],
                                        "target_label": "node",
                                    },
                                    {
                                        "action": "labelmap",
                                        "regex": "__meta_kubernetes_pod_label_(.+)",
                                    },
                                ],
                                "metric_relabel_configs": [
                                    {
                                        "source_labels": ["__name__"],
                                        "action": "keep",
                                        "regex": "grpc_server_.*",
                                    },
                                ],
                            },
                        ],
                    },
                },
                "persistentVolume": {
                    "size": "8Gi",
                    # One replica on node5: no pve2 copy to pay for.
                    "storageClassName": "linstor-r1-snap",
                },
                "resources": {
                    "requests": {"cpu": "100m", "memory": "768Mi"},
                    "limits": {"memory": "1Gi"},
                },
            },
            # In the release so Helm creates the ConfigMap before the StatefulSet.
            "extraObjects": [
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": "vmui-dashboards",
                        "namespace": "monitoring",
                    },
                    "data": _load_vmui_dashboards(),
                },
            ],
        },
        # 600s for PVC binding latency.
        timeout=600,
    ),
)
# vmui on the VIP. The chart's Service is headless (clusterIP is immutable), so
# this fronts the same pod; port 80 keeps it to http://<vip>/vmui/.
vmsingle_vmui = k8s.core.v1.Service(
    "vmsingle-vmui",
    metadata={"name": "vmsingle-vmui", "namespace": "monitoring"},
    spec=k8s.core.v1.ServiceSpecArgs(
        # Release-name suffix changes per install, so no instance label here.
        selector={
            "app": "server",
            "app.kubernetes.io/name": "victoria-metrics-single",
        },
        type="LoadBalancer",
        load_balancer_ip=VMUI_LB_IP,
        ports=[k8s.core.v1.ServicePortArgs(name="http", port=80, target_port=8428)],
    ),
    opts=ResourceOptions(depends_on=[vmsingle]),
)
# kube-state-metrics for KRR.
kube_state_metrics = k8s.helm.v3.Release(
    "kube-state-metrics",
    k8s.helm.v3.ReleaseArgs(
        chart="kube-state-metrics",
        version=_chart_deps["kube-state-metrics"]["version"],
        namespace="monitoring",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["kube-state-metrics"]["repository"],
        ),
        values={
            "fullnameOverride": "kube-state-metrics",
            "replicas": 1,
            "resources": {
                "requests": {"cpu": "10m", "memory": "80Mi"},
            },
            # kSM needs list/watch on the CRDs above.
            "rbac": {
                "extraRules": [
                    {
                        "apiGroups": ["pulumi.com"],
                        "resources": ["stacks"],
                        "verbs": ["list", "watch"],
                    },
                ]
            },
            # Stack status is not exported by default.
            "customResourceState": {
                "enabled": True,
                "config": {
                    "kind": "CustomResourceStateMetrics",
                    "spec": {
                        "resources": [
                            {
                                "groupVersionKind": {
                                    "group": "pulumi.com",
                                    "version": "v1",
                                    "kind": "Stack",
                                },
                                "labelsFromPath": {"stack": ["spec", "stack"]},
                                "metrics": [
                                    {
                                        "name": "pulumi_stack_generation",
                                        "help": "Generation of the Stack object.",
                                        "each": {
                                            "type": "Gauge",
                                            "gauge": {
                                                "path": ["metadata", "generation"]
                                            },
                                        },
                                    },
                                    {
                                        "name": "pulumi_stack_last_update_generation",
                                        "help": "Generation covered by the stack's last update.",
                                        "each": {
                                            "type": "Gauge",
                                            "gauge": {
                                                "path": [
                                                    "status",
                                                    "lastUpdate",
                                                    "generation",
                                                ]
                                            },
                                        },
                                    },
                                    {
                                        "name": "pulumi_stack_condition",
                                        "help": "Stack condition, 1 when true.",
                                        "each": {
                                            "type": "Gauge",
                                            "gauge": {
                                                "path": ["status", "conditions"],
                                                "labelsFromPath": {"type": ["type"]},
                                                "valueFrom": ["status"],
                                            },
                                        },
                                    },
                                    # Cannot go stale like an Update CR.
                                    {
                                        "name": "pulumi_stack_last_update_state",
                                        "help": "State of the stack's last update, 1 with the state as a label.",
                                        "each": {
                                            "type": "Info",
                                            "info": {
                                                "labelsFromPath": {
                                                    "state": [
                                                        "status",
                                                        "lastUpdate",
                                                        "state",
                                                    ]
                                                }
                                            },
                                        },
                                    },
                                ],
                            },
                        ]
                    },
                },
            },
        },
        timeout=600,
    ),
)

# vmalert evaluates alert-rules.yaml against vmsingle; Alertmanager routes every
# alert to Home Assistant, which delivers to the phone over ntfy.
vmalert = k8s.helm.v3.Release(
    "vmalert",
    k8s.helm.v3.ReleaseArgs(
        chart="victoria-metrics-alert",
        version=_chart_deps["victoria-metrics-alert"]["version"],
        namespace="monitoring",
        create_namespace=False,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["victoria-metrics-alert"]["repository"],
        ),
        values={
            "server": {
                "fullnameOverride": "vmalert",
                "datasource": {
                    "url": "http://vmsingle-1247bb1b-victoria-metrics-single-server:8428",
                },
                "notifier": {"alertmanager": {"url": "http://alertmanager:9093"}},
                # The chart renders this to /config/alert-rules.yaml and passes --rule.
                "config": {"alerts": ALERT_RULES},
                "resources": {
                    "requests": {"cpu": "20m", "memory": "48Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
            "alertmanager": {
                "enabled": True,
                "fullnameOverride": "alertmanager",
                "config": ALERTMANAGER_CONFIG,
                # /data is root-owned on the block device; 65534 is the image user.
                "podSecurityContext": {"enabled": True, "fsGroup": 65534},
                # Silences survive a restart; same thin pool as the other PVCs.
                "persistentVolume": {
                    "enabled": True,
                    "size": "1Gi",
                    "storageClassName": "linstor-r2-snap",
                },
                "resources": {
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
        },
        timeout=600,
    ),
    opts=ResourceOptions(depends_on=[vmsingle, kube_state_metrics]),
)

# Reloader: restart on ConfigMap change.
reloader = k8s.helm.v3.Release(
    "reloader",
    k8s.helm.v3.ReleaseArgs(
        chart="reloader",
        version=_chart_deps["reloader"]["version"],
        namespace="reloader",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["reloader"]["repository"],
        ),
        values={
            "reloader": {
                "reloadStrategy": "annotations",
                "reloadOnCreate": True,
                "deployment": {
                    "resources": {
                        "requests": {"cpu": "10m", "memory": "96Mi"},
                        "limits": {"memory": "192Mi"},
                    },
                },
            },
        },
        timeout=600,
    ),
)

# KEDA: event-driven autoscaling, including to/from zero.
keda = k8s.helm.v3.Release(
    "keda",
    k8s.helm.v3.ReleaseArgs(
        chart="keda",
        version=_chart_deps["keda"]["version"],
        namespace="keda",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["keda"]["repository"],
        ),
        values={
            # CRDs come from git; the admission webhook only validates/defaults them.
            "webhooks": {"enabled": False},
            "resources": {
                "operator": {
                    "requests": {"cpu": "50m", "memory": "128Mi"},
                    "limits": {"memory": "256Mi"},
                },
                "metricServer": {
                    "requests": {"cpu": "50m", "memory": "100Mi"},
                    "limits": {"memory": "256Mi"},
                },
                "webhooks": {
                    "requests": {"cpu": "10m", "memory": "64Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
        },
        timeout=600,
    ),
)

# KEDA HTTP add-on: request-driven scale-to-zero; the interceptor takes the request.
keda_http = k8s.helm.v3.Release(
    "keda-add-ons-http",
    k8s.helm.v3.ReleaseArgs(
        chart="keda-add-ons-http",
        version=_chart_deps["keda-add-ons-http"]["version"],
        namespace="keda",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["keda-add-ons-http"]["repository"],
        ),
        values={
            "operator": {
                "resources": {
                    "requests": {"cpu": "10m", "memory": "64Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
            # One app, one request path: 3 scaler replicas are wasted.
            "scaler": {
                "replicas": 1,
                "resources": {
                    "requests": {"cpu": "10m", "memory": "64Mi"},
                    "limits": {"memory": "128Mi"},
                },
            },
            # Interceptor is the HTTP entry point for scale-from-zero. One replica is enough here,
            # and with min=1 its PDB allows a drain to evict it instead of stalling.
            "interceptor": {
                "replicas": {"min": 1, "max": 5},
                "resources": {
                    "requests": {"cpu": "10m", "memory": "64Mi"},
                    "limits": {"memory": "192Mi"},
                },
            },
        },
        timeout=600,
    ),
    opts=ResourceOptions(depends_on=[keda]),
)

# Tailscale operator.
_tailscale_cfg = pulumi.Config("tailscale")

tailscale_operator = k8s.helm.v3.Release(
    "tailscale-operator",
    k8s.helm.v3.ReleaseArgs(
        chart="tailscale-operator",
        version=_chart_deps["tailscale-operator"]["version"],
        namespace="tailscale",
        create_namespace=True,
        repository_opts=k8s.helm.v3.RepositoryOptsArgs(
            repo=_chart_deps["tailscale-operator"]["repository"],
        ),
        values={
            "installCRDs": True,
            "oauth": {
                "clientId": _tailscale_cfg.require("clientID"),
                "clientSecret": _tailscale_cfg.require_secret("clientSecret"),
            },
            "operatorConfig": {
                "resources": {
                    "requests": {"cpu": "50m", "memory": "128Mi"},
                    "limits": {"memory": "256Mi"},
                },
            },
        },
        timeout=600,
        atomic=True,
    ),
)


# Subnet router for tailnet.
subnet_router = CustomResource(
    "subnet-router",
    api_version="tailscale.com/v1alpha1",
    kind="Connector",
    metadata={"name": "subnet-router"},
    spec={
        "replicas": 1,
        "hostnamePrefix": "subnet-router",
        "subnetRouter": {"advertiseRoutes": ["10.10.1.0/24"]},
    },
    opts=ResourceOptions(depends_on=[tailscale_operator]),
)

# Needs the CP tolerations: traefik logs live on the servers.
crowdsec.register(CONTROL_PLANE_TOLERATIONS)
# Dependency bot; independent of everything above.
renovate.register()
# Git forge; needs the wildcard cert (above) for its hostname route.
forgejo.register()


# Emits pko_stack_synced: main vs each stack's lastSuccessfulCommit.
with open(os.path.join(os.path.dirname(__file__), "pod-scripts", "pko-health.sh")) as f:
    PKO_HEALTH_SCRIPT = f.read()

PKO_NAMESPACE = "pulumi-kubernetes-operator"
VMSINGLE_URL = "http://vmsingle-1247bb1b-victoria-metrics-single-server.monitoring:8428"

pko_health_script = k8s.core.v1.ConfigMap(
    "pko-health-script",
    metadata={"name": "pko-health-script", "namespace": PKO_NAMESPACE},
    data={"pko-health.sh": PKO_HEALTH_SCRIPT},
)

pko_health_sa = k8s.core.v1.ServiceAccount(
    "pko-health",
    metadata={"name": "pko-health", "namespace": PKO_NAMESPACE},
)

pko_health_role = k8s.rbac.v1.Role(
    "pko-health",
    metadata={"name": "pko-health", "namespace": PKO_NAMESPACE},
    rules=[
        {
            "api_groups": ["pulumi.com"],
            "resources": ["stacks"],
            "verbs": ["get"],
        }
    ],
)

pko_health_binding = k8s.rbac.v1.RoleBinding(
    "pko-health",
    metadata={"name": "pko-health", "namespace": PKO_NAMESPACE},
    role_ref={
        "api_group": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "pko-health",
    },
    subjects=[
        {"kind": "ServiceAccount", "name": "pko-health", "namespace": PKO_NAMESPACE}
    ],
)

pko_health = k8s.batch.v1.CronJob(
    "pko-health",
    metadata={"name": "pko-health", "namespace": PKO_NAMESPACE},
    spec=k8s.batch.v1.CronJobSpecArgs(
        schedule="*/15 * * * *",
        concurrency_policy="Forbid",
        successful_jobs_history_limit=1,
        failed_jobs_history_limit=3,
        job_template=k8s.batch.v1.JobTemplateSpecArgs(
            spec=k8s.batch.v1.JobSpecArgs(
                backoff_limit=0,
                active_deadline_seconds=120,
                ttl_seconds_after_finished=3600,
                template=k8s.core.v1.PodTemplateSpecArgs(
                    spec=k8s.core.v1.PodSpecArgs(
                        restart_policy="Never",
                        service_account_name="pko-health",
                        security_context=k8s.core.v1.PodSecurityContextArgs(
                            run_as_non_root=True, run_as_user=100
                        ),
                        containers=[
                            k8s.core.v1.ContainerArgs(
                                name="check",
                                image=f"curlimages/curl:{_versions['curl_image_tag']}",
                                command=["sh", "/scripts/pko-health.sh"],
                                env=[
                                    k8s.core.v1.EnvVarArgs(
                                        name="GITLAB_PROJECT",
                                        value="proxmox-k3s/proxmox-k3s-cluster",
                                    ),
                                    k8s.core.v1.EnvVarArgs(
                                        name="STACKS",
                                        value="infra-apps my-apps infra-bootstrap",
                                    ),
                                    k8s.core.v1.EnvVarArgs(
                                        name="PKO_NAMESPACE", value=PKO_NAMESPACE
                                    ),
                                    k8s.core.v1.EnvVarArgs(
                                        name="VM_URL", value=VMSINGLE_URL
                                    ),
                                    k8s.core.v1.EnvVarArgs(
                                        name="GITLAB_TOKEN",
                                        value_from=k8s.core.v1.EnvVarSourceArgs(
                                            secret_key_ref=k8s.core.v1.SecretKeySelectorArgs(
                                                name="gitlab-access-token",
                                                key="access_token",
                                            )
                                        ),
                                    ),
                                ],
                                resources=k8s.core.v1.ResourceRequirementsArgs(
                                    requests={"cpu": "10m", "memory": "32Mi"},
                                    limits={"memory": "64Mi"},
                                ),
                                volume_mounts=[
                                    k8s.core.v1.VolumeMountArgs(
                                        name="scripts",
                                        mount_path="/scripts",
                                        read_only=True,
                                    )
                                ],
                            )
                        ],
                        volumes=[
                            k8s.core.v1.VolumeArgs(
                                name="scripts",
                                config_map=k8s.core.v1.ConfigMapVolumeSourceArgs(
                                    name="pko-health-script"
                                ),
                            )
                        ],
                    )
                ),
            )
        ),
    ),
    opts=ResourceOptions(depends_on=[pko_health_script, pko_health_binding]),
)
