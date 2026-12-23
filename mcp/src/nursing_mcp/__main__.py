"""`python -m nursing_mcp`: make, list and end grants. Every refusal is one line and exit 2."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from typing import TextIO
from uuid import UUID

from nursing_core.clock import SystemClock
from nursing_core.db import create_engine
from nursing_core.domain.errors import DomainError
from nursing_core.ports import Clock
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_mcp.grants import (
    DEFAULT_HOURS,
    TokenFileError,
    grant_command,
    grants_command,
    revoke_command,
)

REFUSED = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nursing_mcp")
    commands = parser.add_subparsers(dest="command", required=True)
    grant = commands.add_parser("grant", help="let one person read one patient's chart")
    grant.add_argument("--as", dest="who", required=True, help="an email or a persona's initials")
    grant.add_argument("--patient", required=True, help="the patient's record number")
    grant.add_argument("--shift", default=None, help="a shift code; default: the current shift")
    grant.add_argument("--hours", type=int, default=DEFAULT_HOURS, help="1 to 12; default 12")
    commands.add_parser("grants", help="list every grant")
    revoke = commands.add_parser("revoke", help="end one grant")
    revoke.add_argument("grant_id", metavar="ID", type=UUID)
    return parser


async def run(argv: Sequence[str], engine: AsyncEngine, clock: Clock, out: TextIO) -> None:
    args = _parser().parse_args(argv)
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
    _parser().parse_args(arguments)  # a bad command line exits 2 here, before any database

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
