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
        if any(f["id"] == fid for f in self.findings):
            return                       # totéž už našla kontrola originálu (DOCX) – ta je přesnější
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
    _header_only(head_text, "\n".join(p.text for p in d.paragraphs), rep)


def _header_only(head_text: list[str], main: str, rep: Report) -> None:
    """Číslo předpisu, verze nebo účinnost jen v záhlaví / zápatí stránky (indexace je zahazuje)."""
    head_join = " | ".join(dict.fromkeys(t for t in head_text if t))
    if not head_join:
        return
    main = main[:6000].lower()
    key_info = re.findall(r"(?i)(?:\b[A-Z]{2,4}-[A-Z]{2,4}-\d{2,4}[A-Z]{0,3}(?:/\d{4})?|účinnost\w*[^|]{0,30}|"
                          r"platnost\w*[^|]{0,30}|vydání[^|]{0,15}|verze[^|]{0,15}|revize[^|]{0,15})", head_join)
    missing = list(dict.fromkeys(k.strip() for k in key_info if k.strip() and k.strip()[:12].lower() not in main))
    if missing:
        rep.add("header_only", "card", "important", "Údaje o dokumentu jen v záhlaví / zápatí stránky",
                "Záhlaví a zápatí stránky se při indexaci nečtou. Číslo předpisu, verze nebo účinnost uvedené jen "
                "tam AI nezná – nepozná, který předpis platí.",
                "Uveďte číslo, verzi a účinnost i v textu titulní strany (např. tabulka „Číslo: … / Verze: … / "
                "Účinnost od: …“).", items=missing[:6])


# =============================================================================
# Markdown z Document Intelligence / Content Understanding (nebo nahraný .md)
# =============================================================================
# DI i CU (prebuilt-layout) vracejí Markdown: nadpisy „#“, tabulky jako HTML <table> (sloučené buňky jako
# rowspan/colspan), obrázky jako <figure> (DI) nebo ![text](figures/…) (CU), záhlaví a zápatí jako
# <!-- PageHeader="…" --> (DI) / <!-- PageHeader: … --> (CU), strany
# <!-- PageBreak -->. CU prebuilt-documentSearch navíc do <figure> píše popis obrázku a diagram jako Mermaid.
# Tady se kontroluje to, co z dokumentu zbylo po převodu – tedy přesně to, co se zaindexuje.

MD_PREFIX = "_rag-md/"               # uložený Markdown vedle originálu (originál se nikdy nepřepisuje)
# DI: <!-- PageHeader="text" -->, CU: <!-- PageHeader: text --> (čísla stran PageNumber se nekontrolují)
_HEAD_COMMENT = re.compile(r'<!--\s*Page(?:Header|Footer)\s*(?:=\s*"([^"]*)"|:\s*(.*?))\s*-->', re.S)


def _head_texts(raw_md: str) -> list[str]:
    # CU dává logo v záhlaví jako ![Letiště Praha](figures/1.1) → jen alt text
    return [_MD_IMAGE.sub(lambda m: m.group(1), a or b).strip() for a, b in _HEAD_COMMENT.findall(raw_md)]
_TABLE_TAG = re.compile(r"</?table\b[^>]*>", re.I)
_FIGURE = re.compile(r"<figure\b[^>]*>(.*?)</figure>", re.I | re.S)
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_TAG = re.compile(r"<[^>]+>")


def is_markdown(text: str) -> bool:
    return bool(re.search(r"(?m)^#{1,6}\s|<table\b|<figure\b|<!--\s*PageBreak", text or ""))


def _html_tables(text: str) -> list[str]:
    """Tabulky nejvyšší úrovně (vnořené zůstanou uvnitř bloku)."""
    out, depth, start = [], 0, 0
    for m in _TABLE_TAG.finditer(text):
        if m.group(0)[1] != "/":
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                out.append(text[start:m.end()])
    return out


def _cell_text(html: str) -> str:
    return re.sub(r"\s+", " ", _TAG.sub(" ", html)).strip()


