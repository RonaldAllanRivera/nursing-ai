"""The chart tools behind one checked door.

`ChartToolbox.call` is the only way to run a tool. It checks the name, the arguments, the caller's
role and facility, reads the chart, redacts every string that came from the database or the
glossary, and writes exactly one audit row, whatever the answer was. A refusal is an answer, never
an exception. An audit log that can't be written raises, because a call
that can't be recorded must not be answered. A call that raises for another reason (the reader or
the database failing, `session_for` raising) has no answer and no row either: the store that
failed is usually the database the row would go to.
"""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from typing import Any, Final, cast

from pydantic import ValidationError

from nursing_core.agent.tool_text import (
    Block,
    Display,
    Show,
    allergies,
    docs,
    handoff_draft,
    meds_due,
    patient_summary,
    pending_tests,
    render,
    shift_notes,
    term,
    vitals_trend,
)
from nursing_core.agent.tools import TOOL_SPECS, LookupTermArguments, ToolName, ToolSpec
from nursing_core.domain.agent import ToolError, ToolOutcome
from nursing_core.domain.audit import AuditKind, NewAuditEvent
from nursing_core.domain.errors import NoteUnsendable, NotFound
from nursing_core.domain.frame_tags import holds_frame_tag
from nursing_core.domain.glossary import GlossaryFile
from nursing_core.domain.grants import Caller
from nursing_core.domain.patient import PatientIdentity, PatientRecord
from nursing_core.domain.users import Role
from nursing_core.glossary.lookup import look_up
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.ports import AuditLog, ChartReader, Clock

# The tags that frame data in the prompts: a source's own, and the draft prompt's note and
# glossary.
_FRAME_TAGS: Final = frozenset({"source", "rough_note", "glossary"})
_READERS: Final = frozenset({Role.STAFF_NURSE, Role.HEAD_NURSE})

_REFUSALS: Final = {
    ToolError.UNKNOWN_TOOL: "There is no tool with that name.",
    ToolError.BAD_ARGUMENTS: "This tool doesn't take those arguments.",
    ToolError.NOT_ALLOWED: "This access doesn't allow that tool.",
    ToolError.NOT_FOUND: "There is no patient record to read for this access.",
    ToolError.UNSENDABLE: "The chart holds text that can't be sent safely, so nothing is shown.",
}


@cache
def _packaged_glossary() -> GlossaryFile:
    """The glossary that ships with the app, read once per process."""
    return load_glossary()


def _refusal(error: ToolError) -> ToolOutcome:
    return ToolOutcome(_REFUSALS[error], error=error)


def _identity(text: str) -> str:
    return text


class ChartToolbox:
    """Core's `Toolbox` for one caller: the tools in `names`, for the patient and shift the caller
    is fixed to. Tools read through a `ChartReader`, which has no way to write."""

    def __init__(
        self,
        reader: ChartReader,
        audit: AuditLog,
        caller: Caller,
        session_for: Callable[[PatientIdentity], RedactionSession],
        clock: Clock,
        names: Sequence[ToolName] = tuple(ToolName),
        *,
        glossary: GlossaryFile | None = None,
    ) -> None:
        self._reader = reader
        self._audit = audit
        self._caller = caller
        self._session_for = session_for
        self._clock = clock  # the audit log stamps its own rows: kept for the contract
        self._glossary = glossary
        self._specs = tuple(TOOL_SPECS[name] for name in names)
        self._lookups = 0  # words looked up so far: each answer is a source of its own

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return self._specs

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        outcome = await self._answer(name, dict(arguments))
        caller = self._caller
        await self._audit.record(
            NewAuditEvent(
                kind=AuditKind.TOOL_CALLED,
                source=caller.source,
                actor_id=caller.user_id,
                encounter_id=caller.encounter_id,
                details={
                    "tool": name if name in ToolName else "unknown",
                    "outcome": "ok" if outcome.error is None else outcome.error.value,
                    "arguments_sha256": _arguments_hash(arguments),
                    "docs": len(outcome.docs),
                },
            )
        )
        return outcome

    async def _answer(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        spec = next((spec for spec in self._specs if spec.name == name), None)
        if spec is None:
            return _refusal(ToolError.UNKNOWN_TOOL)
        try:
            _as_json(arguments).encode("utf-8")  # a lone surrogate is no text
        except UnicodeEncodeError:
            return _refusal(ToolError.BAD_ARGUMENTS)
        try:
            checked = spec.arguments.model_validate(arguments)
        except ValidationError:
            return _refusal(ToolError.BAD_ARGUMENTS)
        caller = self._caller
        patient_tool = spec.name is not ToolName.LOOKUP_TERM
        if patient_tool and caller.role not in _READERS:
            return _refusal(ToolError.NOT_ALLOWED)
        try:
            record = await self._reader.patient(caller.encounter_id)
        except NotFound:
            return _refusal(ToolError.NOT_FOUND)
        if patient_tool and record.summary.facility_key != caller.facility_key:
            return _refusal(ToolError.NOT_ALLOWED)
        build = await self._reading(spec.name, checked, record)
        session = self._session_for(record.identity)

        def shield(text: str) -> str:
            if holds_frame_tag(text, _FRAME_TAGS):
                raise NoteUnsendable("a text holds a tag that frames data")
            return session.redact(text)

        try:
            shown = build(shield)
        except NoteUnsendable:
            return _refusal(ToolError.UNSENDABLE)
        return ToolOutcome(render(shown), docs(build(_identity)))

    async def _reading(
        self, name: ToolName, arguments: Any, record: PatientRecord
    ) -> Callable[[Show], list[Block]]:
        """Reads what the tool shows, and returns how to write it with a given `show`."""
        caller, display = self._caller, Display.of(record.facility)
        context = record.context
        match name:
            case ToolName.PATIENT_SUMMARY:
                return lambda show: patient_summary(record, show)
            case ToolName.SHIFT_NOTES:
                notes = await self._reader.shift_notes(
                    caller.encounter_id, caller.shift, persona=caller.persona
                )
                return lambda show: shift_notes(notes, display, show)
            case ToolName.VITALS_TREND:
                return lambda _: vitals_trend(context, display)
            case ToolName.MEDS_DUE:
                return lambda show: meds_due(context, display, show)
            case ToolName.PENDING_TESTS:
                return lambda show: pending_tests(context, display, show)
            case ToolName.ALLERGIES:
                return lambda show: allergies(context, show)
            case ToolName.LATEST_HANDOFF_DRAFT:
                handoff = await self._reader.latest_handoff(
                    caller.encounter_id, persona=caller.persona
                )
                return lambda show: handoff_draft(handoff, display, show)
            case _:
                glossary = _packaged_glossary() if self._glossary is None else self._glossary
                wanted = cast(LookupTermArguments, arguments).term
                found = look_up(wanted, record.facility.locale, glossary)
                self._lookups += 1
                again = "" if self._lookups == 1 else f"-{self._lookups}"
                source_id = f"{ToolName.LOOKUP_TERM}{again}"
                return lambda show: term(found, show, source_id)


def _as_json(arguments: Mapping[str, Any]) -> str:
    return json.dumps(
        dict(arguments), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _arguments_hash(arguments: Mapping[str, Any]) -> str:
    # "surrogatepass": a call with a lone surrogate is refused, and still gets its audit row.
    return hashlib.sha256(_as_json(arguments).encode("utf-8", "surrogatepass")).hexdigest()
