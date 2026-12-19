# Public console: Cloudflare Tunnel behind Cloudflare Access

Status: **not live.** It is blocked until Cloudflare Access is configured. The
only Cloudflare credential on hand, Bazzite's `~/.cloudflared/cert.pem` (from
`cloudflared tunnel login`), can manage DNS and tunnels, but it gets
`403 auth.forbidden` on `POST /accounts/{id}/access/apps`, so it can't create
the Access gate. No public hostname exists yet.

## Why Access is mandatory

A logged-in console drives Alice, and Alice has a shell, SSH to every host,
and the household's secrets. A console compromise is a compromise of all of
it. Two independent gates are required on the internet:

1. **Cloudflare Access** at the edge. Requests that aren't signed in never
   reach aimax1. Identity: Google login restricted to `jcronq@gmail.com`.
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
   Emails = `jcronq@gmail.com`. Nothing else.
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
