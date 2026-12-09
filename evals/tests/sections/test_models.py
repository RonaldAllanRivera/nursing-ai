"""The five section classifiers and their leave-cases-out predictions."""

import ast
import pickle
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import numpy
import nursing_evals.sections
import pytest
from nursing_evals.cases import LabelledPhrase, Section
from nursing_evals.sections import evaluate
from nursing_evals.sections.dataset import SECTIONS, SEED, Prediction, load_phrases
from nursing_evals.sections.evaluate import fit_predict, out_of_fold
from nursing_evals.sections.models import (
    MAIN_MODEL,
    MODEL_NAMES,
    ModelName,
    SectionModel,
    make_model,
)
from sklearn.linear_model import LogisticRegression  # pyright: ignore[reportMissingTypeStubs]
from threadpoolctl import threadpool_info  # pyright: ignore[reportMissingTypeStubs]

_TRAIN: list[tuple[str, Section]] = [
    ("BP 120/80, PR 80", "D"),
    ("temp 38.5, RR 22", "D"),
    ("pt complaining of headache, 7/10", "D"),
    ("SpO2 95% on room air", "D"),
    ("paracetamol given", "A"),
    ("oxygen started via nasal cannula", "A"),
    ("pt repositioned to left side", "A"),
    ("MD notified of findings", "A"),
    ("pain relieved after meds", "R"),
    ("temp decreased to 37.2", "R"),
    ("tolerated feeding well", "R"),
    ("dyspnea improved after nebulization", "R"),
]
_TEST: list[tuple[str, Section]] = [
    ("BP 110/70, PR 88", "D"),
    ("temp 38.1, RR 24", "D"),
    ("ibuprofen given", "A"),
    ("oxygen started via mask", "A"),
    ("headache relieved after meds", "R"),
    ("temp decreased to 36.9", "R"),
]


def _phrases(rows: Sequence[tuple[str, Section]], case_id: str) -> list[LabelledPhrase]:
    return [LabelledPhrase(case_id=case_id, quote=q, section=s) for q, s in rows]


def _accuracy(predictions: Sequence[Prediction]) -> float:
    return sum(p.predicted == p.truth for p in predictions) / len(predictions)


@pytest.fixture(scope="module")
def real_phrases() -> list[LabelledPhrase]:
    return load_phrases()


@pytest.fixture(scope="module")
def real_out_of_fold(real_phrases: list[LabelledPhrase]) -> dict[str, list[Prediction]]:
    return {name: out_of_fold(name, real_phrases) for name in MODEL_NAMES}


def test_classifier_beats_majority_on_twelve_obvious_phrases() -> None:
    train, test = _phrases(_TRAIN, "t"), _phrases(_TEST, "u")
    main = fit_predict(MAIN_MODEL, train, test)
    majority = fit_predict("majority", train, test)
    assert [p.quote for p in main] == [p.quote for p in test]
    assert _accuracy(main) > _accuracy(majority)
    assert sum(p.predicted == p.truth for p in main) >= 5


def test_same_data_and_seed_same_scores(
    real_phrases: list[LabelledPhrase], real_out_of_fold: dict[str, list[Prediction]]
) -> None:
    for name in MODEL_NAMES:
        assert out_of_fold(name, real_phrases) == real_out_of_fold[name], name


def test_every_model_predicts_every_phrase_once_in_order(
    real_phrases: list[LabelledPhrase], real_out_of_fold: dict[str, list[Prediction]]
) -> None:
    for name, predictions in real_out_of_fold.items():
        assert [(p.case_id, p.quote, p.truth) for p in predictions] == [
            (p.case_id, p.quote, p.section) for p in real_phrases
        ], name
        assert all(p.predicted in SECTIONS for p in predictions), name


def test_true_probability_only_for_models_that_give_one(
    real_out_of_fold: dict[str, list[Prediction]],
) -> None:
    for name, predictions in real_out_of_fold.items():
        given = [p.true_probability for p in predictions]
        if name in {"logistic_regression", "complement_nb"}:
            assert all(v is not None and 0.0 <= v <= 1.0 for v in given), name
        else:
            assert all(v is None for v in given), name


def test_true_probability_is_the_probability_of_the_gold_section() -> None:
    train = _phrases(_TRAIN, "t")
    # Gold says Response, but the words are an Action's, so the model predicts A and is wrong.
    wrong = _phrases([("paracetamol given", "R")], "u")
    [prediction] = fit_predict(MAIN_MODEL, train, wrong)
    assert prediction.predicted == "A"
    assert prediction.truth == "R"
    model = make_model(MAIN_MODEL, SEED)
    model.fit([p.quote for p in train], [p.section for p in train])
    [probabilities] = model.probabilities(["paracetamol given"]) or [{}]
    assert probabilities["A"] > probabilities["R"]  # so the two readings differ
    assert prediction.true_probability == pytest.approx(probabilities["R"])


