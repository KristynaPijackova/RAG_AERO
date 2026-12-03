"""
Metadata dokumentu z úvodní strany (karta dokumentu).

Směrnice a provozní řády mají na první straně údaje, které se při dělení na úseky ztrácejí: číslo předpisu,
úplný název, účel („o čem dokument pojednává“), rozsah platnosti, garanta, schvalovatele, účinnost, verzi
a co dokument ruší. Tady se vytáhnou jednou za dokument a použijí se třikrát:

1. **pole v indexu** u každého úseku (`doc_code`, `doc_owner`, `doc_keywords`, `valid_from`) – filtry,
   fazety, fulltext podle čísla předpisu nebo garanta,
2. **karta dokumentu** – jeden úsek navíc (`is_card = true`, chunk −1), jehož text je shrnutí dokumentu.
   Najde se na otázky typu „Která směrnice řeší přístup do hangáru?“ a vyhledávání dokumentů na stránce
   /dokumenty prohledává právě karty,
3. **lepší název a kontext úseků** – název z titulní strany místo názvu souboru, číslo předpisu v kontextu
   každého úseku (embedding i fulltext) a v hlavičce úryvku, který dostane model.

Režimy (`RAG_DOC_META`):
    none  – nic se nevytahuje (chování před zavedením karty)
    rules – regulární výrazy na „Číslo směrnice:“, „Garant:“, „Účinnost od“, „Účel“… (zdarma, offline)
    llm   – chat model vyplní kartu z prvních ~6000 znaků; výsledek pravidel dostane jako nápovědu
            a při chybě modelu se použijí pravidla (výchozí; 1 volání modelu na dokument)

Výsledek se ukládá do Blob Storage vedle originálu (`_rag-meta/<název>.json`) i s otiskem obsahu, takže
přeindexování model znovu nevolá. Ruční opravy (stránka /dokumenty → Metadata) se ukládají do stejného souboru
a mají vždy přednost před automatickou extrakcí – přežijí přeindexování i synchronizaci.

Lokálně bez Azure:
    >>> from app import chunking, doc_meta
    >>> doc = chunking.extract("smernice.pdf", open("smernice.pdf", "rb").read())
    >>> doc_meta.extract_rules(doc)
    {'code': 'S-28/2025', 'owner': 'vedoucí údržby letadel', ...}

📖 Obohacení o metadata: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-enrichment-phase
📖 Shrnutí dokumentu jako samostatný záznam v indexu:
   https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#document-analysis
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date

from . import config as cfg
from .chunking import Chunk, Document

log = logging.getLogger("rag")

META_PREFIX = "_rag-meta/"          # ne .pdf/.docx → indexace, synchronizace ani seznamy to neberou jako dokument
FIELDS = ("code", "title", "summary", "scope", "owner", "approved_by", "valid_from", "version", "replaces",
          "keywords")
LIST_FIELDS = ("replaces", "keywords")
LABELS = {"code": "Číslo", "title": "Název", "summary": "O čem dokument je", "scope": "Rozsah platnosti",
          "owner": "Garant", "approved_by": "Schválil", "valid_from": "Účinnost od", "version": "Verze / vydání",
          "replaces": "Nahrazuje / ruší", "keywords": "Klíčová slova"}
CARD_HEADING = "Karta dokumentu"
CARD_CHUNK = -1                      # pořadí úseku karty; sousední úseky (expand_neighbors) berou jen ≥ 0


def empty() -> dict:
    return {f: ([] if f in LIST_FIELDS else "") for f in FIELDS}


def normalize(meta: dict | None) -> dict:
    """Jednotný tvar: všechna pole, seznamy jako list[str], datum YYYY-MM-DD, bez okrajových mezer."""
    out = empty()
    for f in FIELDS:
        v = (meta or {}).get(f)
        if f in LIST_FIELDS:
            if isinstance(v, str):
                v = re.split(r"\s*[;,\n]\s*", v)
            out[f] = [str(x).strip() for x in (v or []) if str(x).strip()][:20]
        elif f == "valid_from":
            out[f] = parse_date(str(v or "")) or ""
        else:
            out[f] = re.sub(r"\s+", " ", str(v or "")).strip()
    return out


def is_empty(meta: dict | None) -> bool:
    return not any((meta or {}).get(f) for f in FIELDS)


# =============================================================================
# Pravidla (bez modelu)
# =============================================================================

_MONTHS = {"ledna": 1, "února": 2, "března": 3, "dubna": 4, "května": 5, "června": 6, "července": 7,
           "srpna": 8, "září": 9, "října": 10, "listopadu": 11, "prosince": 12}
_DATE = re.compile(r"(\d{1,2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{4})|(\d{4})-(\d{2})-(\d{2})|"
                   r"(\d{1,2})\.\s*(" + "|".join(_MONTHS) + r")\s+(\d{4})", re.I)
# Kódy předpisů LP (LP-SD-001D/2019, jako v evaluaci) a obecné „S-28/2025“, „SM 12/2024“
_CODE_LP = re.compile(r"\b[A-Z]{2,4}-[A-Z]{2,4}-\d{2,4}[A-Z]{0,3}(?:[/_ ]\d{4})?\b")
# Hodnota končí koncem řádku, nebo tečkou, za kterou na stejném řádku začíná další „Popisek:“
# („Číslo směrnice: S-28/2025. Garant: …“). „Letiště Praha, a. s.“ se tak neusekne.
_LABEL_VALUE = (r"[ \t]*[:\-–]?[ \t]*([^\n]+?)[ \t]*"
                r"(?:\.[ \t]+(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^\n:.]{0,30}:)|\n|$)")


def parse_date(text: str) -> str | None:
    """První datum v textu → 'YYYY-MM-DD' („1. 4. 2025“, „2025-04-01“, „1. dubna 2025“)."""
    m = _DATE.search(text or "")
    if not m:
        return None
    try:
        if m.group(1):
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        elif m.group(4):
            d = date(int(m.group(4)), int(m.group(5)), int(m.group(6)))
        else:
            d = date(int(m.group(9)), _MONTHS[m.group(8).lower()], int(m.group(7)))
    except ValueError:
        return None
    return d.isoformat()


def _label(text: str, labels: str) -> str:
    m = re.search(rf"(?im)^\W*(?:{labels})\b{_LABEL_VALUE}", text) or \
        re.search(rf"(?i)\b(?:{labels})\s*:{_LABEL_VALUE}", text)
    if not m:
        return ""
    v = m.group(1).strip(" ;,")
    return v[:-1] if v.endswith(".") and not re.search(r"\b\w\.$", v) else v    # „a. s.“ si tečku nechá


def _paragraph_after(text: str, labels: str, max_chars: int = 700) -> str:
    """Odstavec za nadpisem „Účel“ / „Rozsah platnosti“ (na stejném řádku za dvojtečkou nebo pod ním)."""
    m = re.search(rf"(?im)^\W*(?:#+\s*)?(?:(?:článek|čl\.|kapitola)\s*[\dIVX]+\.?\s*)?(?:{labels})\s*[:.]?\s*$\n?", text)
    if m:
        rest = text[m.end():]
        para = re.split(r"\n\s*\n|\n\s*(?:#+\s|článek\s|čl\.\s|kapitola\s|\d+(?:\.\d+)*\.?\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])",
                        rest, maxsplit=1, flags=re.I)[0]
        return re.sub(r"\s+", " ", para).strip()[:max_chars]
    v = _label(text, labels)
    return v[:max_chars]


def _sentence(text: str, pattern: str, max_chars: int = 500) -> str:
    m = re.search(rf"(?is)((?:{pattern}).{{10,{max_chars}}}?[.!?])(?:\s|$)", text)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _title_from_cover(doc: Document, head: str) -> str:
    """Název z titulní strany: první nadpis „#“ (DOCX), jinak první řádky verzálkami (PDF)."""
    m = re.search(r"(?m)^#\s+(.+)$", head)
    if m:
        return _decap(m.group(1).strip())
    lines: list[str] = []
    for ln in head.split("\n")[:12]:
        s = ln.strip()
        if not s:
            if lines:
                break
            continue
        letters = [c for c in s if c.isalpha()]
        if letters and sum(c.isupper() for c in letters) / len(letters) > 0.8 and ":" not in s and len(s) < 120:
            lines.append(s)
        elif lines:
            break
    return _decap(" ".join(lines))


