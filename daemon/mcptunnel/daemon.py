"""
WebSocket relay daemon.

Connects to the tunnel relay (Cloudflare Worker + Durable Object) and forwards
MCP requests to locally running MCP servers.

Protocol over the relay WebSocket:
  Relay → daemon: {"requestId": "uuid", "headers": {...}, "body": "<json string>"}
  Daemon → relay: {"requestId": "uuid", "status": 200, "headers": {...}, "body": "<json string>"}

The daemon builds a fastmcp aggregating server from all configured backends and
calls it via httpx's ASGITransport — no local port binding required.

Multi-server note: fastmcp's import_server() merges tools without namespacing.
If your servers have colliding tool names, add a TODO to switch to mount() with prefixes.
"""

import asyncio
import contextlib
import json
import logging
from typing import Any

import httpx
import websockets
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports.stdio import StdioTransport

logger = logging.getLogger(__name__)

_RECONNECT_DELAY_S = 5


async def run(cfg: dict[str, Any]) -> None:
    """
    Start the tunnel daemon. Reconnects automatically on disconnect.

    cfg keys used: relay_url, user_id, key, servers
    """
    relay_url = cfg["relay_url"]
    user_id = cfg["user_id"]
    key = cfg["key"]

    logger.info("Building local MCP aggregator from %d server(s)…", len(cfg["servers"]))
    app = await _build_app(cfg["servers"])

    ws_url = f"{relay_url}/{user_id}/connect?key={key}"
    http_url = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    mcp_url = f"{http_url}/{user_id}/mcp?key={key}"

    print(f"\nAdd to claude.ai → Settings → MCP Servers:\n  {mcp_url}\n")

    while True:
        logger.info("Connecting to relay %s …", ws_url)
        try:
            async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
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


async def _build_app(servers: list[dict[str, Any]]) -> Any:
    """
    Create a fastmcp ASGI app aggregating all configured backends.

    Single server: plain proxy (tool names unchanged).
    Multiple servers: each server is imported with its name as a prefix
    (e.g. server "crm" exposes tools as "crm_get_person", etc.).
    """
    if len(servers) == 1:
        s = servers[0]
        transport = StdioTransport(command=s["command"], args=s.get("args", []))
        proxy = FastMCP.as_proxy(Client(transport), name=s["name"])
        return proxy.http_app(stateless_http=True)

    # Multiple backends: aggregate with per-server tool prefixes
    aggregator = FastMCP("mcptunnel")
    for s in servers:
        transport = StdioTransport(command=s["command"], args=s.get("args", []))
        proxy = FastMCP.as_proxy(Client(transport), name=s["name"])
        # prefix= namespaces all tools: "get_person" → "crm_get_person"
        await aggregator.import_server(proxy, prefix=s["name"])

    return aggregator.http_app(stateless_http=True)
