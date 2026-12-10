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
The stored `search_text` column and its trigram index, from the first glossary migration, are
written on every import but not used: the search compares each form itself. No migration drops
them yet.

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

**The title rule and the capitals rule.** "Ms" or "Ms." is a title, not the abbreviation MS, only
when a name placeholder follows ("Ms. [PATIENT_1]"); on the typed note it is also a title before
one of the patient's own names. Everything else is MS ("Ms. Received 2mg IV", "Ms Inj 2mg IVTT"),
because reading a morphine order as a title is the one mistake the search must not make. A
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

As measured on 2026-11-27, on 498 queries (185 gold-note terms, 271 variants, 21 misspellings, 21
doubled letters), with the local model:

| recall@5 | exact | trigram | vector | fused | reaches the prompt | prompt, vector leg off |
|---|---|---|---|---|---|---|
| gold term | 0.96 | 0.35 | 0.56 | 0.97 | 0.97 | 0.97 |
| variant | 1.00 | 0.39 | 0.85 | 1.00 | 1.00 | 1.00 |
| two middle letters swapped | 0.00 | 0.14 | 0.71 | 0.76 | 0.14 | 0.14 |
| middle letter doubled | 0.00 | 1.00 | 0.76 | 1.00 | 1.00 | 1.00 |
| all | 0.90 | 0.39 | 0.73 | 0.98 | 0.95 | 0.95 |

The current numbers are in `docs/evals/retrieval.md`, which was measured again later on 542
queries (225 gold terms, 275 variants) and gives gold-term trigram @5 0.31 and fused @5 0.96.

**What these numbers can and cannot say.** For the gold-term and variant kinds every expected entry
is an exact hit by construction (found at unlimited depth): the expected entries are those whose
form the sentence holds, and the exact leg finds forms the same way. An @k below 1.00 in their exact
rows only shows where in the sentence the word stands. Those two kinds therefore measure the other
legs, and the trigram row of the variant kind mostly reflects the 4-character floor. A gold term
spelt wrongly counts only when the glossary lists the misspelling as a variant. A gold term is
placed in the first sentence that holds it, or a form of every entry it expects ("30 gtts/min" holds
gtts by its variant "gtts/min"). The real coverage loss is in how many listed terms the glossary
holds a word for: on 2026-11-27, 76 of the 90 distinct listed gold terms were queried (retrieval.md
now gives 85 of 107). The rest, such as "POD2" and free Taglish phrases, hold no glossary word and
are listed in the report. Only the misspelling and doubled-letter kinds show the legs differing. A
gold term that is a phrase ("NPO pa") expects every entry whose form it holds, and is found when any
is; every expected entry is in the prompt for all of them.

Misspellings do worse inside notes than alone: a middle letter doubled reaches the prompt 1.00 of
the time as a single word, but only 31 of 40 times in the notes that write it, because notes that
already hold many exact hits leave the 8-entry cap no room.

**Does the vector leg earn its place?** No, not for the prompt: measured with the leg's ranking
left out of the fusion (weight 0) and every other rule the same, the prompt loses nothing. A
vector-only entry never reaches the prompt, but the leg is not inert there: it adds to an entry's
fused score, which decides which trigram hits clear `MIN_FUSED` and which fill the cap. With it
off:

- what reaches the prompt is found at least as often at every depth, for every kind. The only
  changes are small gains with the leg off (gold term @1 0.44 to 0.45 and @3 0.87 to 0.88,
  variant @1 0.98 to 0.99): the leg's rank reorders the exact hits, so another word of the
  sentence can come before the one asked for. Re-checked query by query on 2026-12-09 (542
  queries from 21 gold cases), so a one-query loss can't round away: no count drops with the
  leg off, and the gains are gold term @1 96 to 98 of 225 and @3 191 to 193, variant @1 270 to
  271 of 275;
- the same 18 queries miss the prompt (all of them misspellings), and every expected entry of a
  gold term is in the prompt as often (1.00);
- the noise at `MIN_FUSED` is the same (0.00 extra entries per gold note, 0.01 per example), and
  so are the doubled-letter terms found in their notes (31 of 40).

What does not change is everything outside the prompt: the leg still finds 71% of swapped-letter
misspellings and 76% of doubled-letter ones that the exact leg cannot, and those finds are
vector-only and never sent. Fusing lowers doubled-letter recall@1 of the fused order from 1.00
(trigram alone) to 0.86; the prompt row is 1.00 either way.

This record does not drop the leg; it is built, measured, and does no harm to the prompt. But the
model costs 465 MB in the image, about 1 GB of memory at run time and about 3 seconds of cold
start, and on this measurement it buys nothing the model is shown. The measurement-backed choice
is to leave the vector leg out of the search (its weight 0, which ADR 0013 allows) and not bake
the model, until a glossary change or a new gold case shows the prompt gaining from it;
re-running the evaluation shows that. That choice belongs to whoever bakes the model into the
image.

## Known misses

- Tokens written letters-first with a digit, such as "POD2" and "x1", and a glued "1.5L".
- A term glued to a word by punctuation the tokenizer keeps in a word (":BP", "-BP", "/BP").
- Swapped middle letters ("nahmiatay"): the trigram leg does not reach 0.6, the vector leg finds
  most of them but never sends them.
- Misspellings in a busy note: only 31 of 40 doubled-letter terms reach the prompt when written in
  a note (1.00 alone), the 8-entry cap leaving no room after many exact hits.
- A word that means something else in English: "for" matches the Philippine "for" entry. Its
  meaning states its scope first and the ordinary sense ("before a test, procedure or order: ...;
  otherwise the ordinary English 'for'"), so "given for pain" shows a chip that says so.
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
