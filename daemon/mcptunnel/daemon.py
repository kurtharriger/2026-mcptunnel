"""
WebSocket relay daemon and ASGI app builder.

Tunnel relay protocol (daemon ↔ Cloudflare DO):
  Daemon → DO on connect:
    {"type":"hello","version":"...","hostname":"...","servers":[...],"keys":["..."]}
    Sent immediately; DO stores key list and uses it to validate MCP requests.

  DO → daemon (per MCP request):
    {"requestId":"uuid","headers":{...},"body":"<json or SSE string>"}

  Daemon → DO (response):
    {"requestId":"uuid","status":200,"headers":{...},"body":"<json or SSE string>"}

_build_app() creates the fastmcp ASGI app used by both serve and tunnel modes.
Key auth middleware (for serve mode) is applied by the caller, not here, so tunnel
mode can use the unwrapped app for unauthenticated internal ASGI calls.

Important: the ASGI app must be used inside app.router.lifespan_context(app) before
any requests are processed — the StreamableHTTPSessionManager task group is only
initialised during lifespan startup.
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
from starlette.requests import Request
from starlette.responses import Response

from .config import derive_instance_id

logger = logging.getLogger(__name__)

_RECONNECT_DELAY_S = 5
_VERSION = "0.1.0"


# ---------- Tunnel relay ----------

async def run(cfg: dict[str, Any]) -> None:
    """
    Connect to the tunnel relay and forward MCP requests indefinitely.
    Reconnects automatically on disconnect.

    Reads cfg["tunnel"] for relay_url and registration_token.
    Reads cfg["key"] as the MCP access key sent in the hello message.
    """
    tunnel = cfg["tunnel"]
    relay_url = tunnel["relay_url"]
    registration_token = tunnel["registration_token"]
    instance_id = derive_instance_id(registration_token)
    key = cfg["key"]
    servers = cfg.get("servers", [])

    logger.info("Building MCP app (%d configured server(s))…", len(servers))
    start_time = time.time()
    # No key auth — requests arrive pre-authenticated by the Cloudflare DO
    app = await _build_app(cfg, start_time)

    ws_url = f"{relay_url}/{instance_id}/connect?rt={registration_token}"
    http_base = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    mcp_url = f"{http_base}/{instance_id}/mcp?key={key}"

    print(f"\nTunnel MCP URL (add to claude.ai → Settings → MCP Servers):\n  {mcp_url}\n")

    # keys list in hello message lets the DO validate incoming ?key= requests
    hello = json.dumps({
        "type": "hello",
        "version": _VERSION,
        "hostname": socket.gethostname(),
        "servers": [s["name"] for s in servers],
        "keys": [key],
    })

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
    """Process one MCP request forwarded from the relay and send the response back."""
    msg: dict[str, Any] = {}
    try:
        msg = json.loads(raw)
        request_id = msg["requestId"]
        body = msg.get("body", "")
        headers = {
            k: v for k, v in msg.get("headers", {}).items()
            if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")
        }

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


# ---------- ASGI app builder ----------

class _KeyAuthMiddleware:
    """
    Minimal ASGI middleware that validates ?key= on all non-OPTIONS HTTP requests.

    Uses raw ASGI (not BaseHTTPMiddleware) to avoid buffering streaming SSE responses.
    Applied only in serve mode — tunnel mode skips this since the DO handles auth.
    """

    def __init__(self, app: Any, key: str) -> None:
        self.app = app
        self.key = key

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("method") != "OPTIONS":
            from urllib.parse import parse_qs
            query = scope.get("query_string", b"").decode()
            provided = parse_qs(query).get("key", [""])[0]
            if provided != self.key:
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain")],
                })
                await send({"type": "http.response.body", "body": b"Unauthorized: invalid or missing key"})
                return
        await self.app(scope, receive, send)


async def build_app(cfg: dict[str, Any], start_time: float, add_key_auth: bool = False) -> Any:
    """
    Create and return the fastmcp ASGI app.

    Always includes the built-in mcptunnel_health tool.
    Imports configured backend servers (prefixed by name when >1 server).

    add_key_auth=True: wraps the app with _KeyAuthMiddleware using cfg["key"].
      Use for serve mode. Do NOT use for tunnel mode — the DO already validated the key.

    Note: in start mode (serve + tunnel simultaneously), call this function twice
    to get separate app instances. Sharing one app instance across both would require
    the tunnel's internal ASGI calls to pass the key, which they don't.
    """
    servers = cfg.get("servers", [])

    # Build health URL for the mcptunnel_health tool
    health_url: str | None = None
    if "tunnel" in cfg:
        t = cfg["tunnel"]
        instance_id = derive_instance_id(t["registration_token"])
        http_base = t["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        health_url = f"{http_base}/{instance_id}/health?key={cfg['key']}"

    mcp = FastMCP("mcptunnel")

    @mcp.tool(name="mcptunnel_health")
    async def health() -> dict[str, Any]:
        """
        Check mcptunnel status: local daemon uptime and configured servers,
        plus relay-side stats (daemon connected, request count) if a tunnel is configured.
        """
        local: dict[str, Any] = {
            "status": "running",
            "uptime_seconds": int(time.time() - start_time),
            "version": _VERSION,
            "hostname": socket.gethostname(),
            "configured_servers": [s["name"] for s in servers],
        }
        relay: dict[str, Any] | None = None
        if health_url:
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    resp = await client.get(health_url)
                relay = resp.json() if resp.status_code == 200 else {"error": resp.text}
            except Exception as exc:
                relay = {"error": str(exc)}

        result: dict[str, Any] = {"daemon": local}
        if relay is not None:
            result["relay"] = relay
        return result

    use_prefix = len(servers) > 1
    for s in servers:
        transport = StdioTransport(command=s["command"], args=s.get("args", []))
        proxy = FastMCP.as_proxy(Client(transport), name=s["name"])
        await mcp.import_server(proxy, prefix=s["name"] if use_prefix else None)

    app = mcp.http_app(stateless_http=True)

    if add_key_auth and cfg.get("key"):
        # Wrap with a raw ASGI middleware layer; the inner app (and its lifespan) is unchanged
        return _WrappedApp(app, _KeyAuthMiddleware(app, cfg["key"]))

    return app


class _WrappedApp:
    """
    Thin wrapper that routes HTTP requests through key-auth middleware while
    preserving access to the inner app's router (for lifespan management).

    app.router.lifespan_context is accessed by the caller to start the lifespan;
    HTTP requests go through the middleware wrapper instead.
    """

    def __init__(self, inner: Any, middleware: Any) -> None:
        self._inner = inner
        self._middleware = middleware
        # Expose router so callers can do: async with app.router.lifespan_context(app)
        self.router = inner.router

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._middleware(scope, receive, send)


# Keep the old name as an alias so existing callers don't break during transition
_build_app = build_app