def _decap(title: str) -> str:
    """„SMĚRNICE O PŘÍSTUPU“ → „Směrnice o přístupu“ (verzálky z titulní strany)."""
    return title[0] + title[1:].lower() if title and title.isupper() else title


def extract_rules(doc: Document, max_chars: int | None = None) -> dict:
    """Karta dokumentu z úvodní strany jen pomocí regulárních výrazů. Co nenajde, nechá prázdné."""
    head = "\n".join(t for _, t in doc.pages)[:max_chars or cfg.DOC_META_CHARS]
    meta = empty()
    meta["title"] = _title_from_cover(doc, head)
    code = _label(head, r"(?:evidenční\s+)?(?:číslo|označení|kód)(?:\s+(?:směrnice|dokumentu|předpisu|řádu|normy))?")
    if not code:
        m = _CODE_LP.search(head) or _CODE_LP.search(doc.source.replace("_", "/"))
        code = m.group(0) if m else ""
    meta["code"] = code.replace("_", "/")[:80]
    meta["owner"] = _label(head, r"garant|gestor|vlastník\s+(?:dokumentu|procesu)|odpovědná\s+osoba|zpracovatel|zpracoval")[:200]
    meta["approved_by"] = _label(head, r"schválil[a]?|schvalovatel|schváleno|vydal[a]?")[:200]
    meta["version"] = _label(head, r"vydání|verze|revize|číslo\s+změny|změna\s+č\.")[:60]
    meta["valid_from"] = next((d for m in re.finditer(
        r"(?i)(?:účinnost[i]?|platnost[i]?|platí\s+od|účinn[ýá]\s+od|nabývá\s+účinnosti)[^\n]{0,60}", head)
        if (d := parse_date(m.group(0)))), "")
    rep = re.search(r"(?i)\b(?:ruší|nahrazuje|zrušuje)\b[^\n]{0,200}", head)
    if rep:
        codes = _CODE_LP.findall(rep.group(0)) or re.findall(r"\b[A-ZÁČŘŠŽ]{1,4}[- ]?\d{1,4}/\d{4}\b", rep.group(0))
        meta["replaces"] = [c.replace("_", "/") for c in codes]
    meta["summary"] = (_paragraph_after(head, r"účel(?:\s+(?:dokumentu|směrnice|předpisu))?|předmět(?:\s+úpravy)?|anotace|obsah\s+dokumentu|úvod")
                       or _sentence(head, r"(?:účelem|cílem|předmětem)\s+(?:této|tohoto)?\s*\w+\s+je|"
                                          r"(?:tato|tento)\s+\w+\s+(?:stanovuje|stanoví|upravuje|určuje|popisuje)"))
    meta["scope"] = (_paragraph_after(head, r"rozsah\s+platnosti|působnost|oblast\s+platnosti|rozsah\s+působnosti|rozsah")
                     or _sentence(head, r"(?:směrnice|dokument|předpis|řád)\s+(?:platí|se\s+vztahuje|je\s+závazn[ýá])"))
    for f in ("summary", "scope"):
        meta[f] = re.sub(r"^\(\d+\)\s*", "", meta[f])          # „(1) Směrnice platí…“ → bez čísla odstavce
    return normalize(meta)


