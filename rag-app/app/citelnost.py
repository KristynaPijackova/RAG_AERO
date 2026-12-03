"""
Strojová čitelnost předpisů: zpětná vazba autorům směrnic, jak dokument napsat, aby s ním AI uměla pracovat.

Chatbot nevidí dokument jako člověk. Vidí text vytažený z PDF/DOCX, rozdělený na úseky (chunky), a z úvodní
strany si bere kartu dokumentu (číslo, garant, účinnost …). Co se při tom ztratí nebo zamlží, to model
nenajde nebo pochopí špatně. Tady se dokument projde stejnou extrakcí jako při indexaci a pravidly se najde,
co autor může opravit:

- **text** – sken bez textové vrstvy, rozdělená slova, chybné znaky, obsah v obrázcích a textových polích,
- **karta** – chybí číslo, název, účel, rozsah, garant, účinnost … na úvodní straně (app/doc_meta.py),
- **struktura** – nadpisy jen tučným písmem místo stylů, dlouhé sekce bez nadpisů, díry v číslování článků,
  odkazy na neexistující články,
- **jazyk** – „viz výše“, sekce začínající „Tento…“, nevysvětlené zkratky, dlouhé věty, relativní data,
  vágní formulace,
- **tabulky** – sloučené buňky, vnořené tabulky, velmi široké tabulky,
- **formát** – PDF bez tagů (tisk do PDF / sken), revize a komentáře, údaje jen v záhlaví stránky.

Volitelně (`llm=True`) jedno volání chat modelu: model čte text jako „čtenář bez kontextu“ a vrátí nejasná
místa s návrhem přeformulování a otázky, na které dokument neodpovídá jednoznačně.

Nic se neukládá ani nezapisuje do indexu. Používá stránka /citelnost (POST /api/citelnost).

    >>> from app import citelnost
    >>> r = citelnost.analyze("smernice.docx", open("smernice.docx", "rb").read())
    >>> r["score"], [f["title"] for f in r["findings"]]

📖 Příprava dokumentů pro RAG: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-preparation-phase
📖 Přístupné PDF z Wordu (tagy, alternativní text):
   https://support.microsoft.com/office/create-accessible-pdfs-064625e0-56ea-4e16-ad71-3aa33bb4b7ed
"""
from __future__ import annotations

import io
import json
import logging
import re
from collections import Counter

from . import config as cfg
from .chunking import Document, extract

log = logging.getLogger("rag")

# Závažnost → srážka bodů ze 100. Srážka za jednu kategorii je omezená, ať jedna slabina nezakryje ostatní.
SEVERITY = {"critical": ("Zásadní", 25), "important": ("Důležité", 8), "tip": ("Doporučení", 3)}
CATEGORIES = {
    "text": ("Text a extrakce", 40),
    "card": ("Úvodní strana (karta dokumentu)", 25),
    "structure": ("Struktura a nadpisy", 30),
    "language": ("Jazyk a jednoznačnost", 25),
    "tables": ("Tabulky a obrázky", 20),
    "format": ("Formát souboru", 10),
}
GRADES = [(85, "Dobře čitelný", "good"), (65, "Vyhovuje s výhradami", "ok"),
          (40, "Potřebuje úpravy", "warn"), (0, "Špatně čitelný", "bad")]
LONG_SECTION = 5000          # znaků bez dalšího nadpisu
LONG_SENTENCE = 50           # slov
LLM_CHARS = 60000            # kolik textu dostane model (RAG_READABILITY_CHARS)


class Report:
    def __init__(self):
        self.findings: list[dict] = []
        self.passed: list[dict] = []

    def add(self, fid: str, category: str, severity: str, title: str, why: str, fix: str,
            examples: list[dict] | None = None, count: int | None = None, items: list[str] | None = None):
        self.findings.append({"id": fid, "category": category, "severity": severity, "title": title, "why": why,
                              "fix": fix, "examples": (examples or [])[:5], "count": count, "items": items or []})

    def ok(self, category: str, text: str):
        self.passed.append({"category": category, "text": text})


def _snip(text: str, start: int, end: int, ctx: int = 60) -> str:
    a, b = max(0, start - ctx), min(len(text), end + ctx)
    s = re.sub(r"\s+", " ", text[a:b]).strip()
    return ("…" if a else "") + s + ("…" if b < len(text) else "")


def _find_all(doc: Document, pattern: re.Pattern, limit: int = 5) -> tuple[int, list[dict]]:
    """Počet výskytů a první příklady {page, text, match} po stranách."""
    count, examples = 0, []
    for page, text in doc.pages:
        for m in pattern.finditer(text):
            count += 1
            if len(examples) < limit:
                examples.append({"page": page, "text": _snip(text, m.start(), m.end()), "match": m.group(0).strip()})
    return count, examples


# =============================================================================
# Text a extrakce
# =============================================================================

_HYPHEN = re.compile(r"[a-záčďéěíňóřšťúůýž]{2,}-\n\s*[a-záčďéěíňóřšťúůýž]{2,}")
_BAD_CHARS = re.compile(r"[�-]|\(cid:\d+\)")


