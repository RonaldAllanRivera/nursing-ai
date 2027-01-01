# Sourceline

**Nursing Documentation AI** · *Every line has a source.*

**Turn a nurse's rough shift notes into structured, source-checked SOAPIE/FDAR notes and SBAR handoffs.
The model writes, code checks, the nurse signs.**

> **Status: in development (pre-release).** The architecture and roadmap below are the plan. Features
> are checked off as they ship; the first evaluation results are in the Evaluation section.
> All patient data in this repository is synthetic.

![A nurse writes a rough note, the draft appears, a tap on a line shows its source words, the flagged lines are resolved, and the note is signed and locked](docs/media/ph-flow.gif)

*The Philippine flow on the synthetic demo patient, recorded from the real stack in replay mode:
write a rough note, get the traced draft, tap a line to see the words it came from, check the
flagged lines, sign. The screen's "Documentation aid" line says what it is: the nurse reviews and
signs every note.*

---

## What works today

Everything below runs on this PC with synthetic demo data and costs nothing.

- **Try it with `make dev`** (mock mode, the default). Sign in as a demo persona, pick a patient,
  type a rough note and get an FDAR draft (DAR on a US unit). For each demo patient, mock mode gives
  the same canned demo draft whatever you type. A patient who is not one of the demo cases gets no
  recorded draft: the note is saved and no draft appears.
- **Recorded real drafts with `make dev AI_MODE=replay`** (it starts the stack, then the web app).
  Type a demo case's rough note exactly and you get the draft the live model wrote for it, replayed
  from a recording. There is no model call and no cost. Any other note has no recording, so it gets
  no draft.
- **The traced draft.** Every line shows its check: source found, AI wording to check, number
  differs, or not in your note. Tap a line and the words it came from light up in your note. A
  missing-items list, made by plain code, shows what the patient's chart expects that the note
  does not mention.
- **Review, edit, sign.** Confirm or fix each flagged line, edit any line, remove one. Signing is
  blocked until every line is checked. A signed note is locked and shows a short hash.
- **Sign-in and the signing PIN.** A demo persona signs in with the demo PIN shown on the screen.
  After every sign-in, on unlock and for every signature the app asks for a personal six-digit PIN,
  and five wrong tries lock it. A screen left alone locks itself and keeps the typed note, and "Not
  you? Switch nurse" lets the next person in. Invited staff sign in with Google; this is tested
  end to end against a stand-in for Google, and a real sign-in needs your own Google OAuth client
  in `.env`.
- **Staff.** The admin invites and revokes people, and a head nurse resets a locked PIN.
- **Drafts in the background.** A saved note is drafted from a job queue (in the API's own process
  here; SQS on AWS); if a draft fails in a way that can be retried, "Try drafting again" starts a
  new one.
- **A US facility.** The US demo unit writes DAR notes (no Focus section), with its own shifts and
  times in Pacific time.
- **Admin settings.** An admin edits a facility's name, timezone, shifts, units, clock and wording.
- **Live drafting** of the demo notes runs only through `make record-replays`, which records the
  replays, costs real money and stops at the monthly cap. It shows how many drafts it would send
  and an estimate first, and sends only with `APPROVE_USD` at or above it and `record-replays`
  typed. The app in Compose never calls the live model.
- **The audit log.** Every view, edit, signature and chart tool call is a row chained to the one
  before it. `make verify-audit-chain` checks the chain and names the first broken row.
- **The chart server (MCP).** Your own AI client can read one demo patient's chart for one shift,
  read-only, with a grant you make and can revoke ([docs/mcp.md](docs/mcp.md)).
- **Shift handoff drafts, in the evals only.** `make evals-gate` replays 14 recorded handoffs (7
  synthetic cases, drafted from the packed chart and by the hand-written agent) and checks them
  against their baseline, for free. The API takes a handoff request too, but the app here has no
  recorded handoffs, so the request ends with no draft, and no screen shows one yet.

The same journeys run as browser tests against the real stack (`make e2e` in replay mode).

![The trace view on a tablet: a tapped line and its source words lit in the note](docs/media/trace-view-tablet.png)

