"""Starting the server over standard input, and the logging both ways of starting it share.

Standard output carries protocol messages and nothing else. The SDK's stdio transport takes a
private copy of the real standard output for the protocol and points file descriptor 1 at standard
error while it runs, so a stray `print` in any library lands in the log, not on the wire. Logs are
written to standard error only.
"""

import logging
import os
import sys

from mcp.server.stdio import stdio_server
from nursing_core.ports import Clock
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_mcp.grants import read_token
from nursing_mcp.server import build_server
from nursing_mcp.toolboxes import ToolboxOpener


def configure_logging() -> None:
    """Standard-library logging to standard error, level from `LOG_LEVEL` (default info)."""
    name = os.environ.get("LOG_LEVEL", "info").upper()
    level = logging.getLevelNamesMapping().get(name, logging.INFO)
    logging.basicConfig(
        stream=sys.stderr,
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


async def serve_stdio(engine: AsyncEngine, clock: Clock) -> None:
    """Serves one client on standard input and output until its input closes."""
    server = build_server(ToolboxOpener(engine, clock), read_token)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
