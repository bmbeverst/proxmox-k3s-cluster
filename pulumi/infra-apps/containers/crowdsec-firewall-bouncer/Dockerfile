# CrowdSec firewall bouncer for the workers: static Go binary, nftables through
# netlink, so no iptables/nft binaries are needed at runtime.
# renovate: datasource=github-releases depName=crowdsecurity/cs-firewall-bouncer
ARG CFB_VERSION=v0.0.38

FROM debian:13-slim AS fetch
ARG CFB_VERSION
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL --retry 3 --retry-all-errors \
      "https://github.com/crowdsecurity/cs-firewall-bouncer/releases/download/${CFB_VERSION}/crowdsec-firewall-bouncer-linux-amd64.tgz" \
      -o /tmp/cfb.tgz; \
    tar -xzf /tmp/cfb.tgz -C /usr/local/bin --strip-components=1 \
      "crowdsec-firewall-bouncer-${CFB_VERSION}/crowdsec-firewall-bouncer"; \
    rm -f /tmp/cfb.tgz; \
    test -x /usr/local/bin/crowdsec-firewall-bouncer

FROM debian:13-slim
# APT_REFRESH is stamped weekly by CI: max ~7 days of apt security lag.
ARG APT_REFRESH
RUN set -eux; \
    apt-get update; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends ca-certificates; \
    rm -rf /var/lib/apt/lists/*
COPY --from=fetch /usr/local/bin/crowdsec-firewall-bouncer \
    /usr/local/bin/crowdsec-firewall-bouncer
# Renders the config from env at start; the bouncer stays in the foreground.
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
