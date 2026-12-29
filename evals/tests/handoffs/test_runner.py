"""The four arms: what each sends, and what a record keeps of a handoff."""

import os
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from nursing_api.worker import PACKED_TOOLS as APP_PACKED_TOOLS
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.domain.agent import AgentStop
from nursing_core.domain.audit import AuditEvent, AuditSource, NewAuditEvent
from nursing_core.domain.errors import InvalidModelOutput, NotFound, ProviderUnavailable
from nursing_core.domain.users import Role
from nursing_core.storage.audit import MemoryAuditLog
from nursing_evals.handoffs import runner
from nursing_evals.handoffs.chart import CaseChart
from nursing_evals.handoffs.results import Arm, HandoffResults, HandoffSlot

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)  # the clock the kit runs on
ARMS: list[Arm] = ["notes", "packed", "hand", "langgraph"]
AGENT_ARMS: list[Arm] = ["hand", "langgraph"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ARMS)
async def test_every_arm_drafts_every_case(kit: Any, arm: Arm) -> None:
    script = [kit.answer(kit.line("Seen", ("n1", "x")))]
    if arm in AGENT_ARMS:
        script = [kit.calls(("shift_notes", {}), ("allergies", {})), *script]

    results = await kit.run(arm, script)

    assert [(r.case_id, r.repeat, r.failure) for r in results.records] == [
        (case_id, 1, None) for case_id in kit.cases
    ]
    assert all(r.draft is not None and r.stop is AgentStop.DONE for r in results.records)
    called = {
        "notes": ["shift_notes"],
        "packed": [t.value for t in AGENT_TOOLS if t is not ToolName.LOOKUP_TERM],
        "hand": ["shift_notes", "allergies"],
        "langgraph": ["shift_notes", "allergies"],
    }[arm]
    assert [u.name for u in results.records[0].tool_uses] == called
    assert [u.outcome for u in results.records[0].tool_uses] == ["ok"] * len(called)
    assert all(r.steps == len(script) for r in results.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["notes", "packed"])
async def test_the_arms_without_tools_send_one_prompt_with_the_whole_glossary(
    kit: Any, arm: Arm
) -> None:
    await kit.run(arm, [kit.answer()], "SB-01")

    [request] = kit.models[0].requests
    assert request.tools == ()
    glossary, sources = request.messages[0].blocks
    assert glossary["cache_control"] == {"type": "ephemeral"}
    assert '<source id="n1"' in sources["text"]
    assert ('<source id="allergies"' in sources["text"]) == (arm == "packed")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENT_ARMS)
async def test_both_agents_are_offered_every_agent_tool(kit: Any, arm: Arm) -> None:
    await kit.run(arm, [kit.answer()], "SB-01")

    assert kit.models[0].requests[0].tools == AGENT_TOOLS


def test_the_packed_arm_reads_with_the_tools_the_app_packs() -> None:
    assert runner.PACKED_TOOLS == APP_PACKED_TOOLS


def test_langsmith_tracing_is_off_once_the_runner_is_imported() -> None:
    assert os.environ["LANGSMITH_TRACING"] == "false"


@pytest.mark.asyncio
async def test_each_repeat_and_case_is_a_handoff_of_its_own(kit: Any) -> None:
    results = await kit.run("notes", [kit.answer()], "SB-02", "SB-01", repeats=2)

    assert [(r.case_id, r.repeat) for r in results.records] == [
        ("SB-01", 1),
        ("SB-01", 2),
        ("SB-02", 1),
        ("SB-02", 2),
    ]
    assert results.config.case_ids == ("SB-02", "SB-01")
    assert (results.git_commit, results.label) == ("abc123", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENT_ARMS)
async def test_a_tool_use_keeps_its_arguments_and_its_outcome(kit: Any, arm: Arm) -> None:
    asked = kit.calls(
        ("lookup_term", {"term": "hilo — ñ"}),
        ("patient_summary", {"bed": 9}),
        ("open_bed", {}),
    )

    results = await kit.run(arm, [asked, kit.answer()], "SB-01")

    assert [(u.name, u.arguments, u.outcome) for u in results.records[0].tool_uses] == [
        ("lookup_term", {"term": "hilo — ñ"}, "ok"),
        ("patient_summary", {"bed": 9}, "bad_arguments"),
        ("unknown", {}, "unknown_tool"),
    ]


class _ChangedHash(MemoryAuditLog):
    async def record(self, event: NewAuditEvent) -> AuditEvent:
        details = {**event.details, "arguments_sha256": "0" * 64}
        return await super().record(event.model_copy(update={"details": details}))


