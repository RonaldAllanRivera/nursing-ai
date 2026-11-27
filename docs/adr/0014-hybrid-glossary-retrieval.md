# 14. Hybrid glossary retrieval

Date: 2026-11-27

## Status

Accepted

## Context

The glossary explains ward shorthand and Taglish to the model. Before a note is drafted, the search
must pick the few entries that explain words the nurse wrote. Two mistakes matter, and they are not
equal. Missing an ambiguous abbreviation the nurse actually wrote (MS: morphine or magnesium) is
the one the search must not make. Telling the model about a word the nurse did not write is worse
than noise: the quote check can confirm that a quote is the nurse's words, but it cannot catch a
meaning the model takes from an entry the nurse never wrote.

The search runs on the redacted note (names are already placeholders), on the worker, with the
local embedding model chosen in ADR 0013. The measurements below are in `docs/evals/retrieval.md`,
which `python -m nursing_core.glossary.evaluate` regenerates at no cost.

## Decision

**Three searches, merged by rank.**

- *Exact:* a term or variant written in the note, whole tokens, case-folded. It exists because the
  nurse's own spelling is the strongest evidence there is. It uses the one tokenizer the drafting
  pipeline uses, so "IVF #2", "O2 sat" and "U/O" are found as written.
- *Trigram:* `pg_trgm` similarity of a written word to each form of an entry (term or variant)
  separately, kept at 0.6 or more. It exists for misspellings ("nahihillo").
- *Vector:* each sentence of the note (placeholders removed) is embedded as a query and its 5
  nearest entries by cosine distance are kept; an entry's distance is its best over all the
  sentences. It exists for words the glossary does not list in any spelling.

**Fusion.** Reciprocal rank fusion with k = 60: an entry's score is the sum over the legs that
hold it of 1 / (60 + rank), added with `math.fsum` so the order of the legs cannot change a score.
Only ranks are used, so a hit count, a similarity and a distance need no common scale.

**The trigram threshold and the length floor.** 0.6 against each form, never against the joined
text. A word with fewer than 4 letters or digits is never trigram-matched: "ivf" scores 0.667
against "IVF #2", so a plain "IVF" would otherwise explain a bottle number the nurse did not write.
Short abbreviations are matched exactly or not at all.

**What reaches the prompt.** Every exact hit is returned, whatever the cap says, first. Then the
best other entries with a trigram hit, by fused score, until the prompt-ready entries number
`top_k` = 8 (the cap counts entries that may reach the prompt, not entries found). An entry found
only by the vector leg is returned for measurement, at its fused place, but only when it ranks
above the last prompt-ready entry: it can reorder and never displaces, and it never reaches the
model's prompt.

**The fused threshold: `MIN_FUSED = 0.015`.** An entry with no exact hit is dropped below this
score; exact hits ignore it. One leg alone scores at most 1/61 = 0.0164, and a leg's 7th place
scores 1/67 = 0.0149, so the constant drops a trigram-only hit ranked 7th or lower in the trigram
list and keeps everything above it, including every entry two legs agree on. It is the largest
threshold in the evaluation's noise table that loses nothing:

| min fused | extra per gold note | extra per example | doubled-letter terms found |
|---|---|---|---|
| 0 | 0.00 | 0.01 | 31 of 40 |
| 0.014 | 0.00 | 0.01 | 31 of 40 |
| **0.015** | 0.00 | 0.01 | 31 of 40 |
| 0.016 | 0.00 | 0.01 | 29 of 40 |
| 0.0165 | 0.00 | 0.01 | 27 of 40 |
| 0.03 | 0.00 | 0.01 | 26 of 40 |
| 0.035 | 0.00 | 0.00 | 0 of 40 |

"Extra" counts entries that reach the prompt without being an exact hit, a vector-only hit or one
of the note's own terms: 50 gold notes and 99 one-line glossary examples. Noise is nearly absent
at every threshold (one extra entry in 99 examples, none in the gold notes), so the threshold
cannot buy much; it is a margin, and it is set where the measurement says it costs nothing. From
0.016 up it starts to demand two legs and loses misspellings the trigram leg finds alone. The
"found" column is not 40 of 40 at any threshold because in notes already holding many exact hits
the 8-entry cap leaves no room for a trigram hit. The constant is `MIN_FUSED` in
`nursing_core.glossary.retrieval`, and a test pins it to the number stated here.

**The ward's locale.** An entry with no meaning for the facility's locale is dropped from every
leg before any search: a US-only meaning is never found for a Philippine ward, and the reverse.

