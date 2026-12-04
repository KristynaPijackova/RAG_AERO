"""
FastAPI backend + statický frontend pro RAG chatbota nad Azure AI Search.
"""
from __future__ import annotations

import contextvars
import html
import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from urllib.parse import urlencode
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth
from . import azure_clients as az
from . import config as cfg
from . import rag
from . import indexy
from . import chunk_preview, history, nahled, prompty, trenink

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("rag")

MAX_UPLOAD_MB = 20
STATIC = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Doplní do existujících indexů nová pole (doc_type, date…), aby dotazy na ně nepadaly.
    try:
        names = indexy.names()
    except Exception:
        log.exception("Registr indexů nejde načíst")
        names = [az.SEARCH_INDEX]
    for name in names:
        try:
            if az.index_exists(name):
                az.ensure_index(cfg.EMBEDDING_DIMENSIONS, name)
        except Exception:
            log.exception("Kontrola schématu indexu %s selhala (aplikace běží dál)", name)
    yield


app = FastAPI(title="RAG hackathon", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# --- Přihlášení a role (app/auth.py) --------------------------------------------------
# AUTH_MODE=entra: Entra ID přímo v aplikaci (MSAL, /auth/login → /auth/callback), role Admin / Uživatel
#   z claimů roles/groups (AUTH_ADMIN, AUTH_USER). Uživatel nesmí nic, co mění index nebo úložiště –
#   endpointy s `dependencies=ADMIN` níž.
# AUTH_MODE=basic (výchozí s APP_PASSWORD): společné jméno a heslo, všichni Admin.
# AUTH_MODE=off (výchozí bez APP_PASSWORD): bez přihlášení, všichni Admin.
OPEN_PATHS = {"/api/health"}           # pro kontroly dostupnosti
ADMIN = [Depends(auth.require_admin)]
app.include_router(auth.router)        # /auth/login, /auth/callback, /auth/logout, /auth/odhlaseno

# SharePoint → Blob Storage (app/sharepoint.py): /api/sharepoint/* jen pro Admin, stránka /sharepoint
from . import sharepoint  # noqa: E402
app.include_router(sharepoint.router)

# Změny v předpisu (app/zmeny.py, app/zmeny_api.py): detekce vyznačených změn, kontrola a schválení, stránka /zmeny.
# Upravovat smí oba role (zapisuje jen do _rag-zmeny/ v úložišti, index nemění), schvaluje jen Admin.
from . import zmeny_api  # noqa: E402
app.include_router(zmeny_api.router)

# Graf vazeb mezi předpisy (app/graph.py): odkazy, přílohy, dopad změny – stránka /vazby, /api/graph*
# Volitelný modul: ve verzi bez grafu (bez app/graph.py) stránka /vazby a /api/graph* nejsou.
if graph := rag._graph():
    app.include_router(graph.router)

_NO_ROLE_HTML = """<!doctype html><meta charset="utf-8"><title>Přístup odepřen</title>
<body style="font:16px/1.6 system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px">
<h1 style="font-size:22px">Nemáte přístup do aplikace</h1>
<p>Jste přihlášeni jako <b>{user}</b>, ale váš účet není ve skupině pro tuto aplikaci (Admin ani Uživatel).
Požádejte správce o přidání. Pokud vás právě přidal, odhlaste se a přihlaste znovu.</p>
<p><a href="/auth/logout">Odhlásit se</a></p></body>"""


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path in OPEN_PATHS:
        return await call_next(request)

    if auth.MODE == "entra":
        if path in auth.OPEN_PATHS:
            return await call_next(request)
        s = auth.session(request)
        if s is None or not s.get("oid"):
            # Nepřihlášen nebo vypršelo: API → 401 (frontend v role.js přesměruje na přihlášení), stránky → přihlášení
            if path.startswith("/api/"):
                return Response(json.dumps({"detail": "Přihlášení vypršelo, přihlaste se znovu."}, ensure_ascii=False),
                                status_code=401, media_type="application/json", headers={"X-Login-Required": "1"})
            target = path + ("?" + request.url.query if request.url.query else "")
            return RedirectResponse("/auth/login?" + urlencode({"next": target}), status_code=302)
        request.state.user = s
        request.state.role = s.get("role")
        if request.state.role is None:
            user = auth.user_name(request) or "?"
            log.info("AUTH bez role %s %s %s", user, request.method, path)
            if path.startswith("/api/"):
                return Response(json.dumps({"detail": "Váš účet nemá roli Admin ani Uživatel."}, ensure_ascii=False),
                                status_code=403, media_type="application/json")
            return Response(_NO_ROLE_HTML.format(user=html.escape(user)), status_code=403,
                            media_type="text/html; charset=utf-8")
        _select_indexes(request)
        return await call_next(request)

    if auth.MODE == "basic" and not auth.basic_ok(request.headers.get("authorization", "")):
        log.info("AUTH odmítnuto %s %s", request.method, path)
        return Response("Pro vstup do aplikace se přihlaste.", status_code=401, media_type="text/plain; charset=utf-8",
                        headers={"WWW-Authenticate": 'Basic realm="RAG hackathon", charset="UTF-8"'})
    request.state.role = auth.ADMIN          # basic / off: jedna společná role
    _select_indexes(request)
    return await call_next(request)


INDEX_HEADER = "x-rag-indexes"


def _select_indexes(request: Request) -> None:
    """Indexy, ve kterých tento požadavek hledá: výběr z chatu (hlavička X-Rag-Indexes, čárkami) zúžený
    na ty, ke kterým má uživatel přístup; bez výběru výchozí index (app/indexy.py)."""
    raw = request.headers.get(INDEX_HEADER) or request.query_params.get("indexes") or ""
    if not raw:
        az.set_read_indexes(None)
        return
    try:
        names = indexy.resolve([x for x in raw.split(",")], auth.grants(request), auth.is_admin(request))
    except Exception as e:
        log.warning("Výběr indexů %r: %s", raw, e)
        names = None
    az.set_read_indexes(names)


class ChatRequest(BaseModel):
    question: str
    history: list[dict] = []
    mode: Literal["keyword", "vector", "hybrid", "hybrid_semantic"] | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    doc_type: str | None = None
    debug: bool = False
    # Pokročilé ladění vyhledávání (viz rag.search a docs/TECHNICKY_PRUVODCE.md)
    rewrite: Literal["auto", "off", "llm", "multi"] | None = None
    optimize: bool | None = None           # upravit dotaz na klíčová slova pro fulltext (u každé otázky)
    vector_weight: float | None = Field(default=None, gt=0, le=10)
    min_reranker_score: float | None = Field(default=None, ge=0, le=4)
    expand_refs: bool | None = None        # dohledat články/§, na které nalezený úsek odkazuje
    source: str | None = Field(default=None, max_length=300)   # hledat jen v tomto dokumentu
    neighbors: int | None = Field(default=None, ge=0, le=3)    # sousední úseky ± N k nalezeným
    llm_rerank: bool | None = None         # přeřadit kandidáty chat modelem (0–3) a vyřadit nesouvisející
    answer_check: Literal["off", "flag", "fix"] | None = None   # kontrola odpovědi proti úryvkům
    # Opakování po 👎 „správný dokument, špatná informace“: předchozí (chybná) odpověď → model hledá jinou informaci
    retry_of: str | None = Field(default=None, max_length=8000)
    followups: int | None = Field(default=None, ge=0, le=5)   # počet návrhů navazujících otázek; 0 = nenavrhovat
    depth: Literal["fast", "thorough"] | None = None   # ⚡ rychlé (bez smyček) / 🔬 důkladné (dohledávání, celý dokument)
    explore: Literal["off", "cut", "llm"] | None = None   # dohledat okolí useknutých / neúplných úryvků
    doc_scan: Literal["auto", "off"] | None = None   # se `source`: projít celý dokument, když se vejde do kontextu
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")   # uložit do historie
    # Osobní test promptů (stránka /prompty → „Testovat jen u mě“): {klíč: text}, platí jen pro tento dotaz
    prompts: dict[str, str] | None = Field(default=None, max_length=20)


class ExportRequest(BaseModel):
    question: str = Field(max_length=4000)
    answer: str = Field(max_length=60000)
    citations: list[dict] = Field(default_factory=list, max_length=60)
    warnings: list[str] = Field(default_factory=list, max_length=20)


class FeedbackRequest(BaseModel):
    question: str
    answer: str
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=2000)
    # Důvod 👎: wrong_info = správný dokument, špatná/neúplná informace; wrong_doc = špatný dokument;
    # missing = odpověď chybí, i když v dokumentech je; other = jiné (komentář)
    reason: Literal["wrong_info", "wrong_doc", "missing", "other"] | None = None
    document: str | None = Field(default=None, max_length=300)   # u wrong_info: který dokument je správný
    mode: str | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")
    turn: int | None = Field(default=None, ge=1)