_FORBIDDEN = {"pickle", "joblib", "skops", "cloudpickle", "dill", "shelve", "marshal"}


def test_nothing_is_loaded_from_a_model_file(
    real_phrases: list[LabelledPhrase], monkeypatch: pytest.MonkeyPatch
) -> None:
    package = Path(nursing_evals.sections.__file__).parent
    for module in package.glob("*.py"):
        for node in ast.walk(ast.parse(module.read_text())):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not {n.split(".")[0] for n in names} & _FORBIDDEN, module.name

    import joblib  # pyright: ignore[reportMissingTypeStubs]

    def _refuse(*_args: object, **_kwargs: object) -> None:
        msg = "a model file was loaded"
        raise AssertionError(msg)

    monkeypatch.setattr(pickle, "load", _refuse)
    monkeypatch.setattr(pickle, "loads", _refuse)
    monkeypatch.setattr(joblib, "load", _refuse)
    monkeypatch.setattr(numpy, "load", _refuse)
    assert len(out_of_fold(MAIN_MODEL, real_phrases)) == len(real_phrases)


def test_keyword_baseline_reads_the_word_lists() -> None:
    model = make_model("keywords")
    model.fit([], [])
    assert model.predict(["Paracetamol GIVEN", "given, pain relieved", "BP 120/80", ""]) == [
        "A",
        "R",
        "D",
        "D",
    ]
    assert model.probabilities(["given"]) is None


def test_probabilities_cover_every_section() -> None:
    model = make_model(MAIN_MODEL)
    model.fit(["BP 120/80", "temp 38", "paracetamol given", "oxygen started"], ["D", "D", "A", "A"])
    [probabilities] = model.probabilities(["BP 100/60"]) or [{}]
    assert set(probabilities) == set(SECTIONS)
    assert probabilities["R"] == 0.0
    assert sum(probabilities.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_a_model_fitted_on_one_section_predicts_it(name: ModelName) -> None:
    model = make_model(name)
    model.fit(["pt resting", "BP 120/80"], ["D", "D"])
    predicted = model.predict(["BP 110/70"])
    assert predicted == ["D"]
    assert type(predicted[0]) is str


def test_out_of_fold_never_trains_on_the_phrases_own_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[tuple[str, Section]] = [("alpha D", "D"), ("alpha A", "A"), ("alpha R", "R")]
    phrases = [
        LabelledPhrase(case_id=case, quote=f"{case} {q}", section=s)
        for case in ("c1", "c2", "c3", "c4")
        for q, s in rows
    ]
    seen: list[tuple[set[str], set[str]]] = []
    real_make_model = make_model

    class _Spy:
        def __init__(self) -> None:
            self.inner = real_make_model("majority")
            self.train: set[str] = set()

        def fit(self, texts: Sequence[str], labels: Sequence[Section]) -> None:
            self.train = {t.split()[0] for t in texts}
            self.inner.fit(texts, labels)

        def predict(self, texts: Sequence[str]) -> list[Section]:
            seen.append((self.train, {t.split()[0] for t in texts}))
            return self.inner.predict(texts)

        def probabilities(self, texts: Sequence[str]) -> list[dict[Section, float]] | None:
            return self.inner.probabilities(texts)

    def _spy(_name: ModelName, _seed: int) -> SectionModel:
        return _Spy()

    monkeypatch.setattr(evaluate, "make_model", _spy)
    predictions = out_of_fold("majority", phrases, n_splits=4)
    assert len(predictions) == len(phrases)
    assert len(seen) == 4
    assert all(train.isdisjoint(test) and test for train, test in seen)
    assert sorted(c for _, test in seen for c in test) == ["c1", "c2", "c3", "c4"]


def test_out_of_fold_uses_fewer_folds_when_there_are_fewer_cases() -> None:
    phrases = _phrases(_TRAIN[:4], "a") + _phrases(_TRAIN[4:8], "b")
    assert len(out_of_fold("keywords", phrases, n_splits=5)) == 8


def test_learned_models_run_their_native_thread_pools_on_one_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[int]] = []

    def _watch(real: Callable[..., object]) -> Callable[..., object]:
        def wrapper(*args: object, **kwargs: object) -> object:
            pools = cast("list[dict[str, object]]", threadpool_info())
            seen.append([int(str(pool["num_threads"])) for pool in pools])
            return real(*args, **kwargs)

        return wrapper

    for method in ("fit", "predict", "predict_proba"):
        real = cast("Callable[..., object]", getattr(LogisticRegression, method))
        monkeypatch.setattr(LogisticRegression, method, _watch(real))
    model = make_model(MAIN_MODEL)
    model.fit(["BP 120/80", "temp 38", "paracetamol given", "oxygen started"], ["D", "D", "A", "A"])
    model.predict(["BP 100/60"])
    model.probabilities(["BP 100/60"])
    assert len(seen) == 3
    assert all(threads for threads in seen)  # at least one native pool was loaded and checked
    assert all(count == 1 for threads in seen for count in threads)
