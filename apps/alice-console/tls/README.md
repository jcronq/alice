# LAN HTTPS for alice-console (secure context for the mic)

`https://console-home.jcronq.com` → Caddy on aimax1 :443 → `127.0.0.1:8089`.

- **Cert:** real Let's Encrypt, issued and renewed by Caddy over **DNS-01** through the
  Cloudflare API. No inbound port is needed, and no device has to trust anything.
- **Reach:** the public DNS A record points at `10.20.30.177`, a private IP, so it only works on
  the home LAN (or VPN). The LAN gateway resolver (10.20.30.1) returns it, with no rebind
  blocking. This exposes nothing new: it's the same console as `http://10.20.30.177:8089`,
  just encrypted.
- **Token:** `~/.config/alice-console/tls.env` (`CF_API_TOKEN=`, mode 600). Today it holds the
  API token embedded in Bazzite's `~/.cloudflared/cert.pem` (the `cloudflared tunnel login`
  credential, which can edit jcronq.com DNS). If that login is ever redone, re-extract it, or
  replace it with a dedicated *Zone › DNS › Edit* token for jcronq.com. Renewal fails silently
  otherwise (certs last 90 days and Caddy renews at about 60).

```bash
# aimax1, from the deployed checkout
cd ~/dev/alice/runtime/apps/alice-console/tls && docker compose up -d --build
docker logs alice-console-tls 2>&1 | grep -i "certificate obtained"
```

The container is `restart: unless-stopped`, with host networking and certs in the
`console-tls-data` volume. Never restart it while a chat turn is streaming: SSE would drop and
reconnect, which is harmless but visible.

**Gotcha:** if Caddy (or anyone) queries `_acme-challenge.<host>` before Cloudflare's record has
propagated, the authoritative edge caches the NXDOMAIN for up to 30 minutes (the SOA minimum),
and the challenge then "never propagates". The Caddyfile waits `propagation_delay 2m` before its
first check. If issuance is stuck in this state, stop the container for about 30 minutes, then
start it again.

## Bazzite (experimental console)

`https://console-bazzite.jcronq.com:8443` → Caddy on Bazzite :8443 → `127.0.0.1:8189`.

Same image and Caddyfile, same LAN-only scheme: the A record is DNS-only (not proxied) and points
at `10.20.30.199`. Differences, all forced by the host:

- **Port 8443, not 443.** Bazzite runs Caddy under rootless podman, and there's no passwordless
  sudo to lower `net.ipv4.ip_unprivileged_port_start`. The redirect listener is on 8180. Both are
  covered by the default Fedora zone, which allows 1025-65535.
- **Quadlet, not compose:** `bazzite/alice-console-tls.container`, a user unit like the MUD pods.
  It runs with host networking, so uvicorn sees 127.0.0.1 and trusts `X-Forwarded-Proto`.
- **Token:** `~/.config/alice-console/tls.env` on Bazzite, which is a copy of aimax1's.

```bash
# from a jcronq/alice checkout on the alice container (ssh aimax1 works)
B="ssh aimax1 ssh cronqj@10.20.30.199"
git archive origin/master apps/alice-console/tls | $B 'rm -rf /tmp/console-tls && mkdir -p /tmp/console-tls && tar -x -C /tmp/console-tls'
$B 'cd /tmp/console-tls/apps/alice-console/tls && podman build -t localhost/alice-console-tls:local . \
  && cp bazzite/alice-console-tls.container ~/.config/containers/systemd/ \
  && systemctl --user daemon-reload && systemctl --user restart alice-console-tls'
$B 'podman logs alice-console-tls 2>&1 | grep -i "certificate obtained"'
```

Nothing else on Bazzite changes: the console unit and ComfyUI (8188), manga-ui (8200), Sunshine,
and the MUD pods are left alone, so restarting Caddy only drops open SSE streams on this console.