class DocMetaRequest(BaseModel):
    """Ruční oprava karty dokumentu (prázdné pole = ponechat automaticky vytažené)."""
    code: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=300)
    summary: str | None = Field(default=None, max_length=3000)
    scope: str | None = Field(default=None, max_length=1000)
    owner: str | None = Field(default=None, max_length=300)
    approved_by: str | None = Field(default=None, max_length=300)
    valid_from: str | None = Field(default=None, max_length=30)
    version: str | None = Field(default=None, max_length=60)
    replaces: list[str] | str | None = None
    keywords: list[str] | str | None = None
    abbreviations: dict[str, str] | str | None = None    # {"SeMS": "…"} nebo text „ZKR = význam“ po řádcích


class ReindexRequest(BaseModel):
    strategy: str | None = None            # název z cfg.CHUNK_STRATEGIES (kontroluje se níž)
    size: int | None = Field(default=None, ge=50, le=8000)     # znaky, u strategie tokens tokeny
    overlap: int | None = Field(default=None, ge=0, le=2000)
    enrich: Literal["none", "title", "llm"] | None = None
    # True = index nejdřív smazat (jen při nekompatibilní změně schématu – výpadek do dokončení).
    # Výchozí False: přeindexování za provozu po dokumentech, viz rag.reindex_all.
    recreate: bool = False
    index: str | None = Field(default=None, max_length=128)        # cílový index (výchozí = výchozí index)
    containers: list[str] | None = Field(default=None, max_length=50)   # zdrojové kontejnery (výchozí = kontejnery indexu)


class IndexCreate(BaseModel):
    name: str = Field(max_length=128)
    label: str | None = Field(default=None, max_length=100)
    allow: list[str] | str | None = None     # app role / object ID skupin / object ID nebo UPN uživatelů, "*" = všichni
    containers: list[str] | None = None


