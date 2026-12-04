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

import contextvars
import hashlib
import json
import logging
import re
import threading
import time
from typing import Iterator

from . import azure_clients as az
from . import config as cfg
from . import prompty
from . import doc_meta
from . import validity
from .chunkers import embedding_text, enrich, find_references, heading_matches
from .chunking import Chunk, Document, extract, make_chunks
from .sync import version_value

log = logging.getLogger("rag")

NO_DOCS = "Zatím není nahraný žádný dokument. Nahrajte prosím nejdřív PDF/DOCX vlevo."
SELECT = "id,title,source,page,chunk,content,doc_type,date,context,parent,doc_code,doc_owner,valid_from,is_card,is_changes,changes_approved_at,changes_verified"
CARD_SELECT = "id,title,source,doc_type,date,doc_code,doc_owner,doc_keywords,valid_from,doc_meta,content"

# Zpětná kompatibilita: dříve se odsud importovaly konstanty
CHUNK_CHARS, CHUNK_OVERLAP, TOP_K = cfg.CHUNK_CHARS, cfg.CHUNK_OVERLAP, cfg.TOP_K


def _doc_key(source: str, chunk_index: int) -> str:
    return f"{hashlib.sha1(source.encode()).hexdigest()[:16]}-{chunk_index}"


def _quote(value: str) -> str:
    return value.replace("'", "''")


def ensure_index() -> None:
    """Index s aktuálním schématem (vytvoří ho nebo doplní chybějící pole)."""
    az.ensure_index(cfg.EMBEDDING_DIMENSIONS)


_schema_checked: set[str] = set()


def _ensure_schema_once() -> None:
    """Jednou za běh procesu doplní do existujícího indexu nová pole (doc_code, is_card…), aby dotazy,
    které je vybírají, nepadaly ani ve skriptech spuštěných proti staršímu indexu. Aplikace to dělá i při startu.
    Kontroluje každý index, ze kterého se právě čte (více indexů – app/indexy.py)."""
    for name in az.read_indexes():
        if name in _schema_checked:
            continue
        _schema_checked.add(name)
        try:
            if az.index_exists(name):
                az.ensure_index(cfg.EMBEDDING_DIMENSIONS, name)
        except Exception as e:
            log.warning("Kontrola schématu indexu %s selhala: %s", name, e)


# =============================================================================
# Indexace
# =============================================================================

def _source_ids(source: str) -> list[str]:
    """Id všech úseků dokumentu v indexu (včetně karty a záznamu změn)."""
    if not az.index_exists():
        return []
    ids: list[str] = []
    while True:
        res = az.search({"search": "*", "filter": f"source eq '{_quote(source)}'", "select": "id",
                         "top": 1000, "skip": len(ids)})
        batch = [d["id"] for d in res.get("value", [])]
        ids.extend(batch)
        if len(batch) < 1000:
            break
    return ids


def _delete_ids(ids) -> None:
    ids = list(ids)
    if ids:
        az.index_documents([{"@search.action": "delete", "id": x} for x in ids])


def delete_source(source: str) -> int:
    """Smaže všechny úseky daného dokumentu z indexu. Mimo zápis do konkrétního indexu (use_write_index)
    ze všech indexů v aplikaci – dokument smazaný z úložiště nesmí zůstat nikde."""
    invalidate_validity()
    from . import indexy
    targets = [az.write_index()] if az._WRITE_INDEX.get() else indexy.names()
    total = 0
    for idx in targets:
        with az.use_write_index(idx):
            try:
                ids = _source_ids(source)
            except Exception as e:
                log.warning("delete_source %s v indexu %s: %s", source, idx, e)
                continue
            _delete_ids(ids)
            total += len(ids)
    return total


def _write_document(actions: list[dict], stale_ids=()) -> None:
    """Výměna jednoho dokumentu najednou: nové úseky + smazání starých, které v nové verzi nejsou,
    v jednom požadavku do indexu (az.index_documents ho rozdělí, jen když by překročil limity AI Search
    – 1000 akcí / 16 MB, tj. jen u velmi dlouhého dokumentu). Dokument tak není rozbitý na půl staré
    a půl nové verze ani na chvíli, kdy by v indexu chyběl."""
    batch = actions + [{"@search.action": "delete", "id": x} for x in stale_ids]
    parts = len(az.index_request_parts(batch))
    if parts > 1:
        log.warning("index: dokument %s je velký – zápis ve %d požadavcích", actions[0].get("source"), parts)
    az.index_documents(batch)


def index_chunks(doc: Document, chunks: list[Chunk], version: str | None = None) -> list[str]:
    """Embeddingy + zápis úseků dokumentu do indexu najednou. Vrací id zapsaných úseků.
    Embeduje se `kontext + text` (viz chunkers.enrich), do pole `content` jde jen text úseku."""
    actions = prepare_actions(doc, chunks, version)
    az.ensure_index(len(actions[0]["contentVector"]))
    _write_document(actions)
    invalidate_validity()
    return [a["id"] for a in actions]


