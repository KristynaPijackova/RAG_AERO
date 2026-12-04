"""
Schválené změny předpisů v RAG: záznam změn v indexu (A) a odpovědi na otázky „co se změnilo“ (B).

A) Záznam změn v indexu
-----------------------
Do indexu se zapíše jeden úsek navíc – **záznam změn**: `is_changes = true`, `chunk = -2` (karta dokumentu
má −1), `changes_verified` = schválil ho správce, `changes_approved_at` = datum schválení.

**Automaticky při indexaci** (RAG_CHANGES_AUTODETECT=on): rag.ingest zavolá `on_ingest` → najdou se vyznačená
místa, založí se koncept kontroly (autor „automaticky (indexace)“) a záznam se hned zapíše jako
**neověřený** (RAG_CHANGES_UNVERIFIED=on) – chatbot změny použije a řekne, že je zatím neověřil správce.
Každá úprava v kontrole (oprava textu, zamítnutí, ruční místo) záznam přepíše; po schválení je ověřený.
Schválená kontrola předchozí verze se při nové verzi archivuje (`_rag-zmeny/archiv/`).
Rozpracovanou kontrolu nahrané verze (která ještě není v úložišti) indexace nepřepíše.
Text obsahuje název, číslo a téma dokumentu (z karty), shrnutí a seznam potvrzených změn, takže ho najde
i běžné hybridní vyhledávání („změny“ + téma dokumentu).

- Zapisuje se jen když v indexu je **ta verze dokumentu, která se kontrolovala**
  (otisk SHA-1 souboru). Jinak záznam počká: při nahrání / přeindexování / synchronizaci dokumentu se
  doplní sám (`restore`, volá rag.ingest).
- Bez RAG_CHANGES_UNVERIFIED jde do indexu jen schválená kontrola (vrácení k úpravám ji odebere).
- Smazání kontroly záznam z indexu odebere.
- Smazání dokumentu ho odebere s ostatními úseky (rag.delete_source).

B) Otázky na změny
------------------
`route()` volá rag.retrieve_for_question před běžným vyhledáváním:
1. pozná otázku na změny (pravidla: změnilo, změny, nového, novinky, aktualizace, oproti předchozí verzi …),
2. najde dokument – podle filtru `source`, čísla předpisu, předchozí odpovědi (navazující otázka) nebo
   vyhledáním v kartách dokumentů podle tématu („…pojednává o parkovacích stáních“),
3. vrátí záznam změn + kartu dokumentu jako úryvky pro model. Když dokument schválené změny nemá, vrátí
   místo záznamu krátkou informaci o stavu kontroly – model pak řekne, že přehled změn není, a nic nevymýšlí.
Otázka bez konkrétního dokumentu („Které předpisy se změnily v září?“) → seznam záznamů změn podle data.

Vypnutí: RAG_CHANGES_ROUTE=off (záznamy v indexu zůstanou, jen se nepoužije cesta B).
"""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from datetime import date

from . import azure_clients as az

log = logging.getLogger("rag")

CHANGES_CHUNK = -2
def _on(name: str, default: str = "on") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "off", "false", "ne", "no")


ROUTE = _on("RAG_CHANGES_ROUTE")              # cesta B pro otázky na změny
AUTODETECT = _on("RAG_CHANGES_AUTODETECT")    # detekce změn při indexaci → koncept kontroly
UNVERIFIED = _on("RAG_CHANGES_UNVERIFIED")    # neschválené (automaticky nalezené) změny do indexu se štítkem
MAX_ITEMS_IN_TEXT = 120
KIND_LABELS = {"zmena": "Změněno", "nove": "Nové", "zruseno": "Zrušeno"}
FIELDS = ("id,title,source,page,chunk,content,doc_type,date,context,parent,doc_code,doc_owner,valid_from,is_card,"
          "is_changes,changes_approved_at,changes_verified")


def _fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


# =============================================================================
# A) Záznam změn v indexu
# =============================================================================

def _q(v: str) -> str:
    return v.replace("'", "''")


def _card(source: str) -> dict | None:
    res = az.search({"search": "*", "filter": f"source eq '{_q(source)}' and is_card eq true",
                     "select": "id,title,source,doc_type,date,doc_code,doc_owner,doc_keywords,valid_from,doc_meta,source_version",
                     "top": 1})
    return (res.get("value") or [None])[0]


def _any_chunk(source: str) -> dict | None:
    res = az.search({"search": "*", "filter": f"source eq '{_q(source)}' and is_card ne true",
                     "select": "id,title,source,doc_type,date,doc_code,doc_owner,doc_keywords,valid_from,source_version",
                     "top": 1})
    return (res.get("value") or [None])[0]


