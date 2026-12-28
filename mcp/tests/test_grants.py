# ruff: noqa: ASYNC240
"""The grant commands and the opener, on a seeded database."""

import asyncio
import functools
import io
import os
import stat
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from nursing_core.clock import FixedClock
from nursing_core.demo import DEMO_FACILITIES
from nursing_core.domain.errors import NotFound
from nursing_core.domain.facility import FacilityProfile
from nursing_core.domain.shifts import ShiftRef, shift_choices
from nursing_core.domain.users import Role
from nursing_core.storage import tables
from nursing_core.storage.accounts import PgUserRepository
from nursing_core.storage.grants import GrantRefused, PgGrantRepository
from nursing_mcp.__main__ import main, run
from nursing_mcp.grants import (
    TokenFileError,
    pick_shift,
    read_token,
    token_path,
    write_token,
)
from nursing_mcp.toolboxes import ToolboxOpener
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.asyncio

# The same demo night the seeded template is made at (see conftest.py).
NOW = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)
PH_RECORD = "SYN-PH-0012"
US_RECORD = "SYN-US-0004"


async def _run(engine: AsyncEngine, clock: FixedClock, *argv: str) -> str:
    out = io.StringIO()
    await run(argv, engine, clock, out)
    return out.getvalue()


async def test_grant_by_persona_and_by_email_writes_a_private_token(
    engine: AsyncEngine, clock: FixedClock, token_file: Path
) -> None:
    said = await _run(engine, clock, "grant", "--as", "sn", "--patient", PH_RECORD)
    assert "grant " in said
    assert "ends 12 Nov 2026 20:00 (Asia/Manila)" in said
    assert str(token_file) in said
    token = token_file.read_text().strip()
    assert token
    assert token not in said
    grants = await PgGrantRepository(engine, clock).list_grants()
    assert len(grants) == 1
    assert grants[0].caller.role is Role.STAFF_NURSE
    users = PgUserRepository(engine)
    await users.invite(
        "Casey.Nurse@Example.test", Role.STAFF_NURSE, "ph-demo", None, now=clock.now()
    )
    async with engine.begin() as conn:
        await conn.execute(
            update(tables.app_user)
            .where(tables.app_user.c.email == "casey.nurse@example.test")
            .values(google_sub="sub-casey")
        )
    await _run(engine, clock, "grant", "--as", "CASEY.nurse@example.test", "--patient", PH_RECORD)
    assert len(await PgGrantRepository(engine, clock).list_grants()) == 2


async def test_the_token_is_never_printed(
    engine: AsyncEngine,
    clock: FixedClock,
    token_file: Path,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    said = await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD)
    token = read_token(token_file)
    assert token not in said
    listing = await _run(engine, clock, "grants")
    assert token not in listing
    monkeypatch.setenv("DATABASE_URL", database_url)
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(
        lambda: main(
            ["grant", "--as", "SN", "--patient", PH_RECORD],
            stdout=out,
            stderr=err,
            clock=clock,
        )
    )
    assert code == 0
    newest = read_token(token_file)
    assert newest != token  # a second grant was really issued
    assert len(await PgGrantRepository(engine, clock).list_grants()) == 2
    seen = capsys.readouterr()
    assert err.getvalue() == ""
    for text in (out.getvalue(), err.getvalue(), seen.out, seen.err):
        assert newest not in text
        assert token not in text


async def _in_thread(call: Callable[[], int]) -> int:
    return await asyncio.to_thread(call)


async def test_main_exit_codes_and_one_line_refusals(
    engine: AsyncEngine,
    clock: FixedClock,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(lambda: main(["grants"], stdout=out, stderr=err, clock=clock))
    assert (code, err.getvalue()) == (2, "DATABASE_URL is not set\n")
    monkeypatch.setenv("DATABASE_URL", database_url)
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(
        lambda: main(
            ["grant", "--as", "SN", "--patient", "NOPE"], stdout=out, stderr=err, clock=clock
        )
    )
    assert code == 2
    assert err.getvalue().count("\n") == 1
    assert "Traceback" not in err.getvalue()
    assert out.getvalue() == ""
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(lambda: main(["grants"], stdout=out, stderr=err, clock=clock))
    assert (code, out.getvalue()) == (0, "no grants\n")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody:pw@127.0.0.1:1/none")
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(lambda: main(["grants"], stdout=out, stderr=err, clock=clock))
    assert (code, err.getvalue()) == (2, "the database could not be reached\n")


async def test_the_file_is_private(
    engine: AsyncEngine, clock: FixedClock, token_file: Path
) -> None:
    token_file.parent.mkdir(parents=True)
    token_file.write_text("old")
    token_file.chmod(0o644)
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD)
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert token_file.read_text() != "old\n"
    assert [p.name for p in token_file.parent.iterdir()] == [token_file.name]  # no temp left