def _pdf_checks(data: bytes, rep: Report, info: dict) -> None:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    raw = []
    for page in reader.pages:
        try:
            raw.append(page.extract_text() or "")
        except Exception:
            raw.append("")
    info["pages"] = len(raw)
    lengths = [len(t.strip()) for t in raw]
    if not any(lengths):
        rep.add("scan", "text", "critical", "PDF nemá textovou vrstvu (sken nebo obrázky)",
                "AI čte text, ne obraz stránky. Ze skenu jde text získat jen rozpoznáním (OCR), které plete "
                "čísla, diakritiku i tabulky – a chybné číslo lhůty nebo rychlosti pak model věrně zopakuje.",
                "Publikujte dokument uložený přímo z Wordu (Soubor → Uložit jako → PDF), ne naskenovaný nebo "
                "vytištěný do obrázku. Podpisovou stranu lze naskenovat zvlášť jako přílohu.")
        return
    empty = [i + 1 for i, n in enumerate(lengths) if n < 80]
    if empty and len(empty) < len(lengths):
        rep.add("empty_pages", "text", "important", f"Strany bez čitelného textu: {len(empty)}",
                "Na těchto stranách AI nenajde žádný text – typicky vložený sken, obrázek schématu nebo tabulka "
                "jako obrázek. Co je jen v obrázku, na to se chatbot nemá jak zeptat.",
                "Obsah důležitý pro pravidla (tabulky, postupy, hodnoty) vložte jako text nebo tabulku Wordu. "
                "U schémat a fotografií doplňte pod obrázek větu, co znázorňují.",
                items=[f"strana {p}" for p in empty[:20]], count=len(empty))
    else:
        rep.ok("text", "Všechny strany mají textovou vrstvu.")
    full = "\n".join(raw)
    n_hyph = len(_HYPHEN.findall(full))
    if n_hyph >= 5:
        ex = [{"page": i + 1, "text": _snip(t, m.start(), m.end(), 30), "match": m.group(0)}
              for i, t in enumerate(raw) for m in _HYPHEN.finditer(t)][:4]
        rep.add("hyphenation", "text", "tip", f"Dělení slov na konci řádků ({n_hyph}×)",
                "„pro-\\nvozní“ se po vytažení textu rozpadne na dvě slova. Vyhledávání pak slovo „provozní“ "
                "v tomto místě nenajde.",
                "Vypněte ve Wordu automatické dělení slov (Rozložení → Dělení slov → Žádné).",
                examples=ex, count=n_hyph)
    n_bad = len(_BAD_CHARS.findall(full))
    if n_bad >= 3:
        rep.add("bad_chars", "text", "important", f"Znaky, které nejdou přečíst ({n_bad}×)",
                "Část textu se z PDF vytáhne jako nesmyslné znaky (chybí mapování písma). Model tyto pasáže "
                "nepochopí a vyhledávání je nenajde.",
                "Použijte běžné písmo (Calibri, Arial, Times New Roman) a vložte písma do PDF; ověřte, že jde "
                "text v PDF označit a zkopírovat.", count=n_bad)
    try:
        root = reader.trailer["/Root"]
        mark = root.get("/MarkInfo")
        tagged = bool(mark and mark.get_object().get("/Marked"))
    except Exception:
        tagged = False
    info["tagged_pdf"] = tagged
    if tagged:
        rep.ok("format", "PDF je tagované (nese strukturu nadpisů a tabulek).")
    else:
        rep.add("untagged_pdf", "format", "tip", "PDF bez tagů (bez struktury)",
                "Netagované PDF nese jen rozmístění písmen na stránce – nadpisy, seznamy a tabulky se poznávají "
                "odhadem. U víceřádkových buněk tabulek a dvou sloupců se text může poskládat ve špatném pořadí.",
                "Ukládejte PDF z Wordu přes Uložit jako → PDF se zapnutou volbou „Značky struktury dokumentu "
                "pro usnadnění přístupu“, nebo zveřejněte i zdrojový DOCX.")
    try:
        producer = str((reader.metadata or {}).get("/Producer") or "")
        info["producer"] = producer[:120]
    except Exception:
        pass


