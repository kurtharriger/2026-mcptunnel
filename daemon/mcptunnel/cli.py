"""
mcptunnel CLI entry point.

Commands:
  mcptunnel init        — interactive setup, writes ~/.mcptunnel/config.json
  mcptunnel start       — run everything enabled in config (default command)
  mcptunnel serve       — local HTTP MCP server only (no relay)
  mcptunnel tunnel      — tunnel relay only (no local server)
  mcptunnel check       — validate config, list available tools, exit
  mcptunnel url         — print configured MCP URLs
"""

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from . import config as cfg_mod
from . import daemon as daemon_mod


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mcptunnel",
        description="Expose local MCP servers to remote AI clients.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=cfg_mod.DEFAULT_CONFIG_PATH,
        help="Path to config file (default: ~/.mcptunnel/config.json)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("init", help="Interactive setup — create config file")
    sub.add_parser("start", help="Run everything enabled in config (default)")

    serve_cmd = sub.add_parser("serve", help="Local HTTP MCP server only — no relay needed")
    serve_cmd.add_argument("port", nargs="?", type=int, help="Port override (default: from config or 3222)")
    serve_cmd.add_argument("--host", help="Host override (default: from config or 127.0.0.1)")

    sub.add_parser("tunnel", help="Tunnel relay only — connects to relay service")
    check_cmd = sub.add_parser("check", help="Validate config and list available tools, then exit")
    check_cmd.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    url_cmd = sub.add_parser("url", help="Print configured MCP URLs")
    url_cmd.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    command = args.command or "start"

    # --- init ---
    if command == "init":
        try:
            cfg_mod.init(args.config)
        except FileExistsError as e:
            print(f"Error: {e}\nDelete it or pass --config to use a different path.", file=sys.stderr)
            sys.exit(1)
        except (ValueError, KeyboardInterrupt) as e:
            print(f"\nAborted: {e}", file=sys.stderr)
            sys.exit(1)

    # --- start: run serve + tunnel based on config ---
    elif command == "start":
        cfg = _load_or_exit(args.config)
        has_serve = "serve" in cfg
        has_tunnel = "tunnel" in cfg
        if not has_serve and not has_tunnel:
            print("Nothing to start — add a 'serve' and/or 'tunnel' section to config.", file=sys.stderr)
            print(f"Edit {args.config} or run: mcptunnel init", file=sys.stderr)
            sys.exit(1)
        try:
            asyncio.run(_run_start(cfg))
        except KeyboardInterrupt:
            print("\nStopped.", file=sys.stderr)

    # --- serve: local HTTP only ---
    elif command == "serve":
        import secrets as _secrets
        try:
            cfg = cfg_mod.load(args.config)
        except FileNotFoundError:
            cfg = {"auth_key": _secrets.token_hex(32), "registration_key": _secrets.token_hex(32), "servers": []}
            print("\nNo config found — starting ephemeral session (keys will not be saved).", file=sys.stderr)
        except (ValueError, KeyError) as e:
            print(f"Config error: {e}", file=sys.stderr)
            print(f"Fix {args.config} or delete it to start an ephemeral session.", file=sys.stderr)
            sys.exit(1)
        serve_cfg = cfg.get("serve", {})
        host = getattr(args, "host", None) or serve_cfg.get("host", "127.0.0.1")
        port = getattr(args, "port", None) or serve_cfg.get("port", 3222)
        display = "localhost" if host == "127.0.0.1" else host
        from .config import derive_registration_id, derive_key_id
        reg_id = derive_registration_id(cfg["registration_key"])
        key_id = derive_key_id(cfg["auth_key"])
        mcp_url = f"http://{display}:{port}/{reg_id}/{key_id}/mcp?key={cfg['auth_key']}"
        print(mcp_url, flush=True)
        print(f'Add to .mcp.json: {{"type":"http","url":"{mcp_url}"}}\n', file=sys.stderr)
        try:
            asyncio.run(_run_serve(cfg, host, port))
        except KeyboardInterrupt:
            print("\nStopped.", file=sys.stderr)

    # --- tunnel: relay only ---
    elif command == "tunnel":
        cfg = _load_or_exit(args.config)
        if "tunnel" not in cfg:
            print("No 'tunnel' section in config. Run 'mcptunnel init' to configure one.", file=sys.stderr)
            sys.exit(1)
        try:
            asyncio.run(daemon_mod.run(cfg))
        except KeyboardInterrupt:
            print("\nStopped.", file=sys.stderr)

    # --- check: validate config and list tools ---
    elif command == "check":
        cfg = _load_or_exit(args.config)
        try:
            asyncio.run(_run_check(cfg, args.output_json))
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)

    # --- url: print configured URLs ---
    elif command == "url":
        cfg = _load_or_exit(args.config)
        if args.output_json:
            cfg_mod.print_urls_json(cfg)
        else:
            cfg_mod.print_urls(cfg)


