"""
Změny v nové verzi předpisu: detekce vyznačených míst a jejich kontrola před schválením.

Autoři předpisů vyznačují, co se od minulé verze změnilo – zvýrazněním (žluté pozadí) nebo revizemi ve Wordu.
Tady se tato místa najdou automaticky, uživatel a správce předpisů je zkontrolují, opraví a správce je schválí.

Detekce
-------
PDF (pdfplumber – MIT licence; vykreslení stránek pypdfium2):
  1. **barevné obdélníky pod textem** – zvýraznění z Wordu po exportu do PDF je obyčejný vyplněný obdélník
     v obsahu stránky (příkazy `1 1 0 rg … re f`). Hledají se barvy z `RAG_CHANGE_COLORS` (výchozí žlutá),
  2. **anotace** Highlight / Underline / Squiggly (zvýraznění v Acrobatu, Edgi …) a StrikeOut (= zrušený text).
     Komentář připojený k anotaci se převezme jako poznámka.
  Slovo patří ke změně, když alespoň polovina jeho znaků leží v označené ploše. Souvislá označená slova
  tvoří jedno místo; kontext je buňka tabulky, nebo odstavec kolem.
DOCX (python-docx): zvýrazněné běhy textu (`w:highlight`), vložený text (`w:ins`) a smazaný text (`w:del`)
  ze sledování změn. Místo v dokumentu = nejbližší nadpis.

Co detekce neumí: naskenované stránky (text je jen obrázek), text smazaný bez sledování změn (v nové verzi
už není), změny vyznačené jinak (červené písmo, čára na okraji). Proto je ruční kontrola součást postupu –
v kontrole jde místo přidat i ručně, výběrem oblasti na stránce.

Kontrola a schválení
--------------------
Stav kontroly je v Blob Storage vedle dokumentů: `_rag-zmeny/<dokument>.json` (+ `<dokument>.zdroj`, když se
kontroluje nahraná verze, která v úložišti ještě není). Indexace ani synchronizace tyto soubory neberou.

    koncept ──odeslat──▶ ke_schvaleni ──schválit (Admin)──▶ schvaleno
       ▲                     │                                 │
       └──────vrátit k úpravám (Admin, s komentářem)───────────┘

- Uživatel i Admin: spustit detekci, upravit text, typ a poznámku, označit nález jako „není změna“,
  přidat místo ručně, odeslat ke schválení.
- Jen Admin (správce předpisů): schválit, vrátit k úpravám, spustit detekci znovu u schválené kontroly.
- Schválená kontrola je jen pro čtení. Každá akce se zapíše do historie (kdo, kdy, co).
- Souběžné úpravy hlídá číslo verze `rev` – kdo ukládá nad starší verzí, dostane chybu 409.

Lokálně bez Azure:
    >>> from app import zmeny
    >>> r = zmeny.detect("smernice.pdf", open("smernice.pdf", "rb").read())
    >>> [(i["page"], i["text"]) for i in r["items"]]

📖 pdfplumber: https://github.com/jsvine/pdfplumber
📖 Anotace v PDF (Highlight, QuadPoints): ISO 32000-1, kap. 12.5.6.10
📖 Sledování změn ve Wordu (w:ins, w:del): https://learn.microsoft.com/dotnet/api/documentformat.openxml.wordprocessing.insertedrun
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone

log = logging.getLogger("rag")

PREFIX = "_rag-zmeny/"               # ne .pdf/.docx → indexace ani synchronizace to neberou jako dokument
STATUSES = {"koncept": "Koncept", "ke_schvaleni": "Ke schválení", "schvaleno": "Schváleno"}
KINDS = {"zmena": "Změněno", "nove": "Nové", "zruseno": "Zrušeno"}
SUPPORTED = (".pdf", ".docx")
MAX_CONTEXT = 1500
MAX_ITEMS = 500
TOL = 0.08                           # tolerance barvy (0–1 na kanál)


def _colors() -> list[tuple[float, float, float]]:
    """RAG_CHANGE_COLORS="1,1,0;0,1,0" – barvy zvýraznění (RGB 0–1), oddělené středníkem. Výchozí žlutá."""
    out = []
    for part in os.getenv("RAG_CHANGE_COLORS", "1,1,0").split(";"):
        try:
            rgb = tuple(float(x) for x in part.split(","))
            if len(rgb) == 3:
                out.append(rgb)
        except ValueError:
            log.warning("RAG_CHANGE_COLORS: neplatná barva %r", part)
    return out or [(1.0, 1.0, 0.0)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex[:10]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("­", "")).strip()


# =============================================================================
# Detekce v PDF
# =============================================================================

def _rgb(color) -> tuple[float, float, float] | None:
    """Barva z pdfplumberu (šedá, RGB nebo CMYK) → RGB 0–1."""
    if color is None:
        return None
    if isinstance(color, (int, float)):
        color = (color,)
    try:
        c = [float(x) for x in color]
    except (TypeError, ValueError):
        return None                                  # vzorek (pattern) apod.
    if len(c) == 1:
        return (c[0], c[0], c[0])
    if len(c) == 3:
        return (c[0], c[1], c[2])
    if len(c) == 4:
        k = c[3]
        return ((1 - c[0]) * (1 - k), (1 - c[1]) * (1 - k), (1 - c[2]) * (1 - k))
    return None


def _match(rgb, colors) -> bool:
    return rgb is not None and any(all(abs(a - b) <= TOL for a, b in zip(rgb, c)) for c in colors)


def _marks(page, colors) -> list[dict]:
    """Označené plochy na stránce: [{"box": (x0, top, x1, bottom), "kind", "note"}] v souřadnicích pdfplumberu."""
    marks = []
    area = float(page.width) * float(page.height)
    for r in page.rects:
        if not r.get("fill") or not _match(_rgb(r.get("non_stroking_color")), colors):
            continue
        box = (float(r["x0"]), float(r["top"]), float(r["x1"]), float(r["bottom"]))
        if (box[2] - box[0]) * (box[3] - box[1]) > area * 0.5:
            continue                                 # barevné pozadí celé stránky není zvýraznění
        marks.append({"box": box, "kind": "zmena", "note": ""})

    mb = page.mediabox if hasattr(page, "mediabox") else page.bbox
    x_off, y_top = float(mb[0]), float(mb[3])
    for a in page.annots or []:
        data = a.get("data") or {}
        sub = str(data.get("Subtype", "")).strip("/'\" ")
        if sub not in ("Highlight", "Underline", "Squiggly", "StrikeOut"):
            continue
        kind = "zruseno" if sub == "StrikeOut" else "zmena"
        note = _clean(_pdf_str(data.get("Contents")))
        quads = data.get("QuadPoints") or []
        try:
            quads = [float(q) for q in quads]
        except (TypeError, ValueError):
            quads = []
        if len(quads) >= 8:
            for i in range(0, len(quads) - 7, 8):
                xs, ys = quads[i:i + 8:2], quads[i + 1:i + 8:2]
                marks.append({"box": (min(xs) - x_off, y_top - max(ys), max(xs) - x_off, y_top - min(ys)),
                              "kind": kind, "note": note})
        else:
            marks.append({"box": (float(a["x0"]), float(a["top"]), float(a["x1"]), float(a["bottom"])),
                          "kind": kind, "note": note})
    return marks


def _pdf_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        for enc in ("utf-16", "utf-8", "latin-1"):
            try:
                return v.decode(enc) if enc != "utf-16" or v[:2] in (b"\xfe\xff", b"\xff\xfe") else ""
            except UnicodeDecodeError:
                continue
        return ""
    return str(v)


def _inside(x: float, y: float, box, pad: float = 0.8) -> bool:
    return box[0] - pad <= x <= box[2] + pad and box[1] - pad <= y <= box[3] + pad


def _hit(word: dict, marks: list[dict]) -> dict | None:
    """Značka, ve které leží aspoň polovina znaků slova (podle středů znaků)."""
    chars = word.get("chars") or [word]
    best, best_n = None, 0
    for m in marks:
        n = sum(1 for c in chars if _inside((c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2, m["box"]))
        if n > best_n:
            best, best_n = m, n
    return best if best_n * 2 >= len(chars) else None


def _cell(word: dict, cells: list[tuple]) -> tuple | None:
    x, y = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
    for c in cells:
        if _inside(x, y, c, pad=0):
            return c
    return None


def _lines(words: list[dict]) -> list[list[int]]:
    """Indexy slov po řádcích (pořadí slov z pdfplumberu je po řádcích shora dolů)."""
    lines: list[list[int]] = []
    for i, w in enumerate(words):
        if lines and abs(words[lines[-1][0]]["top"] - w["top"]) <= 2.5 and w["x0"] >= words[lines[-1][-1]]["x0"] - 1:
            lines[-1].append(i)
        else:
            lines.append([i])
    return lines


_ITEM_START = re.compile(r"^(\(\d+\)|\d+(\.\d+)*[.)]|[a-z]\)|[•▪➢►\-–])")


def _paragraphs(lines, words, cells, markers) -> list[int]:
    """Číslo odstavce pro každý řádek. Nový odstavec začíná po větší mezeře, než je obvyklé řádkování
    na stránce, na řádku s odrážkou / číslem bodu a na hranici tabulky."""
    tops = [words[ln[0]]["top"] for ln in lines]
    bots = [max(words[i]["bottom"] for i in ln) for ln in lines]
    gaps = sorted(g for g in (tops[k + 1] - bots[k] for k in range(len(lines) - 1)) if 0 <= g < 30)
    usual = gaps[len(gaps) // 4] if gaps else 2.0       # řádkování uvnitř odstavce (mezer mezi odstavci bývá hodně)
    para, cur = [], 0
    for k, ln in enumerate(lines):
        first = words[ln[0]]
        in_table = any(_cell(words[i], cells) for i in ln)
        if k:
            gap = tops[k] - bots[k - 1]
            text = first["text"]
            marker = any(m[2] <= first["x0"] + 1 and first["x0"] - m[0] < 25 and m[1] < first["bottom"] and m[3] > first["top"]
                         for m in markers)
            if (gap > usual + 2.5 or gap < -2 or _ITEM_START.match(text) or marker
                    or in_table != prev_table):
                cur += 1
        para.append(cur)
        prev_table = in_table
    return para


def _boxes(ws: list[dict]) -> list[list[float]]:
    """Obdélníky pro zvýraznění na náhledu: jeden na řádek (sjednocená slova)."""
    rows: list[list[float]] = []
    for w in ws:
        b = [w["x0"], w["top"], w["x1"], w["bottom"]]
        if rows and abs(rows[-1][1] - b[1]) <= 2.5 and b[0] >= rows[-1][0] - 1:
            r = rows[-1]
            rows[-1] = [min(r[0], b[0]), min(r[1], b[1]), max(r[2], b[2]), max(r[3], b[3])]
        else:
            rows.append(b)
    return [[round(v, 1) for v in r] for r in rows]


def _page_words(page) -> list[dict]:
    """Slova i se znaky. Otočený text (svislé nadpisy sloupců z Wordu) pdfplumber někdy označí jako
    vodorovný a rozloží ho na písmena – příznak `upright` se proto určí z matice znaku znovu."""
    from pdfplumber.utils.text import WordExtractor
    chars = [dict(c, upright=abs(c["matrix"][1]) < 1e-3 and abs(c["matrix"][2]) < 1e-3) if c.get("matrix") else c
             for c in page.chars]
    return WordExtractor(line_dir_rotated="ltr", char_dir_rotated="btt").extract_words(chars, return_chars=True)


def _table_cells(page, colors) -> list[tuple]:
    """Buňky tabulek. Obdélníky zvýraznění se předem odfiltrují – jinak by z nich pdfplumber skládal
    „tabulky“ (pruhy pod několika řádky textu). Tabulka musí mít aspoň jeden řádek se dvěma buňkami."""
    def keep(o):
        return not (o.get("object_type") == "rect" and o.get("fill") and _match(_rgb(o.get("non_stroking_color")), colors))
    out = []
    try:
        for t in page.filter(keep).find_tables():
            if any(sum(1 for c in r.cells if c) >= 2 for r in t.rows):
                out.extend(tuple(float(v) for v in c) for c in t.cells if c)
    except Exception:
        log.debug("zmeny: hledání tabulek selhalo", exc_info=True)
    return out


def _list_markers(page) -> list[tuple]:
    """Malé vykreslené tvary (odrážky seznamů, které nejsou znakem): (x0, top, x1, bottom)."""
    out = []
    for o in list(page.rects) + list(page.curves):
        w, h = float(o["x1"]) - float(o["x0"]), float(o["bottom"]) - float(o["top"])
        if 1 < w < 7 and 1 < h < 7:
            out.append((float(o["x0"]), float(o["top"]), float(o["x1"]), float(o["bottom"])))
    return out


def detect_pdf(data: bytes) -> dict:
    import pdfplumber

    colors = _colors()
    items, pages = [], []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            pages.append([round(float(page.width), 1), round(float(page.height), 1)])
            marks = _marks(page, colors)
            if not marks:
                continue
            words = _page_words(page)
            cells = _table_cells(page, colors)
            lines = _lines(words)
            line_of = {i: ln for ln, idx in enumerate(lines) for i in idx}
            para = _paragraphs(lines, words, cells, _list_markers(page))
            hits = [_hit(w, marks) for w in words]

            # Souvislé označené úseky: stejná značka-druh, stejná buňka tabulky, bez neoznačeného slova mezi
            runs: list[list[int]] = []
            for i, m in enumerate(hits):
                if m is None:
                    continue
                prev = runs[-1][-1] if runs else None
                rotated = (prev is not None and not words[i].get("upright", True) and not words[prev].get("upright", True)
                           and words[i]["x0"] - words[prev]["x1"] < 4)       # svislý nadpis přes víc řádků
                if (prev is not None and prev == i - 1 and hits[prev]["kind"] == m["kind"]
                        and (rotated or (_cell(words[prev], cells) == _cell(words[i], cells)
                                         and para[line_of[prev]] == para[line_of[i]]))):
                    runs[-1].append(i)
                else:
                    runs.append([i])

            for run in runs:
                ws = [words[i] for i in run]
                cell = _cell(ws[0], cells)
                if cell:
                    run_cells = {_cell(w, cells) for w in ws}
                    ctx_idx = [i for i, w in enumerate(words) if _cell(w, cells) in run_cells]
                    if _clean(" ".join(words[i]["text"] for i in ctx_idx)) == _clean(" ".join(w["text"] for w in ws)):
                        # buňka obsahuje jen změněný text → kontext = celý řádek tabulky
                        ctx_idx = [i for i, w in enumerate(words)
                                   if (c := _cell(w, cells)) and abs(c[1] - cell[1]) < 1 and abs(c[3] - cell[3]) < 1]
                else:
                    ps = {para[line_of[run[0]]], para[line_of[run[-1]]]}
                    ctx_idx = [i for ln, idx in enumerate(lines) if para[ln] in ps for i in idx]
                text = _clean(" ".join(w["text"] for w in ws))
                context = _clean(" ".join(words[i]["text"] for i in ctx_idx))
                notes = list(dict.fromkeys(hits[i]["note"] for i in run if hits[i]["note"]))
                items.append({
                    "page": page.page_number,
                    "location": f"str. {page.page_number}" + (" · tabulka" if cell else ""),
                    "text": text,
                    "context": "" if context == text else context[:MAX_CONTEXT],
                    "kind": hits[run[0]]["kind"],
                    "note": " | ".join(notes)[:2000],
                    "rects": _boxes(ws),
                })
        scanned = sum(1 for p in pdf.pages if not (p.chars or []))
    return {"items": items, "pages": pages, "scanned_pages": scanned}


def words_in_area(data: bytes, page_no: int, box: list[float]) -> dict:
    """Text ve vybrané oblasti stránky (ruční přidání místa). `box` = [x0, top, x1, bottom] v bodech PDF."""
    import pdfplumber
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if not 1 <= page_no <= len(pdf.pages):
            raise ValueError(f"Stránka {page_no} neexistuje")
        page = pdf.pages[page_no - 1]
        words = _page_words(page)
        mark = [{"box": tuple(box), "kind": "zmena", "note": ""}]
        ws = [w for w in words if _hit(w, mark)]
        return {"text": _clean(" ".join(w["text"] for w in ws)), "rects": _boxes(ws) or [[round(v, 1) for v in box]]}


def render_page(data: bytes, page_no: int, scale: float = 1.5) -> bytes:
    """PNG stránky (pypdfium2, přichází s pdfplumberem). Zvýraznění kreslí prohlížeč přes obrázek."""
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    try:
        if not 1 <= page_no <= len(pdf):
            raise ValueError(f"Stránka {page_no} neexistuje")
        img = pdf[page_no - 1].render(scale=scale, draw_annots=True).to_pil()
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        return buf.getvalue()
    finally:
        pdf.close()


# =============================================================================
# Detekce v DOCX (zvýraznění + sledování změn)
# =============================================================================

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def detect_docx(data: bytes) -> dict:
    import docx

    d = docx.Document(io.BytesIO(data))
    body = d.element.body
    items, heading = [], ""
    for p in body.iter(W + "p"):
        style = p.find(f"{W}pPr/{W}pStyle")
        sval = (style.get(W + "val") if style is not None else "") or ""
        runs = []                                      # (text, kind | None)
        for r in p.iter(W + "r"):
            parent = r.getparent()
            text = "".join(t.text or "" for t in r if t.tag in (W + "t", W + "delText", W + "tab"))
            if r.find(W + "tab") is not None and not text:
                text = " "
            if not text:
                continue
            hl = r.find(f"{W}rPr/{W}highlight")
            if parent.tag == W + "del":
                kind = "zruseno"
            elif parent.tag == W + "ins":
                kind = "nove"
            elif hl is not None and hl.get(W + "val", "none") != "none":
                kind = "zmena"
            else:
                kind = None
            runs.append((text, kind))
        full = _clean("".join(t for t, k in runs if k != "zruseno"))
        if re.match(r"(?i)^(heading|nadpis|title)", sval) and full:
            heading = full[:120]
        cur_text, cur_kind = "", None
        for text, kind in runs + [("", None)]:
            if kind == cur_kind and kind is not None:
                cur_text += text
                continue
            if cur_kind is not None and _clean(cur_text):
                t = _clean(cur_text)
                items.append({"page": None, "location": heading or "", "text": t,
                              "context": "" if full == t else full[:MAX_CONTEXT],
                              "kind": cur_kind, "note": "", "rects": []})
            cur_text, cur_kind = text, kind
    return {"items": items, "pages": [], "scanned_pages": 0}


def detect(name: str, data: bytes) -> dict:
    """Najde vyznačené změny. Vrací {"items": [...], "pages": [[šířka, výška], …], "scanned_pages": n}."""
    low = name.lower()
    if low.endswith(".pdf"):
        r = detect_pdf(data)
    elif low.endswith(".docx"):
        r = detect_docx(data)
    else:
        raise ValueError("Změny umím hledat jen v PDF a DOCX")
    for it in r["items"][:MAX_ITEMS]:
        it.update(id=_new_id(), source="auto", accepted=True, original_text=it["text"])
    r["items"] = r["items"][:MAX_ITEMS]
    return r


# =============================================================================
# Uložení a schvalovací postup
# =============================================================================

class Conflict(Exception):
    """Stav kontroly se mezitím změnil (jiný uživatel / jiná záložka) nebo akce v tomto stavu nejde."""


class Forbidden(Exception):
    pass


_lock = threading.Lock()                # v rámci jedné instance; mezi instancemi hlídá rev


ARCHIVE = PREFIX + "archiv/"
AUTO_USER = "automaticky (indexace)"


def archive(review: dict) -> None:
    """Schválenou kontrolu předchozí verze uloží do archivu, než ji nahradí nová detekce."""
    from . import azure_clients as az
    if review.get("status") != "schvaleno":
        return
    stamp = re.sub(r"[^0-9T]", "", review.get("approved_at") or _now())[:15]
    az.upload_blob(f"{ARCHIVE}{review['document']}/{stamp}.json",
                   json.dumps(review, ensure_ascii=False, indent=1).encode(), "application/json")


def review_blob(name: str) -> str:
    return PREFIX + name + ".json"


def source_blob(name: str) -> str:
    return PREFIX + name + ".zdroj"


def _is_missing(e: Exception) -> bool:
    return getattr(e, "status", None) == 404 or isinstance(e, KeyError)


def load(name: str) -> dict | None:
    from . import azure_clients as az
    try:
        data, _, _ = az.download_blob(review_blob(name))
    except Exception as e:
        if _is_missing(e):
            return None
        raise
    review = json.loads(data or b"{}")
    return review if isinstance(review, dict) else None


def _store(review: dict) -> None:
    from . import azure_clients as az
    az.upload_blob(review_blob(review["document"]),
                   json.dumps(review, ensure_ascii=False, indent=1).encode(), "application/json")


def list_reviews() -> list[dict]:
    from . import azure_clients as az
    out = []
    for b in az.list_blob_items(prefix=PREFIX):
        if not b["name"].endswith(".json") or b["name"].startswith(ARCHIVE):
            continue
        try:
            r = load(b["name"][len(PREFIX):-len(".json")])
        except Exception:
            log.exception("zmeny: nečitelná kontrola %s", b["name"])
            continue
        if r:
            out.append(summary(r))
    return sorted(out, key=lambda r: r.get("updated_at") or "", reverse=True)


def summary(r: dict) -> dict:
    items = r.get("items") or []
    return {"document": r["document"], "status": r["status"], "status_label": STATUSES.get(r["status"]),
            "rev": r.get("rev"), "uploaded": (r.get("source") or {}).get("uploaded", False),
            "items": len(items), "accepted": sum(1 for i in items if i.get("accepted")),
            "updated_at": r.get("updated_at"), "updated_by": r.get("updated_by"),
            "approved_at": r.get("approved_at"), "approved_by": r.get("approved_by")}


def source_data(review: dict) -> tuple[bytes, bool]:
    """Obsah kontrolovaného souboru a příznak, zda se od detekce změnil (jen u dokumentu z úložiště)."""
    from . import azure_clients as az
    src = review.get("source") or {}
    if src.get("uploaded"):
        data, _, _ = az.download_blob(source_blob(review["document"]))
        return data, False
    data, _, _ = az.download_blob(review["document"])
    return data, hashlib.sha1(data).hexdigest() != src.get("sha")


def _log(review: dict, user: str | None, role: str | None, action: str, detail: str = "") -> None:
    review.setdefault("history", []).append({"at": _now(), "user": user or "—", "role": role or "",
                                             "action": action, "detail": detail[:500]})
    review["updated_at"], review["updated_by"] = review["history"][-1]["at"], user or "—"


def create(name: str, data: bytes, uploaded: bool, user: str | None, role: str | None,
           is_admin: bool, replace: bool = False) -> dict:
    """Spustí detekci a založí (nebo přepíše) kontrolu ve stavu koncept."""
    from . import azure_clients as az
    if not name.lower().endswith(SUPPORTED):
        raise ValueError("Změny umím hledat jen v PDF a DOCX")
    with _lock:
        old = load(name)
        if old:
            if old["status"] == "schvaleno" and not is_admin:
                raise Forbidden("Kontrola je schválená – detekci znovu může spustit jen správce (Admin).")
            if not replace:
                raise Conflict("Pro tento dokument už kontrola existuje. Nová detekce přepíše ruční úpravy – potvrďte ji.")
        result = detect(name, data)
        if uploaded:
            az.upload_blob(source_blob(name), data, "application/octet-stream")
        if old:
            archive(old)
        review = _new_review(name, data, uploaded, result, old)
        n = len(result["items"])
        _log(review, user, role, "detekce" if not old else "nova_detekce",
             f"{n} míst" + (", nahraná verze" if uploaded else "") +
             (f", {result['scanned_pages']} str. bez textu (sken)" if result["scanned_pages"] else ""))
        _store(review)
        return review


def auto_create(name: str, data: bytes, old: dict | None = None) -> dict | None:
    """Detekce při indexaci (app/zmeny_rag.on_ingest): založí koncept kontroly, když dokument má vyznačená
    místa. Schválenou kontrolu předchozí verze archivuje. Bez vyznačených míst kontrolu nezaloží
    (a kontrolu předchozí verze odebere). Vrací novou kontrolu, nebo None."""
    with _lock:
        result = detect(name, data)
        if old:
            archive(old)
        if not result["items"]:
            if old:
                delete(name)
            return None
        review = _new_review(name, data, False, result, old)
        _log(review, AUTO_USER, "", "detekce_auto",
             f"{len(result['items'])} míst při indexaci" + (" (nová verze dokumentu)" if old else "") +
             (f", {result['scanned_pages']} str. bez textu (sken)" if result["scanned_pages"] else ""))
        _store(review)
        return review


def _new_review(name: str, data: bytes, uploaded: bool, result: dict, old: dict | None) -> dict:
    return {
        "document": name, "status": "koncept", "rev": (old or {}).get("rev", 0) + 1,
        "source": {"uploaded": uploaded, "sha": hashlib.sha1(data).hexdigest(), "size": len(data),
                   "pages": result["pages"], "scanned_pages": result["scanned_pages"],
                   "colors": [list(c) for c in _colors()]},
        "items": result["items"], "comment": "", "history": (old or {}).get("history", []),
        "created_at": _now(), "approved_at": None, "approved_by": None,
    }


EDITABLE = ("text", "kind", "accepted", "note")


def update(name: str, rev: int, items: list[dict], comment: str | None, user: str | None, role: str | None) -> dict:
    """Uloží úpravy. Automaticky nalezená místa nejde smazat, jen označit jako „není změna“ (accepted=False);
    u nich se mění jen text, typ, poznámka a příznak. Ručně přidaná místa jde měnit i mazat."""
    with _lock:
        review = _get_for_write(name, rev)
        old = {i["id"]: i for i in review["items"]}
        out, seen, changed = [], set(), 0
        for it in items[:MAX_ITEMS]:
            iid = it.get("id")
            if iid in old and iid not in seen:
                cur = dict(old[iid])
                for f in EDITABLE:
                    if f in it and it[f] != cur.get(f):
                        cur[f] = it[f]
                        changed += 1
                if cur.get("source") == "manual":        # ruční místo: i umístění a kontext
                    for f in ("page", "location", "context", "rects"):
                        if f in it:
                            cur[f] = it[f]
                out.append(cur)
                seen.add(iid)
            elif iid not in old:                        # nové ruční místo
                out.append({"id": _new_id(), "source": "manual", "original_text": "",
                            **{f: it.get(f) for f in ("page", "location", "text", "context", "kind", "note", "rects")},
                            "accepted": bool(it.get("accepted", True))})
                changed += 1
        removed = [i for i in review["items"] if i["id"] not in seen and i.get("source") == "manual"]
        for i in review["items"]:                       # automatická místa, která klient neposlal, zůstanou
            if i["id"] not in seen and i.get("source") != "manual":
                out.append(i)
        out.sort(key=lambda i: ((i.get("page") or 0), (i.get("rects") or [[0, 0]])[0][1]))
        review["items"] = out
        if comment is not None:
            review["comment"] = comment
        review["rev"] += 1
        _log(review, user, role, "uprava", f"{changed} změn" + (f", {len(removed)} ručních míst odebráno" if removed else ""))
        _store(review)
        return review


def _get_for_write(name: str, rev: int) -> dict:
    review = load(name)
    if not review:
        raise KeyError(name)
    if review["status"] == "schvaleno":
        raise Conflict("Kontrola je schválená a nejde upravovat. Správce ji může vrátit k úpravám.")
    if review["rev"] != rev:
        raise Conflict(f"Kontrolu mezitím upravil {review.get('updated_by') or 'někdo jiný'} "
                       f"({review.get('updated_at')}). Načtěte ji znovu.")
    return review


def transition(name: str, action: str, rev: int, user: str | None, role: str | None, is_admin: bool,
               comment: str = "") -> dict:
    """odeslat (koncept → ke_schvaleni), schvalit (→ schvaleno, Admin), vratit (→ koncept, Admin)."""
    with _lock:
        review = load(name)
        if not review:
            raise KeyError(name)
        if review["rev"] != rev:
            raise Conflict(f"Kontrolu mezitím upravil {review.get('updated_by') or 'někdo jiný'}. Načtěte ji znovu.")
        st = review["status"]
        if action == "odeslat":
            if st != "koncept":
                raise Conflict("Odeslat ke schválení jde jen koncept.")
            review["status"] = "ke_schvaleni"
        elif action == "schvalit":
            if not is_admin:
                raise Forbidden("Schválit smí jen správce předpisů (role Admin).")
            if st == "schvaleno":
                raise Conflict("Kontrola už je schválená.")
            review.update(status="schvaleno", approved_at=_now(), approved_by=user or "—")
        elif action == "vratit":
            if not is_admin:
                raise Forbidden("Vrátit k úpravám smí jen správce předpisů (role Admin).")
            if st == "koncept":
                raise Conflict("Kontrola už je v konceptu.")
            if not comment.strip():
                raise ValueError("Napište, co je potřeba opravit.")
            review.update(status="koncept", approved_at=None, approved_by=None)
        else:
            raise ValueError(f"Neznámá akce {action}")
        review["rev"] += 1
        acc = sum(1 for i in review["items"] if i.get("accepted"))
        _log(review, user, role, action, comment.strip() or (f"{acc} potvrzených změn" if action == "schvalit" else ""))
        _store(review)
        return review


def delete(name: str) -> None:
    from . import azure_clients as az
    for b in (review_blob(name), source_blob(name)):
        try:
            az.delete_blob(b)
        except Exception as e:
            log.warning("zmeny: smazání %s: %s", b, e)


# =============================================================================
# Export
# =============================================================================

def export_md(review: dict) -> str:
    acc = [i for i in review["items"] if i.get("accepted")]
    lines = [f"# Změny v dokumentu {review['document']}", "",
             f"Stav: **{STATUSES.get(review['status'])}**" +
             (f" – schválil {review['approved_by']} {review['approved_at'][:10]}" if review.get("approved_at") else ""), ""]
    if review.get("comment"):
        lines += [f"Shrnutí: {review['comment']}", ""]
    lines += ["| # | Místo | Typ | Text | Kontext | Poznámka |", "|---|---|---|---|---|---|"]
    esc = lambda s: (s or "").replace("|", "/").replace("\n", " ")
    for n, i in enumerate(acc, 1):
        lines.append(f"| {n} | {esc(i.get('location'))} | {KINDS.get(i.get('kind'), '')} | {esc(i.get('text'))} | "
                     f"{esc(i.get('context'))} | {esc(i.get('note'))} |")
    return "\n".join(lines) + "\n"


def export_xlsx(review: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Změny"
    ws.append(["Dokument", review["document"]])
    ws.append(["Stav", STATUSES.get(review["status"])])
    ws.append(["Schválil", f"{review.get('approved_by') or ''} {(review.get('approved_at') or '')[:10]}".strip()])
    ws.append(["Shrnutí", review.get("comment") or ""])
    ws.append([])
    ws.append(["#", "Strana", "Místo", "Typ", "Je změna", "Text", "Původně nalezeno", "Kontext", "Poznámka", "Zdroj"])
    for c in ws[6]:
        c.font = Font(bold=True)
    for n, i in enumerate(review["items"], 1):
        ws.append([n, i.get("page"), i.get("location"), KINDS.get(i.get("kind"), ""), "ano" if i.get("accepted") else "ne",
                   i.get("text"), i.get("original_text"), i.get("context"), i.get("note"),
                   "automaticky" if i.get("source") == "auto" else "ručně"])
    for col, w in zip("ABCDEFGHIJ", (5, 8, 16, 11, 9, 60, 40, 70, 40, 12)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=7):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    h = wb.create_sheet("Historie")
    h.append(["Kdy", "Kdo", "Role", "Akce", "Detail"])
    for e in review.get("history", []):
        h.append([e["at"], e["user"], e["role"], e["action"], e["detail"]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