class _LostRow(MemoryAuditLog):
    async def record(self, event: NewAuditEvent) -> AuditEvent:
        row = await super().record(event)
        self.events.clear()
        return row


@pytest.mark.asyncio
@pytest.mark.parametrize("log", [_ChangedHash, _LostRow])
async def test_a_row_that_does_not_match_its_call_ends_the_run(
    kit: Any, monkeypatch: pytest.MonkeyPatch, log: type[MemoryAuditLog]
) -> None:
    monkeypatch.setattr(runner, "MemoryAuditLog", log)

    with pytest.raises(RuntimeError, match="audit"):
        await kit.run("packed", [kit.answer()], "SB-01")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENT_ARMS)
async def test_a_run_that_fails_after_two_billed_turns_keeps_their_cost(kit: Any, arm: Arm) -> None:
    script = [
        kit.calls(("shift_notes", {})),
        kit.calls(("allergies", {})),
        ProviderUnavailable("down"),
    ]

    results = await kit.run(arm, script, "SB-01")

    [record] = results.records
    assert record.failure == "ProviderUnavailable: down"
    assert (record.stop, record.draft, record.steps) == (None, None, 2)
    assert record.generation == kit.generation(
        input_tokens=200, output_tokens=20, cost_usd="0.002", latency_ms=200
    )
    assert [u.name for u in record.tool_uses] == ["shift_notes", "allergies"]


@pytest.mark.asyncio
async def test_a_billed_failure_adds_its_own_cost(kit: Any) -> None:
    bad = InvalidModelOutput("cut off", generation=kit.generation())

    results = await kit.run("hand", [kit.calls(("shift_notes", {})), bad], "SB-01")

    [record] = results.records
    assert record.generation is not None
    assert (record.steps, record.generation.input_tokens) == (2, 200)


@pytest.mark.asyncio
async def test_a_refused_answer_is_not_counted_twice(kit: Any) -> None:
    # The packed way raises after the turn came back, with that turn's own cost on the error.
    results = await kit.run("packed", [kit.calls(("shift_notes", {}))], "SB-01")

    [record] = results.records
    assert record.failure is not None
    assert record.failure.startswith("InvalidModelOutput: ")
    assert record.generation == kit.generation()


@pytest.mark.asyncio
async def test_a_failure_before_any_answer_has_no_cost(kit: Any) -> None:
    results = await kit.run("hand", [ProviderUnavailable("down")], "SB-01")

    [record] = results.records
    assert (record.steps, record.generation) == (0, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENT_ARMS)
async def test_a_run_stopped_at_the_step_cap_is_a_failure(kit: Any, arm: Arm) -> None:
    results = await kit.run(arm, [kit.calls(("shift_notes", {}))] * 8, "SB-01")

    [record] = results.records
    assert record.failure == "stopped: step_cap"
    assert (record.stop, record.draft, record.steps) == (AgentStop.STEP_CAP, None, 8)
    assert len(record.tool_uses) == 8
    assert record.generation is not None
    assert record.generation.input_tokens == 800


@pytest.mark.asyncio
async def test_a_name_in_a_tool_argument_is_an_output_hit(kit: Any) -> None:
    script = [kit.calls(("lookup_term", {"term": "Abrenica"})), kit.answer()]

    results = await kit.run("hand", script, "SB-01")

    assert results.records[0].output_hits == ["Abrenica"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "quote", "hit"),
    [("Corazon rests", "awake", "Corazon"), ("Rests", "SYN-0201", "SYN-0201")],
    ids=["a line", "a quote"],
)
async def test_a_name_in_a_line_or_a_quote_is_an_output_hit(
    kit: Any, text: str, quote: str, hit: str
) -> None:
    results = await kit.run("notes", [kit.answer(kit.line(text, ("n1", quote)))], "SB-01")

    assert results.records[0].output_hits == [hit]


@pytest.mark.asyncio
async def test_a_name_in_a_message_that_is_sent_is_a_request_hit(kit: Any) -> None:
    # The model's own blocks go back to it, so a name it wrote is sent with the next request.
    asked = kit.calls(("shift_notes", {}))
    said = asked.model_copy(update={"blocks": [{"type": "text", "text": "Nilo"}, *asked.blocks]})

    leaked = await kit.run("hand", [said, kit.answer()], "SB-01")
    clean = await kit.run("hand", [asked, kit.answer()], "SB-01")

    assert leaked.records[0].request_hits == ["Nilo"]
    assert clean.records[0].request_hits == []
    assert clean.records[0].output_hits == []


