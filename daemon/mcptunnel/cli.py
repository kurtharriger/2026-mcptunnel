"""
mcptunnel CLI entry point.

Commands:
  mcptunnel init        — interactive setup, writes ~/.mcptunnel/config.json
  mcptunnel run         — run whatever is enabled in config (default command)
  mcptunnel run --serve — local HTTP MCP server only (no relay)
  mcptunnel run --tunnel — tunnel relay only (no local server)
  mcptunnel config set KEY VALUE — set a config field (auth_key, serve.port, tunnel.relay_url, …)
  mcptunnel check       — validate config, list available tools, exit
  mcptunnel url         — print configured MCP URLs
  mcptunnel service install|uninstall|start|stop|reload|status|logs  — macOS launchd management
"""

import argparse
import asyncio
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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

    add_cmd = server_sub.add_parser("add", help="Add an MCP server",
                                    usage="mcptunnel server add [--type TYPE] NAME COMMAND-OR-URL [ARGS...]")
    add_cmd.add_argument("--type", dest="server_type", default="stdio",
                         choices=["stdio", "sse", "streamable_http"],
                         help="Transport type (default: stdio)")
    add_cmd.add_argument("name", help="Server name (used as tool prefix when multiple servers)")
    add_cmd.add_argument("exec_command", metavar="COMMAND_OR_URL",
                         help="Command to run (stdio) or URL to connect to (sse/streamable_http)")
    add_cmd.add_argument("args", nargs=argparse.REMAINDER, default=[], metavar="ARG",
                         help="Arguments passed to the command (stdio only)")
    add_cmd.add_argument("--description", default=None, metavar="TEXT",
                         help="Human-readable description of this server (shown in LLM instructions)")
    add_cmd.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                         help="Environment variable for the server subprocess (repeatable)")

    rm_cmd = server_sub.add_parser("remove", help="Remove an MCP server by name")
    rm_cmd.add_argument("name", help="Server name to remove")

    env_cmd = server_sub.add_parser("env", help="Manage per-server environment variables")
    env_sub = env_cmd.add_subparsers(dest="env_command")
    env_set_cmd = env_sub.add_parser("set", help="Set an environment variable for a server")
    env_set_cmd.add_argument("name", help="Server name")
    env_set_cmd.add_argument("key", help="Environment variable name")
    env_set_cmd.add_argument("value", help="Environment variable value")
    env_unset_cmd = env_sub.add_parser("unset", help="Remove an environment variable from a server")
    env_unset_cmd.add_argument("name", help="Server name")
    env_unset_cmd.add_argument("key", help="Environment variable name to remove")

    check_cmd = sub.add_parser("check", help="Validate config and list available tools, then exit")
    check_cmd.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    url_cmd = sub.add_parser("url", help="Print configured MCP URLs")
    url_cmd.add_argument("--json", dest="output_json", action="store_true", help="Output as JSON")

    config_cmd = sub.add_parser("config", help="View or modify config values")
    config_sub = config_cmd.add_subparsers(dest="config_command")
    set_cmd = config_sub.add_parser("set", help="Set a config value",
                                    description="Settable keys: " + ", ".join(sorted(_SETTABLE_FIELDS)))
    set_cmd.add_argument("key", help="Config key (e.g. auth_key, serve.port, tunnel.relay_url)")
    set_cmd.add_argument("value", help="New value")

    svc_cmd = sub.add_parser("service", help="Manage mcptunnel as a macOS launchd service")
    svc_sub = svc_cmd.add_subparsers(dest="service_command")
    svc_sub.add_parser("install", help="Write launchd plist and load the service")
    svc_sub.add_parser("uninstall", help="Unload the service and remove the plist")
    svc_sub.add_parser("start", help="Start the service (must be installed)")
    svc_sub.add_parser("stop", help="Stop the service")
    svc_sub.add_parser("reload", help="Reload config without restarting (sends SIGHUP)")
    svc_sub.add_parser("status", help="Show whether the service is running")
    logs_cmd = svc_sub.add_parser("logs", help="Show recent service log output")
    logs_cmd.add_argument("--follow", "-f", action="store_true", help="Follow log output (like tail -f)")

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
            print("Usage: mcptunnel server {list,add,remove,env}", file=sys.stderr)
            sys.exit(1)
        cfg = _load_or_exit(args.config)
        if args.server_command == "list":
            servers = cfg.get("servers", [])
            if not servers:
                print("No servers configured.", file=sys.stderr)
            else:
                for s in servers:
                    stype = s.get("type", "stdio")
                    if stype == "stdio":
                        endpoint = " ".join([s["command"]] + s.get("args", []))
                    else:
                        endpoint = s.get("url", "")
                    desc = f"\t{s['description']}" if s.get("description") else ""
                    print(f"{s['name']}\t{stype}\t{endpoint}{desc}", flush=True)
        elif args.server_command == "add":
            servers = cfg.setdefault("servers", [])
            if any(s["name"] == args.name for s in servers):
                print(f"Server '{args.name}' already exists. Remove it first.", file=sys.stderr)
                sys.exit(1)
            stype = args.server_type
            if stype == "stdio":
                entry: dict[str, Any] = {"name": args.name, "type": "stdio", "command": args.exec_command, "args": args.args}
            else:
                entry = {"name": args.name, "type": stype, "url": args.exec_command}
            if args.description:
                entry["description"] = args.description
            if args.env:
                env: dict[str, str] = {}
                for kv in args.env:
                    k, _, v = kv.partition("=")
                    env[k] = v
                entry["env"] = env
            servers.append(entry)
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
        elif args.server_command == "env":
            if not getattr(args, "env_command", None):
                print("Usage: mcptunnel server env {set,unset}", file=sys.stderr)
                sys.exit(1)
            servers = cfg.get("servers", [])
            server = next((s for s in servers if s["name"] == args.name), None)
            if server is None:
                print(f"No server named '{args.name}'.", file=sys.stderr)
                sys.exit(1)
            if args.env_command == "set":
                server.setdefault("env", {})[args.key] = args.value
                cfg_mod.save(cfg, args.config)
                print(f"Set {args.key} on server '{args.name}'.", file=sys.stderr)
            elif args.env_command == "unset":
                env_dict = server.get("env", {})
                if args.key not in env_dict:
                    print(f"Key '{args.key}' not set on server '{args.name}'.", file=sys.stderr)
                    sys.exit(1)
                del env_dict[args.key]
                if not env_dict:
                    server.pop("env", None)
                cfg_mod.save(cfg, args.config)
                print(f"Unset {args.key} on server '{args.name}'.", file=sys.stderr)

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
            asyncio.run(_run(cfg, args.config, run_serve=run_serve, run_tunnel=run_tunnel))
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

    # --- config: view/modify config values ---
    elif command == "config":
        if not args.config_command:
            print("Usage: mcptunnel config {set}", file=sys.stderr)
            sys.exit(1)
        if args.config_command == "set":
            cfg = _load_or_exit(args.config)
            if args.key not in _SETTABLE_FIELDS:
                print(f"Unknown config key: {args.key!r}", file=sys.stderr)
                print(f"Settable keys: {', '.join(sorted(_SETTABLE_FIELDS))}", file=sys.stderr)
                sys.exit(1)
            cast = _SETTABLE_FIELDS[args.key]
            try:
                typed_value: Any = cast(args.value)
            except (ValueError, TypeError) as e:
                print(f"Invalid value for {args.key!r}: {e}", file=sys.stderr)
                sys.exit(1)
            if "." in args.key:
                section, field = args.key.split(".", 1)
                cfg.setdefault(section, {})[field] = typed_value
            else:
                cfg[args.key] = typed_value
            cfg_mod.save(cfg, args.config)
            print(f"Set {args.key} = {typed_value!r}", file=sys.stderr)

    # --- service: macOS launchd management ---
    elif command == "service":
        if not args.service_command:
            print("Usage: mcptunnel service {install,uninstall,start,stop,status,logs}", file=sys.stderr)
            sys.exit(1)
        sc = args.service_command
        if sc == "install":
            _svc_install(args.config)
            _svc_wait_ready(args.config)
        elif sc == "uninstall":
            _svc_uninstall()
        elif sc == "start":
            _svc_start()
            _svc_wait_ready(args.config)
        elif sc == "stop":
            _svc_stop()
        elif sc == "reload":
            _svc_reload()
        elif sc == "status":
            _svc_status()
        elif sc == "logs":
            _svc_logs(follow=args.follow)


