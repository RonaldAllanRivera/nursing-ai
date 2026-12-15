"""The recordings committed in the repo still replay: each demo request still matches one, and the
drafts testers see from them (the live demo's `AI_MODE=replay`) keep their line statuses and
checklist."""

import json
from pathlib import Path
from typing import Any

import pytest
from nursing_core.demo import DEMO_SETUP, DemoCase, load_demo_cases
from nursing_core.providers.replay import RECORDINGS_DIR, ReplayProvider

from .helpers import STAFF_NURSE, MutableClock, client_for, post_note, running_app, sign_in

CASES = load_demo_cases()
FOLDER: Path = RECORDINGS_DIR
RECORDED = any(FOLDER.glob("*.json"))
NEEDS_RECORDINGS = pytest.mark.skipif(
    not RECORDED, reason="no recordings are committed yet (make record-replays)"
)


async def replayed(case: DemoCase, database_url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The case's note posted as its facility's staff nurse and drafted from the recordings:
    the finished job and the draft note (an empty dict when the job did not succeed)."""
    replay = ReplayProvider(FOLDER, DEMO_SETUP.model)
    clock = MutableClock()
    clock.set(case.rough_note.written_at)
    async with (
        running_app(
            database_url, clock, ai_mode="replay", provider_for=lambda _patient: replay
        ) as app,
        client_for(app) as client,
    ):
        await sign_in(client, STAFF_NURSE[case.facility_key])
        posted = await post_note(client, case.patient_id, case.rough_note.text, key=case.key)
        assert posted.status_code == 202, posted.text
        await app.state.queue.drain()
        job = (await client.get(f"/api/v1/draft-jobs/{posted.json()['id']}")).json()
        if job["status"] != "succeeded":
            return job, {}
        return job, (await client.get(f"/api/v1/notes/{job['note_id']}")).json()


def what_a_tester_sees(note: dict[str, Any]) -> dict[str, Any]:
    """Each line's id, status, number mismatches and text, and the checklist: what the source
    check, the name restoring and the missing-items rules made of the recorded draft."""
    lines: list[str] = []
    for entry in note["draft"]["entries"]:
        for line in [entry["focus"], *entry["data"], *entry["action"], *entry["response"]]:
            mismatches = ",".join(json.dumps(m, sort_keys=True) for m in line["number_mismatches"])
            lines.append(f"{line['id']} {line['status']} [{mismatches}] {line['text']}")
    checklist = [
        f"{item['rule']} {item['subject']} {'missing' if item['missing'] else 'covered'}"
        for item in note["checklist"]
    ]
    return {"lines": lines, "checklist": checklist}


# What the committed recordings draft today, as a tester sees them: each line's id, status,
# number mismatches and text, and the checklist (every line is `source_found` or `summary`; a
# mismatch list is empty). A change to the source check, the name restoring or the missing-items
# rules that moves any of it fails here: look at the new drafts, then update this on purpose.
SNAPSHOT: dict[str, dict[str, Any]] = {
    "demo-1": {
        "lines": [
            "e1-F summary [] Dizziness and weakness",
            "e1-D1 source_found [] Complains of dizziness since 2am",
            "e1-D2 source_found [] BP 90/60, HR 112",
            "e1-D3 source_found [] Still weak",
            "e1-A1 source_found [] Given water 200ml by mouth",
            "e1-R1 source_found [] Still weak after water",
            "e2-F summary [] Shivering and fever",
            "e2-D1 source_found [] Shivering around 3am",
            "e2-D2 source_found [] T 37.9",
            "e3-F summary [] Vomiting",
            "e3-D1 source_found [] Vomited x1 at ~4am, mga 100ml",
            "e4-F summary [] IV fluid infusion",
            "e4-D1 source_found [] IVF D5LR 1L running at 30gtts/min",
            "e4-D2 source_found [] Infusing well in left arm",
        ],
        "checklist": [
            "line_or_tube IV line, left arm covered",
            "pending_test CBC missing",
            "fall_risk Fall risk missing",
        ],
    },
    "demo-2": {
        "lines": [
            "e1-F summary [] Sleep disturbance",
            "e1-D1 source_found [] Unable to sleep since 11pm, restless.",
            "e1-A1 source_found [] Repositioned; lights dimmed.",
            "e1-R1 source_found [] Fell asleep at 0100.",
            "e2-F summary [] Fever",
            "e2-D1 source_found [] Lola Dora febrile at 0330, T 37.8, chilling.",
            "e2-A1 source_found [] TSB done; paracetamol 500mg given per order.",
            "e2-A2 source_found [] anak na si Ramil at bedside, informed.",
        ],
        "checklist": [
            "allergies Allergies missing",
            "line_or_tube IV heplock, left hand missing",
            "medicine_due Cefuroxime 750 mg IV missing",
        ],
    },
    "demo-3": {
        "lines": [
            "e1-F summary [] Right hip pain",
            "e1-D1 source_found [] Complains of right hip pain, 6/10",
            "e1-A1 source_found [] Oxycodone 5mg PO given per MAR",
            "e1-R1 source_found [] Pain 3/10 at 1015",
            "e2-F summary [] Vital signs and oxygen therapy",
            "e2-D1 source_found [] T 100.2F, HR 96, BP 142/84, RR 18, SpO2 95% on 2L NC",
            "e2-D2 source_found [] Weight 176 lb this AM",
            "e3-F summary [] Mobility and fall safety",
            "e3-A1 source_found [] Ambulated 10 ft with walker and PT",
            "e3-A2 source_found [] SCDs on, bed alarm on, call light within reach",
            "e3-R1 source_found [] Tolerated the walking",
            "e4-F summary [] Family involvement",
            "e4-D1 source_found [] Daughter Linda at bedside",
            "e4-A1 source_found [] Updated on POC",
            "e5-F summary [] Orientation and mental status",
            "e5-D1 source_found [] Pt A&Ox4",
        ],
        "checklist": [
            "line_or_tube PIV, left forearm missing",
            "medicine_due Enoxaparin 40 mg SUBQ missing",
            "pending_test BMP missing",
            "fall_risk Fall risk covered",
        ],
    },
}


@NEEDS_RECORDINGS
@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c.key for c in CASES])
async def test_each_demo_note_drafts_from_the_committed_recordings(
    case: DemoCase, database_url: str
) -> None:
    job, _note = await replayed(case, database_url)
    assert job["status"] == "succeeded", job


@NEEDS_RECORDINGS
@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c.key for c in CASES])
async def test_the_replayed_drafts_keep_their_line_statuses_and_checklist(
    case: DemoCase, database_url: str
) -> None:
    _job, note = await replayed(case, database_url)
    assert what_a_tester_sees(note) == SNAPSHOT[case.key]