def _docx_checks(data: bytes, rep: Report, info: dict) -> None:
    import docx
    from docx.oxml.ns import qn
    from .chunkers import detect_heading
    d = docx.Document(io.BytesIO(data))
    body = d.element.body

    # Nadpisy: styl Nadpis vs. „nadpis“ udělaný tučným písmem / číslováním v obyčejném odstavci
    styled, fake = 0, []
    for p in d.paragraphs:
        text = p.text.strip()
        if not text:
            continue
        style = (p.style.name if p.style is not None else "") or ""
        if re.match(r"^(Heading|Nadpis|Title|Název)", style, re.I):
            styled += 1
            continue
        runs = [r for r in p.runs if r.text.strip()]
        bold = runs and all(r.bold or (r.style is not None and r.style.font.bold) for r in runs)
        if len(text) <= 90 and not text.endswith((".", ",", ";")) and (bold or detect_heading(text)):
            fake.append(text)
    info["heading_styles"] = styled
    if fake and len(fake) >= max(2, styled):
        rep.add("fake_headings", "structure", "important" if not styled else "tip",
                f"Nadpisy bez stylu Nadpis ({len(fake)}×)",
                "Nadpis udělaný jen tučným písmem nebo větší velikostí je pro stroj obyčejný odstavec. Úseky se pak "
                "nedělí podle článků a úsek neví, do kterého článku patří – model odpoví „podle směrnice“, "
                "ale neumí říct podle kterého článku.",
                "Označte nadpisy styly Nadpis 1 / Nadpis 2 / Nadpis 3 (Domů → Styly). Vzhled lze ve stylu "
                "upravit, důležité je, aby to byl styl nadpisu.",
                items=fake[:12], count=len(fake))
    elif styled:
        rep.ok("structure", f"Nadpisy používají styly Nadpis ({styled}×).")

    # Obrázky a alternativní text
    pics = list(body.iter(qn("wp:docPr")))
    no_alt = [p for p in pics if not (p.get("descr") or p.get("title") or "").strip()]
    info["images"] = len(pics)
    if pics:
        rep.add("images", "tables", "important" if no_alt else "tip",
                f"Obrázky v dokumentu: {len(pics)}" + (f", z toho bez alternativního textu {len(no_alt)}" if no_alt else ""),
                "Text v obrázku (schéma, sken tabulky, snímek obrazovky) se do indexu nedostane. Model o obrázku neví "
                "nic, pokud jeho obsah není popsaný textem.",
                "Pravidla, hodnoty a postupy neuvádějte jen v obrázku. U každého obrázku vyplňte alternativní text "
                "(pravé tlačítko → Zobrazit alternativní text) nebo pod něj napište, co znázorňuje.",
                count=len(pics))

    # Textová pole – extrakce je nečte
    boxes = [" ".join(t.text or "" for t in box.iter(qn("w:t"))).strip() for box in body.iter(qn("w:txbxContent"))]
    boxes = [b for b in boxes if b]
    if boxes:
        rep.add("text_boxes", "text", "important", f"Text v textových polích ({len(boxes)}×)",
                "Obsah textových polí a tvarů se při indexaci nečte – pro chatbota tento text neexistuje.",
                "Přesuňte text z textových polí do běžných odstavců (zvýraznění lze udělat stylem nebo ohraničením "
                "odstavce).", items=[b[:120] for b in boxes[:8]], count=len(boxes))

    # Tabulky: sloučené buňky, vnořené tabulky, šířka
    tables = d.tables
    info["tables"] = len(tables)
    merged, nested, wide = 0, 0, 0
    for t in tables:
        tbl = t._tbl
        if any(True for _ in tbl.iter(qn("w:gridSpan"))) or any(True for _ in tbl.iter(qn("w:vMerge"))):
            merged += 1
        if any(tc.find(qn("w:tbl")) is not None for tc in tbl.iter(qn("w:tc"))):
            nested += 1
        try:
            if len(t.columns) > 7:
                wide += 1
        except Exception:
            pass
    if merged:
        rep.add("merged_cells", "tables", "important", f"Tabulky se sloučenými buňkami ({merged} z {len(tables)})",
                "Při převodu na text se sloučená buňka zopakuje nebo ztratí a řádek už neodpovídá záhlaví. "
                "Model pak přiřadí hodnotu ke špatnému sloupci (např. lhůtu ke špatné roli).",
                "Navrhněte tabulky bez sloučených buněk: jeden řádek = jeden záznam, jeden sloupec = jeden údaj, "
                "první řádek = záhlaví. Opakující se hodnotu raději napište do každého řádku.", count=merged)
    if nested:
        rep.add("nested_tables", "tables", "important", f"Vnořené tabulky ({nested}×)",
                "Tabulka v tabulce se při převodu na text slije do jedné buňky a ztratí strukturu.",
                "Rozdělte vnořenou tabulku na samostatnou tabulku nebo na odrážky.", count=nested)
    if wide:
        rep.add("wide_tables", "tables", "tip", f"Velmi široké tabulky (víc než 7 sloupců: {wide}×)",
                "Široký řádek se rozdělí do úseku jako dlouhý řetězec hodnot; model snadno splete sloupce.",
                "Zvažte rozdělení na víc užších tabulek nebo transpozici (údaje do řádků).", count=wide)
    if tables and not (merged or nested or wide):
        rep.ok("tables", f"Tabulky ({len(tables)}) mají jednoduchou mřížku bez sloučených buněk.")

    # Revize a komentáře
    ins = sum(1 for _ in body.iter(qn("w:ins"))) + sum(1 for _ in body.iter(qn("w:del")))
    if ins:
        rep.add("revisions", "format", "important", f"Nepřijaté revize (sledované změny: {ins}×)",
                "Do indexu se může dostat starý i nový text zároveň – model pak cituje formulaci, která už neplatí.",
                "Před zveřejněním přijměte nebo odmítněte všechny změny (Revize → Přijmout všechny změny).", count=ins)

    # Údaje jen v záhlaví / zápatí stránky – indexace je nečte
    head_text = []
    for s in d.sections:
        for part in (s.header, s.first_page_header, s.footer):
            try:
                head_text += [p.text.strip() for p in part.paragraphs if p.text.strip()]
                for t in part.tables:
                    head_text += [c.text.strip() for row in t.rows for c in row.cells if c.text.strip()]
            except Exception:
                pass
    head_join = " | ".join(dict.fromkeys(head_text))
    if head_join:
        main = "\n".join(p.text for p in d.paragraphs)[:6000]
        key_info = re.findall(r"(?i)(?:\b[A-Z]{2,4}-[A-Z]{2,4}-\d{2,4}[A-Z]{0,3}(?:/\d{4})?|účinnost\w*[^|]{0,30}|"
                              r"platnost\w*[^|]{0,30}|vydání[^|]{0,15}|verze[^|]{0,15}|revize[^|]{0,15})", head_join)
        missing = [k.strip() for k in key_info if k.strip() and k.strip()[:12].lower() not in main.lower()]
        if missing:
            rep.add("header_only", "card", "important", "Údaje o dokumentu jen v záhlaví / zápatí stránky",
                    "Záhlaví a zápatí stránky se při indexaci nečtou. Číslo předpisu, verze nebo účinnost uvedené jen "
                    "tam AI nezná – nepozná, který předpis platí.",
                    "Uveďte číslo, verzi a účinnost i v textu titulní strany (např. tabulka „Číslo: … / Verze: … / "
                    "Účinnost od: …“).", items=missing[:6])


# =============================================================================
# Karta dokumentu (úvodní strana)
# =============================================================================

CARD_FIELDS = [
    ("code", "important", "Číslo / označení předpisu", "Číslo směrnice: LP-SD-001E/2025"),
    ("title", "important", "Úplný název na titulní straně", "SMĚRNICE O PŘÍSTUPU DO HANGÁRU (jako nadpis)"),
    ("valid_from", "important", "Datum účinnosti", "Účinnost od: 1. 4. 2025"),
    ("summary", "important", "Účel – o čem dokument je", "Účel: Směrnice stanovuje pravidla vstupu …"),
    ("scope", "tip", "Rozsah platnosti – pro koho platí", "Rozsah platnosti: všichni zaměstnanci a dodavatelé v areálu …"),
    ("owner", "tip", "Garant / gestor", "Garant: vedoucí oddělení bezpečnosti"),
    ("approved_by", "tip", "Kdo schválil / vydal", "Schválil: generální ředitel"),
    ("version", "tip", "Verze / vydání", "Vydání: 3"),
]


