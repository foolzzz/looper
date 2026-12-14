# Looper Relay (Optional Zero-Config Docker Deployment)

> **Relay is strictly optional.** If your mobile device can reach your Looper host directly on the same LAN/VPN or over your own public HTTPS reverse proxy, you do not need a Relay node.

Use this template when your Looper host sits behind home/office NAT and you want remote HTTPS access (`https://<slug>.<domain>`) without installing `cloudflared` or a VPN on your phone.

## Prerequisites

- A Linux server (VPS) with Docker Compose and ports `80` and `443` reachable from the internet.
- A domain you control with two DNS `A` (and optional `AAAA`) records pointing to your VPS IP:
  - `relay.<domain>` → `<VPS_IP>`
  - `*.<domain>` → `<VPS_IP>`

No DNS provider API key or custom Caddy build is required: stock `caddy:2-alpine` automatically issues Let's Encrypt certificates on demand and asks `relay:8080/_relay/tls-allow` before signing, so unknown subdomains are rejected with `403 Forbidden`.

## 5-Minute Setup

1. Copy the files in `deploy/relay/` (`docker-compose.yml` and `Caddyfile`) to your VPS.
2. Start the stack with a single environment variable:

   ```bash
   RELAY_DOMAIN=looper.example.com docker compose up -d
   ```

3. View the one-time join command printed on first boot:

   ```bash
   docker compose logs relay
   ```

   Only the SHA-256 hash of `join_secret` is stored in `/data/relay-state.json` (`0600`). You can optionally pre-supply a custom secret via `RELAY_JOIN_SECRET` on first boot, or rotate it anytime later.

4. On your Looper host, enroll a unique subdomain slug (for example `alice-mac`):

   ```bash
   loopercli remote-access relay-join wss://relay.looper.example.com/v1/tunnel \
     --slug alice-mac \
     --join-secret <JOIN_SECRET>
   ```

   Each slug is claimed atomically on first enrollment (`409 slug_taken` if already registered) and receives its own high-entropy `looper_rly_` tunnel token.

## Day-2 Administration

Run administrative commands inside the `relay` container (no restarts required):

```bash
# List enrolled tunnels and last-seen timestamps
docker compose exec relay looper relay list

# Revoke a tunnel immediately (disconnects live session and blocks new TLS issuance)
docker compose exec relay looper relay revoke --slug alice-mac

# Rotate the enrollment join secret (does not disconnect existing tunnels)
docker compose exec relay looper relay rotate-join-secret

# Print a fresh join command (pass --rotate to mint a new join secret at the same time)
docker compose exec relay looper relay join-command --rotate
```

## Optional Static YAML Mode (GitOps / Read-Only)

If you prefer declarative configuration with dynamic `/v1/enroll` disabled:

1. Generate per-slug tokens offline:

   ```bash
   looper relay token-create --slug alice-mac
   ```

2. Create `relay.yaml` based on `relay.example.yaml` and mount it read-only into the `relay` container with `--config /etc/looper-relay/relay.yaml` (removing `--data-dir /data`).
3. Apply edits without downtime by sending `SIGHUP`:

   ```bash
   docker compose kill -s HUP relay
   ```

## Security Properties

- **No plaintext exposure**: Caddy terminates public TLS and injects `X-Forwarded-Proto: https`; `looper relay serve` refuses non-HTTPS requests by default.
- **Operator token boundary preserved**: forwarded requests carry `X-Forwarded-*` headers, so `looper serve` rejects `operator-token` (`NOT_LOCAL`) and only permits paired `looper_dev_` mobile devices or password browser sessions.
- **Certificate-abuse protection**: `/_relay/tls-allow` accepts requests only from internal/loopback peers without proxy headers and approves only `relay.<domain>` plus enabled registered slugs.
- **Resource limits**: enforces per-tunnel stream limits (`64`), request body caps (`32 MiB`, returning `413`), per-stream flow-control windows (`512 KiB`), and immediate `stream_cancel` propagation when a client disconnects from SSE.
