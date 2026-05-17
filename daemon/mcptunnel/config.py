"""
Config loading for the mcptunnel daemon.

Config file lives at ~/.mcptunnel/config.json (or a path given via --config).
A minimal config looks like:

    {
      "relay_url": "wss://tunnel.kurtharriger.com",
      "user_id": "yourname",
      "key": "<random 32-byte hex>",
      "servers": [
        { "name": "personal-search", "command": "uvx", "args": ["personal-search-mcp"] }
      ]
    }

The 'key' is a shared secret used by both the daemon (to authenticate with the relay)
and by claude.ai (appended to the MCP URL as ?key=...).  Generate once, keep private.
"""

import json
import os
import secrets
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".mcptunnel" / "config.json"


def load(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate config from disk."""
    with open(path) as f:
        cfg = json.load(f)

    missing = [k for k in ("relay_url", "user_id", "key") if k not in cfg]
    if missing:
        raise ValueError(f"Config missing required fields: {', '.join(missing)}")

    if not cfg.get("servers"):
        import logging
        logging.getLogger(__name__).warning(
            "No servers configured — only the built-in mcptunnel_health tool will be available"
        )

    for s in cfg.get("servers", []):
        for k in ("name", "command"):
            if k not in s:
                raise ValueError(f"Server entry missing '{k}': {s}")

    return cfg


def init(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """
    Create a starter config file with a freshly generated key.
    Prompts for userId and a single backend command.
    Returns the written config.
    """
    if path.exists():
        raise FileExistsError(f"Config already exists at {path}")

    user_id = input("Choose a user ID (e.g. your GitHub handle): ").strip()
    if not user_id:
        raise ValueError("User ID cannot be empty")

    relay_url = input("Relay URL [wss://tunnel.kurtharriger.com]: ").strip()
    if not relay_url:
        relay_url = "wss://tunnel.kurtharriger.com"

    key = secrets.token_hex(32)

    cfg: dict[str, Any] = {
        "relay_url": relay_url,
        "user_id": user_id,
        "key": key,
        "servers": [],
    }

    print("\nAdd your first MCP server (or press Enter to skip — you can edit the config later).")
    print("Example: command=uvx, args=personal-search-mcp")
    name = input("  Server name (blank to skip): ").strip()
    if name:
        command = input("  Command: ").strip()
        args_raw = input("  Args (space-separated, or blank): ").strip()
        args = args_raw.split() if args_raw else []
        cfg["servers"].append({"name": name, "command": command, "args": args})

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(path, 0o600)  # key is sensitive

    print(f"\nConfig written to {path}")
    print(f"\nAdd this to claude.ai as a remote MCP server:")
    base = relay_url.replace("wss://", "https://").replace("ws://", "http://")
    print(f"  {base}/{user_id}/mcp?key={key}")

    return cfg
