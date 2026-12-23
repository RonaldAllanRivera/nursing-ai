"""`python -m nursing_mcp`: make, list and end grants, or serve the chart tools over standard input
or on this computer's own address. Every refusal is one line and exit 2."""

import os
import sys

from nursing_mcp import wire

if __name__ == "__main__" and sys.argv[1:2] == ["stdio"]:
    wire.claim()  # before the other imports: the protocol owns standard output from here on

import argparse
import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, NoReturn, TextIO
from uuid import UUID

from nursing_core.clock import SystemClock
from nursing_core.db import create_engine
from nursing_core.domain.errors import DomainError
from nursing_core.ports import Clock
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

if TYPE_CHECKING:
    from _typeshed import SupportsWrite

from nursing_mcp.grants import (
    DEFAULT_HOURS,
    TokenFileError,
    grant_command,
    grants_command,
    revoke_command,
)
from nursing_mcp.run import configure_logging, serve_stdio

REFUSED = 2
DEFAULT_PORT = 8765


class _Refusal(Exception):
    """A bad command line: one plain line, exit 2."""


class _Done(Exception):
    """`--help` was shown: stop with this exit code."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _Parser(argparse.ArgumentParser):
    def __init__(self, out: TextIO, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._out = out

    def error(self, message: str) -> NoReturn:
        raise _Refusal(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        raise _Done(status)

    def _print_message(self, message: str, file: "SupportsWrite[str] | None" = None) -> None:
        if message:
            self._out.write(message)  # --help goes to the given output, never the real one


def _parser(out: TextIO) -> argparse.ArgumentParser:
    class _Sub(_Parser):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(out, **kwargs)

    parser = _Parser(out, prog="python -m nursing_mcp")
    commands: Any = parser.add_subparsers(dest="command", required=True, parser_class=_Sub)
    grant = commands.add_parser("grant", help="let one person read one patient's chart")
    grant.add_argument("--as", dest="who", required=True, help="an email or a persona's initials")
    grant.add_argument("--patient", required=True, help="the patient's record number")
    grant.add_argument("--shift", default=None, help="a shift code; default: the current shift")
    grant.add_argument("--hours", type=int, default=DEFAULT_HOURS, help="1 to 12; default 12")
    commands.add_parser("grants", help="list every grant")
    revoke = commands.add_parser("revoke", help="end one grant")
    revoke.add_argument("grant_id", metavar="ID", type=UUID)
    commands.add_parser("stdio", help="serve the chart tools on standard input and output")
    http = commands.add_parser("http", help="serve the chart tools on 127.0.0.1 only")
    http.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}")
    return parser


async def run(argv: Sequence[str], engine: AsyncEngine, clock: Clock, out: TextIO) -> None:
    args = _parser(out).parse_args(argv)
    if args.command == "grant":
        await grant_command(
            engine,
            clock,
            out,
            who=args.who,
            patient=args.patient,
            shift=args.shift,
            hours=args.hours,
        )
    elif args.command == "stdio":
        configure_logging()
        await serve_stdio(engine, clock)
    elif args.command == "http":
        configure_logging()
        from nursing_mcp.http import serve  # only this command needs the web server

        await serve(engine, clock, args.port)
    elif args.command == "grants":
        await grants_command(engine, clock, out)
    else:
        await revoke_command(engine, clock, out, args.grant_id)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    engine: AsyncEngine | None = None,
    clock: Clock | None = None,
) -> int:
    """Runs one command; returns the exit code (0, or 2 for a refusal)."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        _parser(out).parse_args(arguments)  # a bad command line stops here, before any database
    except _Refusal as error:
        err.write(f"{error}\n")
        return REFUSED
    except _Done as done:
        return done.status

    async def go() -> None:
        own = engine
        if own is None:
            url = os.environ.get("DATABASE_URL")
            if not url:
                raise DomainError("DATABASE_URL is not set")
            own = create_engine(url, null_pool=True)
        try:
            await run(arguments, own, clock or SystemClock(), out)
        finally:
            if engine is None:
                await own.dispose()

    try:
        asyncio.run(go())
    except (DomainError, TokenFileError, ValueError) as error:
        err.write(f"{error}\n")
        return REFUSED
    except (SQLAlchemyError, OSError):
        err.write("the database could not be reached\n")
        return REFUSED
    return 0


if __name__ == "__main__":
    sys.exit(main())