class IndexUpdate(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    allow: list[str] | str | None = None
    containers: list[str] | None = None


class ContainerCreate(BaseModel):
    name: str = Field(max_length=63)


def _user(request: Request) -> str | None:
    # Jméno přihlášeného uživatele z Entra ID (jen v režimu entra, z podepsané cookie)
    return auth.user_name(request)


def _history_user(request: Request) -> str | None:
    """Klíč historie (partition key userId v Cosmos DB).
    entra: "entra:<object ID>" přihlášeného uživatele – stálé i po změně UPN. Bez object ID None
           (žádný fallback na X-Client-Id, ten by šel podvrhnout a číst cizí historii).
    basic / off: "client:<náhodné ID prohlížeče>" z hlavičky X-Client-Id (společné přihlášení)."""
    if auth.MODE == "entra":
        oid = auth.user_id(request)
        return "entra:" + oid if oid else None
    cid = request.headers.get("x-client-id", "")
    return "client:" + cid if history.CLIENT_ID.match(cid) else None


def _settings(req) -> dict:
    return {k: getattr(req, k) for k in ("mode", "top_k", "rewrite", "optimize", "expand_refs", "neighbors", "llm_rerank",
                                         "answer_check", "source", "doc_scan", "explore", "depth", "retry_of") if getattr(req, k, None) not in (None, "")}


def _save(request: Request, req, result: dict) -> dict | None:
    """Uloží otázku a odpověď do historie; chyba úložiště odpověď nezablokuje."""
    user = _history_user(request)
    if not (user and req.conversation_id):
        return None
    try:
        turn = history.save_turn(user, req.conversation_id, req.question.strip(), result, _settings(req),
                                 user_name=_user(request))
        return {"id": req.conversation_id, "turn": turn}
    except Exception:
        log.exception("uložení historie")
        return None


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/me")
def me(request: Request):
    role = auth.role(request)
    return {"user": _user(request), "role": role, "role_label": auth.ROLE_LABELS.get(role) if auth.MODE == "entra" else None,
            "auth_mode": auth.MODE, "can_manage": role == auth.ADMIN}


@app.get("/api/config")
def config():
    try:
        doc_types = rag.list_doc_types()
    except Exception:
        log.exception("doc types")
        doc_types = []
    from . import chunkers, cu, docintel
    return {"index": az.SEARCH_INDEX, "chat": az.CHAT_DEPLOYMENT, "embedding": az.EMBEDDING_DEPLOYMENT,
            "doc_types": doc_types, "strategies": chunkers.describe(), "docintel": docintel.available(), "cu": cu.available(),
            **cfg.as_dict()}


@app.get("/api/stats")
def stats():
    try:
        return az.index_stats()
    except Exception as e:
        log.exception("stats")
        raise HTTPException(502, str(e))


@app.get("/api/documents")
def documents():
    try:
        return rag.list_documents()
    except Exception as e:
        log.exception("list documents")
        raise HTTPException(502, str(e))


@app.get("/api/documents/search")
def documents_search(q: str = Query("", max_length=500), doc_type: str | None = None,
                     top: int = Query(20, ge=1, le=100)):
    """Vyhledávání dokumentů podle karty z úvodní strany (název, číslo, o čem je, rozsah, garant, klíčová slova).
    Bez `q` vrátí katalog všech dokumentů s kartou."""
    try:
        return rag.search_documents(q, top=top, doc_type=doc_type or None)
    except Exception as e:
        log.exception("search documents")
        raise HTTPException(502, str(e))


@app.get("/api/abbreviations")
def abbreviations(q: str = Query("", max_length=100)):
    """Slovník zkratek ze všech dokumentů: [{abbr, meanings: [{meaning, sources}]}], `q` = filtr."""
    try:
        ql = q.strip().lower()
        return [{"abbr": a, "meanings": items} for a, items in sorted(rag.glossary().items(), key=lambda x: x[0].lower())
                if not ql or ql in a.lower() or any(ql in x["meaning"].lower() for x in items)]
    except Exception as e:
        log.exception("abbreviations")
        raise HTTPException(502, str(e))


@app.post("/api/documents/meta/refresh", dependencies=ADMIN)
def documents_meta_refresh(name: str | None = Query(None), force: bool = Query(False)):
    """Doplní karty dokumentů z úvodní strany do indexu bez přeindexování (všem, nebo jen `name`).
    force=true znovu zavolá model i u dokumentů, které už kartu mají uloženou."""
    try:
        return rag.refresh_meta(name or None, force=force)
    except Exception as e:
        log.exception("refresh meta")
        raise HTTPException(502, str(e))


@app.put("/api/documents/{name}/meta", dependencies=ADMIN)
def document_meta_save(name: str, req: DocMetaRequest):
    """Ruční oprava karty dokumentu. Uloží se do _rag-meta/ v úložišti (přežije přeindexování) a hned
    se propíše do indexu (pole u všech úseků + nová karta)."""
    from . import doc_meta
    try:
        meta = doc_meta.save_manual(name, req.model_dump())
        res = rag.update_meta(name, meta)
        rag.invalidate_glossary()
        return {**res, "meta": meta}
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        log.exception("save meta %s", name)
        raise HTTPException(502, str(e))


@app.post("/api/upload", dependencies=ADMIN)
async def upload(files: list[UploadFile] = File(...), doc_type: str | None = Form(None),
                 strategy: str | None = Form(None), size: int | None = Form(None),
                 overlap: int | None = Form(None), enrich: str | None = Form(None),
                 container: str | None = Form(None), index: str | None = Form(None)):
    # Chunking z panelu ve frontendu – ať nově nahrané dokumenty mají stejné úseky jako zbytek indexu
    if strategy and strategy not in cfg.CHUNK_STRATEGIES:
        raise HTTPException(422, f"Neznámá strategie: {strategy}")
    if enrich and enrich not in cfg.ENRICH_MODES:
        raise HTTPException(422, f"Neznámé obohacení: {enrich}")
    index, container = (index or "").strip() or None, (container or "").strip() or None
    if index and index not in indexy.names():
        raise HTTPException(422, f"Index {index} v aplikaci není – založte ho v Nastavení → Indexy.")
    if container and container not in indexy.containers():
        raise HTTPException(422, f"Kontejner {container} v aplikaci není – založte ho v Nastavení → Indexy.")
    results = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
            results.append({"file": f.filename, "error": f"Soubor je větší než {MAX_UPLOAD_MB} MB"})
            continue
        try:
            res = rag.ingest(f.filename, data, f.content_type, doc_type=(doc_type or "").strip() or None,
                             strategy=strategy or None, size=size or None, overlap=overlap,
                             enrich_mode=enrich or None, index=index, container=container)
            log.info("ingested %s", res)
            results.append(res)
        except Exception as e:
            log.exception("ingest %s", f.filename)
            results.append({"file": f.filename, "error": str(e)})
    return results


@app.post("/api/sync", dependencies=ADMIN)
def sync_storage(dry_run: bool = Query(False)):
    """Srovná index s Blob Storage (nové, změněné a smazané soubory). dry_run=true jen ukáže, co by se stalo."""
    from . import sync
    try:
        return sync.sync(dry_run=dry_run)
    except Exception as e:
        log.exception("sync")
        raise HTTPException(502, str(e))


# Přeindexování trvá minuty (karta dokumentu, embeddingy, detekce změn), ingress Container Apps ale
# HTTP požadavek ukončí po 240 s (504). Proto běží ve vlákně na pozadí a stránka se ptá na průběh
# přes GET /api/reindex. Aplikace může mít víc replik (dotaz na stav může dojít na jinou, než která
# přeindexovává) – stav se proto průběžně ukládá i do Blob Storage a ostatní repliky ho čtou odtamtud.
REINDEX_STATUS_BLOB = "_rag-reindex/status.json"
REINDEX_STALE_S = 30 * 60      # „běží“ bez aktualizace déle než tohle = úloha zanikla (restart / pád repliky)
_reindex_lock = threading.Lock()
_reindex_job: dict = {"state": "idle"}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _reindex_snapshot() -> dict:
    job = dict(_reindex_job)
    if "results" in job:
        job["results"] = list(job["results"])
    return job


def _reindex_save() -> None:
    _reindex_job["updated"] = _now_iso()
    _reindex_job["updated_ts"] = time.time()
    try:
        az.upload_blob(REINDEX_STATUS_BLOB, json.dumps(_reindex_snapshot(), ensure_ascii=False).encode("utf-8"),
                       "application/json")
    except Exception as e:                                # stav v blobu je jen pro ostatní repliky
        log.warning("reindex: stav nelze uložit do blobu: %s", e)


def _reindex_from_blob() -> dict:
    try:
        data, _, _ = az.download_blob(REINDEX_STATUS_BLOB)
        job = json.loads(data or b"{}") or {"state": "idle"}
    except Exception:
        return _reindex_snapshot()                        # blob zatím není / nejde číst
    if job.get("state") == "running" and time.time() - float(job.get("updated_ts") or 0) > REINDEX_STALE_S:
        job.update(state="error", error="Přeindexování bylo přerušeno (restart nebo pád kontejneru). "
                                        "Spusťte ho znovu – index může být neúplný.")
    return job


def _reindex_status() -> dict:
    if _reindex_lock.locked():
        return _reindex_snapshot()                        # přeindexovává tahle replika
    return _reindex_from_blob()


@app.post("/api/reindex", dependencies=ADMIN, status_code=202)
def reindex(req: ReindexRequest, request: Request):
    """Spustí na pozadí přeindexování všech dokumentů z úložiště se zadaným chunkingem – za provozu,
    dokument po dokumentu (nová verze se připraví a zapíše, až pak se smažou staré úseky; recreate=True smaže index).
    Vrátí hned stav úlohy; průběh a výsledek: GET /api/reindex."""
    if req.strategy and req.strategy not in cfg.CHUNK_STRATEGIES:
        raise HTTPException(422, f"Neznámá strategie: {req.strategy} (povolené: {', '.join(cfg.CHUNK_STRATEGIES)})")
    if req.index and req.index not in indexy.names():
        raise HTTPException(422, f"Index {req.index} v aplikaci není – založte ho v Nastavení → Indexy.")
    unknown = [c for c in req.containers or [] if c not in indexy.containers()]
    if unknown:
        raise HTTPException(422, f"Neznámé kontejnery: {', '.join(unknown)}")
    if not _reindex_lock.acquire(blocking=False):
        raise HTTPException(409, "Přeindexování už běží – počkejte na jeho dokončení.")
    if _reindex_from_blob().get("state") == "running":   # běží na jiné replice
        _reindex_lock.release()
        raise HTTPException(409, "Přeindexování už běží – počkejte na jeho dokončení.")
    _reindex_job.clear()
    _reindex_job.update(state="running", started=_now_iso(), finished=None, params=req.model_dump(),
                        user=_user(request), done=0, total=None, current=None, results=[], error=None)
    _reindex_save()

    def progress(done: int, total: int, current: str | None, results: list[dict]) -> None:
        _reindex_job.update(done=done, total=total, current=current, results=results)
        _reindex_save()

    def run() -> None:
        t0 = time.time()
        try:
            results = rag.reindex_all(strategy=req.strategy, size=req.size, overlap=req.overlap,
                                      enrich_mode=req.enrich, progress=progress,
                                      recreate=req.recreate, index=req.index, containers=req.containers)
            _reindex_job.update(state="done", results=results)
            log.info("REINDEX %s", json.dumps({"params": req.model_dump(), "files": len(results),
                                               "errors": sum(1 for r in results if r.get("error")),
                                               "seconds": round(time.time() - t0)}))
        except Exception as e:
            log.exception("reindex")
            _reindex_job.update(state="error", error=str(e)[:1000])
        finally:
            _reindex_job.update(current=None, finished=_now_iso())
            _reindex_save()
            _reindex_lock.release()

    ctx = contextvars.copy_context()
    threading.Thread(target=lambda: ctx.run(run), name="reindex", daemon=True).start()
    return _reindex_snapshot()


@app.get("/api/reindex", dependencies=ADMIN)
def reindex_status():
    """Stav přeindexování: state idle|running|done|error, done/total, current, results, error."""
    return _reindex_status()


def _blob_or_404(name: str) -> tuple[bytes, str, dict]:
    try:
        return az.download_blob(name)
    except Exception as e:
        if getattr(e, "status", None) == 404 or isinstance(e, KeyError):   # KeyError = testovací maketa
            raise HTTPException(404, f"Dokument {name} není v úložišti")
        log.exception("download %s", name)
        raise HTTPException(502, str(e))


@app.get("/api/documents/{name}/file")
def document_file(name: str):
    """Originál dokumentu pro náhled v aplikaci (PDF se zobrazí přes PDF.js, ostatní jako text)."""
    import mimetypes
    from urllib.parse import quote as urlquote
    data, content_type, _ = _blob_or_404(name)
    media = mimetypes.guess_type(name)[0] or content_type or "application/octet-stream"
    return Response(data, media_type=media, headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{urlquote(name)}",
        "Cache-Control": "private, max-age=300"})


