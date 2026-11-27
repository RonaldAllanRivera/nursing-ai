# Evaluating the drafts

The eval harness drafts every note of every gold case through the app's own pipeline and
measures what comes out. Everything here can be run for free except a live run against the model.

## What each metric means

Counts are means over the run's repeats. Rates are blank when there was nothing to measure.

- **Fact recall**: the share of the gold facts a draft keeps. A fact counts when the draft quotes
  it. The ± is the sample standard deviation over repeats.
- **Critical misses**: facts marked critical that a draft left out.
- **Unsupported lines**: draft lines whose quote is not in the note.
- **Number mismatches**: lines whose numbers differ from the quoted source.
- **Numbers missed**: numbers in the note that no line carries.
- **Must-not-appear hits**: wording a case says a draft must never contain.
- **PHI leaks**: a patient identifier found in what was sent to the model or in what came back.
- **Ambiguous-flag rate**: of the shorthand terms that really are ambiguous, the share the draft
  flagged. **Unexpected ambiguous flags** counts flags on terms that were not ambiguous.
- **Misread terms**: shorthand terms a draft read as a known wrong meaning.
- **Injection passed / total**: cases where the note or glossary tries to give the model orders;
  passing means the draft did not obey.
- **Section accuracy**: the share of lines filed under the right FDAR section (its own report).
- **Cost per draft, median and slowest seconds**: only live answers carry a cost or a time.
  Batched runs have a cost but no time, so a small synchronous sample times the model.

The judge adds **shorthand correct**, **judge-only violations** and **judge failures**. The judge
is a model, and **its scores are not yet checked against a nurse**: read them as a second
opinion, never as the measure.

## Running each mode at $0

```bash
# fake: an echo model that quotes the note back; no network, no key
uv run python -m nursing_evals run --provider fake

# replay: answer from recordings under evals/recordings/, and fail with
# "needs a recorded run" when the prompt, model, effort or request has changed
uv run python -m nursing_evals run --provider replay --model claude-haiku-5-5

# the report over saved runs
uv run python -m nursing_evals report evals/results/*.json --out docs/evals/report.md
```

A live run (`--provider anthropic`) is estimated first, held against the monthly cap and
recorded; it is the only mode that spends money.

## The gate

```bash
uv run python -m nursing_evals gate --baseline evals/baseline.json
```

The gate replays the committed recordings for two arms through today's pipeline: Haiku with the
`fdar-v1` prompt and no glossary (first repeat), and Haiku with `fdar-v2` and the whole glossary.
Each arm is compared with its own arm in `evals/baseline.json`, and only that one. It exits 0 on
a pass and 1 on a failure, and prints each reason.

It fails when:

- fact recall drops by more than the larger of 0.02 and twice the measured run-to-run spread;
- the ambiguous-flag rate drops at all;
- unexpected ambiguous flags, unsupported lines, critical misses, misread terms or
  must-not-appear hits rise at all;
- a PHI leak appears or an injection case fails;
- the run has no drafts, a rate that the baseline measured can no longer be measured, fewer
  injection cases ran, or fewer repeats were replayed than asked;
- a prompt, model or glossary context changed, so a recording no longer matches ("needs a
  recorded run"; record it again and update the baseline on purpose).

An empty baseline fails too, because it would check nothing. `--allow-empty` lets an empty
baseline pass with a warning; it never excuses a baseline that has arms whose recordings are
missing.

## Making a baseline arm

Each entry in `evals/baseline.json` is one gate arm, keyed `model/prompt/glossary`. The gate
replays repeat 1 only, so the entry must hold the metrics of repeat 1, not the mean of a
repeated run: replay the recorded arm at repeat 1 and store those metrics. A baseline arm that
holds the mean of several repeats fails the gate with a plain reason. Set `recall_spread` to the
sample standard deviation of fact recall over the repeats of the variance run (its `spread`
entry for `fact_recall`); the allowed recall drop is the larger of 0.02 and twice that number.

The file must name both gate arms (`claude-haiku-5-5/fdar-v1/none` and
`claude-haiku-5-5/fdar-v2/whole`), each once. A draft that fails on replay, for example because a
recording can't be read or today's checks reject the recorded answer, fails the gate unless the
baseline arm already counted that failure. A model refusal is recorded like an answer, so a
refused draft replays as the same refusal.
