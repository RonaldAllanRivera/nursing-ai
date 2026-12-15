"""The handoff's types: what a draft may look like, and the job it belongs to."""

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest
from nursing_core.domain.handoff import Handoff, HandoffDraft, HandoffLine, ModelHandoffDraft
from pydantic import ValidationError

NOTE = "mas hinihingal, RR 26"
START = datetime(2026, 11, 18, 6, 0, tzinfo=UTC)


def line(line_id: str, section: str, start: int = 0, end: int = 14) -> dict[str, Any]:
    return {
        "id": line_id,
        "section": section,
        "text": "More breathless.",
        "status": "source_found",
        "source_quotes": [{"text": "mas hinihingal", "span": {"start": start, "end": end}}],
        "number_mismatches": [],
        "ambiguous_terms": [],
    }


def draft(**changes: Any) -> dict[str, Any]:
    return {
        "lines": [line("S1", "S")],
        "empty_sections": ["B", "A", "R"],
        "source_text": NOTE,
        "sources": [{"id": "n1", "kind": "note", "title": "1800", "start": 0, "end": len(NOTE)}],
        **changes,
    }


def handoff(**changes: Any) -> dict[str, Any]:
    return {
        "id": UUID(int=1),
        "encounter_id": UUID(int=2),
        "requested_by": UUID(int=3),
        "shift": {
            "code": "2-10",
            "label": "2-10",
            "starts_at": START,
            "ends_at": START + timedelta(hours=8),
            "shift_date": date(2026, 11, 18),
            "timezone": "Asia/Manila",
        },
        "mode": "packed",
        "status": "queued",
        "failure": None,
        "draft": None,
        "generation": None,
        "created_at": START,
        **changes,
    }


def test_a_draft_holds_its_lines_and_names_the_empty_sections() -> None:
    made = HandoffDraft.model_validate(draft())
    assert isinstance(made.lines[0], HandoffLine)
    nothing = draft(lines=[], empty_sections=["S", "B", "A", "R"])
    assert HandoffDraft.model_validate(nothing).lines == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        pytest.param(
            {"lines": [line("S1", "S"), line("S1", "S")]}, "line ids must be unique", id="one id"
        ),
        pytest.param({"empty_sections": ["B", "A"]}, "empty_sections must name", id="one missing"),
        pytest.param(
            {"empty_sections": ["S", "B", "A", "R"]}, "empty_sections must name", id="one filled"
        ),
        pytest.param(
            {"lines": [line("S1", "S", 0, len(NOTE) + 1)]}, "outside the sources", id="quote"
        ),
        pytest.param(
            {"sources": [{"id": "n1", "kind": "note", "title": "1800", "start": 5, "end": 5}]},
            "outside the sources",
            id="empty source",
        ),
        pytest.param(
            {
                "sources": [
                    {"id": "n1", "kind": "note", "title": "1800", "start": 0, "end": 4},
                    {"id": "n2", "kind": "note", "title": "1900", "start": 4, "end": len(NOTE)},
                ]
            },
            "inside one source",
            id="quote across two sources",
        ),
    ],
)
def test_a_draft_that_contradicts_itself_is_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        HandoffDraft.model_validate(draft(**changes))


def test_only_a_succeeded_handoff_has_a_draft_and_only_a_failed_one_a_failure() -> None:
    Handoff.model_validate(handoff())
    Handoff.model_validate(handoff(status="succeeded", draft=draft()))
    Handoff.model_validate(handoff(status="failed", failure="provider_error"))
    for wrong in (
        {"draft": draft()},
        {"status": "succeeded"},
        {"status": "failed"},
        {"status": "running", "failure": "provider_error"},
    ):
        with pytest.raises(ValidationError):
            Handoff.model_validate(handoff(**wrong))


def test_handoff_output_schema_is_the_same_for_every_patient() -> None:
    # The API caches a schema apart from the messages, so nothing in it may depend on a patient:
    # no enum, const, pattern, default or example, and no optional field.
    schema = ModelHandoffDraft.model_json_schema()

    def walk(node: object) -> set[str]:
        if isinstance(node, dict):
            fields = cast("dict[str, object]", node)
            return set(fields) | {key for value in fields.values() for key in walk(value)}
        if isinstance(node, list):
            return {key for value in cast("list[object]", node) for key in walk(value)}
        return set()

    assert not walk(schema) & {"enum", "const", "pattern", "default", "examples", "anyOf"}
    assert schema["required"] == ["situation", "background", "assessment", "recommendation"]
    assert schema == ModelHandoffDraft.model_json_schema()


def test_a_draft_never_prints_its_sources_text() -> None:
    # The sources' words are the chart's. A line's text and its quotes are restored too and do
    # print: only `source_text` is kept out of a log line.
    made = HandoffDraft.model_validate(draft())
    assert NOTE not in repr(made)
    assert NOTE not in repr(Handoff.model_validate(handoff(status="succeeded", draft=draft())))