def changes_text(review: dict, title: str, code: str | None, meta: dict) -> str:
    from . import zmeny
    acc = [i for i in review.get("items") or [] if i.get("accepted") and (i.get("text") or "").strip()]
    verified = review.get("status") == "schvaleno"
    when = (review.get("approved_at") or "")[:10]
    if verified:
        head = f"Schválené změny v dokumentu {title}" + (f" ({code})" if code else "")
    else:
        head = f"Změny v dokumentu {title}" + (f" ({code})" if code else "") + " – NEOVĚŘENÉ"
    if meta.get("version"):
        head += f", verze {meta['version']}"
    if verified:
        head += (f", schváleno {when}" if when else "") + \
                (f" ({review.get('approved_by')})" if review.get("approved_by") not in (None, "", "—") else "") + "."
    else:
        head += (". Nalezeny automaticky podle vyznačení v dokumentu; správce předpisů je zatím neschválil "
                 f"(stav kontroly: {zmeny.STATUSES.get(review.get('status'), review.get('status'))}). "
                 "Při odpovědi uveď, že jde o neověřený přehled změn.")
    lines = [head]
    about = meta.get("summary") or ""
    if meta.get("keywords"):
        about += (" " if about else "") + "Klíčová slova: " + ", ".join(meta["keywords"][:15]) + "."
    if about:
        lines.append(f"O čem dokument je: {about}")
    if (review.get("comment") or "").strip():
        lines.append(f"Shrnutí změn: {review['comment'].strip()}")
    lines.append(f"Seznam změn ({len(acc)}):" if acc else "Kontrola nepotvrdila žádnou změnu.")
    for i in acc[:MAX_ITEMS_IN_TEXT]:
        where = i.get("location") or (f"str. {i['page']}" if i.get("page") else "")
        ctx = (i.get("context") or "").strip()
        line = f"- [{KIND_LABELS.get(i.get('kind'), 'Změněno')}] {where + ': ' if where else ''}„{i['text'].strip()}“"
        if ctx and ctx != i["text"].strip():
            line += f" (v kontextu: {ctx[:400]})"
        if (i.get("note") or "").strip():
            line += f" – pozn.: {i['note'].strip()}"
        lines.append(line)
    if len(acc) > MAX_ITEMS_IN_TEXT:
        lines.append(f"… a dalších {len(acc) - MAX_ITEMS_IN_TEXT} změn (celý přehled na stránce Změny v předpisu).")
    return "\n".join(lines)


def index_review(review: dict, data_sha: str | None = None) -> dict:
    """Zapíše záznam změn schválené kontroly do indexu. Vrací {"indexed": bool, "reason": str}.
    `data_sha` = otisk právě indexovaného souboru (z rag.ingest); jinak se ověří proti originálu v úložišti."""
    from . import rag
    source = review["document"]
    verified = review.get("status") == "schvaleno"
    if not verified and not UNVERIFIED:
        return {"indexed": False, "reason": "kontrola není schválená"}
    if not verified and not any(i.get("accepted") and (i.get("text") or "").strip() for i in review.get("items") or []):
        remove(source)
        return {"indexed": False, "reason": "žádná potvrzená změna"}
    if not az.index_exists():
        return {"indexed": False, "reason": "index neexistuje"}
    rag._ensure_schema_once()
    want = (review.get("source") or {}).get("sha")
    if data_sha is None:
        import hashlib
        try:
            blob, _, _ = az.download_blob(source)
            data_sha = hashlib.sha1(blob).hexdigest()
        except Exception:
            return {"indexed": False, "reason": "dokument není v úložišti – záznam změn se doplní po jeho nahrání"}
    if want and data_sha != want:
        return {"indexed": False, "reason": "v úložišti je jiná verze dokumentu, než jaká se kontrolovala – "
                                            "záznam změn se doplní po nahrání schválené verze"}
    base = _card(source) or _any_chunk(source)
    if not base:
        return {"indexed": False, "reason": "dokument není zaindexovaný – záznam změn se doplní při indexaci"}
    try:
        meta = json.loads(base.get("doc_meta") or "{}")
    except ValueError:
        meta = {}
    title = meta.get("title") or base.get("title") or source
    text = changes_text(review, title, base.get("doc_code"), meta)
    context = f"Změny a novinky v předpisu {title}" + (f" ({base['doc_code']})" if base.get("doc_code") else "") + \
              " – co se změnilo oproti předchozí verzi" + ("" if verified else " (neověřeno)")
    pages = sorted({i["page"] for i in review.get("items") or [] if i.get("accepted") and i.get("page")})
    vector = az.embed([f"{context}\n{text}"])[0]
    approved = (review.get("approved_at") or None) if verified else None
    if approved and not approved.endswith("Z") and "+" not in approved[10:]:
        approved += "Z"
    az.index_documents([{
        "@search.action": "mergeOrUpload",
        "id": rag._doc_key(source, CHANGES_CHUNK),
        "content": text, "context": context, "title": title, "source": source,
        "page": pages[0] if pages else 1, "chunk": CHANGES_CHUNK,
        "doc_type": base.get("doc_type"), "date": base.get("date"),
        "doc_code": base.get("doc_code"), "doc_owner": base.get("doc_owner"),
        "doc_keywords": base.get("doc_keywords") or [], "valid_from": base.get("valid_from"),
        "source_version": base.get("source_version"),
        "is_card": False, "is_changes": True, "changes_approved_at": approved, "changes_verified": verified,
        "contentVector": vector,
    }])
    log.info("ZMENY index %s: %s záznam změn (%d položek)", source, "ověřený" if verified else "NEOVĚŘENÝ",
             sum(1 for i in review.get("items") or [] if i.get("accepted")))
    return {"indexed": True, "verified": verified, "reason": ""}