# ---------- Async runners ----------

async def _run_start(cfg: dict) -> None:
    """Run serve and/or daemon concurrently based on config."""
    tasks = []
    start_time = time.time()

    if "serve" in cfg:
        s = cfg["serve"]
        tasks.append(_run_serve(cfg, s.get("host", "127.0.0.1"), s.get("port", 3222), start_time=start_time))

    if "tunnel" in cfg:
        tasks.append(daemon_mod.run(cfg))

    await asyncio.gather(*tasks)


async def _run_serve(cfg: dict, host: str, port: int, start_time: float | None = None) -> None:
    """Start the local HTTP MCP server with key auth."""
    import uvicorn
    if start_time is None:
        start_time = time.time()
    # add_key_auth=True so requests need ?key=... — important for network/tailscale exposure
    app = await daemon_mod.build_app(cfg, start_time, add_key_auth=True)
    # Let uvicorn manage the lifespan — do NOT call lifespan_context manually here.
    # The lifespan scope flows: uvicorn → _WrappedApp → _KeyAuthMiddleware → inner fastmcp app.
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    await server.serve()


async def _run_check(cfg: dict, output_json: bool = False) -> None:
    """Build the app, list available tools, and exit."""
    import httpx, json as _json

    from .config import derive_registration_id, derive_key_id, build_urls
    reg_id = derive_registration_id(cfg["registration_key"])
    key_id = derive_key_id(cfg["auth_key"])
    path = f"/{reg_id}/{key_id}/mcp?key={cfg['auth_key']}"

    if not output_json:
        print("Checking mcptunnel config…", file=sys.stderr)
        if "serve" in cfg:
            s = cfg["serve"]
            host = s.get("host", "127.0.0.1")
            display = "localhost" if host == "127.0.0.1" else host
            print(f"  serve:  http://{display}:{s.get('port', 3222)}{path}", file=sys.stderr)
        if "tunnel" in cfg:
            base = cfg["tunnel"]["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
            print(f"  tunnel: {base}{path}", file=sys.stderr)
        print("Starting MCP app…", file=sys.stderr)

    app = await daemon_mod.build_app(cfg, time.time())

    async with app.router.lifespan_context(app):
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers=headers,
            )

    # Parse SSE response
    tools = []
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            result = _json.loads(line[6:]).get("result", {})
            tools = result.get("tools", [])
            break

    if output_json:
        import json as _json2
        print(_json2.dumps({
            "valid": True,
            "urls": build_urls(cfg),
            "tools": [{"name": t["name"], "description": t.get("description", "")} for t in tools],
        }), flush=True)
    else:
        print(f"OK — {len(tools)} tool(s) available:", file=sys.stderr)
        for t in tools:
            src = "[built-in]" if t["name"].startswith("mcptunnel") else ""
            print(f"  {t['name']}  {src}", flush=True)
        if not cfg.get("servers"):
            print("No backend servers configured yet.", file=sys.stderr)
        print("Config looks good.", file=sys.stderr)


# ---------- Helpers ----------

def _load_or_exit(path: Path, allow_missing: bool = False) -> dict | None:
    try:
        return cfg_mod.load(path)
    except FileNotFoundError:
        if allow_missing:
            return None
        print(f"Config not found at {path}\nRun: mcptunnel init", file=sys.stderr)
        sys.exit(1)
    except (ValueError, KeyError) as e:
        print(f"Config error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
