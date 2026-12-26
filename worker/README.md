# mcptunnel — Worker

Cloudflare Worker + Durable Object that acts as the relay between remote MCP clients (claude.ai, chatgpt) and the local daemon.

You only need to deploy this if you want to self-host the relay. If you're using a pre-existing hosted instance (e.g. `wss://tunnel.kurtharriger.com`), skip this and go straight to the [daemon setup](../daemon/).

## Deploy

**Prerequisite:** Open [Workers & Pages](https://dash.cloudflare.com/?to=/:account/workers) in the Cloudflare dashboard at least once to create your `*.workers.dev` subdomain. This is free and requires no domain name.

```bash
npm install
npx wrangler login
npx wrangler deploy
```

After deploy, your relay is live at:

```
https://mcptunnel.<your-subdomain>.workers.dev
```

No domain name required. When running `mcptunnel init`, use this as the relay URL:

```
wss://mcptunnel.<your-subdomain>.workers.dev
```

## Custom domain (optional)

If you want the relay on your own domain, edit `wrangler.toml`, uncomment and update the `routes` line, then redeploy once:

```toml
routes = [{ pattern = "tunnel.yourdomain.com", custom_domain = true }]
```

Cloudflare creates the DNS record automatically — no manual DNS setup required. The custom domain persists in Cloudflare after registration, so you can comment the line back out and future deploys won't affect it.

## Endpoints

| Endpoint | Who uses it |
|---|---|
| `/{registration_id}/{key_id}/mcp?key=K` | MCP clients (claude.ai, chatgpt) |
| `/{registration_id}/{key_id}/connect` | Local daemon (WebSocket) |
| `/{registration_id}/{key_id}/health?key=K` | Monitoring / `mcptunnel_health` tool |

## Auth

No raw credentials are stored in the Worker or Durable Object:

- **`registration_key`**: validated on `/connect` by comparing `sha256(Authorization: Bearer <token>)[:16]` against `registration_id` in the path. After authentication, the daemon's `key_id` is bound to its WebSocket attachment, which survives hibernation.
- **`auth_key`**: validated on `/mcp` and `/health` by requiring `sha256(?key=K)[:16]` to match both the path `key_id` and the authenticated daemon's bound `key_id`.

Both endpoints return `503` if there is no authenticated, bound daemon connection. Existing sockets established before the key-binding update must reconnect after deployment; no URL or key changes are necessary. The binding disappears when the socket closes, so no cleanup is needed.

Run the local authorization regression tests with `npm test`.
