"""Measure the glossary search: recall for each search leg alone and fused, at no cost.

    uv run python -m nursing_core.glossary.evaluate --database-url postgresql+asyncpg://... \\
        --cache-dir ~/.cache/nursing-ai-models/intfloat--multilingual-e5-small \\
        [--cases evals/cases] [--out docs/evals/retrieval.md]

The database must be migrated and run pgvector. The command imports the packaged glossary into it
with the local embedding model (read from `--cache-dir`; nothing is downloaded), runs the queries
below through the same code `retrieve` uses, and writes a markdown report. No paid service is
called.

Queries, each with the entry it must find:

- gold term: the sentence of a gold case's note that holds one of its listed terms, expecting every
  entry with a form among the term's words ("NPO pa" expects NPO and pa; a term holding no
  glossary word is skipped and listed); found when any expected entry is;
- variant: each variant the glossary lists, alone;
- misspelling: each term of five or more letters with its two middle letters swapped, alone;
- doubled letter: the same terms with the middle letter typed twice, alone.

Variants and misspellings are measured on the Philippine locale. A query is found at k when its
entry is among the first k of a ranking: each leg's own, the fused order (every exact hit first),
and what reaches the prompt (`retrieve` without the entries only the vector leg found).

The noise table measures the fused threshold: for each threshold, how many entries beyond the
expected ones the prompt would hold per gold note and per example sentence, and how many terms
typed with a doubled letter, in their notes, are still found.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import asyncpg  # pyright: ignore[reportMissingTypeStubs]
import yaml
from sqlalchemy.exc import SQLAlchemyError

from nursing_core.db import create_engine
from nursing_core.domain.errors import DatabaseWaking
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION
from nursing_core.glossary.local_embedder import LocalEmbedder
from nursing_core.glossary.retrieval import (
    MIN_FUSED,
    HybridRetriever,
    split_sentences,
)
from nursing_core.glossary.seed import SEED_PATH, load_glossary
from nursing_core.glossary.tokens import find_form, note_tokens
from nursing_core.ports import EmbeddingProvider
from nursing_core.storage.glossary import PgGlossaryRepository, import_glossary

KS: Final = (1, 3, 5, 8)
ROWS: Final = ("exact", "trigram", "vector", "fused", "prompt")
# Fused scores run from 1/68 (one leg, rank 8) to about 2/61 (two legs, rank 1); these are the
# thresholds the noise table tries.
THRESHOLDS: Final = (0.0, 0.005, 0.01, 0.012, 0.014, 0.015, 0.016, 0.0165, 0.02, 0.025, 0.03, 0.035)
FACILITY_LOCALES: Final = {"ph-demo": Locale.EN_PH, "us-demo": Locale.EN_US}
DEFAULT_CASES: Final = Path("evals/cases")
DEFAULT_OUT: Final = Path("docs/evals/retrieval.md")


@dataclass(frozen=True)
class Query:
    kind: str
    text: str
    expected: str | tuple[str, ...]  # the entry id(s) that explain the text; any one found counts
    locale: Locale

    @property
    def wanted(self) -> tuple[str, ...]:
        return (self.expected,) if isinstance(self.expected, str) else self.expected


class EvalError(Exception):
    """A problem with what the command was given, to be told plainly."""


@dataclass(frozen=True)
class Miss:
    kind: str
    text: str
    expected: str  # the expected entries, joined by "+"
    in_fused: bool  # found by the fused order although not by what reaches the prompt


@dataclass(frozen=True)
class RecallReport:
    ks: tuple[int, ...]
    counts: dict[str, int]  # queries per kind, and "all"
    recall: dict[str, dict[str, dict[int, float]]]  # kind -> row -> k -> share found
    misses: tuple[Miss, ...]  # queries none of whose entries reaches the prompt at all
    all_in_prompt: dict[str, float]  # kind -> share of queries with every expected entry in it


@dataclass(frozen=True)
class GoldNote:
    text: str  # with the patient's names replaced by placeholders
    terms: tuple[tuple[str, str], ...]  # (term as listed, entry id) for terms written in it
    owner: str | None = None  # a glossary example's own entry, expected whatever form it uses
    locale: Locale = Locale.EN_PH  # the locale of the ward that wrote it

    @property
    def expected(self) -> set[str]:
        found = {entry_id for _, entry_id in self.terms}
        return found | {self.owner} if self.owner else found


@dataclass(frozen=True)
class GoldQueries:
    queries: list[Query]
    skipped: list[str]  # terms no entry has
    unplaced: list[str]  # terms with an entry that no note's sentence holds
    notes: list[GoldNote]
    listed: int  # distinct terms the cases list


@dataclass(frozen=True)
class NoiseRow:
    threshold: float
    extra_per_gold_note: float  # prompt entries (not exact, not vector-only) beyond the expected
    extra_per_example: float  # the same on each entry's example sentence
    typos_found: int
    typos_total: int


async def recall_at_k(
    retriever: HybridRetriever, queries: Sequence[Query], ks: Sequence[int] = KS
) -> RecallReport:
    """For each query kind and overall: the share found at each k by each leg alone, by the fused
    order (exact hits first) and by what reaches the prompt."""
    ks = tuple(ks)
    found_at: dict[str, dict[str, list[int | None]]] = {}
    complete: dict[str, list[bool]] = {}
    misses: list[Miss] = []
    for query in queries:
        search = await retriever.search(query.text, query.locale)
        prompt = [m.entry.id for m in retriever.select(search) if m.legs & {"exact", "trigram"}]
        rankings: dict[str, list[str]] = {
            **{leg: ranked for leg, ranked in search.legs.items()},
            "fused": search.fused_order,
            "prompt": prompt,
        }
        for key in (query.kind, "all"):
            for row in ROWS:
                position = _position(rankings[row], query.wanted)
                found_at.setdefault(key, {}).setdefault(row, []).append(position)
            complete.setdefault(key, []).append(all(w in prompt for w in query.wanted))
        if not set(query.wanted) & set(prompt):
            fused = bool(set(query.wanted) & set(search.fused_order))
            misses.append(Miss(query.kind, query.text, "+".join(query.wanted), fused))
    counts = {kind: len(rows["fused"]) for kind, rows in found_at.items() if kind != "all"}
    counts["all"] = len(queries)
    recall = {
        kind: {
            row: {k: sum(p is not None and p < k for p in positions) / len(positions) for k in ks}
            for row, positions in rows.items()
        }
        for kind, rows in found_at.items()
        if kind != "all"
    }
    if queries:
        recall["all"] = {
            row: {k: sum(p is not None and p < k for p in positions) / len(positions) for k in ks}
            for row, positions in found_at["all"].items()
        }
    shares = {kind: sum(done) / len(done) for kind, done in complete.items()}
    return RecallReport(ks, counts, recall, tuple(misses), shares)


def _position(ranked: Sequence[str], wanted: Sequence[str]) -> int | None:
    """Where the first of the wanted entries stands in the ranking, counting from 0."""
    places = [ranked.index(w) for w in wanted if w in ranked]
    return min(places) if places else None


def misspell(word: str) -> str | None:
    """The word with its two middle letters swapped, or None for a word that is not five or more
    letters or whose middle letters are equal."""
    if not word.isalpha() or len(word) < 5:
        return None
    i = len(word) // 2 - 1
    if word[i] == word[i + 1]:
        return None
    return word[:i] + word[i + 1] + word[i] + word[i + 2 :]


def double_letter(word: str) -> str | None:
    """The word with its middle letter typed twice ("cough" to "couugh"), or None for a word
    that is not five or more letters."""
    if not word.isalpha() or len(word) < 5:
        return None
    i = len(word) // 2
    return word[: i + 1] + word[i:]


def variant_queries(entries: Iterable[GlossaryEntry], locale: Locale) -> list[Query]:
    return [
        Query("variant", variant, entry.id, locale)
        for entry in entries
        if entry.meanings_for(locale)
        for variant in entry.variants
    ]


def misspelling_queries(entries: Iterable[GlossaryEntry], locale: Locale) -> list[Query]:
    """Each term of five or more letters, alone: with two letters swapped, and with one doubled."""
    queries: list[Query] = []
    for entry in entries:
        if not entry.meanings_for(locale):
            continue
        for kind, make in (("misspelling", misspell), ("doubled letter", double_letter)):
            wrong = make(entry.term)
            if wrong is not None:
                queries.append(Query(kind, wrong, entry.id, locale))
    return queries


def example_notes(entries: Iterable[GlossaryEntry], locale: Locale) -> list[GoldNote]:
    """Each entry's example sentence, for the noise table: a made-up ward note of one entry."""
    return [
        GoldNote(
            entry.example,
            ((entry.term, entry.id),) if _written(entry.term, entry.example) else (),
            owner=entry.id,
        )
        for entry in entries
        if entry.meanings_for(locale)
    ]


