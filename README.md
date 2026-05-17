# mcptunnel

Expose local MCP servers to claude.ai (or any MCP client) without configuring a domain, ngrok, or cloudflared. A Cloudflare Worker + Durable Object acts as a persistent relay; a local Python daemon connects out and proxies requests to your local MCP servers.

```
claude.ai
  → POST https://tunnel.kurtharriger.com/{registration_id}/{key_id}/mcp?key=K
      → Cloudflare Worker + Durable Object
          ↔ WebSocket (outbound from local machine)
              → local daemon → local MCP servers
```

## How it works

1. Local daemon connects **out** to the relay via WebSocket — no open ports, works through NAT/firewalls.
2. The relay's Durable Object holds that WebSocket and forwards incoming MCP HTTP requests to it.
3. The daemon processes each request against your local MCP servers and sends the response back.
4. Auth is stateless — no credentials stored on the relay. Two keys, two roles:
   - `auth_key`: in the MCP URL (`?key=K`), shared with clients
   - `registration_key`: WebSocket handshake only (`Authorization: Bearer`), never in a URL

## Repo layout

```
worker/   Cloudflare Worker + Durable Object (TypeScript)
daemon/   Local daemon (Python, installable via uv/pip)
```

---

## Setup

### 1. Deploy the relay (optional)

You can use a pre-existing hosted relay (e.g. `wss://tunnel.kurtharriger.com`) and skip this step entirely. If you want to self-host, see [worker/README.md](worker/README.md) — all you need is a free Cloudflare account, no domain name required.

### 2. Install the daemon

```bash
cd daemon
uv sync          # or: pip install .
```

### 3. Configure

```bash
mcptunnel init   # interactive — creates ~/.mcptunnel/config.json
```

Prompts for whether to enable a local server, a tunnel relay, and your first MCP backend.

### 4. Start

```bash
mcptunnel start       # run whatever is enabled in config (serve + tunnel, or both)
mcptunnel serve       # local HTTP server only
mcptunnel daemon      # tunnel relay only
```

The daemon prints the MCP URL to add to your client.

### 5. Add to your MCP client

- **claude.ai**: Settings → MCP Servers → Add → paste the tunnel URL
- **Claude Code / Cursor**: add the local URL from `mcptunnel serve` to `.mcp.json`

---

## Config format

`~/.mcptunnel/config.json`:

```json
{
  "auth_key": "<64-hex>",
  "registration_key": "<64-hex>",
  "servers": [
    { "name": "crm", "command": "uv", "args": ["run", "crm"] }
  ],
  "serve": {
    "host": "127.0.0.1",
    "port": 3222
  },
  "tunnel": {
    "relay_url": "wss://tunnel.kurtharriger.com"
  }
}
```

`serve` and `tunnel` are both optional and independent:
- `serve` only → local HTTP MCP server (Claude Code, Cursor, or expose via tailscale/ngrok)
- `tunnel` only → remote relay, no local port
- both → local port + remote relay simultaneously

## URL structure

```
http://localhost:3222/{registration_id}/{key_id}/mcp?key=<auth_key>
https://tunnel.kurtharriger.com/{registration_id}/{key_id}/mcp?key=<auth_key>
```

`registration_id = sha256(registration_key)[:16]` and `key_id = sha256(auth_key)[:16]` are public in URLs — neither exposes the underlying secret.

## Commands

| Command | What it does |
|---|---|
| `mcptunnel init` | Interactive setup — generates keys, creates config |
| `mcptunnel start` | Run serve + tunnel (or whichever is configured) |
| `mcptunnel serve [PORT]` | Local HTTP MCP server only |
| `mcptunnel daemon` | Tunnel relay only |
| `mcptunnel check` | Validate config, list available tools, exit |
| `mcptunnel url` | Print configured MCP URLs |