def _card_checks(doc: Document, rep: Report) -> dict:
    from . import doc_meta
    meta = doc_meta.extract_rules(doc)
    missing = [(f, sev, label, ex) for f, sev, label, ex in CARD_FIELDS if not meta.get(f)]
    found = [label for f, _, label, _ in CARD_FIELDS if meta.get(f)]
    if found:
        rep.ok("card", "Na úvodní straně se našlo: " + ", ".join(found) + ".")
    if missing:
        important = [m for m in missing if m[1] == "important"]
        rep.add("card_missing", "card", "important" if important else "tip",
                f"Úvodní strana: chybí {len(missing)} z {len(CARD_FIELDS)} údajů",
                "Z úvodní strany se skládá karta dokumentu: podle ní chatbot najde, „která směrnice řeší …“, pozná "
                "platnou verzi a nahrazené předpisy a uvede garanta. Co na úvodní straně není ve tvaru „Popisek: "
                "hodnota“, to se vytahuje odhadem nebo vůbec.",
                "Začněte dokument jednotnou hlavičkou s popisky. Pro každý údaj jeden řádek „Popisek: hodnota“:",
                items=[f"{label} – např. „{ex}“" for _, _, label, ex in missing])
    if not meta.get("replaces"):
        rep.add("card_replaces", "card", "tip", "Není uvedeno, co dokument ruší / nahrazuje",
                "Když nová verze neříká, kterou starou ruší, a obě jsou v indexu, model může citovat neplatnou verzi.",
                "Uveďte „Ruší: LP-SD-001D/2019 ze dne …“ (nebo „Ruší: nic“ u nového předpisu).")
    abbr_fn = getattr(doc_meta, "extract_abbreviations", None)
    meta["_abbreviations"] = abbr_fn(doc) if abbr_fn else {}
    return meta


# =============================================================================
# Struktura
# =============================================================================

def _structure_checks(doc: Document, rep: Report) -> dict:
    from .chunkers import find_references, heading_matches, parse_structure
    sections = parse_structure(doc)
    total = sum(len(t) for _, t in doc.pages)
    outline = []
    for s in sections:
        if s.path and (not outline or outline[-1]["path"] != s.path):
            outline.append({"path": s.path, "page": s.page, "chars": len(s.body)})
        elif outline and outline[-1]["path"] == s.path:
            outline[-1]["chars"] += len(s.body)
    headed = [s for s in sections if s.path]
    if total > 3000 and len(outline) < 3:
        rep.add("no_structure", "structure", "critical" if total > 8000 else "important",
                "Dokument nemá rozpoznatelné členění na články / kapitoly",
                "Bez nadpisů se dokument dělí na úseky po pevném počtu znaků – řezy padají doprostřed pravidel "
                "a úsek nenese informaci, ke kterému článku patří. Model pak hůř najde správnou pasáž a neumí ji "
                "citovat.",
                "Členěte text na číslované články nebo kapitoly s výstižným nadpisem („Článek 5 Výjimky ze zákazu "
                "vjezdu“, „3.2 Postup při ztrátě karty“). Jeden článek = jedno téma.")
    elif outline:
        rep.ok("structure", f"Rozpoznáno {len(outline)} nadpisů / článků.")

    # Dlouhé sekce bez dalšího členění
    long = [o for o in outline if o["chars"] > LONG_SECTION]
    if long:
        rep.add("long_sections", "structure", "tip", f"Dlouhé části bez dalšího členění ({len(long)}×)",
                "Dlouhý článek se rozdělí na víc úseků; prostřední úseky pak nesou jen obecný nadpis a model "
                "z nich hůř pozná, o čem přesně jsou.",
                f"Rozdělte části delší než ~{LONG_SECTION // 1000} 000 znaků (~1,5 strany) na pododdíly s vlastním "
                "nadpisem.", items=[f"{' › '.join(o['path'][-2:])} – {o['chars']:,} znaků (str. {o['page']})".replace(",", " ")
                                    for o in long[:10]], count=len(long))

    # Díry v číslování článků a duplicitní nadpisy
    nums = []
    for o in outline:
        m = re.match(r"^(?:ČLÁNEK|Článek|Čl\.)\s*(\d+)", o["path"][-1])
        if m:
            nums.append(int(m.group(1)))
    gaps = [f"po čl. {a} následuje čl. {b}" for a, b in zip(nums, nums[1:]) if b not in (a + 1, a)]
    if gaps:
        rep.add("numbering", "structure", "tip", "Nesouvislé číslování článků",
                "Odkazy „podle čl. 7“ se dohledávají podle čísla článku. Když číslování přeskakuje (nebo článek "
                "chybí v extrahovaném textu), model odkaz nedohledá.",
                "Zkontrolujte číslování článků a používejte automatické číslování stylů.", items=gaps[:8])
    last = Counter(o["path"][-1].strip().lower() for o in outline)
    dup = [h for h, c in last.items() if c > 1 and len(h) > 3]
    if dup:
        rep.add("dup_headings", "structure", "tip", f"Stejně pojmenované nadpisy ({len(dup)}×)",
                "Několik částí se stejným nadpisem („Postup“, „Odpovědnost“) se ve výsledcích vyhledávání špatně "
                "rozlišuje – model nepozná, který „Postup“ je ten správný.",
                "Dejte nadpisům konkrétní název: „Postup při ztrátě karty“ místo „Postup“.", items=dup[:10])

    # Odkazy na články, které v dokumentu nejsou
    headings = [" › ".join(o["path"]) for o in outline]
    broken: dict[tuple[str, str], dict] = {}
    label = {"par": "§", "cl": "čl.", "kap": "kapitola", "pril": "příloha"}
    for s in headed:
        for kind, num in find_references(s.heading + "\n" + s.body):
            if kind == "kap":
                continue                                 # „kapitola 5“ bývá i v jiném dokumentu / zákoně
            if not any(heading_matches(h, (kind, num)) for h in headings):
                broken.setdefault((kind, num), {"page": s.page, "text": f"{label[kind]} {num} – v části „{s.path[-1]}“"})
    if broken and outline:
        rep.add("broken_refs", "structure", "tip", f"Odkazy na části, které se v dokumentu nenašly ({len(broken)}×)",
                "Chatbot umí k nalezenému úseku dohledat článek, na který odkazuje. Když cíl odkazu nemá nadpis "
                "s tímto číslem (nebo jde o jiný předpis bez uvedení jeho čísla), odkaz zůstane slepý.",
                "Ověřte čísla odkazů. Odkazujete-li na jiný předpis, uveďte jeho číslo: „podle čl. 4 směrnice "
                "LP-SD-003/2024“. Přílohy nadepište „Příloha č. 1 …“.",
                examples=list(broken.values())[:8], count=len(broken))
    return {"outline": outline[:200], "sections": len(outline), "chars": total}


