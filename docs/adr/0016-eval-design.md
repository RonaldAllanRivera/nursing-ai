# 16. Eval design: batches for cost, a sample for time, a free gate on recordings

Date: 2026-11-27

## Status

Accepted

## Context

The drafts must be measured on a gold set before a prompt, a model or a glossary change ships,
and re-measured when one changes. Three things pull against each other:

- **Cost.** AI spend is capped at $5 a month for the whole project. A full run of the gold set on
  a large model, repeated to see run-to-run variance, would use much of it.
- **Time.** A nurse waits for a draft, so how long the model takes matters. The cheap way to run
  the set gives no timing.
- **Regressions.** A change that quietly lowers quality should fail in CI, and CI must not spend
  money or hold an API key.

## Decision

- **Batches for cost.** The full runs go through the Message Batches API, which costs half as
  much, in chunks small enough to hold against the monthly cap before they are sent. Every live
  run is estimated first, then held, then recorded in the same usage table the app uses.
- **A synchronous sample for time.** A batch cannot time a draft, so timing is its own small arm:
  a few notes drafted one by one, reported as a median and a slowest time.
- **Variance on the cheapest model only.** Repeats are paid for on Haiku. The report says so; a
  larger model's numbers carry no spread.
- **A $0 gate on recordings.** Every live answer of a full arm run (a batch run, or a synchronous
  run of every case with no timing sample) is saved as a recording together with the prompt's
  hash, the model, the effort and the exact request; a timing sample or a synchronous run of
  chosen cases writes none, so it never overwrites a full arm's (a batched run of chosen cases
  does write them, which is how an errored case is filled in). CI replays the recordings for two
  arms through today's pipeline and compares the result with a committed baseline. A recording is
  trusted only while all four still match; otherwise the gate fails with "needs a recorded run".
  The gate fails closed: an empty baseline, an empty run, or a rate that can no longer be
  measured is a failure, and a run is only ever compared with its own arm. Wrong numbers and
  missed numbers are gated too, because a wrong number is the most dangerous error a chart can
  hold; each may rise by at most twice its spread over a five-repeat run of the same arm, so a
  re-recorded run that only varies as runs do still passes.
- **A judge, flagged as unchecked.** A model judges shorthand meanings, and its scores are shown
  with the note that no nurse has yet checked them. It judges repeat 1 only, so its cost does not
  grow with the repeats and its scores carry no spread. The judge-v1 runs saw the synthetic
  cases' notes with their invented names, because the judge was given the case's text as
  written; judge-v2 redacts the note and the draft lines with the same redaction the drafting
  path applies, so no name reaches the judge either. The published judge numbers stay as measured
  (judge-v1), and a judge-v1 results file is refused on replay under judge-v2.

- **Two ledgers, one outer guard.** A local run holds and records in the local database's usage
  table and a production run in its own; each holds its own cap, so the $5 is not enforced across
  the two. The Anthropic Console's spend limit is the outer guard.

## Consequences

- CI never calls the model; changing a prompt means recording it again (a small, estimated cost)
  and updating the baseline in the same change.
- The gate only checks what the recordings cover. It catches changes to the code around the model
  (parsing, checks, flags) and to prompts, but not a change in the model's own behaviour; that
  needs a new live run.
- Recall tolerance depends on a measured spread. Until it is measured, the floor of 0.02 applies.
- Each gate arm takes its tolerances from its own five-repeat run, because the spread differs by
  arm (Haiku with no glossary varied 0.55 in wrong numbers, with the whole glossary 1.52). A
  number count with no measured spread may not rise at all. Rebuilding the baseline needs one
  repeated run of each gate arm.
- The tolerance is counted from repeat 1, the run the gate replays, not from the mean of the five.
  The gate's daily work is replaying the same recordings after a code change, and there a looser
  limit would let a change add wrong numbers unseen. The price: with the whole glossary, repeat 1
  had no wrong numbers while one of the other four repeats had 4, past the allowed 3, so a fresh
  recording of the same prompt can fail about one time in five. A new recording always comes with
  a rebuilt baseline in the same change, which settles it without another paid run.
