"""The audit log on a real migrated database: one unbroken chain, whoever writes and when."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from nursing_core.db import create_engine
from nursing_core.domain.audit import (
    GENESIS,
    AuditEvent,
    AuditKind,
    AuditSource,
    NewAuditEvent,
    first_break,
)
from nursing_core.ports import AuditLog
from nursing_core.storage import tables
from nursing_core.storage.audit import (
    VIEW_WINDOW,
    MemoryAuditLog,
    PgAuditLog,
    append_event,
    check_chain,
    event_from_row,
    main,
    parse_expect,
    read_row,
)
from nursing_core.storage.testdb import fresh_database
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import build_world

START = datetime(2026, 12, 14, 8, 0, 0, 654321, tzinfo=UTC)
NURSE, OTHER, PATIENT = uuid4(), uuid4(), uuid4()


class MovableClock:
    def __init__(self) -> None:
        self.at = START

    def now(self) -> datetime:
        return self.at

    def forward(self, by: timedelta) -> None:
        self.at += by


def _view(
    actor: UUID = NURSE,
    subject: UUID | None = PATIENT,
    kind: AuditKind = AuditKind.PATIENT_VIEWED,
) -> NewAuditEvent:
    return NewAuditEvent(kind=kind, source=AuditSource.API, actor_id=actor, subject_id=subject)


def _edit(version: int = 2) -> NewAuditEvent:
    return NewAuditEvent(
        kind=AuditKind.NOTE_EDITED,
        source=AuditSource.API,
        actor_id=NURSE,
        encounter_id=uuid4(),
        subject_id=uuid4(),
        details={"version": version, "lines_changed": 1},
    )


async def _stored(engine: AsyncEngine) -> list[AuditEvent]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(tables.audit_event).order_by(tables.audit_event.c.seq))
        return [event_from_row(row) for row in rows]


@pytest.mark.asyncio
async def test_what_is_read_back_is_what_was_hashed(engine: AsyncEngine) -> None:
    log: AuditLog = PgAuditLog(engine, MovableClock())
    written = [
        await log.record(_edit()),
        await log.record(
            NewAuditEvent(
                kind=AuditKind.TOOL_CALLED,
                source=AuditSource.MCP,
                actor_id=None,
                details={"tool": "vitals_trend", "outcome": "ok", "docs": 0},
            )
        ),
    ]
    assert await _stored(engine) == written
    assert [event.seq for event in written] == [1, 2]
    assert first_break(written) is None


@pytest.mark.asyncio
async def test_update_delete_and_truncate_are_refused(engine: AsyncEngine) -> None:
    await PgAuditLog(engine, MovableClock()).record(_edit())
    for statement, action in (
        (update(tables.audit_event).values(actor_id=None), "UPDATE"),
        (tables.audit_event.delete(), "DELETE"),
        (text("TRUNCATE audit_event"), "TRUNCATE"),
    ):
        with pytest.raises(DBAPIError, match=rf"audit_event.*{action} not allowed"):
            async with engine.begin() as conn:
                await conn.execute(statement)
    assert len(await _stored(engine)) == 1


@pytest.mark.asyncio
async def test_parallel_writes_make_one_unbroken_chain(engine: AsyncEngine) -> None:
    log = PgAuditLog(engine, MovableClock())
    written = await asyncio.gather(*(log.record(_edit(n)) for n in range(20)))
    stored = await _stored(engine)
    assert [event.seq for event in stored] == list(range(1, 21))
    assert first_break(stored) is None
    assert sorted(written, key=lambda event: event.seq) == stored


@pytest.mark.asyncio
async def test_a_rolled_back_change_leaves_no_row_and_no_gap(engine: AsyncEngine) -> None:
    log = PgAuditLog(engine, MovableClock())
    await log.record(_edit(1))

    async def change_that_fails() -> None:
        async with engine.begin() as conn:
            assert (await append_event(conn, _edit(2), START)).seq == 2
            raise RuntimeError("the change failed after its row")

    with pytest.raises(RuntimeError, match="after its row"):
        await change_that_fails()
    assert (await log.record(_edit(3))).seq == 2
    stored = await _stored(engine)
    assert [event.details["version"] for event in stored] == [1, 3]
    assert first_break(stored) is None


@pytest.mark.asyncio
async def test_an_append_never_waits_on_a_row_someone_else_holds(engine: AsyncEngine) -> None:
    # A PIN check holds the person's row and then adds its own event. If an append holding the
    # chain's lock had to wait for that row (a foreign key would make it), both would wait for ever.
    world = await build_world(engine)
    log = PgAuditLog(engine, MovableClock())
    event = NewAuditEvent(
        kind=AuditKind.PATIENT_VIEWED,
        source=AuditSource.API,
        actor_id=world.nurse_id,
        encounter_id=world.encounter_id,
        subject_id=world.patient_id,
    )
    async with engine.begin() as holder:
        for table in (tables.app_user, tables.encounter, tables.patient):
            await holder.execute(select(table.c.id).with_for_update())
        async with asyncio.timeout(5):
            assert (await log.record(event)).seq == 1


@pytest.mark.asyncio
async def test_a_tampered_last_row_does_not_stop_the_log(engine: AsyncEngine) -> None:
    # The check reports it; the nurses' work goes on. The row holds a detail no event may have.
    log = PgAuditLog(engine, MovableClock())
    await log.record(_edit())
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_append_only"))
        await conn.execute(update(tables.audit_event).values(details={"note": "two words"}))
        await conn.execute(text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_append_only"))
    assert (await log.record(_edit())).seq == 2


@pytest.mark.asyncio
async def test_a_row_changed_into_no_event_is_named_by_the_check(engine: AsyncEngine) -> None:
    log = PgAuditLog(engine, MovableClock())
    for version in (1, 2, 3):
        await log.record(_edit(version))
    event = tables.audit_event
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_append_only"))
        await conn.execute(update(event).where(event.c.seq == 2).values(details={"note": "a b"}))
        await conn.execute(text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_append_only"))
    async with engine.connect() as conn:
        rows = (await conn.execute(select(event).order_by(event.c.seq))).all()
    assert first_break(read_row(row) for row in rows) == 2


@pytest.mark.asyncio
async def test_a_row_is_never_earlier_than_the_row_before_it(engine: AsyncEngine) -> None:
    # Two writers read the clock, then take the chain's lock in turn: the one that read it later
    # may append first. The second row then takes the first one's time, never an earlier one.
    for log, clock in _both_logs(engine):
        first = await log.record(_edit(1))
        clock.forward(-timedelta(seconds=1))
        assert (await log.record(_edit(2))).at == first.at
        clock.forward(-timedelta(seconds=1))
        seen = await log.record_view(_view())
        assert seen is not None
        assert seen.at == first.at


@pytest.mark.asyncio
async def test_second_view_inside_15_minutes_adds_nothing(engine: AsyncEngine) -> None:
    assert VIEW_WINDOW.total_seconds() == 15 * 60
    for log, clock in _both_logs(engine):
        first = await log.record_view(_view())
        assert first is not None
        clock.forward(VIEW_WINDOW - timedelta(microseconds=1))
        assert await log.record_view(_view()) is None
        clock.forward(timedelta(microseconds=1))
        again = await log.record_view(_view())
        assert again is not None
        assert again.prev_hash == first.hash


def _both_logs(engine: AsyncEngine) -> list[tuple[AuditLog, MovableClock]]:
    """The real log and the one tests and evals use: they must behave the same."""
    ours, theirs = MovableClock(), MovableClock()
    return [(PgAuditLog(engine, ours), ours), (MemoryAuditLog(theirs), theirs)]


@pytest.mark.asyncio
async def test_another_person_subject_or_kind_is_another_view(engine: AsyncEngine) -> None:
    views = [
        _view(),
        _view(actor=OTHER),
        _view(subject=OTHER),
        _view(kind=AuditKind.NOTE_VIEWED),
        _view(subject=None, kind=AuditKind.PATIENT_LIST_VIEWED),
    ]
    for log, _clock in _both_logs(engine):
        added = [await log.record_view(view) for view in views]
        assert [event.seq for event in added if event is not None] == [1, 2, 3, 4, 5]
        assert [await log.record_view(view) for view in views] == [None] * 5


@pytest.mark.asyncio
async def test_two_views_at_once_add_one_row(engine: AsyncEngine) -> None:
    log = PgAuditLog(engine, MovableClock())
    added = await asyncio.gather(*(log.record_view(_view()) for _ in range(8)))
    assert len([event for event in added if event is not None]) == 1
    assert len(await _stored(engine)) == 1


@pytest.mark.asyncio
async def test_only_a_view_may_be_left_out(engine: AsyncEngine) -> None:
    for log, _clock in _both_logs(engine):
        with pytest.raises(ValueError, match="not a view"):
            await log.record_view(_edit())


@pytest.mark.asyncio
async def test_both_logs_make_the_same_chain(engine: AsyncEngine) -> None:
    events = [_edit(1), _view(), _edit(2)]
    chains = [[await log.record(event) for event in events] for log, _ in _both_logs(engine)]
    assert chains[0] == chains[1]


@pytest.mark.asyncio
async def test_the_memory_log_keeps_its_events_in_order() -> None:
    log = MemoryAuditLog(MovableClock())
    await log.record(_edit(1))
    await log.record_view(_view())
    assert [event.kind for event in log.events] == [
        AuditKind.NOTE_EDITED,
        AuditKind.PATIENT_VIEWED,
    ]
    assert first_break(log.events) is None


@pytest.mark.asyncio
async def test_a_row_out_of_place_is_refused_by_the_database(engine: AsyncEngine) -> None:
    event = await PgAuditLog(engine, MovableClock()).record(_edit())
    values = event.model_dump() | {"details": event.details}
    with pytest.raises(DBAPIError, match="pk_audit_event"):
        async with engine.begin() as conn:
            await conn.execute(insert(tables.audit_event).values(values))
    with pytest.raises(DBAPIError, match="ck_audit_event_seq_positive"):
        async with engine.begin() as conn:
            await conn.execute(insert(tables.audit_event).values(values | {"seq": 0}))


# ---- the check: `check_chain` and `python -m nursing_core.storage.audit` ----


async def _fill(engine: AsyncEngine, count: int) -> list[AuditEvent]:
    log = PgAuditLog(engine, MovableClock())
    return [await log.record(_edit(version)) for version in range(1, count + 1)]


async def _as_owner(engine: AsyncEngine, *statements: str, drop_kind_check: bool = False) -> None:
    """Runs statements on the log with its guards off, as the table's owner, then puts them back."""
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_append_only"))
        if drop_kind_check:
            await conn.execute(
                text("ALTER TABLE audit_event DROP CONSTRAINT ck_audit_event_kind_values")
            )
        for statement in statements:
            await conn.execute(text(statement))
        await conn.execute(text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_append_only"))


@pytest.mark.asyncio
async def test_an_empty_log_is_ok(engine: AsyncEngine) -> None:
    report = await check_chain(engine)
    assert (report.rows, report.last_seq, report.last_hash, report.broken_at) == (
        0,
        0,
        GENESIS,
        None,
    )


@pytest.mark.asyncio
async def test_an_unchanged_log_is_ok(engine: AsyncEngine) -> None:
    written = await _fill(engine, 3)
    report = await check_chain(engine)
    assert (report.rows, report.last_seq, report.last_hash, report.broken_at) == (
        3,
        3,
        written[-1].hash,
        None,
    )


@pytest.mark.asyncio
async def test_a_changed_row_breaks_the_check(engine: AsyncEngine) -> None:
    await _fill(engine, 4)
    await _as_owner(engine, "UPDATE audit_event SET source = 'mcp' WHERE seq = 3")
    report = await check_chain(engine)
    assert report.broken_at == 3


@pytest.mark.asyncio
async def test_a_chain_cut_short_fails_against_a_known_head(engine: AsyncEngine) -> None:
    written = await _fill(engine, 5)
    head = (5, written[-1].hash)
    await _as_owner(engine, "DELETE FROM audit_event WHERE seq > 3")
    assert (await check_chain(engine)).broken_at is None  # a shorter chain is still a chain
    cut = await check_chain(engine, expect=head)
    assert cut.broken_at == 4
    assert (cut.rows, cut.last_seq) == (3, 3)


@pytest.mark.asyncio
async def test_a_known_head_that_matches_passes(engine: AsyncEngine) -> None:
    written = await _fill(engine, 3)
    assert (await check_chain(engine, expect=(3, written[-1].hash))).broken_at is None
    assert (await check_chain(engine, expect=(2, written[1].hash))).broken_at is None
    assert (await check_chain(engine, expect=(0, GENESIS))).broken_at is None


@pytest.mark.asyncio
async def test_a_row_number_below_zero_is_refused(engine: AsyncEngine) -> None:
    # The log starts at row 1: a caller that skipped `parse_expect` must not be told "ok".
    with pytest.raises(ValueError, match="row number"):
        await check_chain(engine, expect=(-1, "f" * 64))


@pytest.mark.asyncio
async def test_a_known_head_with_another_hash_breaks_at_that_row(engine: AsyncEngine) -> None:
    await _fill(engine, 3)
    assert (await check_chain(engine, expect=(2, "f" * 64))).broken_at == 2


@pytest.mark.asyncio
async def test_a_break_before_the_known_head_wins(engine: AsyncEngine) -> None:
    written = await _fill(engine, 4)
    await _as_owner(engine, "UPDATE audit_event SET source = 'mcp' WHERE seq = 2")
    assert (await check_chain(engine, expect=(4, written[-1].hash))).broken_at == 2


@pytest.mark.asyncio
async def test_a_known_head_mismatch_before_a_later_break_wins(engine: AsyncEngine) -> None:
    await _fill(engine, 4)
    await _as_owner(engine, "UPDATE audit_event SET source = 'mcp' WHERE seq = 4")
    assert (await check_chain(engine, expect=(2, "f" * 64))).broken_at == 2


@pytest.mark.asyncio
async def test_a_known_head_on_an_empty_log_names_the_first_row(engine: AsyncEngine) -> None:
    assert (await check_chain(engine, expect=(2, "a" * 64))).broken_at == 1


@pytest.mark.asyncio
async def test_a_log_longer_than_a_batch_checks_clean(engine: AsyncEngine) -> None:
    await _fill(engine, 7)
    report = await check_chain(engine, batch=3)
    assert (report.rows, report.last_seq, report.broken_at) == (7, 7, None)


@pytest.mark.asyncio
async def test_a_break_in_the_second_batch_is_named(engine: AsyncEngine) -> None:
    await _fill(engine, 7)
    await _as_owner(engine, "UPDATE audit_event SET source = 'mcp' WHERE seq = 5")
    report = await check_chain(engine, batch=3)
    assert report.broken_at == 5


@pytest.mark.asyncio
async def test_a_known_head_inside_a_later_batch_is_checked(engine: AsyncEngine) -> None:
    written = await _fill(engine, 7)
    assert (await check_chain(engine, batch=3, expect=(5, written[4].hash))).broken_at is None
    assert (await check_chain(engine, batch=3, expect=(5, "f" * 64))).broken_at == 5


@pytest.mark.asyncio
async def test_a_known_head_with_a_hash_that_cannot_be_genesis_on_row_zero_breaks(
    engine: AsyncEngine,
) -> None:
    await _fill(engine, 2)
    assert (await check_chain(engine, expect=(0, "a" * 64))).broken_at == 1


@pytest.mark.asyncio
async def test_a_tampered_row_wins_over_a_known_head_before_it(engine: AsyncEngine) -> None:
    written = await _fill(engine, 4)
    await _as_owner(engine, "UPDATE audit_event SET source = 'mcp' WHERE seq = 4")
    assert (await check_chain(engine, expect=(0, GENESIS))).broken_at == 4
    assert (await check_chain(engine, expect=(2, written[1].hash))).broken_at == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [0, -1])
