# RAG app – code walkthrough (for dummies 🙂)

Two flows, everything else is supporting cast:

```
INDEXING  upload → extract → chunk → enrich → embed → Blob + AI Search index
ASKING    question → [rewrite] → AI Search → [LLM rerank] → [neighbors/refs] → prompt → gpt-5.1 stream → [check]
                                                                      [ ] = optional, off by default
```

| File | Role |
|---|---|
| [app/config.py](../app/config.py) | All knobs (env vars `RAG_*`), prompt loader |
| [app/chunking.py](../app/chunking.py) | `extract()` – file → `Document` (text per page + metadata) |
| [app/chunkers.py](../app/chunkers.py) | 11 chunking strategies (`STRATEGIES` registry), `enrich()` |
| [app/azure_clients.py](../app/azure_clients.py) | REST calls to OpenAI / Search / Blob, Entra ID tokens, retry on 429 |
| [app/rag.py](../app/rag.py) | `ingest()`, `search()`, rewrite, rerank, neighbors, `build_messages()`, `answer_stream()`, `check_answer()` |
| [app/main.py](../app/main.py) | FastAPI API + Basic login + static pages |
| [app/prompts/system.md](../app/prompts/system.md) | System prompt (re-read on every question) |
| [static/index.html](../static/index.html) | Chat frontend (plain HTML + JS, reads NDJSON stream) |
| [scripts/](../scripts/) | CLI: `ask`, `search`, `chunks`, `ingest`, `stats`, `reset_index` (run via `../rag.ps1`) |
| [eval/](../eval/) | `run_eval.py` (hit@k, MRR, correctness, groundedness), `sweep.py`, `chunk_benchmark.py` |

---

## 1. config.py – the knobs

```python
CHUNK_STRATEGY = os.getenv("RAG_CHUNK_STRATEGY", "structure_parent")
CHUNK_CHARS    = _int("RAG_CHUNK_CHARS", 2000)
SEARCH_MODE    = os.getenv("RAG_SEARCH_MODE", "hybrid_semantic")
TOP_K          = _int("RAG_TOP_K", 5)
VECTOR_K       = _int("RAG_VECTOR_K", 30)
```

> 💡 Search the code for `# WORKSHOP:` – every place meant for tuning is marked. Values from the API (frontend / script flags) win over these defaults.

## 2. Extract – `chunking.extract()`

PDF → `pypdf` per page; DOCX → `python-docx`, styles *Heading N* become markdown `#`, tables stay in place; scans → Document Intelligence (mode `auto`).

> 💡 `smernice__provozni-rad.pdf` → `doc_type = "smernice"` automatically (filter in the UI).

## 3. Chunk – `chunkers.STRATEGIES`

```python
Strategy("fixed", ...), Strategy("tokens", ...), Strategy("sentences", ...),
Strategy("headings", ...), Strategy("semantic", ..., needs_azure=True),
Strategy("parent_child", ...), Strategy("structure_parent", ...), ...
```

> 💡 Biggest quality lever. For directives the benchmark recommends `structure_parent` 600: search small pieces, the model gets the whole article (`parent` field).
> 💡 New strategy = one function + one registry line. Compare visually at `/chunking`.

## 4. Enrich – `enrich()`, `embedding_text()`

`title` adds `Document › Heading` in front of each chunk before embedding (free); `llm` lets the model write 1–2 context sentences (1 call per chunk).

> 💡 "The deadline is 30 days." is unfindable alone; with "Visitor directive › Article 5 Exceptions" it isn't.

## 5. Embed + auth – `azure_clients`

```python
_credential = DefaultAzureCredential()      # Managed Identity in Azure, az login on laptop
POST {OPENAI_ENDPOINT}/openai/v1/embeddings  {"model": "text-embedding-3-large", ...}   # 3072 dims
_request(...)                                # retry 429/5xx, honours Retry-After
```

> 💡 No API keys anywhere. Token usage logged as `TOKENS` → Log Analytics.

## 6. Store – `rag.ingest()`

```python
az.upload_blob(...)        # original kept → reindex_all() can re-chunk without re-upload
delete_source(filename)    # replace old version
index_chunks(doc, chunks)  # content, title, source, page, chunk, doc_type, context, parent, contentVector
```

> 💡 Chunk id = `hash(file)-index` → neighbors can be computed later without extra fields.

## 7. API – `main.py`

`POST /api/chat/stream` returns NDJSON: `meta` (sources) → `delta` … (text) → `check`? → `done`. Everything behind one shared HTTP Basic login; history in Cosmos DB (or memory).

## 8. Query rewrite (optional) – `retrieve_for_question()`

`off` glues the previous question in front · `llm` rewrites into a standalone question · `multi` = 3 variants, each searched, merged with RRF (`score += 1/(60+rank)`).

## 9. AI Search – `rag.search()`

| Mode | Body | Good at |
|---|---|---|
| `keyword` | `search` | exact words, numbers, codes |
| `vector` | `vectorQueries` | meaning, synonyms |
| `hybrid` | both, merged by RRF (k=30 vector candidates) | both |
| `hybrid_semantic` (default) | + `queryType: semantic` | reranked by meaning, 0–4 |

> 💡 Free semantic quota (~1,000/month) runs out → automatic fallback to `hybrid`; the mode label under sources shows it.

## 10. LLM rerank (optional) – `llm_rerank()`

Fetch 15, model scores 0–3, keep top 5 with score ≥ 1. Catches "same words, wrong area/device". On error keeps the original order.

## 11. Neighbors / references (optional)

`expand_neighbors()` adds chunks N±1 (one `search.in(id, …)` query); `expand_references()` follows "podle § 6", "viz článek 8".

## 12. Prompt – `build_messages()` + `prompts/system.md`

System prompt + last 6 messages + `[1] (zdroj: x.pdf, strana 3) …` + question. Numbered snippets = citations. With `*_parent` strategies the model gets the whole article.

> 💡 Turn on *Debug* in the frontend to see the exact prompt.

## 13. Answer – `chat_stream()`

`gpt-5.1`, `stream: True`, `include_usage: True` → text pieces as they arrive, token count logged at the end.

## 14. Answer check (optional) – `check_answer()`

`flag`: rules (does `[n]` exist?) + model lists unsupported claims. `fix`: second call removes / corrects them; the stream gets a `replace` event.

## 15. Scripts and eval

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --debug
./rag.ps1 -ResourceGroup rg-lp-rag search "..." --compare
./rag.ps1 -ResourceGroup rg-lp-rag ingest --from-blob --reset --strategy structure_parent --size 600
./rag.ps1 -ResourceGroup rg-lp-rag eval --label baseline
```

> 💡 The workshop loop: change one thing → reindex → eval → compare. Source not found = search problem; source found but wrong answer = prompt / generation problem.

## Calls per question (cost intuition)

Base: 1 embedding + 1 search + 1 chat. Rewrite +1 chat, LLM rerank +1 chat, neighbors +1 search, check +1–2 chat.