def _entries_in(phrase: str, entries: Iterable[GlossaryEntry]) -> tuple[str, ...]:
    """The ids of the entries with a form written among the phrase's tokens, found by the same
    tokenizer and form matcher the search uses ("NPO pa" holds NPO and pa)."""
    tokens = note_tokens(phrase)
    return tuple(
        entry.id
        for entry in entries
        if any(find_form(phrase, tokens, form) for form in entry.forms)
    )


def gold_queries(cases_dir: Path, entries: Sequence[GlossaryEntry]) -> GoldQueries:
    """Read each `*.yaml` case in `cases_dir` (only its notes' text, its terms and the names that
    appear in its notes) and make one query per listed term that holds a glossary word. A phrase
    ("NPO pa") expects every entry whose form it holds."""
    queries: list[Query] = []
    skipped: dict[str, None] = {}
    unplaced: dict[str, None] = {}
    notes: list[GoldNote] = []
    listed_terms: dict[str, None] = {}
    for path in sorted(cases_dir.glob("*.yaml")):
        case: Any = yaml.safe_load(path.read_text())
        key = case["facility_key"]
        if key not in FACILITY_LOCALES:
            raise EvalError(f"{path.name}: unknown facility_key {key!r}")
        locale = FACILITY_LOCALES[key]
        here = [entry for entry in entries if entry.meanings_for(locale)]
        texts = [
            _without_names(n["text"], case["patient"]["names_in_notes"]) for n in case["notes"]
        ]
        listed = [t["term"] for t in case.get("terms", [])]
        wanted: dict[str, tuple[str, ...]] = {}
        for term in listed:
            listed_terms[term] = None
            ids = _entries_in(term, here)
            if ids:
                wanted[term] = ids
            else:
                skipped[term] = None
        for term, ids in wanted.items():
            sentence = next(
                (s for text in texts for s in split_sentences(text) if _written(term, s)),
                None,
            )
            if sentence is None:
                unplaced[term] = None
            else:
                queries.append(Query("gold term", sentence, ids, locale))
        for text in texts:
            written = tuple((t, i) for t, ids in wanted.items() if _written(t, text) for i in ids)
            notes.append(GoldNote(text, written, locale=locale))
    return GoldQueries(queries, list(skipped), list(unplaced), notes, len(listed_terms))


