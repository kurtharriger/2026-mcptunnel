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

## Config shape (target — not all implemented yet)

```json
{
  "key": "abc123...",
  "servers": [
    { "name": "crm", "command": "uv", "args": ["run", "crm"] }
  ],
  "serve": {
    "host": "127.0.0.1",
    "port": 3222
  },
  "tunnel": {
    "relay_url": "wss://tunnel.kurtharriger.com",
    "instance_id": "a3f8b2c1...",
    "registration_token": "xyz..."
  }
}
```

**Key fields:**

| Field | Where it goes | Purpose |
|---|---|---|
| `key` | In the MCP URL (`?key=K`) | Routing + MCP call auth; shared with clients |
| `tunnel.registration_token` | Local config only, WebSocket connect handshake | Daemon ownership auth; never in a URL |
| `tunnel.instance_id` | In the URL path (`/{instance_id}/mcp`) | Stable DO routing ID; public, not secret |

`instance_id` is derived: `sha256(registration_token).slice(0, 16)`. It can be computed rather than stored, but storing it makes it visible and avoids recomputing.

`serve` and `tunnel` are **orthogonal and both optional**:
- `serve` only → local HTTP MCP server (Claude Code, Cursor, ngrok/cloudflared, tailscale)
- `tunnel` only → remote relay, no local port
- both → local port + remote relay simultaneously

---

## Auth model

### Two-layer auth (why)

A single key-in-URL model has a slot-theft problem: if the key leaks from a URL (browser history, shared screenshot, claude.ai config) an attacker can impersonate your daemon and intercept claude.ai traffic.

Solution: separate the *routing/call key* (in URL, semi-public) from the *daemon ownership token* (local file only):

- **`key`** — validates MCP HTTP requests. In URL, visible.
- **`registration_token`** — validates daemon WebSocket connects. Never in URL.

DO behavior:
- First daemon connect: store `hash(RT)`. If RT present and matches → accept. If wrong RT → reject.
- MCP requests: validate `key` only. No RT needed.
- Key leaks → attacker can call your tools, but **cannot steal the tunnel slot**.

### Key in URL (not Bearer)

claude.ai and chatgpt do not support `Authorization: Bearer` headers when configuring MCP servers. The key must be in the query string. This is a current ecosystem limitation.

### Multiple keys (deferred)

Structure is designed to support named keys per-client (e.g. `"claude-ai"`, `"chatgpt"`) for independent rotation, but current config only has a single `key`. When multiple keys are needed, the most pragmatic option is running separate daemon instances (separate configs, same or different instance_ids). Keys live at the top level of config, independent of transport — the same key works for both `serve` and `tunnel`.

---

## DO routing

With multiple named keys mapping to one DO, `idFromName(key)` breaks — different keys would route to different DOs. Solution: route by `instance_id` instead.

```
Worker: idFromName(instance_id)  →  TunnelSession DO
```

The DO stores the valid key set (synced from daemon hello message) and validates incoming `?key=K` against that set.

### DO expiry (30-day alarm)

On daemon disconnect → set DO alarm for +30 days.  
On daemon reconnect → cancel alarm.  
On alarm fire → `storage.deleteAll()` — slot is free.

This handles key rotation cleanly: generate new key+RT pair, run `mcptunnel tunnel register`, old DO expires in 30 days. No manual cleanup.

---

## WebSocket protocol (daemon ↔ DO)

```
Daemon → DO on connect:
  { "type": "hello", "version": "0.1.0", "hostname": "...", "servers": ["crm", ...], "keys": [...] }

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
| Worker: instance_id routing (was userId) | ✅ |
| Worker: RT validation for daemon connect | ✅ |
| Worker: key-set auth from hello message | ✅ |
| Worker: 30-day alarm on disconnect | ✅ |
| Daemon: WebSocket relay loop + reconnect | ✅ |
| Daemon: hello message with keys array | ✅ |
| Daemon: mcptunnel_health built-in tool | ✅ |
| Daemon: serve command (local HTTP + key auth) | ✅ |
| Daemon: daemon command (tunnel only) | ✅ |
| Daemon: start command (serve + tunnel) | ✅ |
| Daemon: check command | ✅ |
| Config: key at top level | ✅ |
| Config: serve + tunnel sections | ✅ |
| Config: registration_token in tunnel | ✅ |
| Config: instance_id derived from RT | ✅ |
| Config: ephemeral key for serve without config | ✅ |
| Daemon: tunnel register command | ❌ (edit config manually for now) |
