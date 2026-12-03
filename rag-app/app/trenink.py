"""
Cvičiště otázek: samostatný malý RAG nad převyprávěním čtyř známých knih.

Používá stejné Azure služby jako hlavní aplikace (AI Search, Azure OpenAI), ale
vlastní index `trenink-knihy`, takže se nemíchá s dokumenty zákazníka. Index se
vytvoří a naplní sám při prvním dotazu (35 úryvků, jedno volání embeddingů).

    >>> from app import trenink
    >>> trenink.search("Kdo je Lizzy?", mode="vector", top_k=3)["hits"][0]["title"]
    >>> trenink.seed(reset=True)          # znovu vytvořit index po změně dat
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Iterator

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag.trenink")

INDEX = os.getenv("RAG_TRAINING_INDEX", "trenink-knihy")
# Česká jazyková analýza fulltextu (skloňování) – ukázka, co dělá analyzér
ANALYZER = os.getenv("RAG_TRAINING_ANALYZER", "cs.microsoft") or None
MODES = ("keyword", "vector", "hybrid", "hybrid_semantic")
# Výchozí bez semantic rankeru: free kvóta (~1 000 dotazů/měs.) se sdílí s hlavní aplikací
DEFAULT_MODE = os.getenv("RAG_TRAINING_MODE", "hybrid")
EXTRA_BELOW_LINE = 3          # kolik úryvků navíc ukázat pod čarou top K
MAX_TOKENS = 3000

_DATA = json.loads((Path(__file__).parent / "trenink_data.json").read_text(encoding="utf-8"))
BOOKS: list[dict] = _DATA["books"]
CHUNKS: list[dict] = _DATA["chunks"]
BOOK_TITLES = {b["id"]: b["title"] for b in BOOKS}

_ready = False
_lock = threading.Lock()


# --- Index ----------------------------------------------------------------------

def _title(chunk: dict) -> str:
    return f"{BOOK_TITLES[chunk['book']]} – {chunk['title']}"


def seed(reset: bool = False) -> dict:
    """Vytvoří index cvičiště a nahraje do něj všechny úryvky (s embeddingy)."""
    global _ready
    with _lock:
        if reset:
            az.delete_index(INDEX)
        az.ensure_index(cfg.EMBEDDING_DIMENSIONS, INDEX, ANALYZER)
        vectors = az.embed([f"{_title(c)}\n{c['text']}" for c in CHUNKS])
        az.index_documents([
            {"@search.action": "mergeOrUpload", "id": c["id"], "title": _title(c), "content": c["text"],
             "source": BOOK_TITLES[c["book"]], "page": 0, "chunk": i, "doc_type": c["book"], "contentVector": v}
            for i, (c, v) in enumerate(zip(CHUNKS, vectors))
        ], INDEX)
        _ready = True
    log.info("TRENINK index %s naplněn (%d úryvků)", INDEX, len(CHUNKS))
    return {"index": INDEX, "chunks": len(CHUNKS)}


def ensure_ready() -> None:
    """Index naplní jen jednou; další volání stojí jen jeden příznak v paměti."""
    global _ready
    if _ready:
        return
    stats = az.index_stats(INDEX)
    if stats["exists"] and stats["chunks"] >= len(CHUNKS):
        _ready = True
        return
    seed()


# --- Vyhledávání ----------------------------------------------------------------

def search(question: str, mode: str | None = None, top_k: int = 5, book: str | None = None) -> dict:
    """Úryvky pro otázku. Vrací top K (`in_context=True`, ty dostane model) a pár dalších pod čarou."""
    mode = mode or DEFAULT_MODE
    if mode not in MODES:
        raise ValueError(f"Neznámý režim: {mode}")
    if book and book not in BOOK_TITLES:
        raise ValueError(f"Neznámá kniha: {book}")
    ensure_ready()

    n = top_k + EXTRA_BELOW_LINE
    body: dict = {"select": "id,title,source,content,doc_type", "top": n}
    if book:
        body["filter"] = f"doc_type eq '{book}'"
    if mode in ("keyword", "hybrid", "hybrid_semantic"):
        body.update({"search": question, "highlight": "content", "highlightPreTag": "[[", "highlightPostTag": "]]"})
    if mode in ("vector", "hybrid", "hybrid_semantic"):
        k = n if mode == "vector" else max(cfg.VECTOR_K, n)
        body["vectorQueries"] = [{"kind": "vector", "vector": az.embed_query(question), "fields": "contentVector", "k": k}]

    used = mode
    sent = body
    if mode == "hybrid_semantic":
        sent = {**body, "queryType": "semantic", "semanticConfiguration": "default"}
        try:
            res = az.search(sent, INDEX)
        except az.AzureError as e:
            log.warning("TRENINK semantic ranker nedostupný, používám hybrid: %s", e)
            used, sent = "hybrid", body
            res = az.search(body, INDEX)
    else:
        res = az.search(body, INDEX)

    hits = []
    for i, h in enumerate(res.get("value", [])[:n]):
        fragments = (h.get("@search.highlights") or {}).get("content", [])
        matched = sorted({m for f in fragments for m in re.findall(r"\[\[(.+?)\]\]", f)})
        hits.append({
            "rank": i + 1, "id": h["id"], "book": h.get("doc_type"), "book_title": h.get("source"),
            "title": h["title"].split(" – ", 1)[-1], "content": h["content"],
            "score": h.get("@search.score"), "reranker_score": h.get("@search.rerankerScore"),
            "matched": matched, "in_context": i < top_k,
        })
    log.info("TRENINK %s", json.dumps({"q": question, "mode": used, "top_k": top_k, "book": book,
                                        "hits": [h["id"] for h in hits[:top_k]]}, ensure_ascii=False))
    return {"mode": used, "requested_mode": mode, "top_k": top_k, "book": book, "hits": hits,
            # Přesně to, co šlo do AI Search a co se vrátilo (vektor zkrácený, má 3072 čísel)
            "raw_request": {"index": INDEX, "body": _shorten_vectors(sent)},
            "raw_response": {k: v for k, v in res.items() if not k.startswith("@odata.context")}}


def _shorten_vectors(body: dict) -> dict:
    out = dict(body)
    if "vectorQueries" in out:
        out["vectorQueries"] = [
            {**vq, "vector": [round(x, 4) for x in vq["vector"][:6]] + [f"… dalších {len(vq['vector']) - 6} čísel"]}
            for vq in out["vectorQueries"]
        ]
    return out


# --- Odpověď --------------------------------------------------------------------

ANSWER_RULES = """Jsi asistent, který odpovídá na otázky nad knihovnou dokumentů (RAG). Pravidla:
- Odpovídej česky, stručně a POUZE z podkladů, které dostaneš.
- NEPOUŽÍVEJ vlastní znalosti o knihách, i když je máš. Co v podkladech není, jako bys nevěděl.
- Nic si neodvozuj ani nedoplňuj: pořadí, čas, příčinu, počty ani srovnání uváděj jen tehdy, když je podklad říká výslovně. Jinak napiš, že to z podkladů nelze určit.
- Ke každému tvrzení připoj zdroj ve tvaru [1], [2] podle čísla podkladu. Citovaný podklad musí tvrzení obsahovat celé, ne jen jeho část.
- Pokud podklady odpověď neobsahují nebo jen částečně, řekni to jasně a napiš, co by v otázce pomohlo upřesnit.
- Pokud je otázka nejednoznačná (např. není jasné, o které knize je řeč), upozorni na to.
- Vidíš jen několik úryvků, které vybralo vyhledávání, ne celou knihovnu. Když otázka chce úplný výčet, počet
  nebo přehled („všechny“, „kolik“, „vypiš“, „seznam“, „shrň celou knihu“), začni odpověď upozorněním, že
  úplný seznam dát nemůžeš, protože máš jen tyto úryvky. Pak uveď, co v nich je, a navrhni, jak se zeptat
  lépe (po jednotlivých knihách nebo na konkrétní postavu či událost).