def prepare_actions(doc: Document, chunks: list[Chunk], version: str | None = None) -> list[dict]:
    """Připraví zápis úseků do indexu včetně embeddingů – index se tu ještě nemění.
    (Nejdražší a nejpomalejší část; dokud neskončí, uživatelé vidí starou verzi dokumentu celou.)"""
    vectors = az.embed([embedding_text(c) for c in chunks])
    return [
        {
            **doc_meta.index_fields(doc.meta, card=bool(c.meta.get("card"))),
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
    ]


def ingest(filename: str, data: bytes, content_type: str, *, strategy: str | None = None,
           size: int | None = None, overlap: int | None = None, doc_type: str | None = None,
           enrich_mode: str | None = None, extractor: str | None = None,
           upload_original: bool = True, version: str | None = None, meta_mode: str | None = None,
           index: str | None = None, container: str | None = None) -> dict:
    """Celý průchod jednoho dokumentu: extrakce → karta z úvodní strany → úseky → obohacení → embeddingy → Blob + index.
    Znovu nahraný dokument nahradí svou starou verzi bez výpadku: nejdřív se připraví všechny úseky
    i vektory (index se zatím nemění), pak se dokument vymění najednou – nové úseky (stejná id na místě)
    i smazání starých, které v nové verzi nejsou, jdou jedním požadavkem. Když příprava selže, stará verze
    zůstane celá.
    `version` = ETag originálu (při nahrání se zjistí sám).
    `meta_mode` (none | rules | llm, výchozí RAG_DOC_META) – viz app/doc_meta.py.
    `index` = cílový index (výchozí = zvolený zápis / výchozí index), `container` = kontejner originálu
    (výchozí AZURE_STORAGE_CONTAINER); zdroj dokumentu je pak "<kontejner>::<název>" (azure_clients.split_source)."""
    from . import indexy
    source = az.make_source(container, filename) if container else filename
    target = index or az.write_index()
    with az.use_write_index(target):
        res = _ingest(source, data, content_type, strategy=strategy, size=size, overlap=overlap, doc_type=doc_type,
                      enrich_mode=enrich_mode, extractor=extractor, upload_original=upload_original,
                      version=version, meta_mode=meta_mode)
    indexy.add_container(target, az.split_source(source)[0])
    return {**res, "index": target}


def _ingest(filename: str, data: bytes, content_type: str, *, strategy, size, overlap, doc_type, enrich_mode,
            extractor, upload_original, version, meta_mode) -> dict:
    # `filename` = zdroj (u jiného kontejneru "<kontejner>::<název>"); název a typ se berou z čistého názvu
    doc = extract(az.split_source(filename)[1], data, doc_type=doc_type, extractor=extractor)
    doc.source = filename
    meta = doc_meta.extract_meta(doc, data, meta_mode)
    doc_meta.apply(doc, meta)
    chunks = enrich(doc, make_chunks(doc, strategy, size, overlap), enrich_mode)
    if not chunks:
        raise ValueError("V dokumentu se nenašel žádný text (možná sken – potřeboval by OCR, viz RAG_EXTRACTOR).")
    card = doc_meta.card_chunk(doc, meta) if cfg.DOC_CARD else None
    if card:
        chunks.append(card)

    # 1) příprava – embeddingy všech úseků; index se nemění, uživatelé dál vidí starou verzi
    actions = prepare_actions(doc, chunks, version)
    if upload_original:
        version = az.upload_blob(filename, data, content_type, {"doctype": doc.doc_type} if doc.doc_type else None) or version
        for a in actions:
            a["source_version"] = version_value(filename, version)
    # 2) výměna celého dokumentu jedním požadavkem: nové úseky (stejná id se přepíšou na místě)
    #    + smazání starých, které v nové verzi nejsou (kratší dokument, jiný chunking)
    from . import zmeny_rag
    changes_id = _doc_key(filename, zmeny_rag.CHANGES_CHUNK)
    old_ids = set(_source_ids(filename))
    stale = old_ids - {a["id"] for a in actions} - {changes_id}
    az.ensure_index(len(actions[0]["contentVector"]))
    _write_document(actions, stale)
    invalidate_validity()
    # 3) záznam změn této verze (potřebuje kartu nové verze v indexu); starý záznam do té doby zůstává
    #    a smaže se, jen když ho tahle verze nenahradila
    if not zmeny_rag.on_ingest(filename, data, hashlib.sha1(data).hexdigest()) and changes_id in old_ids:
        _delete_ids([changes_id])
        stale.add(changes_id)
        invalidate_validity()
    return {"file": filename, "pages": len(doc.pages), "chunks": len(chunks) - (1 if card else 0),
            "replaced_chunks": len(old_ids), "removed_chunks": len(stale),
            "doc_type": doc.doc_type, "strategy": strategy or cfg.CHUNK_STRATEGY,
            "enrich": enrich_mode or cfg.ENRICH, "card": bool(card), "title": doc.title,
            "code": meta.get("code"), "meta_source": meta.get("_source")}


def reindex_all(*, strategy: str | None = None, size: int | None = None, overlap: int | None = None,
                enrich_mode: str | None = None, progress=None, recreate: bool = False,
                index: str | None = None, containers: list[str] | None = None) -> list[dict]:
    """Znovu zaindexuje všechny originály z Blob Storage – za provozu, postupně dokument po dokumentu.
    Index se nemaže: každý dokument se nejdřív celý připraví (úseky + embeddingy) a pak se vymění najednou
    – nové úseky i smazání starých v jednom požadavku (viz ingest). Uživatelé tak celou dobu vidí všechny dokumenty –
    hotové v nové podobě, zbylé ve staré. Nakonec se z indexu odeberou dokumenty, které už v úložišti nejsou.
    Použití: po změně chunkingu nebo obohacení.
    `recreate=True` – index nejdřív smazat a vytvořit znovu (jen při nekompatibilní změně schématu, např. jiná
    dimenze vektoru nebo analyzér; během přeindexování pak odpovědi vidí jen hotové dokumenty).
    `index` = který index (výchozí = výchozí index z registru), `containers` = z kterých kontejnerů vzít
    dokumenty (výchozí = kontejnery, které index už obsahuje; viz app/indexy.py).
    progress(done, total, current_file, results) – volitelné hlášení průběhu (úloha na pozadí v main.py)."""
    from . import indexy
    target = index or az.write_index()
    info = indexy.get(target) or {}
    conts = list(dict.fromkeys(containers or info.get("containers") or [az.BLOB_CONTAINER]))
    with az.use_write_index(target):
        results = _reindex(strategy, size, overlap, enrich_mode, progress, recreate, conts,
                           set(info.get("containers") or []) | set(conts))
    for c in conts:
        indexy.add_container(target, c)
    return results


def _reindex(strategy, size, overlap, enrich_mode, progress, recreate, conts: list[str], index_conts: set[str]) -> list[dict]:
    # WORKSHOP: takhle se porovnává chunking – změnit parametry, přeindexovat, pustit evaluaci
    #           (automaticky pro víc variant: python -m eval.sweep)
    from .chunking import SUPPORTED
    from .cu import IMAGE_TYPES
    # seznam souborů předem, aby šel hlásit celkový počet (např. stav synchronizace _rag-sync/… se přeskočí)
    # (interní složky aplikace začínají „_“ – _rag-meta/, _rag-zmeny/… – a nejsou dokumenty)
    items = [{**it, "name": az.make_source(c, it["name"])} for c in conts for it in az.list_blob_items(container=c)
             if it["name"].lower().endswith(SUPPORTED + IMAGE_TYPES) and not it["name"].startswith("_")]
    if recreate:
        log.warning("reindex: index se maže a staví znovu (recreate) – do dokončení není úplný")
        az.delete_index()
    ensure_index()
    results = []
    for i, item in enumerate(items):
        name = item["name"]
        if progress:
            progress(i, len(items), name, results)
        if i and cfg.REINDEX_PAUSE:
            time.sleep(cfg.REINDEX_PAUSE)             # nechat kapacitu AI Search / OpenAI dotazům uživatelů
        try:
            data, content_type, meta = az.download_blob(name)
            # typ dokumentu zadaný při nahrání je v metadatech blobu; jinak se odvodí z názvu
            results.append(ingest(name, data, content_type, strategy=strategy, size=size, overlap=overlap,
                                  doc_type=meta.get("doctype"), enrich_mode=enrich_mode, upload_original=False,
                                  version=item.get("etag")))
        except Exception as e:
            log.exception("reindex %s", name)
            results.append({"file": name, "error": str(e)})   # stará verze dokumentu v indexu zůstala
    if not recreate:
        results += _remove_orphans({it["name"] for it in items}, set(conts), index_conts)
    if progress:
        progress(len(items), len(items), None, results)
    return results


def _remove_orphans(names: set[str], scanned: set[str] | None = None, allowed: set[str] | None = None) -> list[dict]:
    """Po přeindexování za provozu odebere z indexu dokumenty, jejichž originál už v úložišti není
    (dřív to zařídilo smazání celého indexu): z prošlých kontejnerů (`scanned`) ty, které tam chybí,
    a dokumenty z kontejnerů, které index vůbec neobsahuje (`allowed`). S prázdným úložištěm nic nemaže."""
    scanned = scanned or {az.BLOB_CONTAINER}
    allowed = allowed or scanned
    if not names:
        log.warning("reindex: v úložišti nejsou žádné dokumenty – index ponechán beze změny")
        return []
    try:
        res = az.search({"search": "*", "top": 0, "facets": ["source,count:10000"]})
    except Exception as e:
        log.warning("reindex: seznam dokumentů v indexu nejde načíst: %s", e)
        return []
    out = []
    for f in res.get("@search.facets", {}).get("source", []):
        src = f["value"]
        cont = az.split_source(src)[0]
        if (cont in scanned and src not in names) or cont not in allowed:
            n = delete_source(src)
            log.info("reindex: %s už v úložišti není – odebráno %d úseků", src, n)
            out.append({"file": src, "orphan": True, "removed_chunks": n})
    return out


def list_documents(with_meta: bool = True) -> list[dict]:
    """Dokumenty v indexu: [{name, chunks, title, code, summary, owner, valid_from, keywords, …}].
    Počet úseků je bez karty dokumentu; metadata jsou z karty (u dokumentů zaindexovaných před zavedením
    karty chybí – doplní je tlačítko „Doplnit metadata“ nebo přeindexování)."""
    if not az.index_exists():
        return []
    _ensure_schema_once()
    res = az.search({"search": "*", "top": 0, "filter": "is_card ne true and is_changes ne true", "facets": ["source,count:1000"]})
    facets = res.get("@search.facets", {}).get("source", [])
    docs = {f["value"]: {"name": f["value"], "chunks": f["count"]} for f in facets}
    if with_meta:
        for card in _cards():
            if card["name"] in docs:
                docs[card["name"]].update({k: v for k, v in card.items() if k not in ("name", "score")})
        status = validity.compute(list(docs.values()))
        for name, st in status.items():
            docs[name]["validity"] = {**st, "label": validity.label(st)}
    return sorted(docs.values(), key=lambda d: d["name"].lower())


# =============================================================================
# Platnost předpisů (app/validity.py)
# =============================================================================

_validity: dict = {"at": 0.0, "map": {}}
_validity_lock = threading.Lock()


def _graph():
    """Graf vazeb (app/graph.py) je volitelný modul: ve verzi bez něj vrací None a přílohy / vazby v kontextu
    se vypnou. Jiná chyba při importu grafu se nepotlačí."""
    import importlib
    try:
        return importlib.import_module(f"{__package__}.graph")
    except ModuleNotFoundError as e:
        if e.name != f"{__package__}.graph":
            raise
        return None


def invalidate_validity() -> None:
    """Po změně dokumentů nebo karty se platnost spočítá znovu při dalším dotazu (a graf vazeb se postaví znovu)."""
    _validity["at"] = 0.0
    if graph := _graph():
        graph.invalidate()


def _source_scoped(filter: str | None) -> bool:
    """Je filtr omezený na jeden dokument (případně s jeho přílohami) – viz build_filter(source=…)?"""
    return (filter or "").startswith(("source eq", "search.in(source,"))


def validity_map() -> dict[str, dict]:
    """{název: stav platnosti} pro nahrazené a zatím neúčinné předpisy. Drží se RAG_VALIDITY_TTL sekund
    (1 dotaz na karty do indexu); při chybě se vrátí poslední známý stav."""
    if cfg.SUPERSEDED == "off":
        return {}
    with _validity_lock:
        if time.time() - _validity["at"] > cfg.VALIDITY_TTL:
            try:
                _ensure_schema_once()
                _validity["map"] = validity.compute(_cards())
            except Exception as e:                    # bez karet / bez indexu → nic neoznačovat
                log.warning("Platnost předpisů se nepodařilo spočítat: %s", e)
            _validity["at"] = time.time()
        return _validity["map"]


def validity_filter(filter: str | None, source: str | None = None) -> str | None:
    """RAG_SUPERSEDED=hide: k filtru přidá vyřazení nahrazených předpisů. Ne při dotazu na jeden dokument
    – kdo se výslovně ptá na starou verzi, má ji dostat (s varováním)."""
    if cfg.SUPERSEDED != "hide" or source or _source_scoped(filter):
        return filter
    old = [n for n, st in validity_map().items() if st["state"] == "superseded" and "|" not in n]
    if not old:
        return filter
    hide = f"not search.in(source, '{'|'.join(_quote(n) for n in old)}', '|')"
    return f"{hide} and ({filter})" if filter else hide


def mark_validity(hits: list[dict]) -> list[dict]:
    """Doplní k úryvkům `@validity` (nahrazený / zatím neúčinný předpis)."""
    status = validity_map()
    for h in hits:
        if h.get("source") in status:
            h["@validity"] = status[h["source"]]
    return hits


def _card_to_doc(h: dict) -> dict:
    """Úsek karty z indexu → položka seznamu dokumentů."""
    try:
        meta = json.loads(h.get("doc_meta") or "{}")
    except ValueError:
        meta = {}
    return {"name": h["source"], "title": meta.get("title") or h.get("title"), "code": h.get("doc_code") or "",
            "summary": meta.get("summary") or "", "scope": meta.get("scope") or "",
            "owner": h.get("doc_owner") or "", "approved_by": meta.get("approved_by") or "",
            "valid_from": (h.get("valid_from") or "")[:10], "version": meta.get("version") or "",
            "replaces": meta.get("replaces") or [], "keywords": h.get("doc_keywords") or [],
            "doc_type": h.get("doc_type"), "meta_source": meta.get("source") or "",
            "abbreviations": meta.get("abbreviations") or {},
            "score": h.get("@search.rerankerScore") or h.get("@search.score")}


def _cards(filter: str | None = None) -> list[dict]:
    flt = " and ".join(p for p in ["is_card eq true", filter] if p)
    res = az.search({"search": "*", "filter": flt, "select": CARD_SELECT, "top": 1000})
    return [_card_to_doc(h) for h in res.get("value", [])]


# =============================================================================
# Zkratky (slovník z karet dokumentů, app/doc_meta.py)
# =============================================================================

_glossary: dict = {"at": 0.0, "map": {}}
_glossary_lock = threading.Lock()


def glossary() -> dict[str, list[dict]]:
    """{zkratka: [{"meaning", "sources": [dokumenty]}]} ze všech karet. Stejná zkratka může mít v různých
    dokumentech různý význam – pak je víc položek. Drží se RAG_ABBR_TTL sekund (1 dotaz na karty)."""
    with _glossary_lock:
        if time.time() - _glossary["at"] > cfg.ABBR_TTL:
            try:
                _ensure_schema_once()
                out: dict[str, dict[str, list[str]]] = {}
                for card in _cards():
                    for a, m in (card.get("abbreviations") or {}).items():
                        out.setdefault(a, {}).setdefault(m, []).append(card["name"])
                _glossary["map"] = {a: sorted(({"meaning": m, "sources": s} for m, s in ms.items()),
                                              key=lambda x: -len(x["sources"])) for a, ms in out.items()}
            except Exception as e:                       # bez karet / bez indexu → bez zkratek
                log.warning("Slovník zkratek se nepodařilo načíst: %s", e)
            _glossary["at"] = time.time()
        return _glossary["map"]


def invalidate_glossary() -> None:
    _glossary["at"] = 0.0


def _meanings(abbr: str, gl: dict, prefer: set[str] | None = None, limit: int = 2) -> list[str]:
    """Významy zkratky; přednost má význam z dokumentů v `prefer` (ze kterých je úryvek)."""
    items = gl.get(abbr) or []
    if prefer:
        items = sorted(items, key=lambda x: not (prefer & set(x["sources"])))
    return [x["meaning"] for x in items[:limit]]


def expand_query(query: str) -> tuple[str, dict[str, list[str]]]:
    """K dotazu připíše význam zkratek, které obsahuje: „Kdo schvaluje SeMS?“ →
    „Kdo schvaluje SeMS? (SeMS = Security Management System)“. A naopak, když dotaz obsahuje plné znění
    („security management system“), připíše zkratku – fulltext pak najde úseky, kde je jen zkratka.
    Bez volání modelu. Vrací (dotaz, {zkratka: [významy]})."""
    gl = glossary() if cfg.ABBR_EXPAND and query and query.strip() != "*" else {}
    if not gl:
        return query, {}
    flat = {a: items[0]["meaning"] for a, items in gl.items()}
    found = {a: _meanings(a, gl) for a in doc_meta.abbreviations_in(query, flat)}
    ql = query.lower()
    for a, items in gl.items():                          # plné znění v dotazu → přidat zkratku
        if a not in found and any(len(x["meaning"]) >= 8 and x["meaning"].lower() in ql for x in items):
            found[a] = []
    if not found:
        return query, {}
    parts = [f"{a} = {' / '.join(ms)}" if ms else a for a, ms in list(found.items())[:6]]
    return f"{query} ({'; '.join(parts)})", found


def abbreviations_for_hits(hits: list[dict], limit: int = 25) -> dict[str, str]:
    """Zkratky použité v úryvcích s významem (podle dokumentu úryvku) – pro model, ať je umí vysvětlit."""
    gl = glossary() if cfg.ABBR_PROMPT else {}
    if not gl or not hits:
        return {}
    flat = {a: items[0]["meaning"] for a, items in gl.items()}
    out: dict[str, str] = {}
    for h in hits:
        if h.get("is_card"):
            continue
        for a in doc_meta.abbreviations_in(h.get("parent") or h.get("content") or "", flat):
            if a not in out:
                out[a] = _meanings(a, gl, {h.get("source")}, 1)[0]
            if len(out) >= limit:
                return out
    return out


def search_documents(query: str | None = None, *, top: int = 20, doc_type: str | None = None,
                     odata: str | None = None, mode: str | None = None) -> list[dict]:
    """Vyhledávání DOKUMENTŮ (ne úseků) podle karty z úvodní strany: název, číslo, o čem dokument je,
    rozsah platnosti, garant, klíčová slova. Prohledávají se jen karty (`is_card eq true`), takže každý
    dokument je ve výsledku nejvýš jednou. Bez dotazu vrátí všechny karty (katalog).
    📖 Filtry: https://learn.microsoft.com/azure/search/search-filters"""
    if not az.index_exists():
        return []
    _ensure_schema_once()
    flt = build_filter(doc_type=doc_type, odata=odata)
    if not (query or "").strip():
        return sorted(_cards(flt), key=lambda d: (d["code"] or d["title"] or d["name"]).lower())
    full = " and ".join(p for p in ["is_card eq true", flt] if p)
    hits, _ = search(query, mode=mode, top_k=top, filter=full, select=CARD_SELECT)
    return [_card_to_doc(h) for h in hits]


def update_meta(source: str, meta: dict) -> dict:
    """Zapíše kartu dokumentu do indexu bez přeindexování: pole doc_code/doc_owner/… u všech úseků (merge)
    a nová karta (1 embedding). Kontext úseků (embeddingy) se změní až přeindexováním dokumentu.
    Zapisuje do všech indexů, kam dokument patří (app/indexy.py)."""
    from . import indexy
    res = indexy.per_source(source, lambda: _update_meta_one(source, meta))
    ok = [r for _, r in res if not isinstance(r, Exception)]
    if not ok:
        raise res[0][1]
    return {**ok[0], "indexes": [i for i, r in res if not isinstance(r, Exception)]}


def _update_meta_one(source: str, meta: dict) -> dict:
    _ensure_schema_once()
    rows, skip = [], 0
    while True:
        res = az.search({"search": "*", "filter": f"source eq '{_quote(source)}' and is_card ne true",
                         "select": "id,title,doc_type,date", "top": 1000, "skip": skip})
        batch = res.get("value", [])
        rows += batch
        skip += len(batch)
        if len(batch) < 1000:
            break
    if not rows:
        raise ValueError(f"Dokument {source} není v indexu")
    fields = doc_meta.index_fields(meta)
    fields.pop("doc_meta")
    actions = [{"@search.action": "merge", "id": d["id"], **fields,
                **({"title": meta["title"]} if meta.get("title") else {})} for d in rows]
    for i in range(0, len(actions), 500):
        az.index_documents(actions[i:i + 500])
    first = rows[0]
    doc = Document(source=source, pages=[], title=meta.get("title") or first.get("title") or source,
                   doc_type=first.get("doc_type"), date=first.get("date"), meta=meta)
    card = doc_meta.card_chunk(doc, meta) if cfg.DOC_CARD else None
    if card:
        index_chunks(doc, [card])
    else:
        az.index_documents([{"@search.action": "delete", "id": _doc_key(source, doc_meta.CARD_CHUNK)}])
    return {"file": source, "chunks": len(rows), "card": bool(card)}


def refresh_meta(source: str | None = None, *, mode: str | None = None, force: bool = False) -> list[dict]:
    """Doplní / obnoví karty dokumentů v indexu z originálů v úložišti (bez nového chunkingu a embeddingů úseků).
    `source` = jen jeden dokument; `force` = znovu zavolat model, i když je karta uložená v _rag-meta/."""
    names = [source] if source else [d["name"] for d in list_documents(with_meta=False)]
    out = []
    for name in names:
        try:
            data, _, blob_meta = az.download_blob(name)
            doc = extract(name, data, doc_type=blob_meta.get("doctype"))
            meta = doc_meta.extract_meta(doc, data, mode, force=force)
            doc_meta.apply(doc, meta)
            out.append({**update_meta(name, meta), "code": meta.get("code"), "title": doc.title,
                        "meta_source": meta.get("_source")})
        except Exception as e:
            log.exception("refresh meta %s", name)
            out.append({"file": name, "error": str(e)[:300]})
    return out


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
        # dotaz na předpis prohledá i jeho přílohy (samostatné soubory, app/graph.py) – jen z cache grafu
        graph = _graph()
        family = ([s for s in graph.related_sources(source) if "|" not in s]
                  if graph and graph.WITH_ATTACHMENTS else [source])
        parts.append(f"search.in(source, '{'|'.join(_quote(s) for s in family)}', '|')" if len(family) > 1
                     else f"source eq '{_quote(source)}'")
    if doc_type:
        parts.append(f"doc_type eq '{_quote(doc_type)}'")
    if odata:
        parts.append(f"({odata})")
    return " and ".join(parts) or None


def search(query: str, mode: str | None = None, top_k: int | None = None, filter: str | None = None,
           *, vector_weight: float | None = None, min_reranker_score: float | None = None,
           select: str | None = None, keywords: str | None = None) -> tuple[list[dict], str]:
    """Vyhledá úryvky. Vrací (úryvky, skutečně použitý režim).

    mode: keyword  – jen fulltext (BM25): přesná slova, čísla, kódy, jména
          vector   – jen vektorová podobnost: význam, synonyma, jiná formulace
          hybrid   – fulltext + vektor sloučené přes RRF (Reciprocal Rank Fusion)
          hybrid_semantic – hybrid + sémantický reranker (top 50 přeseřadí jazykový model);
                            když není k dispozici (kvóta free tieru), spadne na hybrid
    vector_weight: váha vektorové části v RRF (1 = rovnocenné, 2 = vektor dvakrát důležitější)
    min_reranker_score: úryvky se skóre rerankeru (0–4) pod prahem se zahodí (jen hybrid_semantic)
    keywords: jiný text pro fulltext (BM25), např. klíčová slova z optimize_query(); vektor a semantic
              reranker dál dostanou `query` (celou větu), aby se nepoškodilo hledání podle významu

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

    _ensure_schema_once()
    query, expanded = expand_query(query)               # zkratky ↔ plné znění (RAG_ABBR_EXPAND)
    if expanded:
        log.info("Zkratky v dotazu: %s", json.dumps(expanded, ensure_ascii=False))
    text = query
    if keywords and keywords.strip() and keywords.strip() != query.strip():
        text, _ = expand_query(keywords)
    body: dict = {"select": select or SELECT, "top": top_k}
    if filter:
        body["filter"] = filter
    if mode in ("keyword", "hybrid", "hybrid_semantic"):
        body["search"] = text
    if mode in ("vector", "hybrid", "hybrid_semantic"):
        k = top_k if mode == "vector" else max(cfg.VECTOR_K, top_k)
        vq = {"kind": "vector", "vector": az.embed_query(query), "fields": "contentVector", "k": k}
        if mode != "vector" and weight != 1.0:
            vq["weight"] = weight
        body["vectorQueries"] = [vq]

    if mode == "hybrid_semantic":
        try:
            sem = {"queryType": "semantic", "semanticConfiguration": "default"}
            if text != query:
                sem["semanticQuery"] = query        # reranker čte celou otázku, ne seznam klíčových slov
            hits = az.search({**body, **sem}).get("value", [])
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


OPTIMIZE_PROMPT = """Uprav dotaz zaměstnance letiště pro fulltextové vyhledávání ve vnitřních předpisech (směrnice, příkazy, provozní postupy).
- Oprav překlepy a hovorové tvary, chybějící diakritiku doplň.
- Zachovej všechna podstatná slova, čísla, kódy předpisů, názvy míst, rolí a útvarů.
- Přidej úřední výrazy a synonyma, kterými se to v předpisech nejspíš píše (např. „auto“ → „vozidlo“,
  „propustka“ → „identifikační průkaz“), a rozepiš zkratky, pokud je znáš jistě.
- Vynech výplňová slova (jak, prosím, můžu, chci vědět…).
Na dotaz neodpovídej a nic si nevymýšlej. Vrať jen jeden řádek klíčových slov a krátkých frází oddělených mezerou, nic dalšího."""


def optimize_query(query: str) -> str:
    """Dotaz → klíčová slova pro fulltext (oprava překlepů, synonyma, úřední výrazy). Běží u každé otázky,
    navazující i nové; dostane už samostatný dotaz (po případném doplnění z konverzace). Při chybě vrací dotaz."""
    try:
        out = az.chat([{"role": "system", "content": prompty.get("optimize")},
                       {"role": "user", "content": f"DOTAZ: {query}"}],
                      max_completion_tokens=400, deployment=az.REWRITE_DEPLOYMENT or az.JUDGE_DEPLOYMENT or None)
    except Exception as e:
        log.warning("Úprava dotazu na klíčová slova selhala: %s", e)
        return query
    out = " ".join((out or "").split()).strip().strip('"„“')
    return out[:500] or query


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
    """Jak se otázka vyloží pro vyhledávání: {"query", "follow_up", "rewritten", "reason", "method", "scoped"}.
    `rewritten` = dotaz do vyhledávání se liší od otázky (chat ho pak ukáže).
    První otázka konverzace se nikdy nepřepisuje (bez volání modelu)."""
    out = _interpret_question(question, history, mode)
    out["rewritten"] = out["query"].strip() != question.strip()
    return out


def _interpret_question(question: str, history: list[dict] | None, mode: str) -> dict:
    prev_q = next((m["content"] for m in reversed(history or []) if m.get("role") == "user"), "")
    info = {"query": question, "follow_up": False, "reason": "", "method": "-", "scoped": []}
    if not prev_q:
        return info
    if mode == "auto":
        try:
            raw = az.chat([{"role": "system", "content": prompty.get("followup_detect")},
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
    out = az.chat([{"role": "system", "content": prompty.get("rewrite")},
                   {"role": "user", "content": f"KONVERZACE:\n{_conversation(history)}\n\nPOSLEDNÍ OTÁZKA: {question}"}],
                  max_completion_tokens=500).strip().strip('"')
    return out or question


def multi_queries(question: str, history: list[dict] | None = None, n: int | None = None) -> list[str]:
    """Víc formulací téhož dotazu (multi-query). Původní otázka je vždy první."""
    n = n or cfg.MULTI_QUERY_COUNT
    raw = az.chat([{"role": "system", "content": prompty.get("multi").format(n=n)},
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


_MENTIONS_ATTACHMENT = re.compile(r"(?i)\bp[řr][íi]lo[hz]")


def expand_attachments(query: str, hits: list[dict], params: dict, max_extra: int | None = None) -> tuple[list[dict], int]:
    """K výsledkům, které zmiňují přílohu („postupujte podle přílohy č. 2“), přidá nejlepší úryvky z příloh
    jejich předpisu, pokud jsou přílohy samostatné soubory (graf vazeb, app/graph.py) a mezi výsledky ještě nejsou.
    Jeden dotaz navíc, nejvýš `max_extra` úryvků (RAG_EXPAND_ATTACHMENTS), na konec seznamu s příznakem `@explore`.
    Bez grafu v paměti se nic nepřidá (graf se postaví na pozadí); bez modulu grafu taky ne."""
    graph = _graph()
    if graph is None:
        return hits, 0
    max_extra = graph.ATTACH_EXTRA if max_extra is None else max_extra
    if max_extra <= 0 or not hits:
        return hits, 0
    have = {h["source"] for h in hits}
    targets: dict[str, int] = {}                              # příloha → číslo výsledku, který na ni vede
    for i, h in enumerate(hits, 1):
        if h.get("is_card") or not _MENTIONS_ATTACHMENT.search(_context_text(h)):
            continue
        for s in graph.attachments_of(h["source"]):
            if s not in have and "|" not in s:
                targets.setdefault(s, i)
    if not targets:
        return hits, 0
    flt = f"search.in(source, '{'|'.join(_quote(s) for s in targets)}', '|') and is_card ne true and is_changes ne true"
    try:
        found, _ = search(query, **{**params, "top_k": max_extra, "filter": flt})
    except Exception as e:
        log.warning("Úryvky z příloh se nepodařilo dohledat: %s", e)
        return hits, 0
    ids = {h["id"] for h in hits}
    extra = []
    for h in found[:max_extra]:
        if h["id"] in ids or h["source"] not in targets:
            continue
        n = targets[h["source"]]
        label = hits[n - 1].get("doc_code") or hits[n - 1]["source"]
        extra.append({**h, "@explore": f"příloha předpisu {label} – výsledek [{n}] na přílohu odkazuje"})
    return hits + extra, len(extra)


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
        if h.get("chunk") is None or h.get("is_card") or h.get("is_changes"):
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
        raw = az.chat([{"role": "system", "content": prompty.get("rerank")},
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


# =============================================================================
# Průchod celým dokumentem („Ptát se jen v tomto dokumentu“)
# =============================================================================

DOC_SCAN_PROMPT = """Procházíš VŠECHNY úseky jednoho dokumentu (směrnice, provozního řádu nebo technického návodu)
a hledáš všechno, co je potřeba k úplné odpovědi na OTÁZKU uživatele. Úseky jsou očíslované [n] a jdou v pořadí,
v jakém jsou v dokumentu (může jít jen o jednu část dokumentu).
Každému úseku, který k odpovědi přispívá, dej skóre:
3 = obsahuje přímou odpověď nebo její část (hodnotu, lhůtu, odpovědnou osobu, krok postupu, položku výčtu),
2 = obsahuje podmínku, výjimku, definici nebo odkaz, bez kterého by odpověď nebyla úplná nebo správná,
1 = týká se tématu, ale k odpovědi nic nepřidává.
Nesouvisející úseky vynech. Ptá-li se otázka na výčet („všechny“, „jaké jsou“, „kdy všude“), zahrň každý úsek
s položkou výčtu – i když se položky opakují v různých článcích.
Ke každému uvedenému úseku napiš „vytah“: co přesně v něm k otázce je (nejvýš 30 slov, věcně, čísla a názvy z textu).
Vrať pouze JSON {"useky": [{"n": 4, "skore": 3, "vytah": "…"}]}. Když nic nesouvisí, vrať {"useky": []}."""

_SCAN_OVERHEAD_TOKENS = 1500           # systémový prompt + otázka + rezerva na dávku


def document_chunks(source: str) -> list[dict]:
    """Všechny úseky jednoho dokumentu v pořadí, v jakém jsou v dokumentu."""
    out: list[dict] = []
    while True:
        res = az.search({"search": "*", "filter": f"source eq '{_quote(source)}'", "select": SELECT,
                         "top": 1000, "skip": len(out)})
        batch = res.get("value", [])
        out.extend(batch)
        if len(batch) < 1000:
            break
    return sorted(out, key=lambda h: (h.get("chunk") is None, h.get("chunk") or 0))


def _scan_batches(chunks: list[dict], budget: int) -> tuple[list[list[tuple[int, str]]], int]:
    """Rozdělí očíslované úseky do dávek po nejvýš `budget` tokenech. Vrací (dávky, tokeny celkem)."""
    from . import tokens
    batches: list[list[tuple[int, str]]] = [[]]
    used = total = 0
    for i, h in enumerate(chunks, 1):
        text = f"[{i}] (strana {h.get('page')})\n{h.get('content') or ''}"
        n = tokens.count(text) + 4
        total += n
        if batches[-1] and used + n > budget:
            batches.append([])
            used = 0
        batches[-1].append((i, text))
        used += n
    return [b for b in batches if b], total


def _scan_batch(question: str, batch: list[tuple[int, str]], title: str) -> dict[int, tuple[float, str]]:
    """Jedno extrakční volání nad dávkou úseků → {číslo úseku: (skóre, výtah)}. Chyba se propaguje."""
    passages = "\n\n".join(text for _, text in batch)
    span = f"úseky {batch[0][0]}–{batch[-1][0]}"
    raw = az.chat([{"role": "system", "content": prompty.get("doc_scan")},
                   {"role": "user", "content": f"DOKUMENT: {title} ({span})\n\nOTÁZKA: {question}\n\nÚSEKY:\n{passages}"}],
                  max_completion_tokens=8000)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(m.group(0)) if m else None
    if not isinstance(data, dict) or not isinstance(data.get("useky"), list):
        raise ValueError(f"nečitelná odpověď extrakce: {raw[:200]!r}")
    allowed = {n for n, _ in batch}
    out: dict[int, tuple[float, str]] = {}
    for item in data["useky"]:
        try:
            n, score = int(item.get("n")), float(item.get("skore", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if n in allowed:
            out[n] = (score, str(item.get("vytah") or "")[:400])
    return out


def doc_scan(question: str, source: str, *, min_score: int | None = None,
             answer_tokens: int | None = None, max_calls: int | None = None) -> tuple[list[dict] | None, dict]:
    """Projde VŠECHNY úseky jednoho dokumentu a vytáhne ty, které k otázce patří (map → výběr).

    1. načte všechny úseky dokumentu z indexu (bez vyhledávání) a spočítá jejich tokeny,
    2. vejdou-li se do DOC_SCAN_MAX_CALLS dávek po DOC_SCAN_BATCH_TOKENS, pošle každou dávku chat modelu
       (paralelně) – model ke každému souvisejícímu úseku vrátí skóre 0–3 a krátký výtah,
    3. ponechá úseky se skóre ≥ min_score, nejlepší napřed, dokud se vejdou do `answer_tokens`,
       a seřadí je podle pořadí v dokumentu → z nich se odpoví (citace [n] fungují jako obvykle).

    Vrací (úseky, info). Úseky None = průchod se neprovedl (dokument je moc velký, není v indexu,
    nebo extrakce selhala) → volající použije běžné vyhledávání. Prázdný seznam = dokument byl prošlý
    celý a nic k otázce v něm není.
    """
    from concurrent.futures import ThreadPoolExecutor
    from . import tokens
    min_score = cfg.DOC_SCAN_MIN_SCORE if min_score is None else min_score
    answer_tokens = answer_tokens or cfg.DOC_SCAN_ANSWER_TOKENS
    max_calls = cfg.DOC_SCAN_MAX_CALLS if max_calls is None else max_calls
    info: dict = {"source": source, "status": "skipped"}
    chunks = document_chunks(source)
    if not chunks:
        info["reason"] = "dokument v indexu nemá žádné úseky"
        return None, info
    budget = max(cfg.DOC_SCAN_BATCH_TOKENS - _SCAN_OVERHEAD_TOKENS, 1000)
    batches, total = _scan_batches(chunks, budget)
    info.update(chunks=len(chunks), tokens=total, calls=len(batches))
    if len(batches) > max_calls:
        info.update(status="too_large", reason=f"dokument má ~{total:,} tokenů – na průchod by bylo potřeba "
                    f"{len(batches)} volání (limit {max_calls})".replace(",", " "))
        log.info("Průchod dokumentem %s: %s", source, info["reason"])
        return None, info
    title = chunks[0].get("title") or source
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(cfg.DOC_SCAN_PARALLEL, len(batches)))) as pool:
            ctx = contextvars.copy_context()         # počítadlo tokenů platí i ve vláknech (každé vlastní kopie)
            parts = list(pool.map(lambda b: ctx.copy().run(_scan_batch, question, b, title), batches))
    except Exception as e:
        log.warning("Průchod dokumentem %s selhal, používám vyhledávání: %s", source, e)
        info.update(status="error", reason=f"extrakce selhala: {str(e)[:200]}")
        return None, info
    found: dict[int, tuple[float, str]] = {}
    for p in parts:
        found.update(p)
    relevant = sorted((n for n, (s, _) in found.items() if s >= min_score), key=lambda n: (-found[n][0], n))
    picked, used_tokens = [], 0
    for n in relevant:
        t = tokens.count(_context_text(chunks[n - 1]))
        if picked and used_tokens + t > answer_tokens:
            continue
        picked.append(n)
        used_tokens += t
    hits = [{**chunks[n - 1], "@llm_score": found[n][0], "@extract": found[n][1], "@doc_scan": True}
            for n in sorted(picked)]
    info.update(status="ok", relevant=len(relevant), used=len(hits), dropped=len(relevant) - len(hits),
                answer_tokens=used_tokens)
    log.info("Průchod dokumentem %s: %d úseků (~%d tokenů), %d volání → %d relevantních, %d do odpovědi",
             source, len(chunks), total, len(batches), len(relevant), len(hits))
    return hits, info


def _scan_label(info: dict) -> str:
    calls = info.get("calls", 0)
    s = f"celý dokument ({info.get('chunks')} úseků, {calls} {'průchod' if calls == 1 else 'průchody' if calls < 5 else 'průchodů'}) " \
        f"→ {info.get('relevant', 0)} relevantních"
    return s + (f", do odpovědi {info['used']} (limit délky)" if info.get("dropped") else "")


# =============================================================================
# Dohledání okolí (adaptivní rozšíření kontextu)
# =============================================================================
# Na rozdíl od expand_neighbors (vždy ±N u prvních úseků) se okolí dohledává jen tam, kde je k tomu důvod:
#   a) úsek vypadá useknutý (končí dvojtečkou, čárkou, předložkou, uprostřed věty / začíná malým písmenem)
#      → přidat následující / předchozí úsek, a když je i ten useknutý, pokračovat (nejvýš EXPLORE_MAX_STEPS),
#   b) (režim llm) model posoudí, jestli úryvky stačí. Když ne:
#      – „pokracovani“: odpověď pravděpodobně pokračuje za hranicí úseku → projít sousední úseky,
#      – „jinde_v_dokumentu“: dokument je správný, ale úryvek je o něčem podobném (SEVER místo JIH)
#        → v tomtéž dokumentu dohledat, co chybí (celý průchod, když je malý; jinak hledání s filtrem).
#      Pak se posouzení zopakuje (nejvýš EXPLORE_ROUNDS kol), dokud model neřekne, že úryvky stačí.

EXPLORE_PROMPT = """Posuzuješ, jestli ÚRYVKY z dokumentů stačí k úplné a správné odpovědi na OTÁZKU uživatele.
Pozor na podobné, ale jiné věci: jiné parkoviště, jiná zóna, jiná budova, jiné zařízení, jiná skupina osob,
jiné období (např. otázka na parkoviště JIH, úryvek je o parkovišti SEVER) – takový úryvek odpověď NEOBSAHUJE.
Pozor i na stejné slovo v jiném významu: otázka na „zelenou IDC“ (barva průkazu) × úryvek o místech „označených
ZELENÁ“ (parkování) – takový úryvek ani jeho dokument s otázkou nesouvisí, NEUVÁDĚJ ho v „jinde_v_dokumentu“.
Krátká otázka na věc (např. „zelená IDC?“), na kterou úryvek odpovídá řádkem tabulky nebo výčtu (co věc znamená,
k čemu opravňuje), je „uplna“ – nehledej k ní další „význam“ nebo definici jinde.
Úryvky označené „⚠ nahrazeno“ jsou ze starší verze předpisu – do „jinde_v_dokumentu“ je nedávej.
Vrať pouze JSON:
{"stav": "uplna" | "castecna" | "jiny_objekt" | "nic",
 "pokracovani": [čísla úryvků, které jsou useknuté nebo končí výčtem/postupem, jehož pokračování v dokumentu
                 (předchozí či následující text) pravděpodobně obsahuje chybějící informaci],
 "jinde_v_dokumentu": [čísla úryvků ze SPRÁVNÉHO dokumentu, který se tématem hodí, ale hledaná konkrétní věc
                       v úryvku není – má smysl ji hledat jinde v tomtéž dokumentu],
 "hledat": "krátký dotaz na to, co chybí (např. 'parkoviště JIH vjezd'), nebo prázdný řetězec",
 "duvod": "do 15 slov"}
"uplna" = úryvky obsahují odpověď, nic nedohledávej (prázdné seznamy). "nic" = úryvky s otázkou nesouvisí."""

_CUT_END = re.compile(r"(?:[:,;(\-–—/]|\b(?:a|i|nebo|či|že|aby|který|která|které|kteří|pro|na|v|ve|s|se|k|ke|o|do|"
                      r"z|ze|za|po|při|od|u|tj|např|zejména|následující\w*|tyto|takto|viz))\s*$", re.I)
_END_OK = re.compile(r"[.!?…)\]\"“”»]\s*$")


def looks_cut(text: str) -> tuple[bool, bool]:
    """(useknutý konec, useknutý začátek) – levný odhad bez modelu.
    Konec: dvojtečka/čárka/spojka/předložka na konci, nebo poslední řádek bez koncové interpunkce (delší než
    nadpis). Začátek: první znak je malé písmeno (úsek začíná uprostřed věty)."""
    t = (text or "").strip()
    if not t:
        return False, False
    last = t.rsplit("\n", 1)[-1].strip()
    end = bool(_CUT_END.search(t)) or (len(last) > 60 and not _END_OK.search(last))
    first = t.lstrip("•-–*0123456789.) \t")[:1]
    return end, bool(first) and first.islower()


def _fetch_ids(ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    return {d["id"]: d for d in az.search({"search": "*", "filter": f"search.in(id, '{','.join(ids)}', ',')",
                                           "select": SELECT, "top": len(ids)}).get("value", [])}


def _walk(hits: list[dict], anchors: dict[int, set[str]], steps: int, limit: int, reason: str,
          follow_cut: bool) -> tuple[list[dict], int]:
    """Projde okolí úseků `anchors` ({pořadí v hits: {"next", "prev"}}) po jednom kroku, nejvýš `steps` kroků
    daleko. S follow_cut=True se v daném směru pokračuje, jen když je i nalezený soused useknutý.
    Sousedé se vkládají hned před/za svůj úsek (souvislý text). Vrací (nové hits, počet přidaných)."""
    have = {h["id"] for h in hits}
    before: dict[int, list[dict]] = {}
    after: dict[int, list[dict]] = {}
    frontier = {(r, d): hits[r] for r, dirs in anchors.items() for d in dirs
                if hits[r].get("chunk") is not None and not hits[r].get("is_card") and not hits[r].get("is_changes")}
    added = 0
    for _ in range(steps):
        want: dict[str, tuple[int, str]] = {}
        for (r, d), h in frontier.items():
            idx = h["chunk"] + (1 if d == "next" else -1)
            nid = _doc_key(h["source"], idx)
            if idx >= 0 and nid not in have and nid not in want:
                want[nid] = (r, d)
        want = dict(list(want.items())[:max(0, limit - added)])
        found = _fetch_ids(list(want))
        frontier = {}
        for nid, (r, d) in want.items():
            if nid not in found:
                continue                                  # začátek/konec dokumentu
            doc = {**found[nid], "@explore": f"{'další' if d == 'next' else 'předchozí'} úsek k [{r + 1}] – {reason}"}
            have.add(nid)
            added += 1
            (after if d == "next" else before).setdefault(r, []).append(doc)
            end_cut, start_cut = looks_cut(doc.get("content") or "")
            if not follow_cut or (end_cut if d == "next" else start_cut):
                frontier[(r, d)] = doc
        if not frontier or added >= limit:
            break
    out: list[dict] = []
    for r, h in enumerate(hits):
        out += list(reversed(before.get(r, [])))
        out.append(h)
        out += after.get(r, [])
    return out, added


def _explore_judge(question: str, hits: list[dict]) -> dict:
    raw = az.chat([{"role": "system", "content": prompty.get("explore")},
                   {"role": "user", "content": f"OTÁZKA: {question}\n\nÚRYVKY:\n{context_block(hits, question)}"}],
                  max_completion_tokens=2000)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(m.group(0)) if m else None
    if not isinstance(data, dict) or "stav" not in data:
        raise ValueError(f"nečitelná odpověď posouzení: {raw[:200]!r}")

    def nums(key: str) -> list[int]:
        out = []
        for v in data.get(key) or []:
            try:
                if 1 <= int(v) <= len(hits) and int(v) - 1 not in out:
                    out.append(int(v) - 1)
            except (TypeError, ValueError):
                pass
        return out
    return {"stav": str(data.get("stav")), "pokracovani": nums("pokracovani"),
            "jinde": nums("jinde_v_dokumentu"), "hledat": str(data.get("hledat") or "").strip()[:200],
            "duvod": str(data.get("duvod") or "")[:150]}


def _search_in_document(question: str, query: str, source: str, have: set[str], limit: int) -> tuple[list[dict], str]:
    """Dohledání v jednom (správném) dokumentu: malý dokument se projde celý, jinak hledání s filtrem."""
    scan_hits = None
    if cfg.EXPLORE_SCAN_CALLS > 0:
        scan_hits, _ = doc_scan(f"{question}\n(hledej hlavně: {query})" if query else question, source,
                                max_calls=cfg.EXPLORE_SCAN_CALLS)
    if scan_hits is not None:
        new = [h for h in scan_hits if h["id"] not in have][:limit]
        return [{**h, "@explore": f"průchod dokumentem – {h.get('@extract') or query}"} for h in new], "celý dokument"
    found, _ = search(query or question, top_k=limit + len(have), filter=build_filter(source=source))
    new = [h for h in found if h["id"] not in have][:limit]
    return [{**h, "@explore": f"hledáno v dokumentu: „{query or question}“"} for h in new], "hledání v dokumentu"


def explore(question: str, hits: list[dict], mode: str | None = None) -> tuple[list[dict], dict]:
    """Dohledá okolí nalezených úseků, kde to dává smysl (viz komentář nad EXPLORE_PROMPT).
    mode: off | cut (jen useknuté úseky, bez modelu) | llm (useknuté + posouzení modelem, max EXPLORE_ROUNDS kol).
    Vrací (úryvky, info {"mode", "added", "rounds": [...]}). Chyba modelu nic nerozbije – vrátí se, co je."""
    mode = mode or cfg.EXPLORE
    if mode not in cfg.EXPLORE_MODES:
        raise ValueError(f"Neznámý režim dohledání okolí: {mode}")
    info: dict = {"mode": mode, "added": 0, "rounds": []}
    if mode == "off" or not hits:
        return hits, info
    budget = cfg.EXPLORE_MAX_EXTRA
    # a) useknuté úseky – zdarma, bez modelu
    anchors: dict[int, set[str]] = {}
    for r, h in enumerate(hits[:cfg.EXPLORE_TOP]):
        end_cut, start_cut = looks_cut(h.get("content") or "")
        dirs = ({"next"} if end_cut else set()) | ({"prev"} if start_cut else set())
        if dirs:
            anchors[r] = dirs
    if anchors:
        hits, n = _walk(hits, anchors, cfg.EXPLORE_MAX_STEPS, budget, "useknutý text", follow_cut=True)
        info["added"] += n
        info["rounds"].append({"kind": "useknuté", "added": n})
    if mode != "llm":
        return hits, info
    # b) posouzení modelem, nejvýš EXPLORE_ROUNDS kol
    for _ in range(cfg.EXPLORE_ROUNDS):
        if info["added"] >= budget:
            break
        mark_validity(hits)          # posouzení pak vidí „⚠ nahrazeno“ u úryvků ze starých verzí
        try:
            j = _explore_judge(question, hits)
        except Exception as e:
            log.warning("Dohledání okolí: posouzení selhalo: %s", e)
            info["rounds"].append({"kind": "model", "error": str(e)[:200]})
            break
        rnd = {"kind": "model", "stav": j["stav"], "duvod": j["duvod"], "hledat": j["hledat"], "added": 0}
        info["rounds"].append(rnd)
        if j["stav"] in ("uplna", "nic"):
            break
        if j["pokracovani"]:
            hits, n = _walk(hits, {r: {"next", "prev"} for r in j["pokracovani"]}, cfg.EXPLORE_MAX_STEPS,
                            budget - info["added"], "model: odpověď může pokračovat", follow_cut=False)
            rnd["added"] += n
            info["added"] += n
        sources = list(dict.fromkeys(hits[r]["source"] for r in j["jinde"]
                                     if r < len(hits) and not hits[r].get("is_card") and not hits[r].get("is_changes")))
        # nahrazený předpis neprocházet – dohledané úseky ze staré verze odpověď jen matou
        status = validity_map()
        if old := [s for s in sources if status.get(s, {}).get("state") == "superseded"]:
            rnd["skipped_superseded"] = old
            sources = [s for s in sources if s not in old]
        for src in sources[:cfg.EXPLORE_MAX_DOCS]:
            left = budget - info["added"]
            if left <= 0:
                break
            new, how = _search_in_document(question, j["hledat"], src, {h["id"] for h in hits}, min(left, 4))
            hits = hits + new
            rnd["added"] += len(new)
            info["added"] += len(new)
            rnd.setdefault("documents", []).append({"source": src, "how": how, "added": len(new)})
        if rnd["added"] == 0:
            break                                         # nic nového → další kolo nemá smysl
    log.info("Dohledání okolí (%s): +%d úseků, kola %s", mode, info["added"],
             [(r.get("kind"), r.get("stav"), r.get("added")) for r in info["rounds"]])
    return hits, info


def _explore_label(info: dict) -> str:
    return f" + dohledané okolí +{info['added']}" if info and info.get("added") else ""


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


def context_block(hits: list[dict], question: str | None = None) -> str:
    """Očíslované úryvky tak, jak je dostane model. Stejný text (stejná nadřazená sekce) jen jednou.
    Záznam změn (až desítky tisíc tokenů) se zkrátí na rozpočet – přednostně změny související s otázkou."""
    from . import zmeny_rag
    graph = _graph()
    blocks, seen, noted = [], set(), set()
    for i, h in enumerate(hits, 1):
        text = _context_text(h)
        if h.get("is_changes"):
            text = zmeny_rag.trim_for_context(text, question, zmeny_rag.context_budget(h))
        key = hashlib.sha1(text.encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        code = f", předpis {h['doc_code']}" if h.get("doc_code") else ""
        where = ("karta dokumentu" if h.get("is_card") else
                 ("schválený přehled změn oproti předchozí verzi" if h.get("changes_verified")
                  else "NEOVĚŘENÝ přehled změn (automaticky z vyznačení v dokumentu)") +
                 " – seznam změn z celého dokumentu; u každé uvedené změny napiš i její stranu podle údaje „str. N“ "
                 "v jejím řádku" if h.get("is_changes")
                 else f"strana {h['page']}")
        warn = f" – ⚠ {validity.label(h['@validity'])}" if h.get("@validity") else ""
        note = ""
        if graph and graph.GRAPH_CONTEXT and h["source"] not in noted:       # vazby dokumentu jen u jeho prvního úryvku
            noted.add(h["source"])
            if links := graph.context_note(h["source"]):
                note = f"\n(vazby dokumentu: {links})"
        blocks.append(f"[{i}] (zdroj: {h['source']}{code}, {where}{warn}){note}\n{text}")
    return "\n\n".join(blocks) or "(žádné relevantní úryvky nebyly nalezeny)"


def retry_hint(previous_answer: str | None) -> str:
    """Poznámka pro opakovaný dotaz po zpětné vazbě „správný dokument, špatná informace“."""
    prev = (previous_answer or "").strip()
    if not prev:
        return ""
    return ("Uživatel označil předchozí odpověď na tuto otázku za CHYBNOU: dokument je správný, ale informace "
            "v odpovědi neodpovídá tomu, na co se ptá (např. jiné místo, jiná varianta, jiná skupina osob nebo "
            f"neúplný postup). Předchozí odpověď byla: «{prev[:1200]}». Hledej v dokumentu jinou, přesnější "
            "informaci; neopakuj chybnou odpověď. Když v úryvcích správná informace není, řekni to.")


def build_messages(question: str, hits: list[dict], history: list[dict] | None = None,
                   hint: str | None = None) -> list[dict]:
    """Zprávy pro model: systémový prompt, poslední část konverzace, očíslované úryvky + otázka
    (+ poznámka `hint`, např. po zpětné vazbě „špatná informace“)."""
    context = context_block(hits, question)
    messages = [{"role": "system", "content": cfg.system_prompt()}]
    recent = [m for m in (history or []) if m.get("role") in ("user", "assistant")][-cfg.HISTORY_MESSAGES:]
    messages += [{"role": m["role"], "content": m["content"]} for m in recent]
    note = f"\n\nPoznámka: {hint}" if hint else ""
    abbr = abbreviations_for_hits(hits)                 # význam zkratek z oddílu „Zkratky“ dokumentů (RAG_ABBR_PROMPT)
    abbr_block = ("\n\nZkratky v úryvcích (podle dokumentů):\n" + "\n".join(f"- {a} = {m}" for a, m in abbr.items())
                  if abbr else "")
    messages.append({"role": "user",
                     "content": f"Úryvky z dokumentů:\n\n{context}{abbr_block}\n\nOtázka: {question}{note}"})
    return messages


def _changes_pages(text: str) -> list[int]:
    """Strany, na kterých jsou změny ze záznamu změn (řádky „- [Změněno] str. 5: …“, app/zmeny_rag.py)."""
    return sorted({int(p) for p in re.findall(r"^- \[[^\]]*\] str\. (\d+)", text or "", re.M)})


def citations(hits: list[dict], snippet_chars: int = 400) -> list[dict]:
    return [
        {"n": i, "source": h["source"], "page": h["page"], "doc_type": h.get("doc_type"),
         "code": h.get("doc_code"), "title": h.get("title"), "card": bool(h.get("is_card")),
         "changes": bool(h.get("is_changes")),   # záznam změn předpisu (app/zmeny_rag.py)
         "changes_verified": bool(h.get("changes_verified")) if h.get("is_changes") else None,
         # záznam změn je jeden úsek přes celý dokument – `page` je jen první strana se změnou, proto rozsah stran
         "changes_pages": _changes_pages(h["content"]) if h.get("is_changes") else None,
         "snippet": h["content"][:snippet_chars] + ("…" if len(h["content"]) > snippet_chars else ""),
         "text": h["content"],          # celý úsek – náhled dokumentu podle něj zvýrazní místo v originálu
         "score": h.get("@search.rerankerScore") or h.get("@search.score"), "llm_score": h.get("@llm_score"),
         "extract": h.get("@extract"),          # výtah z průchodu celým dokumentem (doc_scan)
         "explore": h.get("@explore"),          # proč byl úsek dohledán (explore: useknutý text, jiná část dokumentu)
         "validity": ({**h["@validity"], "label": validity.label(h["@validity"])} if h.get("@validity") else None)}
        for i, h in enumerate(hits, 1)
    ]


def retrieve_for_question(question: str, history: list[dict] | None = None, *, mode: str | None = None,
                          top_k: int | None = None, filter: str | None = None, rewrite: str | None = None,
                          vector_weight: float | None = None, min_reranker_score: float | None = None,
                          expand_refs: bool | None = None, neighbors: int | None = None,
                          llm_rerank_on: bool | None = None, info: dict | None = None,
                          source: str | None = None, doc_scan_mode: str | None = None,
                          explore_mode: str | None = None, hint: str | None = None,
                          optimize: bool | None = None
                          ) -> tuple[list[dict], str, list[str]]:
    """Vyhledání pro otázku v konverzaci. Vrací (úryvky, režim, použité dotazy).
    `info` (volitelný dict) se doplní o výklad otázky: navazuje / dotaz / předpisy z předchozí odpovědi
    a u průchodu celým dokumentem i `doc_scan` (počty úseků, volání, důvod, proč se neprovedl).

    rewrite: off   – bez historie dotaz = otázka; s historií se přidá předchozí otázka (levné)
             llm   – model přeformuluje otázku na samostatnou (1 volání chatu navíc)
             multi – model vytvoří víc formulací, každá se vyhledá a výsledky se sloučí přes RRF
    optimize: dotaz se navíc upraví na klíčová slova pro fulltext (optimize_query) – u každé otázky, nezávisle
             na tom, jestli navazuje (výchozí RAG_QUERY_OPTIMIZE); neplatí pro multi
    source + doc_scan_mode=auto: hledá se jen v jednom dokumentu → když se vejde, projde se celý (doc_scan),
             jinak běžné vyhledávání s filtrem na dokument.
    explore_mode: off | cut | llm – dohledání okolí useknutých úseků a (llm) chybějící části správného
             dokumentu, viz explore(). Po průchodu celým dokumentem jen „cut“ (model už četl všechno).
    """
    # Otázka na změny („Co se změnilo v dokumentu o parkování?“) → schválený záznam změn (app/zmeny_rag.py)
    from . import zmeny_rag
    routed = zmeny_rag.route(question, history, source=source, filter=filter, info=info)
    if routed is not None:
        return routed
    explore_mode = explore_mode or cfg.EXPLORE
    if explore_mode not in cfg.EXPLORE_MODES:
        raise ValueError(f"Neznámý režim dohledání okolí: {explore_mode}")

    def _explore(q: str, hits: list[dict], used: str, m: str = explore_mode) -> tuple[list[dict], str]:
        hits, xinfo = explore(f"{q}\n({hint})" if hint else q, hits, m)
        if info is not None and m != "off":
            info["explore"] = xinfo
        return hits, used + _explore_label(xinfo)

    # WORKSHOP: porovnejte rewrite=off/llm/multi na navazujících otázkách (eval nebo frontend)
    expand = cfg.EXPAND_REFS if expand_refs is None else expand_refs
    neighbors = cfg.NEIGHBORS if neighbors is None else neighbors
    filter = validity_filter(filter, source)
    rewrite = rewrite or cfg.QUERY_REWRITE
    if rewrite not in cfg.QUERY_REWRITE_MODES:
        raise ValueError(f"Neznámý režim přeformulování: {rewrite}")
    scan_mode = doc_scan_mode or cfg.DOC_SCAN
    if scan_mode not in cfg.DOC_SCAN_MODES:
        raise ValueError(f"Neznámý režim průchodu dokumentem: {scan_mode}")
    interp: dict | None = None
    scan_note = ""
    if source and scan_mode == "auto":
        # Navazující otázku nejdřív převedeme na samostatnou – extrakce nevidí konverzaci
        interp = interpret_question(question, history, "auto" if rewrite == "multi" else rewrite)
        scan_q = question if not interp["follow_up"] else f"{question}\n(v kontextu konverzace: {interp['query']})"
        if hint:
            scan_q += f"\n({hint})"
        scan_hits, scan_info = doc_scan(scan_q, source)
        interp["doc_scan"] = scan_info
        if info is not None:
            info.update(interp)
        if scan_hits is not None:
            scan_hits, used = _explore(question, scan_hits, _scan_label(scan_info),
                                       "cut" if explore_mode != "off" else "off")
            scan_hits, used = _scan_attachments(interp["query"], source, scan_hits, used, mode)
            return scan_hits, used, [interp["query"]]
        scan_note = " (celý dokument ne: " + scan_info.get("reason", "?") + ")"
        if rewrite == "multi":
            interp = None                     # multi-query si dotazy tvoří samo
    top_k = top_k or cfg.TOP_K
    rerank = cfg.LLM_RERANK if llm_rerank_on is None else llm_rerank_on
    fetch_k = max(cfg.LLM_RERANK_CANDIDATES, top_k) if rerank else top_k    # rerank potřebuje širší výběr
    params = {"mode": mode, "top_k": fetch_k, "filter": filter, "vector_weight": vector_weight,
              "min_reranker_score": min_reranker_score}
    if rewrite == "multi":
        queries = multi_queries(question, history)
        if info is not None:      # pro zobrazení v chatu: v jakých variantách se hledalo
            info.update(method="víc variant", queries=list(queries), query=question,
                        follow_up=False, rewritten=len(queries) > 1)
        lists, used = [], mode or cfg.SEARCH_MODE
        for q in queries:
            hits, used = search(q, **params)
            lists.append(hits)
        hits, used = fuse_rrf(lists, fetch_k), f"{used} · multi-query ({len(queries)}) + RRF"
        if rerank:
            hits, used = llm_rerank(question, hits, top_k), f"{used} + LLM rerank ({fetch_k}→{top_k})"
        hits, used = _explore(question, hits, used)
        hits, used = _post_process(hits, used, expand, neighbors)
        hits, used = _with_attachments(question, hits, used, params, filter)
        return hits, used + scan_note, queries
    if interp is None:
        interp = interpret_question(question, history, rewrite)
    if info is not None:
        info.update(interp)
    query = interp["query"]
    optimize = cfg.QUERY_OPTIMIZE if optimize is None else optimize
    if optimize:
        kw = optimize_query(query)
        if kw.strip() != query.strip():
            params["keywords"] = kw
            interp["keywords"] = kw
            if info is not None:
                info["keywords"] = kw
    hits, used = search(query, **params)
    if params.get("keywords"):
        used += " · klíčová slova"
    used += scan_note
    prev = previous_sources(history) if interp["follow_up"] and cfg.FOLLOWUP_PREV_SOURCES else []
    if prev and not _source_scoped(filter):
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
    xq = query if interp["follow_up"] and interp["method"].startswith("model") else question
    hits, used = _explore(xq, hits, used)
    hits, used = _post_process(hits, used, expand, neighbors)
    hits, used = _with_attachments(query, hits, used, params, filter)
    return hits, used, [query] + ([params["keywords"]] if params.get("keywords") else [])


def _scan_attachments(query: str, source: str, hits: list[dict], used: str, mode: str | None) -> tuple[list[dict], str]:
    """Průchod celým dokumentem (doc_scan) čte jen dokument sám. Má-li dokument přílohy jako samostatné soubory
    (graf vazeb), přidá se k výsledku i nejlepších RAG_EXPAND_ATTACHMENTS úryvků z nich (jedno vyhledání)."""
    graph = _graph()
    extra = ([s for s in graph.related_sources(source) if s != source and "|" not in s]
             if graph and graph.WITH_ATTACHMENTS else [])
    if not extra or graph.ATTACH_EXTRA <= 0:
        return hits, used
    flt = f"search.in(source, '{'|'.join(_quote(s) for s in extra)}', '|') and is_card ne true and is_changes ne true"
    try:
        found, _ = search(query, mode=mode, top_k=graph.ATTACH_EXTRA, filter=flt)
    except Exception as e:
        log.warning("Úryvky z příloh se nepodařilo dohledat: %s", e)
        return hits, used
    ids = {h["id"] for h in hits}
    found = [{**h, "@explore": f"příloha / související dokument k {source}"} for h in found if h["id"] not in ids]
    return hits + found, (f"{used} + přílohy ({len(found)})" if found else used)


def _with_attachments(query: str, hits: list[dict], used: str, params: dict, filter: str | None) -> tuple[list[dict], str]:
    """expand_attachments() – ne při dotazu na jeden dokument, tam filtr přílohy už zahrnuje (build_filter)."""
    if _source_scoped(filter):
        return hits, used
    hits, n = expand_attachments(query, hits, params)
    return hits, (f"{used} + přílohy ({n})" if n else used)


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
    context = context_block(hits, question)
    try:
        raw = az.chat([{"role": "system", "content": prompty.get("check")},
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
            fixed = az.chat([{"role": "system", "content": prompty.get("fix")},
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


# =============================================================================
# Návrhy navazujících otázek
# =============================================================================

FOLLOWUPS_PROMPT = """Navrhni nejvýš {n} krátké navazující otázky, které by uživatel mohl položit po své OTÁZCE.
Pravidla:
- každá otázka musí jít zodpovědět z ÚRYVKŮ – údaj, na který se ptá, v nich opravdu je,
- jdi za rámec původní otázky: kdo odpovídá, lhůty a četnost, postup, podmínky a výjimky, sankce, související
  předpisy; neptej se znovu na to, na co se už ptal,
- piš z pohledu uživatele, v jazyce OTÁZKY, nejvýš 12 slov, bez čísel úryvků a bez „podle úryvku / dokumentu“,
- nevymýšlej témata, která v úryvcích nejsou; když nic smysluplného není, vrať méně otázek nebo žádnou.
Vrať pouze JSON {{"otazky": ["…"]}}."""


def suggest_followups(question: str, hits: list[dict], n: int | None = None) -> list[str]:
    """2–3 navazující otázky, na které nalezené úryvky odpovídají (1 volání malého modelu). Chyba → []."""
    n = cfg.FOLLOWUPS if n is None else n
    if n <= 0 or not hits:
        return []
    passages, seen = [], set()
    for h in hits[:8]:
        text = (h.get("content") or "")[:cfg.FOLLOWUPS_CHARS]
        if not text or text in seen:
            continue
        seen.add(text)
        code = f", {h['doc_code']}" if h.get("doc_code") else ""
        passages.append(f"({h.get('title') or h.get('source')}{code})\n{text}")
    try:
        raw = az.chat([{"role": "system", "content": prompty.get("followups").format(n=n)},
                       {"role": "user", "content": f"OTÁZKA: {question}\n\nÚRYVKY:\n\n" + "\n\n".join(passages)}],
                      max_completion_tokens=1000, deployment=az.REWRITE_DEPLOYMENT or az.JUDGE_DEPLOYMENT or None)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        items = (json.loads(m.group(0)) if m else {}).get("otazky") or []
    except Exception as e:
        log.warning("Návrhy navazujících otázek selhaly: %s", e)
        return []
    out: list[str] = []
    asked = question.strip().lower().rstrip("?")
    for q in items if isinstance(items, list) else []:
        q = " ".join(str(q).split()).strip(" -•")
        if 5 <= len(q) <= 160 and q.lower().rstrip("?") != asked:
            q = q if q.endswith("?") else q + "?"
            if q not in out:
                out.append(q)
    return out[:n]


def _start_followups(question: str, hits: list[dict], n: int | None) -> tuple[threading.Thread | None, dict]:
    """Návrhy se počítají ve vlákně souběžně s generováním odpovědi; výsledek v box["items"]."""
    box: dict = {}
    n = cfg.FOLLOWUPS if n is None else n
    if n <= 0 or not hits:
        return None, box
    ctx = contextvars.copy_context()                 # počítadlo tokenů (az.usage_meter) platí i ve vlákně
    t = threading.Thread(target=lambda: ctx.run(lambda: box.update(items=suggest_followups(question, hits, n))),
                         daemon=True)
    t.start()
    return t, box


def _finish_followups(t: threading.Thread | None, box: dict) -> list[str]:
    if t is None:
        return []
    t.join(timeout=cfg.FOLLOWUPS_TIMEOUT)
    return box.get("items") or []


OFF_TOPIC_ANSWER = "Na tuto otázku nemohu odpovědět. V dokumentech LP k ní nemám informaci."

# Zdvořilostní zprávy (pozdrav, poděkování, dotaz na bota) – celá zpráva musí odpovídat vzoru, jinak jde o otázku.
_SMALLTALK = [
    (re.compile(r"(ahoj|ahoj ahoj|ahój|čau|cau|nazdar|zdravím|zdravim|dobrý den|dobry den|dobrý večer|dobry vecer"
                r"|dobré ráno|dobre rano|hezký den|hezky den|hi|hello)"
                r"( (jak se máš|jak se mas|jak je|jak se vede))?"),
     "Ahoj! Zeptej se mě na cokoli z předpisů LP, třeba na vstup a vjezd, na identifikační průkazy nebo na provoz na ploše."),
    (re.compile(r"(díky|diky|děkuji|dekuji|děkuju|dekuju|dík|dik)( moc| hodně| hodne)?|(moc|velké|velke) (díky|diky)"),
     "Rádo se stalo! Když budeš mít další dotaz k předpisům LP, napiš ho."),
    (re.compile(r"kdo jsi|co jsi zač|co jsi zac|co umíš|co umis|co dokážeš|co dokazes|na co se (mě|me) můžu zeptat"
                r"|na co se (mě|me) muzu zeptat|jak to funguje"),
     "Jsem asistent nad předpisy Letiště Praha. Odpovídám jen na základě dokumentů v indexu a u každé odpovědi uvádím zdroj."),
]


def _smalltalk(question: str) -> str | None:
    """Odpověď na pozdrav, poděkování nebo dotaz na bota, pokud je celá zpráva jen tohle (jinak None)."""
    norm = re.sub(r"[^\w\s]", " ", question.lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm or len(norm) > 60:
        return None
    for rx, reply in _SMALLTALK:
        if rx.fullmatch(norm):
            return reply
    return None


def _off_topic(hits: list[dict], source: str | None) -> bool:
    """Je otázka mimo témata dokumentů? Rozhoduje nejlepší semantické skóre úseku (viz cfg.REFUSE_BELOW).
    Hledání v jednom dokumentu (source) se neodmítá; když skóre není k dispozici (záložní režim), nerozhoduje se."""
    if source or not cfg.REFUSE_BELOW:
        return False
    if not hits:
        return True
    scores = [h["@search.rerankerScore"] for h in hits if h.get("@search.rerankerScore") is not None]
    return bool(scores) and max(scores) < cfg.REFUSE_BELOW


def answer(question: str, history: list[dict] | None = None, *, mode: str | None = None,
           top_k: int | None = None, filter: str | None = None, debug: bool = False,
           rewrite: str | None = None, vector_weight: float | None = None,
           min_reranker_score: float | None = None, expand_refs: bool | None = None,
           neighbors: int | None = None, llm_rerank_on: bool | None = None,
           answer_check: str | None = None, source: str | None = None, doc_scan: str | None = None,
           explore: str | None = None, depth: str | None = None, retry_of: str | None = None,
           followups: int | None = None, optimize: bool | None = None) -> dict:
    """Odpověď s citacemi. S debug=True vrací i dotazy, úryvky a zprávy poslané modelu.
    answer_check (off|flag|fix): výsledek kontroly je v result["check"]; u fix je v "answer" opravené znění."""
    check_mode = _check_mode(answer_check)
    preset = cfg.depth_preset(depth)                 # fast / thorough; výslovné explore / doc_scan mají přednost
    explore, doc_scan = explore or preset["explore"], doc_scan or preset["doc_scan"]
    hint = retry_hint(retry_of)                      # opakování po zpětné vazbě „správný dokument, špatná informace“
    if not az.index_exists():
        return {"answer": NO_DOCS, "citations": [], "mode": "-"}
    if (small := _smalltalk(question)):
        out = {"answer": small, "citations": [], "mode": "-", "query": {}, "smalltalk": True}
        if debug:
            out["debug"] = {"hits": [], "messages": [{"role": "user", "content": question}], "queries": []}
        return out
    info: dict = {"depth": depth or cfg.DEPTH, **({"retry": True} if hint else {})}
    hits, used_mode, queries = retrieve_for_question(
        question, history, mode=mode, top_k=top_k, filter=filter, rewrite=rewrite,
        vector_weight=vector_weight, min_reranker_score=min_reranker_score, expand_refs=expand_refs,
        neighbors=neighbors, llm_rerank_on=llm_rerank_on, info=info, source=source, doc_scan_mode=doc_scan,
        explore_mode=explore, hint=hint, optimize=optimize)
    if _off_topic(hits, source):
        out = {"answer": OFF_TOPIC_ANSWER, "citations": [], "mode": used_mode, "query": info, "off_topic": True}
        if debug:
            out["debug"] = _debug(build_messages(question, hits, history, hint), hits, filter, queries)
        return out
    mark_validity(hits)
    messages = build_messages(question, hits, history, hint)
    fu = _start_followups(info.get("query") or question, hits, followups)
    result = {"answer": az.chat(messages, cfg.MAX_COMPLETION_TOKENS), "mode": used_mode,
              "citations": citations(hits), "query": info}
    if check_mode != "off":
        check = check_answer(question, result["answer"], hits, check_mode)
        result["answer"] = check.pop("answer")
        result["check"] = check
    if debug:
        result["debug"] = _debug(messages, hits, filter, queries)
    if (items := _finish_followups(*fu)):
        result["followups"] = items
    return result


def answer_stream(question: str, history: list[dict] | None = None, *, mode: str | None = None,
                  top_k: int | None = None, filter: str | None = None, debug: bool = False,
                  rewrite: str | None = None, vector_weight: float | None = None,
                  min_reranker_score: float | None = None, expand_refs: bool | None = None,
                  neighbors: int | None = None, llm_rerank_on: bool | None = None,
                  answer_check: str | None = None, source: str | None = None,
                  doc_scan: str | None = None, explore: str | None = None,
                  depth: str | None = None, retry_of: str | None = None,
                  followups: int | None = None, optimize: bool | None = None) -> Iterator[dict]:
    """Stejné jako answer(), ale po událostech: nejdřív `meta` (zdroje), pak `delta` (kousky textu), nakonec `done`.
    S kontrolou odpovědi přijde po posledním `delta` ještě `check` (výsledek) a u opravy předtím `replace`
    (celý opravený text, který nahradí streamovanou odpověď)."""
    check_mode = _check_mode(answer_check)
    preset = cfg.depth_preset(depth)                 # fast / thorough; výslovné explore / doc_scan mají přednost
    explore, doc_scan = explore or preset["explore"], doc_scan or preset["doc_scan"]
    hint = retry_hint(retry_of)                      # opakování po zpětné vazbě „správný dokument, špatná informace“
    if not az.index_exists():
        yield {"type": "meta", "mode": "-", "citations": []}
        yield {"type": "delta", "text": NO_DOCS}
        yield {"type": "done"}
        return
    if (small := _smalltalk(question)):
        meta = {"type": "meta", "mode": "-", "citations": [], "answer_check": "off", "query": {}, "smalltalk": True}
        if debug:
            meta["debug"] = {"hits": [], "messages": [{"role": "user", "content": question}], "queries": []}
        yield meta
        yield {"type": "delta", "text": small}
        yield {"type": "done"}
        return
    if source and doc_scan == "auto":
        yield {"type": "status", "text": f"Procházím celý dokument „{source}“…"}
    info: dict = {"depth": depth or cfg.DEPTH, **({"retry": True} if hint else {})}
    hits, used_mode, queries = retrieve_for_question(
        question, history, mode=mode, top_k=top_k, filter=filter, rewrite=rewrite,
        vector_weight=vector_weight, min_reranker_score=min_reranker_score, expand_refs=expand_refs,
        neighbors=neighbors, llm_rerank_on=llm_rerank_on, info=info, source=source, doc_scan_mode=doc_scan,
        explore_mode=explore, hint=hint, optimize=optimize)
    if _off_topic(hits, source):
        meta = {"type": "meta", "mode": used_mode, "citations": [], "answer_check": "off", "query": info, "off_topic": True}
        if debug:
            meta["debug"] = _debug(build_messages(question, hits, history, hint), hits, filter, queries)
        yield meta
        yield {"type": "delta", "text": OFF_TOPIC_ANSWER}
        yield {"type": "done"}
        return
    mark_validity(hits)
    messages = build_messages(question, hits, history, hint)
    meta = {"type": "meta", "mode": used_mode, "citations": citations(hits), "answer_check": check_mode, "query": info}
    fu = _start_followups(info.get("query") or question, hits, followups)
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
    if (items := _finish_followups(*fu)):
        yield {"type": "followups", "items": items}
    yield {"type": "done"}
