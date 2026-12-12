"""Real stateless MCP server and an independent SDK tool result for the archive run."""

import asyncio
import socket
import threading
from contextlib import contextmanager


@contextmanager
def endpoint():
    import uvicorn
    from livekit.agents import mcp
    from mcp.server.mcpserver import MCPServer

    app = MCPServer("Travel")
    calls = []

    @app.tool()
    def airport(city: str) -> str:
        """Look up an airport."""
        calls.append(city)
        return {"Paris": "CDG", "London": "LHR"}[city]

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        server = uvicorn.Server(
            uvicorn.Config(
                app.streamable_http_app(json_response=True, stateless_http=True),
                log_level="error",
            )
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()

        async def oracle():
            remote = mcp.MCPServerHTTP(url=url)
            try:
                await remote.initialize()
                (tool,) = await remote.list_tools()
                return await tool(raw_arguments={"city": "Paris"})
            finally:
                await remote.aclose()

        try:
            expected = asyncio.run(oracle())
            assert calls == ["Paris"] and "CDG" in expected
            yield url, calls, expected
        finally:
            server.should_exit = True
            thread.join(10)