def in_index(source: str) -> bool:
    from . import rag
    try:
        if not az.index_exists():
            return False
        res = az.search({"search": "*", "filter": f"id eq '{_q(rag._doc_key(source, CHANGES_CHUNK))}'",
                         "select": "id", "top": 1})
        return bool(res.get("value"))
    except Exception:
        return False


def remove(source: str) -> None:
    from . import rag
    try:
        if az.index_exists():
            az.index_documents([{"@search.action": "delete", "id": rag._doc_key(source, CHANGES_CHUNK)}])
    except Exception as e:
        log.warning("ZMENY: odebrání záznamu změn %s z indexu: %s", source, e)


def sync_review(review: dict | None, source: str | None = None) -> dict:
    """Po akci v kontrole (detekce, úprava, odeslání, schválení, vrácení): zapsat aktuální stav – ověřený,
    nebo neověřený (RAG_CHANGES_UNVERIFIED); jinak odebrat. Chyba indexu akci v kontrole nezablokuje."""
    try:
        if review and (review.get("status") == "schvaleno" or UNVERIFIED):
            return index_review(review)
        remove(source or (review or {}).get("document"))
        return {"indexed": False, "reason": "kontrola není schválená"}
    except Exception as e:
        log.exception("ZMENY index")
        return {"indexed": False, "reason": f"chyba indexu: {e}"}


def on_ingest(source: str, data: bytes, data_sha: str | None = None) -> None:
    """Volá rag.ingest po zaindexování dokumentu.
    - kontrola této verze existuje → záznam změn zpět do indexu (ověřený / neověřený),
    - jiná verze nebo žádná kontrola → nová detekce (RAG_CHANGES_AUTODETECT) a neověřený záznam,
    - rozpracovaná kontrola nahrané verze (ještě není v úložišti) → nechat být."""
    import hashlib
    from . import zmeny
    sha = data_sha or hashlib.sha1(data).hexdigest()
    try:
        review = zmeny.load(source)
        if review and (review.get("source") or {}).get("sha") == sha:
            if review.get("status") == "schvaleno" or UNVERIFIED:
                r = index_review(review, sha)
                if not r["indexed"]:
                    log.info("ZMENY %s: záznam změn nedoplněn – %s", source, r["reason"])
            return
        if review and (review.get("source") or {}).get("uploaded") and review.get("status") != "schvaleno":
            log.info("ZMENY %s: rozpracovaná kontrola nahrané verze – automatická detekce ji nepřepíše", source)
            return
        if not AUTODETECT or not source.lower().endswith(zmeny.SUPPORTED):
            return
        new = zmeny.auto_create(source, data, review)
        if new:
            log.info("ZMENY %s: automaticky nalezeno %d míst → koncept kontroly", source, len(new["items"]))
            if UNVERIFIED:
                index_review(new, sha)
    except Exception as e:
        log.warning("ZMENY: změny při indexaci %s: %s", source, e)


# =============================================================================
# B) Otázky na změny
# =============================================================================