# ---------- Config set ----------

# Allowed fields for `mcptunnel config set`. Value is the type to coerce to.
# Dot-notation keys create the parent section if it doesn't exist.
_SETTABLE_FIELDS: dict[str, type] = {
    "auth_key": str,
    "registration_key": str,
    "serve.host": str,
    "serve.port": int,
    "tunnel.relay_url": str,
    "tunnel.tunnel_auth_key": str,
}

# ---------- Async runners ----------

async def _run(cfg: dict, cfg_path: Path, run_serve: bool, run_tunnel: bool) -> None:
    """
    Run serve and/or tunnel concurrently. On SIGHUP, hot-reloads the MCP app
    without dropping the HTTP server port or WebSocket tunnel connection.

    Hot-reload sequence (see CLAUDE.md for full rationale):
      1. Build new app while old app keeps serving (no gap)
      2. Start new app's lifespan so it's ready before any requests reach it
      3. _AppHolder.swap() — new requests use new app; WebSocket and port unaffected
      4. old_counter.drain() — wait for pre-swap calls to finish (protects long-running tools)
      5. Stop old lifespan — safe because no requests are in-flight against it

    The serve port and tunnel WebSocket stay alive throughout; clients see no interruption.
    """
    import signal as _signal
    import logging as _logging
    _log = _logging.getLogger(__name__)

    loop = asyncio.get_event_loop()
    reload_event = asyncio.Event()
    if hasattr(_signal, 'SIGHUP'):
        loop.add_signal_handler(_signal.SIGHUP, reload_event.set)

    start_time = time.time()

    # Build initial apps, start their lifespans, and wrap in hot-swap holders.
    serve_holder: daemon_mod._AppHolder | None = None
    serve_lt: asyncio.Task | None = None
    serve_stop: asyncio.Event | None = None
    uvicorn_server = None

    tunnel_holder: daemon_mod._AppHolder | None = None
    tunnel_lt: asyncio.Task | None = None
    tunnel_stop: asyncio.Event | None = None

    if run_serve:
        s = cfg["serve"]
        serve_app = await daemon_mod.build_app(cfg, start_time, add_key_auth=True)
        serve_lt, serve_stop = await daemon_mod._start_lifespan(serve_app)
        serve_holder = daemon_mod._AppHolder(serve_app)
        uvicorn_server, serve_coro = await _prepare_serve(
            cfg, s.get("host", "127.0.0.1"), s.get("port", 3222), start_time,
            app_holder=serve_holder,
        )

    if run_tunnel:
        _log.info("Building MCP app (%d configured server(s))…", len(cfg.get("servers", [])))
        tunnel_app = await daemon_mod.build_app(cfg, start_time)
        tunnel_lt, tunnel_stop = await daemon_mod._start_lifespan(tunnel_app)
        tunnel_holder = daemon_mod._AppHolder(tunnel_app)

    # Start long-lived tasks (not recreated on reload).
    tasks: list[asyncio.Task] = []
    if run_serve:
        tasks.append(asyncio.create_task(serve_coro))
    if run_tunnel:
        tasks.append(asyncio.create_task(daemon_mod.run(cfg, app_holder=tunnel_holder)))

    try:
        while True:
            reload_event.clear()
            wait_reload = asyncio.create_task(reload_event.wait())
            await asyncio.wait([*tasks, wait_reload], return_when=asyncio.FIRST_COMPLETED)
            wait_reload.cancel()

            if not reload_event.is_set():
                break  # A task completed unexpectedly — exit

            _log.info("SIGHUP received — hot-reloading config from %s", cfg_path)
            try:
                new_cfg = cfg_mod.load(cfg_path)
            except Exception as exc:
                _log.warning("Config reload failed: %s — keeping current config", exc)
                continue

            new_start = time.time()
            try:
                if run_serve:
                    new_app = await daemon_mod.build_app(new_cfg, new_start, add_key_auth=True)
                    new_lt, new_stop = await daemon_mod._start_lifespan(new_app)
                    _, old_counter = serve_holder.swap(new_app)
                    await old_counter.drain()  # wait for pre-swap requests to finish
                    serve_stop.set()
                    await serve_lt
                    serve_lt, serve_stop = new_lt, new_stop

                if run_tunnel:
                    new_app = await daemon_mod.build_app(new_cfg, new_start)
                    new_lt, new_stop = await daemon_mod._start_lifespan(new_app)
                    _, old_counter = tunnel_holder.swap(new_app)
                    await old_counter.drain()  # wait for pre-swap requests to finish
                    tunnel_stop.set()
                    await tunnel_lt
                    tunnel_lt, tunnel_stop = new_lt, new_stop

                _log.info("Hot-reload complete — %d server(s) now available.", len(new_cfg.get("servers", [])))
            except Exception as exc:
                _log.error("Hot-reload failed: %s", exc)

    finally:
        if uvicorn_server:
            uvicorn_server.should_exit = True
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if serve_stop:
            serve_stop.set()
            if serve_lt:
                await serve_lt
        if tunnel_stop:
            tunnel_stop.set()
            if tunnel_lt:
                await tunnel_lt