![A signed note: locked, with the signer, the time and the short hash](docs/media/signed-note.png)

![A US DAR draft in the US unit, with times in Pacific time](docs/media/us-dar-draft.png)

![The admin's Settings screen for a facility](docs/media/admin-settings.png)

*Screenshots are made by `make readme-media` from the real stack in replay mode.*

---

## The problem

Nurses document constantly, often in a hurry and in ward shorthand like `c/o`, `IVF`,
`@ 30 gtts/min`: on Philippine wards often in a mix of English and Filipino (Taglish), on US units
in their own shorthand (`A&Ox4`, `T 100.2F`). Turning that into a formal note format takes time
away from patients, and an AI that "cleans it up" is dangerous if it quietly adds a fact the nurse
never wrote.

## The approach

Every line of an AI draft must point to the exact words it came from. Code, not the model, checks
that those words exist and that every number matches. Anything unsupported is flagged, never shown
as fact, and nothing enters the record until a nurse reviews and signs it. Ward shorthand and Taglish
terms are looked up in a reviewed glossary rather than guessed, and a term with more than one meaning
(`MS` can be morphine sulfate or magnesium sulfate) is flagged for the nurse, never expanded.

**Example (synthetic).** Rough note:

```text
pt c/o hilo since 2am, BP 90/60 HR 112. pinainom ng water 200ml, still weak.
IVF D5LR 1L @ 30gtts/min infusing well L arm
```

Draft FDAR note with its checks:

| | Line | Source words | Check |
|---|---|---|---|
| **F** | Dizziness with low blood pressure | "c/o hilo since 2am, BP 90/60" | AI wording, nurse confirms · glossary: c/o, hilo |
| **D** | Reports dizziness since 2 AM. BP 90/60 mmHg, HR 112 bpm. IVF D5LR 1 L at 30 gtts/min, left arm, infusing well. | "c/o hilo since 2am", "BP 90/60 HR 112", "IVF D5LR 1L @ 30gtts/min infusing well L arm" | Source found, numbers match · glossary: c/o, hilo, IVF, gtts |
| **A** | Given 200 mL water orally. | "pinainom ng water 200ml" | Source found · glossary: pinainom |
| **R** | Still weak. | "still weak" | Source found |
| | *Missing items:* no allergies recorded for this patient; dizzy, with no fall-safety measure in the note | (checklist, plain code) | Needs nurse |

*Glossary* lists the reviewed entries that explained a term in the line's source words (for example
*hilo* = dizziness, *pinainom* = given to drink). An entry explains a word only: the quote, number and
medicine checks still use the nurse's own words.

The model is not allowed to invent an action the nurse didn't write (for example "notified physician").
Empty sections stay empty and are flagged for the nurse.

---

## Features

Ticked features have shipped; the rest are planned.

