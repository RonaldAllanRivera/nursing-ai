# 15. Plain ML or an LLM for section labels

Date: 2026-12-03

## Status

Accepted

## Context

Every line of a draft sits under Data, Action or Response (D, A or R; the Focus line is the
draft's own summary). Claude writes those labels as part of the draft. The question is whether a
plain classifier trained on the nurse's phrases could label them as well, and if so, when it is
the better tool.

A small scikit-learn experiment answers it on the gold cases: five models, cross-validated over
the development cases grouped by case, then scored once on held-out cases. The gold labels are
AI-written until a registered nurse reviews them, and the set is small, so every number carries
a wide interval. The current numbers are in `docs/evals/sections.md`, which
`python -m nursing_evals.sections --write docs/evals/sections.md` regenerates at no cost. On the
page's run (see its date) the main model (logistic regression) reaches a cross-validated macro F1
of about 0.70, well above the majority-section baseline (about 0.25). It is good at Data and
Action and weak at Response, which often reads like Data ("BP 150/90. no complaints daw. asleep.").

## Decision

**The app keeps Claude's section labels.** They arrive with the draft in the one call that is
already made, and Claude reads meaning across sentences, which is what separates a Response from
a Data phrase. A second system for the same job would add a path to maintain with no measured
gain.

**Measured (December 2026, the first live runs):** on the phrases each draft quoted, Claude labelled
0.77 (Haiku 5.5), 0.80 (Sonnet 5.5) and 0.81 (Opus 5.5) correctly, with macro F1 0.58–0.63; the
classifier, on the same phrases, 0.79 with macro F1 0.71. The plain classifier is as good at this
narrow job, and better on the rare Response class, but the labels Claude writes cost nothing extra,
so the gain would not pay for a second path. The decision stands.

**The plain classifier stays an eval and a measured option.** It is retrained on every run from
the gold cases (the page shows the microseconds it takes to label a phrase), nothing is saved to a
model file and nothing is loaded from one, so there is no artifact to version, trust or leak.

**The rule for choosing plain ML for a labelling job:**

- the volume is high and the label set is fixed;
- a label should cost microseconds, not seconds;
- a call should cost $0;
- it must run offline, with nothing leaving the server;
- the same input must always give the same answer.

Claude is the better choice when there is little labelled data, when labels may change or grow,
and when meaning runs across sentences.

**A future use, not built here:** a $0 "section looks wrong" second opinion on each draft line.
The classifier would flag a line whose section it confidently disputes, and the nurse would look
again. It needs its own measurement of how often a flag is right before anything is shown.

## Consequences

- scikit-learn lives in the evals package only. The core library and the app image do not grow.
- Claude's side of the comparison comes from the live eval runs' results files. Its cost and time
  are the whole draft's, not the labels' share. A gold phrase that Claude's draft never quoted
  counts against its coverage and is never dropped, so Claude's accuracy cannot be read without
  the coverage beside it.
- Claude's cost and time come only from live drafts of the first repeat, each divided by the gold
  phrases of the notes it covers. A run that was replayed shows its labels, with cost and time
  "not measured".
- Until a registered nurse reviews the gold labels, both sides are measured against AI-written
  labels, and a one-point difference means nothing at this size.
- More labelled phrases would help only while the learning curve still climbs; the report gives the
  last step's gain beside the line it counts as climbing, and says when the interval is too wide
  to call it.