def _written(term: str, text: str) -> bool:
    """Is the term written in the text, as the search reads it ("50cc" holds "cc", "informed"
    does not hold "for")?"""
    return bool(find_form(text, note_tokens(text), term))


def _without_names(text: str, names: Sequence[str]) -> str:
    """Replace each name written in the notes by a placeholder, as the app's redaction does."""
    for number, name in sorted(enumerate(names, 1), key=lambda item: -len(item[1])):
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", f"[PATIENT_{number}]", text)
    return text


async def noise_table(
    retriever: HybridRetriever,
    gold: GoldQueries,
    examples: Sequence[GoldNote],
    thresholds: Sequence[float] = THRESHOLDS,
) -> list[NoiseRow]:
    """For each threshold: the entries per gold note and per example that reach the prompt without
    being an exact hit, vector-only or expected; and the terms typed with a doubled letter, in the
    notes that write them, that the trigram leg still brings to the prompt."""
    extra: dict[str, dict[float, int]] = {}
    for label, notes in (("gold", gold.notes), ("example", examples)):
        extra[label] = dict.fromkeys(thresholds, 0)
        for note in notes:
            search = await retriever.search(note.text, note.locale)
            for t in thresholds:
                extra[label][t] += sum(
                    1
                    for m in retriever.select(search, t)
                    if not m.spans and "trigram" in m.legs and m.entry.id not in note.expected
                )
    found = dict.fromkeys(thresholds, 0)
    total = 0
    for note in [*gold.notes, *examples]:
        for term, entry_id in note.terms:
            wrong = double_letter(term)
            if wrong is None:
                continue
            start, end = find_form(note.text, note_tokens(note.text), term)[0]
            typed = note.text[:start] + wrong + note.text[end:]
            search = await retriever.search(typed, note.locale)
            if entry_id in search.spans:  # written correctly elsewhere in the note: not a test
                continue
            total += 1
            for t in thresholds:
                found[t] += any(
                    m.entry.id == entry_id and "trigram" in m.legs
                    for m in retriever.select(search, t)
                )
    return [
        NoiseRow(
            t,
            extra["gold"][t] / max(len(gold.notes), 1),
            extra["example"][t] / max(len(examples), 1),
            found[t],
            total,
        )
        for t in thresholds
    ]