async def _prepare_serve(cfg: dict, host: str, port: int, start_time: float,
                         app_holder: daemon_mod._AppHolder | None = None) -> tuple:
    """
    Build uvicorn server. Returns (server, coroutine) without starting.

    app_holder: if provided, uvicorn uses it with lifespan="off" — the caller manages
    the inner app and its lifespan for hot-reload support. If None, uvicorn manages
    lifespan itself (standalone mode, no hot-reload).
    """
    import uvicorn
    if app_holder is not None:
        # Lifespan managed externally via _start_lifespan; uvicorn just handles HTTP.
        config = uvicorn.Config(app_holder, host=host, port=port, log_level="warning", lifespan="off")
    else:
        app = await daemon_mod.build_app(cfg, start_time, add_key_auth=True)
        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    return server, server.serve()


async def _run_check(cfg: dict, output_json: bool = False) -> None:
    """Query the running service for its tool list via the real HTTP endpoint."""
    import httpx, json as _json
    from .config import build_urls

    urls = build_urls(cfg)
    # Prefer local serve (no network hop); fall back to tunnel
    url = urls.get("local") or urls.get("tunnel")
    if not url:
        print("No serve or tunnel configured — nothing to check.", file=sys.stderr)
        sys.exit(1)

    if not output_json:
        print(f"Querying {url.split('?')[0]}…", file=sys.stderr)

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                url,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={"content-type": "application/json", "accept": "application/json, text/event-stream"},
            )
    except httpx.RequestError as exc:
        print(f"Cannot connect — is mcptunnel running?  (tried {url.split('?')[0]})\n{exc}", file=sys.stderr)
        sys.exit(1)

    if resp.status_code != 200:
        print(f"Unexpected response {resp.status_code} from {url.split('?')[0]}", file=sys.stderr)
        sys.exit(1)

    tools = []
    try:
        for line in resp.text.splitlines():
            if line.startswith("data: "):
                tools = _json.loads(line[6:]).get("result", {}).get("tools", [])
                break
    except (_json.JSONDecodeError, KeyError, TypeError) as exc:
        print(f"Unexpected response format: {exc}\n{resp.text[:200]}", file=sys.stderr)
        sys.exit(1)

    if output_json:
        print(_json.dumps({
            "urls": urls,
            "tools": [{"name": t["name"], "description": t.get("description", "")} for t in tools],
        }), flush=True)
    else:
        print(f"OK — {len(tools)} tool(s) available:", file=sys.stderr)
        for t in tools:
            src = "[built-in]" if t["name"].startswith("mcptunnel") else ""
            print(f"  {t['name']}  {src}", flush=True)
        if not cfg.get("servers"):
            print("No backend servers configured yet.", file=sys.stderr)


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