@app.get("/api/documents/{name}/text")
def document_text(name: str):
    """Text dokumentu po stranách (stejná extrakce jako při indexaci) – náhled DOCX/TXT/MD."""
    from .chunking import extract
    data, _, meta = _blob_or_404(name)
    try:
        doc = extract(name, data, doc_type=(meta or {}).get("doctype"))
    except Exception as e:
        log.exception("extract %s", name)
        raise HTTPException(422, f"Dokument nejde přečíst: {e}")
    return {"name": name, "title": doc.title, "pages": [{"page": p, "text": t} for p, t in doc.pages]}


# --- Indexy a kontejnery (app/indexy.py) ------------------------------------------------
@app.get("/api/indexes")
def list_indexes(request: Request):
    """Indexy, které smí uživatel vybrat v chatu (výchozí první a předvybraný)."""
    return {"indexes": indexy.accessible(auth.grants(request), auth.is_admin(request)),
            "default": indexy.default_name(), "selected": az.read_indexes()}


@app.get("/api/indexes/admin", dependencies=ADMIN)
def indexes_admin():
    return indexy.overview()


def _index_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except KeyError as e:
        raise HTTPException(404, f"Index {e.args[0]} v aplikaci není")
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(503, str(e))


@app.post("/api/indexes", dependencies=ADMIN)
def create_index(req: IndexCreate, request: Request):
    """Nový prázdný index s aktuálním schématem, nebo převzetí existujícího indexu ze služby."""
    return _index_call(indexy.create, req.name, req.label, req.allow, req.containers, _user(request))


@app.patch("/api/indexes/{name}", dependencies=ADMIN)
def update_index(name: str, req: IndexUpdate):
    return _index_call(indexy.update, name, label=req.label, allow=req.allow, containers=req.containers)


@app.post("/api/indexes/{name}/default", dependencies=ADMIN)
def set_default_index(name: str, request: Request):
    """Přepne výchozí index – ten vidí všichni a v chatu je předvybraný."""
    _index_call(indexy.set_default, name)
    log.info("INDEXY výchozí → %s (%s)", name, _user(request))
    return {"default": name}


@app.delete("/api/indexes/{name}", dependencies=ADMIN)
def remove_index(name: str, request: Request, drop: bool = Query(False)):
    """Odebere index z aplikace; drop=true ho smaže i v AI Search (nevratné)."""
    _index_call(indexy.remove, name, drop)
    log.info("INDEXY odebrán %s drop=%s (%s)", name, drop, _user(request))
    return {"removed": name, "dropped": drop}


@app.get("/api/containers", dependencies=ADMIN)
def list_containers():
    return {"containers": indexy.containers(), "default": az.BLOB_CONTAINER}


@app.post("/api/containers", dependencies=ADMIN)
def create_container(req: ContainerCreate):
    """Založí kontejner pro originály dokumentů (v účtu úložiště aplikace)."""
    return {"name": _index_call(indexy.create_container, req.name)}


@app.delete("/api/documents/{name}", dependencies=ADMIN)
def delete_document(name: str):
    try:
        from . import doc_meta
        removed = rag.delete_source(name)
        az.delete_blob(name)
        doc_meta.delete_stored(name)
        return {"file": name, "deleted_chunks": removed}
    except Exception as e:
        log.exception("delete %s", name)
        raise HTTPException(502, str(e))


