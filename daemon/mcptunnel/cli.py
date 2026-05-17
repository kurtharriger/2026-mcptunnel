"""
mcptunnel CLI entry point.

Commands:
  mcptunnel init     — interactive setup, writes ~/.mcptunnel/config.json
  mcptunnel daemon   — start the relay daemon (default command)
  mcptunnel url      — print the MCP URL to add to claude.ai
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from . import config as cfg_mod
from . import daemon as daemon_mod


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mcptunnel",
        description="Expose local MCP servers to claude.ai via a tunnel relay.",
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
    sub.add_parser("daemon", help="Start the relay daemon (default)")
    sub.add_parser("url", help="Print the MCP URL to add to claude.ai")

    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # Default command is 'daemon'
    command = args.command or "daemon"

    if command == "init":
        try:
            cfg_mod.init(args.config)
        except FileExistsError as e:
            print(f"Error: {e}\nDelete it or pass --config to use a different path.")
            sys.exit(1)
        except (ValueError, KeyboardInterrupt) as e:
            print(f"\nAborted: {e}")
            sys.exit(1)

    elif command in ("daemon", None):
        try:
            cfg = cfg_mod.load(args.config)
        except FileNotFoundError:
            print(f"Config not found at {args.config}\nRun: mcptunnel init")
            sys.exit(1)
        except (ValueError, KeyError) as e:
            print(f"Config error: {e}")
            sys.exit(1)

        try:
            asyncio.run(daemon_mod.run(cfg))
        except KeyboardInterrupt:
            print("\nStopped.")

    elif command == "url":
        try:
            cfg = cfg_mod.load(args.config)
        except Exception as e:
            print(f"Error loading config: {e}")
            sys.exit(1)

        base = cfg["relay_url"].replace("wss://", "https://").replace("ws://", "http://")
        print(f"{base}/{cfg['user_id']}/mcp?key={cfg['key']}")


if __name__ == "__main__":
    main()
