"""Starting the server over standard input, and the logging both ways of starting it share.

What is guaranteed on standard output: protocol messages, one JSON-RPC message per line, and
nothing else. `python -m nursing_mcp stdio` takes the real standard output first thing (see
`nursing_mcp.wire`), before any other import: file descriptor 1 and `sys.stdout` then point at
standard error for the rest of the process, so a `print` in any library, flushed or not, at
start-up or while serving, lands on standard error. Only code that writes to the file `wire.claim`
returns, as the transport does, can reach the client. Logs are written to standard error only.
What is not guaranteed: a library that opens `/dev/stdout` or a duplicate of the original
descriptor 1 itself.
"""

import logging
import os
import sys
from io import TextIOWrapper

import anyio
from mcp.server.stdio import stdio_server
from nursing_core.ports import Clock
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_mcp import wire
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
    server = build_server(ToolboxOpener(engine, clock, pin_first_grant=True), read_token)
    out = anyio.wrap_file(TextIOWrapper(wire.claim(), encoding="utf-8", write_through=True))
    async with stdio_server(stdout=out) as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
