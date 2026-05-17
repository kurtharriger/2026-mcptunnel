# mcptunnel — Design Context

Reference for AI assistants (and humans) picking this up cold.

---

## What this is

A two-part system that exposes local MCP servers to remote clients (claude.ai, chatgpt) without requiring the user to configure a domain, run a tunnel daemon, or open firewall ports:

- **Worker** (`worker/`) — Cloudflare Worker + Durable Object acting as a persistent relay
- **Daemon** (`daemon/`) — local Python process that connects *out* to the relay and proxies MCP requests to local MCP servers

```
claude.ai
  → POST https://tunnel.kurtharriger.com/{instance_id}/mcp?key=K
      → Cloudflare Worker routes to TunnelSession DO
          ↔ WebSocket (outbound from local machine)
              → local daemon
                  → fastmcp ASGI app
                      → configured MCP server subprocesses
```

The relay pattern means **no open ports, no DNS setup, works through NAT/firewalls**. The local daemon only needs outbound WebSocket access.

---

## Config shape

```json
{
  "auth_key": "abc123...",
  "registration_key": "xyz...",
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

**Key fields:**

| Field | Where it goes | Purpose |
|---|---|---|
| `auth_key` | In the MCP URL (`?key=K`) | MCP call auth; shared with clients |
| `registration_key` | Top-level, local config only; WebSocket upgrade `Authorization: Bearer` header | Daemon ownership auth; never in a URL |

**Derived path segments (both public, neither reveals its secret):**

| Derived value | Formula | URL position |
|---|---|---|
| `registration_id` | `sha256(registration_key)[:16]` | First path segment `/{registration_id}/...` |
| `key_id` | `sha256(auth_key)[:16]` | Second path segment `/{registration_id}/{key_id}/...` |

**Full URL (same structure for both serve and tunnel, just different host):**
```
http://localhost:3222/{registration_id}/{key_id}/mcp?key=<auth_key>
https://tunnel.kurtharriger.com/{registration_id}/{key_id}/mcp?key=<auth_key>
```

`serve` and `tunnel` are **orthogonal and both optional**:
- `serve` only → local HTTP MCP server (Claude Code, Cursor, ngrok/cloudflared, tailscale)
- `tunnel` only → remote relay, no local port
- both → local port + remote relay simultaneously

---

## Auth model

### Two-layer, stateless auth

- **`auth_key`** — validates MCP HTTP requests. In URL as `?key=K`. Shared with clients.
- **`registration_key`** — validates daemon WebSocket connects. Sent as `Authorization: Bearer <RT>` on the WebSocket upgrade — never in a URL.

Worker validation is **fully stateless** — no credentials stored in the DO:
- MCP/health: `sha256(?key=K)[:16] == key_id` from path
- Daemon connect: `sha256(Bearer token)[:16] == registration_id` from path

If the full MCP URL leaks (logs, browser history, screenshot): attacker can call your MCP tools, but **cannot impersonate your daemon** — they have `auth_key` and `key_id`, but not `registration_key`.

### auth_key in URL (not Bearer)

claude.ai and chatgpt do not support `Authorization: Bearer` headers when configuring MCP servers. The auth key must be in the query string. This is a current ecosystem limitation.

The `registration_key` *is* sent as a Bearer token because it goes on the WebSocket upgrade (a server-to-relay connection, not a client-configured URL).

### DO storage: none

Auth is stateless so there's nothing to store or clean up. A cold DO with no active connection is an empty shell. No 30-day alarm needed — if you want to reset a slot, generate new keys.

---

## DO routing

```
Worker: idFromName(registration_id)  →  TunnelSession DO
```

`registration_id = sha256(registration_key)[:16]` is the stable routing ID. The DO validates auth statelessly on every request — no stored key set, no stored RT hash.

---

## WebSocket protocol (daemon ↔ DO)

```
Daemon WebSocket upgrade:
  Authorization: Bearer <registration_key>   ← never in URL

Daemon → DO on connect:
  { "type": "hello", "version": "0.1.0", "hostname": "...", "servers": ["crm", ...] }
  Informational only — no keys; auth is stateless.

DO → Daemon (per MCP request):
  { "requestId": "uuid", "headers": { ... }, "body": "<json string>" }

Daemon → DO (response):
  { "requestId": "uuid", "status": 200, "headers": { ... }, "body": "<json string or SSE text>" }
