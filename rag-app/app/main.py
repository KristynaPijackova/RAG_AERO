"""
FastAPI backend + statický frontend pro RAG chatbota nad Azure AI Search.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import azure_clients as az
from . import config as cfg
from . import rag
from . import chunk_preview, history, nahled, trenink

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("rag")

MAX_UPLOAD_MB = 20
STATIC = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Doplní do existujícího indexu nová pole (doc_type, date), aby dotazy na ně nepadaly.
    try:
        if az.index_exists():
            rag.ensure_index()
    except Exception:
        log.exception("Kontrola schématu indexu selhala (aplikace běží dál)")
    yield


app = FastAPI(title="RAG hackathon", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# --- Společné přihlášení (HTTP Basic) ----------------------------------------------
# Jedno jméno a heslo pro všechny, z env proměnných APP_USER / APP_PASSWORD
# (heslo v Container App jako secret). Bez APP_PASSWORD je přihlášení vypnuté.
# Prohlížeč si přihlášení pamatuje do zavření okna. Chrání stránky i API.
APP_USER = os.getenv("APP_USER", "hackathon")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
OPEN_PATHS = {"/api/health"}           # pro kontroly dostupnosti


def _credentials_ok(header: str) -> bool:
    if not header.lower().startswith("basic "):
        return False
    try:
        user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    user_ok = secrets.compare_digest(user.encode(), APP_USER.encode())
    password_ok = secrets.compare_digest(password.encode(), APP_PASSWORD.encode())
    return user_ok and password_ok


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if not APP_PASSWORD or request.url.path in OPEN_PATHS:
        return await call_next(request)
    if _credentials_ok(request.headers.get("authorization", "")):
        return await call_next(request)
    log.info("AUTH odmítnuto %s %s", request.method, request.url.path)
    return Response("Pro vstup do aplikace se přihlaste.", status_code=401, media_type="text/plain; charset=utf-8",
                    headers={"WWW-Authenticate": 'Basic realm="RAG hackathon", charset="UTF-8"'})


class ChatRequest(BaseModel):
    question: str
    history: list[dict] = []
    mode: Literal["keyword", "vector", "hybrid", "hybrid_semantic"] | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    doc_type: str | None = None
    debug: bool = False
    # Pokročilé ladění vyhledávání (viz rag.search a docs/TECHNICKY_PRUVODCE.md)
    rewrite: Literal["off", "llm", "multi"] | None = None
    vector_weight: float | None = Field(default=None, gt=0, le=10)
    min_reranker_score: float | None = Field(default=None, ge=0, le=4)
    expand_refs: bool | None = None        # dohledat články/§, na které nalezený úsek odkazuje
    source: str | None = Field(default=None, max_length=300)   # hledat jen v tomto dokumentu
    neighbors: int | None = Field(default=None, ge=0, le=3)    # sousední úseky ± N k nalezeným
    llm_rerank: bool | None = None         # přeřadit kandidáty chat modelem (0–3) a vyřadit nesouvisející
    answer_check: Literal["off", "flag", "fix"] | None = None   # kontrola odpovědi proti úryvkům
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")   # uložit do historie


class FeedbackRequest(BaseModel):
    question: str
    answer: str
    rating: Literal["up", "down"]
    comment: str | None = None
    mode: str | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{8,64}$")
    turn: int | None = Field(default=None, ge=1)


class ReindexRequest(BaseModel):
    strategy: str | None = None            # název z cfg.CHUNK_STRATEGIES (kontroluje se níž)
    size: int | None = Field(default=None, ge=50, le=8000)     # znaky, u strategie tokens tokeny
    overlap: int | None = Field(default=None, ge=0, le=2000)
    enrich: Literal["none", "title", "llm"] | None = None


def _user(request: Request) -> str | None:
    # Easy Auth (Entra ID) vkládá jméno přihlášeného uživatele do hlavičky
    return request.headers.get("x-ms-client-principal-name")


def _history_user(request: Request) -> str | None:
    """Klíč historie: přihlášený uživatel (Entra ID), jinak náhodné ID prohlížeče z hlavičky X-Client-Id."""
    if (u := _user(request)):
        return "entra:" + u.lower()
    cid = request.headers.get("x-client-id", "")
    return "client:" + cid if history.CLIENT_ID.match(cid) else None


def _settings(req) -> dict:
    return {k: getattr(req, k) for k in ("mode", "top_k", "rewrite", "expand_refs", "neighbors", "llm_rerank",
                                         "answer_check", "source") if getattr(req, k, None) not in (None, "")}


def _save(request: Request, req, result: dict) -> dict | None:
    """Uloží otázku a odpověď do historie; chyba úložiště odpověď nezablokuje."""
    user = _history_user(request)
    if not (user and req.conversation_id):
        return None
    try:
        turn = history.save_turn(user, req.conversation_id, req.question.strip(), result, _settings(req))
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
    return {"user": _user(request)}


@app.get("/api/config")
def config():
    try:
        doc_types = rag.list_doc_types()
    except Exception:
        log.exception("doc types")
        doc_types = []
    from . import chunkers, docintel
    return {"index": az.SEARCH_INDEX, "chat": az.CHAT_DEPLOYMENT, "embedding": az.EMBEDDING_DEPLOYMENT,
            "doc_types": doc_types, "strategies": chunkers.describe(), "docintel": docintel.available(),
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


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), doc_type: str | None = Form(None),
                 strategy: str | None = Form(None), size: int | None = Form(None),
                 overlap: int | None = Form(None), enrich: str | None = Form(None)):
    # Chunking z panelu ve frontendu – ať nově nahrané dokumenty mají stejné úseky jako zbytek indexu
    if strategy and strategy not in cfg.CHUNK_STRATEGIES:
        raise HTTPException(422, f"Neznámá strategie: {strategy}")
    if enrich and enrich not in cfg.ENRICH_MODES:
        raise HTTPException(422, f"Neznámé obohacení: {enrich}")
    results = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
            results.append({"file": f.filename, "error": f"Soubor je větší než {MAX_UPLOAD_MB} MB"})
            continue
        try:
            res = rag.ingest(f.filename, data, f.content_type, doc_type=(doc_type or "").strip() or None,
                             strategy=strategy or None, size=size or None, overlap=overlap,
                             enrich_mode=enrich or None)
            log.info("ingested %s", res)
            results.append(res)
        except Exception as e:
            log.exception("ingest %s", f.filename)
            results.append({"file": f.filename, "error": str(e)})
    return results


@app.post("/api/reindex")
def reindex(req: ReindexRequest):
    """Smaže index a znovu zaindexuje všechny dokumenty z úložiště se zadaným chunkingem."""
    if req.strategy and req.strategy not in cfg.CHUNK_STRATEGIES:
        raise HTTPException(422, f"Neznámá strategie: {req.strategy} (povolené: {', '.join(cfg.CHUNK_STRATEGIES)})")
    try:
        results = rag.reindex_all(strategy=req.strategy, size=req.size, overlap=req.overlap,
                                  enrich_mode=req.enrich)
        log.info("REINDEX %s", json.dumps({"params": req.model_dump(), "files": len(results)}))
        return results
    except Exception as e:
        log.exception("reindex")
        raise HTTPException(502, str(e))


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


@app.delete("/api/documents/{name}")
def delete_document(name: str):
    try:
        removed = rag.delete_source(name)
        az.delete_blob(name)
        return {"file": name, "deleted_chunks": removed}
    except Exception as e:
        log.exception("delete %s", name)
        raise HTTPException(502, str(e))


def _chat_params(req: ChatRequest) -> dict:
    return {"mode": req.mode, "top_k": req.top_k,
            "filter": rag.build_filter(doc_type=req.doc_type, source=(req.source or "").strip() or None),
            "debug": req.debug, "rewrite": req.rewrite, "vector_weight": req.vector_weight,
            "min_reranker_score": req.min_reranker_score, "expand_refs": req.expand_refs,
            "neighbors": req.neighbors, "llm_rerank_on": req.llm_rerank,
            "answer_check": req.answer_check}


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request):
    if not req.question.strip():
        raise HTTPException(400, "Prázdná otázka")
    try:
        result = rag.answer(req.question.strip(), req.history, **_chat_params(req))
    except Exception as e:
        log.exception("chat")
        raise HTTPException(502, str(e))
    if (saved := _save(request, req, result)):
        result["conversation"] = saved
    return result


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest, request: Request):
    """Odpověď jako NDJSON: řádek `meta` (zdroje), řádky `delta` (text), řádek `done` nebo `error`."""
    if not req.question.strip():
        raise HTTPException(400, "Prázdná otázka")

    def events():
        try:
            acc = {"answer": "", "citations": [], "mode": ""}       # pro uložení do historie po dokončení
            for event in rag.answer_stream(req.question.strip(), req.history, **_chat_params(req)):
                t = event.get("type")
                if t == "meta":
                    acc.update(citations=event.get("citations", []), mode=event.get("mode", ""))
                elif t == "delta":
                    acc["answer"] += event.get("text", "")
                elif t == "replace":
                    acc["answer"] = event.get("text", "")
                elif t == "check":
                    acc["check"] = {k: v for k, v in event.items() if k != "type"}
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


@app.post("/api/trenink/reset")
def trenink_reset():
    """Smaže a znovu naplní index cvičiště (po změně app/trenink_data.json)."""
    try:
        return trenink.seed(reset=True)
    except Exception as e:
        log.exception("trenink reset")
        raise HTTPException(502, str(e))


# --- Porovnání chunkingu (/chunking) – nic nezapisuje ---------------------------------

@app.get("/dokumenty")
def documents_page():
    return FileResponse(STATIC / "dokumenty.html")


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


@app.post("/api/feedback")
def feedback(req: FeedbackRequest, request: Request):
    # Zpětná vazba jde do logu → Log Analytics (dotaz: ContainerAppConsoleLogs_CL | where Log_s has "FEEDBACK")
    log.info("FEEDBACK %s", json.dumps({**req.model_dump(), "user": _user(request)}, ensure_ascii=False))
    saved = False
    if (user := _history_user(request)) and req.conversation_id and req.turn:
        try:
            saved = history.set_rating(user, req.conversation_id, req.turn, req.rating, req.comment)
        except Exception:
            log.exception("hodnocení do historie")
    return {"ok": True, "saved": saved}


# --- Historie konverzací (app/history.py: Cosmos DB, jinak paměť) -------------------

def _require_user(request: Request) -> str:
    if not (user := _history_user(request)):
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
