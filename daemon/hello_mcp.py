"""
Minimal MCP server for testing all three mcptunnel transport types.

Usage:
  # stdio (default) — launched as subprocess by mcptunnel
  python hello_mcp.py

  # SSE — mcptunnel server add hello --type sse http://localhost:8001/sse
  python hello_mcp.py --transport sse --port 8001

  # Streamable HTTP — mcptunnel server add hello --type streamable_http http://localhost:8002/mcp
  python hello_mcp.py --transport streamable_http --port 8002
"""

import argparse
import socket
from fastmcp import FastMCP

mcp = FastMCP("hello")


@mcp.tool()
def hello(name: str = "world") -> str:
    """Return a greeting."""
    return f"Hello, {name}! (from {socket.gethostname()})"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hello-world MCP server")
    parser.add_argument("--transport", default="stdio",
                        choices=["stdio", "sse", "streamable_http"],
                        help="Transport to use (default: stdio)")
    parser.add_argument("--port", type=int, default=8000,
                        help="Port for SSE/HTTP transports (default: 8000)")
    args = parser.parse_args()

    # fastmcp uses "streamable-http" (hyphen) internally
    transport = args.transport.replace("_", "-")
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport=transport, port=args.port)