async def test_a_new_folder_is_private(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "token"
    write_token("secret", target)
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert read_token(target) == "secret"


async def test_the_token_file_must_hold_a_token(tmp_path: Path, token_file: Path) -> None:
    assert token_path() == token_file
    with pytest.raises(TokenFileError, match="no token file"):
        read_token()
    token_file.parent.mkdir(parents=True)
    token_file.write_text("\n")
    with pytest.raises(TokenFileError, match="empty"):
        read_token()
    token_file.write_text("abc\n")
    assert read_token() == "abc"
    unreadable = tmp_path / "folder"
    unreadable.mkdir()
    with pytest.raises(TokenFileError, match="cannot be read"):
        read_token(unreadable)


async def test_the_default_path_is_under_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("NURSING_MCP_TOKEN_FILE")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert token_path() == tmp_path / ".config" / "nursing-ai" / "mcp-token"


async def test_write_failure_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk"):
        write_token("t", tmp_path / "token")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("hours", ["0", "13"])
async def test_hours_zero_and_thirteen_are_refused(
    engine: AsyncEngine, clock: FixedClock, hours: str
) -> None:
    with pytest.raises(GrantRefused, match="hours"):
        await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD, "--hours", hours)
    assert await PgGrantRepository(engine, clock).list_grants() == []


async def test_hours_set_the_end(engine: AsyncEngine, clock: FixedClock) -> None:
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD, "--hours", "3")
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    assert grant.expires_at == NOW + timedelta(hours=3)


async def test_other_facility_unknown_record_and_invited_are_refused(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    with pytest.raises(GrantRefused):  # the US nurse, a Manila patient
        await _run(engine, clock, "grant", "--as", "EC", "--patient", PH_RECORD)
    with pytest.raises(GrantRefused):
        await _run(engine, clock, "grant", "--as", "SN", "--patient", "NO-SUCH-1")
    await PgUserRepository(engine).invite(
        "new@example.test", Role.STAFF_NURSE, "ph-demo", None, now=clock.now()
    )
    with pytest.raises(GrantRefused, match="not active"):
        await _run(engine, clock, "grant", "--as", "new@example.test", "--patient", PH_RECORD)
    assert await PgGrantRepository(engine, clock).list_grants() == []
    await _run(
        engine, clock, "grant", "--as", "VL", "--patient", US_RECORD
    )  # the admin, any facility


async def test_shift_picks_the_current_then_the_previous_then_the_next(
    engine: AsyncEngine, clock: FixedClock
) -> None:
    ph = next(f for f in DEMO_FACILITIES if f.key == "ph-demo")
    codes = [s.code for s in ph.shifts]
    assert len(codes) == 3
    picked = {code: pick_shift(code, NOW, ph) for code in codes}
    for code, shift in picked.items():
        assert shift.code == code
    with pytest.raises(GrantRefused, match="no shift"):
        pick_shift("zz", NOW, ph)
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD, "--shift", codes[0])
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    assert grant.caller.shift.code == codes[0]


async def test_a_code_shared_by_two_of_the_three_prefers_the_previous() -> None:
    us = next(f for f in DEMO_FACILITIES if f.key == "us-demo")
    previous, current, following = shift_choices(NOW, us)
    assert previous.code == following.code != current.code  # two shifts a day
    assert pick_shift(current.code, NOW, us) == current
    assert pick_shift(previous.code, NOW, us) == previous  # not the next day's


async def test_the_current_shift_comes_first_when_codes_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No real profile repeats a code in all three choices, so the choices are made up here.
    ph = next(f for f in DEMO_FACILITIES if f.key == "ph-demo")
    base = shift_choices(NOW, ph)
    same = [s.model_copy(update={"code": "X"}) for s in base]

    def choices(order: list[ShiftRef]) -> Callable[[datetime, FacilityProfile], list[ShiftRef]]:
        return lambda _now, _facility: order

    monkeypatch.setattr("nursing_mcp.grants.shift_choices", choices(same))
    assert pick_shift("x", NOW, ph) is same[1]
    monkeypatch.setattr("nursing_mcp.grants.shift_choices", choices([same[0], same[2], same[1]]))
    assert pick_shift("X", NOW, ph) is same[2]  # whichever is in the middle is the current one


