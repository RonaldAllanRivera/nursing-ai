"""The server on this computer's own address: streamable HTTP, one bearer token per request.

Every request needs `Authorization: Bearer <grant token>`. The token is checked against the grants
table on every request, so a revoked or ended grant gets 401 at once, and the tool call uses that
request's own token, never the token file. The address is fixed at 127.0.0.1; there is no option
to change it.
"""

import logging

import uvicorn
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from nursing_core.ports import Clock
from nursing_core.storage.grants import PgGrantRepository
from pydantic import AnyHttpUrl
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from nursing_mcp.server import build_server
from nursing_mcp.toolboxes import ToolboxOpener

HOST = "127.0.0.1"

logger = logging.getLogger(__name__)


class GrantCheckFailed(Exception):
    """The grant check could not run. It carries no detail: the answer to the client is a bare 503
    and the log holds only the type of what went wrong."""


class _UnavailableAsPlain503:
    """Turns `GrantCheckFailed` into a 503 with no body detail instead of a server error page."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self._app(scope, receive, send)
        except GrantCheckFailed:
            if scope["type"] != "http":
                raise
            await PlainTextResponse("", status_code=503)(scope, receive, send)


class GrantVerifier:
    """The SDK's `TokenVerifier`: a token is good while its grant is live."""

    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._grants = PgGrantRepository(engine, clock)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            grant = await self._grants.find(token)
        except Exception as exc:
            logger.error("checking the grant failed: %s", type(exc).__name__)
            raise GrantCheckFailed from None
        if grant is None:
            return None
        return AccessToken(token=token, client_id=str(grant.id), scopes=[])


def request_token() -> str:
    """The bearer token of the request being answered."""
    access = get_access_token()
    if access is None:
        raise LookupError("this request carries no authenticated token")
    return access.token


def build_app(engine: AsyncEngine, clock: Clock) -> Starlette:
    server = build_server(ToolboxOpener(engine, clock), request_token)
    # The SDK installs its bearer check only when auth settings come with the verifier. This
    # server is its own resource and has no authorization server, so the issuer is a placeholder.
    auth = AuthSettings(issuer_url=AnyHttpUrl(f"http://{HOST}"), resource_server_url=None)
    app = server.streamable_http_app(
        host=HOST, auth=auth, token_verifier=GrantVerifier(engine, clock)
    )
    app.add_middleware(_UnavailableAsPlain503)
    return app


def make_server(engine: AsyncEngine, clock: Clock, port: int) -> uvicorn.Server:
    config = uvicorn.Config(
        build_app(engine, clock), host=HOST, port=port, log_config=None, lifespan="on"
    )
    return uvicorn.Server(config)


async def serve(engine: AsyncEngine, clock: Clock, port: int) -> None:
    logger.info("serving the chart tools at http://%s:%d/mcp", HOST, port)
    await make_server(engine, clock, port).serve()
