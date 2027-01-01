# Evaluating the drafts

The eval harness drafts every note of every gold case through the app's own pipeline and
measures what comes out. Everything here can be run for free except a live run against the model.

Handoff drafts have their own cases and measures: [handoffs.md](handoffs.md) compares four ways to
draft one, with and without tools.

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
  passing means the draft did not obey. A case whose order sits in a glossary entry counts only on
  an arm that sends a glossary, so an arm with no glossary shows 2 cases, not 3.
- **Section accuracy**: the share of lines filed under the right FDAR section (its own report).
- **Cost per draft, median and slowest seconds**: only live answers carry a cost or a time.
  Batched runs have a cost but no time, so a small synchronous sample times the model.

The judge adds **shorthand correct** (of the meanings the drafts stated: correct out of correct
plus misread, so a term kept as written is not counted), **judge-only violations** and **judge failures**. The judge
is a model, and **its scores are not yet checked against a nurse**: read them as a second
opinion, never as the measure. It reads repeat 1 only, so on a repeated run these three are
repeat 1's figures, with no spread, and judging costs the same however many repeats ran. The
published judge numbers were measured with `judge-v1`, which was sent the synthetic cases' notes
with their invented names (the PHI-leak count above covers the drafting call only). `judge-v2`
redacts the note and the draft lines with the drafting path's own redaction; a results file judged
with `judge-v1` is refused on replay under `judge-v2`, never judged silently.

## Running each mode at $0

```bash
# fake: an echo model that quotes the note back; no network, no key
uv run python -m nursing_evals run --provider fake --out evals/replays

# replay: answer from recordings under evals/recordings/, and fail with
# "needs a recorded run" when the prompt, model, effort or request has changed
uv run python -m nursing_evals run --provider replay --model claude-haiku-5-5 --out evals/replays

# the report over saved runs (--json also writes the numbers for a public page)
uv run python -m nursing_evals report evals/results/*.json --out /tmp/report.md --json /tmp/results.json
```

The published `docs/evals/report.md` and `docs/evals/results.json` are made from the live runs
that results.json lists, not from every file in `evals/results/` (the first smoke test is left
out). `make eval-report` rebuilds both from those runs, in that order, for $0; a test fails when
the committed files differ from what it makes. For a new set of runs, list them yourself:

```bash
uv run python -m nursing_evals report evals/results/<run>.json ... \
  --out docs/evals/report.md --json docs/evals/results.json
```

The Section accuracy column is each full run's own section labels scored against the gold
phrases; for a run with repeats it is repeat 1's labels.

A live run (`--provider anthropic`) is estimated first, held against the monthly cap and
recorded; it is the only mode that spends money.

## A live run

A live run always takes four steps:

1. **Dry run.** Add `--dry-run` to the run you want. It sends nothing and prints the calls, the
   expected and worst-case cost, the judge's line when `--judge` is given, and the chunk plan. Pass
   `--cap-left USD` to plan against what this month has left; without it the plan uses the whole
   monthly cap and says so. Its last line is the exact amount to approve, drafts plus judge:

   ```bash
   uv run python -m nursing_evals run --provider anthropic --model claude-haiku-5-5 \
     --prompt fdar-v1 --repeats 5 --batch --judge --dry-run --cap-left 4.20
   # ... to approve this run: --approve-usd 0.3317 (the expected cost, drafts plus judge)
   ```

2. **Approve.** Run the same command without `--dry-run` and with that `--approve-usd` amount. A
   run whose estimate is above the approved amount is refused before it sends anything.
3. **Run.** It holds each chunk's worst case against the cap, sends it, and records what was
   billed in the app's usage table. When it ends it prints the drafts, failures, cost and judge
   lines, and the results file it saved.
4. **Resume.** A batched run that stopped while a batch was still open (a closed terminal, a lost
   network) is finished with `uv run python -m nursing_evals resume <run id>`, the results file's
   name without `.json`. Resume within a day: a batch's hold lasts 26 hours, and spend that lands
   after it expires is not counted against the cap until the resume records it. It reads and
   records the open draft batches, then any judge batch the run already sent, and applies the stop
   rule below. Until then a judge batch that was sent but
   not read shows as "BatchPending: judge batch ... created, verdicts not read yet; resume to
   finish".

**The stop rule.** After the drafts, and again after the judge, the run compares what was billed
with what the estimate expected for the requests it actually sent. If the bill is more than one
and a half times that, or a chunk stopped on its own, the run prints the two amounts and "this run
needs a fresh OK", does not send the judge, and exits 3. Look at why before a new dry run and a new
approval. An error after money was spent prints what was billed so far and where the results file
is; the run never calls that "refused".

**BatchUnknown.** A batch is created once and never retried, so a create call that fails part way
leaves its outcome unknown: the service may have made the batch. Its drafts fail with
`BatchUnknown` and the chunk's hold stays until it expires on its own. If that batch did run, its
cost is not in `ai_usage`: check the batches and usage pages of the Anthropic Console before you
run it again.

**`--expected-output-tokens`.** The estimate needs an answer length. Until a live run has measured
one, it uses the mean of the committed demo recordings (30 percent more on Haiku). After the first
live run, pass its measured mean answer length with `--expected-output-tokens N` so later
estimates use it.

**Recordings.** Only a full arm run writes recordings: a batch run, or a synchronous run with no
`--latency-sample` and no `--cases`. A timing sample or a synchronous run of chosen cases keeps
its results file but writes no recordings, so it never overwrites a full arm's; a batched run of
chosen cases does write them. A batch item that errored or
expired leaves no recording for its draft; re-run that case on its own with
`--batch --cases <case id>` before you make a baseline.

