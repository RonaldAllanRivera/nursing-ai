# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Commit messages follow
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).

## [Unreleased]

## [0.5.0] - 2027-01-01

A tamper-evident audit log, a read-only chart server for a nurse's own AI client, and SBAR handoff
drafts, made four ways and measured: two agents that choose their own tools, and two single
requests. The app uses one request with the whole chart. Handoff drafts have an API and no screen
yet; they are always unsigned drafts. All data is synthetic, and review by a registered nurse is
still pending.

### Added

- An audit log that shows tampering: each view, change, grant and chart tool call is one row,
  chained to the row before it by a hash. `make verify-audit-chain` names the first broken row, and
  it runs in CI after the end-to-end tests.
- A Model Context Protocol server with eight read-only chart tools, over standard input and local
  HTTP. A grant names one person, one patient and one shift, lasts 12 hours at most and can be
  revoked at once ([docs/mcp.md](docs/mcp.md)).
- SBAR handoff drafts through the API. Every line names its source in the notes or the chart, and
  code checks it as it checks a note's draft. They need the live model: in mock and replay modes a
  request ends with no draft, as only the evals hold recorded handoffs.
- The handoff agent built twice, as a hand-written loop and in LangGraph, with the same prompt,
  tools and limits ([ADR 0020](docs/adr/0020-the-agent-by-hand-or-with-langgraph.md)).
- An evaluation of four ways to draft a handoff: notes only, chart packed into the prompt, and the
  two agents, on 7 synthetic cases, three times each. Packed recalled 0.986 of the facts and missed
  0.7 of 51 critical ones per repeat, the agents 0.947 and 0.979 (2.7 and 1.7 missed), and notes
  only 0.635 (17.3 missed). Packed is the default, at $0.0020 a handoff. One of its six drafts on the
  prompt-injection cases failed: it wrote about a hidden order it did not follow
  ([docs/evals/handoffs.md](docs/evals/handoffs.md)).
- Five medicine short forms and brand names in the glossary (107 entries).

### Changed

- Drafts use Haiku 5.5 with the whole glossary in the prompt.
- Number mismatches and missed numbers are part of the free CI gate, which now also replays handoff
  drafts. Before either replay it runs the line check on planted wrong lines, so a check that
  stopped flagging fails the gate.
- `make record-replays` shows a price and needs an approval, as the live eval targets do.

### Fixed

- The line check flags more wrong lines: a medicine the nurse never wrote, a dose moved to another
  medicine, one salt or insulin for another, and "given" where the note says held, refused or not
  given in words the code reads (see the limits below).
- Clock times are compared as times, to the minute and with AM and PM. A wrong one is flagged, and
  so is a charted reading, a medicine due or a pending test at another chart row's time, or a time
  of giving that the chart only lists as due.
- Fewer correct lines are flagged: everyday spellings of a time ("0805", "8 AM", "10p") and a line
  that gives its note's own time pass, unless the note gives another time for the same event.
- Another patient's record number written like this patient's own no longer reaches the model, and
  this patient's own is found however it is spaced.

### Known limits

What the line check can still miss; the nurse reads every line before signing:

- "Hold", "on hold", "omitted", and most Taglish verbs ("hindi binigay") are not read, so "given"
  passes against them. In a list joined by commas only, "held" reaches the last medicine alone.
- "Received" and "took" are not compared, and a condition ("to be held if HR <60") reads as done.
- A reading, a dose or an event moved to another time inside one nurse's own note passes, and so do
  two times of one trend written in the wrong order.
- A time with no AM or PM may be either half of the day.
- An event told in words the code can't match to the note's may take the time in the note's title.
- The route is not compared, and of a tablet with two medicines one matching name is enough.
- Two medicines due at the same hour can trade dates.

