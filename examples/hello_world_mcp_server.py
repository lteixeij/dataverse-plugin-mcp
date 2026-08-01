from datetime import datetime

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("hello-world-mcp")


@mcp.tool()
def add(a: float, b: float) -> float:
    """Add two numbers and return the result."""
    return a + b


@mcp.tool()
def current_time() -> str:
    """Return the current date and time in ISO format."""
    return datetime.now().isoformat()


@mcp.tool()
def reverse_text(text: str) -> str:
    """Reverse the character order of a text."""
    return text[::-1]


if __name__ == "__main__":
    mcp.run()
