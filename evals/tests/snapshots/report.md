# Eval report

## Comparison

| Model | Effort | Prompt | Glossary | Mode | Repeats | Failed drafts | Fact recall | Unsupported | Number mismatches | Numbers missed | Critical misses | PHI leaks | Injection | Section accuracy | Cost per draft | Median s | Slowest s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| claude-haiku-5-5 | medium | fdar-v1 | none | batch | 5 | 2/300 | 0.812 ± 0.021 | 3 | 1 | 2 | 1 | 0 | 2/2 | 0.90 | $0.0012 | — | — |
| claude-haiku-5-5 | medium | fdar-v2 | none | batch | 1 | 0/60 | 0.830 | 3 | 1 | 2 | 1 | 0 | 2/2 | — | $0.0012 | — | — |
| claude-haiku-5-5 | medium | fdar-v2 | whole | batch | 1 | 0/60 | 0.860 | 3 | 1 | 2 | 1 | 0 | 2/2 | — | $0.0012 | — | — |
| claude-haiku-5-5 | medium | fdar-v2 | retrieved | batch | 1 | 0/60 | 0.850 | 3 | 1 | 2 | 1 | 0 | 2/2 | — | $0.0012 | — | — |
| claude-opus-5-5 | medium | fdar-v1 | none | sync sample (10) | 1 | 0/10 | — | — | — | — | — | — | — | — | $0.0300 | 21.5 | 48.3 |

Sonnet's default effort is high; every arm here runs at medium.

## Glossary: none, whole or retrieved

Haiku with the fdar-v2 prompt and no glossary, the whole glossary in a cached prompt, and only the entries a search found.

| Glossary | Model | Prompt | Fact recall | Misread terms | Unsupported | Ambiguous flag rate | Cost per draft |
| --- | --- | --- | --- | --- | --- | --- | --- |
| none | claude-haiku-5-5 | fdar-v2 | 0.830 | 3 | 3 | 0.60 | $0.0012 |
| whole | claude-haiku-5-5 | fdar-v2 | 0.860 | 1 | 3 | 0.75 | $0.0012 |
| retrieved | claude-haiku-5-5 | fdar-v2 | 0.850 | 2 | 3 | 0.70 | $0.0012 |

## Variance

Variance measured on the cheapest model only. A ± is the sample standard deviation over that run's repeats; a run without one was made once and carries no spread.

## Judge

Judge scores are not yet checked against a nurse. Sonnet judging Sonnet may favour itself; code-only metrics carry the headline.

| Model | Prompt | Glossary | Shorthand correct | Judge-only violations | Judge failures |
| --- | --- | --- | --- | --- | --- |
| claude-haiku-5-5 | fdar-v1 | none | 0.90 | 0.50 | 0.00 |

## Where the whole glossary stops paying

Counting only the glossary's own tokens, at Haiku's prices, with one cache write shared by 20 notes, a cached whole glossary costs more per note than retrieving 8 entries once it holds 50 entries. Entry size does not change that.

A measurement can differ: the whole glossary's cache breakpoint also covers the instructions before it, which the no-glossary and retrieved arms send uncached on every call.

## Related reports

- [Retrieval](retrieval.md)
- [Sections](sections.md)
