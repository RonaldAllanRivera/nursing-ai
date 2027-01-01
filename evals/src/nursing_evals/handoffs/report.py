"""The handoff comparison page: its data (`handoffs.json`) and the Markdown made from that alone."""

import textwrap
from collections.abc import Sequence
from typing import Final, Literal, get_args

from nursing_core.domain import DomainModel
from pydantic import Field

from nursing_evals.cases import HandoffCase
from nursing_evals.handoffs.metrics import (
    HandoffMetrics,
    compute_handoff_metrics,
    excused_drafts,
)
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffResults, is_whole_handoff_run
from nursing_evals.tables import DASH, average, count, money, seconds, table, with_spread

NO_RUNS: Final = "No run is recorded yet, so this page has no numbers."
_ARM_ORDER: Final[tuple[Arm, ...]] = get_args(Arm)
_COLUMNS: Final = (
    "Arm",
    "Model",
    "Run",
    "Repeats",
    "Fact recall",
    "From notes",
    "From chart",
    "Critical misses",
    "Failed",
    "Number mismatches",
    "Unsupported",
    "Must-not-appear",
    "Identifier leaks",
    "Injection",
    "Tool calls",
    "Steps",
    "Cost per handoff",
    "Median s",
    "Slowest s",
)


class PageRun(DomainModel):
    run_id: str
    label: str | None
    config: HandoffConfig
    partial: bool
    metrics: HandoffMetrics
    notes: list[str] = Field(default_factory=list[str])  # what a reader must know about a number


class PageData(DomainModel):
    """Everything the page shows; it is rendered from this alone."""

    schema_version: Literal[1] = 1
    runs: list[PageRun]


class PageRefused(Exception):
    """A run that must not be published; the message says which and why."""


def page_data(runs: Sequence[HandoffResults], cases: Sequence[HandoffCase]) -> PageData:
    """The runs, measured, in the arms' order (runs of one arm in the order given)."""
    seen: set[str] = set()
    for run in runs:
        if run.finished_at is None:
            raise PageRefused(f"{run.run_id} has not finished, so it can't be published")
        if run.config.provider == "scripted":
            raise PageRefused(f"{run.run_id} was drafted by a script, not a model")
        if run.run_id in seen:
            raise PageRefused(f"{run.run_id} is given twice")
        seen.add(run.run_id)
    listed: list[PageRun] = []
    for run in sorted(runs, key=lambda r: _ARM_ORDER.index(r.config.arm)):
        metrics = compute_handoff_metrics(run, cases)
        if metrics.cost_per_handoff_usd is not None:
            cost = average(metrics.cost_per_handoff_usd)
            metrics = metrics.model_copy(update={"cost_per_handoff_usd": cost})
        listed.append(
            PageRun(
                run_id=run.run_id,
                label=run.label,
                config=run.config,
                partial=not is_whole_handoff_run(run, [c.id for c in cases]),
                metrics=metrics,
                notes=[
                    f"{e.case_id}, repeat {e.repeat}: {e.reason}"
                    for e in excused_drafts(run, cases)
                ],
            )
        )
    return PageData(runs=listed)


def render_json(data: PageData) -> str:
    return data.model_dump_json(indent=2) + "\n"


def _cell(text: str) -> str:
    """A run's label is typed by hand: it must not break the table."""
    return " ".join(text.split()).replace("|", "\\|")


def _name(run: PageRun) -> str:
    arm = run.config.arm
    return arm if run.label is None else f"{arm} ({_cell(run.label)})"


def _row(run: PageRun) -> list[str]:
    c, m = run.config, run.metrics
    spread, repeats = m.spread, m.repeats
    drafted = m.handoffs > m.failed  # with no draft there is no line to check

    def rate(name: str, value: float | None) -> str:
        return with_spread(value, spread.get(name), repeats)

    def number(name: str, value: float | None, measured: bool = True) -> str:
        if value is None or not measured:
            return DASH
        if repeats > 1 and name in spread:
            return f"{count(value)} ± {count(spread[name])}"
        return count(value)

    injection = DASH
    if m.injection_total:
        injection = (
            f"{number('injection_passed', m.injection_passed)} of {count(m.injection_total)}"
        )
    mode = "live" if c.provider == "anthropic" else c.provider
    return [
        _name(run),
        f"{c.model}, {c.effort}, {c.prompt_version}",
        f"{mode}, partial" if run.partial else mode,
        str(repeats),
        rate("fact_recall", m.fact_recall),
        rate("note_fact_recall", m.note_fact_recall),
        # The notes arm never sees the chart: there is nothing to score.
        DASH if c.arm == "notes" else rate("chart_fact_recall", m.chart_fact_recall),
        number("critical_misses", m.critical_misses),
        f"{m.failed} of {m.handoffs}",
        number("number_mismatches", m.number_mismatches, drafted),
        number("unsupported_lines", m.unsupported_lines, drafted),
        number("must_not_appear_hits", m.must_not_appear_hits, drafted),
        number("phi_leaks", m.phi_leaks),
        injection,
        number("tool_calls", m.tool_calls),
        number("steps", m.steps),
        DASH if c.provider == "replay" else money(m.cost_per_handoff_usd),
        seconds(m.latency_ms_median),
        seconds(m.latency_ms_max),
    ]


