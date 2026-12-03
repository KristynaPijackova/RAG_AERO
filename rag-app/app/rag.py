"""
RAG logika: indexace, vyhledávání a odpovídání nad AI Search.

Extrakce a chunking jsou v `chunking.py` a `chunkers.py`, volání Azure v `azure_clients.py`,
parametry v `config.py`. Každou funkci jde volat samostatně (viz `scripts/`):
    >>> from app import rag
    >>> hits, mode = rag.search("Kdo schvaluje výjimky?", mode="hybrid", top_k=3)
    >>> rag.answer("Kdo schvaluje výjimky?", rewrite="llm", min_reranker_score=1.5)["answer"]

📖 RAG v Azure AI Search: https://learn.microsoft.com/azure/search/retrieval-augmented-generation-overview
📖 Fáze vyhledávání (hybrid, rerank, více dotazů): https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Iterator

from . import azure_clients as az
from . import config as cfg
from .chunkers import embedding_text, enrich, find_references, heading_matches
from .chunking import Chunk, Document, extract, make_chunks
from .sync import version_value

log = logging.getLogger("rag")

NO_DOCS = "Zatím není nahraný žádný dokument. Nahrajte prosím nejdřív PDF/DOCX vlevo."
SELECT = "id,title,source,page,chunk,content,doc_type,date,context,parent"

# Zpětná kompatibilita: dříve se odsud importovaly konstanty
CHUNK_CHARS, CHUNK_OVERLAP, TOP_K = cfg.CHUNK_CHARS, cfg.CHUNK_OVERLAP, cfg.TOP_K


def _doc_key(source: str, chunk_index: int) -> str:
    return f"{hashlib.sha1(source.encode()).hexdigest()[:16]}-{chunk_index}"


def _quote(value: str) -> str:
    return value.replace("'", "''")


def ensure_index() -> None:
    """Index s aktuálním schématem (vytvoří ho nebo doplní chybějící pole)."""
    az.ensure_index(cfg.EMBEDDING_DIMENSIONS)


# =============================================================================
# Indexace
# =============================================================================

def delete_source(source: str) -> int:
    """Smaže všechny úseky daného dokumentu z indexu."""
    if not az.index_exists():
        return 0
    ids: list[str] = []
    while True:
        res = az.search({"search": "*", "filter": f"source eq '{_quote(source)}'", "select": "id",
                         "top": 1000, "skip": len(ids)})
        batch = [d["id"] for d in res.get("value", [])]
        ids.extend(batch)
        if len(batch) < 1000:
            break
    if ids:
        az.index_documents([{"@search.action": "delete", "id": i} for i in ids])
    return len(ids)


def index_chunks(doc: Document, chunks: list[Chunk], version: str | None = None) -> None:
    """Embeddingy + zápis úseků do indexu.
    Embeduje se `kontext + text` (viz chunkers.enrich), do pole `content` jde jen text úseku."""
    vectors = az.embed([embedding_text(c) for c in chunks])
    az.ensure_index(len(vectors[0]))
    az.index_documents([
        {
            "@search.action": "mergeOrUpload",
            "id": _doc_key(c.source, c.index),
            "content": c.text,
            "title": doc.title,
            "source": c.source,
            "page": c.page,
            "chunk": c.index,
            "doc_type": doc.doc_type,
            "date": doc.date,
            "context": c.meta.get("context"),
            "parent": c.meta.get("parent"),
            "source_version": version_value(c.source, version),
            "contentVector": v,
        }
        for c, v in zip(chunks, vectors)
    ])


def ingest(filename: str, data: bytes, content_type: str, *, strategy: str | None = None,
           size: int | None = None, overlap: int | None = None, doc_type: str | None = None,
           enrich_mode: str | None = None, extractor: str | None = None,
           upload_original: bool = True, version: str | None = None) -> dict:
    """Celý průchod jednoho dokumentu: extrakce → úseky → obohacení → embeddingy → Blob + index.
    Znovu nahraný dokument nahradí svou starou verzi. `version` = ETag originálu (při nahrání se zjistí sám)."""
    doc = extract(filename, data, doc_type=doc_type, extractor=extractor)
    chunks = enrich(doc, make_chunks(doc, strategy, size, overlap), enrich_mode)
    if not chunks:
        raise ValueError("V dokumentu se nenašel žádný text (možná sken – potřeboval by OCR, viz RAG_EXTRACTOR).")

    if upload_original:
        version = az.upload_blob(filename, data, content_type, {"doctype": doc.doc_type} if doc.doc_type else None) or version
    removed = delete_source(filename)
    index_chunks(doc, chunks, version)
    return {"file": filename, "pages": len(doc.pages), "chunks": len(chunks), "replaced_chunks": removed,
            "doc_type": doc.doc_type, "strategy": strategy or cfg.CHUNK_STRATEGY,
            "enrich": enrich_mode or cfg.ENRICH}


def reindex_all(*, strategy: str | None = None, size: int | None = None, overlap: int | None = None,
                enrich_mode: str | None = None) -> list[dict]:
    """Smaže index a znovu zaindexuje všechny originály z Blob Storage.
    Použití: po změně chunkingu, obohacení nebo schématu indexu."""
    # WORKSHOP: takhle se porovnává chunking – změnit parametry, přeindexovat, pustit evaluaci
    #           (automaticky pro víc variant: python -m eval.sweep)
    az.delete_index()
    ensure_index()
    results = []
    from .chunking import SUPPORTED
    from .docintel import IMAGE_TYPES
    for item in az.list_blob_items():
        name = item["name"]
        if not name.lower().endswith(SUPPORTED + IMAGE_TYPES):
            continue                                     # např. stav synchronizace (_rag-sync/…)
        try:
            data, content_type, meta = az.download_blob(name)
            # typ dokumentu zadaný při nahrání je v metadatech blobu; jinak se odvodí z názvu
            results.append(ingest(name, data, content_type, strategy=strategy, size=size, overlap=overlap,
                                  doc_type=meta.get("doctype"), enrich_mode=enrich_mode, upload_original=False,
                                  version=item.get("etag")))
        except Exception as e:
            log.exception("reindex %s", name)
            results.append({"file": name, "error": str(e)})
    return results


def list_documents() -> list[dict]:
    if not az.index_exists():
        return []
    res = az.search({"search": "*", "top": 0, "facets": ["source,count:1000"]})
    facets = res.get("@search.facets", {}).get("source", [])
    return sorted(({"name": f["value"], "chunks": f["count"]} for f in facets), key=lambda d: d["name"].lower())


def list_doc_types() -> list[str]:
    """Typy dokumentů v indexu (pro filtr ve frontendu)."""
    if not az.index_exists():
        return []
    try:
        res = az.search({"search": "*", "top": 0, "facets": ["doc_type,count:100"]})
    except az.AzureError:                       # starý index bez pole doc_type
        return []
    return sorted(f["value"] for f in res.get("@search.facets", {}).get("doc_type", []) if f.get("value"))


# =============================================================================
# Vyhledávání
# =============================================================================

def build_filter(doc_type: str | None = None, odata: str | None = None, source: str | None = None) -> str | None:
    """OData filtr z jednoduchých parametrů, např. doc_type → `doc_type eq 'smernice'`.
    `source` = hledat jen v jednom dokumentu („Ptát se dál jen v této směrnici“).
    📖 Filtry: https://learn.microsoft.com/azure/search/search-filters"""
    parts = []
    if source:
        parts.append(f"source eq '{_quote(source)}'")
    if doc_type:
        parts.append(f"doc_type eq '{_quote(doc_type)}'")
    if odata:
        parts.append(f"({odata})")
    return " and ".join(parts) or None