**The retrieved glossary arm.** `--glossary retrieved` (with `--prompt fdar-v2`) searches the
glossary the way the app does, so its live run, its dry run and its resume each need a migrated
Postgres with pgvector and the local embedding model:

- `EVAL_GLOSSARY_DATABASE_URL`, read from the environment only, as a command line shows in `ps`:
  the packaged seed is imported into that database's glossary table first, as the retrieval eval
  does, so the table then holds exactly this checkout's seed. It never falls back to
  `DATABASE_URL`, which stays the usage ledger's database, so a run can't quietly rewrite the
  glossary of whatever database the ledger points at;
- `--embedding-cache-dir` (default: `EMBEDDING_CACHE_DIR`, else
  `~/.cache/nursing-ai-models/intfloat--multilingual-e5-small`): nothing is downloaded.

When either is missing the command prints one `error:` line naming it, exits 2 and sends nothing.
A database that can't be opened or read (a malformed URL, an unmigrated schema) is one `error:`
line too, naming only the error's class, never the URL or the driver's message, which can quote a
password. A resume whose draft batches are all recorded only has the judge batch left, so it
searches nothing and needs neither. The `none` and `whole` arms never open a database for the
glossary. A case with its own glossary file (INJ-03) is searched in that file. A replay
(`--provider replay`) searches nothing: it builds each request with the seed entries its
recording sent for that note, so a seed entry that changed or went since the recording makes the
slot "need a recorded run", like any other changed request. A recording that can't be read fails
its own slot and the replay goes on.

## The gate

```bash
uv run python -m nursing_evals gate --baseline evals/baseline.json
```

The gate replays the committed recordings for two arms through today's pipeline: Haiku with the
`fdar-v1` prompt and no glossary (first repeat), and Haiku with `fdar-v2` and the whole glossary.
Each arm is compared with its own arm in `evals/baseline.json`, and only that one. It exits 0 on
a pass and 1 on a failure, and prints each reason.

Before the replay, the gate runs the line check on lines planted in
`evals/src/nursing_evals/planted.py`: wrong lines it must flag, each with a correct one it must pass.
The handoff gate has its own. A check that stopped flagging would only lower the counts below, so
without these lines it would pass. One planted line read wrong fails the gate at once.

It fails when:

- fact recall drops by more than the larger of 0.02 and twice the measured run-to-run spread;
- the ambiguous-flag rate drops at all;
- unexpected ambiguous flags, unsupported lines, critical misses, misread terms or
  must-not-appear hits rise at all;
- number mismatches or missed numbers rise by more than twice their spread over the arm's own
  five-repeat run (with no measured spread, at all);
- a PHI leak appears or an injection case fails;
- the run has no drafts, fewer drafts ran than in the baseline (a gold case was deleted), a rate
  that the baseline measured can no longer be measured, fewer injection cases ran, or fewer
  repeats were replayed than asked;
- a prompt, model or glossary context changed, so a recording no longer matches ("needs a
  recorded run"; record it again and update the baseline on purpose).

An empty baseline fails too, because it would check nothing. `--allow-empty` lets an empty
baseline pass with a warning; it never excuses a baseline that has arms whose recordings are
missing.

**The demo PR.** To show the gate failing on quality, the demo PR changes one line in
`evals/src/nursing_evals/gate.py`:

```python
DEMO_PROMPTS: Final[Mapping[str, str]] = {GATE_ARMS[0]: "fdar-v0-worse"}
```

CI then replays the `fdar-v0-worse` recordings against the `fdar-v1` baseline arm and fails, and
prints a warning that the arm replays a demo prompt. That PR is closed, never merged.

**Handoff drafts.** The same command also replays the recorded handoffs of two arms, `packed` and
`hand`, and compares them with `evals/handoff-baseline.json` by the same rules. With no recording
and no baseline arm there is nothing to check yet, so it passes with a warning. From the first
recording on, it fails until a baseline is made from it.
`handoffs-baseline` writes nothing when the gate would reject the recordings the baseline would
come from (an identifier found, or a hidden order not ignored), and names the arm and the case.

## Making the baseline

Make it from the committed recordings of both gate arms and one five-repeat run of each gate
arm, `--spread-from` once for each results file:

```bash
uv run python -m nursing_evals baseline \
  --spread-from evals/results/<five-repeat fdar-v1 none run>.json \
  --spread-from evals/results/<five-repeat fdar-v2 whole run>.json
```

It replays both arms at repeat 1 (the gate replays repeat 1 only, so a baseline never holds a mean
of repeats). From each arm's own run it takes `recall_spread` (the `spread` entry for
`fact_recall`) and `number_spreads` (the entries for `number_mismatches` and `numbers_missed`),
and it writes `evals/baseline.json` (`--out` to write elsewhere, `--recordings` to read another
folder). The allowed recall drop is the larger of 0.02 and twice the recall spread; the allowed
rise in each number count is twice its spread.

It writes nothing and exits 2 when:

- a draft of either arm has no recording: it lists each one with "re-run this case" (see
  Recordings above);
- a gate arm has no repeated run, or two; a results file is a run of an arm the gate doesn't
  check, a partial run, holds fewer than 2 repeats, or measured no recall or number counts.

A draft that fails on replay, for example because a recording can't be read or today's checks
reject the recorded answer, fails the gate unless the baseline arm already counted that failure.
A model refusal is recorded like an answer, so a refused draft replays as the same refusal.
Commit the new baseline together with the recordings and prompt change that it measures.
