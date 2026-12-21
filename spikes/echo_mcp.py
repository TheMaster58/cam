"""Tiny stdio MCP server for the SDK spike."""

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo")


@mcp.tool()
def echo(text: str) -> str:
    """Echo the text back, prefixed with ECHO:."""
    return f"ECHO:{text}"


@mcp.tool()
def reverse(text: str) -> str:
    """Reverse the text."""
    return text[::-1]


if __name__ == "__main__":
    mcp.run()
