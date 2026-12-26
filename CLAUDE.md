# mcptunnel — Design Context

Reference for AI assistants (and humans) picking this up cold.

---

## What this is

A two-part system that exposes local MCP servers to remote clients (claude.ai, chatgpt) without requiring the user to configure a domain, run a tunnel daemon, or open firewall ports:

- **Worker** (`worker/`) — Cloudflare Worker + Durable Object acting as a persistent relay
- **Daemon** (`daemon/`) — local Python process that connects *out* to the relay and proxies MCP requests to local MCP servers

```
claude.ai
  → POST https://tunnel.kurtharriger.com/{registration_id}/{key_id}/mcp?key=K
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
    { "name": "crm", "type": "stdio", "command": "uv", "args": ["run", "crm"] },
    { "name": "remote", "type": "sse", "url": "https://example.com/sse" }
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
| `auth_key` | In the MCP URL (`?key=K`) | MCP call auth; shared with clients; client-generated |
| `registration_key` | Top-level, local config only; WebSocket upgrade `Authorization: Bearer` header | Daemon ownership auth; never in a URL; client-generated |
| `tunnel.tunnel_auth_key` | WebSocket upgrade `X-Tunnel-Auth-Key` header | Operator-issued key to gate tunnel registration; optional |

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

### Three-layer auth

- **`auth_key`** — validates MCP HTTP requests. In URL as `?key=K`. Shared with clients. Client-generated.
- **`registration_key`** — validates daemon WebSocket connects. Sent as `Authorization: Bearer <RT>` on the WebSocket upgrade — never in a URL. Client-generated.
- **`tunnel_auth_key`** (optional) — operator-controlled shared secret. Set via `wrangler secret put TUNNEL_AUTH_KEY` on the Worker; stored in `tunnel.tunnel_auth_key` in client config. Sent as `X-Tunnel-Auth-Key` header on WebSocket upgrade. Allows a shared-relay operator to restrict who may register tunnels, similar to a Tailscale auth key.

Worker validation stores no raw credentials in the DO:
- Daemon connect: `sha256(Bearer token)[:16] == registration_id` from path; `X-Tunnel-Auth-Key == TUNNEL_AUTH_KEY` (if env var set). Only after these checks, bind the path `key_id` to the authenticated WebSocket attachment.
- MCP/health: `sha256(?key=K)[:16] == key_id` from path **and** the path `key_id` must equal the key ID bound to the active daemon socket. Never use a client-supplied key ID as the sole authorization check. Unbound or disconnected sockets fail closed with HTTP 503.

If the full MCP URL leaks (logs, browser history, screenshot): attacker can call your MCP tools, but **cannot impersonate your daemon** — they have `auth_key` and `key_id`, but not `registration_key` or `tunnel_auth_key`.

### auth_key in URL (not Bearer)

claude.ai and chatgpt do not support `Authorization: Bearer` headers when configuring MCP servers. The auth key must be in the query string. This is a current ecosystem limitation.

The `registration_key` *is* sent as a Bearer token because it goes on the WebSocket upgrade (a server-to-relay connection, not a client-configured URL).

### DO storage: none

The authorized key ID is stored in the WebSocket attachment, which survives hibernation but disappears when the socket closes. There is no Durable Object database state to clean up. Pre-update sockets must reconnect after deployment before requests are accepted.

---

## DO routing

```
Worker: idFromName(registration_id)  →  TunnelSession DO
```

`registration_id = sha256(registration_key)[:16]` is the stable routing ID. The DO validates the client hash and the active socket's bound key ID on every request — no stored raw keys or persistent registration database.

---

## WebSocket protocol (daemon ↔ DO)

```
Daemon WebSocket upgrade:
  Authorization: Bearer <registration_key>   ← never in URL

Daemon → DO on connect:
  { "type": "hello", "version": "0.1.0", "hostname": "...", "servers": ["crm", ...] }
  Informational only — no keys; binding is established in the authenticated upgrade.

DO → Daemon (per MCP request):
  { "requestId": "uuid", "headers": { ... }, "body": "<json string>" }

Daemon → DO (response):
  { "requestId": "uuid", "status": 200, "headers": { ... }, "body": "<json string or SSE text>" }
