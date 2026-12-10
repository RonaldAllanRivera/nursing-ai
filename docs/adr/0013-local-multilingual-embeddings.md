# 13. Local multilingual embeddings for the glossary

Date: 2026-11-21

## Status

Accepted

## Context

Ward notes mix English, Taglish and shorthand ("pt c/o hilo since 2am", "MS given IVTT"). The
glossary explains those words to the model, and finding the right entries takes three kinds of
search: an exact match on the term or a variant, a fuzzy match on spelling (trigrams), and a
semantic match on meaning (vectors). The vector search needs an embedding model, and the model
fixes the size of the database column that stores the vectors, so it is chosen first.

The constraints:

- **Where it runs.** One container image runs as three Lambda functions (the API, the queue worker
  and an ops function). Only the worker drafts notes and only the worker and the glossary import
  embed text. The live functions reach the internet only over IPv6.
- **What it sees.** The redacted note: names and identifiers are already tokens, but the text is
  still clinical. A hosted embedding API would be one more company that reads every note.
- **What it costs.** AI spend is capped at $5 a month for the whole project.

## Options measured

Three local models, run with fastembed 0.9.1 (ONNX Runtime) on a developer laptop's CPU, on the
80-entry glossary seed and 46 synthetic rough notes from the gold set (the notes of the 15 gold
cases whose shorthand and Taglish words are in the seed: 230 term queries; the `--notes` file isn't
committed and can be rebuilt from `evals/cases/`). `scripts/measure_embeddings.py` makes the
table; it runs on a developer machine only, never in CI.

Each query must find one entry:

- **variant:** each of the 222 variants the seed lists (case, punctuation, short forms, typos);
- **misspelling:** 21 terms of five or more letters with their two middle letters swapped;
- **example:** each entry's example line, searched against entries embedded without it;
- **note:** 230 sentences of the rough notes, one per expected term, as the vector search sees them.

"Vector" ranks every entry by cosine similarity alone. "Fused" adds the exact leg and a trigram leg
(a Python stand-in for `pg_trgm` at similarity 0.6), merges the three by reciprocal rank (k = 60)
and always keeps an exact hit.

| | MiniLM-L12 multilingual | **multilingual-e5-small** | multilingual-e5-large |
|---|---|---|---|
| Dimensions | 384 | **384** | 1024 |
| Vector recall@5: variant | 0.63 | **0.95** | 0.96 |
| Vector recall@5: misspelling | 0.52 | **0.95** | 0.95 |
| Vector recall@5: example | 0.66 | **0.71** | 0.82 |
| Vector recall@5: note | 0.66 | **0.64** | 0.73 |
| Vector recall@5: all 553 queries | 0.64 | **0.79** | 0.84 |
| Vector recall@1: variant | 0.36 | **0.83** | 0.86 |
| Fused recall@5: all 553 queries | 0.98 | **0.99** | 0.99 |
| Fused recall@5: the 31 queries with no exact hit | 0.68 | **0.97** | 0.97 |
| Time to embed one note (median, slowest) | 9 ms, 33 ms | **9 ms, 26 ms** | 108 ms, 478 ms |
| Model files | 252 MB | **487 MB** | 2,253 MB |
| Load and first embedding, fresh process | 1.4 s | **1.9 s** | 2.0 s |
| Licence | Apache-2.0 | **MIT** | MIT |

fastembed's MiniLM is a quantized export of the original model, which may explain part of its
lower recall; the e5 models are full precision.

**The image.** Built locally with e5-small baked in (nothing pushed), the worker image grows from
343 MB to 553 MB unpacked with fastembed's runtime (ONNX Runtime, NumPy, the tokenizer) and to
1,018 MB with the model files. In a container with a read-only file system, `/tmp` the only
writable place and no network at all, importing fastembed takes 0.7–1.3 s, loading the model
1.7–2.1 s and the first embedding 0.01–0.03 s: 3.6–4.5 s for the whole `docker run`.

**Telemetry.** ONNX Runtime's Linux builds (1.31 and 1.32 checked) contain a Microsoft telemetry
client that posts to `mobile.events.data.microsoft.com`. In the container it tried to store a
device id at start-up. Setting `ORT_DISABLE_TELEMETRY=1` before ONNX Runtime starts stops it;
calling `onnxruntime.disable_telemetry_events()` after the import does not, because the client has
already started by then.