# ---------- macOS launchd service management ----------

_LAUNCHD_LABEL = "com.mcptunnel.daemon"
_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{_LAUNCHD_LABEL}.plist"
_LOG_OUT = Path.home() / ".mcptunnel" / "daemon.log"
_LOG_ERR = Path.home() / ".mcptunnel" / "daemon.err.log"


def _make_plist(bin_path: str, config_path: Path) -> str:
    import os
    args = [bin_path, "--config", str(config_path.resolve()), "run"]
    args_xml = "\n".join(f"        <string>{a}</string>" for a in args)
    # Capture PATH at install time so launchd can find uv, node, etc.
    # launchd's default PATH is /usr/bin:/bin:/usr/sbin:/sbin — missing ~/.local/bin, homebrew, etc.
    path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{_LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{path}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{_LOG_OUT}</string>
    <key>StandardErrorPath</key>
    <string>{_LOG_ERR}</string>
</dict>
</plist>
"""


def _svc_wait_ready(config_path: Path) -> None:
    """
    Wait for the service to be up. Three phases, each with its own timeout:

    1. Poll launchctl until a PID appears (10s) — catches crash-on-startup.
    2. If serve mode: poll local /health until HTTP 200 (15s).
    3. If tunnel mode: poll relay /health until {"connected": true} (20s) — confirms
       the daemon established its WebSocket to the relay.

    Warns on timeout instead of exiting — the service may be slow to start.
    """
    import json as _json
    import time
    import urllib.request

    # Phase 1: wait for launchd to show a PID
    print("Waiting for process…", file=sys.stderr)
    pid = None
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        r = subprocess.run(["launchctl", "list", _LAUNCHD_LABEL], capture_output=True, text=True)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                line = line.strip()
                if line.startswith('"PID"'):
                    pid = line.split("=", 1)[-1].strip().rstrip(";").strip()
                    break
        if pid:
            break
        time.sleep(0.5)

    if not pid:
        print("Timed out waiting for process to start — check: mcptunnel service logs", file=sys.stderr)
        return
    print(f"Process up (pid={pid}).", file=sys.stderr)

    # Phase 2+: poll health endpoints — each gets its own timeout
    try:
        # Suppress the "no servers" warning — irrelevant during a health wait
        _cfg_logger = logging.getLogger("mcptunnel.config")
        _saved = _cfg_logger.level
        _cfg_logger.setLevel(logging.ERROR)
        try:
            cfg = cfg_mod.load(config_path)
        finally:
            _cfg_logger.setLevel(_saved)
    except Exception:
        return  # can't load config; skip health check

    reg_id = cfg_mod.derive_registration_id(cfg["registration_key"])
    key_id = cfg_mod.derive_key_id(cfg["auth_key"])
    auth_key = cfg["auth_key"]

    # serve: any HTTP 200 means the local server is up (15s)
    # tunnel: HTTP 200 with {"connected": true} means the daemon established the relay WS (20s)
    endpoints: list[tuple[str, str, bool, float]] = []
    if "serve" in cfg:
        s = cfg["serve"]
        host = s.get("host", "127.0.0.1")
        port = s.get("port", 3222)
        endpoints.append(("serve", f"http://{host}:{port}/{reg_id}/{key_id}/health?key={auth_key}", False, 15.0))
    if "tunnel" in cfg:
        http_base = cfg["tunnel"]["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        endpoints.append(("tunnel", f"{http_base}/{reg_id}/{key_id}/health?key={auth_key}", True, 20.0))

    for label, url, need_connected, phase_timeout in endpoints:
        print(f"Waiting for {label} endpoint…", file=sys.stderr)
        deadline = time.monotonic() + phase_timeout
        # Cloudflare blocks Python-urllib's default user-agent; use a custom one.
        req = urllib.request.Request(url, headers={"User-Agent": "mcptunnel/0.1.0"})
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    if resp.status == 200:
                        if not need_connected:
                            print(f"  {label} ready.", file=sys.stderr)
                            break
                        data = _json.loads(resp.read())
                        if data.get("connected"):
                            print(f"  {label} ready (daemon connected).", file=sys.stderr)
                            break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            print(f"Timed out waiting for {label} — check: mcptunnel service logs", file=sys.stderr)


def _svc_install(config_path: Path) -> None:
    if not config_path.exists():
        print(f"Config not found at {config_path} — run: mcptunnel init", file=sys.stderr)
        sys.exit(1)

    bin_path = shutil.which("mcptunnel") or str(Path(sys.argv[0]).resolve())
    plist = _make_plist(bin_path, config_path)

    _PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    _LOG_OUT.parent.mkdir(parents=True, exist_ok=True)

    if _PLIST_PATH.exists():
        # Unload first so we can replace the plist cleanly.
        subprocess.run(["launchctl", "unload", str(_PLIST_PATH)], capture_output=True)

    _PLIST_PATH.write_text(plist)
    result = subprocess.run(["launchctl", "load", str(_PLIST_PATH)], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"launchctl load failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    print(f"Service installed and started.", file=sys.stderr)
    print(f"  plist:  {_PLIST_PATH}", file=sys.stderr)
    print(f"  stdout: {_LOG_OUT}", file=sys.stderr)
    print(f"  stderr: {_LOG_ERR}", file=sys.stderr)
    print(file=sys.stderr)
    print("Caveats:", file=sys.stderr)
    print("  PATH was captured from your current shell at install time.", file=sys.stderr)
    print(f"  If you install new tools (uv, node, etc.) in new locations,", file=sys.stderr)
    print(f"  re-run: mcptunnel service install", file=sys.stderr)


def _svc_uninstall() -> None:
    if not _PLIST_PATH.exists():
        print("Service not installed (plist not found).", file=sys.stderr)
        sys.exit(1)
    subprocess.run(["launchctl", "unload", str(_PLIST_PATH)], capture_output=True)
    _PLIST_PATH.unlink()
    print("Service unloaded and plist removed.", file=sys.stderr)


def _svc_pid() -> int | None:
    """Return the running PID from launchctl, or None if not running."""
    r = subprocess.run(["launchctl", "list", _LAUNCHD_LABEL], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith('"PID"'):
            raw = line.split("=", 1)[-1].strip().rstrip(";").strip()
            try:
                return int(raw)
            except ValueError:
                return None
    return None


def _svc_reload() -> None:
    import os, signal as _signal
    pid = _svc_pid()
    if pid is None:
        print("Service is not running.", file=sys.stderr)
        sys.exit(1)
    os.kill(pid, _signal.SIGHUP)
    print(f"Sent SIGHUP to pid {pid} — config reloading.", file=sys.stderr)


def _svc_start() -> None:
    # Use `launchctl load` rather than `launchctl start`: with KeepAlive: true,
    # `start` just sends SIGTERM and launchd immediately restarts the process.
    # `load` re-registers the job so it actually starts (and will stay running).
    if not _PLIST_PATH.exists():
        print("Service not installed — run: mcptunnel service install", file=sys.stderr)
        sys.exit(1)
    result = subprocess.run(["launchctl", "load", str(_PLIST_PATH)], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"launchctl load failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    print("Service started.", file=sys.stderr)


def _svc_stop() -> None:
    # Use `launchctl unload` rather than `launchctl stop`: with KeepAlive: true,
    # `stop` sends SIGTERM but launchd immediately restarts the process.
    # `unload` removes the job from launchd so it stays stopped.
    if not _PLIST_PATH.exists():
        print("Service not installed — run: mcptunnel service install", file=sys.stderr)
        sys.exit(1)

    # Grab PID before unloading so we can wait for the process to exit.
    pid = _svc_pid()

    result = subprocess.run(["launchctl", "unload", str(_PLIST_PATH)], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"launchctl unload failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    if pid:
        import time, os
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)  # signal 0 = existence check only, no signal delivered; raises ProcessLookupError when gone
            except ProcessLookupError:
                break
            time.sleep(0.2)
        else:
            print(f"Warning: process {pid} still running after 10s.", file=sys.stderr)

    print("Service stopped.", file=sys.stderr)


def _svc_status() -> None:
    if not _PLIST_PATH.exists():
        print("not installed", file=sys.stderr)
        return
    result = subprocess.run(
        ["launchctl", "list", _LAUNCHD_LABEL], capture_output=True, text=True
    )
    if result.returncode != 0:
        print("stopped  (installed but not loaded)", file=sys.stderr)
        return
    pid = _svc_pid()
    if pid:
        print(f"running  pid={pid}", file=sys.stderr)
    else:
        exit_status = None
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith('"LastExitStatus"'):
                exit_status = line.split("=", 1)[-1].strip().rstrip(";").strip()
        status_note = f"  last exit status: {exit_status}" if exit_status else ""
        print(f"stopped{status_note}", file=sys.stderr)


def _svc_logs(follow: bool = False, lines: int = 50) -> None:
    # stderr log has the most useful output (progress, warnings, errors)
    log = _LOG_ERR if _LOG_ERR.exists() else _LOG_OUT
    if not log.exists():
        print(f"No log file found at {_LOG_ERR}", file=sys.stderr)
        print(f"(stdout log would be at {_LOG_OUT})", file=sys.stderr)
        return
    if follow:
        subprocess.run(["tail", "-f", str(log)])
    else:
        subprocess.run(["tail", f"-n{lines}", str(log)])


if __name__ == "__main__":
    main()
