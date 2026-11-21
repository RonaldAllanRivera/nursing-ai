"""Measure local embedding models on the glossary: recall, speed, load time and size on disk.

Runs on a developer machine, never in CI. The first run downloads each model into --cache-dir
(fastembed's model download is the only network use); nothing from the project leaves the machine.

    uv run python scripts/measure_embeddings.py --cache-dir ~/.cache/sourceline-models \\
        [--seed core/src/nursing_core/glossary/seed.yaml] [--notes notes.yaml] [--model NAME ...]

Queries, each with the entry it must find:
- variant: every variant the seed lists (case, punctuation, short forms, typos);
- misspelling: each term of five or more letters with its two middle letters swapped;
- example: the entry's example line, searched against passages built without that line;
- note: with --notes (a YAML list of {text, terms: [entry id, ...]}), the sentence of a rough note
  that holds each expected term, as the vector search will see it.

"vector" ranks every entry by cosine similarity alone. "fused" adds an exact/variant leg and a
trigram leg (a Python stand-in for pg_trgm at similarity 0.6), merges the three by reciprocal rank
(k = 60) and always keeps an exact hit, as the glossary search will.
"""

import argparse
import math
import os
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import yaml

Kind = Literal["query", "passage"]
QueryKind = Literal["variant", "misspelling", "example", "note"]
KS = (1, 5, 8)
RRF_K = 60
MIN_TRIGRAM = 0.6
DEFAULT_SEED = Path("core/src/nursing_core/glossary/seed.yaml")
# A token is a run of anything but spaces and these separators; "c/o", "@", "#", "SpO2" survive.
_TOKEN = re.compile(r"[^\s,;()\[\]]+")
_WORD = re.compile(r"[^\W_]+")  # pg_trgm's words: letters and digits only
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Entry:
    id: str
    term: str
    variants: tuple[str, ...]
    meanings: tuple[str, ...]
    example: str

    @property
    def forms(self) -> tuple[str, ...]:
        return (self.term, *self.variants)


@dataclass(frozen=True)
class Query:
    kind: QueryKind
    text: str
    target: str


@dataclass(frozen=True)
class Candidate:
    name: str
    dim: int
    licence: str
    prefixes: bool = False  # e5 models read "query: " and "passage: " prefixes
    custom: bool = False  # not in fastembed's list: registered with add_custom_model


CANDIDATES = (
    Candidate("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", 384, "Apache-2.0"),
    Candidate("intfloat/multilingual-e5-small", 384, "MIT", prefixes=True, custom=True),
    Candidate("intfloat/multilingual-e5-large", 1024, "MIT", prefixes=True),
)


class Embedder(Protocol):
    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]: ...


def load_entries(path: Path) -> list[Entry]:
    data = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")))
    terms = cast("list[dict[str, Any]]", data["terms"])
    return [
        Entry(
            id=str(t["id"]),
            term=str(t["term"]),
            variants=tuple(str(v) for v in t.get("variants", [])),
            meanings=tuple(_meaning_text(m) for m in t["meanings"]),
            example=str(t["example"]),
        )
        for t in terms
    ]


def _meaning_text(meaning: object) -> str:
    """A meaning is plain text, or {text, regions} when it applies to some locales only."""
    if isinstance(meaning, dict):
        return str(cast("dict[str, Any]", meaning)["text"])
    return str(meaning)


def passage_text(entry: Entry, *, with_example: bool = True) -> str:
    text = f"{entry.term}: {'; '.join(entry.meanings)}"
    return f"{text}. Example: {entry.example}" if with_example else text


def misspell(term: str) -> str | None:
    """The term with its two middle letters swapped, for terms of five or more letters."""
    if len(term) < 5 or not term.isalpha():
        return None
    mid = len(term) // 2
    swapped = term[: mid - 1] + term[mid] + term[mid - 1] + term[mid + 1 :]
    return swapped if swapped.casefold() != term.casefold() else None


def normalise(word: str) -> str:
    """How a token and a term or variant are compared: case-folded, without a trailing . or :."""
    return word.rstrip(".:").casefold()


def tokens(text: str) -> list[str]:
    return [n for n in (normalise(t) for t in _TOKEN.findall(text)) if n]


def split_sentences(note: str) -> list[str]:
    return [s for s in (p.strip() for p in _SENTENCE_END.split(note)) if s]


def trigrams(text: str) -> set[str]:
    """pg_trgm's trigrams: each word lower-cased, padded with two spaces before and one after."""
    found: set[str] = set()
    for word in _WORD.findall(text.lower()):
        padded = f"  {word} "
        found.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return found


def trigram_similarity(a: str, b: str) -> float:
    ta, tb = trigrams(a), trigrams(b)
    if not ta or not tb:
        return 0.0
    shared = len(ta & tb)
    return shared / (len(ta) + len(tb) - shared)