```

Pending requests live in-memory in the DO. If the DO hibernates mid-request, promises are lost and the caller gets a 504. Acceptable at personal/dev scale.

---

## Commands (current)

| Command | What it does |
|---|---|
| `mcptunnel init` | Interactive setup. Prompts: local or tunnel. Generates keys. |
| `mcptunnel run` | Run whatever is enabled in config (serve, tunnel, or both). |
| `mcptunnel run --serve` | Local HTTP MCP server only. |
| `mcptunnel run --tunnel` | Tunnel relay only. |
| `mcptunnel run --serve --port N --host H` | Override serve bind address. |
| `mcptunnel run --serve` (no config) | Ephemeral session — keys not saved. Mirrors ngrok. |
| `mcptunnel server list` | List configured MCP servers. |
| `mcptunnel server add NAME CMD [ARGS...]` | Add a stdio server (subprocess). |
| `mcptunnel server add --type sse NAME URL` | Add an SSE server. |
| `mcptunnel server add --type streamable_http NAME URL` | Add a streamable HTTP server. |
| `mcptunnel server add --env KEY=VALUE NAME CMD` | Add a stdio server with env vars (repeatable). |
| `mcptunnel server remove NAME` | Remove a server by name. |
| `mcptunnel server env set NAME KEY VALUE` | Set an env var on an existing stdio server. |
| `mcptunnel server env unset NAME KEY` | Remove an env var from a server. |
| `mcptunnel check [--json]` | Validate config, list available tools, exit. |
| `mcptunnel url [--json]` | Print configured MCP URLs. |
| `mcptunnel config set KEY VALUE` | Set a config field. Keys: `auth_key`, `registration_key`, `serve.host`, `serve.port`, `tunnel.relay_url`, `tunnel.tunnel_auth_key`. Creates parent section if needed. |
| `mcptunnel service install` | Write launchd plist and load as a user agent (macOS). |
| `mcptunnel service uninstall` | Unload the service and delete the plist. |
| `mcptunnel service start\|stop` | Start or stop the loaded service. |
| `mcptunnel service status` | Show whether the service is running and its PID. |
| `mcptunnel service reload` | Send SIGHUP — daemon re-reads config without restarting. |
| `mcptunnel service logs [-f]` | Print recent stderr log; `-f` follows like `tail -f`. |

All data output goes to stdout; all prose, warnings, and logs go to stderr. `--json` on `url` and `check` emits structured JSON for agent/script use.

---

## Lessons learned (non-obvious implementation details)

### fastmcp ASGI requires explicit lifespan startup
The ASGI app returned by `mcp.http_app(stateless_http=True)` uses a `StreamableHTTPSessionManager` that needs its `anyio` task group initialised. If you call it via `httpx.ASGITransport` without starting the lifespan first, you get:
```
RuntimeError: Task group is not initialized. Make sure to use run().
```
The daemon manages lifespan via `_start_lifespan(app)` (daemon.py), which runs `app.router.lifespan_context(app)` in a background task and returns `(task, stop_event)`. This allows the lifespan to be started, transferred to a new app instance, and stopped independently of the relay loop or uvicorn — necessary for hot-reload. Uvicorn is given `lifespan="off"` so it doesn't also try to manage lifespan.

### Hot-reload without dropping connections (_AppHolder + _CallCounter)
The naive SIGHUP handler (cancel tasks → rebuild app → restart) causes the tunnel WebSocket to disconnect and reconnect, and any in-flight tool call is cancelled. For a user whose LLM is mid-way through a long operation (install, download, multi-step task), this is disruptive.

The solution is a **blue-green swap** pattern:
1. Build the new app while the old one keeps serving (no gap).
2. Start the new app's lifespan (`_start_lifespan`) so it's ready before any requests reach it.
3. `_AppHolder.swap()` atomically replaces the inner app reference. New requests immediately use the new app. The WebSocket and HTTP port are unaffected.
4. `await old_counter.drain()` — wait for every call that was dispatched to the old app to complete. This is what makes the swap safe for long-running tools.
5. Stop the old app's lifespan. At this point no requests are using it, so the session manager shuts down cleanly.

**Why _CallCounter is needed:** fastmcp's `StreamableHTTPSessionManager` runs each request inside an anyio task group. When the lifespan shuts down, the task group exits and cancels any running tasks. Without draining, a tool call mid-execution would be cancelled the moment we stop the old lifespan — even though it was already handed off to the old app and the new app was taking new requests.

**Why the counter is race-free:** asyncio is single-threaded. There is no await between capturing `self._app`/`self._counter` and calling `counter.inc()` in `_AppHolder.__call__`, so no call can slip through untracked. `_CallCounter.drain()` checks the count and sets up the event without any yield point between them, so no dec() can be missed.

### fastmcp responses are SSE even in stateless mode
`stateless_http=True` does not mean JSON responses. The server still returns `Content-Type: text/event-stream` with `event: message\r\ndata: {...}\r\n\r\n` format. The relay must pass both the body text and the `content-type: text/event-stream` header through unchanged. MCP clients (claude.ai) know how to parse SSE; the relay does not need to.

### Correct fastmcp proxy API (v3.3.1+)
```python
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports.stdio import StdioTransport
from fastmcp.server import create_proxy