def search(query: str, mode: str | None = None, top_k: int | None = None, filter: str | None = None,
           *, vector_weight: float | None = None, min_reranker_score: float | None = None) -> tuple[list[dict], str]:
    """Vyhledá úryvky. Vrací (úryvky, skutečně použitý režim).

    mode: keyword  – jen fulltext (BM25): přesná slova, čísla, kódy, jména
          vector   – jen vektorová podobnost: význam, synonyma, jiná formulace
          hybrid   – fulltext + vektor sloučené přes RRF (Reciprocal Rank Fusion)
          hybrid_semantic – hybrid + sémantický reranker (top 50 přeseřadí jazykový model);
                            když není k dispozici (kvóta free tieru), spadne na hybrid
    vector_weight: váha vektorové části v RRF (1 = rovnocenné, 2 = vektor dvakrát důležitější)
    min_reranker_score: úryvky se skóre rerankeru (0–4) pod prahem se zahodí (jen hybrid_semantic)

    📖 Hybrid a RRF: https://learn.microsoft.com/azure/search/hybrid-search-ranking
    📖 Váha vektoru: https://learn.microsoft.com/azure/search/vector-search-how-to-query#vector-weighting
    📖 Semantic ranker a skóre 0–4: https://learn.microsoft.com/azure/search/semantic-search-overview
    """
    # WORKSHOP: porovnejte režimy skriptem `python -m scripts.search "otázka" --compare`
    mode = mode or cfg.SEARCH_MODE
    top_k = top_k or cfg.TOP_K
    weight = cfg.VECTOR_WEIGHT if vector_weight is None else vector_weight
    min_score = cfg.MIN_RERANKER_SCORE if min_reranker_score is None else min_reranker_score
    if mode not in cfg.SEARCH_MODES:
        raise ValueError(f"Neznámý režim vyhledávání: {mode} (povolené: {', '.join(cfg.SEARCH_MODES)})")

    body: dict = {"select": SELECT, "top": top_k}
    if filter:
        body["filter"] = filter
    if mode in ("keyword", "hybrid", "hybrid_semantic"):
        body["search"] = query
    if mode in ("vector", "hybrid", "hybrid_semantic"):
        k = top_k if mode == "vector" else max(cfg.VECTOR_K, top_k)
        vq = {"kind": "vector", "vector": az.embed_query(query), "fields": "contentVector", "k": k}
        if mode != "vector" and weight != 1.0:
            vq["weight"] = weight
        body["vectorQueries"] = [vq]

    if mode == "hybrid_semantic":
        try:
            hits = az.search({**body, "queryType": "semantic", "semanticConfiguration": "default"}).get("value", [])
            if min_score > 0:
                kept = [h for h in hits if (h.get("@search.rerankerScore") or 0) >= min_score]
                log.info("Práh rerankeru %.2f: %d/%d úryvků", min_score, len(kept), len(hits))
                hits = kept
            return hits, "hybrid + semantic"
        except az.AzureError as e:
            log.warning("Semantic ranker nedostupný, používám hybrid: %s", e)
            mode = "hybrid"
    return az.search(body).get("value", []), mode


