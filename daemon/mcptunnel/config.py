"""
Config loading for the mcptunnel daemon.

Config file lives at ~/.mcptunnel/config.json (or a path given via --config).
Structure:

    {
      "key": "<64-hex>",          # MCP access key — shared with clients, appears in URLs
      "servers": [...],           # local MCP backends to expose
      "serve": {                  # optional — run a local HTTP MCP server
        "host": "127.0.0.1",
        "port": 3222
      },
      "tunnel": {                 # optional — connect to a relay service
        "relay_url": "wss://tunnel.kurtharriger.com",
        "registration_token": "<64-hex>"  # daemon ownership secret — never in a URL
      }
    }

Auth split:
  key                  — in the MCP URL (?key=...), shared with clients
  registration_token   — WebSocket connect handshake only, never in URL
  instance_id          — derived from registration_token, appears in URL path, not secret
"""

import hashlib
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".mcptunnel" / "config.json"


def derive_instance_id(registration_token: str) -> str:
    """
    Derive the stable public DO routing ID from the registration token.

    This is the path segment in the relay URL (/{instance_id}/mcp).
    It is public (appears in URLs) but doesn't expose the token — knowing
    the hash gives no advantage to an attacker who lacks the full token.
    """
    return hashlib.sha256(registration_token.encode()).hexdigest()[:16]


def load(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate config from disk. Returns config with serve defaults applied."""
    with open(path) as f:
        cfg = json.load(f)

    if "key" not in cfg:
        raise ValueError("Config missing required field: key")

    if "tunnel" in cfg:
        t = cfg["tunnel"]
        missing = [k for k in ("relay_url", "registration_token") if k not in t]
        if missing:
            raise ValueError(f"tunnel config missing required fields: {', '.join(missing)}")

    if "serve" in cfg:
        cfg["serve"].setdefault("host", "127.0.0.1")
        cfg["serve"].setdefault("port", 3222)

    if not cfg.get("servers"):
        logger.warning(
            "No servers configured — only the built-in mcptunnel_health tool will be available"
        )

    for s in cfg.get("servers", []):
        for k in ("name", "command"):
            if k not in s:
                raise ValueError(f"Server entry missing '{k}': {s}")

    return cfg


def init(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """
    Interactive setup — generates key + registration_token, prompts for serve/tunnel config.
    Writes config to disk and prints the resulting URLs. Returns the written config.
    """
    if path.exists():
        raise FileExistsError(f"Config already exists at {path}")

    key = secrets.token_hex(32)
    cfg: dict[str, Any] = {"key": key, "servers": []}

    # --- Serve ---
    print("\nLocal HTTP server (Claude Code, Cursor, Codex on this machine or LAN/tailscale):")
    if input("  Enable local server? [Y/n]: ").strip().lower() != "n":
        host_input = input("  Host [127.0.0.1 = localhost only, 0.0.0.0 = all interfaces]: ").strip()
        port_input = input("  Port [3222]: ").strip()
        cfg["serve"] = {
            "host": host_input or "127.0.0.1",
            "port": int(port_input) if port_input.isdigit() else 3222,
        }

    # --- Tunnel ---
    print("\nTunnel relay (remote access via claude.ai / chatgpt without opening ports):")
    if input("  Register with a relay? [Y/n]: ").strip().lower() != "n":
        relay_url_input = input("  Relay URL [wss://tunnel.kurtharriger.com]: ").strip()
        cfg["tunnel"] = {
            "relay_url": relay_url_input or "wss://tunnel.kurtharriger.com",
            "registration_token": secrets.token_hex(32),
        }

    # --- Servers ---
    print("\nAdd your first MCP server (blank to skip — edit config later):")
    name = input("  Server name: ").strip()
    if name:
        command = input("  Command: ").strip()
        args_raw = input("  Args (space-separated, or blank): ").strip()
        cfg["servers"].append({
            "name": name,
            "command": command,
            "args": args_raw.split() if args_raw else [],
        })

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(path, 0o600)  # key and registration_token are sensitive

    print(f"\nConfig written to {path}")
    print_urls(cfg)
    return cfg


def print_urls(cfg: dict[str, Any]) -> None:
    """Print all configured MCP URLs."""
    if "serve" in cfg:
        s = cfg["serve"]
        host = s.get("host", "127.0.0.1")
        port = s.get("port", 3222)
        display = "localhost" if host == "127.0.0.1" else host
        print(f"\nLocal MCP URL (Claude Code / Cursor / Codex):")
        print(f"  http://{display}:{port}/mcp?key={cfg['key']}")

    if "tunnel" in cfg:
        t = cfg["tunnel"]
        instance_id = derive_instance_id(t["registration_token"])
        http_base = t["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        print(f"\nRemote MCP URL (claude.ai / chatgpt):")
        print(f"  {http_base}/{instance_id}/mcp?key={cfg['key']}")