```

Pending requests live in-memory in the DO. If the DO hibernates mid-request, promises are lost and the caller gets a 504. Acceptable at personal/dev scale.

---

## Commands (target)

| Command | What it does |
|---|---|
| `mcptunnel init` | Interactive setup. Generates key + RT. Optionally configures serve/tunnel. |
| `mcptunnel start` | Runs whatever is enabled in config (serve, tunnel, or both). |
| `mcptunnel serve [PORT]` | Local HTTP MCP server only. |
| `mcptunnel daemon` | Tunnel relay only. |
| `mcptunnel check` | Validate config, list available tools, exit. No server started. |
| `mcptunnel url` | Print configured MCP URLs. |
| `mcptunnel tunnel register` | Add/update tunnel section in existing config. |

`mcptunnel serve` with no config generates an ephemeral key (not persisted, new key on next run). Mirrors ngrok behaviour.

---

## Lessons learned (non-obvious implementation details)

### fastmcp ASGI requires explicit lifespan startup
The ASGI app returned by `mcp.http_app(stateless_http=True)` uses a `StreamableHTTPSessionManager` that needs its `anyio` task group initialised. If you call it via `httpx.ASGITransport` without starting the lifespan first, you get:
```
RuntimeError: Task group is not initialized. Make sure to use run().
```
**Fix:** wrap everything in `async with app.router.lifespan_context(app):` before making any requests. For the daemon, this wraps the entire relay loop so the app stays live for the daemon's lifetime.

### fastmcp responses are SSE even in stateless mode
`stateless_http=True` does not mean JSON responses. The server still returns `Content-Type: text/event-stream` with `event: message\r\ndata: {...}\r\n\r\n` format. The relay must pass both the body text and the `content-type: text/event-stream` header through unchanged. MCP clients (claude.ai) know how to parse SSE; the relay does not need to.

### import_server is async and supports prefix namespacing
```python
await aggregator.import_server(proxy, prefix="crm")
# "get_person" tool becomes "crm_get_person"
```
With a single server, pass `prefix=None` to keep tool names unchanged.

### Correct fastmcp proxy API (v3.2.4)
```python
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports.stdio import StdioTransport

transport = StdioTransport(command="uv", args=["run", "crm"])
proxy = FastMCP.as_proxy(Client(transport), name="crm")
```
Not `create_proxy()` (that's an older pattern that still works but takes a transport directly).

### Cloudflare DO WebSocket hibernation with pending promises
DOs support WebSocket hibernation via `state.acceptWebSocket(ws, ['tag'])` and `state.getWebSockets('tag')`. Pending HTTP→WS request promises (stored as in-memory `Map`) are lost on hibernation. This is acceptable: callers get a 504, retry. Do not attempt to persist pending state in DO storage — the request/response cycle is too short-lived.

### DO migrations must declare sqlite classes
```toml
[[migrations]]
tag = "v1"
new_sqlite_classes = ["TunnelSession"]
```
Using `new_classes` (the older form) may work but `new_sqlite_classes` is required for the SQLite-backed DO storage model. Must be present before first deploy.

### Key-in-URL vs Bearer
Current MCP ecosystem (claude.ai, chatgpt custom GPTs) does not support `Authorization: Bearer` headers when configuring remote MCP servers. The shared key must go in the query string. This is a pragmatic workaround, not a security recommendation. Watch for ecosystem support to improve.

---

## What's implemented vs target

| Feature | Status |
|---|---|
| Worker: WebSocket relay + DO | ✅ |
| Worker: health endpoint | ✅ |
| Worker: stateless auth (hash comparison, no stored credentials) | ✅ |
| Worker: RT via Authorization header (not URL) | ✅ |
| Worker: two-segment path routing (registration_id / key_id) | ✅ |
| Daemon: WebSocket relay loop + reconnect | ✅ |
| Daemon: RT in Authorization: Bearer header | ✅ |
| Daemon: informational-only hello (no keys array) | ✅ |
| Daemon: mcptunnel_health built-in tool | ✅ |
| Daemon: serve command (local HTTP + key auth) | ✅ |
| Daemon: daemon command (tunnel only) | ✅ |
| Daemon: start command (serve + tunnel) | ✅ |
| Daemon: check command | ✅ |
| Config: auth_key at top level | ✅ |
| Config: serve + tunnel sections | ✅ |
| Config: registration_key in tunnel | ✅ |
| Config: registration_id + key_id derived from secrets | ✅ |
| Config: ephemeral key for serve without config | ✅ |
| Daemon: tunnel register command | ❌ (edit config manually for now) |