# =============================================================================
# Jazyk
# =============================================================================

_VAGUE_REF = re.compile(r"(?i)\b(viz\s+(?:výše|níže|předchozí|následující)|výše\s+uveden\w*|níže\s+uveden\w*|"
                        r"výše\s+popsan\w*|níže\s+popsan\w*|uveden\w*\s+(?:výše|níže)|v\s+předchozí\w*\s+(?:článku|kapitole|bodě|odstavci)|"
                        r"v\s+následující\w*\s+(?:článku|kapitole|bodě|odstavci)|(?:viz|dle|podle)\s+přílohy(?!\s*(?:č\.|\d|[A-Z]\b)))")
_ANAPHORA = re.compile(r"^(Tento|Tato|Toto|Tyto|Ten|Ta|To|Ti|Uvedený|Uvedená|Uvedené|Výše uveden\w*|Takto|"
                       r"Dále|Rovněž|Obdobně|Stejně tak|V takovém případě|V tomto případě)\b"
                       # „Tato směrnice upravuje…“ odkazuje na celý dokument – to je v pořádku
                       r"(?!\s+(?:směrnic|předpis|dokument|provozní\s+řád|řád|návod|norm|pokyn|metodik|příkaz)\w*)")
_RELATIVE_TIME = re.compile(r"(?i)\b(letos\w*|loni\w*|v\s+letošním\s+roce|v\s+příštím\s+roce|v\s+minulém\s+roce|"
                            r"příští\w*\s+(?:měsíc|rok|týden)\w*|do\s+konce\s+(?:roku|měsíce)(?!\s*\d)|"
                            r"v\s+současné\s+době|v\s+současnosti|nově\s+(?:se|je|platí)|aktuálně|"
                            r"od\s+příštího\s+\w+|v\s+nejbližší\s+době|dosud|doposud)\b")
_VAGUE = re.compile(r"(?i)\b(zpravidla|pokud\s+možno|v\s+přiměřené\s+(?:lhůtě|době|míře)|přiměřen\w+\s+(?:opatření|způsobem)|"
                    r"v\s+případě\s+potřeby|dle\s+potřeby|podle\s+potřeby|apod\.|atd\.|a\s+podobně|a\s+jin[éá]\w*|"
                    r"v\s+odůvodněných\s+případech|včas|co\s+nejdříve|neprodleně|obvykle|případně|"
                    r"příslušn[ýáé]\w*\s+(?:vedoucí|pracovník|útvar|osoba|oddělení))\b")
_ABBR_TOKEN = re.compile(r"(?<![\w-])([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽa-z]{1,6})(?![\w-])")
_ROMAN_ONLY = re.compile(r"^[IVXLC]+$")
_COMMON_ABBR = {"ČR", "EU", "CZ", "ID", "IT", "PDF", "DOCX", "SR", "USA", "IČ", "DIČ", "IČO", "OK", "ČSN", "EN", "ISO",
                "SMS", "GPS", "DPH", "PC", "WC", "QR", "SK", "TV", "Kč", "CEO", "ON", "OFF", "OR", "AND", "NE",
                "ANO", "NA", "LP", "Sb", "MHz", "kW", "km", "TOP"}


def _sentences(text: str) -> list[str]:
    from .chunkers import split_sentences
    return split_sentences(re.sub(r"\s+", " ", text))