transport = StdioTransport(command="uv", args=["run", "crm"], log_file=Path("/dev/null"))
proxy = create_proxy(Client(transport), name="crm")
mcp.mount(proxy, namespace="crm")
# "get_person" tool becomes "crm_get_person"
```
`FastMCP.as_proxy()` + `import_server()` are deprecated in 3.3.1. Use `create_proxy()` + `mount()` instead.
`mcp.mount(proxy, prefix=...)` is also deprecated — use `namespace=` instead.

`log_file=Path("/dev/null")` suppresses stdio subprocess startup noise (stderr). The subprocess's stderr defaults to `sys.stderr`, which causes startup messages from the subprocess to leak into daemon output.

### tools/list is fetched live on every request
`ProxyProvider._list_tools()` always opens a fresh connection to the backend; it never reads from the cache for listing (the cache exists only for tool-execution lookups via `call_tool`). The tool list returned to a client reflects which backends are reachable **at the moment of that request**.

**Why live fetching is preferred over caching at startup:** HTTP/SSE backends (e.g. slapstreams) may not be running when the daemon starts and can come online later. Caching at startup would permanently hide them. With live fetching, they appear as soon as they're up and the client refreshes.

**Operator implication:** Backends that are offline or slow will disappear from the tool list. Each `tools/list` call must wait for every backend to respond before returning, so an unresponsive backend blocks the whole response. Keep backends responsive or accept that their tools will be absent. There is no per-backend timeout yet.

**Claude-specific note:** Claude caches the tool list in its context window and does not re-fetch automatically. The user must explicitly ask Claude to refresh its tools to pick up a backend that has come online. MCP has no namespace-based tool listing and no sub-server delegation — Claude cannot query backends directly.

`_NamedProxyProvider` is a thin subclass of `ProxyProvider` that catches connection errors, logs a warning with the server name, and returns `[]`. Without it, `FastMCP._collect_list_results` still logs a warning but the message identifies the provider object, not the configured server name.

`import_server` is deprecated and hangs forever on servers that don't advertise `resources` capability. Do not use it.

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

### Cloudflare blocks Python's default urllib user-agent
`urllib.request.urlopen` sends `User-Agent: Python-urllib/3.x` by default. Cloudflare's bot protection returns 403 for this on the tunnel relay, even with a valid key — while the same URL works fine from curl or httpx.
**Fix:** wrap the URL in a `Request` object with a custom header:
```python
req = urllib.request.Request(url, headers={"User-Agent": "mcptunnel/0.1.0"})
urllib.request.urlopen(req, timeout=3)
```
This affects any synchronous HTTP call from daemon-side code targeting the relay (e.g. the `service start` health wait loop).

---

## Testing server transports

`daemon/hello_mcp.py` is a minimal FastMCP server with a single `hello(name)` tool. Use it to verify each transport type works end-to-end with mcptunnel.

**stdio** — mcptunnel launches it as a subprocess; no pre-running process needed:
```bash
mcptunnel server add hello python3 /path/to/daemon/hello_mcp.py
mcptunnel check
```

**SSE** — start the server first, then add it and check:
```bash
python3 daemon/hello_mcp.py --transport sse --port 8001 &
mcptunnel server add hello --type sse http://127.0.0.1:8001/sse
mcptunnel check
kill %1
```

**Streamable HTTP**:
```bash
python3 daemon/hello_mcp.py --transport streamable_http --port 8002 &
mcptunnel server add hello --type streamable_http http://127.0.0.1:8002/mcp
mcptunnel check
kill %1
```

`mcptunnel check` calls `tools/list` through the full daemon stack and prints each discovered tool. A working transport shows `hello` in the output.

---

## Known gaps

- `mcptunnel service *` — macOS launchd implemented. systemd (Linux) not yet implemented; use `systemctl` manually with `mcptunnel run` as the foreground command.
- No `config get` command — reading individual values requires reading `~/.mcptunnel/config.json` directly (or `mcptunnel url` for MCP URLs).
