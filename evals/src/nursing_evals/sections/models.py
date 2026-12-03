"""The five section classifiers: three learned on text features and two plain baselines.

Every model is trained fresh on each run (it takes well under a second) and keeps its library
defaults apart from the few settings named here, so there is nothing to tune and nothing to save.
"""

import re
from collections.abc import Sequence
from contextlib import AbstractContextManager
from typing import Final, Literal, Protocol, cast

from sklearn.dummy import DummyClassifier  # pyright: ignore[reportMissingTypeStubs]
from sklearn.feature_extraction.text import TfidfVectorizer  # pyright: ignore[reportMissingTypeStubs]
from sklearn.linear_model import LogisticRegression  # pyright: ignore[reportMissingTypeStubs]
from sklearn.naive_bayes import ComplementNB  # pyright: ignore[reportMissingTypeStubs]
from sklearn.pipeline import FeatureUnion, Pipeline  # pyright: ignore[reportMissingTypeStubs]
from sklearn.svm import LinearSVC  # pyright: ignore[reportMissingTypeStubs]
from threadpoolctl import threadpool_limits  # pyright: ignore[reportMissingTypeStubs]

from nursing_evals.cases import Section
from nursing_evals.sections.dataset import SECTIONS, SEED

ModelName = Literal["logistic_regression", "linear_svc", "complement_nb", "majority", "keywords"]
MODEL_NAMES: Final[tuple[ModelName, ...]] = (
    "logistic_regression",
    "linear_svc",
    "complement_nb",
    "majority",
    "keywords",
)
MAIN_MODEL: Final[ModelName] = "logistic_regression"

# Written from the verbs FDAR notes usually use; not tuned on the scores.
ACTION_WORDS: Final = frozenset(
    {
        "given", "gave", "administered", "started", "inserted", "hooked", "regulated", "applied",
        "done", "performed", "informed", "referred", "notified", "instructed", "encouraged",
        "assisted", "positioned", "repositioned", "turned", "elevated", "suctioned", "changed",
        "removed", "provided", "offered", "placed", "taught", "monitored", "pinainom", "binigyan",
    }
)  # fmt: skip
RESPONSE_WORDS: Final = frozenset(
    {
        "tolerated", "relieved", "relief", "improved", "decreased", "subsided", "resolved",
        "responded", "effective", "after", "post", "now", "still",
    }
)  # fmt: skip
_NOT_A_WORD: Final = re.compile(r"[^a-z0-9]+")


# On a busy machine the BLAS pools' threads wait on each other: a fit on a few hundred phrases goes
# from about 1 s to about 0.02 s on one thread. Every learned call runs inside this limit.


def _one_thread() -> AbstractContextManager[object]:
    return threadpool_limits(limits=1)  # pyright: ignore[reportUnknownVariableType]


class SectionModel(Protocol):
    def fit(self, texts: Sequence[str], labels: Sequence[Section]) -> None: ...

    def predict(self, texts: Sequence[str]) -> list[Section]: ...

    def probabilities(self, texts: Sequence[str]) -> list[dict[Section, float]] | None: ...


def _section(label: object) -> Section:
    """Narrow a label that came out of scikit-learn back to a plain Section string."""
    text = str(label)
    for section in SECTIONS:
        if text == section:
            return section
    msg = f"{text!r} is not a section"
    raise ValueError(msg)


def _features() -> FeatureUnion:
    return FeatureUnion(
        [
            ("characters", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5))),
            # Keeps one-letter shorthand words that the default token pattern drops.
            (
                "words",
                TfidfVectorizer(
                    analyzer="word",
                    ngram_range=(1, 1),
                    token_pattern=r"(?u)\b\w+\b",  # noqa: S106 (a regex, not a password)
                ),
            ),
        ]
    )


class _KeywordModel:
    """Looks for a few usual verbs; learns nothing."""

    def fit(self, texts: Sequence[str], labels: Sequence[Section]) -> None:
        """Nothing to store."""

    def predict(self, texts: Sequence[str]) -> list[Section]:
        return [self._label(text) for text in texts]

    def probabilities(self, texts: Sequence[str]) -> list[dict[Section, float]] | None:
        return None

    @staticmethod
    def _label(text: str) -> Section:
        words = set(_NOT_A_WORD.split(text.lower()))
        if words & RESPONSE_WORDS:
            return "R"
        if words & ACTION_WORDS:
            return "A"
        return "D"


class _LearnedModel:
    """A scikit-learn estimator behind the SectionModel interface, with plain-string labels."""

    def __init__(self, estimator: object, *, text_features: bool, probabilistic: bool) -> None:
        steps: list[tuple[str, object]] = [("classifier", estimator)]
        if text_features:
            steps.insert(0, ("features", _features()))
        self._pipeline = Pipeline(steps)
        self._probabilistic = probabilistic
        self._only: Section | None = None  # set when training saw a single section

    def fit(self, texts: Sequence[str], labels: Sequence[Section]) -> None:
        # Logistic regression and the SVC refuse a single class; the answer is then obvious.
        self._only = labels[0] if len(set(labels)) == 1 else None
        if self._only is None:
            with _one_thread():
                self._pipeline.fit(list(texts), list(labels))  # pyright: ignore[reportUnknownMemberType]

    def predict(self, texts: Sequence[str]) -> list[Section]:
        if self._only is not None:
            return [self._only] * len(texts)
        with _one_thread():
            predicted = cast("list[object]", self._pipeline.predict(list(texts)).tolist())  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return [_section(label) for label in predicted]

    def probabilities(self, texts: Sequence[str]) -> list[dict[Section, float]] | None:
        if not self._probabilistic:
            return None
        if self._only is not None:
            return [{s: float(s == self._only) for s in SECTIONS} for _ in texts]
        classes = [_section(c) for c in cast("list[object]", self._pipeline.classes_.tolist())]  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        with _one_thread():
            rows = cast("list[list[float]]", self._pipeline.predict_proba(list(texts)).tolist())  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return [
            {s: (float(row[classes.index(s)]) if s in classes else 0.0) for s in SECTIONS}
            for row in rows
        ]


def make_model(name: ModelName, seed: int = SEED) -> SectionModel:
    """A new, untrained model; the seed only matters to the models that use randomness."""
    match name:
        case "logistic_regression":
            return _LearnedModel(
                LogisticRegression(class_weight="balanced", max_iter=1000, random_state=seed),
                text_features=True,
                probabilistic=True,
            )
        case "linear_svc":
            return _LearnedModel(
                LinearSVC(class_weight="balanced", random_state=seed),
                text_features=True,
                probabilistic=False,
            )
        case "complement_nb":
            return _LearnedModel(ComplementNB(), text_features=True, probabilistic=True)
        case "majority":
            return _LearnedModel(
                DummyClassifier(strategy="most_frequent"), text_features=False, probabilistic=False
            )
        case "keywords":
            return _KeywordModel()
