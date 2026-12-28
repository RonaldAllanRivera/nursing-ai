"""Opening a toolbox for a token: the grant is looked up on every call, never kept."""

from uuid import UUID

from nursing_core.agent.toolbox import ChartToolbox
from nursing_core.domain.patient import PatientIdentity
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.ports import Clock, Toolbox
from nursing_core.storage.audit import PgAuditLog
from nursing_core.storage.chart import PgChartReader
from nursing_core.storage.grants import GrantRefused, PgGrantRepository
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_mcp.grants import GrantChanged


class ToolboxOpener:
    """Gives the toolbox a token's grant allows. A revoked, expired or unknown token raises
    `GrantRefused` at the next open. One grant keeps one redaction session for the opener's
    lifetime, so a name has the same token in every answer of a conversation.

    With `pin_first_grant` (the stdio server, whose one conversation reads a token file that a new
    grant replaces) the first grant that opens a toolbox is the only one this opener serves: a
    different live grant raises `GrantChanged`. A refused token pins nothing."""

    def __init__(self, engine: AsyncEngine, clock: Clock, *, pin_first_grant: bool = False) -> None:
        self._pin = pin_first_grant
        self._pinned: UUID | None = None
        self._engine = engine
        self._clock = clock
        self._grants = PgGrantRepository(engine, clock)
        self._reader = PgChartReader(engine, clock)
        self._audit = PgAuditLog(engine, clock)
        self._sessions: dict[UUID, RedactionSession] = {}

    async def __call__(self, token: str) -> Toolbox:
        grant = await self._grants.find(token)
        if grant is None:
            raise GrantRefused("that grant has ended or does not exist")
        grant_id = grant.id
        if self._pin:
            if self._pinned is None:
                self._pinned = grant_id
            elif self._pinned != grant_id:
                raise GrantChanged("this conversation began with another grant")

        def session_for(identity: PatientIdentity) -> RedactionSession:
            if grant_id not in self._sessions:
                self._sessions[grant_id] = RedactionSession(identity)
            return self._sessions[grant_id]

        return ChartToolbox(self._reader, self._audit, grant.caller, session_for, self._clock)
