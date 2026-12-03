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
from . import prompty
from .chunking import Chunk, Document

log = logging.getLogger("rag")

META_PREFIX = "_rag-meta/"          # ne .pdf/.docx → indexace, synchronizace ani seznamy to neberou jako dokument
FIELDS = ("code", "title", "summary", "scope", "owner", "approved_by", "valid_from", "version", "replaces",
          "keywords", "abbreviations")
LIST_FIELDS = ("replaces", "keywords")
DICT_FIELDS = ("abbreviations",)     # {"SeMS": "Security Management System", …}
LABELS = {"code": "Číslo", "title": "Název", "summary": "O čem dokument je", "scope": "Rozsah platnosti",
          "owner": "Garant", "approved_by": "Schválil", "valid_from": "Účinnost od", "version": "Verze / vydání",
          "replaces": "Nahrazuje / ruší", "keywords": "Klíčová slova", "abbreviations": "Zkratky"}
CARD_HEADING = "Karta dokumentu"
CARD_CHUNK = -1                      # pořadí úseku karty; sousední úseky (expand_neighbors) berou jen ≥ 0
MAX_ABBREVIATIONS = 300


def empty() -> dict:
    return {f: ([] if f in LIST_FIELDS else {} if f in DICT_FIELDS else "") for f in FIELDS}


def parse_abbreviations(v) -> dict[str, str]:
    """Zkratky jako dict. Bere dict, seznam dvojic, nebo text „ZKR = význam“ / „ZKR – význam“ po řádcích."""
    if isinstance(v, dict):
        items = v.items()
    elif isinstance(v, list):
        items = [(x.get("zkratka") or x.get("abbr"), x.get("vyznam") or x.get("meaning")) if isinstance(x, dict)
                 else tuple(x)[:2] for x in v if x]
    else:
        items = []
        for line in str(v or "").splitlines():
            m = re.match(r"^\s*(.+?)\s*(?:=|–|—|:|\s-\s|\t)\s*(.+?)\s*$", line)
            if m:
                items.append((m.group(1), m.group(2)))
    out: dict[str, str] = {}
    for a, m in items:
        a, m = re.sub(r"\s+", " ", str(a or "")).strip(" .:"), re.sub(r"\s+", " ", str(m or "")).strip(" ;,")
        if a and m and len(a) <= 20 and a.lower() != m.lower():
            out.setdefault(a, m[:300])
    return dict(list(out.items())[:MAX_ABBREVIATIONS])


def normalize(meta: dict | None) -> dict:
    """Jednotný tvar: všechna pole, seznamy jako list[str], zkratky jako dict, datum YYYY-MM-DD, bez okrajových mezer."""
    out = empty()
    for f in FIELDS:
        v = (meta or {}).get(f)
        if f in DICT_FIELDS:
            out[f] = parse_abbreviations(v)
        elif f in LIST_FIELDS:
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


# --- Zkratky -------------------------------------------------------------------------
# Směrnice mají na začátku oddíl „Zkratky“ / „Pojmy a zkratky“ / „Seznam použitých zkratek“ (tabulka nebo řádky
# „SeMS – Security Management System“). Z PDF přijde tabulka jako „SeMS Security Management System“, z DOCX jako
# „SeMS | Security Management System“. Navíc se v celém textu hledají definice v závorce:
# „bezpečnost a ochrana zdraví při práci (BOZP)“.

_UP = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"
_ABBR_TOKEN = rf"[{_UP}0-9][{_UP}a-záčďéěíňóřšťúůýž0-9&/.\-]{{0,11}}"
_ABBR_SECTION = re.compile(
    r"(?im)^\W*(?:#+\s*)?(?:(?:článek|čl\.|kapitola)\s*[\dIVX]+\.?\s*|\d+(?:\.\d+)*\.?\s+)?"
    r"(?:seznam\s+)?(?:použit\w*\s+)?(?:zkratk\w*|pojmy\s+a\s+zkratky|zkratky\s+a\s+(?:pojmy|definice)|"
    r"definice\s+(?:pojmů\s+)?a\s+zkratk\w*|terminologie\s+a\s+zkratky|vysvětlení\s+zkratek|"
    r"pojmy,?\s+definice\s+a\s+zkratky)\b[^\n]{0,40}$")
