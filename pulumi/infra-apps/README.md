
# Apps

- kured
- piraeus
- system-upgrade
- linstor-affinity
- snapshot-controller + `linstor-snap` VolumeSnapshotClass
- volsync (restic backups to the OMV NFS export)
- cert-manager + Cloudflare DNS-01 issuers (`letsencrypt-dns`, `letsencrypt-dns-staging`)
- wildcard `*.lenatin.org` certificate + Cilium Gateway (Envoy) ingress with JSON access logs
- CoreDNS override resolving `mqtt.lenatin.org` to the Mosquitto LAN VIP (the
  broker cert's only SAN has no public record)
- renovate (self-hosted dependency bot, every 12 hours)
- crowdsec (LAPI + agent parsing Cilium Envoy access logs and the vints stand-in's
  JSON; `crowdsec-cilium-bouncer` publishing bans as Cilium CIDR groups; firewall
  bouncer on the workers for the internet-facing game port)
- forgejo (rootless git forge, `forgejo.lenatin.org`; Postgres on `linstor-r1-snap`
  pinned to node5, repositories on `linstor-r2-snap`)
