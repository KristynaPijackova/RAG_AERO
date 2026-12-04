"""
API a stránka modulu Změny v předpisu (/zmeny). Logika detekce a schvalování je v app/zmeny.py.

Oddělené od main.py (APIRouter), aby modul šel zapnout jedním řádkem: `app.include_router(zmeny_api.router)`.
Přihlášení hlídá middleware v main.py; role se čte z request.state (app/auth.py).

Oprávnění:
  oba role  – číst, spustit detekci, upravit, přidat ručně, odeslat ke schválení, export
  jen Admin – schválit, vrátit k úpravám, nová detekce u schválené kontroly, smazat kontrolu

Endpointy (dokument se předává v parametru `doc`, název souboru může obsahovat cokoli):
  GET    /zmeny                              stránka
  GET    /api/zmeny                          seznam kontrol (stav, počty)
  POST   /api/zmeny/detekce                  form: blob=<název v úložišti> | file=<nahraná verze>, replace
  GET    /api/zmeny/kontrola?doc=            kontrola (místa, stav, historie)
  PUT    /api/zmeny/kontrola?doc=            uložit úpravy {rev, items, comment}
  POST   /api/zmeny/akce?doc=                {action: odeslat|schvalit|vratit, rev, comment}
                                             schválení zapíše záznam změn do indexu (app/zmeny_rag.py),
                                             vrácení ho odebere; odpověď má "index": {indexed, reason}
  DELETE /api/zmeny/kontrola?doc=            smazat kontrolu (Admin)
  GET    /api/zmeny/stranka?doc=&page=       PNG stránky pro náhled
  POST   /api/zmeny/vyber?doc=               {page, box} → text ve vybrané oblasti (ruční přidání)
  GET    /api/zmeny/export?doc=&format=md|xlsx
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import auth, zmeny, zmeny_rag

log = logging.getLogger("rag")
router = APIRouter()
STATIC = Path(__file__).parent.parent / "static"
MAX_UPLOAD_MB = 20
_page_cache: dict[str, bytes] = {}          # posledních pár zdrojových souborů pro vykreslování stránek


class ChangeItem(BaseModel):
    id: str | None = Field(default=None, max_length=40)
    page: int | None = Field(default=None, ge=1, le=5000)
    location: str | None = Field(default="", max_length=200)
    text: str = Field(default="", max_length=8000)
    context: str | None = Field(default="", max_length=4000)
    kind: Literal["zmena", "nove", "zruseno"] = "zmena"
    accepted: bool = True
    note: str | None = Field(default="", max_length=2000)
    rects: list[list[float]] = Field(default_factory=list, max_length=60)


class ReviewUpdate(BaseModel):
    rev: int
    items: list[ChangeItem] = Field(max_length=zmeny.MAX_ITEMS)
    comment: str | None = Field(default=None, max_length=4000)


class ReviewAction(BaseModel):
    action: Literal["odeslat", "schvalit", "vratit"]
    rev: int
    comment: str = Field(default="", max_length=2000)


class AreaRequest(BaseModel):
    page: int = Field(ge=1, le=5000)
    box: list[float] = Field(min_length=4, max_length=4)


def _who(request: Request) -> tuple[str | None, str | None, bool]:
    role = auth.role(request)
    return auth.user_name(request), auth.ROLE_LABELS.get(role, role), role == auth.ADMIN


def _with_meta(review: dict, request: Request) -> dict:
    _, _, admin = _who(request)
    st = review["status"]
    return {**review, "status_label": zmeny.STATUSES.get(st), "kinds": zmeny.KINDS,
            "can_edit": st != "schvaleno", "can_submit": st == "koncept",
            "can_approve": admin and st != "schvaleno", "can_return": admin and st != "koncept",
            "can_redetect": st != "schvaleno" or admin, "is_admin": admin}


def _load_or_404(doc: str) -> dict:
    try:
        review = zmeny.load(doc)
    except Exception as e:
        log.exception("zmeny load %s", doc)
        raise HTTPException(502, str(e))
    if not review:
        raise HTTPException(404, f"Pro dokument {doc} zatím kontrola změn není")
    return review


def _errors(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except zmeny.Forbidden as e:
        raise HTTPException(403, str(e))
    except zmeny.Conflict as e:
        raise HTTPException(409, str(e))
    except KeyError as e:
        raise HTTPException(404, f"Kontrola {e} neexistuje")
    except ValueError as e:
        raise HTTPException(422, str(e))
    except HTTPException:
        raise
    except Exception as e:
        log.exception("zmeny %s", getattr(fn, "__name__", fn))
        raise HTTPException(502, str(e))


def _source(review: dict) -> bytes:
    key = review["document"] + ":" + (review.get("source") or {}).get("sha", "")
    if key not in _page_cache:
        try:
            data, _ = zmeny.source_data(review)
        except Exception as e:
            log.exception("zmeny zdroj %s", review["document"])
            raise HTTPException(502, f"Zdrojový soubor nejde načíst: {e}")
        if len(_page_cache) >= 4:
            _page_cache.pop(next(iter(_page_cache)))
        _page_cache[key] = data
    return _page_cache[key]


@router.get("/zmeny", include_in_schema=False)
def zmeny_page():
    return FileResponse(STATIC / "zmeny.html")


@router.get("/api/zmeny")
def zmeny_list():
    try:
        return {"reviews": zmeny.list_reviews(), "statuses": zmeny.STATUSES}
    except Exception as e:
        log.exception("zmeny list")
        raise HTTPException(502, str(e))


@router.post("/api/zmeny/detekce")
async def zmeny_detect(request: Request, blob: str | None = Form(None), file: UploadFile | None = File(None),
                       replace: bool = Form(False)):
    """Najde vyznačené změny a založí kontrolu (stav koncept). Existující kontrolu přepíše jen s replace=true."""
    from . import azure_clients as az
    user, role, admin = _who(request)
    if file is not None and file.filename:
        data = await file.read()
        if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(413, f"Soubor je větší než {MAX_UPLOAD_MB} MB")
        name, uploaded = Path(file.filename).name, True
    elif blob:
        try:
            data, _, _ = await run_in_threadpool(az.download_blob, blob)
        except Exception as e:
            if getattr(e, "status", None) == 404 or isinstance(e, KeyError):
                raise HTTPException(404, f"Dokument {blob} není v úložišti")
            raise HTTPException(502, str(e))
        name, uploaded = blob, False
    else:
        raise HTTPException(422, "Vyberte dokument z úložiště nebo nahrajte soubor")
    review = await run_in_threadpool(_errors, zmeny.create, name, data, uploaded, user, role, admin, replace)
    index = await run_in_threadpool(zmeny_rag.sync_review, review)   # koncept → neověřený záznam (nebo pryč)
    log.info("ZMENY %s", json.dumps({"action": "detekce", "doc": name, "items": len(review["items"]),
                                     "uploaded": uploaded, "user": user}, ensure_ascii=False))
    return {**_with_meta(review, request), "index": index}


@router.get("/api/zmeny/kontrola")
def zmeny_get(request: Request, doc: str = Query(..., max_length=300)):
    review = _load_or_404(doc)
    out = _with_meta(review, request)
    out["in_index"] = zmeny_rag.in_index(doc)           # používá ho chatbot (otázky „co se změnilo“)?
    out["unverified_mode"] = zmeny_rag.UNVERIFIED
    if not (review.get("source") or {}).get("uploaded"):
        try:
            _, changed = zmeny.source_data(review)
            out["source_changed"] = changed
        except Exception:
            out["source_missing"] = True
    return out


@router.put("/api/zmeny/kontrola")
def zmeny_update(request: Request, req: ReviewUpdate, doc: str = Query(..., max_length=300)):
    user, role, _ = _who(request)
    items = [i.model_dump() for i in req.items]
    review = _errors(zmeny.update, doc, req.rev, items, req.comment, user, role)
    index = zmeny_rag.sync_review(review)               # úpravy se hned promítnou do (neověřeného) záznamu změn
    return {**_with_meta(review, request), "index": index}


@router.post("/api/zmeny/akce")
def zmeny_action(request: Request, req: ReviewAction, doc: str = Query(..., max_length=300)):
    user, role, admin = _who(request)
    review = _errors(zmeny.transition, doc, req.action, req.rev, user, role, admin, req.comment)
    index = zmeny_rag.sync_review(review)               # schváleno → do indexu, vráceno → z indexu
    log.info("ZMENY %s", json.dumps({"action": req.action, "doc": doc, "user": user, "rev": review["rev"]},
                                    ensure_ascii=False))
    return {**_with_meta(review, request), "index": index}


@router.delete("/api/zmeny/kontrola")
def zmeny_delete(request: Request, doc: str = Query(..., max_length=300)):
    auth.require_admin(request)
    _load_or_404(doc)
    zmeny.delete(doc)
    zmeny_rag.remove(doc)
    log.info("ZMENY %s", json.dumps({"action": "smazat", "doc": doc, "user": auth.user_name(request)}, ensure_ascii=False))
    return {"deleted": doc}


@router.get("/api/zmeny/stranka")
def zmeny_page_png(doc: str = Query(..., max_length=300), page: int = Query(..., ge=1, le=5000),
                   scale: float = Query(1.5, ge=0.5, le=3)):
    review = _load_or_404(doc)
    if not doc.lower().endswith(".pdf"):
        raise HTTPException(422, "Náhled stránek je jen u PDF")
    data = _source(review)
    try:
        png = zmeny.render_page(data, page, scale)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@router.post("/api/zmeny/vyber")
def zmeny_area(req: AreaRequest, doc: str = Query(..., max_length=300)):
    review = _load_or_404(doc)
    if not doc.lower().endswith(".pdf"):
        raise HTTPException(422, "Výběr oblasti je jen u PDF")
    return _errors(zmeny.words_in_area, _source(review), req.page, req.box)


@router.get("/api/zmeny/export")
def zmeny_export(doc: str = Query(..., max_length=300), format: Literal["md", "xlsx"] = "xlsx"):
    review = _load_or_404(doc)
    base = Path(doc).stem + "_zmeny"
    if format == "md":
        body, media, ext = zmeny.export_md(review).encode(), "text/markdown; charset=utf-8", "md"
    else:
        body = zmeny.export_xlsx(review)
        media, ext = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"
    return Response(body, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"zmeny.{ext}\"; filename*=UTF-8''{quote(base)}.{ext}"})
