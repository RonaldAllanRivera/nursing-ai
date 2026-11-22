"""A $0 stand-in for the model: it quotes the note back, so a run needs no network or key."""

import re
from decimal import Decimal

from nursing_core.domain.model_output import (
    DraftRequest,
    ModelFdarDraft,
    ModelFdarEntry,
    ModelLine,
    ProviderResult,
)
from nursing_core.domain.notes import GenerationInfo

from nursing_evals.results import DraftSlot

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
_CLAUSE_END = re.compile(r"[,;.!?\n]")


def _line(text: str) -> ModelLine:
    return ModelLine(text=text, source_quotes=[text], own_wording=False)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if s.strip()]


class EchoProvider:
    """One FDAR entry: a Focus that quotes the note's first clause and one Data line per sentence,
    each quoting its sentence exactly."""

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        text = request.redacted_text.strip()
        clause = _CLAUSE_END.split(text, maxsplit=1)[0].strip() or text
        entry = ModelFdarEntry(
            focus=_line(clause),
            data=[_line(s) for s in _sentences(text)],
            action=[],
            response=[],
        )
        return ProviderResult(
            output=ModelFdarDraft(entries=[entry]),
            generation=GenerationInfo(
                provider="fake",
                model="echo",
                prompt_version=request.prompt_version,
                input_tokens=0,
                output_tokens=0,
                cost_usd=Decimal(0),
                latency_ms=0,
            ),
        )


class CapturingEcho:
    """The echo as an eval provider that also keeps every slot and request it was asked for."""

    def __init__(self) -> None:
        self.calls: list[tuple[DraftSlot, DraftRequest]] = []
        self._echo = EchoProvider()

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        self.calls.append((slot, request))
        return await self._echo.draft_fdar(request)