def _markdown_checks(doc: Document, rep: Report, info: dict, raw_md: str | None = None) -> None:
    pages = doc.pages
    # --- tabulky -------------------------------------------------------------------------------
    merged, nested, no_head, wide, n = [], [], [], [], 0
    for page, text in pages:
        for t in _html_tables(text):
            n += 1
            rows = re.findall(r"<tr\b.*?</tr>", t, re.I | re.S)
            first = _cell_text(rows[0])[:80] if rows else _cell_text(t)[:80]
            ex = {"page": page, "text": f"tabulka „{first}…“", "match": ""}
            if re.search(r'(?:row|col)span\s*=\s*"?([2-9]|\d{2,})', t, re.I):
                merged.append(ex)
            if len(_TABLE_TAG.findall(t)) > 2:
                nested.append(ex)
            if "<th" not in t.lower():
                no_head.append(ex)
            if rows and max(len(re.findall(r"<t[dh]\b", r, re.I)) for r in rows) > 7:
                wide.append(ex)
        # Markdown tabulky „| a | b |“ (nahraný .md)
        n += len(re.findall(r"(?m)^\s*\|[^\n]*\|\s*\n\s*\|\s*:?-{2,}", text))
    info["tables"] = info.get("tables") or n
    if merged:
        rep.add("merged_cells", "tables", "important", f"Tabulky se sloučenými buňkami ({len(merged)} z {n})",
                "Převod rozpoznal sloučené buňky (rowspan / colspan). Při dělení na úseky a v odpovědi modelu se "
                "hodnota sloučené buňky snadno přiřadí ke špatnému řádku nebo sloupci.",
                "Navrhněte tabulky bez sloučených buněk: jeden řádek = jeden záznam, první řádek = záhlaví. "
                "Opakující se hodnotu napište do každého řádku.", examples=merged, count=len(merged))
    if nested:
        rep.add("nested_tables", "tables", "important", f"Vnořené tabulky ({len(nested)}×)",
                "Tabulka v tabulce se při převodu i při dělení na úseky rozpadá.",
                "Rozdělte vnořenou tabulku na samostatnou tabulku nebo na odrážky.", examples=nested, count=len(nested))
    if no_head:
        rep.add("table_no_header", "tables", "tip", f"Tabulky bez rozpoznaného záhlaví ({len(no_head)} z {n})",
                "Bez záhlaví model neví, co znamenají hodnoty ve sloupcích (lhůta? rychlost? kontakt?). Když se "
                "tabulka rozdělí do víc úseků, další úseky nemají ani tušení, o jakou tabulku jde.",
                "Dejte tabulce první řádek se záhlavím (ve Wordu Rozložení → Opakovat řádky záhlaví) a jednotky "
                "uveďte v záhlaví („Rychlost [km/h]“).", examples=no_head, count=len(no_head))
    if wide:
        rep.add("wide_tables", "tables", "tip", f"Velmi široké tabulky (víc než 7 sloupců: {len(wide)}×)",
                "Široký řádek se rozdělí do úseku jako dlouhý řetězec hodnot; model snadno splete sloupce.",
                "Zvažte rozdělení na víc užších tabulek nebo transpozici (údaje do řádků).", examples=wide, count=len(wide))
    if n and not (merged or nested or no_head or wide):
        rep.ok("tables", f"Tabulky po převodu ({n}) mají záhlaví a jednoduchou mřížku.")

    # --- obrázky -------------------------------------------------------------------------------
    empty, fragments, generated, figs = [], [], [], 0
    for page, text in pages:
        for m in _FIGURE.finditer(text):
            figs += 1
            inner = m.group(1)
            plain = _cell_text(inner)
            letters = sum(c.isalpha() for c in plain)
            ex = {"page": page, "text": plain[:140] or "(prázdný obrázek)", "match": ""}
            if re.search(r"```\s*(mermaid|chart)|<figcaption|description", inner, re.I) and letters > 30:
                generated.append(ex)
            elif letters < 30:
                empty.append(ex)
            else:
                fragments.append(ex)
        for m in _MD_IMAGE.finditer(text):
            figs += 1
            if len(m.group(1).strip()) < 5:
                empty.append({"page": page, "text": m.group(0)[:140], "match": ""})
    info["images"] = info.get("images") or figs
    if empty:
        rep.add("figure_empty", "tables", "important", f"Obrázky, ze kterých nezbyl žádný text ({len(empty)} z {figs})",
                "Po převodu je na místě obrázku jen prázdné místo nebo pár znaků. Co obrázek ukazuje (schéma, "
                "postup, mapa, tabulka jako obrázek), to AI nezná.",
                "Pod každý důležitý obrázek napište větou, co znázorňuje, a vyplňte alternativní text. Tabulky a "
                "postupy nevkládejte jako obrázek.", examples=empty, count=len(empty))
    if fragments:
        rep.add("figure_fragments", "tables", "tip", f"Text z obrázků jen jako útržky ({len(fragments)}×)",
                "Z obrázku (diagramu, schématu) se vytáhly jednotlivé popisky bez souvislostí („1 2 3 Sloučení“). "
                "Model z nich nepozná, co diagram říká, a útržky ruší vyhledávání.",
                "Doplňte k diagramu textový popis postupu (číslované kroky) – obrázek pak jen ilustruje text.",
                examples=fragments, count=len(fragments))
    if generated:
        rep.add("figure_generated", "tables", "tip", f"Obrázky popsané automaticky ({len(generated)}×)",
                "Content Understanding (documentSearch) obrázek popsal jazykovým modelem nebo převedl diagram na "
                "Mermaid. Popis nenapsal autor a může být nepřesný – AI z něj ale bude odpovídat.",
                "Zkontrolujte automatický popis; lépe doplňte vlastní popis obrázku přímo do dokumentu.",
                examples=generated, count=len(generated))

    # --- nadpisy: přeskočené úrovně --------------------------------------------------------------
    jumps, prev = [], 0
    for page, text in pages:
        for m in re.finditer(r"(?m)^(#{1,6})\s+(.+)$", text):
            level = len(m.group(1))
            if prev and level > prev + 1:
                jumps.append(f"„{m.group(2).strip()[:70]}“ (úroveň {level} po úrovni {prev}, str. {page})")
            prev = level
    if jumps:
        rep.add("heading_levels", "structure", "tip", f"Přeskočené úrovně nadpisů ({len(jumps)}×)",
                "Nadpis o dvě úrovně níž (Nadpis 1 → Nadpis 3) rozbíjí cestu nadpisů, kterou dostává každý úsek "
                "jako kontext – úsek pak nese neúplné zařazení.",
                "Používejte úrovně nadpisů postupně: Nadpis 1 (kapitola) → Nadpis 2 (článek) → Nadpis 3 (oddíl).",
                items=jumps[:8], count=len(jumps))

    # --- záhlaví a zápatí (jen z neořezaného Markdownu služby) ------------------------------------
    if raw_md:
        _header_only(_head_texts(raw_md), _HEAD_COMMENT.sub("", raw_md), rep)


