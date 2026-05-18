"""
mcptunnel CLI entry point.

Commands:
  mcptunnel init        — interactive setup, writes ~/.mcptunnel/config.json
  mcptunnel run         — run whatever is enabled in config (default command)
  mcptunnel run --serve — local HTTP MCP server only (no relay)
  mcptunnel run --tunnel — tunnel relay only (no local server)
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

    run_cmd = sub.add_parser("run", help="Run mcptunnel (default command)")
    run_cmd.add_argument("--serve", dest="serve", action="store_true", default=False,
                         help="Run local HTTP server (overrides config)")
    run_cmd.add_argument("--tunnel", dest="tunnel", action="store_true", default=False,
                         help="Run tunnel relay (overrides config)")
    run_cmd.add_argument("--port", type=int, help="Local server port (default: from config or 3222)")
    run_cmd.add_argument("--host", help="Local server host (default: from config or 127.0.0.1)")

    server_cmd = sub.add_parser("server", help="Manage configured MCP servers")
    server_sub = server_cmd.add_subparsers(dest="server_command")

    server_sub.add_parser("list", help="List configured MCP servers")

    add_cmd = server_sub.add_parser("add", help="Add an MCP server")
    add_cmd.add_argument("name", help="Server name (used as tool prefix when multiple servers)")
    add_cmd.add_argument("--command", dest="exec_command", required=True, help="Command to run the server")
    add_cmd.add_argument("--args", nargs=argparse.REMAINDER, default=[], metavar="ARG",
                         help="Arguments for the command (everything after --args is passed through)")

    rm_cmd = server_sub.add_parser("remove", help="Remove an MCP server by name")
    rm_cmd.add_argument("name", help="Server name to remove")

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

    command = args.command or "run"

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

    # --- server: manage MCP backends ---
    elif command == "server":
        if not args.server_command:
            print("Usage: mcptunnel server {list,add,remove}", file=sys.stderr)
            sys.exit(1)
        cfg = _load_or_exit(args.config)
        if args.server_command == "list":
            servers = cfg.get("servers", [])
            if not servers:
                print("No servers configured.", file=sys.stderr)
            else:
                for s in servers:
                    parts = [s["command"]] + s.get("args", [])
                    print(f"{s['name']}\t{' '.join(parts)}", flush=True)
        elif args.server_command == "add":
            servers = cfg.setdefault("servers", [])
            if any(s["name"] == args.name for s in servers):
                print(f"Server '{args.name}' already exists. Remove it first.", file=sys.stderr)
                sys.exit(1)
            servers.append({"name": args.name, "command": args.exec_command, "args": args.args})
            cfg_mod.save(cfg, args.config)
            print(f"Added server '{args.name}'.", file=sys.stderr)
        elif args.server_command == "remove":
            servers = cfg.get("servers", [])
            before = len(servers)
            cfg["servers"] = [s for s in servers if s["name"] != args.name]
            if len(cfg["servers"]) == before:
                print(f"No server named '{args.name}'.", file=sys.stderr)
                sys.exit(1)
            cfg_mod.save(cfg, args.config)
            print(f"Removed server '{args.name}'.", file=sys.stderr)

    # --- run: serve and/or tunnel ---
    elif command == "run":
        import secrets as _secrets
        flag_serve = args.serve
        flag_tunnel = args.tunnel

        # Load config; allow missing only when --serve is the sole mode requested
        try:
            cfg = cfg_mod.load(args.config)
        except FileNotFoundError:
            if flag_serve and not flag_tunnel:
                cfg = {"auth_key": _secrets.token_hex(32), "registration_key": _secrets.token_hex(32), "servers": []}
                print("No config found — starting ephemeral session (keys will not be saved).", file=sys.stderr)
            else:
                print(f"Config not found at {args.config}\nRun: mcptunnel init", file=sys.stderr)
                sys.exit(1)
        except (ValueError, KeyError) as e:
            print(f"Config error: {e}", file=sys.stderr)
            sys.exit(1)

        # Flags override config; no flags means use whatever config has
        run_serve = flag_serve or (not flag_tunnel and "serve" in cfg)
        run_tunnel = flag_tunnel or (not flag_serve and "tunnel" in cfg)

        if not run_serve and not run_tunnel:
            print("Nothing to run — add a 'serve' or 'tunnel' section to config, or pass --serve/--tunnel.", file=sys.stderr)
            sys.exit(1)

        if run_tunnel and "tunnel" not in cfg:
            print("No 'tunnel' section in config. Run 'mcptunnel init' to configure one.", file=sys.stderr)
            sys.exit(1)

        # Apply port/host overrides and ensure serve section exists
        if run_serve:
            serve_cfg = cfg.setdefault("serve", {"host": "127.0.0.1", "port": 3222})
            if args.host:
                serve_cfg["host"] = args.host
            if args.port:
                serve_cfg["port"] = args.port
            host = serve_cfg.get("host", "127.0.0.1")
            port = serve_cfg.get("port", 3222)
            display = "localhost" if host == "127.0.0.1" else host
            reg_id = cfg_mod.derive_registration_id(cfg["registration_key"])
            key_id = cfg_mod.derive_key_id(cfg["auth_key"])
            local_url = f"http://{display}:{port}/{reg_id}/{key_id}/mcp?key={cfg['auth_key']}"
            print(local_url, flush=True)
            print(f'Add to .mcp.json: {{"type":"http","url":"{local_url}"}}', file=sys.stderr)

        try:
            asyncio.run(_run(cfg, run_serve=run_serve, run_tunnel=run_tunnel))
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

async def _run(cfg: dict, run_serve: bool, run_tunnel: bool) -> None:
    """Run serve and/or tunnel concurrently."""
    tasks = []
    start_time = time.time()
    if run_serve:
        s = cfg["serve"]
        tasks.append(_run_serve(cfg, s.get("host", "127.0.0.1"), s.get("port", 3222), start_time=start_time))
    if run_tunnel:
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