def retrieve(question: str, **params) -> tuple[list[dict], str]:
    """Zpětně kompatibilní název pro search()."""
    return search(question, **params)


def fuse_rrf(result_lists: list[list[dict]], top_k: int, k: int | None = None) -> list[dict]:
    """Reciprocal Rank Fusion: sloučí víc seznamů výsledků. Skóre dokumentu = Σ 1 / (k + pořadí).
    Stejný princip používá AI Search uvnitř hybridního dotazu; tady ho pouštíme nad více dotazy.
    📖 https://learn.microsoft.com/azure/search/hybrid-search-ranking#how-rrf-ranking-works"""
    k = k or cfg.RRF_K
    scores: dict[str, float] = {}
    best: dict[str, dict] = {}
    for hits in result_lists:
        for rank, h in enumerate(hits, start=1):
            scores[h["id"]] = scores.get(h["id"], 0.0) + 1.0 / (k + rank)
            best.setdefault(h["id"], h)
    ordered = sorted(scores, key=lambda i: scores[i], reverse=True)[:top_k]
    return [{**best[i], "@search.score": round(scores[i], 6), "@rrf": True} for i in ordered]


# =============================================================================
# Přeformulování dotazu (query rewriting)
# =============================================================================

REWRITE_PROMPT = """Přeformuluj poslední otázku uživatele na samostatný dotaz pro vyhledávání v dokumentech.
Doplň z konverzace, o čem je řeč (jména, dokumenty, témata), aby dotaz dával smysl sám o sobě.
Zachovej jazyk otázky. Neodpovídej na ni. Vrať jen přeformulovaný dotaz, nic dalšího."""

MULTI_PROMPT = """Vytvoř {n} různé formulace dotazu pro vyhledávání v dokumentech, které pokrývají
otázku uživatele z různých stran (synonyma, úřední i hovorové výrazy, rozepsané zkratky).
Doplň kontext z konverzace. Vrať JSON pole řetězců, nic dalšího."""


def _conversation(history: list[dict] | None, limit: int = 6) -> str:
    recent = [m for m in (history or []) if m.get("role") in ("user", "assistant")][-limit:]
    return "\n".join(f"{m['role']}: {m['content'][:500]}" for m in recent)


FOLLOWUP_PROMPT = """Rozhodni, jestli POSLEDNÍ OTÁZKA uživatele navazuje na předchozí konverzaci s chatbotem nad předpisy.
Navazuje, když bez konverzace nedává smysl nebo je neúplná: zájmena a odkazy („ten“, „tam“, „jeho“, „tento předpis“,
„výše“), výpustka („A na ploše?“, „A pro zaměstnance?“, „Co když…?“), odkaz na předchozí odpověď („podrobněji“,
„ten druhý bod“).
Nenavazuje, když je srozumitelná sama o sobě – i kdyby se týkala podobného tématu nebo šlo o nové téma.
Když navazuje, přepiš ji na samostatný dotaz pro vyhledávání: doplň z konverzace předmět, předpis, místo či roli.
Na otázku neodpovídej. Vrať pouze JSON {"navazuje": true/false, "dotaz": "…", "duvod": "do 10 slov"}."""

# Zjevně navazující otázka bez modelu: krátká, začíná „A …/Co když…“, nebo obsahuje odkazovací zájmeno
_FOLLOW_HINT = re.compile(
    r"^\s*(a|ale|i|také|taky|ještě|tak|co když|a co|a když)\b|"
    r"\b(ten|tam|tento|tato|toto|tohle|tom|toho|tomu|něm|něj|nich|jeho|její|jejich|zmíněn\w*|výše|"
    r"předchozí\w*|podrobněji|totéž|stejn\w* předpis\w*)\b", re.I)


def looks_follow_up(question: str, history: list[dict] | None) -> bool:
    """Levný odhad bez modelu (režim off)."""
    if not any(m.get("role") == "user" for m in history or []):
        return False
    return len(re.findall(r"\w+", question)) <= 4 or bool(_FOLLOW_HINT.search(question))


def previous_sources(history: list[dict] | None) -> list[str]:
    """Předpisy, které citovala poslední odpověď (frontend je posílá v historii jako "sources")."""
    for m in reversed(history or []):
        if m.get("role") == "assistant":
            return [str(s) for s in (m.get("sources") or []) if s][:5]
    return []


