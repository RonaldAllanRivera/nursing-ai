"""The `handoffs` command, with every live service replaced: no network, no database, no key."""

import asyncio
import tempfile
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import nursing_evals.__main__ as main_module
import pytest
from nursing_core.domain.agent import AgentRequest, AgentTurn
from nursing_core.domain.errors import ProviderUnavailable
from nursing_evals.__main__ import main
from nursing_evals.handoffs import cli, live, recordings, runner
from nursing_evals.handoffs.money import reading_turns
from nursing_evals.handoffs.results import (
    HandoffConfig,
    HandoffResults,
    load_handoff_results,
    save_handoff_results,
)
from nursing_evals.money import FakeUsageRepository, UsageLedger

KEY = "sk-ant-test-0000"
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
NAMES = ("AI_MODE", "AI_MONTHLY_CAP_USD", "DATABASE_URL", "ANTHROPIC_API_KEY")


def _live_env(monkeypatch: pytest.MonkeyPatch, **changes: str | None) -> None:
    values: dict[str, str | None] = {
        "AI_MODE": "live",
        "AI_MONTHLY_CAP_USD": "5",
        "DATABASE_URL": "postgresql+asyncpg://user:pw@localhost/none",
        "ANTHROPIC_API_KEY": KEY,
        **changes,
    }
    for name, value in values.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


