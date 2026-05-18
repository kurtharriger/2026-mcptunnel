"""
Config loading for the mcptunnel daemon.

Config file lives at ~/.mcptunnel/config.json (or a path given via --config).
Structure:

    {
      "auth_key": "<64-hex>",           # MCP access key — shared with clients, appears in URLs
      "registration_key": "<64-hex>",   # daemon ownership secret — Bearer token, never in a URL
      "servers": [...],                 # local MCP backends to expose
      "serve": {                        # optional — run a local HTTP MCP server
        "host": "127.0.0.1",
        "port": 3222
      },
      "tunnel": {                       # optional — connect to a relay service
        "relay_url": "wss://tunnel.kurtharriger.com"
      }
    }

Auth model:
  auth_key          — in the MCP URL (?key=...), shared with MCP clients
  registration_key  — WebSocket connect handshake only (Authorization: Bearer), never in URL
  registration_id   — sha256(registration_key)[:16], first URL path segment
  key_id            — sha256(auth_key)[:16],          second URL path segment

Both path segments are public; neither reveals the underlying secret.

URL format (same structure for serve and tunnel, just different host):
  http://localhost:3222/{registration_id}/{key_id}/mcp?key=<auth_key>
  https://tunnel.example.com/{registration_id}/{key_id}/mcp?key=<auth_key>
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


def derive_registration_id(registration_key: str) -> str:
    """
    Derive the public routing ID from the registration key.

    First path segment: /{registration_id}/{key_id}/mcp
    Public in URLs but doesn't expose the registration_key — SHA-256 is one-way.
    """
    return hashlib.sha256(registration_key.encode()).hexdigest()[:16]


def derive_key_id(auth_key: str) -> str:
    """
    Derive the public key identifier from the auth key.

    Second path segment: /{registration_id}/{key_id}/mcp
    Allows the worker to validate ?key=K statelessly (sha256(K)[:16] == key_id)
    without storing any key set.
    """
    return hashlib.sha256(auth_key.encode()).hexdigest()[:16]


def load(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate config from disk. Returns config with serve defaults applied."""
    with open(path) as f:
        cfg = json.load(f)

    for field in ("auth_key", "registration_key"):
        if field not in cfg:
            raise ValueError(f"Config missing required field: {field}")

    if "tunnel" in cfg:
        if "relay_url" not in cfg["tunnel"]:
            raise ValueError("tunnel config missing required field: relay_url")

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


def save(cfg: dict[str, Any], path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Write config to disk, preserving permissions."""
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(path, 0o600)


def init(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """
    Interactive setup — generates auth_key + registration_key, prompts for serve/tunnel config.
    Writes config to disk and prints the resulting URLs. Returns the written config.
    """
    if path.exists():
        raise FileExistsError(f"Config already exists at {path}")

    cfg: dict[str, Any] = {
        "auth_key": secrets.token_hex(32),
        "registration_key": secrets.token_hex(32),
        "servers": [],
    }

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
    os.chmod(path, 0o600)  # auth_key and registration_key are sensitive

    import sys
    print(f"Config written to {path}", file=sys.stderr)
    print_urls(cfg)
    return cfg


def build_urls(cfg: dict[str, Any]) -> dict[str, str]:
    """Return configured MCP URLs as a dict with 'local' and/or 'tunnel' keys."""
    reg_id = derive_registration_id(cfg["registration_key"])
    key_id = derive_key_id(cfg["auth_key"])
    path = f"/{reg_id}/{key_id}/mcp?key={cfg['auth_key']}"
    urls: dict[str, str] = {}
    if "serve" in cfg:
        s = cfg["serve"]
        host = s.get("host", "127.0.0.1")
        display = "localhost" if host == "127.0.0.1" else host
        urls["local"] = f"http://{display}:{s.get('port', 3222)}{path}"
    if "tunnel" in cfg:
        t = cfg["tunnel"]
        http_base = t["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        urls["tunnel"] = f"{http_base}{path}"
    return urls


def print_urls_json(cfg: dict[str, Any]) -> None:
    """Print configured MCP URLs as JSON to stdout."""
    import json, sys
    print(json.dumps(build_urls(cfg)), flush=True)


def print_urls(cfg: dict[str, Any]) -> None:
    """Print configured MCP URLs — one URL per line to stdout, labels to stderr."""
    import sys
    reg_id = derive_registration_id(cfg["registration_key"])
    key_id = derive_key_id(cfg["auth_key"])
    path = f"/{reg_id}/{key_id}/mcp?key={cfg['auth_key']}"

    if "serve" in cfg:
        s = cfg["serve"]
        host = s.get("host", "127.0.0.1")
        port = s.get("port", 3222)
        display = "localhost" if host == "127.0.0.1" else host
        print("Local MCP URL:", file=sys.stderr)
        print(f"http://{display}:{port}{path}", flush=True)

    if "tunnel" in cfg:
        t = cfg["tunnel"]
        http_base = t["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        print("Remote MCP URL:", file=sys.stderr)
        print(f"{http_base}{path}", flush=True)
