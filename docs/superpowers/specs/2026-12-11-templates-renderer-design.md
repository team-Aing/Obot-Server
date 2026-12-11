# Templates + renderer (Task 1, build-order step 5) — design

Spec refs: §8.1, §8.2, §8.5, §9, §9.1–9.3, §13 step 5, §14 Task 1 "Templates".

## Intent

Build the code OBot ships into every user repo (`templates/obot_rag/fixed/`), the five
Jinja2 skeletons (`templates/obot_rag/fill/`), the slot models + validation + deterministic
defaults, the index writer, and the server-side renderer that turns
`(slots, records, vectors)` into the exact file set of §9. This is the base of the
generation pipeline (§8.4): the Claude fill, `build_index`, and the PR job will call it.

Done when: rendering with **default slots** produces an `obot_rag/` package that, mounted
in a plain FastAPI app, answers `/obot/rag/{doc}/chat`, `/obot/bots/{bot}/chat` and
`/obot/health` (tested with fake embedding + fake LLM, no network).

## Goals / non-goals / anti-goals

Goals
- Generated runtime implements §8.5 / §9.1 / §9.2 exactly: hybrid BM25 + cosine with RRF,
  LLM routing with `routing.json` few-shots, Text-to-SQL over in-memory SQLite guarded by an
  authorizer, `sources` in answers, `obot` and `user` embedding modes, manifest checks.
- Slot validation enforces every §8.2 rule; defaults always pass validation.
- Same chunker in server and user service (server imports `fixed/chunker.py`).

Non-goals (other Task 1 work)
- Document parsing / schema analysis (port of `loader.py`/`schema.py`), Claude fill call,
  caching, PR job, user-file edits (router lines, `.env.example`, deps, `.gitattributes`,
  `.gitignore`), DB changes. The renderer only *exposes* what those need
  (`REQUIRED_PACKAGES`, file dicts).

Anti-goals
- Any Claude-produced text reaching executable code (§8, CLAUDE.md core rule).
- Extra user-repo dependencies beyond `numpy` + `httpx` (approach A, chosen).
- Keyword-matching SQL guards instead of the authorizer.
- Any key value in a rendered file.

## Approaches (dependency footprint of generated code)

| | Approach | Trade-off |
|---|---|---|
| **A — chosen** | `numpy` + `httpx` only. BM25 (~30 lines) and the three LLM adapters are hand-written over HTTP | Fewest added packages, no SDK version clashes with the user's project; a bit more code to own |
| B | `rank-bm25` + `anthropic` + `openai` SDKs like the reference repo | Less code; 3–4 extra deps and possible SDK version conflicts in user repos |

User picked A (2026-12-11): fits §9 "add required packages only".

## Layout

```
templates/
  VERSION                         # "1.0.0"
  obot_rag/
    fixed/
      __init__.py                 # empty; package root in the user repo
      router.py  loader.py  chunker.py  store.py  retriever.py
      query_router.py  sql_agent.py  generator.py  embed_client.py
      llm/__init__.py             # pick adapter by env key
      llm/anthropic.py  llm/openai.py  llm/obot.py
    fill/
      config.json.j2  chunking.json.j2  prompt.md.j2  routing.json.j2  bot.md.j2
app/
  templating.py                   # slot models, validation, defaults, renderer, index writer
```

Server deps added: `jinja2` (already in the §3 stack), `numpy` (index writer). The
generated code also needs `httpx`; server tests already have it (dev group).

## Generated data contract (`obot_rag/data/{doc_slug}/`)

- `config.json` — Claude slots (`id_field`, `text_fields`, `numeric_fields`,
  `filter_fields`, `display_fields`, `doc_summary`, `default_top_k`, `query_task`) +
  OBot-filled `slug`, `document` (filename), `obot_template_version`, `config_source`
  (`claude`|`default`), `obot_base_url`.