_INTENT = re.compile(
    r"\b(zmen\w*|zmeni\w*|zmenil\w*|novink\w*|noveho|nove\s+(?:verz|vydan)\w*|novelizac\w*|aktualiz\w*|"
    r"revid\w*|revize|upravil\w*|uprav[ay]\s+(?:predpis|smernic|dokument)\w*|co\s+(?:je|bylo)\s+nove\w*|"
    r"co\s+pribylo|co\s+(?:bylo\s+)?(?:zruseno|vypusteno|odstraneno)|rozdil\w*\s+oproti|oproti\s+(?:minul|predchoz|puvodn|star)\w*)\b")
_NOT_INTENT = re.compile(r"\b(jak\s+(?:zmenit|nahlasit)|zmenit\s+heslo|zmena\s+(?:smeny|smen))\b")
_STRIP = re.compile(
    r"\b(co|jake|ktere|ktera|ktery|se|si|v|ve|na|o|od|do|za|je|jsou|bylo|byly|by|mi|nam|prosim|rekni|shrn\w*|vypis\w*|"
    r"posledni|minul\w*|predchoz\w*|puvodni|stare|verz\w*|vydani|oproti|zmen\w*|zmeni\w*|zmenil\w*|novink\w*|nove\w*|"
    r"novelizac\w*|aktualiz\w*|revid\w*|revize|upravil\w*|pribylo|zrusen\w*|vypusten\w*|odstranen\w*|rozdil\w*|"
    r"dokument\w*|predpis\w*|smernic\w*|ridici\w*|ktery\s+pojednava|pojednav\w*|tyk\w*|res\w*|"
    r"popisuj\w*|o\s+cem|vsem|vsech|vubec|tam|tom|tomto|nem|nej|ho|jej|jeho|a|i|k|ke|s|z|ze|u)\b")
_LIST = re.compile(r"\b(ktere|jake|seznam|vsechny|vypis)\s+(?:\w+\s+){0,2}(predpis|smernic|dokument|rad)\w*")
_CODE = re.compile(r"\b([A-ZÁ-Ž]{1,6}[-‐][A-Z0-9Á-Ž][A-Z0-9Á-Ž\-./]*\d[A-Z0-9/\-]*)\b")
_MONTHS = ["leden|ledn", "unor", "brezen|brezn", "duben|dubn", "kveten|kvetn", "cerven(?!ec)|cervn(?!c)",
           "cervenec|cervenc", "srpen|srpn", "zari", "rijen|rijn", "listopad", "prosinec|prosinc"]


def is_changes_question(question: str) -> bool:
    f = _fold(question)
    return bool(_INTENT.search(f)) and not _NOT_INTENT.search(f)