class _Services:
    """Stands in for the database and the live model. `answer` is asked for each turn, with the
    number of the call, from 1."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, kit: Any, tmp_path: Path) -> None:
        self.repo = FakeUsageRepository()
        self.out = tmp_path / "results"
        self.recordings = tmp_path / "recordings"
        self.requests: list[AgentRequest] = []
        self.keys: list[str] = []
        self.ledgers = 0

        def numbered(number: int) -> Any:
            return kit.answer(kit.line(f"Answer {number}", own=True))

        self.answer: Callable[[int], Any] = numbered
        outer = self

        class Model:
            async def turn(self, request: AgentRequest) -> AgentTurn:
                outer.requests.append(request)
                step = outer.answer(len(outer.requests))
                if isinstance(step, BaseException):
                    raise step
                return step

        @asynccontextmanager
        async def ledger(url: str, cap: Decimal) -> AsyncGenerator[UsageLedger]:
            self.ledgers += 1
            yield UsageLedger(self.repo, cap, lambda: NOW)

        def live_model(api_key: str, config: Any) -> Model:
            self.keys.append(api_key)
            return Model()

        monkeypatch.setattr(main_module, "_ledger", ledger)
        monkeypatch.setattr(live, "_live_model", live_model)

    def args(self, *extra: str, arm: str = "packed", cases: str = "SB-01") -> list[str]:
        return [
            "handoffs",
            "--arm",
            arm,
            "--cases",
            cases,
            "--out",
            str(self.out),
            "--recordings",
            str(self.recordings),
            *extra,
        ]

    def live(self, *extra: str, approve: str = "1", repeats: int = 3, **options: str) -> int:
        return main(
            self.args(
                "--live", "--approve-usd", approve, "--repeats", str(repeats), *extra, **options
            )
        )

    def saved(self) -> HandoffResults:
        (path,) = self.out.glob("*.json")
        return load_handoff_results(path)


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch, kit: Any, tmp_path: Path) -> _Services:
    _live_env(monkeypatch)
    return _Services(monkeypatch, kit, tmp_path)


# a live run ---------------------------------------------------------------------------------------


def test_a_finished_run_leaves_one_file(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert services.live("--label", "first try") == 0

    saved = services.saved()
    assert [r.failure for r in saved.records] == [None] * 3
    assert saved.finished_at is not None
    assert saved.label == "first try"
    assert saved.config.provider == "anthropic"
    assert [p.name for p in services.out.iterdir()] == [f"{saved.run_id}.json"]
    assert services.keys == [KEY]
    assert services.repo.log == ["hold 0.05", "record 0.001", "release"] * 3
    out = capsys.readouterr().out
    assert "expected: $" in out
    assert "handoffs: 3" in out
    assert "failures: 0" in out
    assert "cost: $0.0030" in out
    assert f"results: {services.out / saved.run_id}.json" in out


def test_what_a_live_run_recorded_replays_at_no_cost(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert services.live() == 0
    paid = services.saved()
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("a replay built a client or opened the database")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)
    monkeypatch.setattr(main_module, "_ledger", boom)
    monkeypatch.setattr(live, "_live_model", boom)
    services.out = services.out.parent / "replays"
    capsys.readouterr()

    assert main(services.args("--repeats", "3")) == 0

    replayed = services.saved()
    assert replayed.config.provider == "replay"
    assert replayed.finished_at is not None
    assert [r.draft for r in replayed.records] == [r.draft for r in paid.records]
    assert "cost: $0.0000" in capsys.readouterr().out


def test_a_replay_with_nothing_recorded_says_so(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(services.args()) == 0

    out = capsys.readouterr().out
    assert "needs a recorded run: claude-haiku-5-5/handoff-v1/packed/SB-01-r1" in out
    assert services.repo.log == []


def test_a_finished_handoff_is_on_disk_before_the_next_one_is_sent(
    services: _Services, kit: Any
) -> None:
    seen: list[tuple[int, object]] = []

    def answer(number: int) -> AgentTurn:
        if number > 1:
            saved = services.saved()
            seen.append((len(saved.records), saved.finished_at))
        return kit.answer()

    services.answer = answer

    assert services.live() == 0
    assert seen == [(1, None), (2, None)]


@pytest.mark.parametrize("how", ["cancelled", "crashed"])
def test_a_run_that_dies_keeps_the_handoffs_it_paid_for(
    services: _Services,
    kit: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    if how == "cancelled":

        def cancelled(number: int) -> Any:
            return asyncio.CancelledError() if number == 3 else kit.answer()

        services.answer = cancelled
    else:
        real = runner._tool_uses  # pyright: ignore[reportPrivateUsage]  # to break the third
        calls: list[int] = []

        def broken(*args: Any) -> Any:
            if services.requests:  # the estimate, which sends nothing, is left alone
                calls.append(1)
            if len(calls) == 3:
                raise RuntimeError("the audit log is wrong")
            return real(*args)

        monkeypatch.setattr(runner, "_tool_uses", broken)

    assert services.live() == 2

    saved = services.saved()
    assert len(saved.records) == 2
    assert saved.finished_at is None
    err = capsys.readouterr().err
    assert "after it began sending" in err
    assert f"2 handoffs are saved in {services.out / saved.run_id}.json" in err
    assert str(services.recordings) in err
    held = "0.0500" if how == "cancelled" else "0.0000"
    assert f"${held} stays held until it expires" in err


def test_a_failed_save_sends_nothing_more(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = save_handoff_results
    saves: list[int] = []

    def save(results: HandoffResults, directory: Path, *, new: bool = False) -> Path:
        saves.append(len(results.records))
        if len(saves) == 2:
            raise OSError("no space left on device")
        return real(results, directory, new=new)

    monkeypatch.setattr(live, "save_handoff_results", save)

    assert services.live() == 2

    assert len(services.requests) == 2
    assert len(services.saved().records) == 1
    assert services.repo.holds == {}
    err = capsys.readouterr().err
    assert "OSError" in err
    assert "$0.0020 billed" in err
    assert "1 handoff is saved in" in err
    assert "$0.0000 stays held" in err
    assert str(services.recordings) in err


def test_a_run_never_replaces_another_runs_file(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    services.out.mkdir(parents=True)
    other = services.out / "taken.json"
    other.write_text("another run's", encoding="utf-8")

    def taken(*args: object) -> str:
        return "taken"

    monkeypatch.setattr(runner, "make_handoff_run_id", taken)

    assert services.live() == 2

    assert other.read_text(encoding="utf-8") == "another run's"
    assert len(services.requests) == 1
    assert "no results file was saved" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("env", "extra", "why"),
    [
        ({}, [], "needs --approve-usd"),
        ({}, ["--approve-usd", "0.0001"], "passes the approved $0.0001"),
        ({"AI_MODE": "off"}, ["--approve-usd", "1"], "AI_MODE=live"),
        ({"AI_MODE": None}, ["--approve-usd", "1"], "AI_MODE"),
        ({"ANTHROPIC_API_KEY": None}, ["--approve-usd", "1"], "ANTHROPIC_API_KEY"),
        ({}, ["--approve-usd", "NaN"], "--approve-usd must be a finite amount"),
    ],
)
def test_a_live_run_without_approval_sends_nothing(
    services: _Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str | None],
    extra: list[str],
    why: str,
) -> None:
    _live_env(monkeypatch, **env)

    assert main(services.args("--live", *extra)) == 2

    assert why in capsys.readouterr().err
    assert services.keys == []
    assert services.repo.log == []
    assert not services.out.exists()


def test_a_run_past_the_cap_is_refused_before_the_first_call(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    services.repo.spent = Decimal("4.96")  # $0.04 left, and a hold is $0.05

    assert services.live() == 2

    assert "live run refused: SB-01-r1" in capsys.readouterr().err
    assert services.keys == []
    assert services.repo.log == []


def test_a_run_past_its_estimate_stops_and_needs_a_fresh_ok(
    services: _Services, kit: Any, capsys: pytest.CaptureFixture[str]
) -> None:

    def dear(number: int) -> Any:
        return kit.answer(cost_usd=Decimal("0.04"))

    services.answer = dear

    assert services.live() == 3

    assert len(services.requests) == 1
    saved = services.saved()
    assert saved.finished_at is not None
    assert [(r.failure or "").split(":")[0] for r in saved.records] == ["", "NotSent", "NotSent"]
    out = capsys.readouterr().out
    assert "SB-01-r2: NotSent: stopped: spend passed the estimate by half" in out
    assert "this run needs a fresh OK" in out


def test_an_answer_that_cannot_be_recorded_is_said_and_stops_the_run(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(recordings, "save_agent_recording", full)

    assert services.live() == 3

    assert len(services.requests) == 1
    out = capsys.readouterr().out
    assert "SB-01-r1: RecordingNotSaved: the answer could not be saved" in out
    assert "stopped: an answer could not be saved" in out
    assert "cost: $0.0010" in out


def test_a_kept_hold_is_said(
    services: _Services, kit: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    slow = ProviderUnavailable("the AI service did not answer in time")

    def first_slow(number: int) -> Any:
        return slow if number == 1 else kit.answer()

    services.answer = first_slow

    assert services.live() == 0

    out = capsys.readouterr().out
    assert "SB-01-r1: ProviderUnavailable" in out
    assert "1 handoff ended with no known bill: $0.0500 stays held until it expires" in out


def test_thinking_and_keys_are_in_no_file_and_on_no_line(
    services: _Services, kit: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    turns = reading_turns()
    thought = {"type": "thinking", "thinking": "A-PRIVATE-THOUGHT", "signature": "A-SIGNATURE"}

    def answer(number: int) -> Any:
        if number > len(turns):
            return RuntimeError(f"401 for key {KEY}: A-PRIVATE-THOUGHT")
        turn = turns[number - 1]
        return turn.model_copy(update={"blocks": [thought, *turn.blocks]})

    services.answer = answer

    assert services.live(arm="hand", repeats=2) == 0

    captured = capsys.readouterr()
    written = (
        b"".join(p.read_bytes() for p in services.out.parent.rglob("*") if p.is_file())
        + (captured.out + captured.err).encode()
    )
    assert b"CallFailed" in written
    for secret in (KEY, "A-PRIVATE-THOUGHT", "A-SIGNATURE"):
        assert secret.encode() not in written


def test_the_live_model_is_cores_for_the_chosen_model_and_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[str, str, str]] = []

    def model(key: Any, name: str, *, effort: str) -> str:
        built.append((key.get_secret_value(), name, effort))
        return "a model"

    monkeypatch.setattr(live, "AnthropicAgentModel", model)
    config = HandoffConfig(provider="anthropic", arm="hand", effort="low")

    live._live_model(KEY, config)  # pyright: ignore[reportPrivateUsage]  # the one real client

    assert built == [(KEY, "claude-haiku-5-5", "low")]


@pytest.mark.parametrize("folder", ["results", "recordings"])
def test_a_folder_that_cannot_be_written_is_found_before_a_client_is_built(
    services: _Services, capsys: pytest.CaptureFixture[str], folder: str
) -> None:
    blocked = services.out if folder == "results" else services.recordings
    blocked.write_text("not a folder", encoding="utf-8")

    assert services.live() == 2

    err = capsys.readouterr().err
    assert f"the {folder} folder can't be written" in err
    assert services.keys == []
    assert services.repo.log == []


def test_a_folder_that_takes_no_file_is_found_before_a_client_is_built(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(*args: object, **kwargs: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", refused)

    assert services.live() == 2

    assert "folder can't be written" in capsys.readouterr().err
    assert services.keys == []


def test_an_outage_stops_the_run_after_three_handoffs_and_says_what_is_held(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(number: int) -> Any:
        return ProviderUnavailable("the AI service is unavailable")

    services.answer = down

    assert services.live(repeats=5) == 3

    assert len(services.requests) == 3
    out = capsys.readouterr().out
    assert "3 handoffs in a row ended with no known bill" in out
    assert "$0.1500 stays held until it expires" in out


@pytest.mark.parametrize("fails", ["closing", "printing"])
def test_nothing_is_called_unsent_once_sending_began(
    services: _Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fails: str,
) -> None:
    if fails == "closing":

        @asynccontextmanager
        async def ledger(url: str, cap: Decimal) -> AsyncGenerator[UsageLedger]:
            yield UsageLedger(services.repo, cap, lambda: NOW)
            raise ConnectionError("password=hunter2")

        monkeypatch.setattr(main_module, "_ledger", ledger)
    else:

        def broken(*args: object) -> list[str]:
            raise RuntimeError("no")

        monkeypatch.setattr(live, "summary", broken)

    assert services.live() == 2

    err = capsys.readouterr().err
    assert "before it sent anything" not in err
    assert "after it began sending: $0.0030 billed" in err
    assert "$0.0000 stays held" in err
    assert "3 handoffs are saved in" in err
    assert "hunter2" not in err


def test_a_cap_left_is_only_for_a_dry_run(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert services.live("--cap-left", "1") == 2

    assert "--cap-left is for a dry run: add --dry-run" in capsys.readouterr().err
    assert services.repo.log == []


def test_the_held_amount_is_the_printed_one(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert services.live("--model", "claude-opus-5-5", repeats=1, approve="5") == 0

    out = capsys.readouterr().out
    held = services.repo.log[0].removeprefix("hold ")
    assert Decimal(held) > Decimal("0.05")
    assert f"held before each handoff: ${Decimal(held):.4f}" in out
    assert f"worst case: ${Decimal(held):.4f}" in out


# the dry run --------------------------------------------------------------------------------------


@pytest.mark.parametrize("arm", ["notes", "packed", "hand", "langgraph"])
def test_a_dry_run_needs_no_key_database_or_client(
    services: _Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arm: str,
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("a dry run built a client or opened the database")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)
    monkeypatch.setattr(main_module, "_ledger", boom)
    monkeypatch.setattr(live, "_live_model", boom)

    assert (
        main(
            [
                "handoffs",
                "--arm",
                arm,
                "--repeats",
                "3",
                "--live",
                "--dry-run",
                "--cap-left",
                "3.56",
                "--out",
                str(services.out),
            ]
        )
        == 0
    )

    out = capsys.readouterr().out
    assert "handoffs: 21" in out
    assert "expected: $" in out
    assert "worst case: $1.0500" in out
    assert "planned against --cap-left $3.56" in out
    assert "to approve this run: --approve-usd " in out
    assert not services.out.exists()


def test_the_printed_amount_to_approve_passes(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(services.args("--live", "--dry-run", "--repeats", "3")) == 0
    out = capsys.readouterr().out
    amount = out.split("--approve-usd ")[1].split(" ")[0]

    assert services.live(approve=amount) == 0


def test_a_dry_run_past_the_cap_is_refused(
    services: _Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(services.args("--live", "--dry-run", "--cap-left", "0.04")) == 2
    assert "refused: SB-01-r1" in capsys.readouterr().err


def test_a_dry_run_without_a_cap_says_it_was_not_checked(
    services: _Services, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AI_MONTHLY_CAP_USD")

    assert main(services.args("--live", "--dry-run")) == 0

    assert "the cap was not checked: pass --cap-left" in capsys.readouterr().out


# settings -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [["--dry-run"], ["--cap-left", "1"], ["--approve-usd", "1"], ["--expected-output-tokens", "9"]],
)
def test_a_live_option_without_live_is_refused(
    services: _Services, capsys: pytest.CaptureFixture[str], extra: Sequence[str]
) -> None:
    assert main(services.args(*extra)) == 2
    assert f"{extra[0]} is for a live run: add --live" in capsys.readouterr().err
    assert not services.out.exists()


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        (["--cases", "SB-99"], "unknown case id: SB-99"),
        (["--repeats", "9"], "bad settings"),
        (["--live", "--dry-run", "--model", "claude-nothing"], "refused"),
        (["--live", "--dry-run", "--expected-output-tokens", "0"], "--expected-output-tokens"),
    ],
)
def test_bad_settings_are_refused(
    services: _Services,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    why: str,
) -> None:
    assert main(services.args(*extra)) == 2
    assert why in capsys.readouterr().err
    assert services.repo.log == []


def test_a_run_writes_to_its_own_default_folders() -> None:
    args = main_module._parser().parse_args(  # pyright: ignore[reportPrivateUsage]  # the defaults
        ["handoffs", "--arm", "hand"]
    )

    assert args.out is None
    assert args.recordings.parts[-2:] == ("evals", "handoff_recordings")
    assert cli.default_out(live=True).parts[-2:] == ("evals", "handoff_results")
    assert cli.default_out(live=False).parts[-3:] == ("evals", "replays", "handoffs")