_SECTION_END = re.compile(rf"(?i)^\s*(?:#+\s|(?:článek|čl\.|kapitola|část|příloha)\s*[\dIVX]+\b|"
                          rf"\d+(?:\.\d+)*\.?\s+[{_UP}][a-záčďéěíňóřšťúůýž]+(?:\s+\S+){{0,6}}\s*$)")
_HEADER_WORDS = {"význam", "vysvětlení", "popis", "zkratka", "pojem", "definice", "název", "plný název"}
_STOP = {"a", "i", "v", "ve", "o", "na", "pro", "při", "z", "ze", "k", "ke", "s", "se", "do", "od", "po", "u",
         "the", "of", "and", "for", "in", "on", "to"}


def _is_abbr(tok: str) -> bool:
    """„SeMS“, „BOZP“, „PŘ“, „ICAO“, „H1“ ano; „Garant“, „Článek“, „2025“ ne."""
    letters = [c for c in tok if c.isalpha()]
    ups = sum(c.isupper() for c in letters)
    if not 2 <= len(tok) <= 12 or tok.isdigit() or ups < len(letters) / 2:
        return False
    return ups >= 2 or (ups == 1 and len(tok) <= 4 and any(c.isdigit() for c in tok))    # „H1“, „P2“


def _abbr_line(line: str) -> tuple[str, str] | None:
    """Řádek tabulky / seznamu zkratek → (zkratka, význam)."""
    s = line.strip().strip("|").strip()
    m = re.match(rf"^({_ABBR_TOKEN}(?:\s{_ABBR_TOKEN})?)\s*(?:\||[–—=:]|\s-\s|\t|\s{{2,}}|\s)\s*(.{{3,300}})$", s)
    if not m:
        return None
    abbr, meaning = m.group(1).strip(), m.group(2).strip(" |;")
    parts = abbr.split()
    if len(parts) == 2 and not _is_abbr(parts[1]):     # „OJ Organizační“ → zkratka je jen „OJ“
        abbr, meaning = parts[0], f"{parts[1]} {meaning}"
    if not all(_is_abbr(p) for p in abbr.split()) or meaning.lower().strip(" :") in _HEADER_WORDS:
        return None
    if not re.search(r"[a-záčďéěíňóřšťúůýž]", meaning):  # význam samými verzálkami = spíš další zkratky / nadpis
        return None
    return abbr, re.sub(r"\s*\|\s*", " – ", meaning)


def abbreviation_sections(text: str, max_chars: int | None = None) -> list[tuple[int, int]]:
    """Kde v textu jsou oddíly zkratek: [(začátek, konec)] – od nadpisu „Zkratky…“ po další nadpis
    (nejvýš RAG_ABBR_LLM_CHARS znaků). Pro model, který oddíl přečte celý, i když ho PDF rozhází."""
    spans: list[tuple[int, int]] = []
    limit = cfg.ABBR_LLM_CHARS
    for sec in _ABBR_SECTION.finditer(text[:max_chars or cfg.ABBR_CHARS]):
        pos, seen, end = sec.end(), 0, None
        for ln in text[sec.end():sec.end() + limit].split("\n"):
            s = ln.strip()
            if s:
                seen += 1
                if seen > 3 and _SECTION_END.match(s) and not _abbr_line(s):
                    end = pos
                    break
            pos += len(ln) + 1
        spans.append((sec.start(), min(end or sec.end() + limit, len(text))))
    return spans