def _language_checks(doc: Document, rep: Report, sections_info: dict, meta: dict) -> None:
    from .chunkers import parse_structure

    n, ex = _find_all(doc, _VAGUE_REF)
    if n:
        rep.add("vague_refs", "language", "important", f"Odkazy „viz výše / níže uvedený“ ({n}×)",
                "Dokument se pro AI dělí na úseky a model dostane jen několik z nich. „Výše uvedená osoba“ nebo "
                "„viz níže“ v úseku ukazuje na text, který model nemá – neví, o koho nebo o co jde.",
                "Pojmenujte to, na co odkazujete, nebo odkažte číslem: „vedoucí směny (čl. 3 odst. 2)“, "
                "„podle Přílohy č. 2 Seznam kontaktů“.", examples=ex, count=n)
    else:
        rep.ok("language", "Bez vágních odkazů „viz výše / níže“.")

    # Části, které začínají zájmenem – úsek bez předchozího textu nedává smysl
    starts = []
    for s in parse_structure(doc):
        if not s.path or not s.blocks:
            continue
        first = s.blocks[0].text.strip()
        m = _ANAPHORA.match(first)
        if m:
            starts.append({"page": s.page, "text": f"„{s.path[-1]}“: {first[:140]}…", "match": m.group(0)})
    if starts:
        rep.add("anaphora", "language", "tip", f"Části začínající „Tento / Tato / Uvedený…“ ({len(starts)}×)",
                "Úsek začínající zájmenem neříká, o čem je – „Tato povinnost se nevztahuje na …“ bez předchozího "
                "odstavce. Vyhledávání ho najde hůř a model ho může přiřadit ke špatnému pravidlu.",
                "Na začátku článku nebo odstavce zopakujte podmět: „Povinnost nosit identifikační kartu se "
                "nevztahuje na …“.", examples=starts, count=len(starts))

    # Zkratky bez vysvětlení
    defined = set((meta.get("_abbreviations") or {}).keys())
    text = "\n".join(t for _, t in doc.pages)
    counts: Counter = Counter()
    first_page: dict[str, int] = {}
    for page, t in doc.pages:
        for line in t.split("\n"):
            letters = [c for c in line if c.isalpha()]
            if letters and sum(c.isupper() for c in letters) / len(letters) > 0.7:
                continue                                 # NADPIS VERZÁLKAMI
            for m in _ABBR_TOKEN.finditer(line):
                tok = m.group(1)
                ups = sum(c.isupper() for c in tok)
                if ups < 2 or ups < len(tok) / 2 or _ROMAN_ONLY.match(tok) or tok in _COMMON_ABBR:
                    continue
                if tok.isupper() and len(tok) >= 5:
                    continue                             # „PŘÍLOHA“, „RESET“ – slovo verzálkami, ne zkratka
                if m.start() > 0 and line[m.start() - 1] in "„\"'“»":
                    continue                             # „ZAP“ v uvozovkách = popisek tlačítka / hlášení
                counts[tok] += 1
                first_page.setdefault(tok, page)
    for tok in list(counts):
        if tok in defined or re.search(rf"\(\s*{re.escape(tok)}\s*\)|^\s*{re.escape(tok)}\s*(?:[–—=:|\t]|\s-\s)",
                                       text, re.M):
            del counts[tok]
    undefined = [t for t, _ in counts.most_common() if not re.search(r"\d", t)][:20]
    if undefined:
        rep.add("abbreviations", "language", "important" if len(undefined) >= 5 else "tip",
                f"Zkratky bez vysvětlení ({len(undefined)})",
                "Model zkratku buď nezná, nebo si ji vyloží po svém (obecný význam místo interního). Zaměstnanec se "
                "navíc ptá plným názvem – a v textu je jen zkratka, takže se pasáž nenajde.",
                "Doplňte oddíl „Zkratky a pojmy“ na začátek dokumentu (tabulka Zkratka | Význam) nebo zkratku "
                "při prvním použití rozepište: „Security Management System (SeMS)“.",
                items=[f"{t} ({counts[t]}×, poprvé str. {first_page[t]})" for t in undefined])
    elif defined:
        rep.ok("language", f"Zkratky jsou vysvětlené ({len(defined)} v oddílu Zkratky nebo v závorce).")

    # Dlouhé věty
    long_sent = []
    for page, t in doc.pages:
        for s in _sentences(t):
            if len(s.split()) > LONG_SENTENCE and not re.search(r"\s\|\s", s):
                long_sent.append({"page": page, "text": s[:260] + ("…" if len(s) > 260 else ""),
                                  "match": f"{len(s.split())} slov"})
    if len(long_sent) >= 2:
        rep.add("long_sentences", "language", "tip", f"Velmi dlouhé věty (víc než {LONG_SENTENCE} slov: {len(long_sent)}×)",
                "Dlouhá věta s několika podmínkami a výjimkami se snadno rozpadne mezi dva úseky a model z ní "
                "vytáhne jen část pravidla (třeba bez výjimky).",
                "Rozdělte souvětí: jedna věta = jedno pravidlo. Podmínky a výjimky dejte do odrážek.",
                examples=long_sent, count=len(long_sent))

    n, ex = _find_all(doc, _RELATIVE_TIME)
    if n:
        rep.add("relative_time", "language", "tip", f"Relativní časové údaje ({n}×)",
                "„Letos“, „v současné době“ nebo „nově“ model vztáhne k dnešku, ne ke dni vydání předpisu. "
                "Za rok je informace chybná, ale model ji podá jako aktuální.",
                "Pište konkrétní data: „od 1. 1. 2026“ místo „od příštího roku“.", examples=ex, count=n)

    n, ex = _find_all(doc, _VAGUE)
    if n >= 3:
        rep.add("vague", "language", "tip", f"Neurčité formulace ({n}×)",
                "„Zpravidla“, „v přiměřené lhůtě“, „příslušný vedoucí“, „apod.“ – na otázku „do kdy“ nebo „kdo“ "
                "pak model nemá přesnou odpověď a musí odhadovat (nebo odpoví vyhýbavě).",
                "Kde jde o povinnost, uveďte konkrétní lhůtu, roli a výčet: „do 3 pracovních dnů“, „vedoucí "
                "směny ŘLP“, úplný seznam místo „apod.“.", examples=ex, count=n)


# =============================================================================
# Posouzení jazykovým modelem – hlavní zpětná vazba autorovi
# =============================================================================
# Model dostane text dokumentu (stejná extrakce jako při indexaci), rozpoznanou osnovu a nálezy pravidel
# a vrátí redakční posudek: co upravit ve struktuře, tabulkách, odkazech, pojmech a formulacích, vždy
# s konkrétní ukázkou (přepsaný odstavec, přestavěná tabulka v Markdownu, nový nadpis) a návrhem osnovy.

ASPECTS = {
    "struktura": "Struktura a členění",
    "tabulky": "Tabulky a výčty",
    "odkazy": "Odkazy a návaznosti",
    "pojmy": "Pojmy a zkratky",
    "jednoznacnost": "Jednoznačnost pravidel",
    "metadata": "Úvodní strana a platnost",
}

