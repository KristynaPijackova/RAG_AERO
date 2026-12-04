"""
Tenké REST klienty pro Azure OpenAI, AI Search a Blob Storage.

Vše se autentizuje přes Entra ID (managed identity v Container App,
`az login` lokálně) – žádné API klíče. Síťově jde provoz přes private endpointy,
protože kontejner běží ve VNET a jména služeb se překládají na privátní IP.

Každou funkci jde volat samostatně, např. ze skriptů v `scripts/`:
    >>> from app import azure_clients as az
    >>> az.embed_query("Kde najdu provozní řád?")[:3]
    >>> az.chat([{"role": "user", "content": "Ahoj"}])
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import random
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator
from urllib.parse import quote, unquote

import requests
from azure.identity import DefaultAzureCredential

log = logging.getLogger("rag.azure")

TIMEOUT = 60

OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
CHAT_DEPLOYMENT = os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT", "gpt-5.1")
# Hodnoticí model pro evaluaci (LLM-as-judge); prázdné = stejný jako chat. Jiný model hodnotí nestranněji.
JUDGE_DEPLOYMENT = os.getenv("AZURE_OPENAI_JUDGE_DEPLOYMENT", "")
# Malý model pro výklad navazujících otázek (režim auto); prázdné = hodnoticí, jinak chat
REWRITE_DEPLOYMENT = os.getenv("AZURE_OPENAI_REWRITE_DEPLOYMENT", "")
EMBEDDING_DEPLOYMENT = os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "text-embedding-3-large")
SEARCH_ENDPOINT = os.getenv("AZURE_SEARCH_ENDPOINT", "").rstrip("/")
SEARCH_INDEX = os.getenv("AZURE_SEARCH_INDEX", "docs")
BLOB_ENDPOINT = os.getenv("AZURE_STORAGE_BLOB_ENDPOINT", "").rstrip("/")
BLOB_CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "documents")

# --- Více indexů a kontejnerů (app/indexy.py) --------------------------------------
# Každý požadavek může číst z jednoho nebo více indexů (výběr uživatele v chatu, use_indexes) a zápis
# (nahrání, přeindexování, úprava karty…) jde vždy do jednoho indexu (use_write_index). Bez výběru se použije
# výchozí index – ten nastavuje správce v registru indexů (indexy.py přes DEFAULT_INDEX), jinak AZURE_SEARCH_INDEX.
DEFAULT_INDEX: Callable[[], str] = lambda: SEARCH_INDEX
_READ_INDEXES: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("rag_read_indexes", default=None)
_WRITE_INDEX: contextvars.ContextVar[str | None] = contextvars.ContextVar("rag_write_index", default=None)


def default_index() -> str:
    try:
        return DEFAULT_INDEX() or SEARCH_INDEX
    except Exception:
        return SEARCH_INDEX


def write_index() -> str:
    """Index pro zápis a dotazy na jeden index (existence, schéma, statistiky)."""
    w = _WRITE_INDEX.get()
    if w:
        return w
    r = _READ_INDEXES.get()
    return r[0] if r and len(r) == 1 else default_index()


def read_indexes() -> list[str]:
    """Indexy, ve kterých se hledá. Uvnitř zápisu (use_write_index) jen ten zapisovaný."""
    w = _WRITE_INDEX.get()
    if w:
        return [w]
    return list(_READ_INDEXES.get() or ()) or [default_index()]


def set_read_indexes(names) -> None:
    """Nastaví indexy pro čtení v aktuálním kontextu (middleware požadavku v main.py)."""
    _READ_INDEXES.set(tuple(names) if names else None)


@contextmanager
def use_indexes(names):
    token = _READ_INDEXES.set(tuple(names) if names else None)
    try:
        yield
    finally:
        _READ_INDEXES.reset(token)


@contextmanager
def use_write_index(name: str | None):
    """Všechny zápisy i čtení uvnitř bloku jdou do indexu `name` (None = výchozí chování)."""
    token = _WRITE_INDEX.set(name or None)
    try:
        yield
    finally:
        _WRITE_INDEX.reset(token)


# Zdroj (pole `source` v indexu) = název blobu. Dokument z jiného než výchozího kontejneru má zdroj
# "<kontejner>::<název>", aby se názvy z různých kontejnerů nepletly a šel stáhnout originál.
import re as _re
_SOURCE_RE = _re.compile(r"^([a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){2,62})::(.+)$", _re.S)


def split_source(source: str) -> tuple[str, str]:
    """(kontejner, název blobu) ze zdroje."""
    m = _SOURCE_RE.match(source or "")
    return (m.group(1), m.group(2)) if m else (BLOB_CONTAINER, source)


def make_source(container: str | None, name: str) -> str:
    return name if not container or container == BLOB_CONTAINER else f"{container}::{name}"


def _blob_loc(name: str, container: str | None) -> tuple[str, str]:
    if container:
        return container, name
    return split_source(name)


SEARCH_API = "2024-07-01"
STORAGE_API = "2023-11-03"

# Opakování při přetížení (429) a přechodných chybách služby
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = int(os.getenv("RAG_MAX_RETRIES", "5"))

_credential: DefaultAzureCredential | None = None
_tokens: dict[str, tuple[str, float]] = {}
_lock = threading.Lock()


def _bearer(scope: str) -> dict[str, str]:
    """Token s jednoduchou cache (platnost ~1 h, obnovujeme 5 min předem)."""
    global _credential
    with _lock:
        if _credential is None:                 # líně, ať jde modul importovat i bez Azure (testy)
            _credential = DefaultAzureCredential()
        cached = _tokens.get(scope)
        if not cached or cached[1] - time.time() < 300:
            t = _credential.get_token(scope)
            cached = (t.token, t.expires_on)
            _tokens[scope] = cached
    return {"Authorization": f"Bearer {cached[0]}"}


class AzureError(RuntimeError):
    def __init__(self, service: str, resp: requests.Response):
        super().__init__(f"{service}: HTTP {resp.status_code} – {resp.text[:500]}")
        self.status = resp.status_code


def _check(service: str, resp: requests.Response) -> requests.Response:
    if not resp.ok:
        raise AzureError(service, resp)
    return resp


def _request(service: str, method: str, url: str, headers: Callable[[], dict[str, str]],
             timeout: int = TIMEOUT, **kwargs) -> requests.Response:
    """HTTP volání s opakováním na 429/5xx. Respektuje hlavičku Retry-After,
    jinak čeká exponenciálně (1, 2, 4, 8 … s + náhodný rozptyl)."""
    for attempt in range(MAX_RETRIES + 1):
        resp = requests.request(method, url, headers=headers(), timeout=timeout, **kwargs)
        if resp.status_code not in RETRY_STATUSES or attempt == MAX_RETRIES:
            return resp
        retry_after = resp.headers.get("retry-after-ms") or resp.headers.get("Retry-After")
        try:
            wait = float(retry_after) / (1000 if "retry-after-ms" in resp.headers else 1)
        except (TypeError, ValueError):
            wait = 2 ** attempt + random.random()
        wait = min(wait, 60)
        log.warning("%s: HTTP %s, pokus %d/%d, čekám %.1f s", service, resp.status_code, attempt + 1, MAX_RETRIES, wait)
        time.sleep(wait)
    return resp  # pro typovou kontrolu, sem se nedojde


_USAGE: contextvars.ContextVar[dict | None] = contextvars.ContextVar("rag_usage", default=None)


_USAGE_LOCK = threading.Lock()


def new_usage() -> dict:
    """Počítadlo tokenů: součty + rozpad podle nasazení modelu (pro cenu, viz config.PRICES)."""
    return {"prompt": 0, "completion": 0, "calls": 0, "models": {}}


@contextmanager
def usage_meter():
    """Sečte tokeny všech volání modelů uvnitř bloku: {"prompt", "completion", "calls", "models"} (evaluace, cena).
    Vlákna spuštěná uvnitř bloku se počítají, jen když převezmou kontext (contextvars.copy_context, viz rag.py)."""
    acc = new_usage()
    token = _USAGE.set(acc)
    try:
        yield acc
    finally:
        _USAGE.reset(token)


def metered(events: Iterable, acc: dict) -> Iterator:
    """Projde generátor (např. rag.answer_stream) s počítadlem tokenů `acc`. Pro streamované odpovědi: Starlette
    volá next() pokaždé v jiném vlákně s kopií kontextu, takže `with usage_meter()` uvnitř generátoru nefunguje –
    tady se každý krok spouští ve stejném objektu Context, kde je počítadlo nastavené."""
    ctx = contextvars.copy_context()
    ctx.run(_USAGE.set, acc)
    it = iter(events)
    while True:
        try:
            item = ctx.run(next, it)
        except StopIteration:
            return
        yield item


def _log_usage(kind: str, usage: dict | None, model: str | None = None) -> None:
    """Spotřeba tokenů do logu → Log Analytics (podklad pro odhad nákladů)."""
    if usage:
        log.info("TOKENS %s %s %s", kind, model or "", json.dumps(usage, separators=(",", ":")))
        acc = _USAGE.get()
        if acc is not None:
            p, c = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
            with _USAGE_LOCK:
                acc["prompt"] += p
                acc["completion"] += c
                acc["calls"] += 1
                if "models" in acc:
                    m = acc["models"].setdefault(model or "?", {"prompt": 0, "completion": 0, "calls": 0})
                    m["prompt"] += p
                    m["completion"] += c
                    m["calls"] += 1


# --- Azure OpenAI (v1 API) -----------------------------------------------------

def _openai_headers() -> dict[str, str]:
    return {**_bearer("https://cognitiveservices.azure.com/.default"), "Content-Type": "application/json"}


def embed(texts: list[str], batch_size: int = 64, dimensions: int | None = None) -> list[list[float]]:
    """Embeddingy po dávkách (API bere max 2048 vstupů, držíme se níž).
    `dimensions` – kratší vektory (text-embedding-3-*), např. pro shlukování otázek ve statistikách."""
    out: list[list[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        r = _check("OpenAI embeddings", _request(
            "OpenAI embeddings", "POST", f"{OPENAI_ENDPOINT}/openai/v1/embeddings", _openai_headers,
            json={"model": EMBEDDING_DEPLOYMENT, "input": batch, **({"dimensions": dimensions} if dimensions else {})}))
        body = r.json()
        _log_usage("embedding", body.get("usage"), EMBEDDING_DEPLOYMENT)
        out.extend(d["embedding"] for d in sorted(body["data"], key=lambda d: d["index"]))
    return out


def embed_query(text: str) -> list[float]:
    """Embedding jednoho textu (otázky)."""
    return embed([text])[0]


def chat(messages: list[dict], max_completion_tokens: int = 4000, deployment: str | None = None) -> str:
    """Odpověď modelu najednou. `deployment` = jiný model (např. hodnoticí), výchozí je chat."""
    r = _check("OpenAI chat", _request(
        "OpenAI chat", "POST", f"{OPENAI_ENDPOINT}/openai/v1/chat/completions", _openai_headers, timeout=180,
        json={"model": deployment or CHAT_DEPLOYMENT, "messages": messages, "max_completion_tokens": max_completion_tokens}))
    body = r.json()
    _log_usage("chat", body.get("usage"), deployment or CHAT_DEPLOYMENT)
    return body["choices"][0]["message"]["content"] or ""


def chat_stream(messages: list[dict], max_completion_tokens: int = 4000) -> Iterator[str]:
    """Odpověď modelu po kouscích (server-sent events), pro průběžné zobrazení ve frontendu."""
    r = _check("OpenAI chat stream", _request(
        "OpenAI chat stream", "POST", f"{OPENAI_ENDPOINT}/openai/v1/chat/completions", _openai_headers,
        timeout=120, stream=True,
        json={"model": CHAT_DEPLOYMENT, "messages": messages, "max_completion_tokens": max_completion_tokens,
              "stream": True, "stream_options": {"include_usage": True}}))
    with r:
        for line in r.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            _log_usage("chat", chunk.get("usage"), CHAT_DEPLOYMENT)
            for choice in chunk.get("choices", []):
                piece = (choice.get("delta") or {}).get("content")
                if piece:
                    yield piece


# --- Azure AI Search -----------------------------------------------------------

def _search_headers() -> dict[str, str]:
    return {**_bearer("https://search.azure.com/.default"), "Content-Type": "application/json"}


def _search_url(path: str) -> str:
    sep = "&" if "?" in path else "?"
    return f"{SEARCH_ENDPOINT}/{path.lstrip('/')}{sep}api-version={SEARCH_API}"


def index_definition(vector_dimensions: int, index: str | None = None, analyzer: str | None = None) -> dict:
    """Schéma indexu. Pole doc_type a date slouží k filtrům podle metadat.
    `analyzer` (např. "cs.microsoft") nastaví jazykovou analýzu fulltextu pro content a title."""
    text_extra = {"analyzer": analyzer} if analyzer else {}
    return {
        "name": index or write_index(),
        "fields": [
            {"name": "id", "type": "Edm.String", "key": True, "filterable": True},
            {"name": "content", "type": "Edm.String", "searchable": True, **text_extra},
            {"name": "title", "type": "Edm.String", "searchable": True, **text_extra},
            {"name": "source", "type": "Edm.String", "filterable": True, "facetable": True},
            {"name": "page", "type": "Edm.Int32", "filterable": True, "sortable": True},
            {"name": "chunk", "type": "Edm.Int32", "sortable": True},
            {"name": "doc_type", "type": "Edm.String", "filterable": True, "facetable": True},
            {"name": "date", "type": "Edm.DateTimeOffset", "filterable": True, "sortable": True},
            # Obohacení úseku (název dokumentu, nadpisy, kontext od LLM) – prohledává se fulltextem
            {"name": "context", "type": "Edm.String", "searchable": True, **text_extra},
            # Nadřazená sekce u strategie parent_child – jen se vrací, neprohledává se
            {"name": "parent", "type": "Edm.String", "searchable": False, "filterable": False,
             "facetable": False, "sortable": False},
            # Verze originálu [název, ETag] – synchronizace s Blob Storage pozná změněné soubory (app/sync.py)
            {"name": "source_version", "type": "Edm.String", "searchable": False, "filterable": True,
             "facetable": True, "sortable": False},
            # Karta dokumentu z úvodní strany (app/doc_meta.py). Číslo, garant, klíčová slova a účinnost má každý
            # úsek dokumentu (filtry, fazety, fulltext); is_card = úsek „karta dokumentu“; doc_meta = celá karta
            # jako JSON (jen u karty, jen pro zobrazení).
            {"name": "doc_code", "type": "Edm.String", "searchable": True, "filterable": True, "facetable": True,
             "sortable": True},
            {"name": "doc_owner", "type": "Edm.String", "searchable": True, "filterable": True, "facetable": True,
             **text_extra},
            {"name": "doc_keywords", "type": "Collection(Edm.String)", "searchable": True, "filterable": True,
             "facetable": True, **text_extra},
            {"name": "valid_from", "type": "Edm.DateTimeOffset", "filterable": True, "sortable": True,
             "facetable": True},
            {"name": "is_card", "type": "Edm.Boolean", "filterable": True, "facetable": True},
            # Záznam schválených změn předpisu (app/zmeny_rag.py): úsek chunk −2, datum schválení pro filtr „změnilo se v září“
            {"name": "is_changes", "type": "Edm.Boolean", "filterable": True, "facetable": True},
            {"name": "changes_approved_at", "type": "Edm.DateTimeOffset", "filterable": True, "sortable": True},
            {"name": "changes_verified", "type": "Edm.Boolean", "filterable": True, "facetable": True},
            {"name": "doc_meta", "type": "Edm.String", "searchable": False, "filterable": False,
             "facetable": False, "sortable": False},
            # Vektor úseku. stored + retrievable = vektor se uloží i vrací (náhled indexu, portál, ladění).
            # Stojí to místo navíc; stored nejde u existujícího pole změnit – starý index je potřeba
            # přeindexovat (rag.reindex_all smaže index a vytvoří ho znovu s tímto schématem).
            {
                "name": "contentVector",
                "type": "Collection(Edm.Single)",
                "searchable": True,
                "retrievable": True,
                "stored": True,
                "dimensions": vector_dimensions,
                "vectorSearchProfile": "vprofile",
            },
        ],
        "vectorSearch": {
            "algorithms": [{"name": "hnsw", "kind": "hnsw", "hnswParameters": {"metric": "cosine"}}],
            "profiles": [{"name": "vprofile", "algorithm": "hnsw"}],
        },
        "semantic": {
            "defaultConfiguration": "default",
            "configurations": [{
                "name": "default",
                "prioritizedFields": {
                    "titleField": {"fieldName": "title"},
                    "prioritizedContentFields": [{"fieldName": "content"}],
                    "prioritizedKeywordsFields": [{"fieldName": "doc_keywords"}],
                },
            }],
        },
    }


def vectors_stored(definition: dict) -> bool | None:
    """Ukládá index vektory tak, aby se daly vrátit (contentVector stored + retrievable)?
    None = index nemá vektorové pole. Stará schémata měla stored=false → vektor se nevrací."""
    f = next((f for f in definition.get("fields", []) if f.get("name") == "contentVector"), None)
    if f is None:
        return None
    return f.get("stored", True) is not False and f.get("retrievable", True) is not False


def ensure_index(vector_dimensions: int, index: str | None = None, analyzer: str | None = None) -> None:
    """Vytvoří index, pokud neexistuje. U existujícího indexu doplní chybějící pole
    (přidávat pole AI Search dovoluje, měnit existující ne – na to je delete_index)."""
    index = index or write_index()
    r = _request("Search get index", "GET", _search_url(f"indexes('{index}')"), _search_headers)
    definition = index_definition(vector_dimensions, index, analyzer)
    if r.status_code == 200:
        existing = {f["name"] for f in r.json().get("fields", [])}
        if vectors_stored(r.json()) is False:
            log.warning("Index %s: vektory se neukládají (contentVector stored=false, vznikl podle starého schématu). "
                        "Vyhledávání funguje, ale vektor nejde zobrazit – přeindexujte všechny dokumenty.", index)
        missing = [f for f in definition["fields"] if f["name"] not in existing]
        if not missing:
            return
        current = {k: v for k, v in r.json().items() if not k.startswith("@odata")}
        current["fields"].extend(missing)
        log.info("Index %s: doplňuji pole %s", index, [f["name"] for f in missing])
        definition = current
    elif r.status_code != 404:
        _check("Search get index", r)

    _check("Search create index", _request(
        "Search create index", "PUT", _search_url(f"indexes('{index}')"), _search_headers, json=definition))


def delete_index(index: str | None = None) -> bool:
    """Smaže celý index (např. po změně chunkingu nebo schématu). Vrací True, pokud existoval."""
    r = _request("Search delete index", "DELETE", _search_url(f"indexes('{index or write_index()}')"), _search_headers)
    if r.status_code == 404:
        return False
    _check("Search delete index", r)
    return True


INDEX_MAX_ACTIONS = 1000                  # limit AI Search na jeden požadavek
INDEX_MAX_BYTES = 14 * 1024 * 1024        # limit je 16 MB, rezerva na obálku a kódování


def index_request_parts(actions: list[dict]) -> list[list[dict]]:
    """Rozdělí akce na co nejméně požadavků v mezích AI Search (počet a velikost). Celý dokument se tak
    obvykle zapíše jedním požadavkem; jen velmi dlouhý dokument s velkými vektory se musí rozdělit."""
    import json as _json
    parts: list[list[dict]] = [[]]
    size = 0
    for a in actions:
        n = len(_json.dumps(a, ensure_ascii=False).encode("utf-8"))
        if parts[-1] and (len(parts[-1]) >= INDEX_MAX_ACTIONS or size + n > INDEX_MAX_BYTES):
            parts.append([])
            size = 0
        parts[-1].append(a)
        size += n
    return [p for p in parts if p]


def index_documents(actions: list[dict], index: str | None = None) -> None:
    for part in index_request_parts(actions):
        r = _check("Search index docs", _request(
            "Search index docs", "POST", _search_url(f"indexes('{index or write_index()}')/docs/search.index"),
            _search_headers, json={"value": part}))
        failed = [v for v in r.json().get("value", []) if not v.get("status")]
        if failed:
            raise RuntimeError(f"Search: {len(failed)} dokumentů se nepodařilo zaindexovat: {failed[:2]}")


def _search_one(body: dict, index: str) -> dict:
    return _check("Search query", _request(
        "Search query", "POST", _search_url(f"indexes('{index}')/docs/search.post.search"),
        _search_headers, json=body)).json()


def search(body: dict, index: str | None = None) -> dict:
    """Surový dotaz do indexu (tělo podle REST API Search Documents).
    Bez `index` se hledá v indexech zvolených pro tento požadavek (use_indexes) – u více indexů najednou
    se dotaz pošle do každého a výsledky se sloučí (viz _merge_results)."""
    if index:
        return _search_one(body, index)
    names = read_indexes()
    if len(names) == 1:
        return _search_one(body, names[0])
    from concurrent.futures import ThreadPoolExecutor
    def one(name):
        try:
            return name, _search_one(body, name), None
        except Exception as e:                      # jeden nedostupný index nesmí shodit celý dotaz
            return name, None, e
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        parts = list(pool.map(one, names))
    ok = [(n, r) for n, r, e in parts if r is not None]
    for n, _, e in parts:
        if e is not None:
            log.warning("Search: index %s vynechán: %s", n, e)
    if not ok:
        raise parts[0][2]
    return _merge_results(body, ok)


def _merge_results(body: dict, parts: list[tuple[str, dict]]) -> dict:
    """Sloučí odpovědi z více indexů: úseky podle skóre (rerankerScore, jinak score; stejné id jen jednou –
    stejný dokument ve dvou indexech), facety sečte, počty sečte. Úsek dostane `@index` (odkud je)."""
    hits: dict[str, dict] = {}
    order: list[str] = []
    for name, res in parts:
        for h in res.get("value", []):
            h = {**h, "@index": name}
            key = h.get("id") or f"{name}:{len(order)}"
            if key not in hits:
                order.append(key)
                hits[key] = h
            elif _score(h) > _score(hits[key]):
                hits[key] = h
    values = [hits[k] for k in order]
    if not body.get("orderby"):
        values.sort(key=_score, reverse=True)
    top = body.get("top")
    if top is not None and not body.get("skip"):
        values = values[:top]
    out: dict = {"value": values}
    facets: dict[str, dict] = {}
    for _, res in parts:
        for field, items in (res.get("@search.facets") or {}).items():
            acc = facets.setdefault(field, {})
            for it in items:
                acc[it.get("value")] = acc.get(it.get("value"), 0) + it.get("count", 0)
    if facets:
        out["@search.facets"] = {f: [{"value": v, "count": c} for v, c in sorted(a.items(), key=lambda x: -x[1])]
                                 for f, a in facets.items()}
    if any("@odata.count" in r for _, r in parts):
        out["@odata.count"] = sum(r.get("@odata.count", 0) for _, r in parts)
    answers = [a for _, r in parts for a in (r.get("@search.answers") or [])]
    if answers:
        out["@search.answers"] = answers
    return out


def _score(h: dict) -> float:
    s = h.get("@search.rerankerScore")
    return float(s) + 1000.0 if s is not None else float(h.get("@search.score") or 0.0)


def index_exists(index: str | None = None) -> bool:
    r = _request("Search get index", "GET", _search_url(f"indexes('{index or write_index()}')"), _search_headers)
    return r.status_code == 200


def get_index(index: str | None = None) -> dict | None:
    """Definice indexu (pole, vektorové a sémantické nastavení), nebo None, pokud neexistuje."""
    r = _request("Search get index", "GET", _search_url(f"indexes('{index or write_index()}')"), _search_headers)
    if r.status_code == 404:
        return None
    return _check("Search get index", r).json()


def list_index_names() -> list[str]:
    """Názvy všech indexů ve službě AI Search."""
    r = _check("Search list indexes", _request("Search list indexes", "GET", _search_url("indexes?$select=name"),
                                               _search_headers))
    return sorted(i["name"] for i in r.json().get("value", []))


def index_stats(index: str | None = None) -> dict:
    """Počet úseků v indexu a velikost úložiště."""
    r = _request("Search index stats", "GET", _search_url(f"indexes('{index or write_index()}')/stats"), _search_headers)
    if r.status_code == 404:
        return {"exists": False, "chunks": 0, "storage_bytes": 0}
    body = _check("Search index stats", r).json()
    return {"exists": True, "chunks": body.get("documentCount", 0), "storage_bytes": body.get("storageSize", 0)}


# --- Blob Storage --------------------------------------------------------------

def _blob_headers() -> dict[str, str]:
    return {**_bearer("https://storage.azure.com/.default"), "x-ms-version": STORAGE_API}


def upload_blob(name: str, data: bytes, content_type: str, metadata: dict[str, str] | None = None,
                container: str | None = None) -> str:
    """Uloží originál a vrátí jeho ETag (verze pro synchronizaci). `metadata` (např. {"doctype": "smernice"})
    se uloží k blobu, aby přežila přeindexování. Hodnoty se kódují, hlavičky smí být jen ASCII."""
    meta = {f"x-ms-meta-{k}": quote(str(v)) for k, v in (metadata or {}).items() if v}
    container, name = _blob_loc(name, container)

    def put() -> requests.Response:
        return _request("Storage upload", "PUT", f"{BLOB_ENDPOINT}/{container}/{quote(name)}",
                        lambda: {**_blob_headers(), "x-ms-blob-type": "BlockBlob",
                                 "Content-Type": content_type or "application/octet-stream", **meta},
                        data=data)
    r = put()
    if r.status_code == 404 and r.headers.get("x-ms-error-code") == "ContainerNotFound":
        # Kontejner ještě neexistuje (nové prostředí, jiný AZURE_STORAGE_CONTAINER) → založit a zapsat znovu
        log.warning("Storage: kontejner %s neexistuje – zakládám ho", container)
        ensure_container(container)
        r = put()
    _check("Storage upload", r)
    return (r.headers.get("ETag") or "").strip('"')


def download_blob(name: str, container: str | None = None) -> tuple[bytes, str, dict[str, str]]:
    """Vrátí (obsah, content-type, metadata) originálu dokumentu. `name` smí být i zdroj "<kontejner>::<název>"."""
    container, name = _blob_loc(name, container)
    r = _check("Storage download", _request(
        "Storage download", "GET", f"{BLOB_ENDPOINT}/{container}/{quote(name)}", _blob_headers))
    meta = {k[len("x-ms-meta-"):].lower(): unquote(v) for k, v in r.headers.items()
            if k.lower().startswith("x-ms-meta-")}
    return r.content, r.headers.get("Content-Type", "application/octet-stream"), meta


def list_blobs() -> list[str]:
    """Názvy všech originálů v kontejneru (pro přeindexování)."""
    names: list[str] = []
    marker = ""
    while True:
        url = f"{BLOB_ENDPOINT}/{BLOB_CONTAINER}?restype=container&comp=list&maxresults=1000"
        if marker:
            url += f"&marker={quote(marker)}"
        r = _check("Storage list", _request("Storage list", "GET", url, _blob_headers))
        root = ET.fromstring(r.content)
        names.extend(el.text for el in root.iter("Name") if el.text)
        marker = root.findtext("NextMarker") or ""
        if not marker:
            return names


def list_blob_items(prefix: str | None = None, container: str | None = None) -> list[dict]:
    """Bloby s vlastnostmi: [{name, etag, last_modified, size}] – synchronizace s indexem, sady evaluace."""
    items: list[dict] = []
    marker = ""
    while True:
        url = f"{BLOB_ENDPOINT}/{(container or BLOB_CONTAINER)}?restype=container&comp=list&maxresults=1000"
        if prefix:
            url += f"&prefix={quote(prefix)}"
        if marker:
            url += f"&marker={quote(marker)}"
        r = _check("Storage list", _request("Storage list", "GET", url, _blob_headers))
        root = ET.fromstring(r.content)
        for b in root.iter("Blob"):
            props = b.find("Properties")
            items.append({"name": b.findtext("Name"),
                          "etag": ((props.findtext("Etag") if props is not None else None) or "").strip('"'),
                          "last_modified": props.findtext("Last-Modified") if props is not None else None,
                          "size": int(props.findtext("Content-Length") or 0) if props is not None else 0})
        marker = root.findtext("NextMarker") or ""
        if not marker:
            return items


def delete_blob(name: str, container: str | None = None) -> None:
    container, name = _blob_loc(name, container)
    r = _request("Storage delete", "DELETE", f"{BLOB_ENDPOINT}/{container}/{quote(name)}", _blob_headers)
    if r.status_code not in (202, 404):
        _check("Storage delete", r)


def ensure_container(container: str) -> None:
    """Založí kontejner, pokud neexistuje (role Storage Blob Data Contributor to smí)."""
    r = _request("Storage container", "PUT", f"{BLOB_ENDPOINT}/{container}?restype=container", _blob_headers)
    if r.status_code not in (201, 409):
        _check("Storage container", r)


def start_job(job_id: str) -> str:
    """Spustí běh Container Apps Jobu přes Azure Resource Manager (identita aplikace potřebuje právo
    Microsoft.App/jobs/start/action na jobu). Vrací název spuštěného běhu.
    📖 https://learn.microsoft.com/rest/api/resource-manager/containerapps/jobs/start"""
    r = _check("Job start", _request(
        "Job start", "POST", f"https://management.azure.com{job_id}/start?api-version=2024-03-01",
        lambda: {**_bearer("https://management.azure.com/.default"), "Content-Type": "application/json"}, json={}))
    try:
        return r.json().get("name", "")
    except ValueError:
        return ""
