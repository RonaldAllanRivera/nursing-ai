"""The command line's live path, with every service replaced: no network, no database, no key."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import nursing_evals.__main__ as cli
import pytest
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_evals.__main__ import main
from nursing_evals.batches import BatchAnswer, FakeBatchClient
from nursing_evals.echo import EchoProvider
from nursing_evals.money import FakeUsageRepository, UsageLedger
from nursing_evals.results import DraftSlot, RunConfig, load_results, make_run_id
from nursing_evals.runner import EvalProvider

KEY = "sk-ant-test-0000"
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
DRAFT = json.dumps(
    {
        "entries": [
            {
                "focus": {"text": "Pain", "source_quotes": [], "own_wording": True},
                "data": [],
                "action": [],
                "response": [],
            }
        ]
    }
)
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


def _answer(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
    return anthropic.types.Message.model_validate(
        {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": DRAFT}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }
    )


class _Services:
    """Stands in for the database, the batch client and the sync provider."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **client: Any) -> None:
        self.repo = FakeUsageRepository()
        self.client = FakeBatchClient(_answer, polls_before_ended=0, **client)
        self.keys: list[str] = []
        self.provider: EvalProvider | None = None

        @asynccontextmanager
        async def ledger(url: str, cap: Decimal) -> AsyncGenerator[UsageLedger]:
            yield UsageLedger(self.repo, cap, lambda: NOW)

        def batch_client(api_key: str) -> FakeBatchClient:
            self.keys.append(api_key)
            return self.client

        def sync_provider(api_key: str, config: Any) -> EvalProvider:
            self.keys.append(api_key)
            assert self.provider is not None
            return self.provider

        monkeypatch.setattr(cli, "_ledger", ledger)
        monkeypatch.setattr(cli, "_batch_client", batch_client)
        monkeypatch.setattr(cli, "_sync_provider", sync_provider)


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "run",
        "--provider",
        "anthropic",
        "--cases",
        "GC-02",
        "--out",
        str(tmp_path / "results"),
        "--recordings",
        str(tmp_path / "recordings"),
        *extra,
    ]


# the dry run --------------------------------------------------------------------------------------


def test_dry_run_makes_no_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)  # no key, no database, no mode

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("a dry run built a client or opened the database")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)
    monkeypatch.setattr(cli, "_ledger", boom)
    monkeypatch.setattr(cli, "_batch_client", boom)
    monkeypatch.setattr(cli, "_sync_provider", boom)
    code = main([*_args(tmp_path, "--dry-run", "--cap-left", "5")])
    out = capsys.readouterr().out
    assert code == 0
    assert "calls: 3" in out
    assert "expected: $" in out
    assert "worst case: $" in out
    assert "chunks: 1" in out
    assert not (tmp_path / "results").exists()  # a dry run keeps nothing either


def test_dry_run_plans_chunks_that_fit_the_cap_and_prices_a_batch_and_its_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    args = ["run", "--provider", "anthropic", "--dry-run", "--batch", "--judge", "--cap-left", "2"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "(batch (half price))" in out or "batch (half price)" in out
    assert "judge (claude-sonnet-5-5), kept apart" in out
    assert out.count("  chunk ") >= 2  # a $2 cap cuts the whole Opus run into several holds


def test_dry_run_without_a_cap_prices_but_does_not_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    assert main(_args(tmp_path, "--dry-run")) == 0
    assert "not planned" in capsys.readouterr().out


def test_dry_run_reads_the_cap_from_the_environment_when_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch, AI_MONTHLY_CAP_USD="5", DATABASE_URL=None, ANTHROPIC_API_KEY=None)
    assert main(_args(tmp_path, "--dry-run")) == 0
    assert "chunks: 1" in capsys.readouterr().out


def test_dry_run_refuses_a_plan_the_cap_cannot_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(_args(tmp_path, "--dry-run", "--cap-left", "0.10"))
    assert code == 2
    assert "refused" in capsys.readouterr().err


def test_a_dry_run_is_only_for_the_live_provider(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["run", "--provider", "fake", "--dry-run"]) == 2
    assert "--provider anthropic" in capsys.readouterr().err


# what a live run needs ----------------------------------------------------------------------------


def test_a_live_run_names_what_is_missing_and_never_prints_a_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch, AI_MONTHLY_CAP_USD=None, DATABASE_URL=None)
    assert main(_args(tmp_path, "--approve-usd", "1")) == 2
    err = capsys.readouterr().err
    assert "AI_MONTHLY_CAP_USD" in err
    assert "DATABASE_URL" in err
    assert KEY not in err
    assert "ANTHROPIC_API_KEY" not in err  # it is set, so it is not named


def test_live_run_refused_unless_ai_mode_is_live_at_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch, AI_MODE="mock")
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 2
    assert "AI_MODE=live" in capsys.readouterr().err
    assert services.keys == []


def test_a_live_run_needs_an_approved_amount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--batch")) == 2
    assert "--approve-usd" in capsys.readouterr().err
    assert services.client.created == []


