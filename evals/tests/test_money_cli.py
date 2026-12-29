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
from nursing_core.domain.errors import AiBudgetReached
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryMatch
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.seed import load_glossary
from nursing_core.ports import EmbeddingProvider, GlossaryRetriever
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
# The retrieved arm's search database is named by the environment only.
SEARCH_URL_NAME = "EVAL_GLOSSARY_DATABASE_URL"


@pytest.fixture(autouse=True)
def _no_search_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own search database never leaks into a test."""
    monkeypatch.delenv(SEARCH_URL_NAME, raising=False)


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


def _message(model: str, text: str, output_tokens: int) -> anthropic.types.Message:
    return anthropic.types.Message.model_validate(
        {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": output_tokens},
        }
    )


def _verdict(params: dict[str, Any]) -> str:
    """Every term the judge was asked about, read correctly."""
    content = params["messages"][0]["content"]
    asked = json.loads(content.split("<terms>\n", 1)[1].split("\n</terms>", 1)[0])
    terms = [{"term": t["term"], "verdict": "correct"} for t in asked]
    return json.dumps({"terms": terms, "violated_claims": []})


def _by_model(draft_tokens: int = 200, judge_tokens: int = 50) -> Any:
    """Drafts and verdicts, each from its own model, with answers of the given lengths."""

    def answer(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
        if params["model"] == "claude-sonnet-5-5":
            return _message("claude-sonnet-5-5", _verdict(params), judge_tokens)
        return _message(params["model"], DRAFT, draft_tokens)

    return answer


class _Services:
    """Stands in for the database, the batch client and the sync provider."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, answer: Any = _answer, **client: Any
    ) -> None:
        self.repo = FakeUsageRepository()
        self.client = FakeBatchClient(answer, polls_before_ended=0, **client)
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

    def __init__(self, cost: str = "0.01") -> None:
        self.calls = 0
        self.cost = Decimal(cost)

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        self.calls += 1
        echoed = await EchoProvider().draft_fdar(request)
        generation = GenerationInfo(
            provider="anthropic",
            model="claude-opus-5-5",
            prompt_version="fdar-v1",
            input_tokens=1000,
            output_tokens=200,
            cost_usd=self.cost,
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


# the stop rule at the end of the drafts and of the judge ------------------------------------------

_PROBE = ["--model", "claude-haiku-5-5", "--batch", "--judge", "--expected-output-tokens", "100"]


def test_one_chunk_that_bills_far_past_its_estimate_skips_the_judge_and_exits_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The review's probe: one Haiku chunk (every Haiku and Sonnet arm is one) whose answers run
    # to 15,000 tokens against the 100 expected, billed $0.0114 against $0.0002 (57 times). No
    # chunk comes after it, so only the run's end can stop it.
    _live_env(monkeypatch)
    services = _Services(monkeypatch, answer=_by_model(draft_tokens=15_000))
    code = main(_args(tmp_path, "--approve-usd", "5", *_PROBE))
    out = capsys.readouterr().out
    assert code == 3
    assert len(services.client.created) == 1  # the drafts' batch, and no judge batch
    assert all(r["params"]["model"] == "claude-haiku-5-5" for r in services.client.created[0])
    assert "chunks: 1" in out
    assert "drafts: billed $0.0114 against $0.0002 expected for what was sent" in out
    assert "drafts: stopped: spend passed the estimate by half" in out
    assert "this run needs a fresh OK" in out
    assert "the judge was not sent" in out
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.judge is None
    assert saved.judge_batches == []


def test_a_judge_that_bills_far_past_its_estimate_exits_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, answer=_by_model(judge_tokens=3500))
    code = main(_args(tmp_path, "--batch", "--judge", "--approve-usd", "5"))
    out = capsys.readouterr().out
    assert code == 3
    assert len(services.client.created) == 2  # the drafts, then the judge
    assert "judge: billed $" in out
    assert "this run needs a fresh OK" in out
    assert "drafts: billed $" not in out  # the drafts were within their estimate


def test_a_judged_run_within_its_estimate_prints_the_judge_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    _Services(monkeypatch, answer=_by_model())
    code = main(_args(tmp_path, "--batch", "--judge", "--approve-usd", "5"))
    out = capsys.readouterr().out
    assert code == 0
    assert "  judge chunk 1: " in out  # the plan, as the dry run prints it
    assert "judge: 3 verdicts, 0 failures, cost $" in out
    assert "fresh OK" not in out


def test_a_sync_run_that_bills_far_past_its_estimate_exits_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing(cost="1.00")  # each draft is expected at a few cents
    code = main(_args(tmp_path, "--approve-usd", "5"))
    out = capsys.readouterr().out
    assert code == 3
    assert "drafts: billed $3.0000" in out
    assert "this run needs a fresh OK" in out


def test_a_run_that_stopped_early_exits_3_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing()

    async def broken(job_id: object, generation: object, at: object) -> None:
        raise RuntimeError("the database went away")

    services.repo.record = broken  # type: ignore[method-assign]
    code = main(_args(tmp_path, "--approve-usd", "5"))
    out = capsys.readouterr().out
    assert code == 3
    assert "stopped: the usage ledger failed (RuntimeError)" in out
    assert "this run needs a fresh OK" in out


def test_a_resumed_run_that_billed_far_past_its_estimate_exits_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, answer=_by_model(draft_tokens=15_000), crash_on_status=True)
    assert main(_args(tmp_path, "--approve-usd", "5", *_PROBE)) == 2  # the chat died polling
    saved = next((tmp_path / "results").glob("*.json"))
    services.client.crash_on_status = False
    capsys.readouterr()
    args = ["--out", str(tmp_path / "results"), "--recordings", str(tmp_path / "recordings")]
    assert main(["resume", saved.stem, *args]) == 3
    out = capsys.readouterr().out
    assert "drafts: billed $" in out
    assert "this run needs a fresh OK" in out


# what the dry run tells the person who approves it ---------------------------------------------


def _approve_amount(out: str) -> str:
    line = next(ln for ln in out.splitlines() if "--approve-usd " in ln)
    return line.split("--approve-usd ", 1)[1].split()[0]


def test_dry_run_prints_the_amount_to_approve_and_that_amount_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    assert main(_args(tmp_path, "--dry-run", "--cap-left", "5", "--batch", "--judge")) == 0
    out = capsys.readouterr().out
    assert "drafts plus judge" in out
    amount = _approve_amount(out)
    _live_env(monkeypatch)
    _Services(monkeypatch, answer=_by_model())
    assert main(_args(tmp_path, "--batch", "--judge", "--approve-usd", amount)) == 0


def test_dry_run_says_which_cap_it_planned_against(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch, AI_MONTHLY_CAP_USD="5", DATABASE_URL=None, ANTHROPIC_API_KEY=None)
    assert main(_args(tmp_path, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "planned against the whole monthly cap ($5)" in out
    assert "--cap-left" in out  # how to plan against what this month has left
    assert main(_args(tmp_path, "--dry-run", "--cap-left", "2.50")) == 0
    out = capsys.readouterr().out
    assert "planned against --cap-left $2.50" in out
    assert "whole monthly cap" not in out


@pytest.mark.parametrize("cap", ["Infinity", "NaN", "-1", "0", "sNaN"])
def test_the_monthly_cap_must_be_a_finite_amount_above_zero(
    cap: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_env(monkeypatch, AI_MONTHLY_CAP_USD=cap)
    services = _Services(monkeypatch)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 2
    assert "AI_MONTHLY_CAP_USD must be" in capsys.readouterr().err
    assert main(_args(tmp_path, "--dry-run")) == 2
    assert "AI_MONTHLY_CAP_USD must be" in capsys.readouterr().err
    assert services.client.created == []


@pytest.mark.parametrize("flag", ["--approve-usd", "--cap-left"])
@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1"])
def test_an_amount_must_be_finite_and_not_below_zero(
    flag: str,
    amount: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    extra = ["--dry-run"] if flag == "--cap-left" else []
    assert main(_args(tmp_path, *extra, f"{flag}={amount}")) == 2
    assert f"{flag} must be" in capsys.readouterr().err
    assert services.client.created == []


@pytest.mark.parametrize("amount", ["0", "-20000", "16001", "99999999"])
def test_expected_output_tokens_must_be_at_least_1_and_within_the_models_ceiling(
    amount: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    code = main(
        _args(tmp_path, "--dry-run", "--cap-left", "5", f"--expected-output-tokens={amount}")
    )
    err = capsys.readouterr().err
    assert code == 2
    assert err.startswith("error: --expected-output-tokens must be")
    assert err.count("\n") == 1
    assert services.client.created == []


# an error after money was spent ---------------------------------------------------------------


def test_an_error_after_money_was_spent_is_not_called_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, answer=_by_model())

    async def judge_refused(*args: object, **kwargs: object) -> None:
        raise AiBudgetReached("the judge does not fit what the drafts left")

    monkeypatch.setattr(cli, "judge_batch", judge_refused)
    code = main(_args(tmp_path, "--batch", "--judge", "--approve-usd", "5"))
    err = capsys.readouterr().err
    assert code == 2
    assert "live run refused" not in err
    billed = sum((g.cost_usd for g, _ in services.repo.recorded), Decimal(0))
    assert billed > 0
    assert f"${billed:.4f} billed" in err
    saved = next((tmp_path / "results").glob("*.json"))
    assert str(saved) in err
    assert f"resume {saved.stem}" in err


def test_a_sync_run_whose_last_release_fails_saves_its_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing()

    async def broken(hold_id: object) -> None:
        raise RuntimeError("the database went away")

    services.repo.release = broken  # type: ignore[method-assign]
    assert main(_args(tmp_path, "--approve-usd", "5")) == 2
    err = capsys.readouterr().err
    saved = next((tmp_path / "results").glob("*.json"))
    records = load_results(saved).records
    assert [r.generation.cost_usd if r.generation else None for r in records] == [
        Decimal("0.01")
    ] * 3  # every billed answer kept its cost
    assert str(saved) in err
    assert "$0.0300 billed" in err
    assert "resume" not in err  # a synchronous run has nothing to resume
    assert "live run refused" not in err


def test_an_error_before_a_results_file_was_saved_says_where_to_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    _Services(monkeypatch)

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the provider's own words")

    monkeypatch.setattr(cli, "run_batch", broken)
    assert main(_args(tmp_path, "--batch", "--approve-usd", "1")) == 2
    err = capsys.readouterr().err
    assert "live run refused" not in err
    assert "stopped on RuntimeError after it began sending" in err
    assert "the provider's own words" not in err  # not ours to print
    assert "Console" in err


# the judge's end ----------------------------------------------------------------------------------


def test_a_judge_that_stops_on_a_ledger_error_exits_3_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, answer=_by_model())
    real_hold = services.repo.hold
    holds: list[object] = []

    async def judge_hold_fails(*args: Any, **kwargs: Any) -> Any:
        holds.append(args)
        if len(holds) > 1:  # the drafts' hold goes through; the judge's fails
            raise RuntimeError("the database went away")
        return await real_hold(*args, **kwargs)

    services.repo.hold = judge_hold_fails  # type: ignore[method-assign]
    code = main(_args(tmp_path, "--batch", "--judge", "--approve-usd", "5"))
    out = capsys.readouterr().out
    assert code == 3
    assert len(services.client.created) == 1  # the judge's batch was never created
    assert "judge: 0 verdicts, 3 failures" in out
    assert "judge BatchNotSent: stopped: the usage ledger failed (RuntimeError)" in out
    assert "judge: stopped: the usage ledger failed (RuntimeError)" in out
    assert "this run needs a fresh OK" in out


def _judge_line(out: str) -> str:
    return next(ln for ln in out.splitlines() if ln.startswith("judge ("))


def test_the_dry_run_judge_line_prices_repeat_1_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    haiku = ["--dry-run", "--model", "claude-haiku-5-5", "--batch", "--judge"]
    assert main(_args(tmp_path, *haiku, "--repeats", "5")) == 0
    five = capsys.readouterr().out
    assert main(_args(tmp_path, *haiku, "--repeats", "1")) == 0
    one = capsys.readouterr().out
    assert "calls: 15" in five
    assert "calls: 3" in one
    assert _judge_line(five) == _judge_line(one)  # the judge reads repeat 1 of five
    assert "3 calls" in _judge_line(five)


# which runs write recordings ----------------------------------------------------------------------


def _recorded(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "recordings").rglob("*.json"))


@pytest.mark.parametrize(
    "extra",
    [["--latency-sample", "2"], ["--cases", "GC-02"]],
    ids=["a timing sample", "a run of chosen cases"],
)
def test_a_partial_sync_run_keeps_its_records_but_writes_no_recordings(
    extra: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing()
    args = [a for a in _args(tmp_path, "--approve-usd", "5") if a not in ("--cases", "GC-02")]
    assert main([*args, *extra]) == 0
    capsys.readouterr()
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.records
    assert all(r.generation is not None for r in saved.records)
    assert _recorded(tmp_path) == []  # the arm's recordings are not replaced


def test_a_full_sync_run_and_a_batch_run_write_recordings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing(cost="0.0001")
    full = [a for a in _args(tmp_path, "--approve-usd", "5") if a not in ("--cases", "GC-02")]
    assert main([*full, "--model", "claude-haiku-5-5"]) == 0
    capsys.readouterr()
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert len(_recorded(tmp_path)) == len(saved.records) > 3  # every case, one file a slot
    batch = tmp_path / "batch"
    assert main(_args(batch, "--batch", "--approve-usd", "1")) == 0  # one case, as a batch
    assert len(_recorded(batch)) == 3


# a run's name ------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fake", "live", "timing sample"])
def test_a_run_keeps_the_label_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    services.provider = _Billing(cost="0.0001")
    extra = {
        "fake": ["--provider", "fake"],
        "live": ["--approve-usd", "1"],
        "timing sample": ["--approve-usd", "1", "--latency-sample", "1"],
    }[kind]
    assert main(_args(tmp_path, *extra, "--label", "first try")) == 0
    saved = next((tmp_path / "results").glob("*.json"))
    assert load_results(saved).label == "first try"


def test_a_batch_run_and_its_resume_keep_the_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, crash_on_status=True)
    args = _args(tmp_path, "--batch", "--approve-usd", "1", "--label", "first try")
    assert main(args) == 2
    saved = next((tmp_path / "results").glob("*.json"))
    assert load_results(saved).label == "first try"  # saved before the batch is created
    services.client.crash_on_status = False
    again = ["resume", saved.stem, "--out", str(tmp_path / "results")]
    assert main([*again, "--recordings", str(tmp_path / "recordings")]) == 0
    done = load_results(saved)
    assert done.finished_at is not None
    assert done.label == "first try"


# the retrieved glossary arm ----------------------------------------------------------------------

RETRIEVED = ("--prompt", "fdar-v2", "--glossary", "retrieved")
HILO = next(entry for entry in load_glossary().terms if entry.id == "G045")


class _Search:
    """Stands in for the glossary search over the database: finds hilo in every note, and keeps
    the database it was opened on, the model folder it was given and whether it was closed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.opened: list[str] = []
        self.closed = 0
        self.cache_dirs: list[Path] = []

        def embedder(cache_dir: Path) -> EmbeddingProvider | None:
            self.cache_dirs.append(cache_dir)
            return FakeEmbedder()

        @asynccontextmanager
        async def search(
            database_url: str, embedder: EmbeddingProvider
        ) -> AsyncGenerator[GlossaryRetriever]:
            self.opened.append(database_url)
            try:
                yield self
            finally:
                self.closed += 1

        monkeypatch.setattr(cli, "_embedder", embedder)
        monkeypatch.setattr(cli, "_glossary_search", search)

    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        return [GlossaryMatch(entry=HILO, legs=frozenset({"exact"}), score=1.0, spans=())]


def _no_model(cache_dir: Path) -> EmbeddingProvider | None:
    return None


def _one_error_line(err: str) -> str:
    assert err.startswith("error: ")
    assert err.count("\n") == 1
    return err


GLOSSARY_DB = "postgresql+asyncpg://glossary-only/db"


@pytest.mark.parametrize(
    "mode",
    [("--dry-run", "--cap-left", "5"), ("--batch", "--approve-usd", "1")],
    ids=["dry run", "live run"],
)
def test_a_retrieved_arm_needs_its_own_database_url_and_never_takes_database_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: tuple[str, ...],
) -> None:
    # DATABASE_URL names the ledger's database: the search replaces its database's glossary
    # table with this checkout's seed, so it is never pointed there without being asked.
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    search = _Search(monkeypatch)
    assert main(_args(tmp_path, *RETRIEVED, *mode)) == 2
    captured = capsys.readouterr()
    err = _one_error_line(captured.err)
    assert SEARCH_URL_NAME in err
    assert "--database-url" not in err
    assert "glossary table" in err
    assert "this checkout's seed" in err
    assert "embedding model" not in err  # the model is there
    assert "user:pw" not in captured.out + captured.err
    assert "calls:" not in captured.out
    assert search.opened == []
    assert services.keys == []
    assert services.client.created == []
    assert services.repo.holds == {}


def test_a_live_retrieved_run_without_the_embedding_model_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    search = _Search(monkeypatch)
    monkeypatch.setattr(cli, "_embedder", _no_model)
    models = tmp_path / "models"
    args = _args(tmp_path, *RETRIEVED, "--batch", "--approve-usd", "1")
    monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
    args += ["--embedding-cache-dir", str(models)]
    assert main(args) == 2
    err = _one_error_line(capsys.readouterr().err)
    assert "embedding model" in err
    assert str(models) in err
    assert SEARCH_URL_NAME not in err  # it was given
    assert services.keys == []
    assert services.client.created == []
    assert services.repo.holds == {}
    assert search.opened == []


@pytest.mark.parametrize(
    ("flag", "env", "expected"),
    [
        (None, None, "~/.cache/nursing-ai-models/intfloat--multilingual-e5-small"),
        (None, "/models/from-env", "/models/from-env"),
        ("/models/from-flag", "/models/from-env", "/models/from-flag"),
    ],
    ids=["default", "environment", "flag"],
)
def test_the_embedding_model_is_read_from_the_flag_the_environment_or_the_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str | None,
    env: str | None,
    expected: str,
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    if env is None:
        monkeypatch.delenv("EMBEDDING_CACHE_DIR", raising=False)
    else:
        monkeypatch.setenv("EMBEDDING_CACHE_DIR", env)
    search = _Search(monkeypatch)
    extra = [] if flag is None else ["--embedding-cache-dir", flag]
    url = "postgresql+asyncpg://glossary-only/db"
    monkeypatch.setenv(SEARCH_URL_NAME, url)
    args = _args(tmp_path, *RETRIEVED, "--dry-run", *extra)
    assert main(args) == 0
    assert "calls: 3" in capsys.readouterr().out
    assert search.cache_dirs == [Path(expected).expanduser()]
    assert search.opened == [url]
    assert search.closed == 1


def test_a_live_retrieved_batch_run_sends_what_the_search_found_and_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    search = _Search(monkeypatch)
    args = _args(tmp_path, *RETRIEVED, "--batch", "--approve-usd", "1")
    monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
    assert main(args) == 0
    assert "drafts: 3" in capsys.readouterr().out
    assert search.opened == [GLOSSARY_DB]  # never DATABASE_URL, the ledger's
    assert search.closed == 1
    (batch,) = services.client.created
    assert len(batch) == 3
    assert all(HILO.meanings[0].text in json.dumps(item["params"]) for item in batch)


class _Keeping(_Billing):
    """The billing stand-in, keeping every request it was sent."""

    def __init__(self) -> None:
        super().__init__(cost="0.0001")
        self.requests: list[DraftRequest] = []

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        self.requests.append(request)
        return await super().draft(slot, request)


def test_a_live_retrieved_sync_run_sends_what_the_search_found_and_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch)
    provider = _Keeping()
    services.provider = provider
    search = _Search(monkeypatch)
    url = "postgresql+asyncpg://glossary-only/db"
    monkeypatch.setenv(SEARCH_URL_NAME, url)
    args = _args(tmp_path, *RETRIEVED, "--approve-usd", "1")
    assert main(args) == 0
    assert "drafts: 3" in capsys.readouterr().out
    assert search.opened == [url]
    assert search.closed == 1
    assert [[g.term for g in r.glossary] for r in provider.requests] == [["hilo"]] * 3


def test_a_retrieved_run_closes_its_search_on_error_and_its_resume_searches_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)
    services = _Services(monkeypatch, crash_on_status=True)
    search = _Search(monkeypatch)
    args = _args(tmp_path, *RETRIEVED, "--batch", "--approve-usd", "1")
    monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
    assert main(args) == 2
    assert "RuntimeError" in capsys.readouterr().err
    assert (len(search.opened), search.closed) == (1, 1)
    saved = next((tmp_path / "results").glob("*.json"))
    services.client.crash_on_status = False
    again = ["resume", saved.stem, "--out", str(tmp_path / "results")]
    again += ["--recordings", str(tmp_path / "recordings")]
    # Its draft batch is still open: the drafts are built again, so the search is needed.
    monkeypatch.delenv(SEARCH_URL_NAME)
    assert main(again) == 2
    assert SEARCH_URL_NAME in _one_error_line(capsys.readouterr().err)
    monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
    with monkeypatch.context() as no_model:
        no_model.setattr(cli, "_embedder", _no_model)
        assert main(again) == 2
        assert "embedding model" in _one_error_line(capsys.readouterr().err)
    assert len(search.opened) == 1
    assert main(again) == 0
    assert (len(search.opened), search.closed) == (2, 2)
    assert search.opened[1] == GLOSSARY_DB
    assert load_results(saved).finished_at is not None
    assert len(services.client.created) == 1  # never a second batch


def test_a_judge_only_resume_of_a_retrieved_run_needs_no_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_env(monkeypatch)

    def judge_poll_dies(batch_id: str) -> None:
        if batch_id == "msgbatch_2":  # the drafts' batch is msgbatch_1
            raise RuntimeError("the chat died while polling the judge")

    services = _Services(monkeypatch, answer=_by_model(), on_status=judge_poll_dies)
    search = _Search(monkeypatch)
    args = _args(tmp_path, *RETRIEVED, "--batch", "--judge", "--approve-usd", "5")
    monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
    assert main(args) == 2
    capsys.readouterr()
    monkeypatch.delenv(SEARCH_URL_NAME)
    saved = next((tmp_path / "results").glob("*.json"))
    pending = load_results(saved)
    assert all(b.recorded for b in pending.batches)
    assert pending.judge_batches
    assert not all(b.recorded for b in pending.judge_batches)
    services.client.on_status = None

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("a resume with every draft batch recorded built a search")

    monkeypatch.setattr(cli, "_embedder", boom)
    monkeypatch.setattr(cli, "_glossary_search", boom)
    again = ["resume", saved.stem, "--out", str(tmp_path / "results")]
    assert main([*again, "--recordings", str(tmp_path / "recordings")]) == 0  # none named
    assert "judge: 3 verdicts, 0 failures" in capsys.readouterr().out
    assert search.opened == [GLOSSARY_DB]  # the run's own search only


@pytest.mark.parametrize("arm", ["none", "whole"])
def test_the_none_and_whole_arms_never_build_a_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arm: str
) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("an arm that searches nothing built a search")

    monkeypatch.setattr(cli, "_embedder", boom)
    monkeypatch.setattr(cli, "_glossary_search", boom)
    prompt = "fdar-v2" if arm == "whole" else "fdar-v1"
    assert main(_args(tmp_path, "--prompt", prompt, "--glossary", arm, "--dry-run")) == 0
    assert "calls: 3" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ("run", "--provider", "anthropic", "--dry-run", "--database-url", "{url}"),
        ("run", "--provider", "anthropic", "--dry-run", "--database-url={url}"),
        ("resume", "--database-url", "{url}", "some-run"),
    ],
    ids=["run", "run with =", "resume, before the run id"],
)
def test_the_search_database_is_not_taken_from_the_command_line(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    # A command line shows in `ps`; an old one is refused without repeating its password.
    url = "postgresql+asyncpg://admin:S3CRETword@localhost/db"
    with pytest.raises(SystemExit) as stopped:
        main([part.format(url=url) for part in argv])
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert "S3CRET" not in captured.out + captured.err
    assert "--database-url" in captured.err
    assert SEARCH_URL_NAME in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ("--database-url", "{url}", "run", "--provider", "fake"),
        ("run", "--provider", "fake", "--database-url {url}"),
        ("--database-url={url}", "run", "--provider", "fake"),
        ("run", "--provider", "fake", "--database-url", "-{url}"),
    ],
    ids=["before the subcommand", "one word", "before, with =", "a value starting with -"],
)
def test_an_old_search_database_flag_is_refused_wherever_it_stands(
    capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    url = "postgresql+asyncpg://admin:S3CRETword@localhost/db"
    with pytest.raises(SystemExit) as stopped:
        main([part.format(url=url) for part in argv])
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert "S3CRET" not in captured.out + captured.err
    assert SEARCH_URL_NAME in captured.err


@pytest.mark.parametrize(
    ("extra", "shown"),
    [
        (("--cases", "GC-01,", "GC-S3CRET"), "1 other word not shown"),
        (("-dpostgresql://admin:S3CRET@localhost/db",), "1 other word not shown"),
        (("--nope=S3CRET",), "--nope"),
        (("--nope", "S3CRET", "-S3CRET"), "--nope (2 other words not shown)"),
    ],
    ids=["a stray word", "a short flag with its value", "a flag with =", "a flag and words"],
)
def test_an_unknown_argument_is_refused_without_showing_its_value(
    capsys: pytest.CaptureFixture[str], extra: tuple[str, ...], shown: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["run", "--provider", "fake", *extra])
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert "S3CRET" not in captured.out + captured.err
    assert "unrecognized arguments: " in captured.err
    assert shown in captured.err


# a database URL never reaches an error line -----------------------------------------------------

# A password with an unencoded "@" leaves its tail where the port goes; SQLAlchemy's error about
# that port quotes it.
BAD_URL = "postgresql+asyncpg://admin:p@ss:S3CRETword@localhost/db"


def _fake_model(cache_dir: Path) -> EmbeddingProvider | None:
    return FakeEmbedder()


def _resume_of_an_open_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *arm: str,
) -> list[str]:
    """Save a batch run of the arm whose draft batch is still open; return its resume command."""
    with monkeypatch.context() as first:
        _Services(first, crash_on_status=True)
        _Search(first)
        assert main(_args(tmp_path, *arm, "--batch", "--approve-usd", "1")) == 2
    capsys.readouterr()
    saved = next((tmp_path / "results").glob("*.json"))
    resume_args = ["resume", saved.stem, "--out", str(tmp_path / "results")]
    return [*resume_args, "--recordings", str(tmp_path / "recordings")]


@pytest.mark.parametrize("command", ["dry run", "live run", "resume"])
def test_a_malformed_search_database_url_prints_none_of_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    _live_env(monkeypatch)
    if command == "resume":
        monkeypatch.setenv(SEARCH_URL_NAME, GLOSSARY_DB)
        argv = _resume_of_an_open_run(tmp_path, monkeypatch, capsys, *RETRIEVED)
    elif command == "dry run":
        argv = _args(tmp_path, *RETRIEVED, "--dry-run", "--cap-left", "5")
    else:
        argv = _args(tmp_path, *RETRIEVED, "--batch", "--approve-usd", "1")
    services = _Services(monkeypatch)
    monkeypatch.setattr(cli, "_embedder", _fake_model)  # the real search, over the fake model
    monkeypatch.setenv(SEARCH_URL_NAME, BAD_URL)
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "S3CRET" not in captured.out + captured.err
    assert "ValueError" in _one_error_line(captured.err)
    assert services.client.created == []
    assert services.repo.holds == {}


@pytest.mark.parametrize("command", ["run", "resume"])
def test_a_malformed_ledger_database_url_prints_none_of_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    _live_env(monkeypatch)
    if command == "resume":
        argv = _resume_of_an_open_run(tmp_path, monkeypatch, capsys)
    else:
        argv = _args(tmp_path, "--batch", "--approve-usd", "1")
    monkeypatch.setenv("DATABASE_URL", BAD_URL)

    def no_client(api_key: str) -> None:
        raise AssertionError("a client was made for a database that can't be opened")

    monkeypatch.setattr(cli, "_batch_client", no_client)
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "S3CRET" not in captured.out + captured.err
    assert "ValueError" in _one_error_line(captured.err)
