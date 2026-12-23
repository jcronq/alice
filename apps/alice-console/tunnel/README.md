# Public console: Cloudflare Tunnel behind Cloudflare Access

Status: **live since 2026-12-19** (Access app on `console.jcronq.com`;
ingress `access.required` + audTag, so the connector validates the Access
JWT before anything reaches :8089). At home the same name resolves to the
LAN (UniFi local DNS → cozyhem-tls Caddy → 127.0.0.1:8088, no Cloudflare);
see PROJECT_PROFILE.md "One address". The setup notes below are history.

## Why Access is mandatory

A logged-in console drives Alice, and Alice has a shell, SSH to every host,
and the household's secrets. A console compromise is a compromise of all of
it. Two independent gates are required on the internet:

1. **Cloudflare Access** at the edge. Requests that aren't signed in never
   reach aimax1. Identity: Google login restricted to the owner's Google account.
   Google sign-in can use his phone's passkey or biometrics. Email OTP is the
   fallback. Both are on the free Zero Trust plan.
2. **The console's own login** (password + passkey), which must stand alone if
   Access is ever misconfigured.

## One-time setup (needs Jason or a scoped token)

Either Jason does steps 1-3 in the dashboard, or he creates an API token with
*Account › Access: Apps and Policies › Edit* and *Account › Access:
Organizations, Identity Providers, and Groups › Edit* and drops it at
`~/.alice-secrets/cloudflare-access.token`, and Alice does them.

1. Zero Trust → Settings → Authentication: add the **Google** login method
   (keep One-time PIN as a backup).
2. Access → Applications → Add self-hosted app `alice-console`, domain
   `console.jcronq.com`, session 24h. Policy `jason-only`: Allow, Include
   Emails = the owner's Google account. Nothing else.
3. Networks → Tunnels → Create `alice-console` (cloudflared). Public hostname
   `console.jcronq.com` → `http://127.0.0.1:8089`. Copy the connector token.
4. On aimax1: `umask 077; echo TUNNEL_TOKEN=<token> > ~/.config/alice-console/tunnel.env`,
   then `cd apps/alice-console/tunnel && docker compose up -d`.
5. **Gate check, from outside the LAN:**
   `python3 apps/alice-console/scripts/verify_public_gate.py https://console.jcronq.com`.
   Every console route, unauthenticated, must be stopped at Access. If it
   fails, `docker compose down` immediately.

Passkeys for the console's own login use rpId `console.jcronq.com`, so they
only work on that hostname.
