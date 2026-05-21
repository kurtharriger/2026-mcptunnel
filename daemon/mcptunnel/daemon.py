"""
WebSocket relay daemon and ASGI app builder.

Tunnel relay protocol (daemon ↔ Cloudflare DO):
  Daemon → DO on connect:
    {"type":"hello","version":"...","hostname":"...","servers":[...]}
    Sent immediately after WebSocket handshake (registration_key sent as Bearer token in upgrade headers).
    Informational only — key auth is stateless (sha256 hash in URL path).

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
from pathlib import Path
from typing import Any

import httpx
import websockets
from fastmcp import FastMCP
from fastmcp.client import Client
from fastmcp.client.transports.stdio import StdioTransport
from fastmcp.client.transports.sse import SSETransport
from fastmcp.client.transports.http import StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyProvider, _create_client_factory
from starlette.requests import Request
from starlette.responses import Response

from .config import derive_registration_id, derive_key_id

logger = logging.getLogger(__name__)

_RECONNECT_DELAY_S = 5
_VERSION = "0.1.0"


# ---------- Hot-swap app holder ----------

class _CallCounter:
    """
    Active-call counter for one app generation. Used by _AppHolder to track
    when all pre-swap calls have finished so the old lifespan can be stopped
    safely without cancelling in-flight requests.

    All inc/dec/drain operations run on the asyncio event loop (single thread),
    so there are no race conditions between the count check and event setup.
    """

    def __init__(self) -> None:
        self._count = 0
        self._event: asyncio.Event | None = None

    def inc(self) -> None:
        self._count += 1

    def dec(self) -> None:
        self._count -= 1
        if self._count == 0 and self._event is not None:
            self._event.set()
            self._event = None

    async def drain(self) -> None:
        """Wait until all tracked calls have completed."""
        if self._count == 0:
            return
        self._event = asyncio.Event()
        await self._event.wait()


class _AppHolder:
    """
    Mutable ASGI app wrapper for hot-swapping the inner app without restarting
    uvicorn or the tunnel WebSocket.

    Each call captures the current inner app and its counter at invocation time,
    so in-flight requests continue with the old app even after swap() is called.
    swap() returns the old counter; await its drain() before stopping the old
    lifespan to ensure no in-flight requests are cancelled mid-execution.
    """

    def __init__(self, app: Any) -> None:
        self._app = app
        self._counter = _CallCounter()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        app = self._app
        counter = self._counter  # capture both at call start; swap() won't affect them
        counter.inc()
        try:
            await app(scope, receive, send)
        finally:
            counter.dec()

    def swap(self, new_app: Any) -> tuple[Any, _CallCounter]:
        """
        Atomically replace inner app. Returns (old_app, old_counter).
        Await old_counter.drain() before stopping the old app's lifespan.
        """
        old_app = self._app
        old_counter = self._counter
        self._app = new_app
        self._counter = _CallCounter()
        return old_app, old_counter


async def _start_lifespan(app: Any) -> tuple[asyncio.Task, asyncio.Event]:
    """
    Start app lifespan in a background task. Returns (task, stop_event).
    The app is ready to serve requests when this coroutine returns.
    Set stop_event to trigger graceful shutdown; await task to wait for it.
    """
    ready: asyncio.Event = asyncio.Event()
    stop: asyncio.Event = asyncio.Event()
    error: list[BaseException] = []

    async def _run() -> None:
        try:
            async with app.router.lifespan_context(app):
                ready.set()
                await stop.wait()
        except BaseException as exc:
            error.append(exc)
            ready.set()

    task = asyncio.create_task(_run())
    await ready.wait()
    if error:
        task.cancel()
        raise error[0]
    return task, stop


# ---------- Tunnel relay ----------

async def run(cfg: dict[str, Any], app_holder: _AppHolder | None = None) -> None:
    """
    Connect to the tunnel relay and forward MCP requests indefinitely.
    Reconnects automatically on disconnect.

    Reads cfg["tunnel"] for relay_url.
    Reads cfg["auth_key"] as the MCP access key (sent in URL, not the hello message).

    app_holder: if provided, the caller manages the app and its lifespan (used for hot-reload
    by _run() in cli.py). If None, this function builds its own app and manages its lifespan.
    """
    tunnel = cfg["tunnel"]
    relay_url = tunnel["relay_url"]
    registration_key = cfg["registration_key"]
    auth_key = cfg["auth_key"]
    servers = cfg.get("servers", [])

    registration_id = derive_registration_id(registration_key)
    key_id = derive_key_id(auth_key)

    ws_url = f"{relay_url}/{registration_id}/{key_id}/connect"
    http_base = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    mcp_url = f"{http_base}/{registration_id}/{key_id}/mcp?key={auth_key}"

    import sys
    print(f"Tunnel MCP URL:", file=sys.stderr)
    print(mcp_url, flush=True)
    print(file=sys.stderr)

    start_time = time.time()
    own_lifecycle = app_holder is None
    if own_lifecycle:
        logger.info("Building MCP app (%d configured server(s))…", len(servers))
        app = await _build_app(cfg, start_time)
        lifespan_task, stop_event = await _start_lifespan(app)
        app_holder = _AppHolder(app)

    # Local-only health data — no relay call, used to respond to health_request from relay.
    async def local_health() -> dict[str, Any]:
        return {
            "status": "running",
            "uptime_seconds": int(time.time() - start_time),
            "version": _VERSION,
            "hostname": socket.gethostname(),
            "configured_servers": [s["name"] for s in servers],
        }

    # Hello carries informational fields only — key auth is stateless (hash in URL path)
    hello = json.dumps({
        "type": "hello",
        "version": _VERSION,
        "hostname": socket.gethostname(),
        "servers": [s["name"] for s in servers],
    })

    # registration_key sent as Bearer token — never appears in the URL
    connect_headers = {"Authorization": f"Bearer {registration_key}"}
    tunnel_auth_key = cfg["tunnel"].get("tunnel_auth_key")
    if tunnel_auth_key:
        connect_headers["X-Tunnel-Auth-Key"] = tunnel_auth_key

    try:
        while True:
            logger.info("Connecting to relay %s …", ws_url)
            try:
                async with websockets.connect(
                    ws_url,
                    additional_headers=connect_headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    await ws.send(hello)
                    logger.info("Connected. Waiting for requests.")
                    async for raw in ws:
                        asyncio.create_task(_handle(ws, app_holder, raw, local_health))
            except websockets.InvalidStatus as exc:
                code = exc.response.status_code
                if code in (401, 403):
                    logger.error(
                        "Tunnel connection rejected (HTTP %d) — auth key required or invalid.\n"
                        "  Set it with: mcptunnel config set tunnel.tunnel_auth_key <key>",
                        code,
                    )
                    return  # permanent failure; retrying won't help
                logger.warning("Relay rejected connection (HTTP %d). Retrying in %ds…", code, _RECONNECT_DELAY_S)
                await asyncio.sleep(_RECONNECT_DELAY_S)
            except Exception as exc:
                logger.warning("Relay disconnected (%s). Retrying in %ds…", exc, _RECONNECT_DELAY_S)
                await asyncio.sleep(_RECONNECT_DELAY_S)
    finally:
        if own_lifecycle:
            stop_event.set()
            await lifespan_task


async def _handle(ws: Any, app: Any, raw: str | bytes, local_health: Any = None) -> None:
    """Process one message from the relay: health_request or MCP request."""
    msg: dict[str, Any] = {}
    try:
        msg = json.loads(raw)

        # Health ping from relay — respond with local daemon data only (no relay call,
        # which would loop back here).
        if msg.get("type") == "health_request":
            data = await local_health() if local_health else {}
            await ws.send(json.dumps({
                "type": "health_response",
                "requestId": msg.get("requestId", ""),
                "data": data,
            }))
            return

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


# ---------- Resilient proxy provider ----------

class _ResilientProxyProvider(ProxyProvider):
    """
    ProxyProvider that serves the stale cached tool list when the backend is
    unreachable, so tools stay visible in listings even if the server is temporarily
    offline. Calls to those tools will still fail until the server is back up.
    """

    def __init__(self, client_factory: Any, server_name: str) -> None:
        super().__init__(client_factory)
        self._server_name = server_name

    async def _list_tools(self) -> Any:
        try:
            return await super()._list_tools()
        except Exception as exc:
            if self._tools_cache is not None:
                logger.warning(
                    "Backend '%s' unreachable (%s) — serving %d cached tool(s)",
                    self._server_name, exc, len(self._tools_cache.items),
                )
                return list(self._tools_cache.items)
            logger.warning("Backend '%s' unreachable (%s) — no tools available yet", self._server_name, exc)
            return []


# ---------- ASGI app builder ----------

class _PathPrefixMiddleware:
    """
    Strip a fixed path prefix from incoming HTTP requests before forwarding to the inner app.
    Requests that don't match the prefix get a 404.

    Used in serve mode so the fastmcp app (which handles /mcp) receives the correct path
    after the public /{registration_id}/{key_id} prefix is stripped.

    Non-HTTP scopes (lifespan, websocket) pass through unchanged.
    """

    def __init__(self, app: Any, prefix: str) -> None:
        self.app = app
        self.prefix = prefix  # e.g. "/abc123def456/789abc012def"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            path: str = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                new_path = path[len(self.prefix):] or "/"
                scope = {**scope, "path": new_path, "raw_path": new_path.encode()}
            else:
                await send({
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-type", b"text/plain")],
                })
                await send({"type": "http.response.body", "body": b"Not found"})
                return
        await self.app(scope, receive, send)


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
        reg_id = derive_registration_id(cfg["registration_key"])
        key_id = derive_key_id(cfg["auth_key"])
        http_base = cfg["tunnel"]["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        health_url = f"{http_base}/{reg_id}/{key_id}/health?key={cfg['auth_key']}"

    hostname = socket.gethostname()
    if servers:
        server_lines = "\n".join(
            f"  - {s['name']}: {s.get('description', '(no description)')}"
            for s in servers
        )
        instructions = f"Tunnel to {hostname}. Available MCP servers:\n{server_lines}"
    else:
        instructions = f"Tunnel to {hostname}. No MCP servers are currently configured."

    mcp = FastMCP("mcptunnel", instructions=instructions)

    async def _health_data() -> dict[str, Any]:
        """Shared logic for both the MCP tool and the REST /health endpoint."""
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

    @mcp.tool(name="mcptunnel_health")
    async def health() -> dict[str, Any]:
        """
        Check mcptunnel status: local daemon uptime and configured servers,
        plus relay-side stats (daemon connected, request count) if a tunnel is configured.
        """
        return await _health_data()

    providers: list[_ResilientProxyProvider] = []
    for s in servers:
        stype = s.get("type", "stdio")
        if stype == "sse":
            transport = SSETransport(s["url"])
        elif stype == "streamable_http":
            transport = StreamableHttpTransport(s["url"])
        else:
            log_path = Path.home() / ".mcptunnel" / f"server_{s['name']}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            transport = StdioTransport(
                command=s["command"],
                args=s.get("args", []),
                cwd=s.get("cwd"),
                log_file=log_path,
            )
        client_factory = _create_client_factory(Client(transport))
        provider = _ResilientProxyProvider(client_factory, s["name"])
        providers.append(provider)
        proxy = FastMCP(name=s["name"])
        proxy.add_provider(provider)
        mcp.mount(proxy, namespace=s["name"])

    # Eagerly seed each provider's tool cache so tools are visible from the first
    # client request. Without this, tools only appear after the first successful
    # tools/list call, meaning they're invisible on the first check after startup.
    # _ResilientProxyProvider._list_tools never raises — offline servers log a warning
    # and leave the cache empty (stale fallback has nothing to serve until they come up).
    for provider in providers:
        tools = await provider._list_tools()
        if tools:
            logger.info("Server '%s': %d tool(s) loaded", provider._server_name, len(tools))

    app = mcp.http_app(stateless_http=True)

    # REST /health endpoint — same data as the mcptunnel_health MCP tool but plain JSON,
    # useful for curl and monitoring. Auth is handled by the outer middleware in serve mode.
    from starlette.responses import JSONResponse as _JSONResponse

    async def health_view(request: Request) -> Response:
        return _JSONResponse(await _health_data())

    app.add_route("/health", health_view)

    # Allow cross-origin requests so tools like MCP Inspector (localhost:6274) can reach
    # a local serve instance (localhost:3222). Also needed for browser-based MCP clients.
    from starlette.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    if add_key_auth and cfg.get("auth_key"):
        # Chain: prefix-strip → key-auth → inner fastmcp app
        # _PathPrefixMiddleware strips /{registration_id}/{key_id} so fastmcp sees /mcp
        # _KeyAuthMiddleware validates ?key=auth_key
        # _WrappedApp exposes inner.router for lifespan management while routing through the chain
        prefix = f"/{derive_registration_id(cfg['registration_key'])}/{derive_key_id(cfg['auth_key'])}"
        outer = _PathPrefixMiddleware(_KeyAuthMiddleware(app, cfg["auth_key"]), prefix)
        return _WrappedApp(app, outer)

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