def render_report(
    *,
    when: date,
    model: str,
    revision: str,
    seed_version: str,
    entry_count: int,
    report: RecallReport,
    gold: GoldQueries,
    noise: Sequence[NoiseRow],
    example_count: int,
    cases_dir: Path,
) -> str:
    lines = [
        "# Glossary retrieval: recall for each search leg and fused",
        "",
        "Generated by `python -m nursing_core.glossary.evaluate`; edits are overwritten.",
        "",
        f"- Date: {when.isoformat()}",
        f"- Embedding model: `{model}`, revision `{revision}`",
        f"- Glossary: version {seed_version}, {entry_count} entries",
        f"- Gold cases read from `{cases_dir}`; variants and misspellings are measured on `en-PH`.",
        "- Cost: none (the model runs on this machine).",
        "",
        "A query is found at k when its entry is among the first k of a ranking (a gold term "
        "that is a phrase expects every entry whose form it holds, and is found when any is). "
        "The exact rows of the gold-term and variant kinds are 1.00 by construction: the "
        "expected entries are those whose form the sentence holds, and the exact leg finds "
        "forms the same way, so their @1 and @3 only show where in the sentence the word "
        "stands, and those kinds measure the other legs. The trigram row of the variant kind "
        "mostly reflects the 4-character floor under which a word is never trigram-matched. A "
        "gold term spelt wrongly is counted only when the glossary lists the misspelling as a "
        "variant. The misspelling and doubled-letter kinds are where the legs differ. "
        "`exact`, "
        "`trigram` and `vector` are each leg's own ranking (the vector leg keeps the 5 nearest "
        "entries of each sentence, so it ranks few entries); `fused` is the fused order with "
        "every exact hit first; `prompt` is what `retrieve` returns without the entries only the "
        "vector leg found, which is all that reaches the model.",
        "",
        "## Queries",
        "",
        "| kind | queries |",
        "|---|---|",
        *(f"| {kind} | {count} |" for kind, count in report.counts.items()),
        "",
        f"{gold.listed - len(gold.skipped)} of {gold.listed} listed gold terms hold a glossary "
        "word and are queried.",
        "",
        f"Gold terms holding no glossary word, skipped ({len(gold.skipped)}): "
        + (", ".join(f"`{t}`" for t in gold.skipped) or "none")
        + ".",
    ]
    complete = report.all_in_prompt.get("gold term")
    if complete is not None:
        lines += [
            "",
            f"Gold terms with every expected entry in the prompt: {complete:.2f}.",
        ]
    if gold.unplaced:
        lines += ["", f"Gold terms found in no sentence ({len(gold.unplaced)}): "]
        lines[-1] += ", ".join(f"`{t}`" for t in gold.unplaced) + "."
    for kind, rows in report.recall.items():
        lines += [
            "",
            f"## Recall: {kind} ({report.counts[kind]} queries)",
            "",
            "| search | " + " | ".join(f"@{k}" for k in report.ks) + " |",
            "|---|" + "---|" * len(report.ks),
        ]
        lines += [
            f"| {row} | " + " | ".join(f"{rows[row][k]:.2f}" for k in report.ks) + " |"
            for row in ROWS
        ]
    lines += [
        "",
        f"## Queries the prompt misses ({len(report.misses)})",
        "",
    ]
    if report.misses:
        lines += ["| kind | query | expected | fused finds it |", "|---|---|---|---|"]
        lines += [
            f"| {m.kind} | `{m.text}` | {m.expected} | {'yes' if m.in_fused else 'no'} |"
            for m in report.misses[:40]
        ]
        if len(report.misses) > 40:
            lines.append(f"\n{len(report.misses) - 40} more not shown.")
    else:
        lines.append("None.")
    lines += [
        "",
        "## Noise against the fused threshold",
        "",
        f"For each threshold, the entries that reach the prompt without being an exact hit, found "
        "only by the vector leg, or the note's own terms: extra entries the model would be told "
        f"about for nothing, per note over the {len(gold.notes)} gold notes and per sentence over "
        f"the {example_count} glossary examples (made-up one-line notes). And how many terms "
        'typed with a doubled letter in the middle ("cough" typed "couugh"), in the notes '
        "that write them, the trigram leg still brings to the prompt. Exact hits ignore the "
        "threshold.",
        "",
        "| min fused | extra per gold note | extra per example | doubled-letter terms found |",
        "|---|---|---|---|",
        *(
            f"| {n.threshold:g} | {n.extra_per_gold_note:.2f} | {n.extra_per_example:.2f} "
            f"| {n.typos_found} of {n.typos_total} |"
            for n in noise
        ),
        "",
        f"`MIN_FUSED` in `retrieval.py` is {MIN_FUSED:g}.",
        "",
    ]
    return "\n".join(lines)


