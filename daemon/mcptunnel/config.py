"""
Config loading for the mcptunnel daemon.

Config file lives at ~/.mcptunnel/config.json (or a path given via --config).
Structure:

    {
      "auth_key": "<64-hex>",           # MCP access key — shared with clients, appears in URLs
      "registration_key": "<64-hex>",   # daemon ownership secret — Bearer token, never in a URL
      "servers": [...],                 # local MCP backends to expose; each entry may include optional "description"
      "serve": {                        # optional — run a local HTTP MCP server
        "host": "127.0.0.1",
        "port": 3222
      },
      "tunnel": {                       # optional — connect to a relay service
        "relay_url": "wss://tunnel.kurtharriger.com",
        "tunnel_auth_key": "<operator-secret>"  # optional — required if Worker has TUNNEL_AUTH_KEY set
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
    Allows the worker to validate ?key=K against the key_id bound to the authenticated daemon.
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
        if "name" not in s:
            raise ValueError(f"Server entry missing 'name': {s}")
        stype = s.get("type", "stdio")
        if stype == "stdio" and "command" not in s:
            raise ValueError(f"stdio server entry missing 'command': {s}")
        if stype in ("sse", "streamable_http") and "url" not in s:
            raise ValueError(f"{stype} server entry missing 'url': {s}")

    return cfg


def save(cfg: dict[str, Any], path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Write config to disk, preserving permissions."""
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(path, 0o600)


def init(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """
    Interactive setup — generates keys, prompts for access mode (local or tunnel).
    Writes config to disk and prints the MCP URL. Returns the written config.
    """
    if path.exists():
        raise FileExistsError(f"Config already exists at {path}")

    import sys
    cfg: dict[str, Any] = {
        "auth_key": secrets.token_hex(32),
        "registration_key": secrets.token_hex(32),
        "servers": [],
    }

    print("Generating keys...", file=sys.stderr)
    print(file=sys.stderr)
    print("Where will you access MCP tools from?", file=sys.stderr)
    print("  [1] This machine only  (Claude Code, Cursor — localhost)", file=sys.stderr)
    print("  [2] Remote clients     (claude.ai, chatgpt — via relay tunnel)", file=sys.stderr)

    choice = input("Choice [1]: ").strip() or "1"
    if choice == "2":
        relay_input = input("  Relay URL [wss://tunnel.kurtharriger.com]: ").strip()
        tunnel_auth_key = input("  Tunnel auth key (leave blank if not required): ").strip()
        cfg["tunnel"] = {"relay_url": relay_input or "wss://tunnel.kurtharriger.com"}
        if tunnel_auth_key:
            cfg["tunnel"]["tunnel_auth_key"] = tunnel_auth_key
    else:
        cfg["serve"] = {"host": "127.0.0.1", "port": 3222}

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(path, 0o600)  # auth_key and registration_key are sensitive

    print(f"\nConfig written to {path}", file=sys.stderr)
    print_urls(cfg)
    print(file=sys.stderr)
    print("Add MCP servers:  mcptunnel server add", file=sys.stderr)
    print("Start:            mcptunnel run", file=sys.stderr)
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
