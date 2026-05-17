# mcptunnel

Expose local MCP servers to claude.ai (or any MCP client) without configuring a domain, ngrok, or cloudflared. A Cloudflare Worker + Durable Object acts as a persistent relay; a local Python daemon connects out and proxies requests to your local MCP servers.

```
claude.ai → https://tunnel.kurtharriger.com/{userId}/mcp?key=K
                        ↓ Cloudflare Worker + Durable Object
            wss://tunnel.kurtharriger.com/{userId}/connect?key=K
                        ↑ outbound WebSocket (local daemon)
            Local MCP servers (personal-search, crm, etc.)
```

## How it works

1. Local daemon connects **out** to the relay via WebSocket — no open ports, works through NAT/firewalls.
2. The relay's Durable Object holds that WebSocket and forwards incoming MCP HTTP requests from claude.ai to it.
3. The daemon processes each request against your local MCP servers and sends the response back.
4. Auth: a random 64-hex-char key in the URL. First daemon connection claims the `{userId}` slot and stores the key; all later connections must supply the same key.

## Repo layout

```
worker/   Cloudflare Worker + Durable Object (TypeScript)
daemon/   Local daemon (Python, installable via pip/uv)
```

---

## Setup

### 1. Deploy the relay (Worker)

```bash
cd worker
npm install
npx wrangler login
npx wrangler deploy
```

Point your custom domain (optional but recommended):
```
# Edit wrangler.toml, uncomment the routes line, then:
npx wrangler deploy
```

### 2. Install the daemon

```bash
cd daemon
uv sync          # or: pip install .
```

### 3. Configure

```bash
mcptunnel init   # interactive — creates ~/.mcptunnel/config.json
```

This generates a random key and walks you through adding your first backend server.

### 4. Start the daemon

```bash
mcptunnel daemon
```

The daemon prints the URL to add to claude.ai, then waits for requests.

### 5. Add to claude.ai

Settings → MCP Servers → Add → paste the URL printed by the daemon.

---

## Config format

`~/.mcptunnel/config.json`:

```json
{
  "relay_url": "wss://tunnel.kurtharriger.com",
  "user_id": "kurtharriger",
  "key": "<64-char hex secret>",
  "servers": [
    { "name": "personal-search", "command": "uvx", "args": ["personal-search-mcp"] },
    { "name": "crm",             "command": "uv",  "args": ["run", "--directory", "/path/to/crm", "crm"] }
  ]
}
```

Multiple servers are merged into one MCP endpoint (tool names must not collide — namespacing is a planned v2 feature).

## Print the MCP URL

```bash
mcptunnel url
```

---

## Roadmap / known gaps

- **SSE streaming**: responses are JSON-only; long-running streaming tool calls aren't supported yet.
- **Tool namespacing**: multiple backends with colliding tool names will shadow each other.
- **Key rotation**: deleting `~/.mcptunnel/config.json` and re-running `init` generates a new key, but the old key stays stored in the DO. A `mcptunnel reset-key` command is planned.
- **Google OAuth**: planned as an alternative to the shared key — useful for multi-user deployments or if you want to charge for the relay service.
