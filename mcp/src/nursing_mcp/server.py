"""The MCP server for one patient's chart: eight read-only tools behind the grant in a token file.

The tools are the registry's, listed unchanged. Every call reads the token again, opens the
toolbox the grant allows and runs the tool through the toolbox's own door, so a new grant takes
effect at once and a revoked one stops the next call. A refusal is an error result in plain words;
nothing from an exception, a database or a token reaches the client.
"""

import logging
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version

import mcp_types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server
from nursing_core.agent.tools import TOOL_SPECS
from nursing_core.ports import Toolbox
from nursing_core.storage.grants import GrantRefused

from nursing_mcp.grants import GrantChanged, TokenFileError

SERVER_NAME = "nursing-ai-chart"

INSTRUCTIONS = (
    "Read-only tools for one patient's chart and the ward glossary. The patient is fixed by the "
    "grant on this computer; no tool takes a patient. Names appear as tokens such as "
    "[PATIENT_1], and the same name has the same token in every answer. A handoff draft is an "
    "unsigned draft written by an AI, not part of the record."
)

NO_GRANT = "There is no grant on this computer; run the grant command."
GRANT_ENDED = "The grant has ended or was revoked; run the grant command again."
GRANT_CHANGED = (
    "This conversation began with another grant; reconnect the server to use the new one."
)
FAILED = "The chart could not be read just now. Nothing was changed."

logger = logging.getLogger(__name__)


def _package_version() -> str:
    try:
        return version("nursing-mcp")
    except PackageNotFoundError:
        return ""


def _error(text: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)], is_error=True
    )


def build_server(
    open_toolbox: Callable[[str], Awaitable[Toolbox]], token: Callable[[], str]
) -> Server:
    """A server whose tools are `TOOL_SPECS`. `token` is called on every tool call."""

    async def on_list_tools(
        ctx: ServerRequestContext, params: mcp_types.PaginatedRequestParams | None
    ) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(
            tools=[
                mcp_types.Tool(
                    name=spec.name.value,
                    description=spec.description,
                    input_schema=spec.input_schema(),
                )
                for spec in TOOL_SPECS.values()
            ]
        )

    async def on_call_tool(
        ctx: ServerRequestContext, params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        try:
            grant_token = token()
        except TokenFileError:
            return _error(NO_GRANT)
        except Exception as exc:
            logger.error("reading the token failed: %s", type(exc).__name__)
            return _error(FAILED)
        try:
            toolbox = await open_toolbox(grant_token)
        except GrantRefused:
            return _error(GRANT_ENDED)
        except GrantChanged:
            return _error(GRANT_CHANGED)
        except Exception as exc:
            logger.error("opening the toolbox failed: %s", type(exc).__name__)
            return _error(FAILED)
        try:
            outcome = await toolbox.call(params.name, params.arguments or {})
        except Exception as exc:
            logger.error("a tool call failed: %s", type(exc).__name__)
            return _error(FAILED)
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=outcome.text)],
            is_error=outcome.error is not None,
        )

    return Server(
        SERVER_NAME,
        version=_package_version(),
        instructions=INSTRUCTIONS,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )
