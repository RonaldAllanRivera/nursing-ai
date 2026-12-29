"""`python -m nursing_api.record_replays`: records the demo drafts from the live model, once.

This is the only code of the app that spends money on purpose. `--dry-run` prices the drafts it
would send, with no key and no call; recording needs `--approve-usd` at or above that estimate
(`make record-replays` shows the estimate, then asks for the typed word). It asks the model once
for each demo note (none that already replays, unless `--force`) and stops at the first failure.
The provider retries only a call that was never billed (a failed connection, a 429 or a 5xx),
never a timeout.
Each note goes through the real draft pipeline, so the request is the one the worker sends, and
the answer is saved where replay mode looks for it.

It prints the case key, what happened, the file name's first 12 characters and the cost, with
"(not recorded)" after a cost whose `ai_usage` row couldn't be written. Never a note, a draft, a
name, the API key, or an exception's text (a driver or SDK message can carry the URL or a header):
an error is shown as its class name only.
"""

import argparse
import asyncio
import contextlib
import json
import math
import os
import sys
from collections.abc import Sequence
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path

from nursing_core.clock import SystemClock
from nursing_core.db import create_engine
from nursing_core.demo import DEMO_SETUP, DemoCase, load_demo_cases
from nursing_core.domain.errors import BilledError, NotFound, ReplayMissing
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.domain.patient import PatientRecord
from nursing_core.pipeline.fdar import run_fdar_pipeline
from nursing_core.ports import LlmProvider
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS, request_params
from nursing_core.providers.pricing import cost_usd
from nursing_core.providers.replay import (
    RECORDINGS_DIR,
    ReplayProvider,
    replay_key,
    save_recording,
)
from nursing_core.storage.repositories import PgPatientRepository, PgUsageRepository
from pydantic import ValidationError
from sqlalchemy.exc import ProgrammingError

from .providers import ProviderFor, provider_factory
from .settings import Settings
from .usage import UsageRecorder

NOT_LIVE = "Not recording: AI_MODE must be live (run `make record-replays AI_MODE=live`)."
NO_KEY = "Not recording: ANTHROPIC_API_KEY is not set (put it in .env)."
NO_CAP = "Not recording: AI_MONTHLY_CAP_USD is not set."
NO_URL = "Not recording: DATABASE_URL is not set. Run `make up`, then try again."
NO_DATABASE = "Not recording: the database is not reachable. Run `make up`, then try again."
NOT_MIGRATED = "Not recording: the database has no tables yet. Run `make migrate`."
NO_APPROVAL = "Not recording: price it first (--dry-run), then pass --approve-usd."
UNSEEDED = "Not recording: the demo patients are not in the database. Run `make seed`."
INVALID = "Settings are invalid: check AI_MODE, AI_MONTHLY_CAP_USD and DB_PING_TIMEOUT_S."


class _Step:
    """The provider for one demo note: replays a recording if there is one, else asks the model.

    It keeps what the pipeline sent and what came back, so the caller can save it once the
    pipeline has accepted the answer.
    """

    def __init__(self, live: LlmProvider, out_dir: Path, force: bool) -> None:
        self._live = live
        self._out_dir = out_dir
        self._force = force
        self.request: DraftRequest | None = None
        self.answer: ProviderResult | None = None
        self.skipped = False

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        self.request = request
        if not self._force:
            try:
                replayed = await ReplayProvider(self._out_dir, DEMO_SETUP.model).draft_fdar(request)
            except ReplayMissing:
                pass
            else:
                self.skipped = True
                return replayed
        self.answer = await self._live.draft_fdar(request)
        return self.answer


class _Billed:
    """Sits inside the usage recorder and keeps what the model billed, before the row is written.

    A billed answer whose `ai_usage` row then can't be written is still money spent: the run
    shows it, and the total counts it.
    """

    def __init__(self, inner: LlmProvider) -> None:
        self._inner = inner
        self.generation: GenerationInfo | None = None
        self.failure: BilledError | None = None  # a billed failure raised by the provider

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        try:
            result = await self._inner.draft_fdar(request)
        except BilledError as error:
            self.generation, self.failure = error.generation, error
            raise
        self.generation = result.generation
        return result


def _money(amount: Decimal) -> str:
    return f"${amount:.6f}"


# the estimate -------------------------------------------------------------------------------------
# The eval runs' rule (`nursing_evals.money`, which this app doesn't depend on; a test holds the
# two together): about 3.5 characters a token, 30 percent more on Haiku, and an answer as long as
# the committed recordings' mean.

_CHARS_PER_TOKEN = Decimal("3.5")
_HAIKU_FACTOR = Decimal("1.3")


class _Unsent(Exception):
    """The request is built and priced instead of being sent."""


def _tokens(text: str) -> int:
    factor = _HAIKU_FACTOR if DEMO_SETUP.model.startswith("claude-haiku") else 1
    return math.ceil(Decimal(len(text)) / _CHARS_PER_TOKEN * factor)


def _answer_tokens() -> int:
    """The mean answer of the committed recordings (each counted by the model that wrote it), or
    the output ceiling when there is none to go by."""
    counts: list[Decimal] = []
    for path in sorted(RECORDINGS_DIR.glob("*.json")):
        generation = json.loads(path.read_text(encoding="utf-8"))["result"]["generation"]
        count = Decimal(int(generation["output_tokens"]))
        haiku = str(generation["model"]).startswith("claude-haiku")
        counts.append(count if haiku else count * _HAIKU_FACTOR)
    if not counts:
        return MAX_OUTPUT_TOKENS
    return round(sum(counts, Decimal(0)) / len(counts))


def _estimate(requests: Sequence[DraftRequest]) -> Decimal:
    """What sending these is expected to cost. The glossary block is cached: each distinct block
    is written once, at the write price, and read after. Rounded up, so the printed amount passes.
    """
    output = _answer_tokens()
    written: set[str] = set()
    total = Decimal(0)
    for request in requests:
        params = request_params(request, model=DEMO_SETUP.model, effort="medium")
        content = params["messages"][0]["content"]
        blocks = [{"text": content}] if isinstance(content, str) else content
        schema = json.dumps(params["output_config"]["format"]["schema"], sort_keys=True)
        tokens = _tokens(str(params["system"]) + "".join(str(b["text"]) for b in blocks) + schema)
        block = next((str(b["text"]) for b in blocks if "cache_control" in b), None)
        cached = 0 if block is None else min(_tokens(block), tokens)
        first = block is not None and block not in written
        if block is not None:
            written.add(block)
        total += cost_usd(
            DEMO_SETUP.model,
            tokens - cached,
            output,
            cache_creation_tokens=cached if first else 0,
            cache_read_tokens=0 if first else cached,
        )
    return total.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


class _Price:
    """The pricing step for one demo note: replays a recording, else keeps the request unsent."""

    def __init__(self, out_dir: Path, force: bool) -> None:
        self._out_dir = out_dir
        self._force = force
        self.unsent: DraftRequest | None = None

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        if not self._force:
            try:
                return await ReplayProvider(self._out_dir, DEMO_SETUP.model).draft_fdar(request)
            except ReplayMissing:
                pass
        self.unsent = request
        raise _Unsent


async def _to_send(
    cases: Sequence[DemoCase], records: Sequence[PatientRecord], out_dir: Path, force: bool
) -> list[DraftRequest]:
    """The requests a recording run would send, each built by the real draft pipeline."""
    requests: list[DraftRequest] = []
    for case, patient in zip(cases, records, strict=True):
        step = _Price(out_dir, force)
        with contextlib.suppress(_Unsent):
            await _draft(case, patient, step)
        if step.unsent is not None:
            requests.append(step.unsent)
    return requests


async def _draft(case: DemoCase, patient: PatientRecord, provider: LlmProvider) -> None:
    await run_fdar_pipeline(
        case.rough_note,
        patient,
        [],
        provider,
        DEMO_SETUP.prompt_version,
        glossary_whole=DEMO_SETUP.whole_glossary,
    )


async def _record(
    settings: Settings,
    provider_for: ProviderFor | None,
    out_dir: Path,
    force: bool,
    approved: Decimal | None,
) -> int:
    """Price the drafts, and record them unless `approved` is None (a dry run)."""
    engine = create_engine(settings.database_url)
    try:
        clock = SystemClock()
        patients = PgPatientRepository(engine, clock)
        usage = PgUsageRepository(engine)
        cases = load_demo_cases()
        try:
            async with asyncio.timeout(settings.db_ping_timeout_s):
                records: list[PatientRecord] = [
                    await patients.get_patient(case.patient_id) for case in cases
                ]
        except NotFound:
            print(UNSEEDED)
            return 1
        except ProgrammingError:
            print(NOT_MIGRATED)
            return 1
        except Exception:  # never shown: a driver's message can carry the host or the URL
            print(NO_DATABASE)
            return 1
        try:
            requests = await _to_send(cases, records, out_dir, force)
            estimate = _estimate(requests)
        except Exception as error:  # nothing was sent; only the class is shown
            print(f"Not recording: pricing stopped on {type(error).__name__}.")
            return 1
        if approved is None:
            noun = "draft" if len(requests) == 1 else "drafts"
            print(f"would send: {len(requests)} {noun}")
            print(f"estimate: ${estimate} (expected, not a ceiling; the cache write included)")
            print(f"to approve: APPROVE_USD={estimate}")
            return 0
        if estimate > approved:
            print(f"estimate: ${estimate}")
            print(f"Not recording: the estimate passes the approved ${approved}.")
            return 1
        make_provider = provider_factory(settings, usage, clock, provider_for)
        total, calls, code = Decimal(0), 0, 0
        for case, patient in zip(cases, records, strict=True):
            step, billed = None, None
            try:
                billed = _Billed(make_provider(patient))
                live = UsageRecorder(billed, usage, clock, None)
                step = _Step(live, out_dir, force)
                await _draft(case, patient, step)
                if step.skipped:
                    name = _name(step.request)
                    print(f"{case.key}: skipped (already recorded) {name} {_money(Decimal(0))}")
                    continue
                request, answer = step.request, step.answer
                if request is None or answer is None:
                    raise RuntimeError  # the pipeline always asks once; never saved blind
                save_recording(request, answer, out_dir, DEMO_SETUP.model)
                await ReplayProvider(out_dir, DEMO_SETUP.model).draft_fdar(request)  # a miss raises
            except Exception as error:
                # A billed answer the pipeline then refused is still money spent, and so is one
                # whose usage row couldn't be written.
                paid = None if billed is None else billed.generation
                shown = ""
                if paid is not None and billed is not None:
                    total, calls = total + paid.cost_usd, calls + 1
                    # The recorder wrote the row unless its write is what failed: the answer
                    # reached the step, or the provider's own billed failure came back out.
                    written = (step is not None and step.answer is not None) or (
                        error is billed.failure
                    )
                    shown = f" {_money(paid.cost_usd)}" + ("" if written else " (not recorded)")
                print(f"{case.key}: failed ({type(error).__name__}){shown}")
                code = 1
                break
            cost = answer.generation.cost_usd
            total, calls = total + cost, calls + 1
            print(f"{case.key}: recorded {_name(request)} {_money(cost)}")
        noun = "call" if calls == 1 else "calls"
        print(f"total: {_money(total)} over {calls} {noun}")
        return code
    finally:
        await engine.dispose()


def _name(request: DraftRequest | None) -> str:
    return "" if request is None else replay_key(request, DEMO_SETUP.model)[:12]


def _amount(text: str) -> Decimal:
    try:
        amount = Decimal(text)
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("a finite amount, 0 or more")
    return amount


def main(argv: Sequence[str] | None = None, *, provider_for: ProviderFor | None = None) -> int:
    """Record the demo drafts. `provider_for` replaces the live provider (tests only)."""
    parser = argparse.ArgumentParser(prog="record_replays", description=__doc__)
    parser.add_argument("--out", type=Path, default=RECORDINGS_DIR)
    parser.add_argument("--force", action="store_true", help="record all three again")
    parser.add_argument("--dry-run", action="store_true", help="price the drafts; send nothing")
    parser.add_argument(
        "--approve-usd", type=_amount, metavar="USD", help="the most the estimate may be"
    )
    args = parser.parse_args(argv)
    try:
        settings = Settings(database_url=os.environ.get("DATABASE_URL", ""))
    except ValidationError:
        # Never the error itself: pydantic echoes the offending value.
        print(INVALID)
        return 1
    key = settings.anthropic_api_key
    sending = not args.dry_run
    for refused, line in (
        (settings.ai_mode != "live", NOT_LIVE),
        (sending and (key is None or not key.get_secret_value()), NO_KEY),
        (sending and settings.ai_monthly_cap_usd is None, NO_CAP),
        (not settings.database_url, NO_URL),
        (sending and args.approve_usd is None, NO_APPROVAL),
    ):
        if refused:
            print(line)
            return 1
    approved = None if args.dry_run else args.approve_usd
    return asyncio.run(_record(settings, provider_for, args.out, args.force, approved))


if __name__ == "__main__":
    sys.exit(main())
