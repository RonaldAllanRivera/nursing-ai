"""The audit chain's rules: what an event may say, its hash, and the first broken link."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from nursing_core.domain.audit import (
    DETAIL_KEYS,
    GENESIS,
    VIEW_KINDS,
    AuditEvent,
    AuditKind,
    AuditSource,
    NewAuditEvent,
    UnreadableRow,
    event_hash,
    first_break,
    link,
)
from pydantic import ValidationError

AT = datetime(2026, 12, 14, 8, 0, 0, 123456, tzinfo=UTC)
NURSE = UUID("00000000-0000-4000-8000-000000000101")
ENCOUNTER = UUID("00000000-0000-4000-8000-00000000e001")
NOTE = UUID("00000000-0000-4000-8000-00000000a001")


def _edit(version: int = 2) -> NewAuditEvent:
    return NewAuditEvent(
        kind=AuditKind.NOTE_EDITED,
        source=AuditSource.API,
        actor_id=NURSE,
        encounter_id=ENCOUNTER,
        subject_id=NOTE,
        details={"version": version, "lines_changed": 1},
    )


def _chain(length: int) -> list[AuditEvent]:
    events = [link(_edit(1), AT)]
    for n in range(1, length):
        at, last = AT + timedelta(seconds=n), events[-1]
        events.append(link(_edit(n + 1), at, last_seq=last.seq, last_hash=last.hash))
    return events


def _with_own_hash(event: AuditEvent, **changes: Any) -> AuditEvent:
    """The row as someone with database rights would leave it: changed, its own hash made again."""
    changed = event.model_copy(update=changes)
    return changed.model_copy(update={"hash": event_hash(changed)})


def test_the_first_event_links_to_the_genesis_hash() -> None:
    event = link(_edit(), AT)
    assert (event.seq, event.prev_hash, event.at) == (1, GENESIS, AT)
    assert event.hash == event_hash(event)
    following = link(_edit(), AT, last_seq=event.seq, last_hash=event.hash)
    assert (following.seq, following.prev_hash) == (2, event.hash)


def test_hash_covers_every_field() -> None:
    event = link(_edit(), AT)
    changed: dict[str, Any] = {
        "seq": 2,
        "at": AT + timedelta(microseconds=1),
        "kind": AuditKind.NOTE_SIGNED,
        "source": AuditSource.MCP,
        "actor_id": None,
        "encounter_id": None,
        "subject_id": NURSE,
        "details": {"version": 2, "lines_changed": 2},
        "prev_hash": "1" * 64,
    }
    # A field added later fails here until it is in the hash.
    assert set(changed) == set(AuditEvent.model_fields) - {"hash"}
    for name, value in changed.items():
        assert event_hash(event.model_copy(update={name: value})) != event.hash, name


def test_the_hash_does_not_read_itself_or_the_time_zone() -> None:
    event = link(_edit(), AT)
    assert event_hash(event.model_copy(update={"hash": "f" * 64})) == event.hash
    manila = event.model_copy(update={"at": AT.astimezone(ZoneInfo("Asia/Manila"))})
    assert event_hash(manila) == event.hash


def test_a_yes_and_a_one_hash_differently() -> None:
    # JSON keeps them apart, so a stored `true` can't be swapped for a 1.
    one = link(_edit(1), AT)
    yes = one.model_copy(update={"details": {"version": True, "lines_changed": 1}})
    assert event_hash(yes) != one.hash


def test_an_untouched_chain_has_no_break() -> None:
    assert first_break([]) is None
    assert first_break(_chain(5)) is None


@pytest.mark.parametrize("position", [0, 2, 4])
def test_changed_row_is_the_first_break(position: int) -> None:
    events = _chain(5)
    events[position] = events[position].model_copy(
        update={"details": {"version": 9, "lines_changed": 9}}
    )
    assert first_break(events) == position + 1


def test_a_changed_row_with_a_new_hash_breaks_the_next_one() -> None:
    events = _chain(5)
    events[2] = _with_own_hash(events[2], actor_id=None)
    assert first_break(events) == 4


def test_a_removed_or_swapped_row_is_a_break() -> None:
    events = _chain(5)
    assert first_break(events[1:]) == 2  # the first row is gone
    assert first_break([*events[:2], *events[3:]]) == 4
    assert first_break([events[0], events[2], events[1]]) == 3


def test_a_row_that_is_no_longer_an_event_is_the_first_break() -> None:
    # A row changed so it can't be read as an event (a detail no event may hold, a kind that
    # doesn't exist) is the break the check must name, not a reason for it to fail.
    chain = _chain(3)
    assert first_break([chain[0], UnreadableRow(seq=2), chain[2]]) == 2
    assert first_break([UnreadableRow(seq=3)], prev=chain[1]) == 3


def test_a_check_can_go_on_from_the_batch_before() -> None:
    events = _chain(6)
    assert first_break(events[3:], events[2]) is None
    assert first_break(events[4:], events[2]) == 5
    assert first_break([], events[2]) is None


def test_every_kind_says_what_its_details_may_hold() -> None:
    assert set(DETAIL_KEYS) == set(AuditKind)
    assert {kind.value for kind in AuditKind} == {kind.name.lower() for kind in AuditKind}
    assert {kind for kind in AuditKind if kind.value.endswith("_viewed")} == VIEW_KINDS
    for kind in VIEW_KINDS:
        assert DETAIL_KEYS[kind] == frozenset()


@pytest.mark.parametrize(
    "details",
    [
        {"text": 1},
        {"version": 2, "patient": "ph-demo"},
        {"version": "BP 90/60 at 14:00"},
        {"version": "nurse@example.com"},
        {"version": "two words"},
        {"version": "Peña"},
        {"version": "v2\n"},
        {"version": ""},
        {"version": "a" * 65},
    ],
)
def test_unknown_detail_key_or_free_text_is_refused(details: dict[str, str | int | bool]) -> None:
    with pytest.raises(ValidationError):
        NewAuditEvent(
            kind=AuditKind.NOTE_EDITED, source=AuditSource.API, actor_id=NURSE, details=details
        )


@pytest.mark.parametrize("details", [{"version": "Pena, Maria"}, {"Pena": 1}])
def test_a_refused_detail_is_not_repeated_in_the_error(
    details: dict[str, str | int | bool],
) -> None:
    with pytest.raises(ValidationError) as raised:
        NewAuditEvent(
            kind=AuditKind.NOTE_EDITED, source=AuditSource.API, actor_id=NURSE, details=details
        )
    assert "Pena" not in str(raised.value)


def test_a_signature_hash_and_a_tool_name_fit_in_a_detail() -> None:
    signed = NewAuditEvent(
        kind=AuditKind.NOTE_SIGNED,
        source=AuditSource.API,
        actor_id=NURSE,
        details={"version": 3, "content_hash": "a" * 64},
    )
    called = NewAuditEvent(
        kind=AuditKind.TOOL_CALLED,
        source=AuditSource.MCP,
        actor_id=NURSE,
        details={
            "tool": "vitals_trend",
            "outcome": "ok",
            "arguments_sha256": "b" * 64,
            "docs": 1,
        },
    )
    assert signed.details["content_hash"] == "a" * 64
    assert called.details["tool"] == "vitals_trend"
