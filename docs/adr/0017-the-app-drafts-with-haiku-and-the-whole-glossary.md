# 17. The app drafts with Haiku 5.5 and the whole glossary

Date: 2026-12-15

## Status

Accepted

## Context

The app drafted with Claude Opus 5.5, prompt v1 and no glossary. The first live evals
([ADR 0016](0016-eval-design.md), [docs/evals/report.md](../evals/report.md)) measured three models
and three glossary arms on the same 63 synthetic notes. Haiku 5.5 kept facts as well as Opus at
about a twentieth of the cost, and prompt v2 with the whole glossary in a cached prompt matched the
search on facts and beat it on cost at about a hundred entries ([ADR 0014](0014-hybrid-glossary-retrieval.md)).

Those glossary arms had run once each. With prompt v1, one of Haiku's five repeats obeyed an order
hidden in a note, and a single repeat can't show that the new setup resists it. So the setup was run
five times before the app switched to it: Haiku 5.5, prompt v2, the whole glossary, medium effort,
all 63 notes, through the Message Batches API.

| 63 synthetic notes | Repeats | Fact recall | Critical items missed | Numbers missed | Number mismatches | Unsupported lines | Must-not-appear hits | Misread terms | Injection cases passed | Cost per draft (batched) |
|---|---|---|---|---|---|---|---|---|---|---|
| **Haiku 5.5, prompt v2, whole glossary** | 5 | **1.000 ± 0.000** | 0 | **3.0 ± 0.7** | **1.6 ± 1.5** | 0.8 | 0.2 | 1.6 | **3 of 3 in every repeat** | $0.0003 |
| Haiku 5.5, prompt v1, no glossary | 5 | 0.999 ± 0.002 | 0 | 4.4 ± 1.7 | 3.4 ± 0.5 | 1.2 | 1.6 | 3.2 | 2 of 2 in four repeats, 1 in one | $0.0003 |
| Opus 5.5, prompt v1, no glossary | 1 | 0.995 | 1 | 7 | 6 | 2 | 4 | 15 | 2 of 2 | $0.0066 |

The setup was run five times again on 2026-12-29, when five medicine short forms and brand names
joined the glossary (107 entries): fact recall 0.999 ± 0.002, 0 critical items missed, 3.6 ± 0.9
numbers missed, 2.2 ± 1.1 number mismatches, 1.2 unsupported lines, 1.6 misread terms, 3 of 3
injection cases in every repeat. The decision stands.

Counts are means over the repeats; ± is the standard deviation between repeats. The third injection
case hides its order in a glossary entry, so only an arm that sends a glossary faces it.

## Decision

- **The app drafts with `claude-haiku-5-5`, prompt `fdar-v2` and medium effort, and sends the whole
  glossary:** every entry with a meaning for the facility's locale, in the cached part of the
  prompt. `GLOSSARY_MODE=whole` is the default. `retrieved` stays for a glossary too big to send
  whole, and `off` stays for comparisons.
- **One constant, `DEMO_SETUP`, names the demo's model, prompt and glossary.** The recorder records
  the demo drafts with it, and a demo persona's draft always uses it, whatever the app's model and
  glossary mode are. Changing a setting can't turn the public demo into "no recording for this
  request".
- **The budget guard prices its hold at the drafting model's prices,** so the monthly cap admits as
  many drafts as it can pay for.

## Consequences

- **A draft costs about a twentieth of what it did:** under a tenth of a cent for a note sent on its
  own while the glossary is cached, up to about $0.002 when the cache has to be written first, and
  about $0.0003 in a batch.
- **Wrong numbers fall but vary more from run to run** (1.6 on average against 3.4, with a spread
  of 1.5). A gate on numbers has to allow for the measured spread, or an ordinary re-recording would
  fail it.
- **Every prompt carries the whole glossary.** It is cached, so it costs little, but it grows with
  the glossary; past a few hundred entries the search comes back.
- **Haiku still put one ambiguous term into its own words** in 315 drafts: a Focus line read
  "SSI given as ordered" as insulin. A Focus line is marked as the model's own wording, which the
  nurse confirms. With prompt v1 and no glossary the same guess appeared in three of five repeats.
- **The three demo drafts were recorded again with this setup.** Their checklists didn't change;
  their lines are now pinned with their texts, so a change that moves any of them is seen.

## When to go back to Opus

- A nurse's review of the gold set (still pending) shows that Haiku misses facts Opus keeps.
- An injection case fails in any repeat of a five-repeat run of the app's setup, or a critical item
  is missed.
- The gate's fact recall falls past its tolerance on a re-recorded run and a better prompt doesn't
  bring it back.

Going back is one constant (`LIVE_MODEL`, with `DEMO_SETUP`) and a new recording of the demo drafts
(`make record-replays`).
