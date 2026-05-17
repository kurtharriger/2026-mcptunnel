"""
WebSocket relay daemon.

Connects to the tunnel relay (Cloudflare Worker + Durable Object) and forwards
MCP requests to locally running MCP servers.

Protocol over the relay WebSocket:
  Daemon → relay: {"type":"hello","version":"...","hostname":"...","servers":[...]}
    Sent immediately on connect so the relay can report daemon info via /health.

  Relay → daemon: {"requestId": "uuid", "headers": {...}, "body": "<json string>"}
  Daemon → relay: {"requestId": "uuid", "status": 200, "headers": {...}, "body": "<json string>"}

The daemon builds a fastmcp server from configured backends plus a built-in
mcptunnel_health tool, then calls it via httpx ASGITransport — no port binding needed.

servers config can be empty; you still get the mcptunnel_health tool to verify the tunnel.
"""

import asyncio
import contextlib
import json
import logging
import socket
import time
from typing import Any

import httpx
import websockets
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports.stdio import StdioTransport

logger = logging.getLogger(__name__)

_RECONNECT_DELAY_S = 5
_VERSION = "0.1.0"


async def run(cfg: dict[str, Any]) -> None:
    """
    Start the tunnel daemon. Reconnects automatically on disconnect.

    cfg keys used: relay_url, user_id, key, servers
    """
    relay_url = cfg["relay_url"]
    user_id = cfg["user_id"]
    key = cfg["key"]
    servers = cfg.get("servers", [])

    logger.info("Building MCP app (%d configured server(s) + built-in health tool)…", len(servers))
    start_time = time.time()
    app = await _build_app(cfg, start_time)

    ws_url = f"{relay_url}/{user_id}/connect?key={key}"
    http_base = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    mcp_url = f"{http_base}/{user_id}/mcp?key={key}"

    print(f"\nAdd to claude.ai → Settings → MCP Servers:\n  {mcp_url}\n")

    hello = json.dumps({
        "type": "hello",
        "version": _VERSION,
        "hostname": socket.gethostname(),
        "servers": [s["name"] for s in servers],
    })

    # The fastmcp ASGI app requires its lifespan to be active before handling
    # requests — it initialises the StreamableHTTPSessionManager task group on
    # startup.  We wrap the entire relay loop inside that context so the app
    # stays live for the daemon's lifetime.
    async with app.router.lifespan_context(app):
        while True:
            logger.info("Connecting to relay %s …", ws_url)
            try:
                async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
                    await ws.send(hello)
                    logger.info("Connected. Waiting for requests.")
                    async for raw in ws:
                        asyncio.create_task(_handle(ws, app, raw))
            except Exception as exc:
                logger.warning("Relay disconnected (%s). Retrying in %ds…", exc, _RECONNECT_DELAY_S)
                await asyncio.sleep(_RECONNECT_DELAY_S)


async def _handle(ws: Any, app: Any, raw: str | bytes) -> None:
    """Process one MCP request and send the response back to the relay."""
    msg: dict[str, Any] = {}
    try:
        msg = json.loads(raw)
        request_id = msg["requestId"]
        body = msg.get("body", "")
        headers = {
            k: v for k, v in msg.get("headers", {}).items()
            # Strip hop-by-hop headers; httpx/ASGI will set content-length
            if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")
        }

        # Call the local fastmcp ASGI app directly — no port binding needed
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            resp = await client.post("/mcp", content=body, headers=headers)

        await ws.send(json.dumps({
            "requestId": request_id,
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "body": resp.text,
        }))

    except Exception:
        logger.exception("Error handling requestId=%s", msg.get("requestId"))
        with contextlib.suppress(Exception):
            await ws.send(json.dumps({
                "requestId": msg.get("requestId", ""),
                "status": 500,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({
                    "jsonrpc": "2.0",
                    "error": {"code": -32000, "message": "Daemon internal error"},
                    "id": None,
                }),
            }))


async def _build_app(cfg: dict[str, Any], start_time: float) -> Any:
    """
    Create a fastmcp ASGI app with:
      - mcptunnel_health: built-in tool, always present, queries relay /health endpoint
      - one tool set per configured backend (prefixed by server name if >1 server)

    Works with zero configured servers — useful for verifying the tunnel before
    wiring up real MCP backends.
    """
    servers = cfg.get("servers", [])
    http_base = cfg["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
    health_url = f"{http_base}/{cfg['user_id']}/health?key={cfg['key']}"

    mcp = FastMCP("mcptunnel")

    @mcp.tool(name="mcptunnel_health")
    async def health() -> dict[str, Any]:
        """
        Check mcptunnel status: daemon uptime + configured servers (local view),
        plus relay-side stats fetched from the tunnel relay.
        """
        local: dict[str, Any] = {
            "status": "running",
            "uptime_seconds": int(time.time() - start_time),
            "version": _VERSION,
            "hostname": socket.gethostname(),
            "configured_servers": [s["name"] for s in servers],
        }
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(health_url)
            relay = resp.json() if resp.status_code == 200 else {"error": resp.text}
        except Exception as exc:
            relay = {"error": str(exc)}

        return {"daemon": local, "relay": relay}

    # Import configured backend servers
    use_prefix = len(servers) > 1
    for s in servers:
        transport = StdioTransport(command=s["command"], args=s.get("args", []))
        proxy = FastMCP.as_proxy(Client(transport), name=s["name"])
        # With >1 server, prefix tools to avoid collisions: "get_person" → "crm_get_person"
        await mcp.import_server(proxy, prefix=s["name"] if use_prefix else None)

    return mcp.http_app(stateless_http=True)