def test_a_live_run_refuses_an_estimate_over_the_approved_amount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "0.0001")) == 2
    assert "passes the approved" in capsys.readouterr().err
    assert services.client.created == []
    assert services.repo.holds == {}


def test_a_retrieved_arm_is_refused_live_until_the_retriever_is_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    code = main(
        _args(tmp_path, "--prompt", "fdar-v2", "--glossary", "retrieved", "--approve-usd", "1")
    )
    assert code == 2
    assert "needs the glossary lane's retriever" in capsys.readouterr().err


def test_the_judge_runs_only_as_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    assert main(_args(tmp_path, "--judge", "--approve-usd", "1")) == 2
    assert "--batch" in capsys.readouterr().err


# a live run, end to end, over fakes ---------------------------------------------------------------


def test_a_live_batch_run_is_held_recorded_and_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 0
    out = capsys.readouterr().out
    assert "drafts: 3" in out
    assert services.keys == [KEY]
    assert len(services.client.created) == 1
    assert len(services.repo.recorded) == 3
    assert services.repo.holds == {}
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.finished_at is not None
    assert saved.batches[0].hold_id is not None
    assert KEY not in json.dumps(saved.model_dump(mode="json"))


def test_a_run_a_chat_died_in_is_resumed_from_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, crash_on_status=True)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 2
    assert "RuntimeError" in capsys.readouterr().err
    saved = next((tmp_path / "results").glob("*.json"))
    assert load_results(saved).finished_at is None
    services.client.crash_on_status = False
    code = main(
        [
            "resume",
            saved.stem,
            "--out",
            str(tmp_path / "results"),
            "--recordings",
            str(tmp_path / "recordings"),
        ]
    )
    assert code == 0
    assert load_results(saved).finished_at is not None
    assert len(services.client.created) == 1  # never a second batch
    assert len(services.repo.recorded) == 3
    assert services.repo.holds == {}


class _Frozen:
    """A clock that always says it is `NOW`."""

    @staticmethod
    def now(tz: object = None) -> datetime:
        return NOW


class _Billing:
    """A provider that bills each answer: the timing sample's live stand-in."""

    def __init__(self) -> None:
        self.calls = 0

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        self.calls += 1
        echoed = await EchoProvider().draft_fdar(request)
        generation = GenerationInfo(
            provider="anthropic",
            model="claude-opus-5-5",
            prompt_version="fdar-v1",
            input_tokens=1000,
            output_tokens=200,
            cost_usd=Decimal("0.01"),
            latency_ms=5,
        )
        return ProviderResult(output=echoed.output, generation=generation)


def test_a_live_timing_sample_is_held_and_recorded_as_it_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    provider = _Billing()
    services.provider = provider
    assert main(_args(tmp_path, "--latency-sample", "2", "--approve-usd", "1")) == 0
    assert "drafts: 2" in capsys.readouterr().out
    assert provider.calls == 2
    assert len(services.repo.recorded) == 2
    assert services.repo.holds == {}
    assert services.repo.log[0].startswith("hold ")


def test_a_live_run_never_leaves_a_saved_run_to_be_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_env(monkeypatch)
    _Services(monkeypatch)
    monkeypatch.setattr(cli, "datetime", _Frozen)
    config = RunConfig(provider="anthropic", batch=True, case_ids=("GC-02",))
    taken = tmp_path / "results" / f"{make_run_id(config, NOW)}.json"
    taken.parent.mkdir()
    taken.write_text("{}", encoding="utf-8")
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 2
    assert taken.read_text(encoding="utf-8") == "{}"


_HAIKU = ["--model", "claude-haiku-5-5", "--repeats", "5", "--batch", "--judge"]


async def _tight_cap() -> Decimal:
    """A cap that holds the drafts but not even one judge call after them."""
    from nursing_evals.cases import load_cases
    from nursing_evals.money import chunk_plan, estimate

    config = RunConfig(
        provider="anthropic",
        batch=True,
        model="claude-haiku-5-5",
        repeats=5,
        case_ids=("GC-02",),
    )
    got = await estimate(config, load_cases(), judge=True)
    assert got.judge is not None
    cap = got.usd_expected + min(p.usd_worst for p in got.judge.items) - Decimal("0.000001")
    chunk_plan(got, cap)  # the drafts fit
    return cap


def test_dry_run_refuses_a_judge_that_cannot_fit_after_the_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    cap = asyncio.run(_tight_cap())
    assert main(_args(tmp_path, "--dry-run", "--cap-left", str(cap), *_HAIKU)) == 2
    assert "judge" in capsys.readouterr().err


def test_a_live_run_refuses_a_judge_that_cannot_fit_before_any_draft_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cap = asyncio.run(_tight_cap())
    _live_env(monkeypatch, AI_MONTHLY_CAP_USD=str(cap))
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--approve-usd", "1", *_HAIKU)) == 2
    assert "judge" in capsys.readouterr().err
    assert services.client.created == []
    assert services.repo.log == []
    assert not (tmp_path / "results").exists()