def _topic(question: str) -> str:
    """Téma dokumentu z otázky: bez slov o změnách, výplňových slov, měsíců a let."""
    t = _STRIP.sub(" ", _fold(question))
    t = re.sub(r"\b(" + "|".join(_MONTHS) + r")\w*|\b20\d\d\b|\b(letos|loni|tento|tomto|mesic\w*|rok\w*|tyden\w*)\b", " ", t)
    t = re.sub(r"[^\w\s/.-]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _period(question: str) -> tuple[str | None, str]:
    """OData filtr na changes_approved_at podle měsíce / roku v otázce a popis pro výpis."""
    f = _fold(question)
    year = re.search(r"\b(20\d\d)\b", f)
    y = int(year.group(1)) if year else date.today().year
    for m, pat in enumerate(_MONTHS, 1):
        if re.search(rf"\b({pat})\w*", f):
            ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
            return (f"changes_approved_at ge {y}-{m:02d}-01T00:00:00Z and changes_approved_at lt {ny}-{nm:02d}-01T00:00:00Z",
                    f"{m}/{y}")
    if year:
        return f"changes_approved_at ge {y}-01-01T00:00:00Z and changes_approved_at lt {y + 1}-01-01T00:00:00Z", str(y)
    return None, ""


def _changes_hits(sources: list[str]) -> dict[str, dict]:
    flt = "is_changes eq true and search.in(source, '" + "|".join(_q(s) for s in sources) + "', '|')"
    res = az.search({"search": "*", "filter": flt, "select": FIELDS, "top": len(sources)})
    return {h["source"]: h for h in res.get("value", [])}


def _card_hits(sources: list[str]) -> dict[str, dict]:
    flt = "is_card eq true and search.in(source, '" + "|".join(_q(s) for s in sources) + "', '|')"
    res = az.search({"search": "*", "filter": flt, "select": FIELDS, "top": len(sources)})
    return {h["source"]: h for h in res.get("value", [])}


def _status_hit(source: str, card: dict | None) -> dict:
    """Úryvek „přehled změn není“ – aby model řekl pravdu místo domýšlení."""
    from . import rag, zmeny
    try:
        review = zmeny.load(source)
    except Exception:
        review = None
    if not review:
        why = "Pro tento dokument zatím nikdo nezaložil kontrolu změn, takže schválený přehled změn neexistuje."
    elif review["status"] != "schvaleno" and UNVERIFIED and not any(i.get("accepted") for i in review.get("items") or []):
        why = "Kontrola změn tohoto dokumentu nenašla (nebo nepotvrdila) žádné vyznačené změny."
    elif review["status"] != "schvaleno" and not UNVERIFIED:
        why = (f"Kontrola změn tohoto dokumentu je ve stavu „{zmeny.STATUSES.get(review['status'])}“ – "
               "změny zatím nejsou schválené, proto je nelze uvést.")
    else:
        why = ("Schválený přehled změn patří k jiné verzi dokumentu, než je teď zaindexovaná "
               "(nová verze ještě nebyla nahrána nebo se od schválení změnila).")
    title = (card or {}).get("title") or source
    return {"id": rag._doc_key(source, CHANGES_CHUNK) + "-stav", "source": source, "title": title, "page": 1,
            "chunk": CHANGES_CHUNK, "doc_code": (card or {}).get("doc_code"), "is_changes": True, "is_card": False,
            "content": f"Přehled změn dokumentu {title}: není k dispozici. {why}",
            "@changes_status": "missing"}


def route(question: str, history: list[dict] | None = None, *, source: str | None = None,
          filter: str | None = None, info: dict | None = None) -> tuple[list[dict], str, list[str]] | None:
    """Otázka na změny → (úryvky, popis režimu, dotazy). Jiná otázka (nebo nic nenalezeno) → None = běžná cesta."""
    from . import rag
    if not ROUTE or not is_changes_question(question):
        return None
    try:
        rag._ensure_schema_once()
        topic = _topic(question)
        f = _fold(question)
        how = ""
        prev = rag.previous_sources(history)[:2] if history else []
        # 1) seznam: „Které předpisy se změnily v září?“ (bez tématu a bez předchozího předpisu)
        if not source and not _CODE.search(question) and (_LIST.search(f) or (not topic and not prev)):
            period, label = _period(question)
            flt = " and ".join(p for p in ["is_changes eq true", period, filter] if p)
            res = az.search({"search": "*", "filter": flt, "select": FIELDS, "top": 20,
                             "orderby": "changes_approved_at desc"})
            hits = res.get("value", [])
            if info is not None:
                info["changes"] = {"route": "seznam", "period": label, "documents": [h["source"] for h in hits]}
            if not hits:
                hits = [{"id": "zmeny-seznam", "source": "—", "title": "Přehled změn", "page": 1, "chunk": CHANGES_CHUNK,
                         "is_changes": True, "content": "Schválené změny předpisů" + (f" za období {label}" if label else "") +
                         ": žádné nejsou (v aplikaci není schválená žádná kontrola změn" + (" v tomto období" if label else "") + ")."}]
            return hits, "změny v předpisech · seznam" + (f" ({label})" if label else ""), [question]

        # 2) konkrétní dokument
        sources: list[str] = []
        if source:
            sources, how = [source], "vybraný dokument"
        if not sources and (m := _CODE.search(question)):
            res = az.search({"search": "*", "filter": f"is_card eq true and doc_code eq '{_q(m.group(1))}'",
                             "select": "source", "top": 3})
            sources = [h["source"] for h in res.get("value", [])]
            how = f"číslo předpisu {m.group(1)}" if sources else ""
        if not sources and prev and (not topic or len(topic.split()) <= 1):
            sources = prev                                        # „A co se v něm změnilo?“
            how = "předpis z předchozí odpovědi" if sources else ""
        if not sources and topic:
            docs = rag.search_documents(topic, top=5)
            if docs:
                best = docs[0].get("score") or 0
                sources = [d["name"] for d in docs[:3] if (d.get("score") or 0) >= best * 0.9][:2] or [docs[0]["name"]]
                how = f"dokument podle tématu „{topic}“"
        if not sources:
            return None
        changes = _changes_hits(sources)
        cards = _card_hits(sources)
        hits = []
        for s in sources:
            hits.append(changes.get(s) or _status_hit(s, cards.get(s)))
            if s in cards:
                hits.append(cards[s])
        if info is not None:
            info["changes"] = {"route": "dokument", "how": how, "documents": sources,
                               "found": [s for s in sources if s in changes]}
        return hits, f"změny v předpisu · {how}", [topic or question]
    except Exception as e:
        log.warning("ZMENY: cesta pro otázky na změny selhala, použiji běžné vyhledávání: %s", e)
        return None
