"""
API a stránka hry „Nachytej bota“ (/hra). Logika je v app/hra.py.

Oddělené od main.py (APIRouter), aby šla hra zapnout jedním řádkem: `app.include_router(hra_api.router)`.
Přihlášení hlídá middleware v main.py. Hrát, založit nové kolo i stáhnout úlovky může každý přihlášený –
moderátor není potřeba. Admin navíc může přepsat verdikt, smazat kolo a přidat úlovky do evaluace.
Tým se prokazuje tokenem z připojení (hlavička X-Team-Token), který si drží prohlížeč.

  GET    /hra                                   stránka (hráči, tabule ?tabule=1, správa ?sprava=1)
  POST   /api/hra/hrat                          připojit tým {name} do aktuálního kola (založí ho, když neběží)
  POST   /api/hra/nove-kolo                     ukončit běžící kolo a začít nové (vynuluje tabuli)
  GET    /api/hra-aktivni                       aktuální kolo
  GET    /api/hra                               seznam kol (Admin)
  GET    /api/hra/{g}                           veřejné info o kole
  DELETE /api/hra/{g}                           smazat kolo (Admin)
  POST   /api/hra/{g}/faze                      {phase: hraje | konec} – znovu otevřít / ukončit (Admin)
  GET    /api/hra/{g}/sprava                    týmy a úlovky i s odpověďmi bota (Admin)
  PUT    /api/hra/{g}/ulovky/{tym}/{id}         přepsat verdikt úlovku {verdict, points} (Admin)
  GET    /api/hra/{g}/export.xlsx               úlovky a pořadí do Excelu
  POST   /api/hra/{g}/do-evaluace               uznané a sporné úlovky → evaluační sada Zpětná vazba (Admin)
  GET    /api/hra/{g}/tabule                    pořadí týmů, odznaky, poslední úlovky
  GET    /api/hra/{g}/tymy/{tym}                stav týmu
  POST   /api/hra/{g}/tymy/{tym}/chat           dotaz na bota {question, history}
  POST   /api/hra/{g}/tymy/{tym}/ulovek         nahlásit chybu bota {turn, category, note}
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import auth, hra

log = logging.getLogger("rag")
router = APIRouter()
STATIC = Path(__file__).parent.parent / "static"
ADMIN = [Depends(auth.require_admin)]


def _run(fn, *args, **kwargs):
    """Chyby hry → 4xx s textem pro hráče, chyby modelu / úložiště → 502."""
    try:
        return fn(*args, **kwargs)
    except hra.GameError as e:
        raise HTTPException(e.status, str(e))
    except HTTPException:
        raise
    except Exception as e:
        log.exception("hra")
        raise HTTPException(502, f"Chyba služby, zkuste to prosím znovu ({str(e)[:200]})")


class Phase(BaseModel):
    phase: Literal["hraje", "konec"]


class Join(BaseModel):
    name: str = Field(max_length=60)


class Ask(BaseModel):
    question: str = Field(max_length=1500)
    history: list[dict] = Field(default_factory=list, max_length=12)


class Catch(BaseModel):
    turn: int = Field(ge=1)
    category: str = Field(max_length=30)
    note: str = Field(max_length=1000)


class Override(BaseModel):
    verdict: Literal["uznano", "sporne", "zamitnuto"]
    points: int | None = Field(default=None, ge=0, le=50)


@router.get("/hra")
def page():
    return FileResponse(STATIC / "hra.html")


@router.post("/api/hra/hrat")
def play(req: Join, request: Request):
    """Kdokoli: tým se připojí do aktuálního kola (když žádné neběží, založí se) → {team, token, name, game}."""
    return _run(hra.play, req.name, auth.user_name(request))


@router.post("/api/hra/nove-kolo")
def new_round(request: Request):
    """Kdokoli: ukončí běžící kolo a začne nové. Úlovky starých kol zůstanou uložené."""
    return {"game": hra.public_game(_run(hra.new_round, auth.user_name(request)))}


@router.get("/api/hra-aktivni")
def active():
    game = _run(hra.active_game)
    return {"game": hra.public_game(game) if game else None}


@router.get("/api/hra", dependencies=ADMIN)
def games():
    return {"games": _run(hra.list_games), "storage": "memory" if isinstance(hra.store(), hra.MemoryStore) else "blob"}


@router.get("/api/hra/{gid}")
def info(gid: str):
    return _run(lambda: hra.public_game(hra.load_game(gid.upper())))


@router.delete("/api/hra/{gid}", dependencies=ADMIN)
def delete(gid: str):
    return {"deleted": _run(hra.delete_game, gid.upper())}


@router.post("/api/hra/{gid}/faze", dependencies=ADMIN)
def phase(gid: str, req: Phase):
    return _run(lambda: hra.public_game(hra.set_phase(gid.upper(), req.phase)))


@router.get("/api/hra/{gid}/sprava", dependencies=ADMIN)
def admin(gid: str):
    view = _run(hra.admin_view, gid.upper())
    current = _run(hra.active_game)
    return view | {"active": current["id"] if current else None}


@router.put("/api/hra/{gid}/ulovky/{tid}/{cid}", dependencies=ADMIN)
def override(gid: str, tid: str, cid: str, req: Override, request: Request):
    return _run(hra.override_catch, gid.upper(), tid, cid, req.verdict, req.points, auth.user_name(request))


@router.get("/api/hra/{gid}/export.xlsx")
def export(gid: str):
    data = _run(hra.export_xlsx, gid.upper())
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="nachytej-bota-{gid.upper()}.xlsx"'})


@router.post("/api/hra/{gid}/do-evaluace", dependencies=ADMIN)
def to_eval(gid: str):
    return _run(hra.catches_to_eval, gid.upper())


@router.get("/api/hra/{gid}/tabule")
def scoreboard(gid: str):
    return _run(hra.board, gid.upper())


@router.get("/api/hra/{gid}/tymy/{tid}")
def state(gid: str, tid: str, x_team_token: str = Header(default="")):
    return _run(hra.team_state, gid.upper(), tid, x_team_token)


@router.post("/api/hra/{gid}/tymy/{tid}/chat")
def chat(gid: str, tid: str, req: Ask, x_team_token: str = Header(default="")):
    return _run(hra.ask, gid.upper(), tid, x_team_token, req.question, req.history)


@router.post("/api/hra/{gid}/tymy/{tid}/ulovek")
def catch(gid: str, tid: str, req: Catch, x_team_token: str = Header(default="")):
    return _run(hra.report_catch, gid.upper(), tid, x_team_token, req.turn, req.category, req.note)