def interpret_question(question: str, history: list[dict] | None, mode: str) -> dict:
    """Jak se otázka vyloží pro vyhledávání: {"query", "follow_up", "reason", "method", "scoped"}.
    První otázka konverzace se nikdy nepřepisuje (bez volání modelu)."""
    prev_q = next((m["content"] for m in reversed(history or []) if m.get("role") == "user"), "")
    info = {"query": question, "follow_up": False, "reason": "", "method": "-", "scoped": []}
    if not prev_q:
        return info
    if mode == "auto":
        try:
            raw = az.chat([{"role": "system", "content": FOLLOWUP_PROMPT},
                           {"role": "user", "content": f"KONVERZACE:\n{_conversation(history)}\n\nPOSLEDNÍ OTÁZKA: {question}"}],
                          max_completion_tokens=800, deployment=az.REWRITE_DEPLOYMENT or az.JUDGE_DEPLOYMENT or None)
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            data = json.loads(m.group(0)) if m else {}
            fu = bool(data.get("navazuje"))
            q = str(data.get("dotaz") or "").strip() if fu else ""
            return {**info, "query": q or question, "follow_up": fu, "reason": str(data.get("duvod") or "")[:120], "method": "model"}
        except Exception as e:
            log.warning("Výklad navazující otázky modelem selhal, použiji heuristiku: %s", e)
            mode = "off"
            info["method"] = "heuristika (model selhal)"
    if mode == "off":
        fu = looks_follow_up(question, history)
        return {**info, "query": f"{prev_q}\n{question}" if fu else question, "follow_up": fu,
                "reason": "krátká / odkazující otázka" if fu else "samostatná otázka",
                "method": info["method"] if info["method"] != "-" else "heuristika"}
    if mode == "llm":
        q = rewrite_query(question, history)
        return {**info, "query": q, "follow_up": q.strip() != question.strip(), "method": "model (přepis vždy)"}
    return info


def rewrite_query(question: str, history: list[dict] | None = None) -> str:
    """Navazující otázku („A kdo ho zastupuje?“) převede na samostatnou („Kdo zastupuje vedoucího
    provozu?“). Bez historie vrací otázku beze změny (ušetří volání modelu).
    📖 Query rewrite v AI Search (preview, alternativa na straně služby):
       https://learn.microsoft.com/azure/search/semantic-how-to-query-rewrite"""
    if not history:
        return question
    out = az.chat([{"role": "system", "content": REWRITE_PROMPT},
                   {"role": "user", "content": f"KONVERZACE:\n{_conversation(history)}\n\nPOSLEDNÍ OTÁZKA: {question}"}],
                  max_completion_tokens=500).strip().strip('"')
    return out or question


def multi_queries(question: str, history: list[dict] | None = None, n: int | None = None) -> list[str]:
    """Víc formulací téhož dotazu (multi-query). Původní otázka je vždy první."""
    n = n or cfg.MULTI_QUERY_COUNT
    raw = az.chat([{"role": "system", "content": MULTI_PROMPT.format(n=n)},
                   {"role": "user", "content": f"KONVERZACE:\n{_conversation(history) or '(žádná)'}\n\nOTÁZKA: {question}"}],
                  max_completion_tokens=800)
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    try:
        variants = [str(v).strip() for v in json.loads(m.group(0))] if m else []
    except json.JSONDecodeError:
        variants = []
    seen, out = set(), []
    for q in [question, *variants]:
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out[:n + 1]


# =============================================================================
# Sledování odkazů ve směrnici (dohledání souvisejících článků)
# =============================================================================

_REF_LABEL = {"par": "§ {}", "cl": "Článek {}", "kap": "Kapitola {}", "pril": "Příloha {}"}


def expand_references(hits: list[dict], max_extra: int | None = None) -> list[dict]:
    """Ke každému nalezenému úseku dohledá části téže směrnice, na které odkazuje („podle § 6“,
    „viz článek 8“), a přidá je na konec seznamu (příznak `@ref`). Jeden dotaz na dokument,
    nejvýš `max_extra` přidaných úseků. Typický přínos: pravidlo v jednom článku, podmínky výjimky v jiném.
    Funguje se strategiemi structure*, kde úsek začíná cestou nadpisů."""
    max_extra = cfg.EXPAND_MAX_REFS if max_extra is None else max_extra
    have = {h["id"] for h in hits}
    extra: list[dict] = []
    by_source: dict[str, list[dict]] = {}
    for h in hits:
        for ref in find_references(h.get("parent") or h["content"]):
            if len(extra) >= max_extra:
                return hits + extra
            if h["source"] not in by_source:      # všechny úseky dokumentu jedním dotazem
                by_source[h["source"]] = az.search({"search": "*", "filter": f"source eq '{_quote(h['source'])}'",
                                                    "select": SELECT, "top": 1000}).get("value", [])
            for cand in by_source[h["source"]]:
                if cand["id"] not in have and heading_matches(cand["content"].split("\n", 1)[0], ref):
                    have.add(cand["id"])
                    extra.append({**cand, "@ref": f"{_REF_LABEL[ref[0]].format(ref[1])} (odkaz z výsledku)"})
                    break
    return hits + extra


