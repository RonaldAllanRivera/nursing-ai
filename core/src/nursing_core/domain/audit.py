"""The audit log's events, and the chain that links each one to the one before it.

Every event holds the hash of the event before it, and its own hash covers that. Changing,
removing or inserting a row therefore breaks the chain at a row `first_break` can name. Someone
with full rights on the database could rebuild every hash after a change, so the last event's
number and hash are worth noting somewhere else.

The log can't be edited, so nothing private may get in: an event holds ids, a kind and a few
short details from that kind's own list. Never note text, a name, a search term or an email.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from nursing_core.domain import DomainModel
from nursing_core.domain.hashing import canonical_json


class AuditKind(StrEnum):
    PATIENT_LIST_VIEWED = "patient_list_viewed"
    PATIENT_VIEWED = "patient_viewed"
    NOTE_VIEWED = "note_viewed"
    HANDOFF_VIEWED = "handoff_viewed"
    ROUGH_NOTE_ADDED = "rough_note_added"
    NOTE_DRAFTED = "note_drafted"
    NOTE_EDITED = "note_edited"
    NOTE_SIGNED = "note_signed"
    NOTE_DISCARDED = "note_discarded"
    HANDOFF_DRAFTED = "handoff_drafted"
    PIN_FAILED = "pin_failed"
    PIN_LOCKED = "pin_locked"
    PIN_RESET = "pin_reset"
    STAFF_INVITED = "staff_invited"
    STAFF_REVOKED = "staff_revoked"
    GRANT_CREATED = "grant_created"
    GRANT_REVOKED = "grant_revoked"
    TOOL_CALLED = "tool_called"


class AuditSource(StrEnum):
    API = "api"
    MCP = "mcp"
    AGENT = "agent"  # a tool call made while a handoff is drafted
    SYSTEM = "system"  # a command, with nobody signed in


# A page that polls would add one of these every few seconds, so they go through `record_view`.
VIEW_KINDS: Final = frozenset(
    {
        AuditKind.PATIENT_LIST_VIEWED,
        AuditKind.PATIENT_VIEWED,
        AuditKind.NOTE_VIEWED,
        AuditKind.HANDOFF_VIEWED,
    }
)

# Everything a kind may say beyond who, what and when. The shape check below refuses spaces and
# "@", so a sentence or an email can't get in. One word still can: a caller passes only its own
# constants, ids, counts and hashes here, never a word a person or a model wrote.
DETAIL_KEYS: Final[Mapping[AuditKind, frozenset[str]]] = {
    **{kind: frozenset[str]() for kind in VIEW_KINDS},
    AuditKind.ROUGH_NOTE_ADDED: frozenset({"job_id"}),
    AuditKind.NOTE_DRAFTED: frozenset({"job_id", "version", "model", "prompt_version"}),
    AuditKind.NOTE_EDITED: frozenset({"version", "lines_changed"}),
    AuditKind.NOTE_SIGNED: frozenset({"version", "content_hash"}),
    AuditKind.NOTE_DISCARDED: frozenset({"version"}),
    AuditKind.HANDOFF_DRAFTED: frozenset(
        {"mode", "model", "prompt_version", "steps", "tool_calls"}
    ),
    AuditKind.PIN_FAILED: frozenset({"tries_left"}),
    AuditKind.PIN_LOCKED: frozenset(),
    AuditKind.PIN_RESET: frozenset(),
    AuditKind.STAFF_INVITED: frozenset({"role"}),
    AuditKind.STAFF_REVOKED: frozenset(),
    AuditKind.GRANT_CREATED: frozenset({"hours"}),
    AuditKind.GRANT_REVOKED: frozenset(),
    # `tool` is a name from the registry, or "unknown"; `outcome` is "ok" or the error's code.
    AuditKind.TOOL_CALLED: frozenset({"tool", "outcome", "arguments_sha256", "docs"}),
}
_DETAIL_WORD = re.compile(r"[A-Za-z0-9._:-]{1,64}")

GENESIS: Final = "0" * 64  # what the first event links to


class NewAuditEvent(DomainModel):
    """Something that happened, before it has a place in the chain."""

    kind: AuditKind
    source: AuditSource
    actor_id: UUID | None  # None only when no person did it
    encounter_id: UUID | None = None
    subject_id: UUID | None = None  # what the event is about: a patient, a note, a person, a grant
    details: dict[str, str | int | bool] = Field(default_factory=dict[str, str | int | bool])

    @model_validator(mode="after")
    def _details_are_short_and_known(self) -> Self:
        if not self.details.keys() <= DETAIL_KEYS[self.kind]:
            raise ValueError("this kind of event doesn't hold that detail")
        for value in self.details.values():
            if isinstance(value, str) and not _DETAIL_WORD.fullmatch(value):
                raise ValueError("a detail is one short word, number or id")
        return self


class AuditEvent(NewAuditEvent):
    """One row of the log: an event with its number, its time and its two hashes."""

    seq: int
    at: AwareDatetime
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class UnreadableRow:
    """A stored row that is no longer a valid event: a detail no event may hold, a kind that
    doesn't exist. Only a change after the row was written makes one, so the check reports it as
    the break it is instead of failing on it."""

    seq: int


def event_hash(event: AuditEvent) -> str:
    """SHA-256 of every field but `hash` itself, with the time in UTC."""
    in_utc = event.model_copy(update={"at": event.at.astimezone(UTC)})
    return hashlib.sha256(canonical_json(in_utc, exclude={"hash"})).hexdigest()


def link(
    event: NewAuditEvent, at: datetime, *, last_seq: int = 0, last_hash: str = GENESIS
) -> AuditEvent:
    """The event as the row after the one with this number and hash (the defaults: the first).

    It takes those two values, not the last row itself: a row someone has tampered with may no
    longer be a valid event, and that must not stop the log.
    """
    row = AuditEvent(
        **event.model_dump(), seq=last_seq + 1, at=at, prev_hash=last_hash, hash=GENESIS
    )
    return row.model_copy(update={"hash": event_hash(row)})


def first_break(
    events: Iterable[AuditEvent | UnreadableRow], prev: AuditEvent | None = None
) -> int | None:
    """The number of the first row that doesn't follow from the one before it, or None.

    `events` come in number order. `prev` is the last row already checked, so a long log can be
    read in batches. Rows cut from the end leave no break: compare the last row with a noted one.
    """
    seq, last_hash = (0, GENESIS) if prev is None else (prev.seq, prev.hash)
    for event in events:
        if isinstance(event, UnreadableRow):
            return event.seq
        follows = event.seq == seq + 1 and event.prev_hash == last_hash
        if not follows or event_hash(event) != event.hash:
            return event.seq
        seq, last_hash = event.seq, event.hash
    return None