def _section_abbreviations(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for sec in _ABBR_SECTION.finditer(text):
        lines = text[sec.end():].split("\n")
        misses, pending = 0, ""
        for ln in lines[:400]:
            s = ln.strip()
            if not s:
                continue
            if out and _SECTION_END.match(s) and not _abbr_line(s):
                break
            if pending:                                    # PDF: zkratka a význam na dvou řádcích
                if not _abbr_line(s) and not _is_abbr(s):
                    out.setdefault(pending, s.strip(" |;"))
                    pending = ""
                    continue
                pending = ""
            pair = _abbr_line(s)
            if pair:
                out.setdefault(*pair)
                misses = 0
            elif all(_is_abbr(p) for p in s.split()) and len(s.split()) <= 2:
                pending = s
            else:
                misses += 1
                if misses >= 3 and out:
                    break
                if misses >= 6:
                    break
    return out


def _inline_abbreviations(text: str) -> dict[str, str]:
    """„… Energy Management System (EnMS)“ → {"EnMS": "Energy Management System"}: iniciály slov před závorkou
    (bez spojek a předložek) musí odpovídat velkým písmenům zkratky."""
    out: dict[str, str] = {}
    for m in re.finditer(rf"([^\n()]{{3,160}}?)\s*\(\s*({_ABBR_TOKEN})\s*\)", text):
        abbr = m.group(2)
        if not _is_abbr(abbr):
            continue
        caps = [c for c in abbr if c.isupper()]
        words = re.findall(r"[\wÁ-ž-]+", m.group(1))
        picked: list[str] = []
        need = list(caps)
        for w in reversed(words):
            if not need:
                break
            picked.insert(0, w)
            if w.lower() in _STOP:
                continue
            if w[0].upper() != need[-1]:
                picked = []
                break
            need.pop()
        if picked and not need:
            out.setdefault(abbr, " ".join(picked))
    return out


def extract_abbreviations(doc: Document, max_chars: int | None = None) -> dict[str, str]:
    """Zkratky dokumentu: oddíl „Zkratky“ v úvodu (prvních RAG_ABBR_CHARS znaků) + definice v závorce v celém textu.
    Oddíl má přednost (je to oficiální výklad dokumentu)."""
    text = "\n".join(t for _, t in doc.pages)
    found = _section_abbreviations(text[:max_chars or cfg.ABBR_CHARS])
    for a, m in _inline_abbreviations(text).items():
        found.setdefault(a, m)
    return parse_abbreviations(found)


def extract_rules(doc: Document, max_chars: int | None = None) -> dict:
    """Karta dokumentu z úvodní strany jen pomocí regulárních výrazů. Co nenajde, nechá prázdné."""
    head = "\n".join(t for _, t in doc.pages)[:max_chars or cfg.DOC_META_CHARS]
    meta = empty()
    meta["abbreviations"] = extract_abbreviations(doc)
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
- abbreviations: zkratky, které text sám vysvětluje (oddíl „Zkratky“ / „Pojmy a zkratky“ nebo „plný název (ZKR)“),
  jako objekt {"ZKRATKA": "význam"}; význam přesně podle textu, nic nedomýšlej
Vrať pouze JSON objekt s těmito klíči."""


def extract_llm(doc: Document, hints: dict | None = None, max_chars: int | None = None) -> dict:
    """Karta dokumentu od chat modelu. `hints` = výsledek pravidel (model je ověří a doplní).

    Oddíl zkratek bývá až za titulní stranou a obsahem, mimo úvodní část, kterou model dostává. Pravidla ho
    proto najdou (nadpis „Zkratky…“) a model dostane celý oddíl navíc – přečte ho i z rozházené tabulky z PDF.
    Ve výsledku je klíč "_abbr_section" = True, když model oddíl zkratek viděl celý (pak má jeho seznam přednost)."""
    from . import azure_clients as az
    text = "\n".join(t for _, t in doc.pages)
    head_len = max_chars or cfg.DOC_META_CHARS
    head = text[:head_len]
    spans = abbreviation_sections(text)
    extra = [text[a:b].strip() for a, b in spans if b > head_len]           # oddíly, které úvodní část nepokryje
    hint = {k: v for k, v in (hints or {}).items() if v and k != "abbreviations"}
    if spans:
        hint["abbreviations"] = ("v textu je oddíl zkratek – vypiš z něj KOMPLETNÍ seznam (všechny řádky), "
                                 "plus zkratky vysvětlené jinde v textu")
    user = (f"SOUBOR: {doc.source}\n"
            + (f"NÁPOVĚDA (nalezeno pravidly, může být neúplné nebo chybné): {json.dumps(hint, ensure_ascii=False)}\n" if hint else "")
            + f"\nÚVODNÍ ČÁST DOKUMENTU:\n{head}"
            + "".join(f"\n\nODDÍL ZKRATEK (dále v dokumentu, tabulka z PDF může mít rozházené řádky a sloupce):\n{s}"
                      for s in extra))
    raw = az.chat([{"role": "system", "content": prompty.get("doc_meta")}, {"role": "user", "content": user}],
                  max_completion_tokens=8000 if spans else 2500)    # dlouhý seznam zkratek = delší odpověď
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(m.group(0)) if m else None
    if not isinstance(data, dict):
        raise ValueError(f"nečitelná odpověď modelu: {raw[:200]!r}")
    return {**normalize(data), "_abbr_section": bool(spans)}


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
        if f in DICT_FIELDS:
            out[f] = {**out[f], **v}                      # zkratky: sjednotit, ruční význam vyhrává
        elif v:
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
        if "abbreviations" not in auto:                   # karta uložená před zavedením zkratek → doplnit pravidly
            auto = {**auto, "abbreviations": extract_abbreviations(doc)}
            if use_store:
                save_stored(doc.source, {**stored, "auto": auto})
    else:
        auto = extract_rules(doc)
        how = "rules"
        if mode == "llm":
            try:
                llm = extract_llm(doc, auto)
                rules_abbr, llm_abbr = auto.get("abbreviations", {}), llm.get("abbreviations", {})
                # Model viděl celý oddíl zkratek → jeho čtení má přednost (pravidla se u rozházené tabulky z PDF
                # můžou splést); zkratky, které model vynechal, zůstanou z pravidel. Jinak přednost pravidla.
                abbr = {**rules_abbr, **llm_abbr} if llm.pop("_abbr_section", False) and llm_abbr \
                    else {**llm_abbr, **rules_abbr}
                auto = merge(auto, None) | {k: v for k, v in llm.items() if v} | {"abbreviations": abbr}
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

def abbreviations_in(text: str, glossary: dict[str, str]) -> dict[str, str]:
    """Zkratky ze slovníku, které se v textu vyskytují jako samostatné slovo (rozlišuje velikost písmen:
    „OJ“ ano, „oj“ ne; u zkratek od 3 znaků stačí i malými písmeny – „bozp“)."""
    if not text or not glossary:
        return {}
    tokens = set(re.findall(r"[\wÁ-ž&/.-]+", text))
    tokens |= {t.strip(".-/") for t in tokens}
    lower = {t.lower() for t in tokens}
    out = {}
    for a, m in glossary.items():
        if a in tokens or (len(a) >= 3 and a.lower() in lower and " " not in a) or (" " in a and a in text):
            out[a] = m
    return out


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
    abbr = meta.get("abbreviations") or {}
    if abbr:
        lines.append(f"{LABELS['abbreviations']}: " + "; ".join(f"{a} = {m}" for a, m in list(abbr.items())[:60]))
    lines.append(f"Soubor: {doc.source}")
    return "\n".join(lines)


def card_chunk(doc: Document, meta: dict) -> Chunk | None:
    """Úsek „karta dokumentu“ (chunk −1). None, když karta nemá nic kromě názvu."""
    if not any(meta.get(f) for f in ("code", "summary", "scope", "owner", "keywords", "abbreviations")):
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