# =============================================================================
# Jazykový model
# =============================================================================

META_PROMPT = """Z úvodní části dokumentu (směrnice, provozní řád, návod letiště) vyplň kartu dokumentu.
Používej jen údaje z textu, nic nedomýšlej; co v textu není, nech prázdné ("" nebo []).
Pole:
- code: číslo / označení dokumentu (např. LP-SD-001D/2019, S-28/2025)
- title: úplný název dokumentu z titulní strany, běžným písmem (ne VERZÁLKAMI), bez čísla dokumentu
- summary: 2–4 věty česky, o čem dokument pojednává a co upravuje (účel, předmět). Když má dokument oddíl
  „Účel“, „Předmět“ nebo „Anotace“, vycházej z něj. Piš věcně, bez „Tento dokument…“ na začátku každé věty.
- scope: rozsah platnosti – pro koho / pro jaké útvary, místa, činnosti dokument platí (1 věta)
- owner: garant / gestor / zpracovatel (funkce nebo útvar, ne jen jméno, je-li uvedeno obojí, uveď obojí)
- approved_by: kdo dokument schválil / vydal
- valid_from: datum účinnosti ve tvaru YYYY-MM-DD
- version: číslo vydání / verze / revize
- replaces: seznam čísel dokumentů, které tento dokument ruší nebo nahrazuje
- keywords: 5–12 klíčových slov a frází česky, podle kterých by dokument hledal zaměstnanec letiště
  (témata, místa, role, procesy; rozepiš zkratky, přidej běžná synonyma)
Vrať pouze JSON objekt s těmito klíči."""