@pytest.mark.asyncio
async def test_a_refused_handoff_is_a_failure_and_each_one_is_ended(kit: Any) -> None:
    seen: list[str] = []

    class NotSent(Exception):
        pass

    def model_for(slot: HandoffSlot) -> Any:
        seen.append(f"start {slot.custom_id}")
        raise NotSent("stopped: the estimate was passed")

    async def ended(slot: HandoffSlot) -> None:
        seen.append(f"end {slot.custom_id}")

    results = await kit.run(
        "hand", [], "SB-01", repeats=2, model_for=model_for, handoff_ended=ended
    )

    assert seen == ["start SB-01-r1", "end SB-01-r1", "start SB-01-r2", "end SB-01-r2"]
    record = results.records[0]
    assert record.failure == "NotSent: stopped: the estimate was passed"
    assert (record.steps, record.generation, record.tool_uses) == (0, None, [])


@pytest.mark.asyncio
async def test_a_drafted_handoff_is_ended_too(kit: Any) -> None:
    ended: list[str] = []

    async def note(slot: HandoffSlot) -> None:
        ended.append(slot.custom_id)

    await kit.run("notes", [kit.answer()], "SB-01", handoff_ended=note)

    assert ended == ["SB-01-r1"]


@pytest.mark.asyncio
async def test_the_chart_reader_reads_one_patient_only(kit: Any) -> None:
    chart = CaseChart(kit.cases["SB-01"])
    here, shift = chart.caller.encounter_id, chart.caller.shift

    assert (await chart.patient(here)).encounter_id == here
    assert len(await chart.shift_notes(here, shift, persona=False)) == 3
    assert await chart.latest_handoff(here, persona=False) is None
    for read in (
        chart.patient(uuid4()),
        chart.shift_notes(uuid4(), shift, persona=False),
        chart.latest_handoff(uuid4(), persona=False),
    ):
        with pytest.raises(NotFound):
            await read


def test_the_caller_is_a_staff_nurse_of_the_cases_facility(kit: Any) -> None:
    caller = CaseChart(kit.cases["SB-03"]).caller

    assert (caller.role, caller.facility_key) == (Role.STAFF_NURSE, "us-demo")
    assert (caller.persona, caller.source) == (False, AuditSource.AGENT)
    assert caller.shift.code == "7p-7a"


@pytest.mark.asyncio
async def test_the_results_so_far_are_given_after_each_handoff(kit: Any) -> None:
    seen: list[str] = []
    given: list[HandoffResults] = []

    def model_for(slot: HandoffSlot) -> Any:
        seen.append(f"start {slot.case_id}")
        if slot.case_id == "SB-02":
            raise RuntimeError("refused")
        down = [ProviderUnavailable("down")]
        return ScriptedAgentModel(down if slot.case_id == "SB-03" else [kit.answer()])

    async def ended(slot: HandoffSlot) -> None:
        seen.append(f"end {slot.case_id}")

    def saved(results: HandoffResults) -> None:
        seen.append(f"saved {len(results.records)}")
        given.append(results)

    results = await kit.run(
        "notes",
        [],
        "SB-01",
        "SB-02",
        "SB-03",
        model_for=model_for,
        handoff_ended=ended,
        handoff_saved=saved,
    )

    assert seen == [
        *("start SB-01", "end SB-01", "saved 1"),
        *("start SB-02", "end SB-02", "saved 2"),
        *("start SB-03", "end SB-03", "saved 3"),
    ]
    assert [len(g.records) for g in given] == [1, 2, 3]
    assert [g.finished_at for g in given] == [None, None, None]
    assert results.finished_at == NOW
    assert given[-1].model_copy(update={"finished_at": NOW}) == results


@pytest.mark.asyncio
async def test_a_run_that_dies_has_already_given_the_handoffs_before(kit: Any) -> None:
    given: list[HandoffResults] = []
    started: list[str] = []

    async def ended(slot: HandoffSlot) -> None:
        started.append(slot.case_id)
        if slot.case_id == "SB-03":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        await kit.run("notes", [kit.answer()], handoff_ended=ended, handoff_saved=given.append)

    assert len(given[-1].records) == 2
    assert started == ["SB-01", "SB-02", "SB-03"]


@pytest.mark.asyncio
async def test_a_save_that_fails_ends_the_run_before_the_next_handoff(kit: Any) -> None:
    def saved(results: HandoffResults) -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        await kit.run("notes", [kit.answer()], handoff_saved=saved)

    assert len(kit.models) == 1
