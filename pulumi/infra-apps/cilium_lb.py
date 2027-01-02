"""Cilium LB IPAM + L2 announcements — replaces `kube-vip-lb` and `kube-vip-cloud-provider`.

Phase 4 of `notes/cilium-plan/`. Two CRDs replace two things:
- `CiliumLoadBalancerIPPool` replaces the `kube-vip` ConfigMap `range-global`
  (allocation; `kube-vip-cloud-provider` goes away).
- `CiliumL2AnnouncementPolicy` replaces the worker `kube-vip-lb` DaemonSet
  (advertisement: Cilium answers ARP for each VIP on one elected node).

Preconditions: the cluster must already run Cilium with `kubeProxyReplacement=true`
(phase 3). The L2 policy is `cilium.io/v2alpha1` and the feature is documented as
**beta**; re-read the L2-announcements page at the pinned Cilium version before enabling.

**`externalTrafficPolicy: Local` is safe here, and this is the load-bearing fact.**
The pinned Cilium docs page still carries an old "incompatible with
`externalTrafficPolicy: Local`" line, but that is a stale doc (docs PR #50494, still
open). The behaviour was fixed in code by PR #46399 (merged 2026-09-04, backported to
1.20): a node only joins leader election if it has a healthy local backend for the
service, so the VIP lands where a pod is and the **real client IP survives**. Do not
"fix" this by switching VIP services to `Cluster` — that would SNAT and lose the client
address. See `notes/cilium-plan/README.md` correction 1.

The `kube-vip` control-plane release (the API VIP on `10.10.1.99`) is **not** touched
by this module — Cilium does not provide that, and `cp_enable=true` stays.
"""

from typing import Optional

import pulumi
import pulumi_kubernetes as k8s
from pulumi import ResourceOptions
from pulumi_kubernetes.apiextensions import CustomResource

# Flip with `pulumi config set infra-apps:enableCiliumLB true`. The default is False so
# this is a deliberate, separately-applied cutover, not something that happens on the next
# unrelated `pulumi up`.
_CONFIG_KEY = "enableCiliumLB"

_cfg = pulumi.Config()
ENABLED = _cfg.get_bool(_CONFIG_KEY) or False

# Cover every pinned VIP: old kube-vip range (.61-.80) plus traefik .60, ghost .90,
# vints .91. Excludes the API VIP .99 (owned by kube-vip control plane).
POOL_BLOCKS = [
    {"start": "10.10.1.60", "stop": "10.10.1.80"},
    {"start": "10.10.1.90", "stop": "10.10.1.91"},
]

# Cilium answers ARP on this interface, matching kube-vip's `vip_interface=eth0`.
L2_INTERFACE = "^eth0$"


def _pool(depends_on) -> Optional[CustomResource]:
    """`CiliumLoadBalancerIPPool`: the allocator that replaces `kube-vip-cloud-provider`."""
    if not ENABLED:
        return None
    opts = ResourceOptions(depends_on=depends_on) if depends_on else None
    return CustomResource(
        "cilium-lb-ipam",
        api_version="cilium.io/v2",
        kind="CiliumLoadBalancerIPPool",
        metadata={"name": "lenatin-lb"},
        spec={
            "blocks": POOL_BLOCKS,
            # Every VIP in this repo pins `spec.loadBalancerIP`, which LB IPAM honours, so
            # selection is deterministic.
        },
        opts=opts,
    )


def _l2_policy(depends_on) -> Optional[CustomResource]:
    """`CiliumL2AnnouncementPolicy`: ARP-announces each VIP, replacing `kube-vip-lb`."""
    if not ENABLED:
        return None
    opts = ResourceOptions(depends_on=depends_on) if depends_on else None
    return CustomResource(
        "cilium-l2-announcement",
        api_version="cilium.io/v2alpha1",
        kind="CiliumL2AnnouncementPolicy",
        metadata={"name": "lenatin"},
        spec={
            # Workers only: app replicas and their VIPs live there, so a `Local` service
            # always has a candidate node with a local backend (the #46399 behaviour).
            # Same shape as kube-vip-lb's worker-only affinity and as crowdsec.py.
            "nodeSelector": {
                "matchExpressions": [
                    {
                        "key": "node-role.kubernetes.io/control-plane",
                        "operator": "DoesNotExist",
                    }
                ]
            },
            "interfaces": [L2_INTERFACE],
            # Both kinds of external IP: LoadBalancer Services and `spec.externalIPs`.
            "loadBalancerIPs": True,
            "externalIPs": True,
        },
        opts=opts,
    )


def register(depends_on=None):
    """Create the Cilium replacement for `kube-vip-lb` + `kube-vip-cloud-provider`.

    The caller parks `kube-vip-lb` first and passes it as `depends_on`, so Cilium does not
    start announcing until the kube-vip-lb pods are gone (never two ARP responders). The
    CRDs come from the Cilium install (phase 2-3); until then `ENABLED` stays False.
    """
    if not ENABLED:
        return None, None
    return _pool(depends_on), _l2_policy(depends_on)
