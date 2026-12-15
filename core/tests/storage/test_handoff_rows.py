"""A `handoff` row reads back as the handoff it holds, through the one mapping every reader uses."""

from typing import Any
from uuid import uuid4

import pytest
from nursing_core.domain.handoff import Handoff, HandoffDraft, HandoffMode
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.storage import tables
from nursing_core.storage.rows import handoff_from_row, shift_columns
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import NOW, build_world, generation, rough_note

NOTE = "mas hinihingal, RR 26"
DRAFT = HandoffDraft.model_validate(
    {
        "lines": [
            {
                "id": "S1",
                "section": "S",
                "text": "More breathless.",
                "status": "source_found",
                "source_quotes": [{"text": "mas hinihingal", "span": {"start": 0, "end": 14}}],
                "number_mismatches": [],
                "ambiguous_terms": [],
            }
        ],
        "empty_sections": ["B", "A", "R"],
        "source_text": NOTE,
        "sources": [{"id": "n1", "kind": "note", "title": "1800", "start": 0, "end": len(NOTE)}],
    }
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param({"status": JobStatus.QUEUED}, id="queued"),
        pytest.param(
            {"status": JobStatus.SUCCEEDED, "draft": DRAFT, "generation": generation()},
            id="succeeded",
        ),
        pytest.param(
            {
                "status": JobStatus.FAILED,
                "failure": JobFailure.INVALID_OUTPUT,
                "generation": generation(),
            },
            id="failed after a billed answer",
        ),
    ],
)
async def test_a_handoff_row_reads_back_as_the_handoff_it_holds(
    engine: AsyncEngine, outcome: dict[str, Any]
) -> None:
    world = await build_world(engine)
    shift = rough_note(world).shift
    made = Handoff.model_validate(
        {
            "id": uuid4(),
            "encounter_id": world.encounter_id,
            "requested_by": world.nurse_id,
            "shift": shift,
            "mode": HandoffMode.PACKED,
            "failure": None,
            "draft": None,
            "generation": None,
            "created_at": NOW,
            **outcome,
        }
    )
    # A None given for a JSONB column would be stored as JSON null, not SQL NULL: leave it out.
    documents = {
        name: value.model_dump(mode="json")
        for name, value in (("draft", made.draft), ("generation", made.generation))
        if value is not None
    }
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.handoff).values(
                id=made.id,
                encounter_id=made.encounter_id,
                requested_by=made.requested_by,
                idempotency_key="k1",
                mode=made.mode.value,
                status=made.status.value,
                failure=made.failure.value if made.failure else None,
                created_at=NOW,
                updated_at=NOW,
                **documents,
                **shift_columns(shift),
            )
        )
    async with engine.connect() as conn:
        row = (await conn.execute(select(tables.handoff))).one()
    assert handoff_from_row(row) == made