**Hosted APIs, on paper.** At 80 entries and a few hundred notes a month, any hosted embedding API
costs well under a cent a day, so price doesn't decide. What does: every note's redacted text would
go to one more company; each draft would wait for a network round trip instead of about 10 ms on
the CPU it already runs on; and the worker's only way out is IPv6, which the provider must support
(Amazon Bedrock would instead need a paid VPC endpoint). A hosted trial was planned only if local
fused recall@5 came out under 0.80. Over all queries that number can't fail: the exact leg counts
every exact hit as found, and most queries have one, so even a random embedder scores above 0.90.
The test that means something is the 31 queries with no exact hit (misspellings and examples whose
words differ from the entry), where only the trigram and vector legs can help. There e5-small
reaches 0.97, so no hosted trial is needed; MiniLM, at 0.68, would have triggered one.

## Decision

- **Model:** `intfloat/multilingual-e5-small`, Hugging Face revision
  `614241f622f53c4eeff9890bdc4f31cfecc418b3`, 384 dimensions, MIT licence. Texts carry e5's
  prefixes (`query: ` for note sentences, `passage: ` for entries); vectors are normalised and
  compared by cosine similarity. These are `EMBEDDING_MODEL`, `EMBEDDING_REVISION`,
  `EMBEDDING_DIM` and the two prefixes in `nursing_core.glossary`.
- **Library:** fastembed (ONNX Runtime, no PyTorch), installed through the optional extra
  `nursing-core[embeddings]`. The worker, the glossary import and the evals depend on it; the MCP
  server doesn't. It is imported on first use, so the API role never loads it.
- **Shipping the model:** the image can be built with the model's files at the pinned revision
  inside it (`BAKE_EMBEDDING_MODEL=true`), and the app reads them with `HF_HUB_OFFLINE=1` from a
  read-only directory. Nothing is downloaded at run time. Local builds, Compose and CI leave the
  model out; tests that need the real model run only where it is already cached. As first decided
  here, the deploy baked it in; see the update at the end: the deploy does not.
- **No telemetry:** `ORT_DISABLE_TELEMETRY=1` is set in the image and by the embedder itself
  before fastembed (and so ONNX Runtime) is imported. A telemetry call from the worker would be an
  outside service nobody chose, reachable over the worker's IPv6 way out.
- **The vector leg can be switched off.** If the glossary search's own measurement finds that the
  vector leg adds no recall beyond the exact and trigram legs, the search decision record may weight
  it to 0. The model then need not be baked, which saves its 465 MB, and the worker never loads
  it, which saves about 3 seconds of cold start; fastembed's runtime (about 210 MB) stays in the
  image while the worker depends on the extra.

## Consequences

- The vector size is fixed at 384. A different model means a migration for the column and
  re-embedding every entry through the glossary import, which re-embeds whenever the model name
  changes.
- A worker image built with the model is about 675 MB larger unpacked, and its first embedding
  after a cold start waits about 3 seconds for the model. The API function shares the image but never loads the
  model; the ops function loads it only to import the glossary (the demo seeding task), and only
  when the model's file is in the image.
- On these notes the exact leg alone finds every expected term, so fused recall is 1.00 on the
  note queries for every model. The vector leg's job is the tail: misspellings a trigram misses and
  variants the seed doesn't list yet. Vector-only matches reorder the list and are measured, but
  they never reach the model's prompt (the glossary search decision).
- A hosted embedding API stays a paper option. Trying one would count as AI spend, with its own
  estimate and approval, and would need an IPv6 path from the worker.

## Update, 2026-12-10

ADR 0014 chose not to bake the model into the deployed image, and the deploy follows it: the
Dockerfile builds the model only when `BAKE_EMBEDDING_MODEL=true`, no script passes that, and a
test pins that the deploy never does. So "the deploy builds the image with the model" above, and
the 675 MB image, describe an image that is not built today. The vector leg is still on in the
code: the worker refuses to start in retrieved mode without the model file, so retrieved mode
cannot start in the deployed image until the model ships with it. The decision to use a local model
stands; shipping it is open, and ADR 0014 records why the app stays on `GLOSSARY_MODE=off`.