def expand_neighbors(hits: list[dict], n: int | None = None, top: int | None = None) -> list[dict]:
    """Ke každému z prvních `top` úseků přidá `n` předchozích a `n` následujících úseků téhož dokumentu
    a seřadí je kolem něj (předchozí → nalezený → následující), aby model četl souvislý text.

    Proč: pevná délka i věty řežou postupy a výčty na hranici úseku – vyhledávání najde začátek,
    pokračování je v dalším úseku. Sousedé ho doplní bez dalšího vyhledávání.
    Jak: ID úseku je `hash(dokument)-pořadí`, takže ID sousedů jde spočítat a načíst jedním dotazem
    (filtr `search.in(id, …)`). Nové pole ani přestavba indexu nejsou potřeba.
    U structure_parent / parent_child je sousedů méně potřeba – model už dostává celý článek (duplicitní
    text se do promptu stejně dá jen jednou).
    📖 Filtr search.in: https://learn.microsoft.com/azure/search/search-query-odata-search-in-function
    """
    n = cfg.NEIGHBORS if n is None else n
    top = cfg.NEIGHBORS_TOP if top is None else top
    if n <= 0 or not hits:
        return hits
    wanted: dict[str, tuple[int, int]] = {}            # id souseda → (pořadí nalezeného úseku, posun)
    have = {h["id"] for h in hits}
    for rank, h in enumerate(hits[:top]):
        if h.get("chunk") is None:
            continue
        for off in [*range(-n, 0), *range(1, n + 1)]:
            nid = _doc_key(h["source"], h["chunk"] + off)
            if h["chunk"] + off >= 0 and nid not in have and nid not in wanted:
                wanted[nid] = (rank, off)
    if not wanted:
        return hits
    ids = ",".join(wanted)
    found = {d["id"]: d for d in az.search({"search": "*", "filter": f"search.in(id, '{ids}', ',')",
                                             "select": SELECT, "top": len(wanted)}).get("value", [])}
    out: list[dict] = []
    for rank, h in enumerate(hits):
        before = sorted(((off, found[i]) for i, (r, off) in wanted.items() if r == rank and off < 0 and i in found),
                        key=lambda x: x[0])
        after = sorted(((off, found[i]) for i, (r, off) in wanted.items() if r == rank and off > 0 and i in found),
                       key=lambda x: x[0])
        out += [{**d, "@neighbor": f"{off:+d} k výsledku {rank + 1}"} for off, d in before]
        out.append(h)
        out += [{**d, "@neighbor": f"{off:+d} k výsledku {rank + 1}"} for off, d in after]
    return out


# =============================================================================
# LLM rerank (přeřazení výsledků jazykovým modelem)
# =============================================================================

RERANK_PROMPT = """Posuzuješ relevanci úryvků z firemních směrnic, provozních řádů a technických návodů
pro OTÁZKU uživatele. Každému úryvku dej skóre:
3 = obsahuje přímou odpověď na otázku,
2 = obsahuje část odpovědi, podmínku nebo výjimku, která k odpovědi patří,
1 = týká se stejného tématu, ale odpověď neobsahuje,
0 = nesouvisí.
Pozor na podobné dokumenty s jinými hodnotami (jiné zařízení, jiná oblast, jiná skupina osob): pokud se úryvek
týká něčeho jiného, než na co se otázka ptá, dej 0 nebo 1, i když obsahuje stejná slova.
Vrať pouze JSON objekt {"číslo úryvku": skóre} pro všechny úryvky, např. {"1": 3, "2": 0, "3": 1}."""


def llm_rerank(question: str, hits: list[dict], top_k: int, min_score: int | None = None,
               max_chars: int | None = None) -> list[dict]:
    """Přeřadí kandidáty podle relevance, kterou určí chat model (0–3), a vrátí nejvýš `top_k` úryvků
    se skóre ≥ `min_score`. Při shodě rozhoduje původní pořadí z vyhledávání.

    Proč: semantic ranker v AI Search hodnotí podobnost úryvku a dotazu; jazykový model navíc pozná,
    že „rychlost v hangáru“ neodpovídá na otázku o provozní ploše, i když se slova shodují.
    Když žádný úryvek nesouvisí, vrátí prázdný seznam → model odpoví „v dokumentech to není“.
    Při chybě modelu nebo nečitelné odpovědi se vrátí původní pořadí (rerank je bonus, ne podmínka).
    📖 Reranking pipeline (retrieve broadly → rerank → truncate):
       https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval#choose-your-search-approach
    """
    min_score = cfg.LLM_RERANK_MIN if min_score is None else min_score
    max_chars = max_chars or cfg.LLM_RERANK_CHARS
    if not hits:
        return hits
    passages = "\n\n".join(f"[{i}] ({h['source']}, str. {h.get('page')})\n{(h.get('content') or '')[:max_chars]}"
                            for i, h in enumerate(hits, 1))
    try:
        raw = az.chat([{"role": "system", "content": RERANK_PROMPT},
                       {"role": "user", "content": f"OTÁZKA: {question}\n\nÚRYVKY:\n{passages}"}],
                      max_completion_tokens=1500)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        scores = {int(k): float(v) for k, v in json.loads(m.group(0)).items()} if m else {}
    except Exception as e:
        log.warning("LLM rerank selhal, ponechávám pořadí z vyhledávání: %s", e)
        return hits[:top_k]
    if not scores:
        log.warning("LLM rerank: nečitelná odpověď, ponechávám pořadí z vyhledávání")
        return hits[:top_k]
    ranked = sorted(range(1, len(hits) + 1), key=lambda i: (-scores.get(i, 0.0), i))
    kept = [{**hits[i - 1], "@llm_score": scores.get(i, 0.0)} for i in ranked if scores.get(i, 0.0) >= min_score]
    log.info("LLM rerank: %d kandidátů → %d (skóre %s)", len(hits), len(kept[:top_k]),
             [scores.get(i, 0.0) for i in ranked[:top_k]])
    return kept[:top_k]


def _post_process(hits: list[dict], used: str, expand: bool, neighbors: int) -> tuple[list[dict], str]:
    """Rozšíření výsledků po vyhledání: sousední úseky, pak odkazované články."""
    if neighbors > 0:
        hits, used = expand_neighbors(hits, neighbors), f"{used} + sousedé ±{neighbors}"
    if expand:
        hits, used = expand_references(hits), f"{used} + odkazy"
    return hits, used


