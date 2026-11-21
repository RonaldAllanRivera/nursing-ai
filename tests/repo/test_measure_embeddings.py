"""The embedding measurement's own arithmetic: trigrams, tokens, fusion, queries and recall."""

import os
import sys
import types
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml
from measure_embeddings import (
    CANDIDATES,
    Candidate,
    Entry,
    FastembedEmbedder,
    Kind,
    Query,
    build_queries,
    cosine_ranking,
    directory_mb,
    exact_hits,
    found_at,
    main,
    measure_recall,
    misspell,
    normalise,
    passage_text,
    rrf,
    split_sentences,
    time_notes,
    tokens,
    trigram_ranking,
    trigram_similarity,
    trigrams,
)

HILO = Entry("G010", "hilo", ("nahihilo",), ("dizziness",), "pt c/o hilo since 2am")
MS = Entry("G020", "MS", ("M.S.",), ("morphine sulfate", "magnesium sulfate"), "MS given IVTT")
SPO2 = Entry("G030", "SpO2", ("O2 sat",), ("oxygen saturation",), "SpO2 95% RA")
ENTRIES = (HILO, MS, SPO2)


class OneHot:
    """A fake embedder: the vector of the first entry whose term is a token of the text."""

    def __init__(self, entries: Sequence[Entry]) -> None:
        self._entries = entries
        self.calls: list[tuple[Kind, list[str]]] = []

    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
        self.calls.append((kind, list(texts)))
        out: list[list[float]] = []
        for text in texts:
            found = set(tokens(text))
            vector = [0.0] * len(self._entries)
            for i, e in enumerate(self._entries):
                if any(normalise(f) in found for f in e.forms):
                    vector[i] = 1.0
                    break
            out.append(vector)
        return out


def test_trigrams_follow_pg_trgm() -> None:
    assert trigrams("Cat") == {"  c", " ca", "cat", "at "}
    assert trigrams("c/o") == {"  c", " c ", "  o", " o "}  # "/" splits words, as in pg_trgm


def test_symbols_have_no_trigrams() -> None:
    assert trigrams("@") == set()
    assert trigram_similarity("@", "@") == 0.0


def test_trigram_similarity_by_hand() -> None:
    assert trigram_similarity("hilo", "HILO") == 1.0
    # "  h", " hi", "hil", "lo " shared; union of 5 and 6 trigrams is 7.
    assert trigram_similarity("hilo", "hillo") == pytest.approx(4 / 7)


def test_tokens_keep_ward_symbols() -> None:
    text = "c/o pain @ op site, SpO2 95% (RA). # 3:"
    assert tokens(text) == ["c/o", "pain", "@", "op", "site", "spo2", "95%", "ra", "#", "3"]


def test_sentences_split_after_a_full_stop_not_a_decimal() -> None:
    note = "BP 130/90 BT 37.0. IVF infusing. MS given IVTT"
    assert split_sentences(note) == ["BP 130/90 BT 37.0.", "IVF infusing.", "MS given IVTT"]


def test_a_trailing_full_stop_or_colon_is_not_part_of_a_form() -> None:
    assert normalise("M.S.") == "m.s"
    assert normalise("c/o:") == "c/o"
    assert exact_hits("given M.S. at 1545", ENTRIES) == ["G020"]


def test_exact_hits_match_terms_and_variants_case_folded() -> None:
    assert exact_hits("ms given, NAHIHILO pa", ENTRIES) == ["G010", "G020"]
    assert exact_hits("msg hilom", ENTRIES) == []  # whole tokens only


def test_trigram_ranking_keeps_close_spellings_only() -> None:
    assert trigram_ranking("pt nahihillo", ENTRIES) == ["G010"]
    assert trigram_ranking("pt resting", ENTRIES) == []


def test_rrf_by_hand() -> None:
    # b: 1/62 + 1/61; a: 1/61; c: 1/62.
    assert rrf([["a", "b"], ["b", "c"]]) == ["b", "a", "c"]
    assert rrf([["x"], []]) == ["x"]


def test_cosine_ranking_orders_by_angle_then_id() -> None:
    passages = {"b": [1.0, 0.0], "a": [0.0, 1.0], "c": [1.0, 1.0]}
    assert cosine_ranking([1.0, 0.1], passages) == ["b", "c", "a"]
    assert cosine_ranking([0.0, 0.0], passages) == ["a", "b", "c"]


def test_found_at_counts_an_exact_hit_past_k() -> None:
    assert found_at(["a", "b"], "b", 1) is False
    assert found_at(["a", "b"], "b", 1, always=["b"]) is True


def test_misspell_swaps_the_two_middle_letters() -> None:
    assert misspell("nahihilo") == "nahhiilo"
    assert misspell("bantay") == "batnay"
    assert misspell("hilo") is None  # under five letters
    assert misspell("SpO2x") is None  # not letters only
    assert misspell("kissed") is None  # the two middle letters are the same


def test_passage_text_with_and_without_the_example() -> None:
    assert passage_text(MS) == ("MS: morphine sulfate; magnesium sulfate. Example: MS given IVTT")
    assert passage_text(MS, with_example=False) == "MS: morphine sulfate; magnesium sulfate"


def test_build_queries_has_every_kind() -> None:
    notes = [{"text": "Pt nahihilo. MS given IVTT.", "terms": ["G010", "G020"]}]
    queries = build_queries(ENTRIES, notes)
    assert Query("variant", "nahihilo", "G010") in queries
    assert Query("misspelling", "SpO2", "G030") not in queries
    assert Query("example", "MS given IVTT", "G020") in queries
    assert Query("note", "Pt nahihilo.", "G010") in queries
    assert Query("note", "MS given IVTT.", "G020") in queries