LLM_PROMPT = """Jsi zkušený redaktor interních předpisů letiště (směrnice, provozní řády, návody) a zároveň víš,
jak s nimi pracuje AI asistent (RAG): dokument se rozdělí na úseky podle nadpisů (cca 1–2 odstavce), vyhledávání
najde několik úseků a model odpovídá jen z nich. Úsek proto musí dávat smysl sám o sobě a nadpis musí říkat,
o čem úsek je.

Dostaneš text dokumentu tak, jak ho vidí AI (vytažený z PDF/DOCX; tabulky jako řádky „buňka | buňka“),
rozpoznanou osnovu nadpisů a nálezy automatické kontroly. Napiš autorovi zpětnou vazbu, jak dokument upravit,
aby byl přehlednější a strojově lépe čitelný. Posuzuj hlavně:

- struktura: logika členění, jedno téma na článek, výstižné a konkrétní nadpisy (ne „Postup“, „Ostatní“),
  hloubka členění, příliš dlouhé nebo smíšené články, chybějící oddíly (účel, rozsah platnosti, pojmy a zkratky,
  odpovědnosti, postup, výjimky, související dokumenty)
- tabulky: sloučené buňky, nejasné záhlaví, chybějící jednotky; informace, které by byly přehlednější jako
  tabulka (role × odpovědnost, lhůty, limity, kontakty), nebo tabulka, která má být číslovaný postup
- odkazy: „viz výše/níže“, odkazy na nejmenované předpisy, přílohy bez čísla, odkazy na články, které nesedí,
  interní systémy a formuláře bez názvu či čísla
- pojmy: zkratky a odborné pojmy bez vysvětlení, různé názvy pro stejnou věc
- jednoznacnost: povinnost bez určení kdo / co / do kdy / za jakých podmínek, vágní „příslušný“, „zpravidla“,
  „apod.“, rozpory mezi články
- metadata: číslo, účinnost, garant, rozsah platnosti, co předpis ruší – čitelně na začátku dokumentu

Pravidla:
- Buď konkrétní a věcný, piš česky, oslovuj autora („doporučuji…“). Nehodnoť pravopis ani styl.
- Každé doporučení se opírá o konkrétní místo: krátká přesná citace z textu (max. 200 znaků) a umístění
  (článek / kapitola). U doporučení k celému dokumentu nech citaci prázdnou.
- U každého doporučení dej ukázku („example“): přepsaný text, přestavěnou tabulku v Markdownu
  (| Sloupec | Sloupec |) nebo nový nadpis. Nevymýšlej fakta – kde údaj v textu chybí, napiš [doplnit].
- Seřaď od nejpřínosnějšího. Max. 12 doporučení.
- Navrhni vylepšenou osnovu (seznam nadpisů s číslováním), pokud by změna členění pomohla; jinak prázdný seznam.
- Uveď 2–4 silné stránky (co je dobře a má zůstat).
- Přidej 3–5 otázek, které by zaměstnanec mohl položit a na které dokument neodpovídá jednoznačně."""

# Pevná část – formát odpovědi, podle kterého se odpověď zpracuje. Uživatel ji na stránce vidí, ale nemění.
OUTPUT_FORMAT = """Vrať pouze JSON:
{"summary": "3–4 věty celkového hodnocení",
 "rating": 1-5,
 "strengths": ["..."],
 "recommendations": [{"aspect": "struktura|tabulky|odkazy|pojmy|jednoznacnost|metadata",
     "priority": "high|medium|low", "title": "krátký název doporučení", "location": "...", "quote": "...",
     "problem": "proč to vadí čtenáři a AI", "suggestion": "co udělat", "example": "ukázka úpravy (může být Markdown)"}],
 "outline": ["1 Účel a rozsah platnosti", "2 Pojmy a zkratky", "..."],
 "questions": [{"question": "...", "why": "..."}]}"""


def _rule_hints(findings: list[dict]) -> str:
    lines = []
    for f in findings:
        extra = "; ".join(f["items"][:6]) or "; ".join(e.get("match") or e["text"][:60] for e in f["examples"][:3])
        lines.append(f"- {f['title']}" + (f" ({extra})" if extra else ""))
    return "\n".join(lines) or "- žádné"


MAX_PROMPT = 20000
MAX_CONTEXT = 8000


def system_prompt(prompt: str | None = None, context: str | None = None) -> str:
    """Systémový prompt: pokyny (výchozí LLM_PROMPT, nebo upravené uživatelem) + doplňující kontext od
    uživatele + pevný formát odpovědi."""
    parts = [(prompt or "").strip()[:MAX_PROMPT] or LLM_PROMPT]
    if (context or "").strip():
        parts.append("DOPLŇUJÍCÍ KONTEXT OD AUTORA / ORGANIZACE (zohledni ho při posudku):\n"
                     + context.strip()[:MAX_CONTEXT])
    parts.append(OUTPUT_FORMAT)
    return "\n\n".join(parts)