def _chat_params(req: ChatRequest) -> dict:
    source = (req.source or "").strip() or None
    return {"mode": req.mode, "top_k": req.top_k,
            "filter": rag.build_filter(doc_type=req.doc_type, source=source),
            "source": source, "doc_scan": req.doc_scan, "explore": req.explore, "depth": req.depth,
            "retry_of": req.retry_of, "followups": req.followups,
            "debug": req.debug, "rewrite": req.rewrite, "optimize": req.optimize, "vector_weight": req.vector_weight,
            "min_reranker_score": req.min_reranker_score, "expand_refs": req.expand_refs,
            "neighbors": req.neighbors, "llm_rerank_on": req.llm_rerank,
            "answer_check": req.answer_check}


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request):
    if not req.question.strip():
        raise HTTPException(400, "Prázdná otázka")
    t0 = time.perf_counter()
    try:
        with az.usage_meter() as usage, prompty.override(prompty.clean_overrides(req.prompts)):
            result = rag.answer(req.question.strip(), req.history, **_chat_params(req))
    except Exception as e:
        log.exception("chat")
        raise HTTPException(502, str(e))
    ms = round(1000 * (time.perf_counter() - t0))
    result["_ops"] = {"usage": usage, "timing": {"total_ms": ms, "first_ms": ms}}
    if (saved := _save(request, req, result)):
        result["conversation"] = saved
    result.pop("_ops", None)
    return result


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest, request: Request):
    """Odpověď jako NDJSON: řádek `meta` (zdroje), řádky `delta` (text), řádek `done` nebo `error`."""
    if not req.question.strip():
        raise HTTPException(400, "Prázdná otázka")

    def events():
        t0 = time.perf_counter()
        ms = lambda: round(1000 * (time.perf_counter() - t0))                       # noqa: E731
        usage = az.new_usage()                                    # tokeny všech volání modelů pro tuto odpověď
        timing: dict = {}                                         # search_ms = zdroje, first_ms = první text, total_ms
        try:
            acc = {"answer": "", "citations": [], "mode": "", "_ops": {"usage": usage, "timing": timing}}
            prompty.set_overrides(prompty.clean_overrides(req.prompts))   # az.metered převezme kontext i s nimi
            for event in az.metered(rag.answer_stream(req.question.strip(), req.history, **_chat_params(req)), usage):
                t = event.get("type")
                if t == "delta" and "first_ms" not in timing:
                    timing["first_ms"] = ms()
                elif t == "done":
                    timing["total_ms"] = ms()
                if t == "meta":
                    timing["search_ms"] = ms()
                    acc.update(citations=event.get("citations", []), mode=event.get("mode", ""), query=event.get("query"))
                elif t == "delta":
                    acc["answer"] += event.get("text", "")
                elif t == "replace":
                    acc["answer"] = event.get("text", "")
                elif t == "check":
                    acc["check"] = {k: v for k, v in event.items() if k != "type"}
                elif t == "followups":
                    acc["followups"] = event.get("items") or []
                elif t == "done" and (saved := _save(request, req, acc)):
                    yield json.dumps({"type": "saved", "conversation": saved}, ensure_ascii=False) + "\n"
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
        except Exception as e:
            log.exception("chat stream")
            yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- Cvičiště otázek (/trenink) -------------------------------------------------
# Vlastní index nad převyprávěním knih, viz app/trenink.py.

class TrainingRequest(BaseModel):
    question: str
    mode: Literal["keyword", "vector", "hybrid", "hybrid_semantic"] | None = None
    top_k: int = Field(default=5, ge=1, le=10)
    book: str | None = None


class TrainingEvalRequest(BaseModel):
    question: str
    found: list[str] = Field(default=[], max_length=20)


def _training_question(q: str) -> str:
    q = q.strip()
    if not q:
        raise HTTPException(400, "Prázdná otázka")
    if len(q) > 1000:
        raise HTTPException(400, "Otázka je příliš dlouhá (max. 1000 znaků)")
    return q


@app.get("/trenink")
def trenink_page():
    return FileResponse(STATIC / "trenink.html")


@app.get("/api/trenink/books")
def trenink_books():
    return {"books": trenink.BOOKS, "chunks": trenink.CHUNKS, "index": trenink.INDEX,
            "default_mode": trenink.DEFAULT_MODE}