def test_a_note_without_its_term_is_refused() -> None:
    with pytest.raises(ValueError, match="G020"):
        build_queries(ENTRIES, [{"text": "Pt resting.", "terms": ["G020"]}])


def test_measure_recall_with_a_fake_embedder() -> None:
    queries = [Query("variant", "M.S.", "G020"), Query("example", "SpO2 95% RA", "G030")]
    embedder = OneHot(ENTRIES)
    recall = measure_recall(embedder, ENTRIES, queries)
    assert recall["variant"]["vector@1"] == 1.0
    assert recall["example"]["fused@1"] == 1.0
    assert recall["variant"]["n"] == 1
    # The example kind searches passages built without the example line.
    kinds = [kind for kind, _ in embedder.calls]
    assert kinds == ["passage", "passage", "query"]
    assert all("Example:" not in t for t in embedder.calls[1][1])


def test_measure_recall_reports_every_query_together() -> None:
    queries = [Query("variant", "M.S.", "G020"), Query("example", "nothing here", "G030")]
    recall = measure_recall(OneHot(ENTRIES), ENTRIES, queries)
    assert recall["all"]["n"] == 2
    assert recall["all"]["vector@1"] == 0.5


def test_queries_without_an_exact_hit_are_counted_apart() -> None:
    # An exact hit is always "found" fused, so only these queries test the vector and trigram legs.
    queries = [Query("variant", "M.S.", "G020"), Query("misspelling", "nahihillo", "G010")]
    recall = measure_recall(OneHot(ENTRIES), ENTRIES, queries)
    assert recall["no exact hit"]["n"] == 1
    assert recall["no exact hit"]["fused@1"] == 1.0  # found by the trigram leg
    assert recall["all"]["n"] == 2


def test_vector_miss_still_found_fused_through_its_exact_hit() -> None:
    class Blind(OneHot):
        def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
            vectors = super().embed(texts, kind)
            return [[0.0, 0.0, 1.0] for _ in vectors] if kind == "query" else vectors

    recall = measure_recall(Blind(ENTRIES), ENTRIES, [Query("variant", "M.S.", "G020")])
    assert recall["variant"]["vector@1"] == 0.0
    assert recall["variant"]["fused@1"] == 1.0


def test_time_notes_gives_median_and_slowest() -> None:
    median, slowest = time_notes(OneHot(ENTRIES), ["Pt nahihilo. MS given.", "SpO2 95%."])
    assert 0.0 <= median <= slowest


def test_directory_mb(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "model.onnx").write_bytes(b"x" * 2_000_000)
    assert directory_mb(tmp_path) == pytest.approx(2.0)


def test_directory_mb_counts_a_hard_linked_file_once(tmp_path: Path) -> None:
    # fastembed's cache links each model file into a second folder.
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / "9e").write_bytes(b"x" * 3_000_000)
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "snapshots" / "model.onnx").hardlink_to(tmp_path / "blobs" / "9e")
    assert directory_mb(tmp_path) == pytest.approx(3.0)


def test_candidates_include_the_two_384_d_models_and_the_ceiling() -> None:
    dims = {c.name: c.dim for c in CANDIDATES}
    assert dims["sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"] == 384
    assert dims["intfloat/multilingual-e5-small"] == 384
    assert dims["intfloat/multilingual-e5-large"] == 1024


def test_main_prints_a_table_per_model(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed = tmp_path / "seed.yaml"
    terms = [
        {
            "id": e.id,
            "term": e.term,
            "variants": list(e.variants),
            "example": e.example,
            "meanings": [{"text": m} for m in e.meanings],
        }
        for e in ENTRIES
    ]
    seed.write_text(yaml.safe_dump({"version": "1", "terms": terms}), encoding="utf-8")
    notes = tmp_path / "notes.yaml"
    notes.write_text(yaml.safe_dump([{"text": "MS given IVTT.", "terms": ["G020"]}]), "utf-8")
    made: list[str] = []

    def fake(candidate: Candidate, cache: Path) -> OneHot:
        made.append(candidate.name)
        return OneHot(ENTRIES)

    code = main(
        [
            "--seed",
            str(seed),
            "--notes",
            str(notes),
            "--cache-dir",
            str(tmp_path / "models"),
            "--model",
            "intfloat/multilingual-e5-small",
        ],
        make_embedder=fake,
        time_load=lambda c, p: 1.25,
    )
    out = capsys.readouterr().out
    assert code == 0
    assert made == ["intfloat/multilingual-e5-small"]
    assert "## intfloat/multilingual-e5-small (384-d, MIT)" in out
    assert "| note | 1 |" in out
    assert "load + first embed in a fresh process: 1.25 s" in out


def test_main_refuses_an_unknown_model(tmp_path: Path) -> None:
    seed = tmp_path / "seed.yaml"
    seed.write_text(yaml.safe_dump({"version": "1", "terms": []}), encoding="utf-8")
    code = main(["--seed", str(seed), "--cache-dir", str(tmp_path), "--model", "nope"])
    assert code == 2


def test_onnxruntime_telemetry_is_off_before_fastembed_loads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # ONNX Runtime reads ORT_DISABLE_TELEMETRY when it starts; switching it off later is too late.
    seen: list[str | None] = []

    class TextEmbedding:
        def __init__(self, name: str, cache_dir: str) -> None:
            seen.append(os.environ.get("ORT_DISABLE_TELEMETRY"))

        @staticmethod
        def list_supported_models() -> list[dict[str, str]]:
            return [{"model": "intfloat/multilingual-e5-large"}]

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = TextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    monkeypatch.delenv("ORT_DISABLE_TELEMETRY", raising=False)
    FastembedEmbedder(CANDIDATES[2], tmp_path)
    assert seen == ["1"]
