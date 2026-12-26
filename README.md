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
4. Auth binds the daemon's authorized key ID to its authenticated WebSocket; no raw credentials are stored on the relay. Two keys, two roles:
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

**General use** — installs `mcptunnel` as a global command:
```bash
cd daemon
uv tool install .
```

**Developers** — editable install so source changes take effect immediately without reinstalling:
```bash
cd daemon
uv tool install --editable .
```

> **Note:** the PATH available in your current shell is captured at `service install` time and baked into the launchd plist. If you later install tools in new locations (e.g. a new `uv` or `node`), re-run `mcptunnel service install` to update it.

### 3. Configure

```bash
mcptunnel init   # interactive — creates ~/.mcptunnel/config.json
```

Prompts for access mode: local only (localhost) or remote tunnel. Keys are generated automatically.

### 4. Add MCP servers

```bash
mcptunnel server add myserver uv run myserver      # stdio (subprocess)
mcptunnel server add myserver --type sse https://example.com/sse   # SSE
mcptunnel server list
```

If a stdio server needs environment variables (e.g. API keys not available in a launchd service environment):

```bash
mcptunnel server env set myserver API_KEY abc123   # set a variable
mcptunnel server env unset myserver API_KEY        # remove a variable
```

Or pass `--env` when adding the server:

```bash
mcptunnel server add --env API_KEY=abc123 myserver uv run myserver
```

### 5. Run

```bash
mcptunnel run            # run whatever is enabled in config
mcptunnel run --serve    # local HTTP server only
mcptunnel run --tunnel   # tunnel relay only
mcptunnel run --port 3333  # override port
```

The MCP URL is printed to stdout on startup.

### 6. Add to your MCP client

- **claude.ai**: Settings → MCP Servers → Add → paste the tunnel URL
- **Claude Code / Cursor**: add the local URL to `.mcp.json`

---

## Config format

`~/.mcptunnel/config.json`:

```json
{
  "auth_key": "<64-hex>",
  "registration_key": "<64-hex>",
  "servers": [
    { "name": "crm", "command": "uv", "args": ["run", "crm"], "env": { "API_KEY": "abc123" } }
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
| `mcptunnel run` | Run whatever is enabled in config |
| `mcptunnel run --serve` | Local HTTP MCP server only |
| `mcptunnel run --tunnel` | Tunnel relay only |
| `mcptunnel run --port N` | Override local server port |
| `mcptunnel server list` | List configured MCP backends |
| `mcptunnel server add NAME CMD [ARGS...]` | Add a stdio MCP backend |
| `mcptunnel server add --type sse\|streamable_http NAME URL` | Add a remote MCP backend |
| `mcptunnel server add --env KEY=VALUE NAME CMD` | Add a stdio backend with env vars (repeatable) |
| `mcptunnel server remove <name>` | Remove an MCP backend |
| `mcptunnel server env set NAME KEY VALUE` | Set an env var on an existing server |
| `mcptunnel server env unset NAME KEY` | Remove an env var from a server |
| `mcptunnel check [--json]` | Validate config, list available tools, exit |
| `mcptunnel url [--json]` | Print configured MCP URLs |
| `mcptunnel service install` | Install and start as a macOS launchd user agent |
| `mcptunnel service uninstall` | Stop and remove the launchd service |
| `mcptunnel service start` | Start the service (waits until ready) |
| `mcptunnel service stop` | Stop the service |
| `mcptunnel service reload` | Re-read config without restarting (sends SIGHUP) |
| `mcptunnel service status` | Show whether the service is running |
| `mcptunnel service logs [-f]` | Show recent log output; `-f` to follow |

## Running as a background service (macOS)

To have mcptunnel start automatically at login and restart on crash:

```bash
mcptunnel service install   # writes plist, loads service, waits until ready
mcptunnel service status    # running  pid=XXXXX
mcptunnel service logs      # recent output
mcptunnel service logs -f   # follow live output
mcptunnel service stop      # stop without uninstalling
mcptunnel service start     # start again
mcptunnel service reload    # reload config after server add/remove (no restart)
mcptunnel service uninstall # remove completely
```

Logs are written to `~/.mcptunnel/daemon.log` (stdout) and `~/.mcptunnel/daemon.err.log` (stderr). The service uses `KeepAlive: true`, so launchd automatically restarts it if it crashes.

`service start` and `service install` wait for the service to be genuinely ready before returning — they poll the local HTTP endpoint (if serve mode is configured) and the relay health endpoint (if tunnel mode is configured) to confirm connectivity, not just that the process launched.
