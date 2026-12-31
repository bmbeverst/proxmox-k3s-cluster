
# Apps
- kured
- piraeus
- system-upgrade
- linstor-affinity
- snapshot-controller + `linstor-snap` VolumeSnapshotClass
- volsync (restic backups to the OMV NFS export)
- cert-manager + Cloudflare DNS-01 issuers (`letsencrypt-dns`, `letsencrypt-dns-staging`)
- wildcard `*.lenatin.org` certificate + Traefik default TLSStore
- CoreDNS override resolving `mqtt.lenatin.org` to the Mosquitto LAN VIP (the
  broker cert's only SAN has no public record)
- renovate (self-hosted dependency bot, every 12 hours)
- crowdsec (LAPI + agent parsing Traefik access logs and the vints stand-in's
  Cilium-shaped JSON; `crowdsec-bouncer` plugin middleware on both HTTP
  entrypoints; firewall bouncer on the workers for the internet-facing game port)