def stored_markdown(source: str, data: bytes | None = None) -> dict | None:
    """Uložený Markdown dokumentu (`_rag-md/<název>.md`, jen čtení). Když vedle leží `_rag-md/<název>.json`
    s otiskem originálu ("sha"), ověří se, že Markdown patří k aktuální verzi. None = není uložený."""
    import hashlib
    from . import azure_clients as az
    try:
        md, _, _ = az.download_blob(MD_PREFIX + source + ".md")
    except Exception:
        return None
    meta: dict = {}
    try:
        raw, _, _ = az.download_blob(MD_PREFIX + source + ".json")
        meta = json.loads(raw or b"{}") or {}
    except Exception:
        pass
    sha = meta.get("sha")
    stale = (hashlib.sha1(data).hexdigest() != sha) if (sha and data) else None
    return {"markdown": md.decode("utf-8", errors="replace") if isinstance(md, bytes) else str(md),
            "engine": meta.get("engine") or meta.get("extractor") or "", "stale": stale}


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

Dostaneš text dokumentu tak, jak ho vidí AI (vytažený z PDF/DOCX, případně Markdown z Document Intelligence /
Content Understanding; tabulky jako řádky „buňka | buňka“ nebo HTML <table>, obrázky jako <figure>),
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
    from . import prompty                       # výchozí pokyny může admin změnit na stránce /prompty
    parts = [(prompt or "").strip()[:MAX_PROMPT] or prompty.get("citelnost")]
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


SOURCE_LABELS = {
    "stored": "uložený Markdown (_rag-md/)",
    "docintel": "Document Intelligence – layout (Markdown)",
    "cu": "Content Understanding (Markdown)",
    "basic": "základní extrakce (pypdf / python-docx)",
    "auto": "výchozí extrakce aplikace",
    "markdown": "nahraný Markdown",
}


