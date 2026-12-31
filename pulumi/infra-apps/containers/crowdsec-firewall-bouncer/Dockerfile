# Static binary; nftables goes through netlink, so no iptables/nft in the image.
# renovate: datasource=github-releases depName=crowdsecurity/cs-firewall-bouncer
ARG CFB_VERSION=v0.0.38
# renovate: datasource=docker depName=alpine
ARG ALPINE_TAG=3.22

# busybox wget (TLS) + tar: no apt, no apk, no version pins to track.
FROM alpine:${ALPINE_TAG} AS fetch
ARG CFB_VERSION
RUN set -eux; \
    wget -qO /tmp/cfb.tgz \
      "https://github.com/crowdsecurity/cs-firewall-bouncer/releases/download/${CFB_VERSION}/crowdsec-firewall-bouncer-linux-amd64.tgz"; \
    tar -xzf /tmp/cfb.tgz -C /usr/local/bin --strip-components=1 \
      "crowdsec-firewall-bouncer-${CFB_VERSION}/crowdsec-firewall-bouncer"; \
    rm -f /tmp/cfb.tgz; \
    test -x /usr/local/bin/crowdsec-firewall-bouncer

# No shell, no package manager: an init container renders the config into /config.
FROM gcr.io/distroless/static-debian13
COPY --from=fetch /usr/local/bin/crowdsec-firewall-bouncer \
    /usr/local/bin/crowdsec-firewall-bouncer
ENTRYPOINT ["/usr/local/bin/crowdsec-firewall-bouncer"]
CMD ["-c", "/config/bouncer.yaml"]