async def test_a_batch_below_one_is_refused(engine: AsyncEngine, batch: int) -> None:
    with pytest.raises(ValueError, match="batch"):
        await check_chain(engine, batch=batch)


@pytest.mark.asyncio
async def test_the_whole_check_uses_one_connection(engine: AsyncEngine) -> None:
    await _fill(engine, 7)
    checkouts: list[int] = []
    event.listen(engine.sync_engine, "checkout", lambda *_: checkouts.append(1))
    report = await check_chain(engine, batch=3)
    assert (report.rows, len(checkouts)) == (7, 1)


def test_parse_expect_takes_a_head_and_the_empty_log() -> None:
    assert parse_expect(f"3:{'a' * 64}") == (3, "a" * 64)
    assert parse_expect(f"0:{GENESIS}") == (0, GENESIS)


@pytest.mark.parametrize(
    "value",
    [
        "0:" + "a" * 64,
        "-1:" + "a" * 64,
        "3:abc",
        "3:" + "A" * 64,
        "3" + "a" * 64,
        "",
        "x:" + "a" * 64,
    ],
)
def test_parse_expect_refuses_the_rest(value: str) -> None:
    with pytest.raises(ValueError, match="SEQ:HASH"):
        parse_expect(value)


@pytest.fixture
def sync_database(postgres_url: str, template_database: str) -> Iterator[str]:
    """A fresh migrated database for the tests of `main`, which runs its own event loop."""
    manager = fresh_database(postgres_url, template_database)
    loop = asyncio.new_event_loop()  # one loop for both ends, so the generator is not cut short
    try:
        url = loop.run_until_complete(manager.__aenter__())
        try:
            yield url
        finally:
            loop.run_until_complete(manager.__aexit__(None, None, None))
    finally:
        loop.close()


