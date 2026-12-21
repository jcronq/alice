# Caddy + Cloudflare DNS-01 plugin. Terminates HTTPS for alice-console so
# browsers treat it as a secure context (getUserMedia / mic access).
FROM docker.io/library/caddy:2-builder AS build
RUN xcaddy build --with github.com/caddy-dns/cloudflare

FROM docker.io/library/caddy:2
COPY --from=build /usr/bin/caddy /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
