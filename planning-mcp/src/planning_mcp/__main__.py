"""Start the planning MCP service over streamable HTTP."""

from .server import server


def main() -> None:
    """Serve the planning tools at the Compose MCP endpoint."""
    server.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=8002,
        path="/mcp",
        host_origin_protection=True,
        allowed_hosts=["planning-mcp"],
    )


if __name__ == "__main__":
    main()
