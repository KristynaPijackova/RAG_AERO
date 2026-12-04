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
        "name": index or SEARCH_INDEX,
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
    index = index or SEARCH_INDEX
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
    r = _request("Search delete index", "DELETE", _search_url(f"indexes('{index or SEARCH_INDEX}')"), _search_headers)
    if r.status_code == 404:
        return False
    _check("Search delete index", r)
    return True


def index_documents(actions: list[dict], index: str | None = None) -> None:
    for i in range(0, len(actions), 500):
        r = _check("Search index docs", _request(
            "Search index docs", "POST", _search_url(f"indexes('{index or SEARCH_INDEX}')/docs/search.index"),
            _search_headers, json={"value": actions[i:i + 500]}))
        failed = [v for v in r.json().get("value", []) if not v.get("status")]
        if failed:
            raise RuntimeError(f"Search: {len(failed)} dokumentů se nepodařilo zaindexovat: {failed[:2]}")


def search(body: dict, index: str | None = None) -> dict:
    """Surový dotaz do indexu (tělo podle REST API Search Documents)."""
    return _check("Search query", _request(
        "Search query", "POST", _search_url(f"indexes('{index or SEARCH_INDEX}')/docs/search.post.search"),
        _search_headers, json=body)).json()


def index_exists(index: str | None = None) -> bool:
    r = _request("Search get index", "GET", _search_url(f"indexes('{index or SEARCH_INDEX}')"), _search_headers)
    return r.status_code == 200


def get_index(index: str | None = None) -> dict | None:
    """Definice indexu (pole, vektorové a sémantické nastavení), nebo None, pokud neexistuje."""
    r = _request("Search get index", "GET", _search_url(f"indexes('{index or SEARCH_INDEX}')"), _search_headers)
    if r.status_code == 404:
        return None
    return _check("Search get index", r).json()


def index_stats(index: str | None = None) -> dict:
    """Počet úseků v indexu a velikost úložiště."""
    r = _request("Search index stats", "GET", _search_url(f"indexes('{index or SEARCH_INDEX}')/stats"), _search_headers)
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
    r = _check("Storage upload", _request(
        "Storage upload", "PUT", f"{BLOB_ENDPOINT}/{(container or BLOB_CONTAINER)}/{quote(name)}",
        lambda: {**_blob_headers(), "x-ms-blob-type": "BlockBlob",
                 "Content-Type": content_type or "application/octet-stream", **meta},
        data=data))
    return (r.headers.get("ETag") or "").strip('"')


def download_blob(name: str, container: str | None = None) -> tuple[bytes, str, dict[str, str]]:
    """Vrátí (obsah, content-type, metadata) originálu dokumentu."""
    r = _check("Storage download", _request(
        "Storage download", "GET", f"{BLOB_ENDPOINT}/{(container or BLOB_CONTAINER)}/{quote(name)}", _blob_headers))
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
    r = _request("Storage delete", "DELETE", f"{BLOB_ENDPOINT}/{(container or BLOB_CONTAINER)}/{quote(name)}", _blob_headers)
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