It can also flag a correct line: one with a reading that the note writes after its time ("CBG 0600
110, 1200 145"), or a time told in Filipino words ("alas tres").

One more limit is for later work: if a stopped LangGraph run were resumed, a second glossary lookup
would lose its source. No product code resumes a run today.

## [0.4.0] - 2026-12-10

An eval harness with a free CI gate and the first published results, a glossary of ward shorthand
and Taglish that drafts can look terms up in, and a plain scikit-learn classifier measured against
Claude. Every number comes from synthetic, AI-reviewed cases; review by a registered nurse is
still pending.

### Added

- An eval harness over a gold set of 21 synthetic cases (63 notes: Philippine and US wards, and
  prompt-injection cases): fact recall, unsupported lines, number mismatches, missed critical items,
  PHI leaks, injection, misread and ambiguous terms, cost and time per draft, measured by code, with
  a Sonnet judge for shorthand and Taglish meanings that is marked as not yet checked by a nurse.
- Live runs go through the Message Batches API at half price, in chunks that fit the monthly cap
  left, each held against the cap before it is sent, resumable after a stop, and stopped when the
  spend passes one and a half times its estimate. `make evals-live` shows the estimate and asks for
  the run's name before anything is sent.
- A free CI gate: every pull request replays the committed recordings of two arms and fails when
  recall or flagged ambiguous terms drop, or unsupported lines, missed critical items, misread
  terms, PHI leaks or injection failures rise. A deliberately worse prompt is committed and fails
  it.
- The first results ([docs/evals/report.md](docs/evals/report.md), and
  [docs/evals/results.json](docs/evals/results.json) for a future public page): Haiku, Sonnet and
  Opus 5.5 side by side on quality, cost and time per draft; prompt v1 against v2; and no glossary
  against the whole glossary in a cached prompt against retrieved entries.
- A reviewed glossary of ward shorthand and Taglish (102 entries), checked on load, with meanings
  that follow the ward's locale, and hybrid search over it: exact and variant match, trigram
  similarity (pg_trgm) and vector similarity (pgvector) with a local multilingual embedding model,
  merged by reciprocal rank fusion. `make glossary-import` imports it idempotently, re-embedding
  only what changed, and `make eval-retrieval` measures the search.
- Drafts can read the glossary (`GLOSSARY_MODE=retrieved`; off by default, and the deployed image
  does not carry the embedding model yet): a term with two meanings is flagged "Ambiguous term -
  check", never guessed, and the trace view shows which entry explained a word.
- Prompt v2 wraps the note and the glossary in data tags that can't be closed from inside, so an
  order hidden in either is read as data. Released prompts are locked by hash.
- A plain scikit-learn classifier that labels each phrase of a rough note Data, Action or Response,
  retrained on every run and never saved to a file, compared with Claude's labels on accuracy, cost
  and speed (ADR 0015).
- A manual workflow for live evals in GitHub Actions, built and switched off.

### Changed

- Sonnet and Haiku are priced, and every draft records its effort and its prompt-cache use.
- The deploy prints what the smoke check read (the database extensions and glossary rows), and
  the image never bakes the embedding model.
- A note that prompt v2 can't send fails its draft job as "note_unsendable": the screen says why
  and offers no retry.

### Fixed

- The source check catches more ways a line can misstate a note: a frequency borrowed from another
  drug, a count given as a dose, a lost "above" or "below", a gas name's digit read as a number,
  and labels carried across "then", "now" and "later".
- Opening a patient re-sends at most one stuck draft job per request, so a hanging queue can't hold
  the page past its time limit.
- A write the lock screen answered leaves the queue of pending writes, with the writes queued
  behind it, and the lock screen stops waiting to give the cursor back once the nurse has gone to
  another page.
- "MS" before an all-capitals word ("Ms IVTT 2mg") or a word a phone capitalised ("Ms. Given") is
  flagged as a term with two meanings, no longer read as the title Ms.
- A term at the end of a line ("PR", "BT", "RR", "HR", "BS", "#") keeps its two-meanings flag when
  the next line starts with a time; only a number on the same line settles it.
- A draft call cut off after it was sent is no longer retried, so one hold on the monthly cap never
  pays for two answers; only a failure to connect is retried.
- The eval report counts the glossary injection case only on arms that send a glossary, keeps
  stopped or chosen-case runs out of the comparison, and the judge reads the redacted note
  (judge-v2).

### Security

- The guard that keeps a note from closing its own data tag also catches spaced, padded,
  zero-width and full-width forms of the closing tag.

## [0.3.0] - 2026-11-21

Google sign-in, a signing PIN for shared ward PCs, and drafts on a queue, with everything needed
to deploy to AWS. It is built and checked on a local machine; the live demo comes in a later
release.

### Added

- Sign in with Google: invited people sign in through OpenID Connect, completed by the API with a
  server-side session, so no account password is stored; everyone else is told they don't have
  access yet. It is tested end to end against a stand-in for Google, and the first sign-in with a
  real Google account is still to come. Visitors try the demo as a persona, with the demo PIN shown
  on screen.
- Built for shared ward PCs: a personal six-digit PIN, hashed with Argon2id (easy ones refused),
  after every sign-in, on unlock and for every signature, with a locked screen after five wrong
  tries. An unattended screen locks itself and keeps the typed note, the server locks an idle
  session too, and "Not you? Switch nurse" lets the next person in. Each facility sets how long a
  session lasts.
- Every change carries the session's CSRF token, and the server refuses an unsafe request without
  it.
- A Staff screen where the admin invites and revokes people and a head nurse resets a locked PIN.
- Drafts run on a queue (SQS) with a lease, so a redelivered or timed-out job never runs twice, and
  a job fails after three tries. AI spend is held against the monthly cap, under a lock, before a
  live call; invited users have a daily draft limit, and personas get recorded drafts.
- "Try drafting again" after a failure that can be retried, and a demo patient offers its demo
  note.
- A paused database answers "waking the database" instead of hanging, and the screen says so after
  5 seconds.
- One container image runs as the API, the queue worker and an ops function (migrations, the demo
  seed, a smoke check), and reads its secrets and the site address from SSM Parameter Store.
- `make deploy`: one script that builds the image, migrates, applies the Terraform, seeds,
  smoke-tests and uploads the web app; it runs only on a clean `main` and asks for the
  environment's name first. An optional custom domain with its certificate. CI can deploy after it
  passes on `main` and plan infrastructure changes on pull requests; both stay off until switched
  on. Nothing has been applied to AWS yet.
- The demo's facility settings go back to their presets at the first persona sign-in of each
  nursing day; notes are kept.
- Migration 0003: invites, PIN lockouts, session gates, retried drafts, AI spend holds and a
  session length per facility.
- Decision records on why each hospital gets its own deployment and database, and why sign-in is
  Google OpenID Connect with a server-side session and a PIN.

### Changed

- The line checks read more of what nurses write: frequencies in words ("2 times every day",
  "twice each shift", "every other night", "2x/day") are counted by meaning, and a wrong one is
  flagged whole; "15 mg a day ago" says when, not how often; "fl ounces", "ozs" and "fluid ounces"
  are ounces, and "Resps" and "Respiration rate" are the respiratory rate; a value swapped between
  labels is flagged under spelled-out labels too; a dropped ">" or "<" is flagged; and an arrow
  carries a vital's label only between numbers of the same kind.
- Version 0.3.0 across the packages and the API.
- README roadmap and features: v0.4 adds a model comparison (accuracy, cost and time per draft),
  prompt-injection cases and a scikit-learn section classifier measured against Claude; v0.5 builds
  the agent twice, by hand and with LangGraph; a new v0.6 adds voice dictation, vital signs from a
  photo, traced AI calls with a dashboard and an error alert, and a nightly pipeline; the full ward
  moves to v0.7. The Evaluation section adds a prompt-injection metric and the new comparisons, and
  measures run-to-run variance on the cheapest model. All of it is planned.
- README: v0.2 and the features it shipped are ticked (FDAR drafts, source-linked lines,
  identifiers removed before any AI call, Philippine and US ward settings, the missing-items
  checklist, review and sign), and SOAPIE is its own unticked line.
- README: v0.3 is ticked, with sign-in and the PIN in "What works today".

### Fixed

- Personas and invited staff never see each other's notes, a draft's missing-items list reads only
  its own side's notes, and a draft stuck in the queue is sent again.
- A queue send and a live model call give up inside the API's and the worker's time limits.
- Nothing about patients stays in the browser behind the lock, and the facility is read only after
  the PIN.

### Security

- The database address, which carries its password, no longer shows when the settings are printed,
  and the deploy's output hides account ids.

## [0.2.0] - 2026-11-17

### Added

- The core draft pipeline, which turns a rough note into an FDAR draft and checks every line
  against the nurse's words. Known names and identifiers become tokens before any AI call, and the
  call stops if one survives. Each quoted phrase must appear in the note character for character,
  never inside a longer word or number. Lines whose quotes, numbers, doses or units don't match
  the note are flagged. A missing-items list names what the chart expects but the shift's notes
  don't mention. Fake, replay and Anthropic providers come with the first FDAR prompt, the pipeline
  reproduces all three demo drafts and checklists exactly, and a decision record explains why it
  uses structured output instead of the Citations API.
- The web app, built against a mock API (MSW) that answers from the synthetic demo cases. Sign in
  as a demo persona, pick a patient, write a rough note (saved once even when the request is
  retried) and follow the draft's progress. In the trace view, tapping a
  draft line lights up its source words in the note and marks a differing number; each line can be
  confirmed, edited, removed or put back, and the note signed (it locks and shows its hash) or
  discarded. An admin edits a facility's timezone, locale, shifts, units and clock, and every
  screen shows dates, times and ward words from those settings. Error, not-found and loading
  screens are included. Fonts: Atkinson Hyperlegible Next and Mono, under the SIL Open Font
  License 1.1.
- The API and database behind those screens. Postgres tables come with a first migration, and
  the database itself refuses to change or delete a signed note version or a facility's settings
  history, and locks a note once it is signed. Demo personas sign in to a session that starts on
  the nearest shift. A rough note is saved once per `Idempotency-Key` in the session's shift and
  drafted in the background by the core pipeline (mock, replay, or live behind the monthly AI
  cap). Each draft line can be confirmed, edited, removed or put back, and the note then signed
  into a hashed record or discarded; every change sends the note's `ETag` back as `If-Match`. The
  admin edits each facility's settings and every save is kept; only nurses write and sign notes.
  Errors are RFC 9457 problems, and the JSON logs keep an allowlist of fields, so note text, names
  and keys never reach them. A synthetic seed fills both demo facilities, and a mock hospital
  record importer checks each patient's chart before saving it.
- `make migrate` and `make seed`, and `make up` runs both before the API starts. `make spend` now
  adds this month's AI spend from the usage table.
- `make e2e-mock`, which runs the Playwright journeys (three screen widths, a keyboard path and axe
  accessibility checks) against the mock API with no database or API container. CI runs it after
  the web checks.
- Replay mode with real drafts. `make record-replays` asks the live model once for each of the three
  demo notes and saves its answers, so replay mode, the end-to-end journeys and CI show real drafts
  at no cost. It refuses unless live mode, the key and the monthly cap are all set, checks the cap
  before every call, never retries a billed call, and skips a note that is already recorded. The
  three recordings are committed; recording them cost about $0.07.
- End-to-end journeys against the real stack (Postgres, the API and the web app): write a note,
  check every draft line, edit one, sign and see it locked, at three screen widths, by keyboard
  alone, for the US facility and as the admin, with axe accessibility checks. `make e2e
  AI_MODE=replay` runs them on the recorded drafts, and so does CI.
- The database also refuses a record for a note that isn't signed, reopening a discarded draft and
  changing a rough note (migration 0002).
- README: a short demo GIF, screenshots and a "What works today" list; `make readme-media` makes
  them from the real stack in replay mode.
- The Terraform for the live demo on AWS in Sydney. Every module is tested against a mocked AWS
  provider, and nothing has been applied yet. It covers a private dual-stack network whose only way
  out is an IPv6 egress-only gateway, and Aurora Serverless v2 PostgreSQL 17 that pauses after 5
  idle minutes, with a password that never reaches the Terraform state. One container image runs
  as two Lambdas: the API behind a throttled HTTP API, and a queue worker with a dead-letter queue,
  each reading only its own secrets. The web app is served from a private S3 bucket behind
  CloudFront, with alarms for API errors, dead jobs and AI spend, and a budget brake that denies
  the app's Lambdas everything at 100% of the budget. A bootstrap stack adds the locked state
  bucket and GitHub OIDC roles behind a switch. One script formats, validates, tests, lints and
  scans it all; `make infra-check` runs it locally, and CI runs it on every change to the
  Terraform. Decision records 5 to 8 explain the hosting choices, and the infra guide covers setup
  and a monthly cost table.

### Changed

- The line checks flag more, each at the cost of one confirm when the draft was right: a litre
  amount; a rate the note writes after a bare number; per week, month and shift; long spelled-out
  rates; a concentration such as g/dL against g/L; a line break inside a rate; a dose frequency or
  duration the nurse didn't write (daily, BID, weekly, every 2 hours); a dose unit the nurse never
  wrote; and a vital sign or intake/output value swapped between labels, even when the draft spells
  the label out ("HR" as "heart rate"). "5 units / HR 88", a heart rate written after a dose, is
  flagged both ways instead of being read as per hour.
- A "Source found" line now says that code checked the quoted words and numbers, not the meaning.
- `make spend` counts billed calls apart from the free mock and replay ones.
- Settings names the note format "DAR" for a US facility.
- CI runs once, not twice, for a branch with an open pull request.
- Version 0.2.0 across the packages and the API.
- README: the planned AWS design moves to Sydney (`ap-southeast-2`), with Aurora Serverless v2
  and auto-pause instead of RDS, SSM Parameter Store instead of Secrets Manager, and an IPv6
  egress-only internet gateway instead of NAT. Getting started adds mock mode and `make e2e-mock`,
  and the web stack lists what is built, with the PWA marked as planned.

### Fixed

- A billed AI answer that fails (refused, cut off, or not the draft's shape) now counts against
  the monthly cap, and a call that times out is no longer retried, so it can't be billed twice.
- Logging no longer breaks on unusual records, and a logging error never prints a record's values.
- The dev server reaches the API by its address, so a failed `localhost` lookup can't break it.
- The mock API refuses a write in the same order as the real API.
- A room label such as "412-A" stays on one line inside its bed tab.

### Security

- The public-history and staged checks catch a private word in a file, or a file name, that isn't
  UTF-8, without printing any part of it; gitleaks ignores git replace refs; `make private-words`
  refuses a symlinked word list, saves it atomically and asks git before trusting a folder.

## [0.1.0] - 2026-11-13

### Added

- A uv workspace monorepo with the shared core and the api, mcp and evals entry points, plus the
  web app, infra and docs folders.
- The health endpoint and the start page that shows it.
- Postgres and the API in Docker Compose, with make targets.
- End-to-end tests at three screen widths.
- CI on GitHub Actions, with Dependabot.
- Pre-commit hooks, and a pre-push hook that runs the public-history check.
- The public-history check, which scans the whole git history (file changes, commit and tag
  messages, authors, file and tag names) for secrets, stray paths and private words.
- The first architecture decision records.
- README with the problem, the safety approach (the model writes, code checks, the nurse signs),
  a planned architecture, the evaluation metrics and the roadmap.
- This changelog.

### Changed

- README roadmap: the MCP server and tool-using agent, with the hash-chained audit log and a draft
  SBAR handoff, now come before the full ward app, as v0.5; the full ward moves to v0.6; v0.4 adds a
  planned glossary lookup for ward shorthand and Taglish terms (hybrid search with pgvector).
- README: the gold set is described as synthetic and AI-reviewed, with nurse review pending, and the
  missing-items checklist and its example follow the planned checklist rules.
- README: the project is now called Sourceline, with "Nursing Documentation AI" as the subtitle
  and the tagline "Every line has a source". The repository and package names don't change.

<!--
Template for each release (newest on top):

## [0.1.0] - YYYY-MM-DD

### Added      new features
### Changed    changes to existing behaviour
### Deprecated features that will be removed
### Removed    features removed in this release
### Fixed      bug fixes
### Security   vulnerability fixes and hardening

Link references go at the bottom once the repository has a remote, for example:
[Unreleased]: https://github.com/<owner>/<repo>/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/<owner>/<repo>/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/<owner>/<repo>/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/<owner>/<repo>/releases/tag/v0.1.0
-->