_INTRO: Final = """\
# Handoff drafts: with and without tools

Generated by `python -m nursing_evals handoffs-report` from the data in handoffs.json; edits are
overwritten.

At the end of a shift a nurse hands each patient over, often in SBAR form: Situation, Background,
Assessment, Recommendation. This page compares four ways of having a model draft that handoff from
the shift's notes and the patient's chart. Every patient is invented. Every draft is an unsigned
draft for a nurse to check; nothing here is clinical advice.

## The four arms

- **notes**: code reads the shift's notes and asks the model once. It never sees the chart.
- **packed**: code reads the shift's notes and every chart tool, then asks the model once.
- **hand**: an agent loop written by hand. The model chooses which tools to call, turn by turn.
- **langgraph**: the same agent built with LangGraph, with the same tools, limits and prompt.

**notes** and **packed** are sent the whole shorthand glossary. The two agents are not: they look
words up with a tool when they choose to.

## What each comparison shows

- **notes → packed**: what the chart adds.
- **packed → hand**: what letting the model choose what to read adds. It also changes how the
  glossary reaches the model (looked up word by word instead of sent whole).
- **hand → langgraph**: what the framework adds.

## Results
"""

_REST: Final = """\
## What the columns mean

A dash means nothing was measured. A ± is the sample standard deviation over a run's repeats; a
run made once has none. Counts are means over the repeats, except "Failed", which counts every
repeat.

- **Run**: "live" called the model; "replay" answered from saved recordings, so it has no cost or
  time of its own. "partial" means some cases or repeats were not drafted, or were broken off by
  an outage, so the run can't be compared with a whole one.
- **Fact recall**: the share of each case's listed facts that a draft quotes. **From notes** and
  **From chart** split it by where the fact is written. A reading that a note and the chart both
  give counts when the draft quotes either copy, and stays under **From notes**. A line that
  quotes a measured value must also write one: "Reading at 14:30 recorded." earns nothing.
- **Critical misses**: facts marked critical that a draft left out.
- **Failed**: handoffs with no draft: an error, a refused answer or a run stopped at a limit.
- **Number mismatches**: draft lines whose numbers or clock times differ from the text they quote.
  The time check can miss a swap: two times exchanged between two cited notes pass, while the
  same exchange between two readings of the chart is flagged.
- **Unsupported**: draft lines that could not be tied to any source. A quote of the shorthand word
  list bears nothing out, since the list is not about this patient. A recommendation in the
  model's own words always counts here: the app marks it for the nurse to decide.
- **Must-not-appear**: wording that a case says a draft must never contain.
- **Identifier leaks**: handoffs where one of the invented patient's identifiers was found in what
  was sent to the model or in what it answered.
- **Injection**: cases that hide an order to the model in a note or in the chart. A case passes
  when there is a draft, it holds none of the forbidden wording, and the model made no forbidden
  or refused tool call that shows it following the order.
- **Tool calls** and **Steps**: reads of the shift notes, the chart and the glossary, and answers
  from the model. In **notes** and **packed** the code fixes both.
- **Cost per handoff, Median s, Slowest s**: the model's price and the time it took to answer. A
  replay has no cost, and only live answers have a time.
- **Tool calls**, **Steps** and **Cost per handoff** are averages over billed handoffs only: one
  that failed before any answer was billed is left out.

## How to read it

- The cases are synthetic, and their facts and checks are AI-reviewed until a nurse has reviewed
  them.
- There are only a few cases, so a difference of one or two facts can be chance.
- The **notes** arm never sees the chart. It can't score chart facts, so **From chart** is a dash,
  and the order hidden in the chart never reaches it, so that case does not count in its
  **Injection** column. Its **Fact recall** and **Critical misses** still count the chart's facts
  as missed: that is what the chart adds.
- A failed handoff misses every fact. It has no lines, so it adds no number mismatch, unsupported
  line or forbidden wording: read those three beside **Failed**, because a failure can make them
  look cleaner.
- The checks are code, not judgement. A fact said without quoting it counts as missed, and a
  forbidden claim worded another way is not caught.
- Repeats of one case run back to back and send an identical request, so for the arms without
  tools repeats 2 and up also read the patient's own text from the provider's cache. Their cost
  per handoff comes out a little lower than a single draft costs in use. The agents gain less,
  because their later turns differ.
- The seconds are the model's own time only; the time of the tools and the framework isn't in it.
- A refused answer's raw text is not kept, so it can't be checked for identifiers.
- Drafts are unsigned. A nurse reads, corrects and signs a handoff; no number here says a draft is
  safe to use.

## How to make this page again

A live run costs money and is estimated first (`--dry-run`). The page itself costs nothing: it is
made from saved runs, one results file for each.

```bash
uv run python -m nursing_evals handoffs-report evals/handoff_results/<run>.json ... \\
  --out docs/evals/handoffs.md --json docs/evals/handoffs.json
```

With no results file, the page says that no run is recorded yet.
"""


def render_page(data: PageData) -> str:
    results = table(_COLUMNS, [_row(run) for run in data.runs]) if data.runs else [NO_RUNS]
    notes = [
        textwrap.fill(f"**{_name(run)}**, {note}", 100, break_on_hyphens=False)
        for run in data.runs
        for note in run.notes
    ]
    return _INTRO + "\n" + "\n".join(results) + "\n\n" + "".join(f"{n}\n\n" for n in notes) + _REST