- Piš prostý text bez Markdownu (žádné **, #). Odrážky piš pomlčkou."""


def _context(hits: list[dict]) -> str:
    return "\n\n".join(f"[{h['rank']}] ({h['book_title']} – {h['title']}) {h['content']}"
                       for h in hits if h["in_context"]) or "(vyhledávání nic nenašlo)"


def ask_stream(question: str, mode: str | None = None, top_k: int = 5, book: str | None = None) -> Iterator[dict]:
    """NDJSON události: `meta` (výsledek vyhledávání), `delta` (text odpovědi), `done`."""
    result = search(question, mode, top_k, book)
    shown = sum(h["in_context"] for h in result["hits"])
    scope = f"knihy {BOOK_TITLES[book]}" if book else f"{len(BOOKS)} knih"
    messages = [{"role": "system", "content": ANSWER_RULES},
                {"role": "user", "content": f"Knihovna má {len(CHUNKS)} úryvků z {len(BOOKS)} knih. Vyhledávání v rámci "
                                            f"{scope} vybralo těchto {shown}:\n\nPODKLADY:\n{_context(result['hits'])}"
                                            f"\n\nOTÁZKA: {question}"}]
    # `prompt` = přesně to, co dostane model (nic dalšího k tomu nepřidáváme)
    yield {"type": "meta", "search": result, "prompt": messages}
    for piece in az.chat_stream(messages, MAX_TOKENS):
        yield {"type": "delta", "text": piece}
    yield {"type": "done"}


# --- Hodnocení otázky -----------------------------------------------------------

EVAL_RULES = """Jsi lektor, který učí běžné uživatele klást otázky RAG asistentovi nad dokumenty.
Knihovna obsahuje převyprávění knih: {books}. Vyhledávání kombinuje fulltext (záleží na slovech) a vektory (význam).

Ohodnoť otázku uživatele podle pěti pravidel:
1. Konkrétnost – situace, postava, místo.
2. Kontext – je jasné, o které knize nebo postavě je řeč.
3. Slova z dokumentů – jména a pojmy, které pravděpodobně jsou v textu.
4. Jedna otázka najednou.
5. Podoba odpovědi – řekl, jak chce odpověď (nepovinné; ok=true, pokud to není potřeba).

Odpověz POUZE JSON objektem bez dalšího textu:
{{"score": 1-5, "verdict": "jedna věta česky", "criteria": [{{"rule": "název pravidla", "ok": true, "note": "krátká poznámka česky"}}], "better": "lepší verze otázky česky"}}
Pole criteria má přesně 5 položek v pořadí pravidel."""


def _parse_json(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Model nevrátil JSON")
    data = json.loads(text[start:end + 1])
    criteria = [{"rule": str(c.get("rule", "")), "ok": bool(c.get("ok")), "note": str(c.get("note", ""))}
                for c in (data.get("criteria") or [])[:5] if isinstance(c, dict)]
    return {"score": max(1, min(5, int(data.get("score") or 1))), "verdict": str(data.get("verdict", "")),
            "criteria": criteria, "better": str(data.get("better", ""))}


def evaluate(question: str, found: list[str] | None = None) -> dict:
    """Skóre 1–5 podle pěti pravidel dobré otázky a návrh lepší formulace."""
    found_txt = "\n".join(f"{i}. {t}" for i, t in enumerate(found or [], 1)) or "(nic)"
    messages = [{"role": "system", "content": EVAL_RULES.format(books=", ".join(BOOK_TITLES.values()))},
                {"role": "user", "content": f"OTÁZKA: {question}\n\nVYHLEDÁVÁNÍ NAŠLO:\n{found_txt}"}]
    return _parse_json(az.chat(messages, MAX_TOKENS))
