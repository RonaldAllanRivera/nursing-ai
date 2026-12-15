"""One person's daily cap on AI drafts, over every kind: note drafts and handoffs together."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from nursing_core.domain.errors import DailyCapReached
from nursing_core.storage import tables

# The cap counts the drafts asked for in this long.
DAILY_WINDOW = timedelta(hours=24)

_ROUGH = tables.rough_note
_JOB = tables.draft_job
_HANDOFF = tables.handoff


async def lock_author(conn: AsyncConnection, author_id: UUID) -> None:
    """Serializes one person's draft requests until the transaction ends. Always taken first: the
    cap is checked and then used up, and two requests at once must not both see the last one."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:author))"), {"author": str(author_id)}
    )


async def check_cap(
    conn: AsyncConnection, author_id: UUID, daily_cap: int | None, now: datetime
) -> None:
    """Raises DailyCapReached when one more draft would pass the cap; None is no cap."""
    if daily_cap is None:
        return
    since = now - DAILY_WINDOW
    notes = (
        select(func.count())
        .select_from(_JOB.join(_ROUGH, _JOB.c.rough_note_id == _ROUGH.c.id))
        .where(_ROUGH.c.author_id == author_id, _JOB.c.created_at >= since)
    )
    handoffs = (
        select(func.count())
        .select_from(_HANDOFF)
        .where(_HANDOFF.c.requested_by == author_id, _HANDOFF.c.created_at >= since)
    )
    used = (
        await conn.execute(select(notes.scalar_subquery() + handoffs.scalar_subquery()))
    ).scalar_one()
    if used >= daily_cap:
        raise DailyCapReached("the daily draft cap is reached")