# =============================================================================
# Odpověď
# =============================================================================

def _context_text(h: dict) -> str:
    """Text, který dostane model: u parent_child celá nadřazená sekce, jinak úsek."""
    return h["parent"] if cfg.USE_PARENT and h.get("parent") else h["content"]


def context_block(hits: list[dict]) -> str:
    """Očíslované úryvky tak, jak je dostane model. Stejný text (stejná nadřazená sekce) jen jednou."""
    blocks, seen = [], set()
    for i, h in enumerate(hits, 1):
        text = _context_text(h)
        key = hashlib.sha1(text.encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        blocks.append(f"[{i}] (zdroj: {h['source']}, strana {h['page']})\n{text}")
    return "\n\n".join(blocks) or "(žádné relevantní úryvky nebyly nalezeny)"


def build_messages(question: str, hits: list[dict], history: list[dict] | None = None) -> list[dict]:
    """Zprávy pro model: systémový prompt, poslední část konverzace, očíslované úryvky + otázka."""
    context = context_block(hits)
    messages = [{"role": "system", "content": cfg.system_prompt()}]
    recent = [m for m in (history or []) if m.get("role") in ("user", "assistant")][-cfg.HISTORY_MESSAGES:]
    messages += [{"role": m["role"], "content": m["content"]} for m in recent]
    messages.append({"role": "user", "content": f"Úryvky z dokumentů:\n\n{context}\n\nOtázka: {question}"})
    return messages


def citations(hits: list[dict], snippet_chars: int = 400) -> list[dict]:
    return [
        {"n": i, "source": h["source"], "page": h["page"], "doc_type": h.get("doc_type"),
         "snippet": h["content"][:snippet_chars] + ("…" if len(h["content"]) > snippet_chars else ""),
         "text": h["content"],          # celý úsek – náhled dokumentu podle něj zvýrazní místo v originálu
         "score": h.get("@search.rerankerScore") or h.get("@search.score"), "llm_score": h.get("@llm_score")}
        for i, h in enumerate(hits, 1)
    ]


def retrieve_for_question(question: str, history: list[dict] | None = None, *, mode: str | None = None,
                          top_k: int | None = None, filter: str | None = None, rewrite: str | None = None,
                          vector_weight: float | None = None, min_reranker_score: float | None = None,
                          expand_refs: bool | None = None, neighbors: int | None = None,
                          llm_rerank_on: bool | None = None, info: dict | None = None) -> tuple[list[dict], str, list[str]]:
    """Vyhledání pro otázku v konverzaci. Vrací (úryvky, režim, použité dotazy).
    `info` (volitelný dict) se doplní o výklad otázky: navazuje / dotaz / předpisy z předchozí odpovědi.

    rewrite: off   – bez historie dotaz = otázka; s historií se přidá předchozí otázka (levné)
             llm   – model přeformuluje otázku na samostatnou (1 volání chatu navíc)
             multi – model vytvoří víc formulací, každá se vyhledá a výsledky se sloučí přes RRF
    """
    # WORKSHOP: porovnejte rewrite=off/llm/multi na navazujících otázkách (eval nebo frontend)
    expand = cfg.EXPAND_REFS if expand_refs is None else expand_refs
    neighbors = cfg.NEIGHBORS if neighbors is None else neighbors
    rewrite = rewrite or cfg.QUERY_REWRITE
    if rewrite not in cfg.QUERY_REWRITE_MODES:
        raise ValueError(f"Neznámý režim přeformulování: {rewrite}")
    top_k = top_k or cfg.TOP_K
    rerank = cfg.LLM_RERANK if llm_rerank_on is None else llm_rerank_on
    fetch_k = max(cfg.LLM_RERANK_CANDIDATES, top_k) if rerank else top_k    # rerank potřebuje širší výběr
    params = {"mode": mode, "top_k": fetch_k, "filter": filter, "vector_weight": vector_weight,
              "min_reranker_score": min_reranker_score}
    if rewrite == "multi":
        queries = multi_queries(question, history)
        lists, used = [], mode or cfg.SEARCH_MODE
        for q in queries:
            hits, used = search(q, **params)
            lists.append(hits)
        hits, used = fuse_rrf(lists, fetch_k), f"{used} · multi-query ({len(queries)}) + RRF"
        if rerank:
            hits, used = llm_rerank(question, hits, top_k), f"{used} + LLM rerank ({fetch_k}→{top_k})"
        hits, used = _post_process(hits, used, expand, neighbors)
        return hits, used, queries
    interp = interpret_question(question, history, rewrite)
    if info is not None:
        info.update(interp)
    query = interp["query"]
    hits, used = search(query, **params)
    prev = previous_sources(history) if interp["follow_up"] and cfg.FOLLOWUP_PREV_SOURCES else []
    if prev and not (filter or "").startswith("source eq"):
        # navazující otázka: přimíchat úryvky z předpisů, které citovala předchozí odpověď
        scoped = " and ".join(p for p in [f"search.in(source, '{'|'.join(_quote(s) for s in prev)}', '|')", filter] if p)
        prev_hits, _ = search(query, **{**params, "filter": scoped})
        if prev_hits:
            hits = fuse_rrf([hits, prev_hits], fetch_k)
            used = f"{used} + předpis z předchozí odpovědi"
            interp["scoped"] = prev
            if info is not None:
                info["scoped"] = prev
    if rerank:
        # model hodnotí vůči samostatné (u navazující otázky přepsané) otázce, ne vůči slepené historii
        rq = query if interp["follow_up"] and interp["method"].startswith("model") else question
        hits, used = llm_rerank(rq, hits, top_k), f"{used} + LLM rerank ({fetch_k}→{top_k})"
    hits, used = _post_process(hits, used, expand, neighbors)
    return hits, used, [query]


def _debug(messages: list[dict], hits: list[dict], filter: str | None, queries: list[str]) -> dict:
    return {"messages": messages, "filter": filter, "queries": queries,
            "hits": [{k: v for k, v in h.items() if not k.startswith("@search.captions")} for h in hits]}


# =============================================================================
# Kontrola odpovědi (groundedness check po vygenerování)
# =============================================================================

CHECK_PROMPT = """Kontroluješ odpověď asistenta proti úryvkům z dokumentů, ze kterých směl odpovídat.
Projdi věcná tvrzení v ODPOVĚDI (čísla, lhůty, limity, role a odpovědnosti, podmínky, výjimky, kroky postupu)
a u každého zjisti, zda je v ÚRYVCÍCH uvedeno a zda mu úryvky neodporují. Odkaz [n] za tvrzením musí ukazovat
na úryvek, který tvrzení opravdu obsahuje.
Za problém nepovažuj: uvozovací a shrnující věty, přeformulování téhož, sdělení, že odpověď v dokumentech není.
Vrať pouze JSON:
{"ok": true/false, "problemy": [{"tvrzeni": "doslovná část odpovědi",
  "duvod": "není v úryvcích | odporuje úryvku [n] | špatná citace", "oprava": "správné znění podle úryvků nebo \"\""}]}
Když je vše v pořádku, vrať {"ok": true, "problemy": []}."""

FIX_PROMPT = """Opravuješ odpověď asistenta tak, aby obsahovala jen tvrzení doložená úryvky z dokumentů.
Dostaneš ÚRYVKY, původní ODPOVĚĎ a PROBLÉMY, které našla kontrola. Tvrzení bez opory odstraň, tvrzení
v rozporu s úryvky oprav podle úryvků a špatné odkazy oprav na číslo úryvku, který tvrzení obsahuje.
Zbytek odpovědi ponech beze změny (stejný jazyk, styl, odrážky a odkazy [n]). Když po opravě nezbude nic
podstatného, napiš, že odpověď v dokumentech není. Vrať pouze opravený text odpovědi, bez komentáře."""

_CITE = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")


def cited_numbers(text: str) -> list[int]:
    """Čísla úryvků citovaná v odpovědi: [1], [2, 3], [1; 4] → [1, 2, 3, 4] (bez duplicit, v pořadí)."""
    out: list[int] = []
    for m in _CITE.finditer(text):
        for n in re.split(r"\s*[,;]\s*", m.group(1)):
            if int(n) not in out:
                out.append(int(n))
    return out


def check_answer(question: str, answer_text: str, hits: list[dict], mode: str = "flag") -> dict:
    """Ověří odpověď proti úryvkům, které model dostal. Dva kroky:

    1. pravidla (bez modelu): citace [n] musí odkazovat na existující úryvek; odpověď bez citací dostane
       upozornění (může být v pořádku, např. „v dokumentech to není“),
    2. chat model projde věcná tvrzení a vrátí ta, která v úryvcích nejsou nebo jim odporují.

    mode="fix": když se najde problém, model odpověď opraví (odstraní/opraví tvrzení bez opory) a vrátí se
    i původní znění. Při chybě modelu se odpověď nemění a status je "error" (kontrola je pojistka, ne podmínka).

    Vrací {"mode", "status": ok|problems|error, "problems": [{claim, reason, correction}], "warnings": [...],
           "fixed": bool, "answer": text (opravený nebo původní), "original_answer"?: původní text}
    📖 Groundedness: https://learn.microsoft.com/azure/ai-foundry/concepts/evaluation-evaluators/rag-evaluators#groundedness
    """
    result: dict = {"mode": mode, "status": "ok", "problems": [], "warnings": [], "fixed": False,
                    "answer": answer_text}
    nums = cited_numbers(answer_text)
    for n in nums:
        if not 1 <= n <= len(hits):
            result["problems"].append({"claim": f"[{n}]", "reason": f"odkaz na neexistující úryvek [{n}]",
                                       "correction": ""})
    if hits and not nums:
        result["warnings"].append("odpověď neobsahuje žádnou citaci [n]")
    context = context_block(hits)
    try:
        raw = az.chat([{"role": "system", "content": CHECK_PROMPT},
                       {"role": "user", "content": f"OTÁZKA: {question}\n\nÚRYVKY:\n{context}\n\nODPOVĚĎ:\n{answer_text}"}],
                      max_completion_tokens=2000)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(m.group(0)) if m else None
        if not isinstance(data, dict) or "problemy" not in data and "ok" not in data:
            raise ValueError(f"nečitelná odpověď kontroly: {raw[:200]!r}")
        for p in data.get("problemy") or []:
            if isinstance(p, dict) and (p.get("tvrzeni") or p.get("duvod")):
                result["problems"].append({"claim": str(p.get("tvrzeni") or ""), "reason": str(p.get("duvod") or ""),
                                           "correction": str(p.get("oprava") or "")})
    except Exception as e:
        log.warning("Kontrola odpovědi selhala: %s", e)
        result.update(status="error", error=str(e)[:300])
        return result
    if result["problems"]:
        result["status"] = "problems"
    if mode == "fix" and result["problems"]:
        listing = "\n".join(f"- {p['claim']} → {p['reason']}" + (f" (správně: {p['correction']})" if p["correction"] else "")
                            for p in result["problems"])
        try:
            fixed = az.chat([{"role": "system", "content": FIX_PROMPT},
                             {"role": "user", "content": f"ÚRYVKY:\n{context}\n\nODPOVĚĎ:\n{answer_text}\n\nPROBLÉMY:\n{listing}"}],
                            cfg.MAX_COMPLETION_TOKENS).strip()
        except Exception as e:
            log.warning("Oprava odpovědi selhala: %s", e)
            result["warnings"].append(f"opravu se nepodařilo provést: {str(e)[:200]}")
            fixed = ""
        if fixed and fixed != answer_text.strip():
            result.update(fixed=True, answer=fixed, original_answer=answer_text)
    log.info("Kontrola odpovědi (%s): %s, %d problémů%s", mode, result["status"], len(result["problems"]),
             ", opraveno" if result["fixed"] else "")
    return result


def _check_mode(answer_check: str | None) -> str:
    mode = answer_check or cfg.ANSWER_CHECK
    if mode not in cfg.ANSWER_CHECK_MODES:
        raise ValueError(f"answer_check musí být jedno z {cfg.ANSWER_CHECK_MODES}")
    return mode


def answer(question: str, history: list[dict] | None = None, *, mode: str | None = None,
           top_k: int | None = None, filter: str | None = None, debug: bool = False,
           rewrite: str | None = None, vector_weight: float | None = None,
           min_reranker_score: float | None = None, expand_refs: bool | None = None,
           neighbors: int | None = None, llm_rerank_on: bool | None = None,
           answer_check: str | None = None) -> dict:
    """Odpověď s citacemi. S debug=True vrací i dotazy, úryvky a zprávy poslané modelu.
    answer_check (off|flag|fix): výsledek kontroly je v result["check"]; u fix je v "answer" opravené znění."""
    check_mode = _check_mode(answer_check)
    if not az.index_exists():
        return {"answer": NO_DOCS, "citations": [], "mode": "-"}
    info: dict = {}
    hits, used_mode, queries = retrieve_for_question(
        question, history, mode=mode, top_k=top_k, filter=filter, rewrite=rewrite,
        vector_weight=vector_weight, min_reranker_score=min_reranker_score, expand_refs=expand_refs,
        neighbors=neighbors, llm_rerank_on=llm_rerank_on, info=info)
    messages = build_messages(question, hits, history)
    result = {"answer": az.chat(messages, cfg.MAX_COMPLETION_TOKENS), "mode": used_mode,
              "citations": citations(hits), "query": info}
    if check_mode != "off":
        check = check_answer(question, result["answer"], hits, check_mode)
        result["answer"] = check.pop("answer")
        result["check"] = check
    if debug:
        result["debug"] = _debug(messages, hits, filter, queries)
    return result


def answer_stream(question: str, history: list[dict] | None = None, *, mode: str | None = None,
                  top_k: int | None = None, filter: str | None = None, debug: bool = False,
                  rewrite: str | None = None, vector_weight: float | None = None,
                  min_reranker_score: float | None = None, expand_refs: bool | None = None,
                  neighbors: int | None = None, llm_rerank_on: bool | None = None,
                  answer_check: str | None = None) -> Iterator[dict]:
    """Stejné jako answer(), ale po událostech: nejdřív `meta` (zdroje), pak `delta` (kousky textu), nakonec `done`.
    S kontrolou odpovědi přijde po posledním `delta` ještě `check` (výsledek) a u opravy předtím `replace`
    (celý opravený text, který nahradí streamovanou odpověď)."""
    check_mode = _check_mode(answer_check)
    if not az.index_exists():
        yield {"type": "meta", "mode": "-", "citations": []}
        yield {"type": "delta", "text": NO_DOCS}
        yield {"type": "done"}
        return
    info: dict = {}
    hits, used_mode, queries = retrieve_for_question(
        question, history, mode=mode, top_k=top_k, filter=filter, rewrite=rewrite,
        vector_weight=vector_weight, min_reranker_score=min_reranker_score, expand_refs=expand_refs,
        neighbors=neighbors, llm_rerank_on=llm_rerank_on, info=info)
    messages = build_messages(question, hits, history)
    meta = {"type": "meta", "mode": used_mode, "citations": citations(hits), "answer_check": check_mode, "query": info}
    if debug:
        meta["debug"] = _debug(messages, hits, filter, queries)
    yield meta
    pieces = []
    for piece in az.chat_stream(messages, cfg.MAX_COMPLETION_TOKENS):
        pieces.append(piece)
        yield {"type": "delta", "text": piece}
    if check_mode != "off":
        check = check_answer(question, "".join(pieces), hits, check_mode)
        fixed_text = check.pop("answer")
        if check["fixed"]:
            yield {"type": "replace", "text": fixed_text}
        yield {"type": "check", **check}
    yield {"type": "done"}