def _text_source(filename: str, data: bytes, doc_type: str | None, extractor: str | None,
                 stored: dict | None) -> tuple[Document, str | None, dict]:
    """Odkud vzít text, který se hodnotí – stejný, jaký uvidí indexace.
    Vrací (dokument, neořezaný Markdown služby nebo None, popis zdroje)."""
    from . import chunking, cu, docintel
    name = filename.lower()

    def from_md(md: str, kind: str, extra: dict | None = None):
        # CU: obrázky ![…](figures/…) a záhlaví <!-- PageHeader: … --> – čistí se stejně jako při indexaci
        is_cu = (kind == "cu" or (extra or {}).get("engine") == "cu"
                 or re.search(r"\]\(figures/|<!--\s*Page\w+\s*:", md))
        pages = cu.to_pages(md) if is_cu else docintel.to_pages(md)
        if cfg.STRIP_REPEATED:
            pages, _ = chunking.clean_pages(pages)
        doc = Document(source=filename, pages=pages, title=chunking._title(filename),
                       doc_type=doc_type or chunking.guess_doc_type(filename))
        return doc, md, {"kind": kind, "label": SOURCE_LABELS[kind], **(extra or {})}

    if stored and extractor in (None, "", "auto", "stored"):
        return from_md(stored["markdown"], "stored", {"engine": stored.get("engine"), "stale": stored.get("stale")})
    if extractor == "stored":
        raise ValueError("Pro tento dokument není uložený Markdown (_rag-md/).")
    if name.endswith(".md"):
        return from_md(data.decode("utf-8", errors="replace"), "markdown")
    if extractor == "docintel":
        if not docintel.available():
            raise ValueError("Document Intelligence není nastavená (AZURE_DOCINTEL_ENDPOINT).")
        return from_md(docintel.analyze_layout(data), "docintel")
    if extractor == "cu":
        if not cu.available():
            raise ValueError("Content Understanding není nastavený (AZURE_CU_ENDPOINT).")
        return from_md(cu.analyze_layout(data, filename), "cu")
    # basic / auto / další extraktory z chunking.extract
    doc = extract(filename, data, doc_type=doc_type, extractor=None if extractor in (None, "", "auto") else extractor)
    kind = extractor if extractor in SOURCE_LABELS else "auto"
    src = {"kind": kind, "label": SOURCE_LABELS.get(kind, extractor or "")}
    if kind == "auto":
        src["label"] += f" ({cfg.EXTRACTOR})"
    return doc, None, src


def analyze(filename: str, data: bytes, doc_type: str | None = None, llm: bool = True,
            prompt: str | None = None, context: str | None = None, extractor: str | None = None,
            stored: dict | None = None) -> dict:
    """Posudek jazykového modelu + rychlá kontrola pravidly (llm=False jen pravidla, zdarma). Nic neukládá.

    Hodnotí se text, který uvidí indexace: `stored` = uložený Markdown (viz stored_markdown, má přednost při
    extractor auto/stored), jinak `extractor` (basic | cu | docintel | auto). Kontroly originálu (PDF bez textu,
    styly nadpisů v DOCX …) běží vždy – říkají autorovi, co opravit ve zdroji."""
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
    elif name.endswith(".txt") or (name.endswith(".md") and not is_markdown(data.decode("utf-8", errors="replace"))):
        rep.add("plain_text", "format", "tip", "Prostý text bez formátování",
                "Prostý text nemá styly nadpisů ani tabulky; strukturu je třeba poznat z číslování.",
                "Pro předpisy používejte DOCX se styly nadpisů (nebo Markdown s # nadpisy).")

    doc, raw_md, source = _text_source(filename, data, doc_type, extractor, stored)
    info["source"] = source
    if source.get("stale"):
        rep.add("stale_markdown", "format", "important", "Uložený Markdown patří ke starší verzi dokumentu",
                "Originál se od převodu do Markdownu změnil. Indexace by mohla použít zastaralý text.",
                "Převeďte dokument do Markdownu znovu (originál zůstává beze změny).")
    if raw_md is not None or is_markdown("\n".join(t for _, t in doc.pages)):
        _markdown_checks(doc, rep, info, raw_md)
    info["pages"] = info.get("pages") or len(doc.pages)
    info["chars"] = sum(len(t) for _, t in doc.pages)
    if not info["chars"]:
        if not any(f["id"] == "scan" for f in rep.findings):
            rep.add("scan", "text", "critical", "Z dokumentu nejde vytáhnout žádný text",
                    "AI nemá z čeho odpovídat.", "Uložte dokument jako DOCX nebo PDF přímo z Wordu (ne sken).")
        score, cats = _score(rep.findings)
        return _result(info, rep, score, cats, None, {"outline": [], "sections": 0, "chars": 0}, None, None, doc)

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
    return _result(info, rep, score, cats, card, struct, review, review_error, doc)


TEXT_PREVIEW = 200_000


def _result(info, rep, score, cats, card, struct, review, review_error, doc=None) -> dict:
    grade = next((label, cls) for limit, label, cls in GRADES if score >= limit)
    counts = Counter(f["severity"] for f in rep.findings)
    # Text tak, jak ho vidí AI (pro náhled na stránce) – u Markdownu z DI/CU včetně tabulek a obrázků
    text = "\n\n".join(t for _, t in doc.pages)[:TEXT_PREVIEW] if doc else ""
    return {"document": info, "text": text, "score": score, "grade": grade[0], "grade_class": grade[1],
            "counts": {k: counts.get(k, 0) for k in SEVERITY},
            "severity_labels": {k: v[0] for k, v in SEVERITY.items()},
            "categories": cats, "findings": rep.findings, "passed": rep.passed, "card": card,
            "card_labels": _card_labels(), "structure": struct, "llm": review, "llm_error": review_error}


def _card_labels() -> dict:
    from . import doc_meta
    return dict(doc_meta.LABELS)