**The title rule and the capitals rule.** "Ms" or "Ms." written with a capital M and followed by a
capitalised word or a name placeholder is a title, not the abbreviation MS, and is not a hit. A
form written as a plain word ("pt", "pa") does not match the same letters written in capitals
only ("PT" is physical therapy, "PA" is not Taglish "pa"); a glossary form in capitals matches any
case, so the glossary lists capitals forms as variants where they mean the same thing.

**Flags come from the packaged seed.** The table has no column for an entry's flag rule, so the
retriever reads each entry's flag from the seed it was built with and keeps the default for an
entry the seed lacks.

**No vector index until the glossary nears 10,000 rows.** At 100 entries an exact scan of the
vectors is a few milliseconds and always right; an approximate index would add recall error and a
build step for nothing. Revisit it when the glossary approaches 10,000 rows.

## What the measurement shows

On 496 queries (183 gold-note terms, 271 variants, 21 misspellings, 21 doubled letters), with the
local model:

| recall@5 | exact | trigram | vector | fused | reaches the prompt |
|---|---|---|---|---|---|
| gold term | 0.96 | 0.34 | 0.56 | 0.97 | 0.97 |
| variant | 1.00 | 0.39 | 0.85 | 1.00 | 1.00 |
| two middle letters swapped | 0.00 | 0.14 | 0.71 | 0.76 | 0.14 |
| middle letter doubled | 0.00 | 1.00 | 0.76 | 1.00 | 1.00 |
| all | 0.90 | 0.39 | 0.73 | 0.98 | 0.95 |

**What these numbers can and cannot say.** For the gold-term and variant kinds the exact row is
1.00 by construction: the expected entries are those whose form the sentence holds, and the exact
leg finds forms the same way, so its @1 and @3 show only where in the sentence the word stands.
Those two kinds therefore measure the other legs, and the trigram row of the variant kind mostly
reflects the 4-character floor. A gold term spelt wrongly counts only when the glossary lists the
misspelling as a variant. The real coverage loss is in how many listed terms the glossary holds a
word for: 76 of the 90 distinct listed gold terms (the rest, such as "POD2" and free Taglish
phrases, are skipped and listed in the report). Only the misspelling and doubled-letter kinds show
the legs differing. A gold term that is a phrase ("NPO pa") expects every entry whose form it
holds, and is found when any is; every expected entry is in the prompt for all of them.

Misspellings do worse inside notes than alone: a middle letter doubled reaches the prompt 1.00 of
the time as a single word, but only 31 of 40 times in the notes that write it, because notes that
already hold many exact hits leave the 8-entry cap no room.

**Does the vector leg earn its place?** For the prompt, on these numbers, no measurable gain. A
vector-only entry never reaches the prompt, but the leg is not inert there: it adds to an entry's
fused score, which decides which trigram hits clear `MIN_FUSED` and which fill the cap, so it can
change which entries reach the model. The measurement shows it adding none: the prompt row equals
what the exact and trigram legs find. It finds 71% of swapped-letter misspellings and 76% of
doubled-letter ones that the exact leg cannot, but those finds are vector-only and are not sent.
Fusing lowers doubled-letter recall@1 of the fused order from 1.00 (trigram alone) to 0.86; the
prompt row stays at 1.00, so that drop never reaches the model. The fused order with the vector
leg weighted to 0 was not measured, so this record does not drop the leg. ADR 0013 allows weighting
it to 0, and a follow-up measuring prompt recall with the leg at weight 0 would settle it and save
the model's 465 MB and about 3 seconds of cold start. Until then it stays, because it is built and
measured and has shown no harm to the prompt.

## Known misses

- Tokens written letters-first with a digit, such as "POD2" and "x1", and a glued "1.5L".
- A term glued to a word by punctuation the tokenizer keeps in a word (":BP", "-BP", "/BP").
- Swapped middle letters ("nahmiatay"): the trigram leg does not reach 0.6, the vector leg finds
  most of them but never sends them.
- Misspellings in a busy note: only 31 of 40 doubled-letter terms reach the prompt when written in
  a note (1.00 alone), the 8-entry cap leaving no room after many exact hits.
- A word that means something else in English: "for" matches the Philippine "for" entry.
- Free Taglish phrases with no listed word ("pagdating ko", "may dugo") have nothing to find.

## Consequences

- Every exact hit reaches the model, however many; a very long shorthand-heavy note sends a long
  glossary section, and the prompt budget has to allow it.
- A misspelt term in a note that already holds many exact hits may go unexplained, because every
  exact hit is kept and the cap counts the rest.
- Misspellings that swap letters are not explained to the model. The nurse's quote is still shown
  as she wrote it; the model is only told less.
- `retrieve` and the evaluation share one code path (`search`, then `select`), so the report
  measures what runs in production, and re-running it after any change to the search shows the
  effect.