async def run(
    *,
    database_url: str,
    embedder: EmbeddingProvider,
    cases_dir: Path,
    now: datetime,
) -> str:
    glossary = load_glossary()
    gold = gold_queries(
        cases_dir, glossary.terms
    )  # before the database: a bad case file fails fast
    engine = create_engine(database_url, null_pool=True)
    try:
        repo = PgGlossaryRepository(engine)
        await import_glossary(SEED_PATH, embedder, repo, now)
        retriever = HybridRetriever(repo, embedder, min_fused=MIN_FUSED, seed=glossary)
        queries = [
            *gold.queries,
            *variant_queries(glossary.terms, Locale.EN_PH),
            *misspelling_queries(glossary.terms, Locale.EN_PH),
        ]
        report = await recall_at_k(retriever, queries)
        examples = example_notes(glossary.terms, Locale.EN_PH)
        noise = await noise_table(retriever, gold, examples)
    finally:
        await engine.dispose()
    revision = EMBEDDING_REVISION if embedder.model_name == EMBEDDING_MODEL else "none"
    return render_report(
        when=now.date(),
        model=embedder.model_name,
        revision=revision,
        seed_version=glossary.version,
        entry_count=len(glossary.terms),
        report=report,
        gold=gold,
        noise=noise,
        example_count=len(examples),
        cases_dir=cases_dir,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    embedder_factory: Callable[[Path], EmbeddingProvider] | None = None,
    now: datetime | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Measure the glossary search's recall.")
    parser.add_argument("--database-url", required=True, help="a migrated pgvector database")
    parser.add_argument("--cache-dir", type=Path, required=True, help="where the model is cached")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if not any(args.cases.glob("*.yaml")):
        print(
            f"error: no case files (*.yaml) in {args.cases}; run from the repository root "
            "or pass --cases",
            file=sys.stderr,
        )
        return 1
    if embedder_factory is None:
        local = LocalEmbedder(cache_dir=args.cache_dir)
        if not (local.snapshot_dir / "onnx" / "model.onnx").is_file():
            print(
                f"error: the embedding model is not cached at {local.snapshot_dir}; "
                "nothing is downloaded here",
                file=sys.stderr,
            )
            return 1
        embedder: EmbeddingProvider = local
    else:
        embedder = embedder_factory(args.cache_dir)
    try:
        text = asyncio.run(
            run(
                database_url=args.database_url,
                embedder=embedder,
                cases_dir=args.cases,
                now=now or datetime.now(UTC),
            )
        )
    except EvalError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (OSError, SQLAlchemyError, asyncpg.PostgresError, DatabaseWaking) as error:
        # The class only: the message of a connection error can hold the address and password.
        print(f"error: could not use the database ({type(error).__name__})", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