- `chunking.json` — `strategy`, `max_chars`, `overlap`, `record_template`.
- `prompt.md` — document system prompt: fixed rules from the template (answer only from
  context, say "don't know", answer in the question's language, cite record ids) followed by
  the slot prose (`service_context`, `description`, `answer_rules[]`, `aggregate_hint`).
- `routing.json` — `{"search_examples": [...], "aggregate_examples": [...]}`.
- `records.jsonl` — one flattened record per line, key `_id` added (= `str(record[id_field])`,
  or the 0-based row index when `id_field` is null).
- `chunks.jsonl` — `{"i", "record_id", "text"}`, row `i` = embedding row `i`.
- `manifest.json` — exactly §9.1 fields; `shards[]` = `{"file", "rows", "sha256"}`.
- `embeddings-NNN.f16.npy` — `obot` mode only; float16 `(n, dim)`, L2-normalized,
  each file ≤ 45 MB (`NNN` from `000`).
- `obot_rag/bots/{bot_slug}.md` — a front-matter header OBot fills
  (`slug`, `documents` comma list, `tone`, `language`) between `---` lines, then the
  `system_prompt` body. Parsed with a few lines of string code (no YAML dependency).

All JSON is written with Jinja `|tojson` per value, so slot strings can never break the
JSON structure. Jinja output of slot values is never re-rendered.

## Slots + validation (`app/templating.py`)

Pydantic v2 models `ConfigSlots`, `ChunkingSlots`, `PromptSlots`, `RoutingSlots`, grouped
as `DocSlots` (its JSON schema is what the Claude fill will send as the tool schema).
`validate_slots(slots, records) -> list[str]` returns human-readable errors (empty = OK);
these are the strings the Claude retry (§8.3) will feed back.

Rules (§8.2, plus my calls marked *):
- Every field name exists in the union of record keys; `numeric_fields` numeric in ≥ 95 %
  of records (non-null values parseable as int/float); `id_field` unique and non-null over
  all records, or `null` (row-index fallback). `default_top_k` 3–20.
- `strategy` enum; `200 ≤ max_chars ≤ 4000`; `0 ≤ overlap < max_chars`;
  `record_template` placeholders are `{field}` with an existing field name, nothing else
  (no format spec, no conversion, no attribute/index access).
- Prose: *limits — `service_context` ≤ 500, `description` ≤ 1000, `doc_summary` ≤ 300,
  `aggregate_hint` ≤ 500, `query_task` ≤ 300 chars; `answer_rules` ≤ 10 items × 200 chars.*
  No `{{`, `{%`, `{#`. No key-like strings: `sk-…`, `obk_…`, `ghp_`/`gho_`/`ghs_`/
  `github_pat_`, `AKIA…`, or any 32+ char run of `[A-Za-z0-9_\-]` with both letters and
  digits.*
- Routing: each list 3–8 items, each ≤ 200 chars*, no SQL (reject if it contains
  `select … from` case-insensitively)*.

`default_slots(records, filename) -> DocSlots` (`config_source: "default"`): `strategy:
record` (or `record_split` when a record exceeds `max_chars`), `max_chars: 1000`, `overlap: 0`*, all string fields → `text_fields`, ≥ 95 %
numeric → `numeric_fields`, `id_field` = first unique non-null field named `id` or ending
in `_id`/`id` (case-insensitive), else null*; `record_template` = `"{f}: {{f}}"` lines over
`text_fields`+`numeric_fields`; `default_top_k: 5`; `query_task: "Given a question,
retrieve records that answer it"`; prompt/routing defaults are generic Korean text*.

## Renderer API

- `fixed_files() -> dict[str, bytes]` — every file under `fixed/` mapped to
  `obot_rag/<relpath>` (no `__pycache__`).
- `render_document(doc_slug, filename, slots, obot_base_url) -> dict[str, str]` — the four
  `.j2` outputs under `obot_rag/data/{doc_slug}/`.
- `build_index_files(doc_slug, records, slots, mode, model, vectors | None)
  -> dict[str, bytes]` (content_hash computed inside, see below) — `records.jsonl`, `chunks.jsonl`, `manifest.json`, shards
  (`vectors` given only in `obot` mode; chunks produced via `fixed/chunker.py`).
  Shard size limit is a parameter (default 45 MB) so tests can force several shards.
- `chunk_records(records, slots) -> list[dict]` — thin re-export of the fixed chunker,
  so `build_index` embeds exactly what the user service will load.
- `render_bot(bot_slug, doc_slugs, tone, language, system_prompt) -> dict[str, str]`.
- `TEMPLATE_VERSION`, `REQUIRED_PACKAGES = ["numpy>=1.26", "httpx>=0.27"]`.

## Generated runtime (`fixed/`)

Ported from `lkw-k/Obot@af1fa3a` where noted. Targets Python ≥ 3.10* and any FastAPI with
`APIRouter` (no lifespan reliance).

- `chunker.py` — strategies (§8.2): `record` = `record_template` rendered by regex
  substitution of `{field}` (never `str.format`, since field names contain dots);
  `record_split` = same, then cut into `max_chars` windows with `overlap`, each piece
  after the first prefixed with `"{id_field}: {id}\n"`; `field_group`* = one chunk per
  `text_field` (`"{id_field}: {id}\n{field}: {value}"`), long ones split like
  `record_split`. Null/empty values render as empty strings.
- `loader.py` — scans `data/*/` and `bots/*.md`, parses files, checks
  `obot_template_version` major matches its own constant.
- `store.py` — new (reference used Qdrant). Loads chunks + records; `obot` mode loads
  shards, verifies SHA-256, `dim`, `embedding_model`; mismatch → `IndexError` with a clear
  message. `user` mode: cache at `$OBOT_CACHE_DIR` (default `.obot_cache/`)
  `/{doc_slug}/{content_hash}-{model-safe}.f16.npy`; missing → embed `chunks.jsonl` in
  batches of 64 via the user's endpoint, L2-normalize, write atomically (tmp + rename).
- `retriever.py` — port. Cosine = `matrix @ q` (float32), BM25 (k1 1.5, b 0.75)* over
  tokens = lowercase `\w+` plus Hangul character bigrams*, candidates `top_k × 4`, RRF
  k = 60 across all (doc, method) lists, so bots fuse across documents. `score` in sources
  = cosine similarity of that chunk (0.0 if it came only from BM25)*.
- `query_router.py` — port, system prompt adds `routing.json` examples (all docs of the
  bot); unreadable/other → `search`.
- `sql_agent.py` — port. Per doc (and per bot: one connection, one table per doc named by
  slug)*: in-memory SQLite, table columns = `_id` + `config.json` field union, numeric →
  REAL, rest TEXT. `PRAGMA query_only = ON`, then authorizer allowing only
  `SQLITE_SELECT`, `SQLITE_READ`, `SQLITE_FUNCTION` (blocks PRAGMA, ATTACH, writes).
  Wrapped as `SELECT * FROM (…) LIMIT 100`, `fetchmany(100)`. **No keyword prefix check**
  (CLAUDE.md). One retry with the error; then fall back to search. Connection guarded by
  a `threading.Lock` (`check_same_thread=False`).
- `generator.py` — port; system prompt = `prompt.md` (doc) or bot body (bot); last 10
  history turns; context = chunk text + `display_fields` values.
- `embed_client.py` — OpenAI-compatible `POST {base}/embeddings`. `obot`: base =
  `OBOT_EMBED_BASE_URL` or `{obot_base_url}/embed/v1`, key `OBOT_EMBED_KEY`, model from
  manifest, queries prefixed `Instruct: {query_task}\nQuery:{q}`. `user`: `EMBED_BASE_URL`,
  `EMBED_API_KEY`, `EMBED_MODEL`, no prefix. 30 s timeout. Errors never include the key.
- `llm/` — adapters over `httpx`: Anthropic Messages API, OpenAI chat completions, OBot
  (`{obot_base_url}/llm/v1/chat/completions`, OpenAI shape). Picked by first key set in
  order `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OBOT_LLM_KEY`*; model = `OBOT_LLM_MODEL`
  or per-adapter default (`claude-sonnet-5-5`, `gpt-5-mini`, `gemma-4-26b-a4b-it`)*.
- `router.py` — `APIRouter`, sync `def` endpoints (threadpool). Request
  `{message: 1–1000 chars, history: ≤ 20 × {role: user|assistant, content: 1–1000 chars}, top_k?: 1–20}`*.
  Unknown slug → 404. Missing LLM/embedding key → 503; provider/network error → 502 with a
  key-free message*.
- **Load timing (§9.1 "at startup", without lifespan wiring)***: the index loads when the
  user's `main.py` imports `obot_rag.router`, which happens at service startup. `obot`
  mode loads + verifies synchronously, so a manifest mismatch raises at boot. `user` mode
  loads cached shards synchronously if present; otherwise it starts one background thread
  that embeds and writes the cache, and chat for that document returns
  `503 {"detail": "obot index is warming up"}` until it finishes (embedding failure is
  logged and retried on the next chat request). Startup is never blocked for minutes.
  `/obot/health` reads config only: `status`, `embedding_key` (key for the mode is set),
  `llm` (`claude`|`openai`|`obot`|null), `rags`, `bots`.

## Calls settled after the builder check

- `OBOT_LLM_KEY`: generated code reads that name (§9.3 names it). §12.0.1 #1 only asks
  whether OBot issues the same value as `OBOT_EMBED_KEY`; either answer leaves the code as is.
- `obot_base_url`: a `render_document` parameter written into `config.json`. Wiring it to a
  server setting is PR-pipeline work; the production URL itself is still unknown and must
  be set before release. `OBOT_EMBED_BASE_URL` overrides it for embeddings: an OpenAI-style
  base including `/embed/v1` (`/embeddings` is appended).
- `content_hash` (manifest): SHA-256 of the `chunks.jsonl` bytes, computed by the writer,
  not passed in. A slot change that alters chunks therefore invalidates the user-mode cache.
- `user`-mode manifest: `embedding_model` and `dim` are `null`, `shards: []`. The cache file
  name carries `content_hash` + model; on load the runtime checks the cached array's row
  count = `chunk_count` and that every row has the same dim as the first query embedding,
  else it rebuilds.

## Tests (fakes only, §11)

- Slots: one test per validation rule (pass + fail); defaults validate on CSV-like,
  nested-flattened, and id-less records; key-like and Jinja-syntax prose rejected.
- Chunker: three strategies, overlap, id prefix on split pieces, dotted field names,
  `{x.__class__}` style templates rejected by validation.
- Index writer: shard split by size param, checksums, manifest fields, float16 normalized.
- End-to-end: render defaults + index into `tmp_path/obot_rag`, import it (purging
  `obot_rag*` from `sys.modules` between tests), mount the router, fake embedding via
  `httpx.MockTransport` hook and fake LLM: search answer with sources; aggregate route →
  SQL → answer; SQL failure → search fallback; bot over two docs; health; 404; `user`
  mode cache write + reuse; obot manifest checksum mismatch error.
- SQL agent: `DELETE`, `PRAGMA`, `ATTACH`, multiple statements denied; row cap 100.

## Left to the builder

File-internal structure, helper names, exact prompt wording for router/SQL system prompts,
how the test injects fakes into the generated package, test data.
