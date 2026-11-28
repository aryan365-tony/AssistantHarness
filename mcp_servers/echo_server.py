"""Simple MCP server: echo and add tools."""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("echo_server")

@mcp.tool()
def echo(text: str) -> str:
    """Echo the input text back."""
    return f"Echo: {text}"

@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two numbers and return the sum."""
    return a + b

if __name__ == "__main__":
    mcp.run(transport="stdio")