def exact_hits(text: str, entries: Sequence[Entry]) -> list[str]:
    found = set(tokens(text))
    return [e.id for e in entries if any(normalise(f) in found for f in e.forms)]


def trigram_ranking(text: str, entries: Sequence[Entry], minimum: float = MIN_TRIGRAM) -> list[str]:
    words = tokens(text)
    scored: list[tuple[float, str]] = []
    for e in entries:
        best = max((trigram_similarity(w, f) for w in words for f in e.forms), default=0.0)
        if best >= minimum:
            scored.append((best, e.id))
    return [i for _, i in sorted(scored, key=lambda s: (-s[0], s[1]))]


def rrf(rankings: Iterable[Sequence[str]], k: int = RRF_K) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return [i for i, _ in sorted(scores.items(), key=lambda s: (-s[1], s[0]))]


def cosine_ranking(query: Sequence[float], passages: Mapping[str, Sequence[float]]) -> list[str]:
    def cosine(v: Sequence[float]) -> float:
        dot = sum(a * b for a, b in zip(query, v, strict=True))
        norm = math.sqrt(sum(a * a for a in query)) * math.sqrt(sum(b * b for b in v))
        return dot / norm if norm else 0.0

    return [i for i, _ in sorted(passages.items(), key=lambda p: (-cosine(p[1]), p[0]))]


def found_at(ranked: Sequence[str], target: str, k: int, always: Sequence[str] = ()) -> bool:
    return target in ranked[:k] or target in always


def build_queries(entries: Sequence[Entry], notes: Sequence[Mapping[str, Any]] = ()) -> list[Query]:
    by_id = {e.id: e for e in entries}
    queries: list[Query] = []
    for e in entries:
        queries += [Query("variant", v, e.id) for v in e.variants]
        typo = misspell(e.term)
        if typo:
            queries.append(Query("misspelling", typo, e.id))
        queries.append(Query("example", e.example, e.id))
    for note in notes:
        sentences = split_sentences(str(note["text"]))
        for target in cast("list[str]", note["terms"]):
            forms = {normalise(f) for f in by_id[target].forms}
            sentence = next((s for s in sentences if forms & set(tokens(s))), None)
            if sentence is None:
                msg = f"{target} ({by_id[target].term}) is not in its note"
                raise ValueError(msg)
            queries.append(Query("note", sentence, target))
    return queries


def _prefixed(texts: Sequence[str], kind: Kind, candidate: Candidate) -> list[str]:
    return [f"{kind}: {t}" for t in texts] if candidate.prefixes else list(texts)


def measure_recall(
    embedder: Embedder, entries: Sequence[Entry], queries: Sequence[Query]
) -> dict[str, dict[str, float]]:
    """Recall@k per query kind, for "all" queries, and for those with "no exact hit" (the only
    ones where fused recall says anything about the embedder), vector alone and fused:
    {kind: {"vector@5": 0.9, ..., "n": 222}}."""
    ids = [e.id for e in entries]
    full = dict(
        zip(ids, embedder.embed([passage_text(e) for e in entries], "passage"), strict=True)
    )
    bare = [passage_text(e, with_example=False) for e in entries]
    no_example = dict(zip(ids, embedder.embed(bare, "passage"), strict=True))
    vectors = embedder.embed([q.text for q in queries], "query")
    hits: dict[str, list[dict[str, bool]]] = {}
    for q, vector in zip(queries, vectors, strict=True):
        ranked = cosine_ranking(vector, no_example if q.kind == "example" else full)
        exact = exact_hits(q.text, entries)
        fused = rrf([exact, trigram_ranking(q.text, entries), ranked])
        row = {f"vector@{k}": found_at(ranked, q.target, k) for k in KS}
        row |= {f"fused@{k}": found_at(fused, q.target, k, always=exact) for k in KS}
        hits.setdefault(q.kind, []).append(row)
        if not exact:
            hits.setdefault("no exact hit", []).append(row)
    if hits:
        kinds = [rows for kind, rows in hits.items() if kind != "no exact hit"]
        hits["all"] = [row for rows in kinds for row in rows]
    return {
        kind: {key: sum(r[key] for r in rows) / len(rows) for key in rows[0]} | {"n": len(rows)}
        for kind, rows in hits.items()
    }


def time_notes(embedder: Embedder, notes: Sequence[str], warmup: int = 1) -> tuple[float, float]:
    """Median and slowest milliseconds to embed one note's sentences, after a warm-up."""
    for note in notes[:warmup]:
        embedder.embed(split_sentences(note), "query")
    times: list[float] = []
    for note in notes:
        start = time.perf_counter()
        embedder.embed(split_sentences(note), "query")
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times), max(times)