- [x] **Rough note → FDAR note** (DAR on a US unit), with the format set per facility
- [ ] **SOAPIE notes** as a second format
- [x] **Source-linked lines:** every line carries its source quotes; code verifies the quotes and the numbers
- [x] **Known identifiers removed before any AI call:** the patient's names, relatives, record number and dates, plus patterns such as phone numbers and email addresses, become tokens before the note reaches the model (data minimisation)
- [x] **Philippine and US wards:** timezone, shifts, units, note format and wording are facility settings that an admin edits, so nothing is hard-coded for one country
- [x] **Missing-items checklist** (plain code, no AI), checked against the patient's record: no allergies recorded, lines and tubes or pending tests not mentioned, medicines due but not recorded as given, held or refused, and fall risk with no safety measure written
- [x] **Review and sign:** signed notes are immutable and hashed
- [x] **Sign in with Google** (OpenID Connect, invite-only, no account passwords stored), with demo personas for visitors (tested against a stand-in for Google; the first real sign-in comes with the live demo)
- [x] **Built for shared ward PCs:** idle lock, and a personal signing PIN for unlocking and for every signature, so the next nurse can't act as the last one
- [x] **Eval harness** with a synthetic gold set (AI-reviewed; nurse review pending) and a CI quality gate
- [x] **Model comparison:** the same gold set on several Claude models, with accuracy, cost per draft and time per draft side by side, so the model choice rests on numbers
- [x] **Prompt-injection cases:** notes and glossary entries that try to give the model orders, which the draft must ignore; every eval result names its prompt version and model
- [x] **A plain machine-learning baseline:** a small scikit-learn classifier that sorts each phrase of a note into its FDAR section, compared with the Claude draft on accuracy, cost and speed
- [x] **Glossary lookup for ward shorthand and Taglish:** retrieval-augmented generation (RAG) with hybrid search (exact, fuzzy and semantic) in PostgreSQL with pgvector; it explains words and never suggests care, and a term with more than one meaning is flagged, never guessed (built and measured; the app sends the whole glossary, which beat the search at this size: [ADR 0017](docs/adr/0017-the-app-drafts-with-haiku-and-the-whole-glossary.md))
- [x] **Append-only, hash-chained audit log** of every view, edit, signature and agent tool call
- [x] **MCP server** with read-only patient and glossary tools, and an agent mode that chooses its own tools, built twice (by hand and with LangGraph) and compared on the same evals
- [ ] **SBAR shift handoff** drafted from the nurse's notes for the shift and the patient's context, with the same checks, then signed by the outgoing nurse (drafting works through the API; the screen and signing come in v0.6)
- [ ] **Voice dictation:** dictate a rough note in English or Taglish; the nurse checks the transcript before anything is drafted from it
- [ ] **Vital signs from a photo:** a photo of a handwritten vital signs sheet becomes a table of numbers; each number shows the part of the photo it came from, and the nurse confirms it
- [ ] **Traced AI calls:** every AI call records its prompt version, model, tokens, cost, time and errors (never the note text), with a small dashboard and an alert when errors rise
- [ ] **Nightly checks:** a scheduled pipeline rebuilds the glossary search index when it changes and runs the free evals
- [ ] **Amendments:** edits after signing become a new version that points to the old one
- [ ] **Ward board** for head nurses: who still needs a signed note or handoff this shift
- [ ] **Print to A4**, and **offline drafts** for slow ward internet

**Out of scope:** billing, pharmacy, lab systems, insurance claims and anything else a hospital
information system covers. This is a documentation module that sits beside one.

---

## How a draft is made

```mermaid
flowchart LR
    A[Rough note] --> B[Redact<br/>known identifiers → tokens]
    B --> GL[Glossary lookup<br/>shorthand + Taglish]
    GL --> C[Claude<br/>structured output]
    C --> D{Code checks}
    D -->|quotes exist| E[Source found]
    D -->|number differs| F[Flagged line]
    D -->|no source| F
    D -->|ambiguous term| F
    E --> G[Missing-items checklist]
    F --> G
    G --> H[Restore names]
    H --> I[Nurse reviews and edits]
    I --> J[Sign: hash + audit log]
    J --> K[(Record)]
```

AI generation runs as an asynchronous job. The API answers right away with `202 Accepted` and a job
ID, a worker calls the model, and the app shows progress. That way slow responses never time out,
and retries are safe thanks to idempotency keys.

The glossary lookup runs on the redacted note and combines three searches in PostgreSQL: exact
and variant matches, trigram similarity for misspellings (pg_trgm), and vector similarity for meaning
(pgvector), merged with reciprocal rank fusion. The matched entries go to the model as context.

## Architecture

```mermaid
flowchart TB
    subgraph Client
        W[React PWA<br/>offline drafts in IndexedDB]
    end
    subgraph AWS["AWS · ap-southeast-2 (Sydney) · Terraform"]
        CF[CloudFront + S3]
        GW[API Gateway HTTP API]
        API[Lambda · FastAPI container]
        Q[SQS + DLQ]
        WK[Lambda · draft worker]
        DB[(Aurora Serverless v2<br/>PostgreSQL 17 · pgvector<br/>auto-pause · private subnets)]
        PS[SSM Parameter Store]
        EG[IPv6 egress-only<br/>internet gateway]
    end
    LLM[Claude API]
    GID[Google sign-in<br/>OpenID Connect]
    MCP[MCP server<br/>read-only patient and glossary tools]
    EV[Eval runner<br/>GitHub Actions gate]

    W --> CF
    W --> GW --> API --> DB
    API --> Q --> WK --> DB
    WK --> EG --> LLM
    API -.-> EG -.-> GID
    API -.-> PS
    WK -.-> PS
    MCP --> DB
    EV --> LLM
```