def extract_llm(doc: Document, hints: dict | None = None, max_chars: int | None = None) -> dict:
    """Karta dokumentu od chat modelu. `hints` = výsledek pravidel (model je ověří a doplní)."""
    from . import azure_clients as az
    head = "\n".join(t for _, t in doc.pages)[:max_chars or cfg.DOC_META_CHARS]
    hint = {k: v for k, v in (hints or {}).items() if v}
    user = (f"SOUBOR: {doc.source}\n"
            + (f"NÁPOVĚDA (nalezeno pravidly, může být neúplné nebo chybné): {json.dumps(hint, ensure_ascii=False)}\n" if hint else "")
            + f"\nÚVODNÍ ČÁST DOKUMENTU:\n{head}")
    raw = az.chat([{"role": "system", "content": META_PROMPT}, {"role": "user", "content": user}],
                  max_completion_tokens=2500)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(m.group(0)) if m else None
    if not isinstance(data, dict):
        raise ValueError(f"nečitelná odpověď modelu: {raw[:200]!r}")
    return normalize(data)


# =============================================================================
# Uložení vedle originálu (cache + ruční opravy)
# =============================================================================

def meta_blob(source: str) -> str:
    return META_PREFIX + source + ".json"


def load_stored(source: str) -> dict:
    """{"sha", "mode", "auto": {...}, "manual": {...}} z Blob Storage; {} když neexistuje / není Azure."""
    from . import azure_clients as az
    try:
        data, _, _ = az.download_blob(meta_blob(source))
        stored = json.loads(data or b"{}")
        return stored if isinstance(stored, dict) else {}
    except Exception:
        return {}


def save_stored(source: str, stored: dict) -> None:
    from . import azure_clients as az
    try:
        az.upload_blob(meta_blob(source), json.dumps(stored, ensure_ascii=False, indent=1).encode(), "application/json")
    except Exception as e:
        log.warning("Metadata %s se nepodařilo uložit do úložiště: %s", source, e)


def delete_stored(source: str) -> None:
    from . import azure_clients as az
    try:
        az.delete_blob(meta_blob(source))
    except Exception as e:
        log.warning("Metadata %s se nepodařilo smazat: %s", source, e)


def merge(auto: dict | None, manual: dict | None) -> dict:
    """Ruční hodnoty mají přednost; prázdné ruční pole = nechat automatické."""
    out = normalize(auto)
    for f, v in normalize(manual).items():
        if v:
            out[f] = v
    return out