def directory_mb(path: Path) -> float:
    """Megabytes on disk, each hard-linked file once (fastembed links model files twice)."""
    sizes: dict[tuple[int, int], int] = {}
    for p in path.rglob("*"):
        if p.is_file() and not p.is_symlink():
            stat = p.stat()
            sizes[(stat.st_dev, stat.st_ino)] = stat.st_size
    return sum(sizes.values()) / 1_000_000


class FastembedEmbedder:
    """fastembed's TextEmbedding behind the Embedder protocol, normalised, e5 prefixes added."""

    def __init__(self, candidate: Candidate, cache_dir: Path) -> None:
        # ONNX Runtime's Linux builds carry Microsoft telemetry, read once when it starts.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        from fastembed import TextEmbedding

        if candidate.custom and candidate.name not in {
            m["model"] for m in TextEmbedding.list_supported_models()
        }:
            from fastembed.common.model_description import ModelSource, PoolingType

            TextEmbedding.add_custom_model(
                model=candidate.name,
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf=candidate.name),
                dim=candidate.dim,
                model_file="onnx/model.onnx",
            )
        self._candidate = candidate
        self._model = TextEmbedding(candidate.name, cache_dir=str(cache_dir))

    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
        out = self._model.embed(_prefixed(texts, kind, self._candidate))
        return [cast("list[float]", v.tolist()) for v in out]


def load_seconds(candidate: Candidate, cache_dir: Path, runs: int = 3) -> float:
    """Median seconds for a fresh Python process to import fastembed, load the model offline and
    embed one word: the worker's cold start without the container."""
    code = (
        "import sys, time; t = time.perf_counter(); "
        "from measure_embeddings import CANDIDATES, FastembedEmbedder; from pathlib import Path; "
        "c = next(c for c in CANDIDATES if c.name == sys.argv[1]); "
        "FastembedEmbedder(c, Path(sys.argv[2])).embed(['hilo'], 'query'); "
        "print(time.perf_counter() - t)"
    )
    here = str(Path(__file__).resolve().parent)
    env = {"HF_HUB_OFFLINE": "1", "ORT_DISABLE_TELEMETRY": "1", "PYTHONPATH": here}
    seconds: list[float] = []
    for _ in range(runs):
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code, candidate.name, str(cache_dir)],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        seconds.append(float(done.stdout.strip().splitlines()[-1]))
    return statistics.median(seconds)


def report(
    candidate: Candidate,
    recall: Mapping[str, Mapping[str, float]],
    timing: tuple[float, float] | None,
    load_s: float | None,
    size_mb: float | None,
) -> str:
    lines = [f"## {candidate.name} ({candidate.dim}-d, {candidate.licence})"]
    keys = [f"{leg}@{k}" for leg in ("vector", "fused") for k in KS]
    lines.append("| queries | n | " + " | ".join(keys) + " |")
    lines.append("|---|---|" + "---|" * len(keys))
    for kind, row in recall.items():
        cells = " | ".join(f"{row[k]:.2f}" for k in keys)
        lines.append(f"| {kind} | {int(row['n'])} | {cells} |")
    if timing:
        lines.append(f"ms per note: median {timing[0]:.1f}, slowest {timing[1]:.1f}")
    if load_s is not None:
        lines.append(f"load + first embed in a fresh process: {load_s:.2f} s")
    if size_mb is not None:
        lines.append(f"model files on disk: {size_mb:.0f} MB")
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    make_embedder: Callable[[Candidate, Path], Embedder] = FastembedEmbedder,
    time_load: Callable[[Candidate, Path], float] | None = load_seconds,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED)
    parser.add_argument("--notes", type=Path, default=None)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--model", action="append", default=None, help="a candidate's name")
    args = parser.parse_args(argv)
    entries = load_entries(args.seed)
    notes: list[dict[str, Any]] = []
    if args.notes:
        notes = cast("list[dict[str, Any]]", yaml.safe_load(args.notes.read_text("utf-8")))
    queries = build_queries(entries, notes)
    chosen = [c for c in CANDIDATES if not args.model or c.name in args.model]
    if not chosen:
        print(f"unknown model; candidates: {[c.name for c in CANDIDATES]}", file=sys.stderr)
        return 2
    print(f"{len(entries)} entries, {len(queries)} queries, {len(notes)} notes\n")
    for candidate in chosen:
        model_dir = args.cache_dir / candidate.name.replace("/", "--")
        embedder = make_embedder(candidate, model_dir)
        recall = measure_recall(embedder, entries, queries)
        timing = time_notes(embedder, [str(n["text"]) for n in notes]) if notes else None
        load_s = time_load(candidate, model_dir) if time_load else None
        size = directory_mb(model_dir) if model_dir.exists() else None
        print(report(candidate, recall, timing, load_s, size) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