def _prepare[T](url: str, work: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    """Runs async `work` against the database on its own engine, outside any running loop."""

    async def run() -> T:
        engine = create_engine(url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_main_prints_ok_and_the_last_row(
    sync_database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    written = _prepare(sync_database, lambda engine: _fill(engine, 3))
    monkeypatch.setenv("DATABASE_URL", sync_database)
    assert main(["verify"]) == 0
    assert capsys.readouterr().out == f"ok: 3 rows, last 3:{written[-1].hash}\n"


def test_main_on_an_empty_log(
    sync_database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", sync_database)
    assert main(["verify"]) == 0
    assert capsys.readouterr().out == f"ok: 0 rows, last 0:{GENESIS}\n"


def test_main_without_a_database_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as stopped:
        main(["verify"])
    assert stopped.value.code == "DATABASE_URL is not set"


def test_main_checks_against_a_known_head(
    sync_database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    written = _prepare(sync_database, lambda engine: _fill(engine, 3))
    monkeypatch.setenv("DATABASE_URL", sync_database)
    assert main(["verify", "--expect", f"3:{written[-1].hash}"]) == 0
    assert capsys.readouterr().out.startswith("ok: 3 rows")
    assert main(["verify", "--expect", f"3:{'0' * 63}1"]) == 1
    assert capsys.readouterr().out == "broken at row 3\n"
    assert main(["verify", "--expect", f"4:{written[-1].hash}"]) == 1
    assert capsys.readouterr().out == "broken at row 4\n"


@pytest.mark.parametrize(
    "expect", ["", "3", "x:" + "a" * 64, "0:" + "a" * 64, "3:abc", "3:" + "A" * 64]
)
def test_a_malformed_expect_is_an_argument_error(
    expect: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused@127.0.0.1:1/unused")
    with pytest.raises(SystemExit) as stopped:
        main(["verify", "--expect", expect])
    assert stopped.value.code == 2
    assert "--expect" in capsys.readouterr().err


def test_a_negative_expect_is_an_argument_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused@127.0.0.1:1/unused")
    with pytest.raises(SystemExit) as stopped:
        main(["verify", "--expect=-1:" + "a" * 64])
    assert stopped.value.code == 2
    assert "--expect" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("statements", "drop_kind_check"),
    [
        pytest.param(
            ['UPDATE audit_event SET details = \'{"note": "two words"}\' WHERE seq = 2'],
            False,
            id="tampered-detail",
        ),
        pytest.param(
            ["UPDATE audit_event SET kind = 'made_up' WHERE seq = 2"], True, id="tampered-kind"
        ),
        pytest.param(
            ["UPDATE audit_event SET actor_id = gen_random_uuid() WHERE seq = 2"],
            False,
            id="changed-actor",
        ),
    ],
)
def test_main_names_a_row_that_was_changed_without_a_traceback(
    statements: list[str],
    drop_kind_check: bool,
    sync_database: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _prepare(sync_database, lambda engine: _fill(engine, 3))
    _prepare(
        sync_database,
        lambda engine: _as_owner(engine, *statements, drop_kind_check=drop_kind_check),
    )
    monkeypatch.setenv("DATABASE_URL", sync_database)
    assert main(["verify"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "broken at row 2\n"
    assert "Traceback" not in captured.err