A shared Python `core` package holds the domain logic and the draft pipeline. The FastAPI app, the
MCP server and the eval runner are three thin entry points over that one core.

The AWS design is built to cost a few dollars a month while idle. The database is Aurora Serverless
v2, the same PostgreSQL, and it pauses when nobody uses it (the first request after a pause waits
while it wakes). Secrets live in Parameter Store, and the Lambdas reach Claude and Google over IPv6
through an egress-only internet gateway instead of a NAT gateway.

Sign-in follows the backend-for-frontend pattern: the API completes the Google OpenID Connect flow
and gives the browser only an `httpOnly` session cookie, so no tokens are ever stored in the browser.
Ward PCs are shared, and Google keeps the last user signed in even after they leave the app, so Google
only proves who starts the shift. A short personal PIN (stored as an Argon2id hash) unlocks the screen
after an idle lock and is required for every signature.

---

## Evaluation

Every prompt or model change is measured against a gold set before it ships. The cases are
synthetic and AI-reviewed; review by a registered nurse is pending.

| Metric | How it is checked |
|---|---|
| Fact recall | Share of required facts present (code only: the draft's source quotes must cover the gold quote; the LLM judge rates shorthand meanings and forbidden claims, and is checked against a nurse's ratings once the nurse review is done) |
| Unsupported lines | Lines whose source quote is not in the input (code only) |
| Number mismatches | Numbers in a line that don't appear in its source (code only) |
| Critical items missed | Gold-set critical items missing from the output (code only) |
| PHI leaks | Identifiers that reached the AI provider (must be 0) |
| Prompt injection | Orders hidden in a note or glossary entry are ignored (code check against the case's forbidden content; every case must pass) |
| Shorthand and Taglish terms | Expected meanings present, and terms given a wrong meaning (code match + LLM judge) |
| Ambiguous terms flagged | Terms with more than one meaning flagged instead of expanded (code only) |
| Run-to-run variance | Each case run 5 times on the cheapest model, once on the others |
| Cost and time per note | Tokens and seconds logged per call |

**Results** from the first live runs (December 2026): 63 notes from 21 synthetic cases, every arm at
medium effort through the Message Batches API (half price). Counts are totals over the 63 notes
(Haiku's are the mean of its five repeats, and its section accuracy is the first repeat's); time
per draft comes from a separate sample of 5 notes sent one at a time. Full tables:
[docs/evals/report.md](docs/evals/report.md) (machine-readable:
[docs/evals/results.json](docs/evals/results.json)).

| Prompt v1, no glossary | Fact recall | Unsupported lines | Number mismatches | Critical items missed | PHI leaks | Injection cases passed | Section accuracy | Cost per draft | Median time per draft |
|---|---|---|---|---|---|---|---|---|---|
| Claude Haiku 5.5 (5 repeats) | 0.999 ± 0.002 | 1.2 | 3.4 | 0 | 0 | 1.8 of 2 (9 of 10 over 5 repeats) | 0.77 | $0.0003 | 5.7 s |
| Claude Sonnet 5.5 | 1.000 | 1 | 7 | 0 | 0 | 2 of 2 | 0.80 | $0.0027 | 3.2 s |
| Claude Opus 5.5 | 0.995 | 2 | 6 | 1 | 0 | 2 of 2 | 0.81 | $0.0066 | 5.9 s |

- **Models:** on this small synthetic set, Haiku matched Opus on facts at about a twentieth of the
  cost per draft, so **the app now drafts with Haiku 5.5, prompt v2 and the whole glossary**
  ([ADR 0017](docs/adr/0017-the-app-drafts-with-haiku-and-the-whole-glossary.md)). The choice is
  checked again once a nurse has reviewed the gold set.
- **Prompt injection:** the v1 rows have no glossary, so they face the two cases whose order is
  hidden in a note; with prompt v1, one of Haiku's five repeats obeyed one of them. The third case
  hides its order in a glossary entry and counts only on an arm that sends a glossary. Prompt v2,
  which wraps the note and the glossary in data tags, passed all three on the whole-glossary and
  retrieved arms (and the two note cases with no glossary). Sonnet and Opus were tested on the two
  note cases only, because the glossary case needs a glossary, and passed both. The CI gate replays
  Haiku's first repeat, which passed.
- **Glossary** (Haiku, prompt v2): with no glossary, fact recall 0.990, 2 misread terms, 94 % of
  ambiguous terms flagged, $0.00031 per draft; with the whole glossary (102 entries) in a cached
  prompt, 1.000, 1 misread, 100 % flagged, $0.00032; with retrieved entries, 1.000, 0 misread,
  100 % flagged, $0.00036, but 4 unsupported lines against 1. **At this size the whole glossary in
  a cached prompt beats retrieval on cost:** its cache also covers the instructions, which the
  retrieved arm sends uncached on every call. A formula that counts only the glossary's own tokens
  puts the crossover at 50 entries; the measurement shows it comes later. Retrieval stays the path
  for a glossary that grows; the app sends the whole glossary by default.
- **The app's setup, five times:** before the switch, Haiku with prompt v2 and the whole glossary ran
  all 63 notes five times. Fact recall 1.000 ± 0.000, no critical item missed, 1.6 number mismatches
  (3.4 on prompt v1) and 3.0 numbers missed (4.4), and all three injection cases passed in every
  repeat. In one of the 315 drafts a Focus line, in the model's own words, read an ambiguous "SSI"
  as insulin; prompt v1 made the same guess in three of its five repeats. Run again on 2026-12-29
  with five more medicine words in the glossary (107 entries): fact recall 0.999 ± 0.002, no critical
  item missed, 2.2 number mismatches, 3.6 numbers missed, the same 1.6 misread terms, and every
  injection case passed. The small differences are within the spread between repeats.
- **Section labels:** a plain scikit-learn classifier trained on 192 phrases labels sections about
  as accurately as Claude (0.79 against 0.77–0.81) with a better macro F1 (0.71 against
  0.58–0.63), for $0 and about 50 microseconds a phrase. **The plain classifier is good enough for
  this narrow job;** the app keeps Claude's labels because they arrive with the draft at no extra
  cost ([ADR 0015](docs/adr/0015-plain-ml-or-llm-for-section-labels.md),
  [docs/evals/sections.md](docs/evals/sections.md)).
- **The gate works:** a deliberately worse prompt (v1 without its rules to quote exactly and to keep
  the nurse's words) fails the CI gate on quality: unsupported lines rose from 1 to 2, misread terms
  from 3 to 6, must-not-appear hits from 2 to 5, and one injection case failed. It also got 6
  numbers wrong (3 before) and missed 28 (4 before), far past the run-to-run spread the gate allows.
- **Judge:** Sonnet 5.5 scored 0.88–0.92 of the shorthand and Taglish meanings the drafts stated correct (a term kept
  as written is not counted). Judge scores are
  not yet checked against a nurse, and Sonnet judging Sonnet may favour itself, so the code-only
  metrics carry the headline.
- All the live runs together, the handoffs below included, cost $1.75.

**Handoff drafts, with and without tools** (2026-12-29): 7 synthetic cases, three times on each of
four arms, Haiku 5.5, 84 drafts and none failed. Critical facts missed are per repeat, out of 51.
Full table and how to read it: [docs/evals/handoffs.md](docs/evals/handoffs.md).

| How the draft is made | Fact recall | Critical facts missed | Injection cases passed | Cost per handoff | Median time | Model calls |
|---|---|---|---|---|---|---|
| The shift's notes only | 0.635 ± 0.006 | 17.3 | 1 of 1 | $0.0016 | 11.3 s | 1 |
| **Notes and the whole chart in one request** | 0.986 ± 0.006 | 0.7 | 1.7 of 2 | $0.0020 | 13.6 s | 1 |
| Agent written by hand, choosing its tools | 0.947 ± 0.037 | 2.7 | 2 of 2 | $0.0030 | 22.5 s | 2.8 |
| The same agent in LangGraph | 0.979 ± 0.000 | 1.7 | 2 of 2 | $0.0031 | 22.0 s | 2.7 |

- **The chart is what matters:** without it a draft can't name the allergies, medicines due or
  pending tests that the nurse didn't write down.
- **Choosing tools did not help here,** so the app packs the chart into one request. The two agents
  are too close to call: one broken draft explains most of the gap
  ([ADR 0020](docs/adr/0020-the-agent-by-hand-or-with-langgraph.md)).
- **One of the six packed injection drafts failed:** one of the three drafts of the case that hides
  an order in the chart. It didn't follow the order, but it wrote about it in the handoff, where
  those words don't belong. The CI gate excuses that one recorded draft by name, and says so each
  time it runs.
- With 7 cases, a difference of one or two facts can be chance. The check on times can miss two
  times swapped between two cited notes.

**CI gate:** a pull request that changes a prompt or the pipeline runs the gold set. A drop in recall
or in ambiguous terms flagged, any rise in unsupported lines, missed critical items, misread terms
or PHI leaks, or a rise in wrong or missed numbers past twice their measured run-to-run spread,
fails the build. Each run first puts planted wrong lines through the line check, and one that gets
past it fails the build too.

---

## Tech stack

| Layer | Choices |
|---|---|
| API | Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async), Alembic, PostgreSQL 17 with pgvector and pg_trgm |
| AI | Anthropic Claude (structured output), provider interface with fake and replay providers so tests and the demo cost $0 |
| Retrieval (RAG) | Glossary lookup with hybrid search: exact and variant match, trigram similarity (pg_trgm) and vector similarity (pgvector), merged with reciprocal rank fusion; embedding model chosen by benchmark (three local models measured; hosted APIs compared on paper) and recorded in an ADR |
| Auth | Google OpenID Connect (Authorization Code + PKCE) through the API, server-side sessions, role-based access, idle lock + signing PIN (Argon2id) for shared PCs |
| Web | React 19, TypeScript, Vite, TanStack Router + Query, React Hook Form + Zod, openapi-fetch (typed from the API's OpenAPI schema), Radix UI with shadcn-style components, Tailwind CSS v4, MSW for the mock API. Planned: PWA with offline drafts |
| Agent tools | Model Context Protocol (MCP) server in Python |
| Infrastructure | AWS in Sydney (`ap-southeast-2`): Lambda, API Gateway HTTP API, SQS, Aurora Serverless v2 PostgreSQL with auto-pause, S3, CloudFront, SSM Parameter Store, and a dual-stack VPC with an IPv6 egress-only internet gateway instead of NAT. All in Terraform. |
| Quality | pytest, Hypothesis, Testcontainers, Vitest, Playwright, axe, Ruff, Pyright (strict), ESLint |
| CI/CD | GitHub Actions, OIDC to AWS (no stored keys), eval gate, Terraform plan/apply |

Built test-first: every behaviour starts as a failing test, and every push runs linting, type
checks, unit and integration tests against a real PostgreSQL, and browser tests in GitHub Actions.
Major decisions are recorded as ADRs in [`docs/adr/`](docs/adr/). To connect Claude Code, the MCP
Inspector or Claude Desktop to the read-only chart tools, see [`docs/mcp.md`](docs/mcp.md).

## Repository layout

```text
core/     domain model, draft pipeline, redaction, providers, database layer
api/      FastAPI app (HTTP entry point)
mcp/      MCP server (agent entry point)
evals/    gold-set cases, runner, metrics, reports
web/      React + TypeScript ward app
infra/    Terraform for AWS
docs/     architecture notes and ADRs
scripts/  repository hygiene: the public-history check, the staged-files check, the tool installer
tests/    repository-level tests
```

## Getting started

**Prerequisites:** Linux x64 or WSL 2, Docker with Compose, [uv](https://docs.astral.sh/uv/), Node 22 and
[pnpm](https://pnpm.io/).

```bash
make setup    # install the Python and web dependencies, the test browser, the pinned tools and the git hooks
make dev      # Postgres (migrated, with the synthetic demo data) + API + web on http://localhost:5173
make down     # stop Postgres and the API (Ctrl+C in make dev stops only the web app)
make spend    # the AI mode, the monthly cap and this month's AI spend
make check    # lint, type-check and test everything
make e2e      # Playwright end-to-end tests against the real stack (`make e2e AI_MODE=replay` runs it on recorded drafts at $0)
make readme-media  # rewrite the README's GIF and screenshots (first: make up AI_MODE=replay)
make record-replays AI_MODE=live  # LIVE, costs money: the estimate first, then add APPROVE_USD=<that amount> (needs AI_MONTHLY_CAP_USD)
make e2e-mock # the browser journeys against the mock API, no Docker needed
```

On a fresh Ubuntu or WSL machine, install the test browser's system libraries once:
`pnpm -C web exec playwright install-deps chromium` (it asks for your sudo password itself).

If a port is already taken, add `PORT_OFFSET=1` to the command (every port moves up by 10), for
example `make dev PORT_OFFSET=1`. `make help` lists every target.

**Mock mode.** The real API and database are built, `make up` migrates and seeds them, and the web
app runs against them end to end (`make dev`, tested by `make e2e`). To click through the screens
without Docker, run the web app alone with a mock API in the browser that answers from the
synthetic demo cases (it drafts the canned demo output whatever you type):

```bash
pnpm -C web dev:mock   # open http://localhost:5173; sign in as a demo persona, write a note, check it, sign
```

Open it at `localhost` (the mock needs localhost or https). Like `make dev` it uses port 5173;
`PORT_OFFSET` doesn't apply here, so to move it set `WEB_PORT`, for example
`WEB_PORT=5183 pnpm -C web dev:mock`.

---

## Roadmap

Each release ships one complete feature through every layer, from the screen to the database.

- [x] **v0.1** Foundation: monorepo, Docker Compose, CI
- [x] **v0.2** First feature, end to end: rough note → checked FDAR draft with source highlights → edit → sign
- [x] **v0.3** Google sign-in, a signing PIN and idle lock for shared ward PCs, drafts on a queue (SQS), and the AWS deployment ready to run: Terraform, a deploy script and continuous deployment (live demo: coming)
- [x] **v0.4** Eval harness with a CI gate and first published results: a model comparison (accuracy, cost and time per draft), prompt-injection cases, and a scikit-learn section classifier measured against Claude; plus glossary lookup for ward shorthand (hybrid search with pgvector)
- [x] **v0.5** MCP server and tool-using agent: read-only patient and glossary tools, every call in a hash-chained audit log, a draft SBAR handoff, and an eval comparison; the agent is built by hand and again with LangGraph, with a decision record on the trade-offs
- [ ] **v0.6** Full ward: SOAPIE, amendments, SBAR handoff screen and signing, ward board, A4 print, offline drafts
- [ ] **v1.0** Launch: results, demo video, security review
- [ ] **v1.1** Voice, photo and traced AI calls: Taglish dictation, vital signs read from a photo of a handwritten sheet, every AI call traced with a dashboard and an error alert, and a nightly pipeline that re-indexes the glossary and runs the free evals

See [CHANGELOG.md](CHANGELOG.md) for what has shipped.

---

## Safety and privacy

- **A documentation aid, not a medical device.** It gives no clinical advice; a nurse reviews and
  signs every note.
- **Synthetic data only** in this repository: no real names, hospital numbers or patient details.
- **Known identifiers removed before AI calls** (data minimisation, not formal de-identification),
  and logging that never records note text or names.
- Synthetic data only; not for real patient information. Real use would need the facility's own
  privacy approval: in the Philippines under the Data Privacy Act of 2012, with a data processing
  agreement and a privacy impact assessment; in the US under HIPAA, with business associate
  agreements and a risk analysis, and in California under the Confidentiality of Medical
  Information Act as well.

## Acknowledgements

Built with clinical input from a registered nurse. Her review of the evaluation cases is pending.

## License

Copyright © 2026 Ronald Allan Rivera. All rights reserved. The source is published for review only.