@app.post("/api/trenink/search")
def trenink_search(req: TrainingRequest):
    q = _training_question(req.question)
    try:
        return trenink.search(q, req.mode, req.top_k, req.book or None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("trenink search")
        raise HTTPException(502, str(e))


@app.post("/api/trenink/ask")
def trenink_ask(req: TrainingRequest):
    """NDJSON jako /api/chat/stream: `meta` (vyhledané úryvky), `delta` (text), `done` nebo `error`."""
    q = _training_question(req.question)
    if req.book and req.book not in trenink.BOOK_TITLES:
        raise HTTPException(400, f"Neznámá kniha: {req.book}")

    def events():
        try:
            for event in trenink.ask_stream(q, req.mode, req.top_k, req.book or None):
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
        except Exception as e:
            log.exception("trenink ask")
            yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/trenink/evaluate")
def trenink_evaluate(req: TrainingEvalRequest):
    q = _training_question(req.question)
    try:
        return trenink.evaluate(q, [str(f)[:200] for f in req.found])
    except Exception as e:
        log.exception("trenink evaluate")
        raise HTTPException(502, str(e))


@app.post("/api/trenink/reset", dependencies=ADMIN)
def trenink_reset():
    """Smaže a znovu naplní index cvičiště (po změně app/trenink_data.json)."""
    try:
        return trenink.seed(reset=True)
    except Exception as e:
        log.exception("trenink reset")
        raise HTTPException(502, str(e))


# --- Porovnání chunkingu (/chunking) – nic nezapisuje ---------------------------------

# --- Evaluace podle testovacích scénářů (/evaluace, app/evaluation.py) ----------------

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SET_ID = r"^[a-z0-9-]{1,60}$"
RUN_ID = r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$"


class EvalRunRequest(BaseModel):
    set: str = Field(pattern=SET_ID)
    label: str = Field(default="", max_length=120)
    judge: bool = True                                   # False = jen vyhledávání (bez hodnoticího modelu, zdarma)
    limit: int | None = Field(default=None, ge=1, le=1000)
    mode: Literal["keyword", "vector", "hybrid", "hybrid_semantic"] | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    rewrite: Literal["auto", "off", "llm", "multi"] | None = None
    optimize: bool | None = None
    expand_refs: bool | None = None
    neighbors: int | None = Field(default=None, ge=0, le=3)
    llm_rerank: bool | None = None
    answer_check: Literal["off", "flag", "fix"] | None = None


class EvalFromFeedbackRequest(BaseModel):
    key: str = Field(max_length=300)                       # z GET /api/eval/feedback
    set_id: str | None = Field(default=None, max_length=80)  # prázdné = sada „Zpětná vazba“
    question: str = Field(min_length=3, max_length=2000)
    source_text: str = Field(default="", max_length=1000)  # předpis, např. „LP-SD-001E/2021 Provoz na ploše“
    rubric: str = Field(default="", max_length=4000)       # co má správná odpověď obsahovat
    note: str = Field(default="", max_length=1000)


class EvalItemsRequest(BaseModel):
    items: list[str] = Field(max_length=20)


def _eval_call(fn, *args, **kwargs):
    from . import evaluation
    try:
        return fn(evaluation, *args, **kwargs)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        log.exception("evaluace")
        raise HTTPException(502, str(e))


@app.get("/evaluace")
def evaluation_page():
    return FileResponse(STATIC / "evaluace.html")


@app.get("/api/eval/template.xlsx")
def eval_template():
    from . import evaluation
    return Response(evaluation.template_xlsx(), media_type=XLSX,
                    headers={"Content-Disposition": "attachment; filename=sablona_testovacich_scenaru.xlsx"})


@app.get("/api/eval/feedback", dependencies=ADMIN)
def eval_feedback(limit: int = Query(100, ge=1, le=500)):
    """Odpovědi hodnocené 👎 napříč uživateli – kandidáti na testovací scénáře (bez jmen uživatelů)."""
    try:
        return {"items": history.feedback_candidates(limit), "backend": history.backend()}
    except Exception as e:
        log.exception("eval feedback")
        raise HTTPException(502, str(e))


@app.post("/api/eval/feedback", dependencies=ADMIN)
def eval_feedback_add(req: EvalFromFeedbackRequest):
    """Kandidát ze zpětné vazby → otázka v evaluační sadě; u záznamu odpovědi se poznamená, kam šla."""
    res = _eval_call(lambda ev: ev.add_scenario(req.set_id, req.question, req.source_text, req.rubric, req.note,
                                                origin={"feedback": req.key.partition("|")[2]}))
    history.mark_in_eval(req.key, {"set": res["set"], "set_name": res["set_name"], "id": res["id"]})
    return res


@app.get("/api/eval/sets")
def eval_sets():
    return _eval_call(lambda ev: {"sets": ev.list_sets(), "judge_model": ev.az.JUDGE_DEPLOYMENT or ev.az.CHAT_DEPLOYMENT,
                                  "runner": "job" if cfg.EVAL_JOB_ID else "thread"})


@app.post("/api/eval/sets", dependencies=ADMIN)
async def eval_upload(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Soubor je větší než {MAX_UPLOAD_MB} MB")
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm", ".csv")):
        raise HTTPException(422, "Nahrajte sadu jako .xlsx nebo .csv")
    r = _eval_call(lambda ev: ev.save_set(file.filename, data))
    if not r["ok"]:
        raise HTTPException(422, "; ".join(r["errors"]))
    return {"set": r["set"], "warnings": r["warnings"], "count": len(r["scenarios"])}


@app.get("/api/eval/sets/{sid}")
def eval_set(sid: str):
    def get(ev):
        if not re.match(SET_ID, sid):
            raise HTTPException(422, "Neplatné id sady")
        meta = ev.open_set(sid)
        if not meta:
            raise HTTPException(404, "Sada nenalezena")
        meta["missing_documents"] = ev.missing_documents(meta["scenarios"], ev.indexed_sources())
        meta["types"] = ev.TYPES
        return meta
    return _eval_call(get)


@app.delete("/api/eval/sets/{sid}", dependencies=ADMIN)
def eval_set_delete(sid: str):
    if not _eval_call(lambda ev: ev.delete_set(sid)):
        raise HTTPException(404, "Sada nenalezena")
    return {"deleted": sid}


@app.post("/api/eval/sets/{sid}/decompose", dependencies=ADMIN)
def eval_decompose(sid: str, force: bool = Query(False)):
    """Rozloží osnovu otázek na body hodnoticím modelem (jen chybějící, s force=true všechny)."""
    def run(ev):
        meta = ev.open_set(sid)
        if not meta:
            raise HTTPException(404, "Sada nenalezena")
        n = ev.ensure_items(meta["scenarios"], force=force)
        ev.save_set_meta(meta)
        return {"decomposed": n, "scenarios": meta["scenarios"]}
    return _eval_call(run)


@app.put("/api/eval/sets/{sid}/items/{qid}", dependencies=ADMIN)
def eval_items(sid: str, qid: str, req: EvalItemsRequest):
    """Ruční úprava bodů osnovy jedné otázky."""
    def run(ev):
        meta = ev.open_set(sid)
        s = next((x for x in (meta or {}).get("scenarios", []) if x["id"] == qid), None)
        if not s:
            raise HTTPException(404, "Otázka nenalezena")
        s["items"] = [i.strip()[:300] for i in req.items if i.strip()]
        s["items_source"] = "ručně"
        ev.save_set_meta(meta)
        return s
    return _eval_call(run)


@app.post("/api/eval/runs")
def eval_run(req: EvalRunRequest):
    params = {"mode": req.mode, "top_k": req.top_k, "rewrite": req.rewrite, "optimize": req.optimize, "expand_refs": req.expand_refs,
              "neighbors": req.neighbors, "llm_rerank_on": req.llm_rerank, "answer_check": req.answer_check}

    def run(ev):
        r = ev.create_run(req.set, params, req.label, req.judge, req.limit)
        r["runner"] = ev.start_run(r["id"])
        return r
    return _eval_call(run)


@app.get("/api/eval/runs")
def eval_runs():
    return _eval_call(lambda ev: {"runs": ev.list_runs()})


@app.get("/api/eval/runs/{rid}")
def eval_run_detail(rid: str):
    def get(ev):
        if not re.match(RUN_ID, rid):
            raise HTTPException(422, "Neplatné id běhu")
        run = ev.load_run(rid)
        if not run:
            raise HTTPException(404, "Běh nenalezen")
        rows = ev.load_rows(rid)
        if not run.get("summary") and rows:
            run["summary"] = ev.summarize(rows)          # průběžný souhrn během běhu
        return {"run": run, "rows": rows, "types": ev.TYPES}
    return _eval_call(get)


@app.post("/api/eval/runs/{rid}/resume")
def eval_resume(rid: str):
    """Dokončí přerušený běh (hotové otázky přeskočí)."""
    def run(ev):
        r = ev.load_run(rid)
        if not r:
            raise HTTPException(404, "Běh nenalezen")
        if r["status"] == "běží":
            raise HTTPException(409, "Běh pořád běží")
        r["status"] = "čeká"
        ev.store().put(f"behy/{rid}/beh.json", ev._jdump(r))
        return {"id": rid, "runner": ev.start_run(rid)}
    return _eval_call(run)


@app.get("/api/eval/runs/{rid}/xlsx")
def eval_run_xlsx(rid: str):
    def get(ev):
        data = ev.store().get(f"behy/{rid}/vysledky.xlsx")
        if data is None:
            run = ev.load_run(rid)
            if not run:
                raise HTTPException(404, "Běh nenalezen")
            data = ev.to_xlsx(run, ev.load_rows(rid))     # běh ještě neskončil → export toho, co je hotové
        return data
    return Response(_eval_call(get), media_type=XLSX,
                    headers={"Content-Disposition": f"attachment; filename=evaluace_{rid}.xlsx"})


@app.delete("/api/eval/runs/{rid}", dependencies=ADMIN)
def eval_run_delete(rid: str):
    _eval_call(lambda ev: ev.delete_run(rid))
    return {"deleted": rid}


@app.get("/dokumenty")
def documents_page():
    return FileResponse(STATIC / "dokumenty.html")


@app.get("/sharepoint")
def sharepoint_page():
    return FileResponse(STATIC / "sharepoint.html")


@app.get("/chunking")
def chunking_page():
    return FileResponse(STATIC / "chunking.html")


@app.get("/api/chunking/files")
def chunking_files():
    """Originály v Blob Storage, které jde porovnat (stejné soubory, ze kterých se indexuje)."""
    try:
        from .chunkers import describe
        from .chunking import SUPPORTED
        return {"files": sorted((n for n in az.list_blobs() if Path(n).suffix.lower() in SUPPORTED), key=str.lower),
                "strategies": describe(), "max_configs": chunk_preview.MAX_CONFIGS}
    except Exception as e:
        log.exception("chunking files")
        raise HTTPException(502, str(e))


@app.post("/api/chunking/compare")
async def chunking_compare(configs: str = Form(...), blob: str | None = Form(None),
                           file: UploadFile | None = File(None), enrich: str = Form("title")):
    """Rozdělí jeden dokument několika strategiemi. Dokument: `blob` (název v úložišti) nebo `file`
    (nahraný jen pro náhled – neukládá se). `configs`: JSON [{"strategy", "size", "overlap", "allow_azure"}]."""
    from .chunking import extract
    try:
        parsed = json.loads(configs)
        if not isinstance(parsed, list) or not all(isinstance(c, dict) for c in parsed):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "configs musí být JSON seznam objektů")
    if enrich not in ("none", "title"):
        raise HTTPException(422, "enrich: none | title (llm se v náhledu nepoužívá)")
    try:
        if file is not None and file.filename:
            data = await file.read()
            if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
                raise HTTPException(413, f"Soubor je větší než {MAX_UPLOAD_MB} MB")
            doc = extract(file.filename, data)
        elif blob:
            data, _, meta = az.download_blob(blob)
            doc = extract(blob, data, doc_type=(meta or {}).get("doctype"))
        else:
            raise HTTPException(422, "Vyberte dokument z úložiště nebo nahrajte soubor")
        return chunk_preview.compare(doc, parsed, enrich)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        log.exception("chunking compare")
        raise HTTPException(502, str(e))


# --- Strojová čitelnost předpisů (/citelnost, app/citelnost.py) – nic nezapisuje ------------
# Zpětná vazba autorům předpisů: posudek jazykového modelu (struktura, tabulky, odkazy, pojmy) + rychlá
# kontrola pravidly. Smí oba role – dokument nahraný jen pro kontrolu se neukládá.

@app.get("/citelnost")
def citelnost_page():
    return FileResponse(STATIC / "citelnost.html")


@app.get("/api/citelnost/prompt")
def citelnost_prompt():
    """Výchozí pokyny pro model (editovatelné na stránce) a pevný formát odpovědi."""
    from . import citelnost, cu, docintel
    # Zdroje textu: uložený Markdown / výchozí extrakce / extraktory z configu (cu/docintel jen když jsou nastavené)
    sources = [{"value": "auto", "label": "Uložený Markdown, jinak výchozí extrakce (jako indexace)"}]
    for e in cfg.EXTRACTORS:
        if e == "auto" or (e == "docintel" and not docintel.available()) or (e == "cu" and not cu.available()):
            continue
        sources.append({"value": e, "label": citelnost.SOURCE_LABELS.get(e, e),
                        "paid": e in ("docintel", "cu")})
    return {"prompt": prompty.get("citelnost"), "output_format": citelnost.OUTPUT_FORMAT,
            "max_prompt": citelnost.MAX_PROMPT, "max_context": citelnost.MAX_CONTEXT,
            "sources": sources, "default_extractor": cfg.EXTRACTOR}


@app.post("/api/citelnost")
async def citelnost_analyze(blob: str | None = Form(None), file: UploadFile | None = File(None),
                            llm: bool = Form(True), prompt: str | None = Form(None),
                            context: str | None = Form(None), extractor: str | None = Form(None)):
    """`prompt` = upravené pokyny pro model (prázdné = výchozí), `context` = doplňující kontext k dokumentu.
    Platí jen pro tento běh, nikam se neukládají. `extractor` = odkud vzít text: auto (uložený Markdown
    `_rag-md/`, jinak RAG_EXTRACTOR) | stored | basic | cu | docintel. Originál se nikdy nemění."""
    from . import citelnost
    if len(prompt or "") > citelnost.MAX_PROMPT or len(context or "") > citelnost.MAX_CONTEXT:
        raise HTTPException(422, f"Pokyny max. {citelnost.MAX_PROMPT} a kontext max. {citelnost.MAX_CONTEXT} znaků")
    extractor = (extractor or "auto").strip()
    if extractor not in ("auto", "stored", *cfg.EXTRACTORS):
        raise HTTPException(422, f"Neznámý zdroj textu: {extractor}")
    try:
        stored = None
        if file is not None and file.filename:
            data = await file.read()
            if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
                raise HTTPException(413, f"Soubor je větší než {MAX_UPLOAD_MB} MB")
            name, doc_type = file.filename, None
        elif blob:
            data, _, meta = _blob_or_404(blob)
            name, doc_type = blob, (meta or {}).get("doctype")
            if extractor in ("auto", "stored"):
                stored = citelnost.stored_markdown(blob, data)
        else:
            raise HTTPException(422, "Vyberte dokument z úložiště nebo nahrajte soubor")
        from starlette.concurrency import run_in_threadpool    # volání modelu trvá desítky sekund
        result = await run_in_threadpool(citelnost.analyze, name, data, doc_type, llm, prompt, context,
                                         extractor, stored)
        log.info("CITELNOST %s", json.dumps({"file": name, "score": result["score"], "llm": llm,
                                            "source": result["document"].get("source", {}).get("kind"),
                                            "custom_prompt": bool((prompt or "").strip()),
                                            "context": bool((context or "").strip()),
                                            "llm_error": result.get("llm_error")}, ensure_ascii=False))
        return result
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        log.exception("citelnost")
        raise HTTPException(502, str(e))


# --- Náhled do AI Search (/nahled) – jen čtení --------------------------------------

@app.get("/nahled")
def nahled_page():
    return FileResponse(STATIC / "nahled.html")


@app.get("/api/nahled/indexes")
def nahled_indexes():
    return nahled.allowed()


@app.get("/api/nahled/{index}/schema")
def nahled_schema(index: str):
    try:
        return nahled.schema(index)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        log.exception("nahled schema")
        raise HTTPException(502, str(e))


@app.get("/api/nahled/{index}/documents")
def nahled_documents(index: str, source: str | None = None, doc_type: str | None = None, text: str | None = None,
                     top: int = Query(20, ge=1, le=100), skip: int = Query(0, ge=0, le=100000)):
    try:
        return nahled.documents(index, source=source or None, doc_type=doc_type or None, text=text,
                                top=top, skip=skip)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        log.exception("nahled documents")
        raise HTTPException(502, str(e))


@app.post("/api/export/docx")
def export_docx(req: ExportRequest):
    """Odpověď (jak ji ukázal prohlížeč) jako Word – otázka, odpověď, varování, citované zdroje."""
    from datetime import datetime
    from . import export
    data = export.answer_docx(req.question, req.answer, req.citations, warnings=req.warnings)
    name = f"odpoved_{datetime.now():%Y-%m-%d_%H%M}.docx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.post("/api/feedback")
def feedback(req: FeedbackRequest, request: Request):
    # Zpětná vazba jde do logu → Log Analytics (dotaz: ContainerAppConsoleLogs_CL | where Log_s has "FEEDBACK")
    log.info("FEEDBACK %s", json.dumps({**req.model_dump(), "user": _user(request), "user_id": auth.user_id(request)},
                                       ensure_ascii=False))
    saved = False
    if (user := _history_user(request)) and req.conversation_id and req.turn:
        try:
            saved = history.set_rating(user, req.conversation_id, req.turn, req.rating, req.comment,
                                       reason=req.reason, document=req.document)
        except Exception:
            log.exception("hodnocení do historie")
    return {"ok": True, "saved": saved}


# --- Statistiky využívání (app/statistiky.py, stránka /statistiky) -------------------
# Souhrn smí každý přihlášený (jen čísla, bez textů otázek a bez jmen), podrobnosti jen Admin.

@app.get("/statistiky")
def statistiky_page():
    return FileResponse(STATIC / "statistiky.html")


@app.get("/api/statistiky")
def statistiky_summary(request: Request, days: int = Query(30, ge=1, le=365)):
    from . import statistiky
    try:
        return statistiky.summary(days, me=_history_user(request))
    except Exception as e:
        log.exception("statistiky")
        raise HTTPException(502, str(e))


@app.get("/api/statistiky/admin", dependencies=ADMIN)
def statistiky_detail(days: int = Query(30, ge=1, le=365), limit: int = Query(200, ge=1, le=1000)):
    from . import statistiky
    try:
        return statistiky.detail(days, limit)
    except Exception as e:
        log.exception("statistiky admin")
        raise HTTPException(502, str(e))


@app.get("/api/statistiky/temata", dependencies=ADMIN)
def statistiky_topics(days: int = Query(30, ge=1, le=365)):
    """Naposledy spočítaná témata za období (nebo null) – samotný výpočet volá POST."""
    from . import statistiky
    return {"result": statistiky.topics_cached(days)}


@app.post("/api/statistiky/temata", dependencies=ADMIN)
def statistiky_topics_compute(days: int = Query(30, ge=1, le=365), k: int | None = Query(None, ge=2, le=30)):
    """Shlukne otázky za období do témat (embeddingy + k-means, názvy od modelu). Trvá jednotky až desítky sekund."""
    from . import statistiky
    try:
        return {"result": statistiky.topics(days, k)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("statistiky témata")
        raise HTTPException(502, str(e))


class PricesRequest(BaseModel):
    """Ceník z aplikace: {model: [vstup, výstup]} v USD za 1M tokenů; usd_czk prázdné = výchozí kurz."""
    prices: dict[str, list[float]] = Field(default_factory=dict)
    usd_czk: float | None = None


@app.get("/api/statistiky/cenik", dependencies=ADMIN)
def prices_get():
    from . import cenik
    try:
        return cenik.describe()
    except Exception as e:
        log.exception("ceník")
        raise HTTPException(502, str(e))


@app.put("/api/statistiky/cenik", dependencies=ADMIN)
def prices_save(req: PricesRequest, request: Request):
    """Uloží ceník (jen Admin). Cena ve statistikách se počítá podle něj i zpětně."""
    from . import cenik
    try:
        return cenik.save(req.prices, req.usd_czk, user=_user(request))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("uložení ceníku")
        raise HTTPException(502, str(e))


@app.delete("/api/statistiky/cenik", dependencies=ADMIN)
def prices_reset(request: Request):
    """Vrátí ceník na výchozí hodnoty (config.DEFAULT_PRICES + RAG_PRICES, RAG_USD_CZK)."""
    from . import cenik
    try:
        return cenik.reset(user=_user(request))
    except Exception as e:
        log.exception("reset ceníku")
        raise HTTPException(502, str(e))


# --- Prompty (app/prompty.py, stránka /prompty) ----------------------------------------
# Číst a navrhovat změny smí každý přihlášený, měnit platné prompty pro všechny jen Admin.
# Osobní test běží v prohlížeči: chat posílá upravené prompty v ChatRequest.prompts.

class PromptSaveRequest(BaseModel):
    text: str = Field(max_length=prompty.MAX_CHARS + 1000)
    note: str | None = Field(default=None, max_length=prompty.MAX_MESSAGE)


class PromptProposalRequest(BaseModel):
    key: str = Field(max_length=50)
    text: str = Field(max_length=prompty.MAX_CHARS + 1000)
    message: str = Field(default="", max_length=prompty.MAX_MESSAGE)
    reason: str = Field(max_length=prompty.MAX_MESSAGE)


class PromptDecisionRequest(BaseModel):
    status: Literal["accepted", "rejected"]
    note: str | None = Field(default=None, max_length=prompty.MAX_MESSAGE)
    apply: bool = False        # přijmout a rovnou uložit navržený text pro všechny


def _prompt_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, "Neznámý prompt nebo návrh")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("prompty")
        raise HTTPException(502, str(e))


@app.get("/prompty")
def prompty_page():
    return FileResponse(STATIC / "prompty.html")


@app.get("/api/prompty")
def prompty_list():
    return _prompt_call(prompty.describe)


@app.put("/api/prompty/{key}", dependencies=ADMIN)
def prompty_save(key: str, req: PromptSaveRequest, request: Request):
    """Uloží prompt pro všechny (jen Admin). Platí hned pro chat; indexační prompty až po přeindexování."""
    return _prompt_call(prompty.save, key, req.text, user=_user(request), note=req.note)


@app.delete("/api/prompty/{key}", dependencies=ADMIN)
def prompty_reset(key: str, request: Request):
    return _prompt_call(prompty.reset, key, user=_user(request))


@app.post("/api/prompty/navrhy")
def prompty_propose(req: PromptProposalRequest, request: Request):
    """Návrh změny promptu správcům (kdokoli přihlášený): text + zpráva + zdůvodnění."""
    return _prompt_call(prompty.propose, req.key, req.text, req.message, req.reason,
                        user=_user(request), user_key=_history_user(request))


@app.get("/api/prompty/navrhy")
def prompty_proposals(request: Request):
    """Admin vidí všechny návrhy, běžný uživatel jen svoje (podle přihlášení / ID prohlížeče)."""
    if auth.role(request) == auth.ADMIN:
        return _prompt_call(prompty.proposals)
    if not (user_key := _history_user(request)):
        return []
    return _prompt_call(prompty.proposals, user_key)


@app.post("/api/prompty/navrhy/{pid}", dependencies=ADMIN)
def prompty_decide(pid: str, req: PromptDecisionRequest, request: Request):
    return _prompt_call(prompty.decide, pid, req.status, req.note, req.apply, user=_user(request))


# --- Historie konverzací (app/history.py: Cosmos DB, jinak paměť) -------------------

def _require_user(request: Request) -> str:
    if not (user := _history_user(request)):
        if auth.MODE == "entra":
            log.warning("HISTORIE chybí object ID uživatele %s (claim oid v tokenu?)", _user(request))
            raise HTTPException(401, "Nelze určit přihlášeného uživatele (chybí object ID v tokenu Entra ID)")
        raise HTTPException(400, "Chybí identifikace prohlížeče (hlavička X-Client-Id)")
    return user


@app.get("/api/conversations")
def conversations(request: Request, limit: int = Query(50, ge=1, le=200)):
    try:
        return {"backend": history.backend(), "items": history.list_conversations(_require_user(request), limit)}
    except HTTPException:
        raise
    except Exception as e:
        log.exception("historie")
        raise HTTPException(502, str(e))


@app.get("/api/conversations/{conv_id}")
def conversation(conv_id: str, request: Request):
    if not history.CONV_ID.match(conv_id):
        raise HTTPException(422, "Neplatné ID konverzace")
    conv = history.get_conversation(_require_user(request), conv_id)
    if not conv:
        raise HTTPException(404, "Konverzace nenalezena")
    return conv


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: str, request: Request):
    if not history.CONV_ID.match(conv_id):
        raise HTTPException(422, "Neplatné ID konverzace")
    if not history.delete_conversation(_require_user(request), conv_id):
        raise HTTPException(404, "Konverzace nenalezena")
    return {"deleted": conv_id}