async def test_grants_lists_and_revoke_ends(engine: AsyncEngine, clock: FixedClock) -> None:
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD, "--hours", "1")
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    listing = await _run(engine, clock, "grants")
    assert str(grant.id) in listing
    assert "SN staff_nurse" in listing
    assert PH_RECORD in listing
    assert "active" in listing
    said = await _run(engine, clock, "revoke", str(grant.id))
    assert said == f"revoked {grant.id}\n"
    assert "revoked" in await _run(engine, clock, "grants")
    later = FixedClock(NOW + timedelta(hours=2))
    assert "revoked" in await _run(engine, later, "grants")
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD, "--hours", "1")
    assert "expired" in await _run(engine, later, "grants")
    with pytest.raises(NotFound, match="no such grant"):
        await _run(engine, clock, "revoke", str(UUID(int=7)))


async def test_a_revoked_grant_stops_the_next_call(
    engine: AsyncEngine, clock: FixedClock, token_file: Path
) -> None:
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD)
    token = read_token(token_file)
    opener = ToolboxOpener(engine, clock)
    toolbox = await opener(token)
    assert toolbox.specs
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    await PgGrantRepository(engine, clock).revoke(grant.id)
    with pytest.raises(GrantRefused):
        await opener(token)
    with pytest.raises(GrantRefused):
        await opener("not-a-token")


async def test_one_grant_keeps_one_redaction_session(
    engine: AsyncEngine, clock: FixedClock, token_file: Path
) -> None:
    await _run(engine, clock, "grant", "--as", "SN", "--patient", PH_RECORD)
    token = read_token(token_file)
    opener = ToolboxOpener(engine, clock)
    sessions = opener._sessions  # pyright: ignore[reportPrivateUsage]
    first = await opener(token)
    await first.call("patient_summary", {})
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    kept = sessions[grant.id]
    second = await opener(token)
    await second.call("patient_summary", {})
    assert sessions[grant.id] is kept  # the second open did not start a new one
    await _run(engine, clock, "grant", "--as", "GV", "--patient", PH_RECORD)
    other_token = read_token(token_file)
    answer = await (await opener(other_token)).call("patient_summary", {})
    assert answer.error is None, answer
    assert len(sessions) == 2
    (other,) = (g for g in await PgGrantRepository(engine, clock).list_grants() if g.id != grant.id)
    assert sessions[other.id] is not kept
    assert await _audit_count(engine) == 3


async def _audit_count(engine: AsyncEngine) -> int:
    async with engine.begin() as conn:
        found = (
            await conn.execute(
                select(tables.audit_event.c.kind).where(tables.audit_event.c.kind == "tool_called")
            )
        ).all()
    return len(found)


async def test_a_token_file_that_cannot_be_written_is_reported_with_the_grant(
    engine: AsyncEngine,
    clock: FixedClock,
    token_file: Path,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file.mkdir(parents=True)  # the path is a folder: the file can't replace it
    monkeypatch.setenv("DATABASE_URL", database_url)
    out, err = io.StringIO(), io.StringIO()
    code = await _in_thread(
        lambda: main(
            ["grant", "--as", "SN", "--patient", PH_RECORD], stdout=out, stderr=err, clock=clock
        )
    )
    (grant,) = await PgGrantRepository(engine, clock).list_grants()
    assert code == 2
    assert out.getvalue() == ""
    line = err.getvalue()
    assert line.count("\n") == 1
    assert "could not be written" in line
    assert f"revoke {grant.id}" in line
    assert "database" not in line


async def test_a_bad_command_line_is_one_line_and_exit_two(
    clock: FixedClock, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (["frobnicate"], ["grant", "--as", "SN"], ["revoke", "not-an-id"]):
        out, err = io.StringIO(), io.StringIO()
        code = await _in_thread(functools.partial(main, argv, stdout=out, stderr=err, clock=clock))
        assert code == 2
        assert out.getvalue() == ""
        assert err.getvalue().count("\n") == 1
    assert capsys.readouterr() == ("", "")  # nothing reached the real streams
    out, err = io.StringIO(), io.StringIO()
    assert main(["--help"], stdout=out, stderr=err, clock=clock) == 0
    assert "usage:" in out.getvalue()
    assert err.getvalue() == ""
