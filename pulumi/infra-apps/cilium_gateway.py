"""Cilium Gateway API ingress for the cluster hostnames."""

from pulumi import ResourceOptions
from pulumi_kubernetes.apiextensions import CustomResource

NAMESPACE = "kube-system"
GATEWAY_CLASS = "cilium"
GATEWAY_NAME = "lenatin"
LB_IP = "10.10.1.60"
TLS_SECRET = "wildcard-lenatin-org-tls"

# Mirror the Envoy fields parsed by CrowdSec's envoy-logs parser.
ACCESS_LOG_JSON = {
    "gateway": "%CILIUM_GATEWAY_NAMESPACE%/%CILIUM_GATEWAY_NAME%",
    "start_time": "%START_TIME%",
    "method": "%REQUEST_HEADER(:METHOD)%",
    "path": "%REQUEST_HEADER(X-ENVOY-ORIGINAL-PATH?:PATH)%",
    "protocol": "%PROTOCOL%",
    "response_code": "%RESPONSE_CODE%",
    "response_flags": "%RESPONSE_FLAGS%",
    "bytes_received": "%BYTES_RECEIVED%",
    "bytes_sent": "%BYTES_SENT%",
    "duration": "%DURATION%",
    "authority": "%REQUEST_HEADER(:AUTHORITY)%",
    "upstream_host": "%UPSTREAM_HOST%",
    "upstream_service_time": "%RESPONSE_HEADER(X-ENVOY-UPSTREAM-SERVICE-TIME)%",
    "request_id": "%REQUEST_HEADER(X-REQUEST-ID)%",
    "user_agent": "%REQUEST_HEADER(USER-AGENT)%",
    "x_forwarded_for": "%REQUEST_HEADER(X-FORWARDED-FOR)%",
    "x-envoy-origin-path": "%REQUEST_HEADER(X-ENVOY-ORIGINAL-PATH?:PATH)%",
    ":authority": "%REQUEST_HEADER(:AUTHORITY)%",
    "user-agent": "%REQUEST_HEADER(USER-AGENT)%",
    "downstream_remote_address": "%DOWNSTREAM_REMOTE_ADDRESS%",
}


def register(depends_on=None):
    """Create the GatewayClassConfig, GatewayClass and shared Gateway."""
    opts = ResourceOptions(depends_on=depends_on) if depends_on else None
    config = CustomResource(
        "cilium-gateway-config",
        api_version="cilium.io/v2alpha1",
        kind="CiliumGatewayClassConfig",
        metadata={"name": GATEWAY_CLASS, "namespace": NAMESPACE},
        spec={
            "telemetry": {
                "accessLogs": [
                    {
                        "format": "JSON",
                        "targets": ["HTTP"],
                        "json": ACCESS_LOG_JSON,
                    }
                ]
            }
        },
        opts=opts,
    )
    gateway_class = CustomResource(
        "cilium-gateway-class",
        api_version="gateway.networking.k8s.io/v1",
        kind="GatewayClass",
        metadata={"name": GATEWAY_CLASS},
        spec={
            "controllerName": "io.cilium/gateway-controller",
            "parametersRef": {
                "group": "cilium.io",
                "kind": "CiliumGatewayClassConfig",
                "name": GATEWAY_CLASS,
                "namespace": NAMESPACE,
            },
        },
        opts=ResourceOptions(depends_on=[config]),
    )
    return CustomResource(
        "cilium-gateway",
        api_version="gateway.networking.k8s.io/v1",
        kind="Gateway",
        metadata={"name": GATEWAY_NAME, "namespace": NAMESPACE},
        spec={
            "gatewayClassName": GATEWAY_CLASS,
            "addresses": [{"type": "IPAddress", "value": LB_IP}],
            "listeners": [
                {
                    "name": "web",
                    "port": 80,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                },
                {
                    "name": "websecure",
                    "port": 443,
                    "protocol": "HTTPS",
                    "tls": {
                        "mode": "Terminate",
                        "certificateRefs": [
                            {"kind": "Secret", "name": TLS_SECRET},
                        ],
                    },
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                },
            ],
        },
        opts=ResourceOptions(depends_on=[gateway_class]),
    )