def extract_meta(doc: Document, data: bytes | None = None, mode: str | None = None,
                 use_store: bool = True, force: bool = False) -> dict:
    """Karta dokumentu podle režimu (none | rules | llm), s cache a ručními opravami z úložiště.
    Vrací normalizovaný dict + klíč "_source" (rules | llm | manual | cache…) pro zobrazení."""
    mode = mode or cfg.DOC_META
    if mode not in cfg.DOC_META_MODES:
        raise ValueError(f"Neznámý režim metadat: {mode} (povolené: {', '.join(cfg.DOC_META_MODES)})")
    if mode == "none":
        return {**empty(), "_source": "none"}
    sha = hashlib.sha1(data).hexdigest() if data else ""
    stored = load_stored(doc.source) if use_store else {}
    manual = stored.get("manual") or {}
    if not force and sha and stored.get("sha") == sha and stored.get("mode") == mode and stored.get("auto"):
        auto, how = stored["auto"], f"{mode} (uloženo)"
    else:
        auto = extract_rules(doc)
        how = "rules"
        if mode == "llm":
            try:
                auto = merge(auto, None) | {k: v for k, v in extract_llm(doc, auto).items() if v}
                how = "llm"
            except Exception as e:                      # karta je bonus – dokument se zaindexuje i bez modelu
                log.warning("Metadata %s: model selhal, používám pravidla: %s", doc.source, e)
                how = "rules (model selhal)"
        if use_store and sha:
            save_stored(doc.source, {"sha": sha, "mode": mode, "auto": auto, "manual": manual})
    meta = merge(auto, manual)
    return {**meta, "_source": "manual" if not is_empty(manual) else how}


def save_manual(source: str, manual: dict) -> dict:
    """Uloží ruční opravu karty (přednost před automatikou). Vrací výslednou kartu."""
    stored = load_stored(source)
    stored["manual"] = normalize(manual)
    save_stored(source, stored)
    return {**merge(stored.get("auto"), stored["manual"]), "_source": "manual"}


# =============================================================================
# Použití v dokumentu a indexu
# =============================================================================

def apply(doc: Document, meta: dict) -> Document:
    """Název z titulní strany místo názvu souboru; karta do doc.meta (enrich ji použije v kontextu úseků)."""
    doc.meta = meta
    if meta.get("title"):
        doc.title = meta["title"]
    return doc


def _cz_date(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
        return f"{d.day}. {d.month}. {d.year}"
    except ValueError:
        return iso


def card_text(doc: Document, meta: dict) -> str:
    """Text karty dokumentu – to, co se embeduje, prohledává a co model dostane jako úryvek."""
    lines = [f"{CARD_HEADING}: {meta.get('title') or doc.title}"]
    if doc.doc_type:
        lines.append(f"Typ dokumentu: {doc.doc_type}")
    for f in ("code", "summary", "scope", "owner", "approved_by", "valid_from", "version", "replaces", "keywords"):
        v = meta.get(f)
        if not v:
            continue
        if f == "valid_from":
            v = _cz_date(v)
        if isinstance(v, list):
            v = ", ".join(v)
        lines.append(f"{LABELS[f]}: {v}")
    lines.append(f"Soubor: {doc.source}")
    return "\n".join(lines)


def card_chunk(doc: Document, meta: dict) -> Chunk | None:
    """Úsek „karta dokumentu“ (chunk −1). None, když karta nemá nic kromě názvu."""
    if not any(meta.get(f) for f in ("code", "summary", "scope", "owner", "keywords")):
        return None
    ctx = " › ".join(p for p in [doc.title, meta.get("code")] if p)
    return Chunk(doc.source, 1, CARD_CHUNK, card_text(doc, meta), heading=CARD_HEADING,
                 meta={"context": ctx, "card": True})


def index_fields(meta: dict | None, card: bool = False) -> dict:
    """Pole indexu z karty. Číslo, garant, klíčová slova a účinnost jsou u každého úseku (filtry, fazety);
    celá karta jako JSON jen u úseku karty (zobrazení na stránce /dokumenty)."""
    meta = meta or {}
    vf = meta.get("valid_from")
    out = {"doc_code": meta.get("code") or None, "doc_owner": meta.get("owner") or None,
           "doc_keywords": meta.get("keywords") or [], "valid_from": f"{vf}T00:00:00Z" if vf else None,
           "is_card": card}
    out["doc_meta"] = json.dumps({**{f: meta.get(f) for f in FIELDS}, "source": meta.get("_source")},
                                 ensure_ascii=False) if card else None
    return out
