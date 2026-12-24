"""The grant commands: who may read which chart through the MCP server, and the token file.

`grant` makes a grant and writes its token to a file only its owner can read; nothing prints the
token. The stdio server reads that file on every call, so a new grant takes effect without a
restart and a revoked one stops the next call.
"""

import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Final, TextIO
from uuid import UUID
from zoneinfo import ZoneInfo

from nursing_core.domain.facility import FacilityProfile
from nursing_core.domain.shifts import ShiftRef, default_shift, shift_choices
from nursing_core.ports import Clock
from nursing_core.storage.grants import (
    MAX_GRANT_HOURS,
    GrantRefused,
    GrantSummary,
    PgGrantRepository,
)
from sqlalchemy.ext.asyncio import AsyncEngine

TOKEN_FILE_VARIABLE: Final = "NURSING_MCP_TOKEN_FILE"  # noqa: S105  the file's name, not a token
DEFAULT_HOURS: Final = 12


class TokenFileError(Exception):
    """The token file is missing, empty or unreadable. The message is one plain line and holds no
    token."""


class GrantChanged(Exception):
    """A running stdio server is asked to use a grant other than the one it began with."""


def token_path() -> Path:
    """`$NURSING_MCP_TOKEN_FILE`, else `~/.config/nursing-ai/mcp-token`."""
    chosen = os.environ.get(TOKEN_FILE_VARIABLE)
    if chosen:
        return Path(chosen)
    return Path.home() / ".config" / "nursing-ai" / "mcp-token"


def read_token(path: Path | None = None) -> str:
    """The token in the file, without its line ending. Raises `TokenFileError`."""
    where = path or token_path()
    try:
        token = where.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError:
        raise TokenFileError(f"the token file at {where} is not readable text") from None
    except FileNotFoundError:
        raise TokenFileError(f"no token file at {where}; run the grant command first") from None
    except OSError:
        raise TokenFileError(f"the token file at {where} cannot be read") from None
    if not token:
        raise TokenFileError(f"the token file at {where} is empty; run the grant command again")
    return token


def write_token(token: str, path: Path | None = None) -> Path:
    """Replaces the file atomically; the folder is made 0700 and the file is always 0600."""
    where = path or token_path()
    folder = where.parent
    if not folder.exists():
        folder.mkdir(parents=True, mode=0o700)
        folder.chmod(0o700)
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".mcp-token-")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(token + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, where)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return where


def pick_shift(code: str | None, now: datetime, facility: FacilityProfile) -> ShiftRef:
    """The default shift, or the one with this code among the previous, current and next shift,
    preferring the one that contains now, then the previous, then the next."""
    if code is None:
        return default_shift(now, facility)
    previous, current, following = shift_choices(now, facility)
    for shift in (current, previous, following):
        if shift.code.lower() == code.strip().lower():
            return shift
    raise GrantRefused(f"no shift with the code {code} is near this time there")


def local(instant: datetime, timezone: str) -> str:
    """A time in the facility's zone with a month name, for example `12 Nov 2026 05:10`."""
    return instant.astimezone(ZoneInfo(timezone)).strftime("%d %b %Y %H:%M")


async def grant_command(
    engine: AsyncEngine,
    clock: Clock,
    out: TextIO,
    *,
    who: str,
    patient: str,
    shift: str | None,
    hours: int,
) -> None:
    if not 1 <= hours <= MAX_GRANT_HOURS:
        raise GrantRefused(f"hours must be from 1 to {MAX_GRANT_HOURS}")
    repo = PgGrantRepository(engine, clock)
    target = await repo.prepare(who, patient)
    chosen = pick_shift(shift, clock.now(), target.facility)
    issued = await repo.issue(target.user.id, target.encounter_id, chosen, hours)
    try:
        path = write_token(issued.token)
    except OSError:
        raise GrantRefused(
            f"the token file at {token_path()} could not be written; "
            f"end the grant with: revoke {issued.grant.id}"
        ) from None
    zone = target.facility.timezone
    out.write(f"grant {issued.grant.id}\n")
    out.write(f"ends {local(issued.grant.expires_at, zone)} ({zone})\n")
    out.write(f"token file {path}\n")


async def grants_command(engine: AsyncEngine, clock: Clock, out: TextIO) -> None:
    repo = PgGrantRepository(engine, clock)
    now = clock.now()
    summaries = await repo.summaries()
    if not summaries:
        out.write("no grants\n")
    for item in summaries:
        out.write(_line(item, now) + "\n")


def _line(item: GrantSummary, now: datetime) -> str:
    grant = item.grant
    shift = grant.caller.shift
    return (
        f"{grant.id}  {item.initials} {grant.caller.role.value}  {item.record_number}  "
        f"{shift.code} {shift.shift_date:%d %b %Y}  "
        f"ends {local(grant.expires_at, shift.timezone)}  {item.state(now).value}"
    )


async def revoke_command(engine: AsyncEngine, clock: Clock, out: TextIO, grant_id: UUID) -> None:
    grant = await PgGrantRepository(engine, clock).revoke(grant_id)
    out.write(f"revoked {grant.id}\n")