def llm_review(doc: Document, outline: list[dict] | None = None, findings: list[dict] | None = None,
               prompt: str | None = None, context: str | None = None) -> dict:
    from . import azure_clients as az
    text = "\n\n".join(f"[strana {p}]\n{t}" for p, t in doc.pages)
    limit = cfg._int("RAG_READABILITY_CHARS", LLM_CHARS)
    truncated = len(text) > limit
    osnova = "\n".join("  " * (len(o["path"]) - 1) + o["path"][-1] for o in (outline or [])[:120]) \
        or "(nerozpoznány žádné nadpisy)"
    user = (f"DOKUMENT: {doc.source}\n\nROZPOZNANÁ OSNOVA (jak ji vidí dělení na úseky):\n{osnova}\n\n"
            f"NÁLEZY AUTOMATICKÉ KONTROLY (mohou být nepřesné):\n{_rule_hints(findings or [])}\n\n"
            f"TEXT DOKUMENTU{' (zkrácený)' if truncated else ''}:\n{text[:limit]}")
    raw = az.chat([{"role": "system", "content": system_prompt(prompt, context)}, {"role": "user", "content": user}],
                  max_completion_tokens=12000)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    try:
        data = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"nečitelná odpověď modelu: {raw[:200]!r}")
    flat = re.sub(r"\s+", " ", text).lower()
    recs = []
    for r in data.get("recommendations") or []:
        if not isinstance(r, dict) or not (r.get("problem") or r.get("suggestion")):
            continue
        r = {k: str(r.get(k) or "") for k in ("aspect", "priority", "title", "location", "quote", "problem",
                                               "suggestion", "example")}
        r["aspect"] = r["aspect"] if r["aspect"] in ASPECTS else "struktura"
        r["priority"] = r["priority"] if r["priority"] in ("high", "medium", "low") else "medium"
        q = re.sub(r"\s+", " ", r["quote"]).strip(" „“\"…").lower()
        r["quote_found"] = bool(q) and q[:50] in flat          # citace se v dokumentu opravdu našla
        recs.append(r)
    try:
        rating = max(1, min(5, int(data.get("rating"))))
    except (TypeError, ValueError):
        rating = None
    return {"summary": str(data.get("summary") or ""), "rating": rating,
            "strengths": [str(x) for x in data.get("strengths") or [] if x][:6],
            "recommendations": recs[:15],
            "outline": [str(x) for x in data.get("outline") or [] if x][:60],
            "questions": [q for q in data.get("questions") or [] if isinstance(q, dict) and q.get("question")][:8],
            "aspects": ASPECTS, "truncated": truncated, "chars": min(len(text), limit),
            "model": az.CHAT_DEPLOYMENT,
            "custom_prompt": bool((prompt or "").strip()) and prompt.strip() != LLM_PROMPT.strip(),
            "context": bool((context or "").strip())}


# =============================================================================
# Celek
# =============================================================================

def _score(findings: list[dict]) -> tuple[int, list[dict]]:
    per_cat: dict[str, int] = {}
    for f in findings:
        per_cat[f["category"]] = per_cat.get(f["category"], 0) + SEVERITY[f["severity"]][1]
    cats = []
    total = 100
    for cid, (label, cap) in CATEGORIES.items():
        lost = min(per_cat.get(cid, 0), cap)
        total -= lost
        cats.append({"id": cid, "label": label, "lost": lost, "max": cap,
                     "issues": sum(1 for f in findings if f["category"] == cid)})
    return max(0, total), cats


def analyze(filename: str, data: bytes, doc_type: str | None = None, llm: bool = True,
            prompt: str | None = None, context: str | None = None) -> dict:
    """Posudek jazykového modelu + rychlá kontrola pravidly (llm=False jen pravidla, zdarma). Nic neukládá."""
    rep = Report()
    name = filename.lower()
    info: dict = {"name": filename, "format": name.rsplit(".", 1)[-1] if "." in name else "?"}
    if name.endswith(".pdf"):
        try:
            _pdf_checks(data, rep, info)
        except Exception as e:
            log.warning("citelnost PDF %s: %s", filename, e)
    elif name.endswith(".docx"):
        try:
            _docx_checks(data, rep, info)
        except Exception as e:
            log.warning("citelnost DOCX %s: %s", filename, e)
    elif name.endswith((".txt", ".md")):
        rep.add("plain_text", "format", "tip", "Prostý text bez formátování",
                "Prostý text nemá styly nadpisů ani tabulky; strukturu je třeba poznat z číslování.",
                "Pro předpisy používejte DOCX se styly nadpisů (nebo Markdown s # nadpisy).")

    doc = extract(filename, data, doc_type=doc_type)
    info["pages"] = info.get("pages") or len(doc.pages)
    info["chars"] = sum(len(t) for _, t in doc.pages)
    if not info["chars"]:
        if not any(f["id"] == "scan" for f in rep.findings):
            rep.add("scan", "text", "critical", "Z dokumentu nejde vytáhnout žádný text",
                    "AI nemá z čeho odpovídat.", "Uložte dokument jako DOCX nebo PDF přímo z Wordu (ne sken).")
        score, cats = _score(rep.findings)
        return _result(info, rep, score, cats, None, {"outline": [], "sections": 0, "chars": 0}, None, None)

    meta = _card_checks(doc, rep)
    struct = _structure_checks(doc, rep)
    _language_checks(doc, rep, struct, meta)

    order = {"critical": 0, "important": 1, "tip": 2}
    rep.findings.sort(key=lambda f: (order[f["severity"]], list(CATEGORIES).index(f["category"])))
    score, cats = _score(rep.findings)

    review, review_error = None, None
    if llm:
        try:
            review = llm_review(doc, struct.get("outline"), rep.findings, prompt, context)
        except Exception as e:
            log.exception("citelnost llm %s", filename)
            review_error = str(e)
    card = {k: v for k, v in meta.items() if not k.startswith("_")}
    card["abbreviations"] = meta.get("_abbreviations") or card.get("abbreviations") or {}
    return _result(info, rep, score, cats, card, struct, review, review_error)


def _result(info, rep, score, cats, card, struct, review, review_error) -> dict:
    grade = next((label, cls) for limit, label, cls in GRADES if score >= limit)
    counts = Counter(f["severity"] for f in rep.findings)
    return {"document": info, "score": score, "grade": grade[0], "grade_class": grade[1],
            "counts": {k: counts.get(k, 0) for k in SEVERITY},
            "severity_labels": {k: v[0] for k, v in SEVERITY.items()},
            "categories": cats, "findings": rep.findings, "passed": rep.passed, "card": card,
            "card_labels": _card_labels(), "structure": struct, "llm": review, "llm_error": review_error}


def _card_labels() -> dict:
    from . import doc_meta
    return dict(doc_meta.LABELS)
